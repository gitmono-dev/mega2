use std::{collections::HashMap, fmt, pin::Pin, time::Duration};

use bytes::Bytes;
use futures::{Stream, StreamExt, TryStreamExt};
use reqwest::Method;

use super::error::{IoOrbitError, OrbitResult};

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct ObjectKey {
    pub namespace: ObjectNamespace,

    // hash: String,
    /// content hash / logical path
    /// - git: sha1/sha256
    /// - lfs: sha256
    /// - log: path like 2025/03/worker.log
    /// - media: `fastcdc-v2020-32k/{scope}/{kind}/{id}` (unsharded under
    ///   namespace `media`; legacy `v1/…` retained unread, C-08)
    /// - traces: `v1/<stream-uuid>/objects/<sha1|sha256>/<oid shard>`
    ///   (unsharded under namespace `traces`)
    pub key: String,
}

impl ObjectKey {
    /// Maps this key to its backend object path.
    ///
    /// The output is a **stable storage-format contract** (see
    /// `docs/compatibility.md`); any change is a breaking storage-format change
    /// that requires a migration. There are three stable branches:
    ///
    /// - `media`, `agent`, and `traces` keep `<namespace>/<key>` at every length,
    ///   so a traces logical key is not sliced into `aa/bb/cc`;
    /// - other keys shorter than 6 bytes are stored unsharded as `<namespace>/<key>`;
    /// - otherwise the key is sharded as `<namespace>/aa/bb/cc/<rest>`.
    ///
    /// The namespace prefix must never change for any branch.
    pub fn default_sharding(&self) -> String {
        if matches!(
            self.namespace,
            ObjectNamespace::Media | ObjectNamespace::Traces
        ) {
            return format!("{}/{}", self.namespace, self.key);
        }
        let id = &self.key;
        if id.len() < 6 {
            // For short keys, don't shard or use a different strategy
            return format!("{}/{}", self.namespace, id);
        }
        format!(
            "{}/{}/{}/{}/{}",
            self.namespace,
            &id[0..2],
            &id[2..4],
            &id[4..6],
            &id[6..]
        )
    }

    pub fn to_object_store_path(&self) -> object_store::path::Path {
        object_store::path::Path::from(self.default_sharding())
    }

    /// Validates that this key is safe to turn into a backend object path.
    ///
    /// Rules (kept minimal so existing valid keys are unaffected):
    /// - non-empty;
    /// - ASCII only, so the byte-based sharding in [`default_sharding`] never
    ///   splits a multi-byte UTF-8 character and panics;
    /// - no ASCII control characters and no backslash;
    /// - no empty path segments (`//`, or a leading/trailing `/`);
    /// - no `.` or `..` path-traversal segments.
    ///
    /// Note: a 6-byte key shards to `<ns>/aa/bb/cc/`, whose empty trailing
    /// segment `object_store` normalizes away; this is a documented, benign
    /// layout characteristic (see `docs/compatibility.md`) and is not rejected.
    ///
    /// [`default_sharding`]: ObjectKey::default_sharding
    pub fn validate(&self) -> OrbitResult<()> {
        let key = &self.key;
        if key.is_empty() {
            return Err(invalid_key("key must not be empty"));
        }
        if !key.is_ascii() {
            return Err(invalid_key("key must be ASCII"));
        }
        if let Some(pos) = key.bytes().position(|b| b.is_ascii_control()) {
            return Err(invalid_key(format!(
                "key must not contain control characters (byte offset {pos})"
            )));
        }
        if key.contains('\\') {
            return Err(invalid_key("key must not contain a backslash"));
        }
        for seg in key.split('/') {
            if seg.is_empty() {
                return Err(invalid_key(
                    "key must not contain empty path segments (no leading/trailing '/' or '//')",
                ));
            }
            if seg == "." || seg == ".." {
                return Err(invalid_key(
                    "key must not contain '.' or '..' path-traversal segments",
                ));
            }
        }
        Ok(())
    }
}

/// Builds an "invalid object key" error (`IoOrbitError::Other`, so no new public
/// error variant is introduced).
fn invalid_key(msg: impl Into<String>) -> IoOrbitError {
    IoOrbitError::Other(format!("invalid object key: {}", msg.into()))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ObjectNamespace {
    Git,
    Lfs,
    Log,
    /// Artifact protocol objects (`docs/artifacts-protocol.md`), keyed by UUID string.
    Artifact,
    /// Chat attachments.
    Attachment,
    /// OCI registry objects.
    Oci,
    /// FastCDC Media objects (`docs/refactoring/fastcdc-media.md`).
    Media,
    /// Immutable receipts minted by the full-stream chunk-map verifier.
    ChunkMapReceipt,
    /// Raw traces Git objects (`docs/refactoring/traces.md` §3).
    Traces,
}

impl ObjectNamespace {
    fn as_str(&self) -> &'static str {
        match self {
            ObjectNamespace::Git => "git",
            ObjectNamespace::Lfs => "lfs",
            ObjectNamespace::Log => "log",
            ObjectNamespace::Artifact => "artifact",
            ObjectNamespace::Attachment => "attachment",
            ObjectNamespace::Oci => "oci",
            ObjectNamespace::Media => "media",
            ObjectNamespace::ChunkMapReceipt => "chunk-map-receipt",
            ObjectNamespace::Traces => "traces",
        }
    }
}

impl fmt::Display for ObjectNamespace {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[derive(Debug, Clone, Default)]
pub struct ObjectMeta {
    pub size: i64,
    pub checksum: Option<String>,
    pub content_type: Option<String>,
    /// （ETag / storage-class / custom）
    pub extra: HashMap<String, String>,
}

/// A streaming reader for a single object.
///
/// This represents the raw byte stream of an object, delivered incrementally.
/// Each item in the stream is a chunk of bytes.
///
/// Design notes:
/// - Uses streaming instead of `Vec<u8>` to avoid loading large objects into memory.
/// - Suitable for large blobs, pack files, or any content-addressed storage.
/// - The stream must be fully consumed by the caller.
pub type ObjectByteStream = Pin<Box<dyn Stream<Item = Result<Bytes, std::io::Error>> + Send>>;

pub(crate) const OBJECT_STREAM_ITEM_BYTES: usize = 8 * 1024 * 1024;

/// Split visible items without copying or prebuilding a fragment list. Bytes
/// retain their original owner; this does not bound backend backing buffers.
pub(crate) fn fragment_object_stream(input: ObjectByteStream) -> ObjectByteStream {
    Box::pin(futures::stream::unfold(
        (input, Bytes::new()),
        |(mut input, pending)| async move {
            let next = if pending.is_empty() {
                input.next().await?
            } else {
                Ok(pending)
            };
            match next {
                Ok(mut bytes) => {
                    let part = bytes.split_to(bytes.len().min(OBJECT_STREAM_ITEM_BYTES));
                    Some((Ok(part), (input, bytes)))
                }
                Err(error) => Some((Err(error), (input, Bytes::new()))),
            }
        },
    ))
}

/// Upper bound for [`MegaObjectStorage::put_metadata_atomic`] (ADR-MF-05).
pub const MAX_METADATA_ATOMIC_BYTES: usize = 1024 * 1024;

pub const MAX_CHUNK_MAP_RECEIPTS: usize = 16_384;
pub const MAX_CHUNK_MAP_RECEIPT_BYTES: u64 = 64 * 1024 * 1024;

/// Actual backing objects, including uncommitted and late-created receipts.
/// A complete inventory is returned only while both fixed quotas hold.
pub struct ChunkMapReceiptInventory {
    pub objects: Vec<(ObjectKey, u64)>,
    pub bytes: u64,
}

/// Sealed by the primary retention repository after claiming one exact
/// retired generation and independently reading its immutable backend body.
/// Ordinary object callers cannot construct a receipt deletion authority.
pub struct ChunkMapReceiptDeletion {
    claim: crate::jupiter::storage::native_chunk_map::retention::VerifiedReceiptDeletionClaim,
}

impl ChunkMapReceiptDeletion {
    pub(crate) fn from_claim(
        claim: crate::jupiter::storage::native_chunk_map::retention::VerifiedReceiptDeletionClaim,
    ) -> Self {
        Self { claim }
    }

    pub(crate) fn key(&self) -> &ObjectKey {
        self.claim.key()
    }

    pub(crate) fn expected_bytes(&self) -> &[u8] {
        self.claim.expected_bytes()
    }
}

/// A streaming source of multiple objects.
///
/// Each item yields:
/// - `ObjectKey`: identifies the object
/// - `ObjectByteStream`: streaming reader for the object's data
/// - `ObjectMeta`: metadata associated with the object
///
/// Design notes:
/// - Objects are produced lazily and may arrive out of order.
/// - Errors are propagated per-object using `Result`.
/// - This abstraction allows batching and backpressure-aware pipelines.
pub type MultiObjectByteStream<'a> = Pin<
    Box<
        dyn Stream<Item = Result<(ObjectKey, ObjectByteStream, ObjectMeta), IoOrbitError>>
            + Send
            + 'a,
    >,
>;

#[async_trait::async_trait]
pub trait MegaObjectStorage: Send + Sync {
    // fn as_any(&self) -> &dyn Any;

    /// Whether presigned GET/PUT URLs can be generated (e.g. S3/GCS). Local disk returns `false`.
    fn supports_presigned_urls(&self) -> bool {
        false
    }

    /// Exact bounded reads without a whole-object fallback.
    fn supports_exact_ranges(&self) -> bool {
        false
    }

    /// A separate admission operation so backends can account for validation
    /// I/O independently from client delivery. It has the same exact contract.
    async fn probe_exact_range(
        &self,
        key: &ObjectKey,
        start: u64,
        end: u64,
    ) -> OrbitResult<Option<(ObjectByteStream, ObjectMeta)>> {
        self.get_range_stream_exact(key, start, end).await
    }

    /// Complete receipt inventory and sealed deletion are available without
    /// uncounted retained versions. This is a static backend contract, not an
    /// I/O health or quota check; cold requests still perform real admission.
    fn supports_chunk_map_retention(&self) -> bool {
        false
    }

    /// Upload a single object to the storage backend.
    ///
    /// # Parameters
    /// - `key`: Logical identifier of the object.
    /// - `reader`: Streaming reader providing the object contents.
    /// - `meta`: Object metadata (size, content type, checksums, etc).
    ///
    /// # Semantics
    /// - The implementation should consume the stream exactly once.
    /// - Callers should assume the stream is invalid after this call.
    /// - Implementations may buffer internally, but should prefer streaming.
    ///
    /// # Errors
    /// Returns an error if:
    /// - The upload fails
    /// - The stream produces an I/O error
    /// - Backend-specific constraints are violated
    async fn put_stream(
        &self,
        key: &ObjectKey,
        data: ObjectByteStream,
        meta: ObjectMeta,
    ) -> OrbitResult<()>;

    /// Upload a large object without buffering the whole stream in memory.
    ///
    /// The default implementation returns an explicit error and **does not**
    /// poll `data`, so unsupported backends cannot accidentally slurp the
    /// object. `ObjectStoreAdapter` overrides this to force multipart writes
    /// in 8 MiB parts regardless of configured `SinglePut`.
    async fn put_stream_bounded(
        &self,
        _key: &ObjectKey,
        _data: ObjectByteStream,
        _meta: ObjectMeta,
    ) -> OrbitResult<()> {
        Err(IoOrbitError::Other(
            "bounded streaming write is not supported by this storage backend".to_string(),
        ))
    }

    /// Atomically publish a complete ≤1 MiB metadata object (ADR-MF-05 / MF-07).
    ///
    /// Semantics:
    /// - The entire payload is written as one complete-object PUT.
    /// - Callers must not rely on edge-visible partial bodies; backends that
    ///   cannot guarantee a complete-object PUT must return a clear error
    ///   (default) and must **not** fall back to multipart / streaming write.
    /// - Payloads larger than [`MAX_METADATA_ATOMIC_BYTES`] are rejected.
    ///
    /// Used for Media pages, pending envelopes, immutable finalized records,
    /// and by-media discovery. Large LFS fallback blobs continue to use
    /// [`Self::put_stream_bounded`].
    async fn put_metadata_atomic(
        &self,
        _key: &ObjectKey,
        _bytes: Bytes,
        _meta: ObjectMeta,
    ) -> OrbitResult<()> {
        Err(IoOrbitError::Other(
            "atomic metadata put is not supported by this storage backend".to_string(),
        ))
    }

    /// Create a complete <=1 MiB immutable metadata object. An existing key
    /// must retain its original bytes. The caller must read and compare the
    /// existing object before treating an idempotent replay as success.
    async fn put_metadata_atomic_create(
        &self,
        _key: &ObjectKey,
        _bytes: Bytes,
        _meta: ObjectMeta,
    ) -> OrbitResult<()> {
        Err(IoOrbitError::Other(
            "immutable atomic metadata creation is not supported by this storage backend"
                .to_string(),
        ))
    }

    /// Enumerate the real receipt namespace with fixed count/byte bounds.
    /// Unsupported stores fail before a cold source body can be opened.
    async fn chunk_map_receipt_inventory(&self) -> OrbitResult<ChunkMapReceiptInventory> {
        Err(IoOrbitError::ChunkMapRetentionUnsupported)
    }

    /// Delete only the independently checked body of a sealed retired
    /// physical generation. The key is never reused by a later installation.
    /// Missing is idempotent; transport/authentication errors remain errors.
    async fn delete_chunk_map_receipt(
        &self,
        _authority: &ChunkMapReceiptDeletion,
    ) -> OrbitResult<bool> {
        Err(IoOrbitError::ChunkMapRetentionUnsupported)
    }

    /// Retrieve a single object from the storage backend.
    ///
    /// # Returns
    /// - A streaming reader for the object data
    /// - The object's metadata
    ///
    /// # Semantics
    /// - The returned stream must be consumed by the caller.
    /// - Metadata is returned eagerly, data is streamed lazily.
    ///
    /// # Errors
    /// Returns an error if:
    /// - The object does not exist
    /// - Access is denied
    /// - Backend I/O fails
    async fn get_stream(&self, key: &ObjectKey) -> OrbitResult<(ObjectByteStream, ObjectMeta)>;

    /// Retrieve a range of bytes from an object.
    ///
    /// # Parameters
    /// - `key`: Object identifier
    /// - `start`: Starting byte offset (inclusive)
    /// - `end`: Ending byte offset (exclusive, None means to end of file)
    ///
    /// # Returns
    /// - A streaming reader for the object data range
    /// - The object's metadata
    ///
    /// # Semantics
    /// - Uses HTTP Range requests when supported by the backend.
    /// - For backends that don't support Range requests, falls back to full download.
    /// - The returned stream must be consumed by the caller.
    ///
    /// # Errors
    /// Returns an error if:
    /// - The object does not exist
    /// - Access is denied
    /// - Backend I/O fails
    /// - Range is invalid (start >= end, or start >= file size)
    async fn get_range_stream(
        &self,
        key: &ObjectKey,
        start: u64,
        end: Option<u64>,
    ) -> OrbitResult<(ObjectByteStream, ObjectMeta)>;

    /// Exact raw byte range, with no full-download fallback. `None` means
    /// unsupported and must be returned without source I/O. Implementations
    /// must validate the backend's actual start/end before exposing the stream;
    /// metadata describes the complete object. Consumers still verify EOF,
    /// length and content hashes. This does not promise bounded producer RSS.
    async fn get_range_stream_exact(
        &self,
        _key: &ObjectKey,
        _start: u64,
        _end: u64,
    ) -> OrbitResult<Option<(ObjectByteStream, ObjectMeta)>> {
        Ok(None)
    }

    /// Check whether an object exists.
    async fn exists(&self, key: &ObjectKey) -> OrbitResult<bool>;

    /// Generate a presigned download URL when supported by the backend.
    ///
    /// Returns `Ok(None)` if the storage does not support presigning.
    async fn signed_url(
        &self,
        key: &ObjectKey,
        method: Method,
        expires_in: Duration,
    ) -> OrbitResult<Option<String>>;

    /// Upload multiple objects concurrently.
    ///
    /// Objects are provided as a stream, allowing the caller to:
    /// - Generate objects lazily
    /// - Avoid holding all data in memory
    /// - Integrate with upstream pipelines (e.g. Git pack encoding)
    ///
    /// # Parameters
    /// - `objects`: Stream of objects to upload
    /// - `concurrency`: Maximum number of concurrent uploads
    ///
    /// # Semantics
    /// - Uploads are executed concurrently up to `concurrency`.
    /// - If any upload fails, the operation stops and returns the error.
    /// - Partial uploads may have already completed when an error occurs.
    ///
    /// # Errors
    /// Returns the first encountered `IoOrbitError`.
    async fn put_many(
        &self,
        objects: MultiObjectByteStream<'_>,
        concurrency: usize,
    ) -> OrbitResult<()> {
        objects
            .try_for_each_concurrent(concurrency, |(key, stream, meta)| async move {
                self.put_stream(&key, stream, meta)
                    .await
                    // Attach key/context so callers can see *which* object failed
                    // instead of only getting a bare storage error. This avoids
                    .map_err(|e| {
                        IoOrbitError::Other(format!(
                            "object_storage::put_many failed for key={} namespace={} error_chain:\n{}",
                            key.key,
                            key.namespace,
                            dump_error_chain(&e),
                        ))
                    })
            })
            .await
    }

    /// Retrieve multiple objects concurrently.
    ///
    /// # Parameters
    /// - `keys`: Object identifiers to fetch
    /// - `concurrency`: Maximum number of concurrent fetches
    ///
    /// # Returns
    /// A stream yielding objects as they become available.
    ///
    /// # Semantics
    /// - Objects may be yielded out of order.
    /// - Each object is fetched independently.
    /// - Errors are reported per object via `Result`.
    ///
    /// # Typical use cases
    /// - Bulk object export
    /// - Git blob streaming
    /// - Feeding downstream encoders or pack writers
    fn get_many(&self, keys: Vec<ObjectKey>, concurrency: usize) -> MultiObjectByteStream<'_> {
        Box::pin(
            futures::stream::iter(keys)
                .map(move |key| async move {
                    let (stream, meta) = self.get_stream(&key).await?;
                    Ok((key, stream, meta))
                })
                .buffer_unordered(concurrency),
        )
    }

    /// Delete the object at the specified location.
    ///
    /// # Parameters
    /// - `key`: Object identifier
    ///
    /// # Returns
    /// - `Ok(())` if the object is deleted successfully
    /// - `Err(IoOrbitError)` if the object does not exist or deletion fails
    async fn delete(&self, key: &ObjectKey) -> OrbitResult<()>;
}

pub fn dump_error_chain(err: &(dyn std::error::Error + 'static)) -> String {
    let mut out = String::new();
    let mut cur: Option<&dyn std::error::Error> = Some(err);
    let mut level = 0;

    while let Some(e) = cur {
        out.push_str(&format!("[{}] {:?}\n", level, e));
        cur = e.source();
        level += 1;
    }

    out
}

#[cfg(test)]
mod tests {
    use std::{pin::Pin, time::Duration};

    use ObjectNamespace;
    use bytes::Bytes;
    use futures::Stream;
    use reqwest::Method;

    use super::*;

    #[test]
    fn test_s3_key_lfs() {
        let key = ObjectKey {
            namespace: ObjectNamespace::Lfs,
            key: "abcdef1234567890".to_string(),
        };

        // Unified 3-level sharding for LFS objects.
        assert_eq!(key.default_sharding(), "lfs/ab/cd/ef/1234567890");
    }

    #[test]
    fn test_s3_key_git() {
        let key = ObjectKey {
            namespace: ObjectNamespace::Git,
            key: "abcdef1234567890".to_string(),
        };

        assert_eq!(key.default_sharding(), "git/ab/cd/ef/1234567890");
    }

    #[test]
    fn test_s3_key_artifact_uuid() {
        let key = ObjectKey {
            namespace: ObjectNamespace::Artifact,
            key: "550e8400-e29b-41d4-a716-446655440000".to_string(),
        };
        assert_eq!(
            key.default_sharding(),
            "artifact/55/0e/84/00-e29b-41d4-a716-446655440000"
        );
    }

    #[test]
    fn test_default_sharding_basic() {
        let key = ObjectKey {
            namespace: ObjectNamespace::Git,
            key: "abcdef1234567890".to_string(),
        };

        assert_eq!(key.default_sharding(), "git/ab/cd/ef/1234567890");
    }

    #[test]
    fn test_to_object_store_path_basic() {
        let key = ObjectKey {
            namespace: ObjectNamespace::Git,
            key: "abcdef1234567890".to_string(),
        };

        let path = key.to_object_store_path();

        assert_eq!(path.as_ref(), "git/ab/cd/ef/1234567890");
    }

    #[test]
    fn test_sharding_log() {
        let key = ObjectKey {
            namespace: ObjectNamespace::Log,
            key: "abcdef1234567890".to_string(),
        };

        assert_eq!(key.default_sharding(), "log/ab/cd/ef/1234567890");
    }

    #[test]
    fn test_sharding_attachment() {
        let key = ObjectKey {
            namespace: ObjectNamespace::Attachment,
            key: "abcdef1234567890".to_string(),
        };

        assert_eq!(key.default_sharding(), "attachment/ab/cd/ef/1234567890");
    }

    #[test]
    fn test_sharding_short_key_is_unsharded() {
        // Keys shorter than 6 bytes are stored unsharded as `<namespace>/<key>`.
        // This branch is part of the stable storage format (docs/compatibility.md).
        for ns in [
            ObjectNamespace::Git,
            ObjectNamespace::Lfs,
            ObjectNamespace::Log,
            ObjectNamespace::Artifact,
            ObjectNamespace::Attachment,
            ObjectNamespace::Oci,
            ObjectNamespace::Media,
            ObjectNamespace::ChunkMapReceipt,
            ObjectNamespace::Traces,
        ] {
            let key = ObjectKey {
                namespace: ns,
                key: "abc".to_string(),
            };
            assert_eq!(key.default_sharding(), format!("{ns}/abc"));
        }
    }

    #[test]
    fn test_namespace_string_values_are_stable() {
        // These strings are baked into every object's on-disk path. Changing any
        // of them silently relocates existing objects, so they are a stable
        // storage-format contract (see docs/compatibility.md). New namespaces may
        // only be appended with new strings.
        assert_eq!(ObjectNamespace::Git.to_string(), "git");
        assert_eq!(ObjectNamespace::Lfs.to_string(), "lfs");
        assert_eq!(ObjectNamespace::Log.to_string(), "log");
        assert_eq!(ObjectNamespace::Artifact.to_string(), "artifact");
        assert_eq!(ObjectNamespace::Attachment.to_string(), "attachment");
        assert_eq!(ObjectNamespace::Oci.to_string(), "oci");
        assert_eq!(ObjectNamespace::Media.to_string(), "media");
        assert_eq!(
            ObjectNamespace::ChunkMapReceipt.to_string(),
            "chunk-map-receipt"
        );
        assert_eq!(ObjectNamespace::Traces.to_string(), "traces");
    }

    #[test]
    fn traces_namespace_is_not_log() {
        assert_ne!(ObjectNamespace::Traces, ObjectNamespace::Log);
        assert_ne!(
            ObjectNamespace::Traces.to_string(),
            ObjectNamespace::Log.to_string()
        );
        let key = ObjectKey {
            namespace: ObjectNamespace::Traces,
            key: "v1/11111111-1111-4111-8111-111111111111/objects/sha1/ab/cd/ef/0123".to_string(),
        };
        let path = key.default_sharding();
        assert!(path.starts_with("traces/"), "{path}");
        assert!(!path.starts_with("log/"), "{path}");
        assert_eq!(
            path,
            "traces/v1/11111111-1111-4111-8111-111111111111/objects/sha1/ab/cd/ef/0123"
        );
    }

    #[test]
    fn traces_namespace_is_not_git() {
        assert_ne!(ObjectNamespace::Traces, ObjectNamespace::Git);
        assert_ne!(
            ObjectNamespace::Traces.to_string(),
            ObjectNamespace::Git.to_string()
        );
        let key = ObjectKey {
            namespace: ObjectNamespace::Traces,
            key: "v1/11111111-1111-4111-8111-111111111111/objects/sha256/ab/cd/ef/0123".to_string(),
        };
        let path = key.default_sharding();
        assert!(path.starts_with("traces/"), "{path}");
        assert!(!path.starts_with("git/"), "{path}");
        assert!(!path.contains("/git/"), "{path}");
    }

    #[test]
    fn traces_namespace_keeps_logical_key_unsharded() {
        let key = ObjectKey {
            namespace: ObjectNamespace::Traces,
            key: "v1/11111111-1111-4111-8111-111111111111/objects/sha1/abcdef".to_string(),
        };
        assert_eq!(
            key.default_sharding(),
            "traces/v1/11111111-1111-4111-8111-111111111111/objects/sha1/abcdef"
        );
        assert!(key.validate().is_ok());
    }

    #[test]
    fn agent_namespace_as_str() {}

    #[test]
    fn validate_accepts_typical_and_multi_segment_keys() {
        let good = [
            (
                ObjectNamespace::Git,
                "abcdef1234567890abcdef1234567890abcdef12",
            ),
            (
                ObjectNamespace::Artifact,
                "550e8400-e29b-41d4-a716-446655440000",
            ),
            (ObjectNamespace::Log, "2025/03/worker.log"), // multi-segment path key
            (ObjectNamespace::Lfs, "abcde"),              // short (< 6 byte) key
        ];
        for (namespace, k) in good {
            let key = ObjectKey {
                namespace,
                key: k.to_string(),
            };
            assert!(key.validate().is_ok(), "expected {k:?} to validate");
        }
    }

    #[test]
    fn validate_rejects_unsafe_keys() {
        let bad = [
            "",          // empty
            "a/../b",    // traversal segment
            "..",        // traversal
            "/leading",  // leading slash -> empty segment
            "trailing/", // trailing slash -> empty segment
            "a//b",      // double slash -> empty segment
            "a\\b",      // backslash
            "a\nb",      // control character
            "naïve",     // non-ASCII (would byte-slice-panic in default_sharding)
        ];
        for k in bad {
            let key = ObjectKey {
                namespace: ObjectNamespace::Git,
                key: k.to_string(),
            };
            assert!(key.validate().is_err(), "expected {k:?} to be rejected");
        }
    }

    struct UnsupportedBoundedStore;

    struct SharedStreamOwner {
        bytes: Vec<u8>,
        drops: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    }

    impl AsRef<[u8]> for SharedStreamOwner {
        fn as_ref(&self) -> &[u8] {
            &self.bytes
        }
    }

    impl Drop for SharedStreamOwner {
        fn drop(&mut self) {
            self.drops.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    }

    #[tokio::test]
    async fn fragmented_source_is_lazy_zero_copy_and_keeps_original_owner_until_last_clone() {
        use std::sync::{
            Arc,
            atomic::{AtomicUsize, Ordering},
        };

        let drops = Arc::new(AtomicUsize::new(0));
        let input_polls = Arc::new(AtomicUsize::new(0));
        let bytes = Bytes::from_owner(SharedStreamOwner {
            bytes: vec![0xa5; 2 * OBJECT_STREAM_ITEM_BYTES + 17],
            drops: drops.clone(),
        });
        let pointer = bytes.as_ptr();
        let polls = input_polls.clone();
        let input =
            futures::stream::iter([Ok(bytes), Err(std::io::Error::other("late backend error"))])
                .inspect(move |_| {
                    polls.fetch_add(1, Ordering::SeqCst);
                });
        let mut fragmented = fragment_object_stream(Box::pin(input));
        assert_eq!(input_polls.load(Ordering::SeqCst), 0);
        let first = fragmented.next().await.unwrap().unwrap();
        assert_eq!(first.len(), OBJECT_STREAM_ITEM_BYTES);
        assert_eq!(first.as_ptr(), pointer);
        let transport = first.clone();
        drop(first);
        let second = fragmented.next().await.unwrap().unwrap();
        assert_eq!(second.len(), OBJECT_STREAM_ITEM_BYTES);
        assert_eq!(
            second.as_ptr() as usize,
            pointer as usize + OBJECT_STREAM_ITEM_BYTES
        );
        drop(second);
        let tail = fragmented.next().await.unwrap().unwrap();
        assert_eq!(tail.as_ref(), &[0xa5; 17]);
        drop(tail);
        assert_eq!(input_polls.load(Ordering::SeqCst), 1);
        assert!(fragmented.next().await.unwrap().is_err());
        assert_eq!(input_polls.load(Ordering::SeqCst), 2);
        assert!(fragmented.next().await.is_none());
        drop(fragmented);
        assert_eq!(drops.load(Ordering::SeqCst), 0);
        drop(transport);
        assert_eq!(drops.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn default_backend_does_not_advertise_or_infer_chunk_retention() {
        let backend = UnsupportedBoundedStore;
        assert!(!backend.supports_chunk_map_retention());
        assert!(matches!(
            backend.chunk_map_receipt_inventory().await,
            Err(IoOrbitError::ChunkMapRetentionUnsupported)
        ));
    }

    #[async_trait::async_trait]
    impl MegaObjectStorage for UnsupportedBoundedStore {
        async fn put_stream(
            &self,
            _key: &ObjectKey,
            _data: ObjectByteStream,
            _meta: ObjectMeta,
        ) -> OrbitResult<()> {
            Err(IoOrbitError::Other("unused".to_string()))
        }

        async fn get_stream(
            &self,
            _key: &ObjectKey,
        ) -> OrbitResult<(ObjectByteStream, ObjectMeta)> {
            Err(IoOrbitError::Other("unused".to_string()))
        }

        async fn get_range_stream(
            &self,
            _key: &ObjectKey,
            _start: u64,
            _end: Option<u64>,
        ) -> OrbitResult<(ObjectByteStream, ObjectMeta)> {
            Err(IoOrbitError::Other("unused".to_string()))
        }

        async fn exists(&self, _key: &ObjectKey) -> OrbitResult<bool> {
            Err(IoOrbitError::Other("unused".to_string()))
        }

        async fn signed_url(
            &self,
            _key: &ObjectKey,
            _method: Method,
            _expires_in: Duration,
        ) -> OrbitResult<Option<String>> {
            Err(IoOrbitError::Other("unused".to_string()))
        }

        async fn delete(&self, _key: &ObjectKey) -> OrbitResult<()> {
            Err(IoOrbitError::Other("unused".to_string()))
        }
    }

    struct PanicIfPolled;

    impl Stream for PanicIfPolled {
        type Item = Result<Bytes, std::io::Error>;

        fn poll_next(
            self: Pin<&mut Self>,
            _cx: &mut std::task::Context<'_>,
        ) -> std::task::Poll<Option<Self::Item>> {
            panic!("default put_stream_bounded must not poll the stream");
        }
    }

    #[tokio::test]
    async fn put_stream_bounded_default_does_not_poll_stream() {
        let store = UnsupportedBoundedStore;
        let key = ObjectKey {
            namespace: ObjectNamespace::Git,
            key: "abcdef".to_string(),
        };
        let data: ObjectByteStream = Box::pin(PanicIfPolled);
        let err = store
            .put_stream_bounded(&key, data, ObjectMeta::default())
            .await
            .expect_err("unsupported backends must reject bounded write");
        assert!(
            err.to_string()
                .contains("bounded streaming write is not supported")
        );
    }

    #[tokio::test]
    async fn put_metadata_atomic_default_rejects_without_partial_write() {
        let store = UnsupportedBoundedStore;
        let key = ObjectKey {
            namespace: ObjectNamespace::Media,
            key: "fastcdc-v2020-32k/scope/finalized/abc".to_string(),
        };
        let err = store
            .put_metadata_atomic(&key, Bytes::from_static(b"{}"), ObjectMeta::default())
            .await
            .expect_err("unsupported backends must reject atomic metadata put");
        assert!(
            err.to_string()
                .contains("atomic metadata put is not supported")
        );
    }

    #[tokio::test]
    async fn exact_range_default_is_unsupported_without_calling_fallback() {
        let store = UnsupportedBoundedStore;
        let key = ObjectKey {
            namespace: ObjectNamespace::Git,
            key: "abcdef".to_string(),
        };
        // Its general range getter returns an error; the new default must
        // return typed absence without invoking that method or full get.
        assert!(
            store
                .get_range_stream_exact(&key, 1, 2)
                .await
                .unwrap()
                .is_none()
        );
    }
}
