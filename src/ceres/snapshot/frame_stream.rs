//! Sequential TreeFrame emission with identity/zstd negotiation (spec 06).
//!
//! One [`FrameStream`] owns the stream_id and the consecutive sequence
//! counter for a single HTTP response. `encoding=zstd` compresses each
//! compressible frame but falls back to identity whenever compression does
//! not shrink the wire payload — the header flags tell the client which
//! encoding that frame actually used, so a mixed identity/zstd stream is
//! legal. END frames are always identity (spec 06 forbids compressing them).

use std::sync::{
    Arc,
    atomic::{AtomicU32, Ordering},
};

use mst2_codec::treeframe::{self as tf, ChunkPayload, EndPayload, MetaPayload, ObjectPayload};

use super::frame_cache::{CacheKey, FrameCache};
use crate::ceres::snapshot::error::{SnapshotError, SnapshotErrorCode};

/// Negotiated per-request encoding.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Encoding {
    Identity,
    Zstd,
}

impl Encoding {
    pub fn parse(s: &str) -> Result<Self, SnapshotError> {
        match s {
            "identity" | "" => Ok(Encoding::Identity),
            "zstd" => Ok(Encoding::Zstd),
            other => Err(SnapshotError::new(
                SnapshotErrorCode::ScopeInvalid,
                format!("unsupported frame encoding: {other}"),
            )),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Encoding::Identity => "identity",
            Encoding::Zstd => "zstd",
        }
    }
}

pub struct FrameStream {
    stream_id: u32,
    sequence: u64,
    encoding: Encoding,
}

impl FrameStream {
    pub fn new(stream_id: u32, encoding: Encoding) -> Self {
        FrameStream {
            stream_id,
            sequence: 0,
            encoding,
        }
    }

    pub(crate) fn for_response(cache: &FrameCache, encoding: Encoding) -> Self {
        // Preserve historical wire bytes with the feature disabled.
        static NEXT: AtomicU32 = AtomicU32::new(1);
        let id = if cache.enabled() {
            loop {
                let id = NEXT.fetch_add(1, Ordering::Relaxed);
                if id != 0 {
                    break id;
                }
            }
        } else {
            1
        };
        Self::new(id, encoding)
    }

    /// Reconstruct a fresh spec 06 header. Validate an identity view with
    /// the shared codec, so even zstd hits require just one decompression.
    /// A rejected candidate must not consume a sequence number.
    pub(crate) async fn cached(
        &mut self,
        cache: &Arc<FrameCache>,
        key: CacheKey,
        matches_members: impl FnOnce(&tf::Frame) -> bool,
    ) -> Option<Vec<u8>> {
        if !cache.enabled() || key.compression_profile != self.encoding {
            return None;
        }
        let found = cache.lookup(key).await.and_then(|payload| {
            let raw = payload.raw.as_deref().unwrap_or(&payload.wire);
            let mut bytes = Vec::with_capacity(tf::HEADER_LEN + raw.len());
            bytes.extend_from_slice(b"MST2");
            bytes.extend_from_slice(&tf::VERSION.to_le_bytes());
            bytes.extend_from_slice(&[key.frame_kind, 0]);
            bytes.extend_from_slice(&(tf::HEADER_LEN as u32).to_le_bytes());
            bytes.extend_from_slice(&(raw.len() as u32).to_le_bytes());
            bytes.extend_from_slice(&(raw.len() as u32).to_le_bytes());
            bytes.extend_from_slice(&self.stream_id.to_le_bytes());
            bytes.extend_from_slice(&self.sequence.to_le_bytes());
            bytes.extend_from_slice(&payload.raw_digest);
            bytes.extend_from_slice(raw);
            let (frame, used) = tf::parse_frame(&bytes).ok()?;
            if used != bytes.len() || !matches_members(&frame) {
                return None;
            }
            if payload.raw.is_some() {
                bytes.truncate(tf::HEADER_LEN);
                bytes[7] = tf::FLAG_ZSTD;
                bytes[12..16].copy_from_slice(&(payload.wire.len() as u32).to_le_bytes());
                bytes.extend_from_slice(&payload.wire);
            }
            self.next_seq();
            Some(bytes)
        });
        cache.record(found.is_some());
        found
    }

    fn next_seq(&mut self) -> u64 {
        let s = self.sequence;
        self.sequence += 1;
        s
    }

    /// Pick the smaller of the identity and (when negotiated) zstd frame.
    fn choose(
        &self,
        identity: Vec<u8>,
        zstd: Option<Result<Vec<u8>, mst2_codec::CodecError>>,
    ) -> Vec<u8> {
        match zstd {
            Some(Ok(wire)) if self.encoding == Encoding::Zstd && wire.len() < identity.len() => {
                wire
            }
            // Compression failure or no gain: keep serving identity; a
            // compression problem never blocks a valid identity response.
            _ => identity,
        }
    }

    /// Emit an OBJECT frame, compressing when it shrinks the wire.
    pub fn object(&mut self, objects: Vec<([u8; 32], Vec<u8>)>) -> Result<Vec<u8>, SnapshotError> {
        let payload = ObjectPayload { objects };
        let seq = self.next_seq();
        let identity = payload
            .encode(self.stream_id, seq)
            .map_err(|e| codec_err("OBJECT", e))?;
        let zstd = if self.encoding == Encoding::Zstd {
            Some(super::metrics::compress(|| {
                payload.encode_zstd(self.stream_id, seq)
            }))
        } else {
            None
        };
        Ok(self.choose(identity, zstd))
    }

    /// Emit a META frame, compressing when it shrinks the wire.
    pub fn meta(&mut self, pages: Vec<([u8; 32], Vec<u8>)>) -> Result<Vec<u8>, SnapshotError> {
        let payload = MetaPayload { pages };
        let seq = self.next_seq();
        let identity = payload
            .encode(self.stream_id, seq)
            .map_err(|e| codec_err("META", e))?;
        let zstd = if self.encoding == Encoding::Zstd {
            Some(super::metrics::compress(|| {
                payload.encode_zstd(self.stream_id, seq)
            }))
        } else {
            None
        };
        Ok(self.choose(identity, zstd))
    }

    /// Emit a CHUNK frame, compressing when it shrinks the wire.
    pub fn chunk(
        &mut self,
        map_id: [u8; 32],
        file_content_id: [u8; 32],
        chunk_index: u64,
        chunk_bytes: Vec<u8>,
    ) -> Result<Vec<u8>, SnapshotError> {
        let payload = ChunkPayload {
            map_id,
            file_content_id,
            chunk_index,
            chunk_bytes,
        };
        let seq = self.next_seq();
        let identity = payload
            .encode(self.stream_id, seq)
            .map_err(|e| codec_err("CHUNK", e))?;
        let zstd = if self.encoding == Encoding::Zstd {
            Some(super::metrics::compress(|| {
                payload.encode_zstd(self.stream_id, seq)
            }))
        } else {
            None
        };
        Ok(self.choose(identity, zstd))
    }

    /// Terminating END frame — always identity (spec 06). Uses the next
    /// sequence so the whole stream stays consecutive.
    pub fn end(
        &mut self,
        request_item_count: u32,
        unique_unit_count: u32,
        logical_bytes: u64,
        request_body_sha256: [u8; 32],
    ) -> Vec<u8> {
        let seq = self.next_seq();
        EndPayload {
            request_item_count,
            unique_unit_count,
            logical_bytes,
            request_body_sha256,
        }
        .encode(self.stream_id, seq)
    }
}

fn codec_err(kind: &str, e: mst2_codec::CodecError) -> SnapshotError {
    SnapshotError::new(
        SnapshotErrorCode::Internal,
        format!("{kind} frame encode failed: {e}"),
    )
}
