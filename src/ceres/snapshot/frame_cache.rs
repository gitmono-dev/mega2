//! Disposable TreeFrame payloads. A cache entry grants neither membership
//! nor permission. Routes bind current fixed sources after authorization,
//! and FrameStream checks the decoded members before accepting a hit.

use std::{
    collections::{HashMap, VecDeque},
    path::PathBuf,
    sync::{
        Arc, Mutex,
        atomic::{AtomicU64, Ordering},
    },
};

use mst2_codec::{treeframe as tf, zstd1};
use sha2::{Digest, Sha256};

use super::{
    frame_stream::Encoding,
    runtime::SnapshotContext,
    segment_store::{OVERHEAD, Segment},
};
use crate::config::Mst2Config;

type Id = [u8; 32];

#[derive(Clone, Copy, Debug, Eq, Hash, PartialEq)]
pub(crate) struct CacheKey {
    storage_domain: Id,
    authorization_partition_class: Id,
    pub(super) frame_kind: u8,
    ordered_member_digest: Id,
    codec_revision: u16,
    pub(super) compression_profile: Encoding,
}

/// Length-prefix all variable fields. Different path boundaries, aliases,
/// orders, source revisions and fixed scopes cannot share a key.
#[derive(Clone)]
pub(crate) struct FrameBinding {
    domain: Id,
    partition: Id,
    members: Sha256,
}

fn field(h: &mut Sha256, bytes: &[u8]) {
    h.update((bytes.len() as u64).to_le_bytes());
    h.update(bytes);
}

impl FrameBinding {
    pub(crate) fn new(ctx: &SnapshotContext, class: &[u8], principal: &[u8]) -> Self {
        let descriptor = &ctx.built.descriptor;
        let domain = Sha256::new()
            .chain_update(b"mega.mst2.frame.domain\0")
            .chain_update(descriptor.instance_uuid)
            .finalize()
            .into();
        let mut partition = Sha256::new()
            .chain_update(b"mega.mst2.frame.auth\0")
            .chain_update(descriptor.instance_uuid)
            .chain_update(ctx.authorization_epoch.to_le_bytes());
        field(&mut partition, class);
        field(&mut partition, principal);
        let mut binding = Self {
            domain,
            partition: partition.finalize().into(),
            members: Sha256::new().chain_update(b"mega.mst2.frame.members\0"),
        };
        binding.add(ctx.built.snapshot_id.as_bytes());
        binding.add(descriptor.scope.as_bytes());
        binding.add(ctx.commit_oid.as_bytes());
        binding.add(ctx.root_tree_oid.as_bytes());
        binding
    }

    pub(crate) fn add(&mut self, bytes: &[u8]) {
        field(&mut self.members, bytes);
    }

    pub(crate) fn key(self, kind: u8, encoding: Encoding) -> CacheKey {
        CacheKey {
            storage_domain: self.domain,
            authorization_partition_class: self.partition,
            frame_kind: kind,
            ordered_member_digest: self.members.finalize().into(),
            codec_revision: tf::VERSION,
            compression_profile: encoding,
        }
    }
}

enum CachedPayload {
    Memory(Box<[u8]>),
    Disk(Segment),
}

struct CacheValue {
    payload_id: Id,
    wire_digest: Id,
    raw_len: usize,
    wire_len: usize,
    locator_generation: u64,
    cached_payload: CachedPayload,
}

fn payload_id(kind: u8, raw: &[u8]) -> Id {
    Sha256::new()
        .chain_update(b"mega.mst2.framepayload\0")
        .chain_update([kind])
        .chain_update(raw)
        .finalize()
        .into()
}

/// The negotiated zstd profile keeps identity whenever zstd fails or
/// does not shrink. Equal lengths therefore always mean identity.
fn raw_payload<'a>(
    key: &CacheKey,
    wire: &'a [u8],
    raw_len: usize,
) -> Option<std::borrow::Cow<'a, [u8]>> {
    if raw_len > zstd1::MAX_RAW_PAYLOAD || wire.is_empty() || wire.len() > raw_len {
        return None;
    }
    if raw_len == wire.len() {
        return Some(wire.into());
    }
    if key.compression_profile != Encoding::Zstd {
        return None;
    }
    Some(zstd1::decompress_strict(wire, raw_len).ok()?.into())
}

pub(super) struct VerifiedPayload {
    pub wire: Vec<u8>,
    pub raw: Option<Vec<u8>>,
    pub raw_digest: Id,
}

struct Candidate {
    payload_id: Id,
    wire_digest: Id,
    raw_len: usize,
    wire: Vec<u8>,
}

impl Candidate {
    fn verify(self, key: &CacheKey) -> Option<VerifiedPayload> {
        if self.wire_digest != <Id>::from(Sha256::digest(&self.wire)) {
            return None;
        }
        let raw = raw_payload(key, &self.wire, self.raw_len)?;
        if payload_id(key.frame_kind, &raw) != self.payload_id {
            return None;
        }
        let raw_digest = Sha256::digest(&raw).into();
        let raw = match raw {
            std::borrow::Cow::Borrowed(_) => None,
            std::borrow::Cow::Owned(bytes) => Some(bytes),
        };
        Some(VerifiedPayload {
            wire: self.wire,
            raw,
            raw_digest,
        })
    }
}

// Charge both copies of the fixed-size key, value, index slack and seal.
// The separate entry ceiling also bounds anonymous file descriptors.
const ENTRY_COST: usize = 2 * size_of::<CacheKey>() + size_of::<CacheValue>() + 128 + OVERHEAD;
const MAX_FILES: usize = 128;

#[derive(Default)]
struct Entries {
    values: HashMap<CacheKey, CacheValue>,
    fifo: VecDeque<CacheKey>,
    used: usize,
    generation: u64,
}

impl Entries {
    fn remove(&mut self, key: &CacheKey) {
        if let Some(value) = self.values.remove(key) {
            // Reclaim by allocation, independent of a damaged wire_len.
            let retained = match &value.cached_payload {
                CachedPayload::Memory(bytes) => bytes.len(),
                CachedPayload::Disk(segment) => segment.len(),
            };
            self.used -= ENTRY_COST + retained;
        }
    }

    fn read(&mut self, key: &CacheKey) -> Option<Candidate> {
        let value = self.values.get_mut(key)?;
        let wire = match &mut value.cached_payload {
            CachedPayload::Memory(bytes) => bytes.to_vec(),
            CachedPayload::Disk(segment) => segment.read(value.locator_generation).ok()?,
        };
        (wire.len() == value.wire_len).then_some(Candidate {
            payload_id: value.payload_id,
            wire_digest: value.wire_digest,
            raw_len: value.raw_len,
            wire,
        })
    }
}

pub(crate) struct FrameCache {
    limit: usize,
    dir: Option<PathBuf>,
    entries: Mutex<Entries>,
    disk_slots: Arc<tokio::sync::Semaphore>,
    hits: AtomicU64,
    misses: AtomicU64,
}

impl Default for FrameCache {
    fn default() -> Self {
        Self::new(&Mst2Config::default())
    }
}

impl FrameCache {
    pub(crate) fn new(config: &Mst2Config) -> Self {
        Self {
            limit: config.frame_cache_bytes,
            dir: config.frame_cache_dir.clone(),
            entries: Mutex::default(),
            disk_slots: Arc::new(tokio::sync::Semaphore::new(4)),
            hits: AtomicU64::new(0),
            misses: AtomicU64::new(0),
        }
    }

    pub(crate) fn enabled(&self) -> bool {
        self.limit > 0
    }

    pub(crate) fn contains(&self, key: &CacheKey) -> bool {
        self.enabled()
            && self
                .entries
                .lock()
                .is_ok_and(|entries| entries.values.contains_key(key))
    }

    pub(crate) fn hits(&self) -> u64 {
        self.hits.load(Ordering::Relaxed)
    }

    pub(super) fn record(&self, hit: bool) {
        let counter = if hit { &self.hits } else { &self.misses };
        let total = counter.fetch_add(1, Ordering::Relaxed) + 1;
        tracing::debug!(hit, total, "MST/2 frame cache");
    }

    // Never queue unlimited file work, block the executor on disk I/O or
    // keep a cache mutex across an await. Contention is a normal miss.
    async fn access<T: Send + 'static>(
        self: &Arc<Self>,
        op: impl FnOnce(&mut Entries, &Self) -> Option<T> + Send + 'static,
    ) -> Option<T> {
        if self.dir.is_none() {
            return op(&mut *self.entries.lock().ok()?, self);
        }
        let slot = self.disk_slots.clone().try_acquire_owned().ok()?;
        let cache = self.clone();
        tokio::task::spawn_blocking(move || {
            let _slot = slot;
            op(&mut *cache.entries.lock().ok()?, &cache)
        })
        .await
        .ok()
        .flatten()
    }

    pub(super) async fn lookup(self: &Arc<Self>, key: CacheKey) -> Option<VerifiedPayload> {
        self.access(move |entries, _| entries.read(&key))
            .await?
            .verify(&key)
    }

    /// Only admit a successfully encoded data frame. Neither its header
    /// nor the request-specific terminal frame can enter storage.
    pub(crate) async fn insert(self: &Arc<Self>, key: CacheKey, frame: &[u8]) {
        if !self.enabled()
            || frame.len() <= tf::HEADER_LEN
            || !matches!(
                key.frame_kind,
                tf::KIND_META | tf::KIND_OBJECT | tf::KIND_CHUNK
            )
            || frame[6] != key.frame_kind
        {
            return;
        }
        let wire = &frame[tf::HEADER_LEN..];
        let cost = ENTRY_COST + wire.len();
        if cost > self.limit || frame[12..16] != (wire.len() as u32).to_le_bytes() {
            return;
        }
        let raw_len = u32::from_le_bytes(frame[16..20].try_into().unwrap()) as usize;
        let Some(raw) = raw_payload(&key, wire, raw_len) else {
            return;
        };
        let flag = if wire.len() < raw_len {
            tf::FLAG_ZSTD
        } else {
            0
        };
        if frame[7] != flag || frame[32..64] != Sha256::digest(&raw)[..] {
            return;
        }
        let id = payload_id(key.frame_kind, &raw);
        let wire_digest = Sha256::digest(wire).into();
        let wire = Box::<[u8]>::from(wire);
        self.access(move |entries, cache| {
            if entries.values.contains_key(&key) {
                entries.remove(&key);
                entries.fifo.retain(|k| k != &key);
            }
            while entries.used > cache.limit - cost
                || (cache.dir.is_some() && entries.values.len() >= MAX_FILES)
            {
                let oldest = entries.fifo.pop_front()?;
                entries.remove(&oldest);
            }
            let generation = entries.generation.checked_add(1)?;
            entries.generation = generation;
            let wire_len = wire.len();
            let cached_payload = match &cache.dir {
                Some(dir) => CachedPayload::Disk(Segment::seal(dir, generation, &wire).ok()?),
                None => CachedPayload::Memory(wire),
            };
            entries.values.insert(
                key,
                CacheValue {
                    payload_id: id,
                    wire_digest,
                    raw_len,
                    wire_len,
                    locator_generation: generation,
                    cached_payload,
                },
            );
            entries.fifo.push_back(key);
            entries.used += cost;
            Some(())
        })
        .await;
    }
}

#[cfg(test)]
#[path = "frame_cache_tests.rs"]
mod tests;
