use std::{
    collections::{HashMap, HashSet},
    pin::Pin,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    task::{Context, Poll},
    time::Instant,
};

use async_trait::async_trait;
use bytes::Bytes;
use futures::{FutureExt, Stream, TryStreamExt, future::join_all};
use git_internal::{
    errors::GitError,
    hash::{HashKind, ObjectHash},
    internal::{
        metadata::{EntryMeta, MetaAttached},
        object::{
            blob::Blob,
            tree::{Tree, TreeItemMode},
        },
        pack::{Pack, entry::Entry},
    },
};
use tokio::sync::{Semaphore, mpsc::UnboundedReceiver};
use tokio_stream::wrappers::ReceiverStream;
use tokio_util::sync::CancellationToken;

use crate::{
    ceres::protocol::import_refs::{RefCommand, Refs},
    common::errors::{MegaError, ProtocolError},
    config::PackConfig,
};
#[rustfmt::skip]
use crate::orbit_api::{error::IoOrbitError, object_storage::MultiObjectByteStream};

pub mod api_tip_lander;
pub mod bounded_encoder;
#[cfg(any(target_os = "linux", test))]
mod cgroup_mem;
pub mod import_repo;
pub mod materialize;
pub mod monorepo;
pub mod path_policy;
pub mod push_chain;
pub mod traces_repo;
pub mod trunk_provenance;
pub mod view_repo;

/// Closed error taxonomy for [`ReportedPackStream`] (plan-20260920 Q6a `OX-65`).
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum PackStreamError {
    #[error("pack storage error: {0}")]
    Storage(String),
    #[error("pack encode error: {0}")]
    Encode(String),
    #[error("pack stream canceled: {0}")]
    Canceled(String),
    #[error("pack protocol error: {0}")]
    Protocol(String),
}

/// Bounded pack byte stream with explicit terminal error reporting and
/// drop-triggered producer/encoder cancellation (plan-20260920 Q6a `OX-65`,
/// `OX-02`, `OX-33`).
///
/// Contract:
/// - `Some(Ok(chunk))` carries a pack window (`<= 16 KiB`).
/// - `Some(Err(err))` is terminal: no further chunks are emitted after it.
/// - `None` indicates clean completion only after pack trailer write, producer
///   completion, and encoder join have all succeeded.
/// - Dropping the stream cancels the underlying [`CancellationToken`], stopping
///   both the walker/blob-folder and the encoder without panicking.
pub struct ReportedPackStream {
    rx: tokio::sync::mpsc::Receiver<Result<Bytes, PackStreamError>>,
    cancel: CancellationToken,
    terminated: bool,
    coordinator_handle: Option<tokio::task::JoinHandle<()>>,
}

impl std::fmt::Debug for ReportedPackStream {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ReportedPackStream")
            .field("terminated", &self.terminated)
            .field("canceled", &self.cancel.is_cancelled())
            .finish()
    }
}

impl ReportedPackStream {
    pub(crate) fn new(
        rx: tokio::sync::mpsc::Receiver<Result<Bytes, PackStreamError>>,
        cancel: CancellationToken,
        coordinator_handle: Option<tokio::task::JoinHandle<()>>,
    ) -> Self {
        Self {
            rx,
            cancel,
            terminated: false,
            coordinator_handle,
        }
    }

    /// Explicitly cancel the underlying producer and encoder tasks.
    pub fn cancel(&self) {
        self.cancel.cancel();
    }

    /// Cancel the stream and await bounded completion of the producer/encoder
    /// coordinator task.
    pub async fn cancel_and_join(mut self) {
        self.cancel.cancel();
        self.rx.close();
        if let Some(handle) = self.coordinator_handle.take() {
            let _ = handle.await;
        }
    }

    /// Detach the coordinator `JoinHandle` so tests can verify that dropping
    /// the stream itself triggers bounded child cancellation and join.
    #[cfg(test)]
    pub(crate) fn take_coordinator_handle(&mut self) -> Option<tokio::task::JoinHandle<()>> {
        self.coordinator_handle.take()
    }
}

impl Stream for ReportedPackStream {
    type Item = Result<Bytes, PackStreamError>;

    fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        if self.terminated {
            return Poll::Ready(None);
        }
        match self.rx.poll_recv(cx) {
            Poll::Ready(Some(Ok(bytes))) => Poll::Ready(Some(Ok(bytes))),
            Poll::Ready(Some(Err(err))) => {
                self.terminated = true;
                self.cancel.cancel();
                self.rx.close();
                Poll::Ready(Some(Err(err)))
            }
            Poll::Ready(None) => {
                self.terminated = true;
                Poll::Ready(None)
            }
            Poll::Pending => Poll::Pending,
        }
    }
}

impl Drop for ReportedPackStream {
    fn drop(&mut self) {
        self.cancel.cancel();
        self.rx.close();
    }
}

/// Upload-pack options passed to [`RepoHandler::pack_with_options`].
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct FetchPackOptions {
    pub deepen_depth: Option<u32>,
    pub deepen_relative: bool,
    pub filter_spec: Option<String>,
    pub include_tag: bool,
}

/// Convert a storage error into a `GitError` that keeps its status class.
///
/// The pack trait returns `GitError`, which has no typed variant for traces
/// failures, so a read timeout would otherwise be flattened into a 400 by the
/// protocol layer. The stable code is carried in the message and restored by
/// [`protocol_error_from_pack`].
pub(crate) fn pack_error_from_mega(error: &MegaError) -> GitError {
    use crate::common::errors::TracesError;
    let message = match error {
        MegaError::Db(_) => format!("[code:503] query_timeout: {error}"),
        MegaError::Traces(TracesError::QueryTimeout) => {
            format!("[code:503] query_timeout: {error}")
        }
        MegaError::Traces(TracesError::ResponseBudget) => {
            format!("[code:413] response_budget: {error}")
        }
        MegaError::Traces(TracesError::UnknownScope) => {
            format!("[code:404] unknown_scope: {error}")
        }
        MegaError::Traces(TracesError::TraceHistoryInCode) => {
            format!("[code:409:trace_history_in_code] trace_history_in_code: {error}")
        }
        MegaError::Traces(TracesError::ObjectIntegrity) => {
            format!("[code:409:object_integrity] object_integrity: {error}")
        }
        MegaError::Traces(TracesError::InvalidParameter) => {
            format!("[code:400:invalid_parameter] invalid_parameter: {error}")
        }
        other => other.to_string(),
    };
    GitError::CustomError(message)
}

/// Restore the protocol error class from a pack-layer `GitError`.
pub(crate) fn protocol_error_from_pack(error: &GitError) -> crate::common::errors::ProtocolError {
    use crate::common::errors::{ProtocolError, TracesError};
    let message = error.to_string();
    if message.contains("[code:503]") {
        return ProtocolError::Traces(TracesError::QueryTimeout);
    }
    if message.contains("[code:413]") {
        return ProtocolError::Traces(TracesError::ResponseBudget);
    }
    if message.contains("[code:404]") {
        return ProtocolError::Traces(TracesError::UnknownScope);
    }
    if message.contains("[code:409:trace_history_in_code]") {
        return ProtocolError::Traces(TracesError::TraceHistoryInCode);
    }
    if message.contains("[code:409:object_integrity]") {
        return ProtocolError::Traces(TracesError::ObjectIntegrity);
    }
    if message.contains("[code:400:invalid_parameter]") {
        return ProtocolError::Traces(TracesError::InvalidParameter);
    }
    ProtocolError::InvalidInput(format!("pack generation failed: {message}"))
}

#[async_trait]
pub trait RepoHandler: Send + Sync + 'static {
    fn is_monorepo(&self) -> bool;

    /// Virtual traces repository. Native and ImportRepo keep the default.
    fn is_trace_repo(&self) -> bool {
        false
    }

    /// Authoritative repository object hash kind (`MonoConfig.object_hash_kind()`).
    fn object_hash_kind(&self) -> Result<HashKind, MegaError>;

    /// Concurrency limit for `save_entry` batches during receive-pack.
    /// `0` means unbounded.
    fn save_entry_concurrency(&self) -> usize {
        1
    }

    /// Optional extra timing key-values to be included in the final receive-pack report.
    /// Implementations may return an empty vec.
    ///
    /// Intended for repo-type-specific breakdown (e.g. import attach lock waits).
    fn receive_pack_extra_timings_ms(&self) -> Vec<(String, u128)> {
        Vec::new()
    }

    /// Replace the handler's ref-command snapshot after unpack and the protocol status loop
    /// (`default_branch`, `status`, etc.). The handler is built from an early `commands.clone()`,
    /// so without this, metadata updated in `git_receive_pack_stream` would be stale at finalize.
    fn sync_commands_after_unpack(&self, _commands: &[RefCommand]) {}

    /// ADR-MC-05 no-op push notice, surfaced to the git client as a sideband
    /// progress (`remote:`) line. Handlers set it during
    /// `finalize_receive_pack`; the protocol layer reads it after a successful
    /// finalize. Default: no notice.
    fn receive_pack_notice(&self) -> Option<String> {
        None
    }

    /// Whether the protocol layer should bind each successful branch command's
    /// `new_id` to the authenticated user after a successful finalize
    /// (`commit_auths`; `SmartSession::process_commit_bindings`).
    ///
    /// Monorepo opts out (Codex R3 P1): its post-push pipeline already binds
    /// exactly the accepted chain's newly introduced commits
    /// (`ordered_commits ∩ new`), and an unconditional protocol-layer re-upsert
    /// of a possibly already-known tip would clobber existing bindings
    /// (`matched_at`, and the username when a different authenticated user
    /// re-pushes the same tip). ImportRepo keeps the default `true`.
    fn bind_tip_after_receive(&self) -> bool {
        true
    }

    async fn refs_with_head_hash(&self) -> Result<(String, Vec<Refs>), MegaError>;

    /// A writable ref can require repair even when upload-pack must hide it.
    async fn receive_refs_with_head_hash(&self) -> Result<(String, Vec<Refs>), MegaError> {
        self.refs_with_head_hash().await
    }

    /// Check that the requested objects are readable and the repository is ready
    /// before upload-pack writes negotiation bytes. View-backed handlers override
    /// this; existing repository handlers preserve their current behavior.
    async fn check_wants_and_ready(&self, _want: &[String]) -> Result<(), MegaError> {
        Ok(())
    }

    /// Validate wants and return only haves usable by this repository view.
    /// The default preserves the existing view precheck and all haves.
    async fn authorize_fetch(
        &self,
        want: &[String],
        have: &[String],
    ) -> Result<Vec<String>, MegaError> {
        self.check_wants_and_ready(want).await?;
        Ok(have.to_vec())
    }

    /// Perform final validation immediately before upload-pack starts building a
    /// pack. The default preserves the behavior of Monorepo and ImportRepo.
    async fn prepare_pack(&self, _want: &[String], _have: &[String]) -> Result<(), MegaError> {
        Ok(())
    }

    async fn receiver_handler(
        self: Arc<Self>,
        mut rx: UnboundedReceiver<MetaAttached<Entry, EntryMeta>>,
        _rx_pack_id: UnboundedReceiver<ObjectHash>,
    ) -> Result<(), MegaError> {
        let t0 = Instant::now();
        let mut entry_list = vec![];
        let limit = self.save_entry_concurrency();
        let semaphore = if limit == 0 {
            None
        } else {
            Some(Arc::new(Semaphore::new(limit)))
        };
        let mut join_tasks = vec![];

        //let temp_pack_id = Uuid::new_v4().to_string();
        let temp_pack_id = String::new();

        let mut total_entries: usize = 0;
        let mut flush_batches: usize = 0;
        while let Some(mut entry) = rx.recv().await {
            self.check_entry(&entry.inner).await?;
            entry.meta.set_pack_id(temp_pack_id.clone());
            entry_list.push(entry);
            total_entries += 1;
            if entry_list.len() >= 1000 {
                flush_batches += 1;
                let entries = std::mem::take(&mut entry_list);
                let shared = self.clone();
                let sem = semaphore.clone();
                let handle = tokio::spawn(async move {
                    let _permit = match sem {
                        Some(s) => Some(s.acquire_owned().await.expect("semaphore closed")),
                        None => None,
                    };
                    let t = Instant::now();
                    let len = entries.len();
                    shared.save_entry(entries).await.map(|_| {
                        tracing::debug!(
                            service = "git-receive-pack",
                            batch_entries = len,
                            elapsed_ms = t.elapsed().as_millis(),
                            "save_entry batch completed"
                        );
                    })
                });
                join_tasks.push(handle);
            }
        }
        // process left entries
        if !entry_list.is_empty() {
            flush_batches += 1;
            let handler = self.clone();
            let entries = std::mem::take(&mut entry_list);
            let sem = semaphore.clone();
            let handle = tokio::spawn(async move {
                let _permit = match sem {
                    Some(s) => Some(s.acquire_owned().await.expect("semaphore closed")),
                    None => None,
                };
                let t = Instant::now();
                let len = entries.len();
                handler.save_entry(entries).await.map(|_| {
                    tracing::debug!(
                        service = "git-receive-pack",
                        batch_entries = len,
                        elapsed_ms = t.elapsed().as_millis(),
                        "save_entry batch completed"
                    );
                })
            });
            join_tasks.push(handle);
        }

        let results = join_all(join_tasks).await;
        for (i, res) in results.into_iter().enumerate() {
            match res {
                Ok(Ok(())) => {}
                Ok(Err(e)) => {
                    tracing::error!("Task {} save_entry Err: {:?}", i, e);
                    // A typed ImportRepo refusal (IMPORT_REPO_REMOVED) keeps its
                    // stable code on the client's ref lines.
                    if matches!(e, MegaError::ImportRepo(_)) {
                        return Err(e);
                    }
                    return Err(MegaError::Other(format!(
                        "Failed to save entry in repository in task {}: {}",
                        i, e
                    )));
                }
                Err(join_err) => {
                    // A panicked or cancelled save task must fail the receive: its
                    // entries were never persisted, and continuing would report a
                    // success the object store cannot back.
                    tracing::error!("Task {} panic or cancel: {:?}", i, join_err);
                    return Err(MegaError::Other(format!(
                        "save entry task {i} panicked or was cancelled: {join_err}"
                    )));
                }
            }
        }

        // The feature of updating pack id has performance issues. Temporarily disabled
        // // receive pack_id and update it
        // if let Some(real_pack_id) = rx_pack_id.recv().await {
        //     let real_pack_id_str = real_pack_id.to_string();
        //     tracing::debug!(
        //         "Received real pack_id: {}, updating database from temp_pack_id: {}",
        //         real_pack_id_str,
        //         temp_pack_id
        //     );
        //
        //     通过数据库操作更新 pack_id
        //     if let Err(e) = self.update_pack_id(&temp_pack_id, &real_pack_id_str).await {
        //         tracing::error!("Failed to update pack_id in database: {:?}", e);
        //         return Err(GitError::CustomError(format!(
        //             "Failed to update pack_id: {:?}",
        //             e
        //         )));
        //     }
        // }

        tracing::debug!(
            service = "git-receive-pack",
            total_entries = total_entries,
            flush_batches = flush_batches,
            save_entry_concurrency = limit,
            elapsed_ms = t0.elapsed().as_millis(),
            "receiver_handler done"
        );
        Ok(())
    }

    /// After unpack succeeds: persist branch metadata, run repo-specific side effects, then the
    /// protocol layer appends ref report lines. Tags are already persisted earlier.
    ///
    /// - **Import**: one DB transaction for `import_refs` + monorepo attach (under unpack lock).
    /// - **Mono**: one DB transaction for all branch CL `mega_refs` updates; CL / conversations /
    ///   build hooks run afterward (not in that transaction).
    async fn finalize_receive_pack(&self) -> Result<(), MegaError>;

    /// Persist one batch of unpacked entries.
    ///
    /// Contract (Codex R1 P1-2): implementations must NOT write commit
    /// bindings (`commit_auths`) here — unpack runs before chain validation,
    /// so binding here would let a rejected push upsert bindings. Monorepo
    /// binds the accepted chain post-finalize in
    /// `Monorepo::run_mono_post_push_pipeline`.
    async fn save_entry(
        &self,
        entry_list: Vec<MetaAttached<Entry, EntryMeta>>,
    ) -> Result<(), MegaError>;

    async fn update_pack_id(&self, temp_pack_id: &str, pack_id: &str) -> Result<(), MegaError>;

    async fn check_entry(&self, entry: &Entry) -> Result<(), GitError>;

    /// Asynchronously retrieves the full pack data for the specified repository path.
    /// This function collects commits and nodes from the storage and packs them into
    /// a single binary vector. There is no need to build the entire tree; the function
    /// only sends all the data related to this repository.
    ///
    /// # Returns
    /// * `Result<Vec<u8>, GitError>` - The packed binary data as a vector of bytes.
    ///
    async fn full_pack(&self, want: Vec<String>) -> Result<ReceiverStream<Vec<u8>>, GitError>;

    async fn incremental_pack(
        &self,
        want: Vec<String>,
        have: Vec<String>,
    ) -> Result<ReceiverStream<Vec<u8>>, GitError>;

    /// Parallel reported pack stream for outbound sync (plan-20260920 Q6a `OX-65`).
    ///
    /// Live upload-pack call sites (`smart.rs`, `v2.rs`, `full_pack`, `filtered_pack`)
    /// stay on [`RepoHandler::incremental_pack`]. Handlers that do not support
    /// reported streaming keep this default unsupported error so `ImportRepo` and
    /// `Arc<dyn RepoHandler>` require no changes.
    async fn incremental_pack_reported(
        &self,
        _want: Vec<String>,
        _have: Vec<String>,
    ) -> Result<ReportedPackStream, GitError> {
        Err(GitError::CustomError(
            "incremental_pack_reported is unsupported for this repository handler".to_string(),
        ))
    }

    async fn shallow_pack(
        &self,
        want: Vec<String>,
        _depth: u32,
        _deepen_relative: bool,
    ) -> Result<(ReceiverStream<Vec<u8>>, Vec<String>), GitError> {
        let stream = self.full_pack(want).await?;
        Ok((stream, Vec::new()))
    }

    /// Whether this handler implements depth-limited (`deepen`) shallow fetch.
    /// The default trait `shallow_pack` silently falls back to `full_pack`,
    /// so the default here is `false`. Handlers that provide a real shallow
    /// traversal must override both this and `shallow_pack`.
    fn supports_shallow_fetch(&self) -> bool {
        false
    }

    async fn filtered_pack(
        &self,
        want: Vec<String>,
        have: Vec<String>,
        _filter_spec: &str,
    ) -> Result<ReceiverStream<Vec<u8>>, GitError> {
        self.incremental_pack(want, have).await
    }

    /// Whether this handler can attach authorised tag chains when the client
    /// asks for `include-tag`. Handlers that return `false` must not advertise
    /// the capability, matching the `shallow`/`filter` honesty rule.
    fn supports_include_tag(&self) -> bool {
        false
    }

    /// Unified upload-pack entry point carrying `deepen_depth`, `deepen_relative`,
    /// `filter_spec`, and `include_tag`. Default forwards to the existing
    /// `filtered_pack` / `shallow_pack` / `full_pack` / `incremental_pack` methods.
    async fn pack_with_options(
        &self,
        want: Vec<String>,
        have: Vec<String>,
        options: FetchPackOptions,
    ) -> Result<(ReceiverStream<Vec<u8>>, Vec<String>), GitError> {
        if let Some(ref spec) = options.filter_spec {
            let stream = self.filtered_pack(want, have, spec).await?;
            Ok((stream, Vec::new()))
        } else if let Some(depth) = options.deepen_depth.filter(|_| have.is_empty()) {
            self.shallow_pack(want, depth, options.deepen_relative)
                .await
        } else if have.is_empty() {
            let stream = self.full_pack(want).await?;
            Ok((stream, Vec::new()))
        } else {
            let stream = self.incremental_pack(want, have).await?;
            Ok((stream, Vec::new()))
        }
    }

    /// Whether this handler implements `filter` partial clone (e.g. `blob:none`).
    /// The default trait `filtered_pack` silently falls back to
    /// `incremental_pack`, so the default here is `false`. Handlers that
    /// provide real filter semantics must override both this and
    /// `filtered_pack`.
    fn supports_filtered_fetch(&self) -> bool {
        false
    }

    async fn get_trees_by_hashes(&self, hashes: Vec<String>) -> Result<Vec<Tree>, MegaError>;

    async fn get_blobs_by_hashes(
        &self,
        hashes: Vec<String>,
    ) -> Result<MultiObjectByteStream<'_>, MegaError>;

    async fn get_blob_metadata_by_hashes(
        &self,
        hashes: Vec<String>,
    ) -> Result<HashMap<String, EntryMeta>, MegaError>;

    async fn update_refs(&self, refs: &RefCommand) -> Result<(), GitError>;

    async fn check_commit_exist(&self, hash: &str) -> bool;

    /// Whether the repository stores any object with this id (tag, commit,
    /// tree, or blob) that a pushed lightweight or annotated tag could
    /// reference. Pack-less commands issue at most one existence query.
    async fn check_object_exist(&self, hash: &str) -> bool;

    async fn check_default_branch(&self) -> bool;

    fn find_head_hash(&self, refs: Vec<Refs>) -> Result<(String, Vec<Refs>), MegaError> {
        let mut head_hash = ObjectHash::zero_for_kind(self.object_hash_kind()?).to_string();
        for git_ref in refs.iter() {
            if git_ref.default_branch {
                head_hash.clone_from(&git_ref.ref_hash);
            }
        }
        Ok((head_hash, refs))
    }

    async fn unpack_stream(
        &self,
        pack_config: &PackConfig,
        stream: Pin<Box<dyn Stream<Item = Result<Bytes, axum::Error>> + Send>>,
    ) -> Result<
        (
            UnboundedReceiver<MetaAttached<Entry, EntryMeta>>,
            UnboundedReceiver<ObjectHash>,
        ),
        ProtocolError,
    > {
        if self.is_trace_repo() {
            return Err(ProtocolError::PackRejected(
                "trace repository does not write code objects".to_owned(),
            ));
        }
        let total_mem = || {
            #[cfg(target_os = "linux")]
            let memory = {
                static MEMORY: std::sync::OnceLock<u64> = std::sync::OnceLock::new();
                cgroup_mem::decode_memory(&MEMORY, std::path::Path::new("/"))
            };
            #[cfg(not(target_os = "linux"))]
            let memory = sysinfo::System::new_all().total_memory();
            Ok(memory as usize)
        };

        let cache_mem =
            match PackConfig::get_size_from_str(&pack_config.pack_decode_mem_size, total_mem) {
                Ok(mem) => mem,
                Err(err) => return Err(ProtocolError::InvalidInput(err)),
            };

        let (sender, receiver) = tokio::sync::mpsc::unbounded_channel();
        let (pack_id_sender, pack_id_receiver) = tokio::sync::mpsc::unbounded_channel();

        let hash_kind = self
            .object_hash_kind()
            .map_err(|e| ProtocolError::InvalidInput(e.to_string()))?;
        let p = Pack::new_with_hash_kind(
            hash_kind,
            None,
            Some(cache_mem),
            Some(pack_config.pack_decode_cache_path.clone()),
            pack_config.clean_cache_after_decode,
        );
        // The decoder fails closed on thin/malformed packs, and decode_stream
        // surfaces that failure as a panic (it unwraps the decode result
        // internally). Convert it to a typed protocol error so a bad pack
        // fails the push through the normal report-status path instead of
        // killing the worker thread and dropping the connection (RCV-01).
        let decode_result =
            std::panic::AssertUnwindSafe(p.decode_stream(stream, sender, Some(pack_id_sender)))
                .catch_unwind()
                .await
                .map_err(|panic_payload| {
                    let detail = panic_payload
                        .downcast_ref::<String>()
                        .cloned()
                        .or_else(|| panic_payload.downcast_ref::<&str>().map(|s| s.to_string()))
                        .unwrap_or_else(|| "pack decoder panicked".to_string());
                    tracing::error!(
                        detail = %detail,
                        "pack decode failed; rejecting push with a typed error"
                    );
                    ProtocolError::InvalidInput(format!("pack decode failed: {detail}"))
                })?;
        let _decoded_pack = decode_result;
        Ok((receiver, pack_id_receiver))
    }

    async fn traverse_for_count(
        &self,
        tree: Tree,
        exist_objs: &HashSet<String>,
        counted_obj: &mut HashSet<String>,
        obj_num: &AtomicUsize,
    ) -> Result<(), MegaError> {
        let mut search_tree_ids = vec![];
        let mut search_blob_ids = vec![];
        for item in &tree.tree_items {
            let hash = item.id.to_string();
            if !exist_objs.contains(&hash) && counted_obj.insert(hash.clone()) {
                if item.mode == TreeItemMode::Tree {
                    search_tree_ids.push(hash.clone())
                } else {
                    search_blob_ids.push(hash.clone());
                }
            }
        }
        obj_num.fetch_add(search_blob_ids.len(), Ordering::SeqCst);
        let trees = self.get_trees_by_hashes(search_tree_ids).await?;
        for t in trees {
            self.traverse_for_count(t, exist_objs, counted_obj, obj_num)
                .await?;
        }
        obj_num.fetch_add(1, Ordering::SeqCst);
        Ok(())
    }

    /// Traverse a tree structure asynchronously.
    ///
    /// This function traverses a given tree, keeps track of processed objects, and optionally sends
    /// traversal data to a provided sender. The function will:
    /// 1. Traverse the tree and calculate the quantities of tree and blob items.
    /// 2. If a sender is provided, send blob and tree data via the sender.
    ///
    /// # Parameters
    /// - `tree`: The tree structure to traverse.
    /// - `exist_objs`: A mutable reference to a set containing already processed object IDs.
    /// - `sender`: An optional sender for sending traversal data.
    ///
    /// # Details
    /// - The function processes tree items, distinguishing between tree and blob items.
    /// - It collects IDs of items that have not been processed yet.
    /// - It retrieves and sends blob data if a sender is provided.
    /// - It recursively traverses sub-trees.
    /// - It sends the entire tree data if a sender is provided.
    async fn traverse(
        &self,
        tree: Tree,
        exist_objs: &mut HashSet<String>,
        sender: Option<&tokio::sync::mpsc::Sender<MetaAttached<Entry, EntryMeta>>>,
    ) -> Result<(), MegaError> {
        let hash_kind = self.object_hash_kind()?;
        let mut search_tree_ids = vec![];
        let mut search_blob_ids = vec![];

        for item in &tree.tree_items {
            let hash = item.id.to_string();
            if exist_objs.insert(hash.clone()) {
                if item.mode == TreeItemMode::Tree {
                    search_tree_ids.push(hash);
                } else {
                    search_blob_ids.push(hash);
                }
            }
        }

        if let Some(sender) = sender {
            let blobs = self.get_blobs_by_hashes(search_blob_ids.clone()).await?;
            let blobs_ext_data = self
                .get_blob_metadata_by_hashes(search_blob_ids.clone())
                .await?;

            let default_meta = EntryMeta::default();
            blobs
                .try_for_each_concurrent(16, |(_, stream, _)| async {
                    let data = stream
                        .try_fold(Vec::new(), |mut acc, bytes| async move {
                            acc.extend_from_slice(&bytes);
                            Ok(acc)
                        })
                        .await?;
                    let blob = Blob::from_content_bytes_with_kind(hash_kind, data)
                        .map_err(|_| IoOrbitError::Other("native blob hashing failed".into()))?;
                    let ext_data = blobs_ext_data
                        .get(&blob.id.to_string())
                        .unwrap_or(&default_meta);
                    sender
                        .send(MetaAttached {
                            inner: blob.into(),
                            meta: ext_data.to_owned(),
                        })
                        .await
                        .map_err(|e| IoOrbitError::Other(format!("pack entry send failed: {e}")))?;

                    Ok(())
                })
                .await?;
        }

        let trees = self.get_trees_by_hashes(search_tree_ids).await?;
        for t in trees {
            self.traverse(t, exist_objs, sender).await?;
        }

        if let Some(sender) = sender {
            sender
                .send(MetaAttached {
                    inner: tree.into(),
                    meta: EntryMeta::new(),
                })
                .await
                .map_err(|e| MegaError::Other(format!("pack tree entry send failed: {e}")))?;
        }
        Ok(())
    }

    async fn traverses_tree_and_update_filepath(&self) -> Result<(), MegaError>;

    async fn traverse_trees_only(
        &self,
        tree: Tree,
        exist_objs: &mut HashSet<String>,
        sender: Option<&tokio::sync::mpsc::Sender<MetaAttached<Entry, EntryMeta>>>,
    ) -> Result<(), MegaError> {
        let mut search_tree_ids = vec![];

        for item in &tree.tree_items {
            let hash = item.id.to_string();
            if exist_objs.insert(hash.clone()) && item.mode == TreeItemMode::Tree {
                search_tree_ids.push(hash);
            }
        }

        let trees = self.get_trees_by_hashes(search_tree_ids).await?;
        for t in trees {
            self.traverse_trees_only(t, exist_objs, sender).await?;
        }

        if let Some(sender) = sender {
            sender
                .send(MetaAttached {
                    inner: tree.into(),
                    meta: EntryMeta::new(),
                })
                .await
                .map_err(|e| MegaError::Other(format!("pack tree entry send failed: {e}")))?;
        }
        Ok(())
    }

    async fn traverse_trees_only_for_count(
        &self,
        tree: Tree,
        exist_objs: &HashSet<String>,
        counted_obj: &mut HashSet<String>,
        obj_num: &AtomicUsize,
    ) -> Result<(), MegaError> {
        let mut search_tree_ids = vec![];

        for item in &tree.tree_items {
            let hash = item.id.to_string();
            if !exist_objs.contains(&hash)
                && counted_obj.insert(hash.clone())
                && item.mode == TreeItemMode::Tree
            {
                search_tree_ids.push(hash);
            }
        }

        let trees = self.get_trees_by_hashes(search_tree_ids).await?;
        for t in trees {
            self.traverse_trees_only_for_count(t, exist_objs, counted_obj, obj_num)
                .await?;
        }
        obj_num.fetch_add(1, Ordering::SeqCst);
        Ok(())
    }
}

#[cfg(test)]
mod status_mapping_tests {
    use sea_orm::DbErr;

    use super::*;
    use crate::common::errors::{ProtocolError, TracesError};

    #[test]
    fn db_errors_survive_as_503() {
        let git_error = pack_error_from_mega(&MegaError::Db(DbErr::Query(
            sea_orm::RuntimeErr::Internal("canceling statement due to lock timeout".into()),
        )));
        assert!(
            matches!(
                protocol_error_from_pack(&git_error),
                ProtocolError::Traces(TracesError::QueryTimeout)
            ),
            "a database read failure must map to the 503 class, not 400"
        );
    }

    #[test]
    fn budget_errors_survive_as_413() {
        let git_error = pack_error_from_mega(&MegaError::Traces(TracesError::ResponseBudget));
        assert!(matches!(
            protocol_error_from_pack(&git_error),
            ProtocolError::Traces(TracesError::ResponseBudget)
        ));
    }

    #[test]
    fn traces_error_classes_survive_round_trip() {
        for err in [
            TracesError::UnknownScope,
            TracesError::TraceHistoryInCode,
            TracesError::ObjectIntegrity,
            TracesError::InvalidParameter,
        ] {
            let git_error = pack_error_from_mega(&MegaError::Traces(err.clone()));
            match protocol_error_from_pack(&git_error) {
                ProtocolError::Traces(restored) => assert_eq!(restored, err),
                other => panic!("expected TracesError {err:?}, got {other:?}"),
            }
        }
    }

    #[test]
    fn ordinary_failures_stay_400() {
        let git_error = GitError::CustomError("import tree missing".to_string());
        assert!(matches!(
            protocol_error_from_pack(&git_error),
            ProtocolError::InvalidInput(_)
        ));
    }
}

#[cfg(test)]
mod tests {
    use std::{
        io::Cursor,
        sync::{Arc, Mutex},
    };

    use git_internal::{
        hash::{HashKind, ObjectHash},
        internal::{
            metadata::{EntryMeta, MetaAttached},
            object::blob::Blob,
            pack::{Pack, encode::PackEncoder, entry::Entry},
        },
    };
    use tokio::sync::mpsc;

    /// GM-X-03: git-internal 0.10.4 must not set CE_VALID on new index entries
    /// and must recompute the blob object id (not the raw file hash) on refresh.
    #[test]
    fn git_internal_0104_index_flags_and_refresh_blob_id() {
        use std::path::Path;

        use git_internal::internal::index::{Flags, Index, IndexEntry};

        let hash = ObjectHash::from_bytes(&[0x44u8; 20]).unwrap();
        assert!(!Flags::new(8).assume_valid);
        assert!(
            !IndexEntry::new_from_blob("a.txt".to_string(), hash, 3)
                .flags
                .assume_valid
        );

        let tmp = tempfile::tempdir().unwrap();
        let work = tmp.path();
        std::fs::write(work.join("a.txt"), b"hello, git-internal\n").unwrap();
        let blob =
            Blob::from_content_bytes_with_kind(HashKind::Sha1, b"hello, git-internal\n".to_vec())
                .unwrap();
        let mut index = Index::new();
        let entry = IndexEntry::new_from_file(Path::new("a.txt"), blob.id, work).unwrap();
        assert!(!entry.flags.assume_valid);
        index.add(entry);
        assert!(!index.get("a.txt", 0).unwrap().flags.assume_valid);

        let changed = index
            .refresh_with_hash_kind(HashKind::Sha1, "a.txt", work)
            .unwrap();
        assert!(!changed, "unchanged file must not be reported as changed");
        assert_eq!(index.get("a.txt", 0).unwrap().hash, blob.id);
    }

    #[tokio::test]
    async fn b3_04_cross_kind_pack_rejected() {
        let blob = Blob::from_content_with_kind(HashKind::Blake3, "b3-04 pack").unwrap();
        assert_eq!(blob.id.kind(), HashKind::Blake3);
        assert_eq!(blob.id.to_string().len(), 64);

        let (tx, mut rx) = mpsc::channel(8);
        let (entry_tx, entry_rx) = mpsc::channel::<MetaAttached<Entry, EntryMeta>>(8);
        let mut encoder = PackEncoder::new_with_hash_kind(HashKind::Blake3, 1, 0, tx);
        assert_eq!(encoder.hash_kind(), HashKind::Blake3);
        entry_tx
            .send(MetaAttached {
                inner: Entry::from(blob.clone()),
                meta: EntryMeta::new(),
            })
            .await
            .unwrap();
        drop(entry_tx);
        encoder.encode(entry_rx).await.expect("blake3 pack encode");
        let mut pack = Vec::new();
        while let Some(chunk) = rx.recv().await {
            pack.extend(chunk);
        }
        let trailer = encoder.get_hash().expect("blake3 pack trailer");
        assert_eq!(trailer.kind(), HashKind::Blake3);
        assert_eq!(&pack[pack.len() - 32..], trailer.to_data().as_slice());

        let decoded = Arc::new(Mutex::new(Vec::new()));
        let sink = decoded.clone();
        let tmp = tempfile::tempdir().unwrap();
        let mut p = Pack::new_with_hash_kind(
            HashKind::Blake3,
            Some(1),
            Some(64 * 1024 * 1024),
            Some(tmp.path().to_path_buf()),
            true,
        );
        p.decode(
            &mut Cursor::new(&pack),
            move |entry| sink.lock().unwrap().push(entry.inner.hash),
            None::<fn(ObjectHash)>,
        )
        .expect("blake3 pack decode");
        assert_eq!(p.signature.kind(), HashKind::Blake3);
        assert_eq!(decoded.lock().unwrap().as_slice(), [blob.id]);

        let tmp_wrong = tempfile::tempdir().unwrap();
        let mut wrong = Pack::new_with_hash_kind(
            HashKind::Sha256,
            Some(1),
            Some(64 * 1024 * 1024),
            Some(tmp_wrong.path().to_path_buf()),
            true,
        );
        let err = wrong
            .decode(&mut Cursor::new(&pack), |_| {}, None::<fn(ObjectHash)>)
            .expect_err("sha256 decoder must reject a blake3 pack");
        assert!(
            err.to_string().contains("does not match the trailer hash")
                || err.to_string().contains("hash"),
            "cross-kind pack must fail closed: {err}"
        );

        let sha1_blob = Blob::from_content_with_kind(HashKind::Sha1, "foreign sha1").unwrap();
        assert_eq!(sha1_blob.id.kind(), HashKind::Sha1);
        let (tx, _rx) = mpsc::channel(8);
        let (entry_tx, entry_rx) = mpsc::channel::<MetaAttached<Entry, EntryMeta>>(8);
        let mut encoder = PackEncoder::new_with_hash_kind(HashKind::Blake3, 1, 0, tx);
        entry_tx
            .send(MetaAttached {
                inner: Entry::from(sha1_blob),
                meta: EntryMeta::new(),
            })
            .await
            .unwrap();
        drop(entry_tx);
        let err = encoder
            .encode(entry_rx)
            .await
            .expect_err("blake3 encoder must reject a sha1 object id");
        assert!(
            err.to_string().contains("cannot be encoded") || err.to_string().contains("kind"),
            "cross-kind entry must fail closed: {err}"
        );

        ObjectHash::from_hex_for_kind(HashKind::Blake3, &"a".repeat(40))
            .expect_err("40-hex is not a blake3 object id");
    }

    /// Minimal dummy `RepoHandler` inheriting the default `incremental_pack_reported`.
    struct DummyLiveRepoHandler;

    #[async_trait::async_trait]
    impl crate::ceres::pack::RepoHandler for DummyLiveRepoHandler {
        fn is_monorepo(&self) -> bool {
            false
        }

        fn object_hash_kind(&self) -> Result<HashKind, crate::common::errors::MegaError> {
            Ok(HashKind::Sha1)
        }

        async fn refs_with_head_hash(
            &self,
        ) -> Result<
            (String, Vec<crate::ceres::protocol::import_refs::Refs>),
            crate::common::errors::MegaError,
        > {
            Ok((
                ObjectHash::zero_for_kind(HashKind::Sha1).to_string(),
                vec![],
            ))
        }

        async fn finalize_receive_pack(&self) -> Result<(), crate::common::errors::MegaError> {
            Ok(())
        }

        async fn save_entry(
            &self,
            _entry_list: Vec<MetaAttached<Entry, EntryMeta>>,
        ) -> Result<(), crate::common::errors::MegaError> {
            Ok(())
        }

        async fn update_pack_id(
            &self,
            _temp_pack_id: &str,
            _pack_id: &str,
        ) -> Result<(), crate::common::errors::MegaError> {
            Ok(())
        }

        async fn check_entry(&self, _entry: &Entry) -> Result<(), git_internal::errors::GitError> {
            Ok(())
        }

        async fn full_pack(
            &self,
            want: Vec<String>,
        ) -> Result<tokio_stream::wrappers::ReceiverStream<Vec<u8>>, git_internal::errors::GitError>
        {
            self.incremental_pack(want, Vec::new()).await
        }

        async fn incremental_pack(
            &self,
            _want: Vec<String>,
            _have: Vec<String>,
        ) -> Result<tokio_stream::wrappers::ReceiverStream<Vec<u8>>, git_internal::errors::GitError>
        {
            let (tx, rx) = mpsc::channel(4);
            tx.send(b"LIVE-PACK".to_vec()).await.unwrap();
            Ok(tokio_stream::wrappers::ReceiverStream::new(rx))
        }

        async fn get_trees_by_hashes(
            &self,
            _hashes: Vec<String>,
        ) -> Result<Vec<git_internal::internal::object::tree::Tree>, crate::common::errors::MegaError>
        {
            Ok(vec![])
        }

        async fn get_blobs_by_hashes(
            &self,
            _hashes: Vec<String>,
        ) -> Result<
            crate::orbit_api::object_storage::MultiObjectByteStream<'_>,
            crate::common::errors::MegaError,
        > {
            Ok(Box::pin(futures::stream::empty()))
        }

        async fn get_blob_metadata_by_hashes(
            &self,
            _hashes: Vec<String>,
        ) -> Result<std::collections::HashMap<String, EntryMeta>, crate::common::errors::MegaError>
        {
            Ok(std::collections::HashMap::new())
        }

        async fn update_refs(
            &self,
            _refs: &crate::ceres::protocol::import_refs::RefCommand,
        ) -> Result<(), git_internal::errors::GitError> {
            Ok(())
        }

        async fn check_commit_exist(&self, _hash: &str) -> bool {
            false
        }

        async fn check_object_exist(&self, _hash: &str) -> bool {
            false
        }

        async fn check_default_branch(&self) -> bool {
            false
        }

        async fn traverses_tree_and_update_filepath(
            &self,
        ) -> Result<(), crate::common::errors::MegaError> {
            Ok(())
        }
    }

    fn pseudo_random_incompressible(len: usize, seed: u64) -> Vec<u8> {
        let mut out = vec![0u8; len];
        let mut x = seed ^ 0x9e37_79b9_7f4a_7c15;
        let mut i = 0;
        while i < len {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            let bytes = x.to_le_bytes();
            let take = (len - i).min(8);
            out[i..i + take].copy_from_slice(&bytes[..take]);
            i += take;
        }
        out
    }

    #[tokio::test]
    async fn reported_default_unsupported_keeps_live_path() {
        use futures::StreamExt;

        use crate::ceres::pack::{PackStreamError, RepoHandler, ReportedPackStream};

        // Arc<dyn RepoHandler> supports both live incremental_pack and default incremental_pack_reported.
        let handler: Arc<dyn RepoHandler> = Arc::new(DummyLiveRepoHandler);

        let err = handler
            .incremental_pack_reported(vec!["a".repeat(40)], vec![])
            .await
            .expect_err("default incremental_pack_reported must return unsupported");
        assert!(
            err.to_string().to_lowercase().contains("unsupported"),
            "unexpected default error: {err}"
        );

        let mut live_stream = handler
            .incremental_pack(vec!["a".repeat(40)], vec![])
            .await
            .expect("live incremental_pack stays unchanged");
        let chunk = live_stream.next().await.expect("live chunk");
        assert_eq!(chunk, b"LIVE-PACK");
        assert!(live_stream.next().await.is_none());

        // Verify closed PackStreamError taxonomy variants and ReportedPackStream item type.
        let all_variants = [
            PackStreamError::Storage("s".into()),
            PackStreamError::Encode("e".into()),
            PackStreamError::Canceled("c".into()),
            PackStreamError::Protocol("p".into()),
        ];
        assert_eq!(all_variants.len(), 4);

        let (tx, rx) = mpsc::channel(4);
        let cancel = tokio_util::sync::CancellationToken::new();
        tx.send(Ok(bytes::Bytes::from_static(b"chunk-1")))
            .await
            .unwrap();
        tx.send(Err(PackStreamError::Storage("boom".into())))
            .await
            .unwrap();
        tx.send(Ok(bytes::Bytes::from_static(b"after-err-ignored")))
            .await
            .unwrap();
        drop(tx);

        let mut reported = ReportedPackStream::new(rx, cancel, None);
        assert_eq!(
            reported.next().await,
            Some(Ok(bytes::Bytes::from_static(b"chunk-1")))
        );
        assert_eq!(
            reported.next().await,
            Some(Err(PackStreamError::Storage("boom".into())))
        );
        assert_eq!(
            reported.next().await,
            None,
            "stream must terminate immediately after first Err"
        );
    }

    #[tokio::test]
    async fn reported_encoder_object_count_headers_and_trailer() {
        use std::io::Read;

        use flate2::read::ZlibDecoder;
        use git_internal::internal::object::{
            ObjectTrait,
            commit::Commit,
            signature::{Signature, SignatureType},
            tree::{Tree, TreeItem, TreeItemMode},
        };
        use sha1::{Digest, Sha1};

        use crate::ceres::pack::bounded_encoder::{
            BoundedPackEncoder, BudgetedEntry, EncodeBudgetTracker,
        };

        let blob = Blob::from_content_with_kind(HashKind::Sha1, "hello reported pack").unwrap();
        let tree = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            blob.id,
            "hello.txt".to_string(),
        )])
        .unwrap();
        let commit = Commit::new(
            Signature::new(
                SignatureType::Author,
                "Test".to_string(),
                "test@example.invalid".to_string(),
            ),
            Signature::new(
                SignatureType::Committer,
                "Test".to_string(),
                "test@example.invalid".to_string(),
            ),
            tree.id,
            vec![],
            "initial commit",
        );

        let expected_objects = vec![
            (3u8, blob.data.clone()),
            (2u8, tree.to_data().unwrap()),
            (1u8, commit.to_data().unwrap()),
        ];

        let (entry_tx, entry_rx) = mpsc::channel(8);
        let (stream_tx, mut stream_rx) = mpsc::channel(64);
        let cancel = tokio_util::sync::CancellationToken::new();
        let tracker = EncodeBudgetTracker::default_q6b();

        entry_tx
            .send(BudgetedEntry::unbudgeted(
                Entry::from(blob),
                EntryMeta::new(),
            ))
            .await
            .unwrap();
        entry_tx
            .send(BudgetedEntry::unbudgeted(
                Entry::from(tree),
                EntryMeta::new(),
            ))
            .await
            .unwrap();
        entry_tx
            .send(BudgetedEntry::unbudgeted(
                Entry::from(commit),
                EntryMeta::new(),
            ))
            .await
            .unwrap();
        drop(entry_tx);

        let encoder = BoundedPackEncoder::new(HashKind::Sha1, 3, Arc::clone(&tracker));
        let completion = encoder
            .encode(entry_rx, stream_tx, cancel)
            .await
            .expect("bounded encode succeeds");
        assert!(completion.trailer_written);
        assert_eq!(completion.encoded_objects, 3);

        let mut pack = Vec::new();
        while let Some(item) = stream_rx.recv().await {
            let chunk = item.expect("pack chunk ok");
            assert!(chunk.len() <= crate::ceres::pack::bounded_encoder::PACK_OUTPUT_WINDOW_BYTES);
            pack.extend_from_slice(&chunk);
        }

        // Verify pack header: magic, version 2, object count 3.
        assert_eq!(&pack[0..4], b"PACK");
        assert_eq!(u32::from_be_bytes(pack[4..8].try_into().unwrap()), 2);
        assert_eq!(u32::from_be_bytes(pack[8..12].try_into().unwrap()), 3);

        // Verify running SHA-1 trailer.
        let body = &pack[..pack.len() - 20];
        let trailer = &pack[pack.len() - 20..];
        let mut sha1 = Sha1::new();
        sha1.update(body);
        assert_eq!(sha1.finalize().as_slice(), trailer);
        assert_eq!(completion.trailer.to_data().as_slice(), trailer);

        // Parse each object header (type + uncompressed size) and zlib body.
        let mut cursor = 12usize;
        for (expected_type, expected_payload) in expected_objects {
            let first = body[cursor];
            cursor += 1;
            let obj_type = (first >> 4) & 0x07;
            let mut size: usize = (first & 0x0f) as usize;
            let mut shift = 4usize;
            let mut cont = (first & 0x80) != 0;
            while cont {
                let b = body[cursor];
                cursor += 1;
                size |= ((b & 0x7f) as usize) << shift;
                shift += 7;
                cont = (b & 0x80) != 0;
            }
            assert_eq!(obj_type, expected_type, "object type bits must match");
            assert_eq!(
                size,
                expected_payload.len(),
                "object size header must match"
            );

            let mut decoder = ZlibDecoder::new(&body[cursor..]);
            let mut inflated = Vec::new();
            decoder.read_to_end(&mut inflated).expect("zlib inflate");
            assert_eq!(inflated, expected_payload);
            cursor += decoder.total_in() as usize;
        }
        assert_eq!(cursor, body.len(), "all pack body bytes consumed");
    }

    #[tokio::test]
    async fn reported_encoder_sequential_without_full_object_buffer() {
        use crate::ceres::pack::bounded_encoder::{
            BoundedPackEncoder, BudgetedEntry, EncodeBudgetTracker, PACK_MAX_ENCODE_BYTES,
            PACK_OUTPUT_WINDOW_BYTES,
        };

        // Four incompressible blobs (2 MiB each = 8 MiB total) prove sequential
        // single-entry holding and zero full-object compressed buffer.
        let blob_size = 2 * 1024 * 1024;
        let entry_count = 4usize;

        let (entry_tx, entry_rx) = mpsc::channel(4);
        let (stream_tx, mut stream_rx) = mpsc::channel(16);
        let cancel = tokio_util::sync::CancellationToken::new();
        let tracker = EncodeBudgetTracker::default_q6b();

        let encoder = BoundedPackEncoder::new(HashKind::Sha1, entry_count, Arc::clone(&tracker));
        let enc_handle = tokio::spawn(encoder.encode(entry_rx, stream_tx, cancel));

        let producer_handle = tokio::spawn(async move {
            for idx in 0..entry_count {
                let data = pseudo_random_incompressible(blob_size, 0x100 + idx as u64);
                let hash = ObjectHash::from_type_and_data_for_kind(
                    HashKind::Sha1,
                    git_internal::internal::object::types::ObjectType::Blob,
                    &data,
                )
                .unwrap();
                let entry = Entry {
                    obj_type: git_internal::internal::object::types::ObjectType::Blob,
                    data,
                    hash,
                    chain_len: 0,
                };
                entry_tx
                    .send(BudgetedEntry::unbudgeted(entry, EntryMeta::new()))
                    .await
                    .unwrap();
            }
        });

        let mut total_out = 0usize;
        while let Some(item) = stream_rx.recv().await {
            let chunk = item.expect("chunk ok");
            assert!(chunk.len() <= PACK_OUTPUT_WINDOW_BYTES);
            total_out += chunk.len();
        }

        producer_handle.await.unwrap();
        let completion = enc_handle.await.unwrap().expect("encode succeeds");
        assert!(completion.trailer_written);
        assert_eq!(completion.encoded_objects, entry_count);
        assert!(
            total_out > blob_size * entry_count,
            "incompressible 8 MiB pack must exceed 8 MiB: got {total_out}"
        );
        assert_eq!(
            tracker.peak_active_entries(),
            1,
            "encoder must hold at most one Entry at any time"
        );
        assert!(
            tracker.peak_bytes() < blob_size,
            "encoder peak scratch {} must be far below single-object size {blob_size} (no full-object compressed Vec)",
            tracker.peak_bytes()
        );
        assert!(tracker.peak_bytes() <= PACK_MAX_ENCODE_BYTES);
        assert_eq!(tracker.current_bytes(), 0);
    }

    #[tokio::test]
    async fn reported_encoder_git_index_pack_strict() {
        use std::process::Command;

        use git_internal::internal::object::{
            commit::Commit,
            signature::{Signature, SignatureType},
            tree::{Tree, TreeItem, TreeItemMode},
        };

        use crate::ceres::pack::bounded_encoder::{
            BoundedPackEncoder, BudgetedEntry, EncodeBudgetTracker,
        };

        let blob_a = Blob::from_content_with_kind(HashKind::Sha1, "alpha file content\n").unwrap();
        let blob_b = Blob::from_content_bytes_with_kind(
            HashKind::Sha1,
            pseudo_random_incompressible(64 * 1024, 42),
        )
        .unwrap();
        let tree = Tree::from_tree_items(vec![
            TreeItem::new(TreeItemMode::Blob, blob_a.id, "a.txt".to_string()),
            TreeItem::new(TreeItemMode::Blob, blob_b.id, "b.bin".to_string()),
        ])
        .unwrap();
        let commit = Commit::new(
            Signature::new(
                SignatureType::Author,
                "Pack Tester".to_string(),
                "pack@example.invalid".to_string(),
            ),
            Signature::new(
                SignatureType::Committer,
                "Pack Tester".to_string(),
                "pack@example.invalid".to_string(),
            ),
            tree.id,
            vec![],
            "\nverify strict git index-pack\n",
        );

        let expected_ids = vec![
            blob_a.id.to_string(),
            blob_b.id.to_string(),
            tree.id.to_string(),
            commit.id.to_string(),
        ];

        let (entry_tx, entry_rx) = mpsc::channel(8);
        let (stream_tx, mut stream_rx) = mpsc::channel(64);
        let cancel = tokio_util::sync::CancellationToken::new();
        let tracker = EncodeBudgetTracker::default_q6b();

        for entry in [
            Entry::from(blob_a),
            Entry::from(blob_b),
            Entry::from(tree),
            Entry::from(commit),
        ] {
            entry_tx
                .send(BudgetedEntry::unbudgeted(entry, EntryMeta::new()))
                .await
                .unwrap();
        }
        drop(entry_tx);

        let completion = BoundedPackEncoder::new(HashKind::Sha1, 4, tracker)
            .encode(entry_rx, stream_tx, cancel)
            .await
            .expect("encode succeeds");
        assert!(completion.trailer_written);

        let mut pack_bytes = Vec::new();
        while let Some(item) = stream_rx.recv().await {
            pack_bytes.extend_from_slice(&item.expect("chunk ok"));
        }

        let tmp = tempfile::tempdir().unwrap();
        let init = Command::new("git")
            .args(["init", "--bare"])
            .current_dir(tmp.path())
            .output()
            .expect("git init --bare");
        assert!(
            init.status.success(),
            "git init --bare failed: {}",
            String::from_utf8_lossy(&init.stderr)
        );

        let pack_path = tmp.path().join("objects/pack/test-reported.pack");
        std::fs::write(&pack_path, &pack_bytes).expect("write packfile");

        let index_out = Command::new("git")
            .args(["index-pack", "--strict", pack_path.to_str().unwrap()])
            .current_dir(tmp.path())
            .output()
            .expect("git index-pack --strict");
        assert!(
            index_out.status.success(),
            "git index-pack --strict failed: {}",
            String::from_utf8_lossy(&index_out.stderr)
        );
        assert_eq!(
            String::from_utf8_lossy(&index_out.stdout).trim(),
            completion.trailer.to_string()
        );

        for oid in &expected_ids {
            let cat = Command::new("git")
                .args(["cat-file", "-e", oid])
                .current_dir(tmp.path())
                .output()
                .expect("git cat-file -e");
            assert!(
                cat.status.success(),
                "expected object {oid} missing from indexed pack: {}",
                String::from_utf8_lossy(&cat.stderr)
            );
        }
    }

    #[tokio::test]
    async fn reported_encoder_peak_excludes_owned_entry() {
        use crate::ceres::pack::bounded_encoder::{
            BlobBudget, BoundedPackEncoder, BudgetedEntry, EncodeBudgetTracker,
            PACK_MAX_BLOB_BYTES, PACK_MAX_ENCODE_BYTES, PACK_OUTPUT_WINDOW_BYTES,
        };

        // 64 MiB incompressible Entry under output backpressure -> >64 MiB total pack (>4 MiB),
        // while encoder scratch + compression state + un-enqueued output peak stays <= 4 MiB.
        let payload = pseudo_random_incompressible(PACK_MAX_BLOB_BYTES, 0x55aa_1234);
        let hash = ObjectHash::from_type_and_data_for_kind(
            HashKind::Sha1,
            git_internal::internal::object::types::ObjectType::Blob,
            &payload,
        )
        .unwrap();

        let cancel = tokio_util::sync::CancellationToken::new();
        let blob_budget = BlobBudget::default_q6b();
        let credit = blob_budget
            .acquire_direct(payload.len(), &cancel)
            .await
            .expect("64 MiB blob credit");

        let (entry_tx, entry_rx) = mpsc::channel(2);
        // Tight output channel forces backpressure during the 64 MiB stream.
        let (stream_tx, mut stream_rx) = mpsc::channel(4);
        let tracker = EncodeBudgetTracker::default_q6b();

        entry_tx
            .send(BudgetedEntry::with_credit(
                Entry {
                    obj_type: git_internal::internal::object::types::ObjectType::Blob,
                    data: payload,
                    hash,
                    chain_len: 0,
                },
                EntryMeta::new(),
                credit,
            ))
            .await
            .unwrap();
        drop(entry_tx);

        let enc_handle = tokio::spawn(
            BoundedPackEncoder::new(HashKind::Sha1, 1, Arc::clone(&tracker))
                .encode(entry_rx, stream_tx, cancel),
        );

        let mut total_bytes = 0usize;
        let mut chunks = 0usize;
        while let Some(item) = stream_rx.recv().await {
            let chunk = item.expect("chunk ok");
            assert!(chunk.len() <= PACK_OUTPUT_WINDOW_BYTES);
            total_bytes += chunk.len();
            chunks += 1;
            if chunks == 8 {
                // Induce real backpressure while encoder holds the 64 MiB entry.
                tokio::task::yield_now().await;
            }
        }

        let completion = enc_handle.await.unwrap().expect("64 MiB pack succeeds");
        assert!(completion.trailer_written);
        assert!(
            total_bytes > PACK_MAX_ENCODE_BYTES,
            "cumulative pack {total_bytes} must exceed 4 MiB"
        );
        assert!(
            total_bytes > PACK_MAX_BLOB_BYTES,
            "incompressible 64 MiB entry produces >64 MiB pack: {total_bytes}"
        );
        assert!(
            tracker.peak_bytes() <= PACK_MAX_ENCODE_BYTES,
            "encoder peak {} must stay <= 4 MiB even with 64 MiB owned Entry",
            tracker.peak_bytes()
        );
        assert_eq!(
            tracker.current_bytes(),
            0,
            "all encoder scratch leases released on completion"
        );
        assert_eq!(
            blob_budget.current_bytes().await,
            0,
            "owned Entry blob credit released after encoder dropped Entry"
        );
        assert_eq!(blob_budget.peak_bytes().await, PACK_MAX_BLOB_BYTES);
    }

    #[tokio::test]
    async fn reported_encoder_overbudget_fails_before_allocation() {
        use crate::ceres::pack::{
            PackStreamError,
            bounded_encoder::{
                BoundedPackEncoder, BudgetedEntry, EncodeBudgetTracker, PACK_MAX_ENCODE_BYTES,
            },
        };

        let (entry_tx, entry_rx) = mpsc::channel(2);
        let (stream_tx, mut stream_rx) = mpsc::channel(8);
        let cancel = tokio_util::sync::CancellationToken::new();
        let tracker = EncodeBudgetTracker::default_q6b();

        let blob = Blob::from_content_with_kind(HashKind::Sha1, "tiny").unwrap();
        entry_tx
            .send(BudgetedEntry::unbudgeted(
                Entry::from(blob),
                EntryMeta::new(),
            ))
            .await
            .unwrap();
        drop(entry_tx);

        // Request an extra reservation that pushes encoder scratch above 4 MiB.
        let encoder = BoundedPackEncoder::new(HashKind::Sha1, 1, Arc::clone(&tracker))
            .with_extra_reserve(PACK_MAX_ENCODE_BYTES);
        let err = encoder
            .encode(entry_rx, stream_tx, cancel)
            .await
            .expect_err("over-budget scratch must fail before allocation");
        assert!(
            matches!(err, PackStreamError::Encode(_)),
            "expected Encode error, got {err:?}"
        );
        assert!(
            tracker.peak_bytes() <= PACK_MAX_ENCODE_BYTES,
            "peak {} must never cross 4 MiB cap on rejected reservation",
            tracker.peak_bytes()
        );
        assert_eq!(
            tracker.current_bytes(),
            0,
            "prior leases rolled back on overbudget error"
        );
        assert!(
            stream_rx.recv().await.is_none(),
            "no pack bytes emitted after pre-allocation budget rejection"
        );
    }

    #[tokio::test]
    async fn reported_encoder_cancel_releases_scratch() {
        use crate::ceres::pack::{
            PackStreamError,
            bounded_encoder::{BoundedPackEncoder, BudgetedEntry, EncodeBudgetTracker},
        };

        let payload = pseudo_random_incompressible(512 * 1024, 99);
        let hash = ObjectHash::from_type_and_data_for_kind(
            HashKind::Sha1,
            git_internal::internal::object::types::ObjectType::Blob,
            &payload,
        )
        .unwrap();

        let (entry_tx, entry_rx) = mpsc::channel(2);
        // 1-slot output channel will fill immediately and block encoder on send.
        let (stream_tx, _stream_rx) = mpsc::channel(1);
        let cancel = tokio_util::sync::CancellationToken::new();
        let tracker = EncodeBudgetTracker::default_q6b();

        entry_tx
            .send(BudgetedEntry::unbudgeted(
                Entry {
                    obj_type: git_internal::internal::object::types::ObjectType::Blob,
                    data: payload,
                    hash,
                    chain_len: 0,
                },
                EntryMeta::new(),
            ))
            .await
            .unwrap();
        drop(entry_tx);

        let enc_cancel = cancel.clone();
        let enc_tracker = Arc::clone(&tracker);
        let handle = tokio::spawn(async move {
            BoundedPackEncoder::new(HashKind::Sha1, 1, enc_tracker)
                .encode(entry_rx, stream_tx, enc_cancel)
                .await
        });

        // Wait until encoder has reserved scratch and enqueued the first blocking window.
        let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(5);
        while tracker.enqueued_chunks() == 0 {
            assert!(
                tokio::time::Instant::now() < deadline,
                "encoder did not enqueue first chunk in time"
            );
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
        assert!(
            tracker.current_bytes() > 0,
            "encoder should hold active scratch leases while blocked on output"
        );

        cancel.cancel();
        let res = tokio::time::timeout(std::time::Duration::from_secs(5), handle)
            .await
            .expect("encoder exits promptly after cancel")
            .expect("encoder task must not panic");
        assert!(
            matches!(res, Err(PackStreamError::Canceled(_))),
            "expected Canceled, got {res:?}"
        );
        assert_eq!(
            tracker.current_bytes(),
            0,
            "all encoder scratch leases must be released on cancel"
        );
        assert_eq!(tracker.active_entries(), 0);
    }
}
