//! In-repo sequential, bounded, streaming zlib Git packfile v2 encoder
//! for `RepoHandler::incremental_pack_reported` (plan-20260920 `OX-12`,
//! `OX-178`, `OX-151`, `OX-27`).
//!
//! Design guarantees (ADR-OX-02):
//! - Never delegates to pinned `git-internal::PackEncoder` (which batches
//!   >=1000 entries and accumulates full compressed `Vec<u8>` per object).
//! - Holds at most one owned `Entry` at a time (`peak_active_entries <= 1`);
//!   the entry's raw payload (`Entry.data`, up to 64 MiB) remains accounted
//!   under the caller's `BlobBudget` (1 GiB aggregate) until the `BudgetedEntry`
//!   is dropped after compression completes (or on cancel).
//! - Streams raw `Entry.data` in slices through `flate2::Compress` directly
//!   into fixed-size 16 KiB output windows without constructing a full-object
//!   compressed buffer.
//! - Tracks encoder-owned scratch, zlib compression state, and un-enqueued
//!   output window bytes under a strict peak cap (`PACK_MAX_ENCODE_BYTES` =
//!   4 MiB by default). Any over-budget reservation fails closed with
//!   `PackStreamError::Encode` *before* allocating.
//! - Every chunk enqueued to the downstream output channel (`stream_tx`) is
//!   strictly `<= PACK_OUTPUT_WINDOW_BYTES` (16 KiB).
//! - Cancellation or downstream closure stops enqueueing immediately and
//!   releases all encoder-owned scratch reservations via RAII.

use std::sync::{
    Arc,
    atomic::{AtomicUsize, Ordering},
};

use blake3::Hasher as Blake3Hasher;
use bytes::Bytes;
use flate2::{Compress, Compression, FlushCompress, Status};
use git_internal::{
    hash::{HashKind, ObjectHash},
    internal::{metadata::EntryMeta, object::types::ObjectType, pack::entry::Entry},
};
use sha1::Sha1;
use sha2::{Digest, Sha256};
use tokio::sync::{Mutex, Notify, mpsc};
use tokio_util::sync::CancellationToken;

use crate::ceres::{github_sync::send_pack::PACK_WRITE_WINDOW, pack::PackStreamError};

/// Default Q6b per-blob payload cap (64 MiB).
pub const PACK_MAX_BLOB_BYTES: usize = 64 * 1024 * 1024;
/// Default Q6b aggregate in-flight blob bytes across fold + entry queue + encoder (1 GiB).
pub const PACK_MAX_INFLIGHT_BLOB_BYTES: usize = 16 * PACK_MAX_BLOB_BYTES;
/// Default Q6b reported entry queue slots (matches fold concurrency).
pub const PACK_ENTRY_QUEUE_SLOTS: usize = 16;
/// Default Q6b reported blob fold concurrency cap.
pub const PACK_FOLD_CONCURRENCY: usize = 16;
/// Default Q6b reported output channel slot cap (64 × 16 KiB = 1 MiB).
pub const PACK_OUTPUT_QUEUE_SLOTS: usize = 64;
/// Default Q6b max output chunk size enqueued to `stream_tx` (16 KiB).
pub const PACK_OUTPUT_WINDOW_BYTES: usize = PACK_WRITE_WINDOW;
/// Default Q6b max resident bytes in output channel (1 MiB).
pub const PACK_MAX_OUTPUT_RESIDENT_BYTES: usize =
    PACK_OUTPUT_QUEUE_SLOTS * PACK_OUTPUT_WINDOW_BYTES;
/// Default Q6b encoder peak scratch + compression state + un-enqueued output cap (4 MiB).
pub const PACK_MAX_ENCODE_BYTES: usize = 4 * 1024 * 1024;

/// Conservative accounting estimate for one `flate2::Compress` zlib deflate state (~256 KiB).
const ZLIB_STATE_ESTIMATE_BYTES: usize = 256 * 1024;
/// Conservative accounting estimate for the running pack trailer hasher state.
const HASHER_STATE_ESTIMATE_BYTES: usize = 1024;
/// Input slice fed into `flate2::Compress::compress` per step (no heap copy).
const COMPRESS_INPUT_SLICE_BYTES: usize = 16 * 1024;
/// Maximum encoded length of a Git pack object header varint (1 + ceil((64-4)/7) = 10 bytes).
const MAX_OBJECT_HEADER_BYTES: usize = 16;

/// Shared aggregate + per-blob raw payload credit pool (Q6b `OX-27`).
///
/// Credits acquired while folding a blob move inside [`BudgetedEntry`] through
/// the bounded entry queue and into [`BoundedPackEncoder`], and are released
/// only when the `BudgetedEntry` is dropped.
#[derive(Debug)]
pub struct BlobBudget {
    per_blob_limit: usize,
    aggregate_limit: usize,
    state: Mutex<BlobBudgetState>,
    notify: Notify,
}

#[derive(Debug)]
struct BlobBudgetState {
    current_bytes: usize,
    peak_bytes: usize,
    fold_bytes: usize,
    post_fold_bytes: usize,
    active_folds: usize,
    waiting_folds: usize,
}

impl BlobBudget {
    pub fn new(per_blob_limit: usize, aggregate_limit: usize) -> Arc<Self> {
        Arc::new(Self {
            per_blob_limit,
            aggregate_limit,
            state: Mutex::new(BlobBudgetState {
                current_bytes: 0,
                peak_bytes: 0,
                fold_bytes: 0,
                post_fold_bytes: 0,
                active_folds: 0,
                waiting_folds: 0,
            }),
            notify: Notify::new(),
        })
    }

    pub fn default_q6b() -> Arc<Self> {
        Self::new(PACK_MAX_BLOB_BYTES, PACK_MAX_INFLIGHT_BLOB_BYTES)
    }

    pub fn per_blob_limit(&self) -> usize {
        self.per_blob_limit
    }

    pub fn aggregate_limit(&self) -> usize {
        self.aggregate_limit
    }

    pub async fn current_bytes(&self) -> usize {
        self.state.lock().await.current_bytes
    }

    pub async fn peak_bytes(&self) -> usize {
        self.state.lock().await.peak_bytes
    }

    /// Begin accounting for one blob fold.
    pub async fn begin_fold(self: &Arc<Self>) -> BlobCredit {
        {
            let mut st = self.state.lock().await;
            st.active_folds = st.active_folds.saturating_add(1);
        }
        BlobCredit {
            budget: Arc::clone(self),
            bytes: 0,
            in_fold: true,
        }
    }

    /// Try to acquire a credit directly for an already-materialized blob payload
    /// (e.g. unit tests verifying cross-stage ownership handoff).
    pub async fn acquire_direct(
        self: &Arc<Self>,
        bytes: usize,
        cancel: &CancellationToken,
    ) -> Result<BlobCredit, PackStreamError> {
        let mut credit = self.begin_fold().await;
        credit.grow(bytes, cancel).await?;
        credit.mark_post_fold().await;
        Ok(credit)
    }
}

/// Owned byte credit token held by a blob across fold → entry queue → encoder.
///
/// Released back to [`BlobBudget`] only when dropped.
#[derive(Debug)]
pub struct BlobCredit {
    budget: Arc<BlobBudget>,
    bytes: usize,
    in_fold: bool,
}

impl BlobCredit {
    pub fn bytes(&self) -> usize {
        self.bytes
    }

    /// Reserve `additional` bytes for the current blob, enforcing both the
    /// per-blob limit and the aggregate in-flight cap (awaiting encoder drain
    /// when aggregate capacity is temporarily saturated).
    pub async fn grow(
        &mut self,
        additional: usize,
        cancel: &CancellationToken,
    ) -> Result<(), PackStreamError> {
        if additional == 0 {
            return Ok(());
        }
        let next_blob_bytes = self.bytes.checked_add(additional).ok_or_else(|| {
            PackStreamError::Encode("blob payload size overflowed usize".to_string())
        })?;
        if next_blob_bytes > self.budget.per_blob_limit {
            return Err(PackStreamError::Encode(format!(
                "blob payload {next_blob_bytes} bytes exceeds per-blob cap {} bytes",
                self.budget.per_blob_limit
            )));
        }
        if additional > self.budget.aggregate_limit {
            return Err(PackStreamError::Encode(format!(
                "blob chunk {additional} bytes exceeds aggregate cap {} bytes",
                self.budget.aggregate_limit
            )));
        }

        loop {
            if cancel.is_cancelled() {
                return Err(PackStreamError::Canceled(
                    "blob budget reservation canceled".to_string(),
                ));
            }
            let notified = {
                let mut st = self.budget.state.lock().await;
                if let Some(next_total) = st.current_bytes.checked_add(additional)
                    && next_total <= self.budget.aggregate_limit
                {
                    st.current_bytes = next_total;
                    if next_total > st.peak_bytes {
                        st.peak_bytes = next_total;
                    }
                    if self.in_fold {
                        st.fold_bytes = st.fold_bytes.saturating_add(additional);
                    } else {
                        st.post_fold_bytes = st.post_fold_bytes.saturating_add(additional);
                    }
                    self.bytes = next_blob_bytes;
                    return Ok(());
                }
                // Avoid deadlock if every active fold is waiting on memory and
                // nothing is queued or encoding that could drain.
                if self.in_fold
                    && st.post_fold_bytes == 0
                    && st.waiting_folds.saturating_add(1) >= st.active_folds
                {
                    return Err(PackStreamError::Encode(format!(
                        "aggregate in-flight blob budget {} bytes exhausted across active folds",
                        self.budget.aggregate_limit
                    )));
                }
                st.waiting_folds = st.waiting_folds.saturating_add(1);
                self.budget.notify.notified()
            };

            let waiter_guard = WaitingFoldDecrement {
                budget: &self.budget,
                armed: true,
            };
            tokio::select! {
                _ = cancel.cancelled() => {
                    waiter_guard.disarm().await;
                    return Err(PackStreamError::Canceled(
                        "blob budget wait canceled".to_string(),
                    ));
                }
                _ = notified => {
                    waiter_guard.disarm().await;
                }
            }
        }
    }

    /// Transition accounting from the active-fold stage to the queued/encoder stage
    /// without releasing or resetting the credit.
    pub async fn mark_post_fold(&mut self) {
        if self.in_fold {
            let mut st = self.budget.state.lock().await;
            st.fold_bytes = st.fold_bytes.saturating_sub(self.bytes);
            st.post_fold_bytes = st.post_fold_bytes.saturating_add(self.bytes);
            st.active_folds = st.active_folds.saturating_sub(1);
            self.in_fold = false;
            self.budget.notify.notify_waiters();
        }
    }
}

struct WaitingFoldDecrement<'a> {
    budget: &'a Arc<BlobBudget>,
    armed: bool,
}

impl<'a> WaitingFoldDecrement<'a> {
    async fn disarm(mut self) {
        self.armed = false;
        let mut st = self.budget.state.lock().await;
        st.waiting_folds = st.waiting_folds.saturating_sub(1);
    }
}

impl Drop for WaitingFoldDecrement<'_> {
    fn drop(&mut self) {
        if self.armed {
            let budget = Arc::clone(self.budget);
            if let Ok(mut st) = budget.state.try_lock() {
                st.waiting_folds = st.waiting_folds.saturating_sub(1);
            } else if let Ok(handle) = tokio::runtime::Handle::try_current() {
                handle.spawn(async move {
                    let mut st = budget.state.lock().await;
                    st.waiting_folds = st.waiting_folds.saturating_sub(1);
                });
            }
        }
    }
}

impl Drop for BlobCredit {
    fn drop(&mut self) {
        let bytes = self.bytes;
        let in_fold = self.in_fold;
        if bytes == 0 && !in_fold {
            return;
        }
        if let Ok(mut st) = self.budget.state.try_lock() {
            st.current_bytes = st.current_bytes.saturating_sub(bytes);
            if in_fold {
                st.fold_bytes = st.fold_bytes.saturating_sub(bytes);
                st.active_folds = st.active_folds.saturating_sub(1);
            } else {
                st.post_fold_bytes = st.post_fold_bytes.saturating_sub(bytes);
            }
            self.budget.notify.notify_waiters();
        } else {
            // Fallback when contended: update asynchronously so Drop never blocks.
            let budget = Arc::clone(&self.budget);
            if let Ok(handle) = tokio::runtime::Handle::try_current() {
                handle.spawn(async move {
                    let mut st = budget.state.lock().await;
                    st.current_bytes = st.current_bytes.saturating_sub(bytes);
                    if in_fold {
                        st.fold_bytes = st.fold_bytes.saturating_sub(bytes);
                        st.active_folds = st.active_folds.saturating_sub(1);
                    } else {
                        st.post_fold_bytes = st.post_fold_bytes.saturating_sub(bytes);
                    }
                    budget.notify.notify_waiters();
                });
            }
        }
    }
}

/// Entry paired with its metadata and optional raw-blob credit token.
///
/// The raw `entry.data` buffer is moved (never cloned) from fold → queue →
/// encoder, and `_blob_credit` is dropped only after the encoder finishes with
/// `entry`.
#[derive(Debug)]
pub struct BudgetedEntry {
    pub entry: Entry,
    pub meta: EntryMeta,
    pub _blob_credit: Option<BlobCredit>,
}

impl BudgetedEntry {
    pub fn unbudgeted(entry: Entry, meta: EntryMeta) -> Self {
        Self {
            entry,
            meta,
            _blob_credit: None,
        }
    }

    pub fn with_credit(entry: Entry, meta: EntryMeta, credit: BlobCredit) -> Self {
        Self {
            entry,
            meta,
            _blob_credit: Some(credit),
        }
    }
}

/// Peak scratch + compression state + un-enqueued output tracker (Q6b `OX-178`).
///
/// Explicitly excludes the caller-owned input `Entry.data` (tracked by
/// [`BlobBudget`]) and already-enqueued output windows (tracked by `stream_tx`
/// 64 × 16 KiB = 1 MiB).
#[derive(Debug)]
pub struct EncodeBudgetTracker {
    limit_bytes: usize,
    current_bytes: AtomicUsize,
    peak_bytes: AtomicUsize,
    active_entries: AtomicUsize,
    peak_active_entries: AtomicUsize,
    enqueued_chunks: AtomicUsize,
    enqueued_bytes: AtomicUsize,
    max_chunk_bytes: AtomicUsize,
}

impl EncodeBudgetTracker {
    pub fn new(limit_bytes: usize) -> Arc<Self> {
        Arc::new(Self {
            limit_bytes,
            current_bytes: AtomicUsize::new(0),
            peak_bytes: AtomicUsize::new(0),
            active_entries: AtomicUsize::new(0),
            peak_active_entries: AtomicUsize::new(0),
            enqueued_chunks: AtomicUsize::new(0),
            enqueued_bytes: AtomicUsize::new(0),
            max_chunk_bytes: AtomicUsize::new(0),
        })
    }

    pub fn default_q6b() -> Arc<Self> {
        Self::new(PACK_MAX_ENCODE_BYTES)
    }

    pub fn limit_bytes(&self) -> usize {
        self.limit_bytes
    }

    pub fn current_bytes(&self) -> usize {
        self.current_bytes.load(Ordering::SeqCst)
    }

    pub fn peak_bytes(&self) -> usize {
        self.peak_bytes.load(Ordering::SeqCst)
    }

    pub fn active_entries(&self) -> usize {
        self.active_entries.load(Ordering::SeqCst)
    }

    pub fn peak_active_entries(&self) -> usize {
        self.peak_active_entries.load(Ordering::SeqCst)
    }

    pub fn enqueued_chunks(&self) -> usize {
        self.enqueued_chunks.load(Ordering::SeqCst)
    }

    pub fn enqueued_bytes(&self) -> usize {
        self.enqueued_bytes.load(Ordering::SeqCst)
    }

    pub fn max_chunk_bytes(&self) -> usize {
        self.max_chunk_bytes.load(Ordering::SeqCst)
    }

    /// Reserve `bytes` of encoder-owned scratch/state **before** allocating.
    /// Returns `PackStreamError::Encode` without mutating current or peak if
    /// `current + bytes > limit_bytes`.
    pub fn reserve(self: &Arc<Self>, bytes: usize) -> Result<EncodeBudgetLease, PackStreamError> {
        loop {
            let cur = self.current_bytes.load(Ordering::SeqCst);
            let next = cur.checked_add(bytes).ok_or_else(|| {
                PackStreamError::Encode("encoder scratch budget overflow".to_string())
            })?;
            if next > self.limit_bytes {
                return Err(PackStreamError::Encode(format!(
                    "encoder scratch reservation ({cur} + {bytes} = {next} bytes) exceeds limit {} bytes",
                    self.limit_bytes
                )));
            }
            if self
                .current_bytes
                .compare_exchange(cur, next, Ordering::SeqCst, Ordering::SeqCst)
                .is_ok()
            {
                self.peak_bytes.fetch_max(next, Ordering::SeqCst);
                return Ok(EncodeBudgetLease {
                    tracker: Arc::clone(self),
                    bytes,
                });
            }
        }
    }

    fn begin_entry(self: &Arc<Self>) -> ActiveEntryGuard {
        let next = self.active_entries.fetch_add(1, Ordering::SeqCst) + 1;
        self.peak_active_entries.fetch_max(next, Ordering::SeqCst);
        ActiveEntryGuard {
            tracker: Arc::clone(self),
        }
    }

    fn record_enqueued(&self, len: usize) {
        self.enqueued_chunks.fetch_add(1, Ordering::SeqCst);
        self.enqueued_bytes.fetch_add(len, Ordering::SeqCst);
        self.max_chunk_bytes.fetch_max(len, Ordering::SeqCst);
    }
}

/// RAII lease releasing encoder-owned scratch accounting on drop.
#[derive(Debug)]
pub struct EncodeBudgetLease {
    tracker: Arc<EncodeBudgetTracker>,
    bytes: usize,
}

impl Drop for EncodeBudgetLease {
    fn drop(&mut self) {
        self.tracker
            .current_bytes
            .fetch_sub(self.bytes, Ordering::SeqCst);
    }
}

struct ActiveEntryGuard {
    tracker: Arc<EncodeBudgetTracker>,
}

impl Drop for ActiveEntryGuard {
    fn drop(&mut self) {
        self.tracker.active_entries.fetch_sub(1, Ordering::SeqCst);
    }
}

/// Completion proof returned by [`BoundedPackEncoder::encode`] only after the
/// final pack trailer has been flushed into `stream_tx`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BoundedEncodeCompletion {
    pub trailer: ObjectHash,
    pub encoded_objects: usize,
    pub total_bytes: usize,
    pub trailer_written: bool,
}

/// Running packfile trailer hasher supporting SHA-1, SHA-256, and BLAKE3.
enum PackHasher {
    Sha1(Sha1),
    Sha256(Sha256),
    Blake3(Box<Blake3Hasher>),
}

impl PackHasher {
    fn new(kind: HashKind) -> Self {
        match kind {
            HashKind::Sha1 => Self::Sha1(Sha1::new()),
            HashKind::Sha256 => Self::Sha256(Sha256::new()),
            HashKind::Blake3 => Self::Blake3(Box::new(Blake3Hasher::new())),
        }
    }

    fn update(&mut self, data: &[u8]) {
        match self {
            Self::Sha1(h) => h.update(data),
            Self::Sha256(h) => h.update(data),
            Self::Blake3(h) => {
                h.update(data);
            }
        }
    }

    fn finalize(self, kind: HashKind) -> Result<(ObjectHash, Vec<u8>), PackStreamError> {
        let digest: Vec<u8> = match self {
            Self::Sha1(h) => h.finalize().to_vec(),
            Self::Sha256(h) => h.finalize().to_vec(),
            Self::Blake3(h) => h.finalize().as_bytes().to_vec(),
        };
        let hash = ObjectHash::from_bytes_for_kind(kind, &digest).map_err(|e| {
            PackStreamError::Encode(format!("failed to build pack trailer hash: {e}"))
        })?;
        Ok((hash, digest))
    }
}

/// Observer callback invoked when the encoder starts processing an entry (tests only).
#[cfg(test)]
pub(crate) type EntryStartObserver = Arc<dyn Fn(&BudgetedEntry) + Send + Sync>;

/// Sequential, no-delta, streaming zlib packfile v2 encoder.
pub struct BoundedPackEncoder {
    hash_kind: HashKind,
    expected_objects: usize,
    window_size: usize,
    tracker: Arc<EncodeBudgetTracker>,
    #[cfg(test)]
    extra_reserve_bytes: usize,
    #[cfg(test)]
    on_entry_start: Option<EntryStartObserver>,
}

impl BoundedPackEncoder {
    pub fn new(
        hash_kind: HashKind,
        expected_objects: usize,
        tracker: Arc<EncodeBudgetTracker>,
    ) -> Self {
        Self {
            hash_kind,
            expected_objects,
            window_size: PACK_OUTPUT_WINDOW_BYTES,
            tracker,
            #[cfg(test)]
            extra_reserve_bytes: 0,
            #[cfg(test)]
            on_entry_start: None,
        }
    }

    #[cfg(test)]
    pub(crate) fn with_extra_reserve(mut self, bytes: usize) -> Self {
        self.extra_reserve_bytes = bytes;
        self
    }

    #[cfg(test)]
    pub(crate) fn with_entry_observer(mut self, observer: EntryStartObserver) -> Self {
        self.on_entry_start = Some(observer);
        self
    }

    /// Encode entries from `entry_rx` sequentially and emit `<= window_size`
    /// pack windows onto `stream_tx`.
    ///
    /// Returns [`BoundedEncodeCompletion`] with `trailer_written == true` only
    /// after all `expected_objects` entries and the trailer hash have been
    /// enqueued to `stream_tx`.
    pub async fn encode(
        self,
        mut entry_rx: mpsc::Receiver<BudgetedEntry>,
        stream_tx: mpsc::Sender<Result<Bytes, PackStreamError>>,
        cancel: CancellationToken,
    ) -> Result<BoundedEncodeCompletion, PackStreamError> {
        let obj_count_u32 = u32::try_from(self.expected_objects).map_err(|_| {
            PackStreamError::Encode(format!(
                "pack object count {} exceeds u32::MAX",
                self.expected_objects
            ))
        })?;

        if self.window_size == 0 || self.window_size > PACK_OUTPUT_WINDOW_BYTES {
            return Err(PackStreamError::Encode(format!(
                "invalid pack output window size {}",
                self.window_size
            )));
        }

        // Reserve all encoder-owned scratch/state up front *before* allocating.
        let _hasher_lease = self.tracker.reserve(HASHER_STATE_ESTIMATE_BYTES)?;
        let _zlib_lease = self.tracker.reserve(ZLIB_STATE_ESTIMATE_BYTES)?;
        let _compress_buf_lease = self.tracker.reserve(self.window_size)?;
        let _pending_out_lease = self.tracker.reserve(self.window_size)?;
        #[cfg(test)]
        let _extra_lease = if self.extra_reserve_bytes > 0 {
            Some(self.tracker.reserve(self.extra_reserve_bytes)?)
        } else {
            None
        };

        let mut hasher = PackHasher::new(self.hash_kind);
        let mut compressor = Compress::new(Compression::default(), true);
        let mut compress_buf = vec![0u8; self.window_size];
        let mut pending_out = Vec::with_capacity(self.window_size);
        let mut total_bytes: usize = 0;

        // 1. Pack header: "PACK" + version 2 (BE u32) + object count (BE u32).
        let mut header = [0u8; 12];
        header[0..4].copy_from_slice(b"PACK");
        header[4..8].copy_from_slice(&2u32.to_be_bytes());
        header[8..12].copy_from_slice(&obj_count_u32.to_be_bytes());
        write_hashed_bytes(
            &header,
            &mut hasher,
            &mut pending_out,
            self.window_size,
            &stream_tx,
            &cancel,
            &self.tracker,
            &mut total_bytes,
        )
        .await?;

        // 2. Encode each entry one at a time; drop each entry before receiving the next.
        let mut encoded_objects: usize = 0;
        loop {
            let next_entry = tokio::select! {
                biased;
                _ = cancel.cancelled() => {
                    return Err(PackStreamError::Canceled(
                        "pack encoder canceled while waiting for entry".to_string(),
                    ));
                }
                maybe = entry_rx.recv() => maybe,
            };

            let Some(budgeted) = next_entry else {
                break;
            };

            let _entry_guard = self.tracker.begin_entry();
            #[cfg(test)]
            if let Some(ref obs) = self.on_entry_start {
                obs(&budgeted);
            }

            if budgeted.entry.hash.kind() != self.hash_kind {
                return Err(PackStreamError::Encode(format!(
                    "entry {} hash kind {:?} does not match pack hash kind {:?}",
                    budgeted.entry.hash,
                    budgeted.entry.hash.kind(),
                    self.hash_kind
                )));
            }

            if encoded_objects >= self.expected_objects {
                return Err(PackStreamError::Encode(format!(
                    "received more entries than declared pack object count {}",
                    self.expected_objects
                )));
            }

            let obj_type_bits = pack_object_type_bits(budgeted.entry.obj_type)?;
            let mut obj_header = [0u8; MAX_OBJECT_HEADER_BYTES];
            let obj_header_len =
                encode_object_header(obj_type_bits, budgeted.entry.data.len(), &mut obj_header);
            write_hashed_bytes(
                &obj_header[..obj_header_len],
                &mut hasher,
                &mut pending_out,
                self.window_size,
                &stream_tx,
                &cancel,
                &self.tracker,
                &mut total_bytes,
            )
            .await?;

            // Stream-compress entry.data directly from slices without allocating
            // a full-object compressed buffer.
            compressor.reset();
            let data = budgeted.entry.data.as_slice();
            let mut in_offset: usize = 0;

            loop {
                if cancel.is_cancelled() {
                    return Err(PackStreamError::Canceled(
                        "pack encoder canceled during zlib compression".to_string(),
                    ));
                }
                let remaining = &data[in_offset..];
                let slice_len = remaining.len().min(COMPRESS_INPUT_SLICE_BYTES);
                let slice = &remaining[..slice_len];
                let is_last = in_offset + slice_len == data.len();
                let flush = if is_last {
                    FlushCompress::Finish
                } else {
                    FlushCompress::None
                };

                let before_in = compressor.total_in();
                let before_out = compressor.total_out();
                let status = compressor
                    .compress(slice, &mut compress_buf, flush)
                    .map_err(|e| PackStreamError::Encode(format!("zlib compress failed: {e}")))?;
                let consumed = (compressor.total_in() - before_in) as usize;
                let produced = (compressor.total_out() - before_out) as usize;
                in_offset += consumed;

                if produced > 0 {
                    write_hashed_bytes(
                        &compress_buf[..produced],
                        &mut hasher,
                        &mut pending_out,
                        self.window_size,
                        &stream_tx,
                        &cancel,
                        &self.tracker,
                        &mut total_bytes,
                    )
                    .await?;
                }

                match status {
                    Status::StreamEnd => break,
                    Status::Ok => {
                        if !is_last && consumed == 0 && produced == 0 {
                            return Err(PackStreamError::Encode(
                                "zlib compressor made no progress".to_string(),
                            ));
                        }
                    }
                    Status::BufError => {
                        if produced == 0 && consumed == 0 && is_last {
                            return Err(PackStreamError::Encode(
                                "zlib compressor stalled on finish".to_string(),
                            ));
                        }
                    }
                }
            }

            encoded_objects += 1;
            // Explicitly drop the owned entry (and its BlobCredit) before awaiting the next one.
            drop(budgeted);
            drop(_entry_guard);
        }

        if encoded_objects != self.expected_objects {
            return Err(PackStreamError::Encode(format!(
                "pack object count mismatch: header declared {}, encoded {}",
                self.expected_objects, encoded_objects
            )));
        }

        // 3. Trailer hash (not hashed into itself).
        let (trailer, trailer_bytes) = hasher.finalize(self.hash_kind)?;
        write_raw_bytes(
            &trailer_bytes,
            &mut pending_out,
            self.window_size,
            &stream_tx,
            &cancel,
            &self.tracker,
            &mut total_bytes,
        )
        .await?;

        // 4. Flush any final bytes (< window_size) so the trailer is fully enqueued.
        if !pending_out.is_empty() {
            let unqueued_lease = self.tracker.reserve(pending_out.len())?;
            let chunk = Bytes::copy_from_slice(&pending_out);
            pending_out.clear();
            let send_res = send_window(&stream_tx, chunk, &cancel, &self.tracker).await;
            drop(unqueued_lease);
            send_res?;
        }

        Ok(BoundedEncodeCompletion {
            trailer,
            encoded_objects,
            total_bytes,
            trailer_written: true,
        })
    }
}

fn pack_object_type_bits(obj_type: ObjectType) -> Result<u8, PackStreamError> {
    match obj_type {
        ObjectType::Commit => Ok(1),
        ObjectType::Tree => Ok(2),
        ObjectType::Blob => Ok(3),
        ObjectType::Tag => Ok(4),
        other => Err(PackStreamError::Encode(format!(
            "bounded no-delta encoder does not support object type {other:?}"
        ))),
    }
}

fn encode_object_header(
    type_bits: u8,
    mut size: usize,
    out: &mut [u8; MAX_OBJECT_HEADER_BYTES],
) -> usize {
    let mut first = ((type_bits & 0x07) << 4) | ((size & 0x0f) as u8);
    size >>= 4;
    let mut idx = 0;
    if size > 0 {
        first |= 0x80;
    }
    out[idx] = first;
    idx += 1;
    while size > 0 {
        let mut byte = (size & 0x7f) as u8;
        size >>= 7;
        if size > 0 {
            byte |= 0x80;
        }
        out[idx] = byte;
        idx += 1;
    }
    idx
}

#[allow(clippy::too_many_arguments)]
async fn write_hashed_bytes(
    bytes: &[u8],
    hasher: &mut PackHasher,
    pending_out: &mut Vec<u8>,
    window_size: usize,
    stream_tx: &mpsc::Sender<Result<Bytes, PackStreamError>>,
    cancel: &CancellationToken,
    tracker: &Arc<EncodeBudgetTracker>,
    total_bytes: &mut usize,
) -> Result<(), PackStreamError> {
    hasher.update(bytes);
    write_raw_bytes(
        bytes,
        pending_out,
        window_size,
        stream_tx,
        cancel,
        tracker,
        total_bytes,
    )
    .await
}

async fn write_raw_bytes(
    mut bytes: &[u8],
    pending_out: &mut Vec<u8>,
    window_size: usize,
    stream_tx: &mpsc::Sender<Result<Bytes, PackStreamError>>,
    cancel: &CancellationToken,
    tracker: &Arc<EncodeBudgetTracker>,
    total_bytes: &mut usize,
) -> Result<(), PackStreamError> {
    while !bytes.is_empty() {
        let space = window_size - pending_out.len();
        let take = bytes.len().min(space);
        pending_out.extend_from_slice(&bytes[..take]);
        bytes = &bytes[take..];
        *total_bytes = total_bytes.saturating_add(take);
        if pending_out.len() == window_size {
            let unqueued_lease = tracker.reserve(pending_out.len())?;
            let chunk = Bytes::copy_from_slice(pending_out);
            pending_out.clear();
            let send_res = send_window(stream_tx, chunk, cancel, tracker).await;
            drop(unqueued_lease);
            send_res?;
        }
    }
    Ok(())
}

async fn send_window(
    stream_tx: &mpsc::Sender<Result<Bytes, PackStreamError>>,
    chunk: Bytes,
    cancel: &CancellationToken,
    tracker: &EncodeBudgetTracker,
) -> Result<(), PackStreamError> {
    let chunk_len = chunk.len();
    tokio::select! {
        biased;
        _ = cancel.cancelled() => {
            Err(PackStreamError::Canceled(
                "pack encoder canceled while sending output window".to_string(),
            ))
        }
        res = stream_tx.send(Ok(chunk)) => {
            match res {
                Ok(()) => {
                    tracker.record_enqueued(chunk_len);
                    Ok(())
                }
                Err(_) => Err(PackStreamError::Canceled(
                    "pack output receiver closed".to_string(),
                )),
            }
        }
    }
}
