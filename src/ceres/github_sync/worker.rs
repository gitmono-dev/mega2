//! Outbound GitHub sync worker transport/orchestration helpers
//! (`plan-20260920` `OX-72`, `OX-73`, `OX-74`, `OX-01`, `OX-235`, `OX-44`,
//! `OX-25`, `OX-47`, `OX-26`).

use std::{
    collections::{HashMap, HashSet},
    path::PathBuf,
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicU64, AtomicUsize, Ordering},
    },
    time::Duration,
};

use bytes::Bytes;
use futures::StreamExt;
use tokio::sync::RwLock;
use tokio_stream::wrappers::ReceiverStream;
use tokio_util::sync::CancellationToken;

use crate::{
    api::router::github_sync::RevalidatedOperatorTips,
    callisto::github_sync_cursor,
    ceres::{
        api_service::cache::GitObjectCache,
        github_sync::{
            pack_bridge::PackBridge,
            send_pack::{
                self, ForceReportFailureKind, ForceReportOutcome, ReceivePack,
                ReceivePackBridgeError, ReceivePackDeadlines, WriteStats, ZERO_OID,
                classify_force_report_error, classify_force_report_result,
            },
            ssh,
        },
        pack::{PackStreamError, RepoHandler, ReportedPackStream, monorepo::Monorepo},
    },
    common::{
        errors::{GithubSyncOperatorConflictKind, GithubSyncOperatorError, MegaError},
        utils::MEGA_BRANCH_NAME,
    },
    config::GithubSyncConfig,
    jupiter::{
        service::{
            storage_event::EventType,
            storage_event_emitter::{
                AdmissionDisposition, StorageEventEmitter, SyncTransitionSnapshot,
                build_github_sync_aborted_payload, build_github_sync_pushed_payload,
                log_github_sync_event_diagnostic, project_github_sync_event_diagnostic,
                project_safe_sync_event_fields,
            },
        },
        storage::{
            Storage,
            base_storage::StorageConnector,
            github_sync_cursor::{
                CompletedCursorCas, CursorCasPrecondition, CursorStorageError,
                GithubSyncCursorStorage, PrepareIntentRequest, SyncIntentKey, is_all_zero_oid,
            },
            github_sync_outbox::{ClaimedOutboxRow, GithubSyncOutboxStorage},
            mono_storage::MonoStorage,
        },
    },
};

const DEFAULT_WORKER_LEASE_TTL: Duration = Duration::from_secs(60);

/// Default interval between outbound worker polling sweeps (`OX-47`).
pub const DEFAULT_WORKER_POLL_INTERVAL: Duration = Duration::from_secs(1);

/// Bounded wait allowed for outbound worker + pack child tasks to finish on
/// graceful shutdown (`OX-47` AC-2).
pub const DEFAULT_WORKER_SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(10);

/// Input to pure Q2 `have` base selection (`OX-73`).
/// Intentionally omits unnegotiated client `have`s and queue-wide landed IDs
/// so they can never be mistaken for a proven remote base (`OX-73` AC-6).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HaveSelectionInput<'a> {
    pub cursor: Option<&'a github_sync_cursor::Model>,
    pub current_remote: &'a str,
    pub advertised_main_tip: &'a str,
    pub local_commit_exists: bool,
}

/// Outcome of Q2 `have` base selection (`OX-73`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum HaveSelection {
    /// Proven incremental base (`have=[C]`).
    Incremental(String),
    /// Full pack (`have=[]`) with reason tag.
    Full(&'static str),
}

impl HaveSelection {
    pub fn into_have_list(self) -> Vec<String> {
        match self {
            Self::Incremental(oid) => vec![oid],
            Self::Full(_) => Vec::new(),
        }
    }
}

/// Pure Q2 preflight `have` base selection (`OX-73`, `github-sync.md` Q2).
///
/// Selects `have=[C]` if and only if:
/// 1. `cursor` exists with non-empty, non-zero `last_pushed = Some(C)` (AC-1).
/// 2. `cursor.remote == current_remote` (AC-2).
/// 3. `advertised_main_tip == C` (AC-4).
/// 4. `C` exists in local object storage (AC-3).
pub fn select_proven_have_base(input: &HaveSelectionInput<'_>) -> HaveSelection {
    let Some(cursor) = input.cursor else {
        return HaveSelection::Full("no_cursor");
    };
    let Some(last_pushed) = cursor.last_pushed.as_deref() else {
        return HaveSelection::Full("no_last_pushed");
    };
    if last_pushed.is_empty() || last_pushed.bytes().all(|b| b == b'0') {
        return HaveSelection::Full("zero_last_pushed");
    }
    if cursor.remote != input.current_remote {
        return HaveSelection::Full("remote_changed");
    }
    if input.advertised_main_tip != last_pushed {
        return HaveSelection::Full("advertisement_mismatch");
    }
    if !input.local_commit_exists {
        return HaveSelection::Full("local_commit_missing");
    }
    HaveSelection::Incremental(last_pushed.to_owned())
}

/// Resolve Q2 `have` base against real `MonoStorage` commit existence (`OX-73`).
pub async fn resolve_proven_have_base(
    mono: &MonoStorage,
    cursor: Option<&github_sync_cursor::Model>,
    current_remote: &str,
    advertised_main_tip: &str,
) -> Result<HaveSelection, MegaError> {
    let local_commit_exists = match cursor.and_then(|c| c.last_pushed.as_deref()) {
        Some(oid)
            if !oid.is_empty()
                && !oid.bytes().all(|b| b == b'0')
                && cursor.is_some_and(|c| c.remote == current_remote)
                && advertised_main_tip == oid =>
        {
            mono.get_commit_by_hash(oid).await?.is_some()
        }
        _ => false,
    };
    Ok(select_proven_have_base(&HaveSelectionInput {
        cursor,
        current_remote,
        advertised_main_tip,
        local_commit_exists,
    }))
}

/// Input to the pre-send binding & remote-tip fence (`OX-74`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PreSendFenceInput {
    pub binding_id: String,
    pub expected_path: String,
    pub expected_remote: String,
    pub expected_config_identity: String,
    /// Generation observed at preflight; if the cursor's persisted generation
    /// changed before `write_pack`, the stale preflight authorization is
    /// refused (`OX-74` AC-6).
    pub preflight_generation: i64,
    /// Advertised `refs/heads/main` tip read from SSH receive-pack immediately
    /// prior to `write_pack`.
    pub advertised_main_tip: String,
    /// Optional CAS precondition for Q4 self-completion when GitHub already
    /// advertises `in_flight.new_oid`.
    pub cas_precondition: Option<CursorCasPrecondition>,
}

/// Decision returned by [`evaluate_pre_send_fence`] (`OX-74`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum PreSendDecision {
    /// All binding identities (`path`, `remote`, `config_identity`),
    /// `generation`, and `advertised_main_tip == in_flight.remote_old` matched.
    AllowSend {
        cursor: github_sync_cursor::Model,
        remote_old: String,
        new_oid: String,
    },
    /// GitHub already advertises `in_flight.new_oid`; self-completed via
    /// `OX-36`/`OX-14` without sending receive-pack.
    SelfCompleted(CompletedCursorCas),
    /// Denied due to identity/config mismatch or remote divergence/third OID;
    /// binding was parked via `OX-36` `park_binding` and no command may be sent.
    Parked {
        cursor: github_sync_cursor::Model,
        reason: String,
        /// `true` iff this evaluation committed a new transition into `parked`
        /// (`OX-112` AC-1/AC-2); `false` if the binding was already `parked`.
        newly_parked: bool,
    },
    /// Denied because preflight `generation` went stale before send (`OX-74` AC-6).
    StaleGeneration {
        expected_generation: i64,
        actual_generation: i64,
    },
}

/// Evaluate the pre-send binding identity, `generation`, and SSH advertisement
/// tip fence immediately before `write_pack` (`OX-74`).
///
/// - Refuses stale `preflight_generation` without reusing old permission (AC-6).
/// - Compares `path`, `remote`, and `config_identity` against persisted cursor
///   (AC-1, AC-2, AC-3).
/// - Requires `advertised_main_tip == in_flight.remote_old` immediately before
///   sending (AC-4).
/// - Treats any third remote OID (including GitHub-side merges) as divergence:
///   calls `OX-36` `park_binding` and forbids sending (AC-5, AC-7).
pub async fn evaluate_pre_send_fence(
    cursor_storage: &GithubSyncCursorStorage,
    input: &PreSendFenceInput,
) -> Result<PreSendDecision, CursorStorageError> {
    let cursor = cursor_storage
        .get_cursor(&input.binding_id)
        .await?
        .ok_or_else(|| CursorStorageError::PreconditionMismatch {
            binding_id: input.binding_id.clone(),
            reason: "cursor row not found for pre-send fence".to_owned(),
        })?;

    // AC-6: refuse if preflight generation changed before send.
    if cursor.generation != input.preflight_generation {
        return Ok(PreSendDecision::StaleGeneration {
            expected_generation: input.preflight_generation,
            actual_generation: cursor.generation,
        });
    }

    // AC-1, AC-2, AC-3: compare binding path, remote, and config identity.
    if cursor.path != input.expected_path
        || cursor.remote != input.expected_remote
        || cursor.config_identity.as_deref() != Some(input.expected_config_identity.as_str())
    {
        let was_parked = cursor.state == "parked";
        let reason = format!(
            "pre-send binding identity mismatch: cursor (path='{}', remote='{}', cfg={:?}) != \
             expected (path='{}', remote='{}', cfg='{}')",
            cursor.path,
            cursor.remote,
            cursor.config_identity,
            input.expected_path,
            input.expected_remote,
            input.expected_config_identity,
        );
        let parked = cursor_storage
            .park_binding(&input.binding_id, cursor.generation, &reason)
            .await?;
        return Ok(PreSendDecision::Parked {
            cursor: parked,
            reason,
            newly_parked: !was_parked,
        });
    }

    // AC-4: require active durable `in_flight` intent.
    let (Some(in_flight_new), Some(in_flight_old)) = (
        cursor.in_flight_new_oid.clone(),
        cursor.in_flight_remote_old.clone(),
    ) else {
        let was_parked = cursor.state == "parked";
        let reason = "pre-send fence missing durable in_flight intent".to_owned();
        let parked = cursor_storage
            .park_binding(&input.binding_id, cursor.generation, &reason)
            .await?;
        return Ok(PreSendDecision::Parked {
            cursor: parked,
            reason,
            newly_parked: !was_parked,
        });
    };

    // Q4 crash-after-accept & OX-26 AC-3 abort-vs-remote-accept race:
    // EVEN IF the binding was parked by `operator_abort` (which preserves
    // `in_flight_*`), if remote already advertises `in_flight.new_oid`,
    // Q4 self-complete via `OX-36` MUST still run and CAS cleanly!
    if !is_all_zero_oid(&in_flight_new)
        && input.advertised_main_tip == in_flight_new
        && let Some(pre) = input.cas_precondition.as_ref()
    {
        let done = cursor_storage
            .self_complete_in_flight(pre, &in_flight_new)
            .await?;
        return Ok(PreSendDecision::SelfCompleted(done));
    }

    // Q7 AC-4/AC-5: once parked (and remote did NOT already accept `in_flight.new_oid`),
    // automatic attempts MUST stay parked and never emit receive-pack commands.
    if cursor.state == "parked" {
        let reason = cursor
            .park_reason
            .clone()
            .unwrap_or_else(|| "binding is parked".to_owned());
        return Ok(PreSendDecision::Parked {
            cursor,
            reason,
            newly_parked: false,
        });
    }

    let adv_is_zero =
        input.advertised_main_tip.is_empty() || is_all_zero_oid(&input.advertised_main_tip);
    let old_is_zero = is_all_zero_oid(&in_flight_old);

    if (adv_is_zero && old_is_zero) || input.advertised_main_tip == in_flight_old {
        return Ok(PreSendDecision::AllowSend {
            cursor,
            remote_old: in_flight_old,
            new_oid: in_flight_new,
        });
    }

    // AC-5 & AC-7: third remote OID (including GitHub-side merges) or tip mismatch
    // parks via OX-36 and forbids sending any receive-pack command.
    let reason = format!(
        "pre-send remote tip divergence: advertised '{}' != in_flight.remote_old '{}'",
        input.advertised_main_tip, in_flight_old
    );
    let parked = cursor_storage
        .park_binding(&input.binding_id, cursor.generation, &reason)
        .await?;
    Ok(PreSendDecision::Parked {
        cursor: parked,
        reason,
        newly_parked: true,
    })
}

/// Send a bridged reported pack over `receive` and read the remote
/// `report-status` ONLY if pack streaming completed with clean EOF (`OX-72`).
///
/// Any `PackStreamError` or transport failure aborts `receive` before
/// `read_report`, never commits a GitHub success result, and returns the exact
/// `PackStreamError` without generalization.
pub async fn send_reported_pack(
    receive: &mut ReceivePack,
    new_oid: &str,
    bridge: PackBridge,
) -> Result<WriteStats, ReceivePackBridgeError> {
    let never = CancellationToken::new();
    send_reported_pack_cancellable(receive, new_oid, bridge, &never).await
}

/// Cancellation-aware variant of [`send_reported_pack`] (`OX-26` AC-1).
pub async fn send_reported_pack_cancellable(
    receive: &mut ReceivePack,
    new_oid: &str,
    bridge: PackBridge,
    cancel: &CancellationToken,
) -> Result<WriteStats, ReceivePackBridgeError> {
    let stats = receive
        .write_bridged_pack_cancellable(new_oid, bridge, cancel)
        .await?;
    receive
        .read_report_cancellable(!stats.missing_sideband, cancel)
        .await?;
    Ok(stats)
}

/// Convenience wrapper bridging a Q6a [`ReportedPackStream`] via `OX-49`
/// [`PackBridge::from_reported_stream`] and executing [`send_reported_pack`]
/// (`OX-72`).
pub async fn send_reported_stream(
    receive: &mut ReceivePack,
    new_oid: &str,
    stream: ReportedPackStream,
) -> Result<WriteStats, ReceivePackBridgeError> {
    let bridge = PackBridge::from_reported_stream(stream);
    send_reported_pack(receive, new_oid, bridge).await
}

/// Outcome of a single worker processing attempt on a binding (`OX-01`, `OX-235`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum WorkerAttemptOutcome {
    /// No uncompleted claimable outbox row available for this binding.
    Idle,
    /// Full GS-15 receive-pack succeeded and `OX-14` SQL CAS atomically updated
    /// cursor + completed outbox.
    Pushed {
        row_id: i64,
        new_oid: String,
        have_used: Vec<String>,
        pack_bytes: u64,
        generation: i64,
    },
    /// GitHub already advertised `in_flight.new_oid`; self-completed via
    /// `OX-36`/`OX-14` without re-sending receive-pack.
    SelfCompleted {
        row_id: i64,
        new_oid: String,
        generation: i64,
    },
    /// Binding was parked via `OX-36` due to identity mismatch, remote
    /// divergence, or rejection; outbox stays pending.
    Parked { row_id: i64, reason: String },
    /// Preflight `generation` changed before send; attempt aborted cleanly.
    StaleGeneration {
        row_id: i64,
        expected_generation: i64,
        actual_generation: i64,
    },
    /// SSH, transport, pack-stream, or CAS failure; outbox stays pending and
    /// cursor stays unchanged for retry.
    Failed { row_id: i64, error: String },
    /// Attempt was cancelled by graceful service shutdown (`OX-47`) or operator
    /// abort (`OX-26`); outbox remains pending for replay on restart.
    Cancelled { row_id: i64 },
}

struct ActiveAttemptGuard {
    counter: Arc<AtomicUsize>,
}

impl ActiveAttemptGuard {
    fn enter(counter: &Arc<AtomicUsize>) -> Self {
        counter.fetch_add(1, Ordering::SeqCst);
        Self {
            counter: Arc::clone(counter),
        }
    }
}

impl Drop for ActiveAttemptGuard {
    fn drop(&mut self) {
        self.counter.fetch_sub(1, Ordering::SeqCst);
    }
}

/// Default interval for cross-replica cancel `generation` polling during an
/// active send/report (`OX-26` AC-2).
pub const DEFAULT_GENERATION_POLL_INTERVAL: Duration = Duration::from_millis(100);

type GlobalCancelMap = HashMap<String, Vec<(u64, CancellationToken)>>;

fn global_binding_cancels() -> &'static Mutex<GlobalCancelMap> {
    static MAP: OnceLock<Mutex<GlobalCancelMap>> = OnceLock::new();
    MAP.get_or_init(|| Mutex::new(HashMap::new()))
}

static BINDING_CANCEL_SEQ: AtomicU64 = AtomicU64::new(1);

/// Signal cancellation to any active outbound worker attempt currently running
/// for `binding_id` in this process (`OX-26` AC-1, `OX-16` AC-5).
pub fn cancel_active_binding(binding_id: &str) -> bool {
    let mut cancelled = false;
    if let Ok(guard) = global_binding_cancels().lock()
        && let Some(entries) = guard.get(binding_id)
    {
        for (_, token) in entries {
            token.cancel();
            cancelled = true;
        }
    }
    cancelled
}

struct BindingCancelGuard {
    registry: Arc<Mutex<HashMap<String, CancellationToken>>>,
    binding_id: String,
    global_id: u64,
}

impl BindingCancelGuard {
    fn register(
        registry: &Arc<Mutex<HashMap<String, CancellationToken>>>,
        binding_id: &str,
        token: CancellationToken,
    ) -> Self {
        let global_id = BINDING_CANCEL_SEQ.fetch_add(1, Ordering::Relaxed);
        if let Ok(mut guard) = registry.lock() {
            guard.insert(binding_id.to_owned(), token.clone());
        }
        if let Ok(mut global) = global_binding_cancels().lock() {
            global
                .entry(binding_id.to_owned())
                .or_default()
                .push((global_id, token));
        }
        Self {
            registry: Arc::clone(registry),
            binding_id: binding_id.to_owned(),
            global_id,
        }
    }
}

impl Drop for BindingCancelGuard {
    fn drop(&mut self) {
        if let Ok(mut guard) = self.registry.lock() {
            guard.remove(&self.binding_id);
        }
        if let Ok(mut global) = global_binding_cancels().lock()
            && let Some(entries) = global.get_mut(&self.binding_id)
        {
            entries.retain(|(id, _)| *id != self.global_id);
            if entries.is_empty() {
                global.remove(&self.binding_id);
            }
        }
    }
}

/// Outbound GitHub sync worker orchestrating FIFO outbox claims (`OX-34`),
/// durable pre-send intent preparation (`OX-71`), Q2 `have` base selection
/// (`OX-73`), pre-send identity/tip fencing (`OX-74`), Q6a/Q6b reported pack
/// streaming via `OX-72`, atomic `OX-14`/`OX-186` completion (`OX-01`), and
/// per-binding cross-request / cross-replica cancellation (`OX-26`).
///
/// Pure passive dependency holder at construction time (`AppContext::new` only
/// injects dependencies without implicitly spawning pushes — `OX-47` AC-1).
#[derive(Clone)]
pub struct GithubSyncWorker {
    storage: Storage,
    git_object_cache: Arc<GitObjectCache>,
    config: GithubSyncConfig,
    lease_ttl: Duration,
    deadlines: ReceivePackDeadlines,
    active_attempts: Arc<AtomicUsize>,
    binding_cancels: Arc<Mutex<HashMap<String, CancellationToken>>>,
    generation_poll_interval: Duration,
}

impl GithubSyncWorker {
    pub fn new(
        storage: Storage,
        git_object_cache: Arc<GitObjectCache>,
        config: GithubSyncConfig,
    ) -> Self {
        let deadlines = ReceivePackDeadlines::from_config(&config);
        Self {
            storage,
            git_object_cache,
            config,
            lease_ttl: DEFAULT_WORKER_LEASE_TTL,
            deadlines,
            active_attempts: Arc::new(AtomicUsize::new(0)),
            binding_cancels: Arc::new(Mutex::new(HashMap::new())),
            generation_poll_interval: DEFAULT_GENERATION_POLL_INTERVAL,
        }
    }

    pub fn with_generation_poll_interval(mut self, interval: Duration) -> Self {
        self.generation_poll_interval = interval;
        self
    }

    /// Trigger the per-binding cross-request cancel handle on this replica
    /// (`OX-26` AC-1), boundedly interrupting any blocked `write_pack` or
    /// `read_report`, dropping the `ReportedPackStream`, and joining child
    /// tasks. Returns `true` if an active attempt was signalled.
    pub fn cancel_binding(&self, binding_id: &str) -> bool {
        if let Ok(guard) = self.binding_cancels.lock()
            && let Some(token) = guard.get(binding_id)
        {
            token.cancel();
            return true;
        }
        false
    }

    /// Execute operator abort for `binding_id` (`OX-26` AC-1/2/3, Q7 AC-4/5):
    /// 1. Signals the local per-binding cancel handle to boundedly interrupt
    ///    any blocked send/report on this replica.
    /// 2. Atomically parks an active `in_flight` cursor (`generation + 1`)
    ///    while preserving `in_flight_*` so a remote-accept race still
    ///    self-completes via `OX-36`.
    pub async fn operator_abort_binding(
        &self,
        binding_id: &str,
        reason: &str,
    ) -> Result<Option<github_sync_cursor::Model>, MegaError> {
        let _ = self.cancel_binding(binding_id);
        self.cursor_storage()
            .operator_abort_park(binding_id, reason)
            .await
            .map_err(MegaError::from)
    }

    /// Number of currently executing outbound sync attempts (including pack
    /// streaming / child task joins). Drops to `0` once shutdown joins (`OX-47`).
    pub fn active_attempt_count(&self) -> usize {
        self.active_attempts.load(Ordering::SeqCst)
    }

    /// Spawn the background outbound sync loop bound to `shutdown` (`OX-47`).
    ///
    /// Called exclusively from the HTTP service startup boundary
    /// (`http_server.rs`); `AppContext::new` never invokes this automatically.
    pub fn spawn_background(
        self: Arc<Self>,
        shutdown: CancellationToken,
        poll_interval: Duration,
    ) -> tokio::task::JoinHandle<()> {
        let interval_dur = if poll_interval.is_zero() {
            Duration::from_millis(10)
        } else {
            poll_interval
        };
        tokio::spawn(async move {
            loop {
                if shutdown.is_cancelled() {
                    break;
                }
                let mut did_work = false;
                for binding in &self.config.bindings {
                    if shutdown.is_cancelled() {
                        break;
                    }
                    let claimed = tokio::select! {
                        biased;
                        _ = shutdown.cancelled() => break,
                        res = self.claim_next_for_binding(&binding.id) => match res {
                            Ok(opt) => opt,
                            Err(err) => {
                                tracing::warn!(
                                    binding_id = %binding.id,
                                    error = %err,
                                    "github_sync worker outbox claim failed"
                                );
                                None
                            }
                        },
                    };
                    if let Some(row) = claimed {
                        did_work = true;
                        match self.process_claimed_row_cancellable(row, &shutdown).await {
                            Ok(WorkerAttemptOutcome::Cancelled { row_id }) => {
                                tracing::info!(
                                    binding_id = %binding.id,
                                    row_id,
                                    "github_sync worker cancelled in-flight attempt on shutdown"
                                );
                                break;
                            }
                            Ok(WorkerAttemptOutcome::Failed { row_id, error }) => {
                                tracing::warn!(
                                    binding_id = %binding.id,
                                    row_id,
                                    error = %error,
                                    "github_sync worker attempt failed; outbox preserved for retry"
                                );
                            }
                            Ok(_) => {}
                            Err(err) => {
                                tracing::warn!(
                                    binding_id = %binding.id,
                                    error = %err,
                                    "github_sync worker attempt returned storage error"
                                );
                            }
                        }
                    }
                }
                if shutdown.is_cancelled() {
                    break;
                }
                if !did_work {
                    tokio::select! {
                        biased;
                        _ = shutdown.cancelled() => break,
                        _ = tokio::time::sleep(interval_dur) => {}
                    }
                }
            }
        })
    }

    /// Cancel `shutdown` and bounded-join a background worker task (`OX-47` AC-2).
    pub async fn shutdown_and_join(
        mut handle: tokio::task::JoinHandle<()>,
        shutdown: &CancellationToken,
        timeout: Duration,
    ) -> Result<(), MegaError> {
        shutdown.cancel();
        match tokio::time::timeout(timeout, &mut handle).await {
            Ok(Ok(())) => Ok(()),
            Ok(Err(err)) => Err(MegaError::Other(format!(
                "github_sync worker task panicked during shutdown: {err}"
            ))),
            Err(_) => {
                handle.abort();
                let _ = handle.await;
                Err(MegaError::Other(
                    "github_sync worker task exceeded shutdown deadline and was aborted".to_owned(),
                ))
            }
        }
    }

    pub fn with_lease_ttl(mut self, lease_ttl: Duration) -> Self {
        self.lease_ttl = lease_ttl;
        self
    }

    pub fn with_deadlines(mut self, deadlines: ReceivePackDeadlines) -> Self {
        self.deadlines = deadlines;
        self
    }

    pub fn config(&self) -> &GithubSyncConfig {
        &self.config
    }

    pub fn cursor_storage(&self) -> GithubSyncCursorStorage {
        GithubSyncCursorStorage::new(self.storage.mono_storage().base.clone())
    }

    fn build_monorepo(&self, path: &str) -> Monorepo {
        Monorepo {
            storage: self.storage.clone(),
            git_object_cache: Arc::clone(&self.git_object_cache),
            path: PathBuf::from(path),
            base_branch: MEGA_BRANCH_NAME.to_owned(),
            pack_commit_ids: Mutex::new(HashSet::new()),
            new_commit_ids: Mutex::new(HashSet::new()),
            no_op_notice: Mutex::new(None),
            push_chain_cache: Mutex::new(HashMap::new()),
            cl_link: Arc::new(RwLock::new(None)),
            username: None,
            command_list: Mutex::new(Vec::new()),
        }
    }

    /// Claim the oldest uncompleted outbox row for `binding_id` via `OX-34`
    /// FIFO lease (committing the claim txn before network I/O) (`OX-01`, `OX-235`).
    pub async fn claim_next_for_binding(
        &self,
        binding_id: &str,
    ) -> Result<Option<ClaimedOutboxRow>, MegaError> {
        let conn = self.storage.mono_storage().get_connection().clone();
        Ok(GithubSyncOutboxStorage::claim_next_fifo(&conn, binding_id, self.lease_ttl).await?)
    }

    /// Claim the oldest uncompleted outbox row for `binding_id` via `OX-34`
    /// FIFO lease (committing the claim txn before network I/O) and process one
    /// outbound sync attempt (`OX-01`).
    pub async fn process_next_for_binding(
        &self,
        binding_id: &str,
    ) -> Result<WorkerAttemptOutcome, MegaError> {
        let Some(claimed) = self.claim_next_for_binding(binding_id).await? else {
            return Ok(WorkerAttemptOutcome::Idle);
        };
        self.process_claimed_row(claimed).await
    }

    /// Run one FIFO replay/sync pass across all configured bindings (`OX-25`, `OX-47`).
    pub async fn replay_once_all_bindings(
        &self,
    ) -> Result<Vec<(String, WorkerAttemptOutcome)>, MegaError> {
        let mut outcomes = Vec::with_capacity(self.config.bindings.len());
        for binding in &self.config.bindings {
            let outcome = self.process_next_for_binding(&binding.id).await?;
            outcomes.push((binding.id.clone(), outcome));
        }
        Ok(outcomes)
    }

    /// Process a specific claimed outbox row using its frozen identity and
    /// `OX-186` lease token (`OX-01`, `OX-235`).
    pub async fn process_claimed_row(
        &self,
        claimed: ClaimedOutboxRow,
    ) -> Result<WorkerAttemptOutcome, MegaError> {
        let never_cancel = CancellationToken::new();
        self.process_claimed_row_cancellable(claimed, &never_cancel)
            .await
    }

    /// Process a claimed outbox row while observing `cancel` to abort SSH I/O,
    /// cancel and bounded-join `OX-33` pack child tasks, and leave the outbox
    /// pending for restart replay (`OX-47` AC-2).
    pub async fn process_claimed_row_cancellable(
        &self,
        claimed: ClaimedOutboxRow,
        cancel: &CancellationToken,
    ) -> Result<WorkerAttemptOutcome, MegaError> {
        let _active_guard = ActiveAttemptGuard::enter(&self.active_attempts);
        let row_id = claimed.row_id();
        let binding_id = claimed.binding_id().to_owned();
        let attempt_cancel = cancel.child_token();
        let _binding_cancel_guard = BindingCancelGuard::register(
            &self.binding_cancels,
            &binding_id,
            attempt_cancel.clone(),
        );
        if attempt_cancel.is_cancelled() {
            return Ok(WorkerAttemptOutcome::Cancelled { row_id });
        }
        let path = claimed.path().to_owned();
        let remote = claimed.remote().to_owned();
        let config_identity = claimed.config_identity().to_owned();
        let new_oid = claimed.event.new_oid.clone();
        let lease_token = claimed.lease_token.clone();

        let cursor_storage = self.cursor_storage();

        // Step 1: Connect SSH and read remote receive-pack advertisement.
        let mut session = tokio::select! {
            biased;
            _ = attempt_cancel.cancelled() => return Ok(WorkerAttemptOutcome::Cancelled { row_id }),
            res = ssh::connect(&self.config) => match res {
                Ok(s) => s,
                Err(err) => {
                    return Ok(WorkerAttemptOutcome::Failed {
                        row_id,
                        error: format!("ssh connect failed: {err}"),
                    });
                }
            }
        };
        let mut receive = tokio::select! {
            biased;
            _ = attempt_cancel.cancelled() => return Ok(WorkerAttemptOutcome::Cancelled { row_id }),
            res = send_pack::begin_with_deadlines(&mut session, &remote, self.deadlines) => match res {
                Ok(r) => r,
                Err(err) => {
                    return Ok(WorkerAttemptOutcome::Failed {
                        row_id,
                        error: format!("receive-pack begin failed: {err}"),
                    });
                }
            }
        };
        let advertised_tip = receive.advertisement.main_tip.clone();

        // Step 2: Check existing cursor state before preparing intent.
        let existing_cursor = cursor_storage.get_cursor(&binding_id).await?;
        let remote_old = if let Some(ref cur) = existing_cursor {
            if let Some(existing_old) = cur.in_flight_remote_old.as_ref() {
                // Active in-flight intent: preserve its original remote_old for Q4/Q5 recovery.
                existing_old.clone()
            } else {
                // Already parked with no in-flight intent: no state transition,
                // never mutate cursor, never send receive-pack, and emit zero events (`OX-112` AC-2).
                if cur.state == "parked" {
                    let reason = cur
                        .park_reason
                        .clone()
                        .unwrap_or_else(|| "binding is parked".to_owned());
                    receive.abort().await;
                    return Ok(WorkerAttemptOutcome::Parked { row_id, reason });
                }
                // Check identity and divergence against existing cursor before mutating in_flight.
                let identity_mismatch = cur.path != path
                    || cur.remote != remote
                    || (cur.config_identity.is_some()
                        && cur.config_identity.as_deref() != Some(config_identity.as_str()));
                if identity_mismatch {
                    let reason = format!(
                        "cursor identity mismatch before prepare: cursor ({}, {}, {:?}) != \
                         outbox ({}, {}, {})",
                        cur.path, cur.remote, cur.config_identity, path, remote, config_identity
                    );
                    let parked = cursor_storage
                        .park_binding(&binding_id, cur.generation, &reason)
                        .await?;
                    receive.abort().await;
                    let _disposition = emit_committed_policy_abort_event(
                        &self.storage.storage_event_emitter,
                        &parked,
                        Some(row_id),
                        "policy_abort_identity_mismatch",
                        cur.last_pushed.as_deref(),
                        Some(&new_oid),
                        non_zero_oid_opt(&advertised_tip),
                    );
                    return Ok(WorkerAttemptOutcome::Parked { row_id, reason });
                }
                let expected_tip = cur.last_pushed.as_deref().unwrap_or(ZERO_OID);
                let adv_norm = if advertised_tip.is_empty() || is_all_zero_oid(&advertised_tip) {
                    ZERO_OID
                } else {
                    advertised_tip.as_str()
                };
                if adv_norm != expected_tip {
                    let reason = format!(
                        "remote diverged before prepare: advertised '{adv_norm}' != expected '{expected_tip}'"
                    );
                    let parked = cursor_storage
                        .park_binding(&binding_id, cur.generation, &reason)
                        .await?;
                    receive.abort().await;
                    let _disposition = emit_committed_policy_abort_event(
                        &self.storage.storage_event_emitter,
                        &parked,
                        Some(row_id),
                        "policy_abort_remote_diverged",
                        cur.last_pushed.as_deref(),
                        Some(&new_oid),
                        non_zero_oid_opt(&advertised_tip),
                    );
                    return Ok(WorkerAttemptOutcome::Parked { row_id, reason });
                }
                advertised_tip.clone()
            }
        } else {
            // Brand-new binding with no cursor row yet: remote must be empty/zeros.
            if !advertised_tip.is_empty() && !is_all_zero_oid(&advertised_tip) {
                // Seed base cursor row via prepare? No — don't set in_flight on a diverged repo;
                // park cleanly by seeding a cursor row if needed or failing closed.
                let prepared = cursor_storage
                    .prepare_in_flight_intent(&PrepareIntentRequest {
                        key: SyncIntentKey {
                            binding_id: binding_id.clone(),
                            remote: remote.clone(),
                            local_oid: new_oid.clone(),
                            remote_old: ZERO_OID.to_owned(),
                        },
                        path: path.clone(),
                        config_identity: Some(config_identity.clone()),
                        outbox_row_id: Some(row_id),
                    })
                    .await;
                if let Ok(prep) = prepared {
                    let reason = format!(
                        "non-empty remote '{advertised_tip}' on binding without prior last_pushed"
                    );
                    let parked = cursor_storage
                        .park_binding(&binding_id, prep.cursor.generation, &reason)
                        .await?;
                    receive.abort().await;
                    let _disposition = emit_committed_policy_abort_event(
                        &self.storage.storage_event_emitter,
                        &parked,
                        Some(row_id),
                        "policy_abort_remote_diverged",
                        None,
                        Some(&new_oid),
                        non_zero_oid_opt(&advertised_tip),
                    );
                    return Ok(WorkerAttemptOutcome::Parked { row_id, reason });
                }
            }
            if advertised_tip.is_empty() {
                ZERO_OID.to_owned()
            } else {
                advertised_tip.clone()
            }
        };

        // Step 3 (AC-2): Durably commit pre-send `in_flight` intent via OX-71 BEFORE sending.
        let prepared = match cursor_storage
            .prepare_in_flight_intent(&PrepareIntentRequest {
                key: SyncIntentKey {
                    binding_id: binding_id.clone(),
                    remote: remote.clone(),
                    local_oid: new_oid.clone(),
                    remote_old: remote_old.clone(),
                },
                path: path.clone(),
                config_identity: Some(config_identity.clone()),
                outbox_row_id: Some(row_id),
            })
            .await
        {
            Ok(p) => p,
            Err(err) => {
                receive.abort().await;
                return Ok(WorkerAttemptOutcome::Failed {
                    row_id,
                    error: format!("prepare in_flight intent failed: {err}"),
                });
            }
        };

        let preflight_generation = prepared.cursor.generation;
        let cas_pre = CursorCasPrecondition {
            expected_last_pushed: prepared.cursor.last_pushed.clone(),
            intent_key: prepared.intent.key.clone(),
            expected_generation: preflight_generation,
            outbox_row_id: row_id,
            lease_token,
        };

        // Step 4 (AC-3): Evaluate OX-74 pre-send identity, generation, and tip fence.
        let (fenced_cursor, fenced_new_oid) = match evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: binding_id.clone(),
                expected_path: path.clone(),
                expected_remote: remote.clone(),
                expected_config_identity: config_identity.clone(),
                preflight_generation,
                advertised_main_tip: advertised_tip.clone(),
                cas_precondition: Some(cas_pre.clone()),
            },
        )
        .await?
        {
            PreSendDecision::AllowSend {
                cursor, new_oid, ..
            } => (cursor, new_oid),
            PreSendDecision::SelfCompleted(done) => {
                receive.abort().await;
                return Ok(WorkerAttemptOutcome::SelfCompleted {
                    row_id,
                    new_oid,
                    generation: done.cursor.generation,
                });
            }
            PreSendDecision::Parked {
                cursor,
                reason,
                newly_parked,
            } => {
                receive.abort().await;
                if newly_parked {
                    let reason_code = policy_abort_reason_code(&reason);
                    let _disposition = emit_committed_policy_abort_event(
                        &self.storage.storage_event_emitter,
                        &cursor,
                        Some(row_id),
                        reason_code,
                        cas_pre.expected_last_pushed.as_deref(),
                        Some(&new_oid),
                        non_zero_oid_opt(&advertised_tip),
                    );
                }
                return Ok(WorkerAttemptOutcome::Parked { row_id, reason });
            }
            PreSendDecision::StaleGeneration {
                expected_generation,
                actual_generation,
            } => {
                receive.abort().await;
                return Ok(WorkerAttemptOutcome::StaleGeneration {
                    row_id,
                    expected_generation,
                    actual_generation,
                });
            }
        };

        // OX-26 AC-2: Observe cross-replica cancel `generation` mutations while
        // the send/report phase runs so a park committed on another replica
        // boundedly interrupts this replica's blocked SSH I/O and pack stream.
        let watcher_stop = CancellationToken::new();
        let gen_watcher = {
            let watcher_cursor = cursor_storage.clone();
            let watcher_binding = binding_id.clone();
            let watcher_attempt_cancel = attempt_cancel.clone();
            let watcher_stop_child = watcher_stop.clone();
            let poll_every = if self.generation_poll_interval.is_zero() {
                Duration::from_millis(25)
            } else {
                self.generation_poll_interval
            };
            tokio::spawn(async move {
                loop {
                    tokio::select! {
                        biased;
                        _ = watcher_stop_child.cancelled() => return,
                        _ = watcher_attempt_cancel.cancelled() => return,
                        _ = tokio::time::sleep(poll_every) => {}
                    }
                    if let Ok(Some(current_gen)) =
                        watcher_cursor.current_generation(&watcher_binding).await
                        && current_gen != preflight_generation
                    {
                        watcher_attempt_cancel.cancel();
                        return;
                    }
                }
            })
        };

        // Step 5 & 6: Either send packless Git delete (`OX-44`) or stream Q6a/Q6b
        // reported pack via `OX-72` bridge (`OX-01`), then wait for full GS-15
        // `unpack ok` + `ok refs/heads/main` + `exit-status=0`.
        let is_delete =
            claimed.event.kind == crate::callisto::github_sync_outbox::OutboxEventKind::Delete;
        let send_phase_res: Result<(Vec<String>, u64), WorkerAttemptOutcome> = if is_delete {
            if !is_all_zero_oid(&fenced_new_oid) {
                receive.abort().await;
                Err(WorkerAttemptOutcome::Failed {
                    row_id,
                    error: format!("delete outbox row has non-zero new_oid '{fenced_new_oid}'"),
                })
            } else {
                // OX-44 AC-1: send `old=remote_old, new=zeros` with zero pack bytes (no pack built).
                let stats_res = tokio::select! {
                    biased;
                    _ = attempt_cancel.cancelled() => {
                        receive.abort().await;
                        Err(WorkerAttemptOutcome::Cancelled { row_id })
                    }
                    res = receive.write_pack(&fenced_new_oid, std::iter::empty::<&[u8]>()) => {
                        res.map_err(|err| WorkerAttemptOutcome::Failed {
                            row_id,
                            error: format!("delete receive-pack write failed: {err}"),
                        })
                    }
                };
                match stats_res {
                    Err(outcome) => Err(outcome),
                    Ok(stats) => {
                        match receive
                            .read_report_cancellable(!stats.missing_sideband, &attempt_cancel)
                            .await
                        {
                            Ok(()) => Ok((Vec::new(), stats.pack_bytes)),
                            Err(ReceivePackBridgeError::Cancelled) => {
                                Err(WorkerAttemptOutcome::Cancelled { row_id })
                            }
                            Err(err) => {
                                let err_text = err.to_string();
                                // OX-44 AC-2: remote `ng` rejecting default-branch delete parks binding;
                                // cursor and outbox are never falsely marked succeeded.
                                if err_text.contains(send_pack::REPORT_NG) {
                                    let reason = format!("remote rejected main delete: {err_text}");
                                    let parked = cursor_storage
                                        .park_binding(&binding_id, preflight_generation, &reason)
                                        .await?;
                                    let _disposition = emit_committed_policy_abort_event(
                                        &self.storage.storage_event_emitter,
                                        &parked,
                                        Some(row_id),
                                        "policy_abort_delete_rejected",
                                        cas_pre.expected_last_pushed.as_deref(),
                                        Some(&fenced_new_oid),
                                        non_zero_oid_opt(&advertised_tip),
                                    );
                                    Err(WorkerAttemptOutcome::Parked { row_id, reason })
                                } else {
                                    Err(WorkerAttemptOutcome::Failed {
                                        row_id,
                                        error: err_text,
                                    })
                                }
                            }
                        }
                    }
                }
            }
        } else {
            // Step 5 (AC-3): Select proven Q2 `have` base via OX-73.
            let have_list = resolve_proven_have_base(
                &self.storage.mono_storage(),
                Some(&fenced_cursor),
                &remote,
                &advertised_tip,
            )
            .await?
            .into_have_list();

            if attempt_cancel.is_cancelled() {
                receive.abort().await;
                Err(WorkerAttemptOutcome::Cancelled { row_id })
            } else {
                // Step 6 (AC-4 & AC-5): Stream Q6a/Q6b reported pack via OX-72 bridge and wait for
                // complete GS-15 `unpack ok` + `ok refs/heads/main` + `exit-status=0`.
                let monorepo = self.build_monorepo(&path);
                let pack_stream_res = tokio::select! {
                    biased;
                    _ = attempt_cancel.cancelled() => {
                        receive.abort().await;
                        Err(WorkerAttemptOutcome::Cancelled { row_id })
                    }
                    res = monorepo.incremental_pack_reported(vec![fenced_new_oid.clone()], have_list.clone()) => {
                        match res {
                            Ok(s) => Ok(s),
                            Err(err) => {
                                receive.abort().await;
                                Err(WorkerAttemptOutcome::Failed {
                                    row_id,
                                    error: format!("incremental_pack_reported failed: {err}"),
                                })
                            }
                        }
                    }
                };
                match pack_stream_res {
                    Err(outcome) => Err(outcome),
                    Ok(pack_stream) => {
                        // Forward ReportedPackStream through a bounded 1-slot channel owned by a
                        // supervised guard task so cancellation deterministically runs
                        // `pack_stream.cancel_and_join().await` and joins all OX-33 child tasks
                        // before this attempt returns (`OX-47` AC-2, `OX-26` AC-1).
                        let (fwd_tx, fwd_rx) =
                            tokio::sync::mpsc::channel::<Result<Bytes, PackStreamError>>(1);
                        let guard_cancel = attempt_cancel.child_token();
                        let guard_cancel_for_task = guard_cancel.clone();
                        let pack_guard = tokio::spawn(async move {
                            let mut pack_stream = pack_stream;
                            loop {
                                let item = tokio::select! {
                                    biased;
                                    _ = guard_cancel_for_task.cancelled() => {
                                        pack_stream.cancel_and_join().await;
                                        return;
                                    }
                                    next = pack_stream.next() => next,
                                };
                                match item {
                                    Some(Ok(chunk)) => {
                                        let sent = tokio::select! {
                                            biased;
                                            _ = guard_cancel_for_task.cancelled() => false,
                                            res = fwd_tx.send(Ok(chunk)) => res.is_ok(),
                                        };
                                        if !sent {
                                            pack_stream.cancel_and_join().await;
                                            return;
                                        }
                                    }
                                    Some(Err(err)) => {
                                        let _ = fwd_tx.send(Err(err)).await;
                                        pack_stream.cancel_and_join().await;
                                        return;
                                    }
                                    None => {
                                        pack_stream.cancel_and_join().await;
                                        return;
                                    }
                                }
                            }
                        });

                        let bridge = PackBridge::spawn(ReceiverStream::new(fwd_rx));
                        match send_reported_pack_cancellable(
                            &mut receive,
                            &fenced_new_oid,
                            bridge,
                            &attempt_cancel,
                        )
                        .await
                        {
                            Ok(stats) => {
                                let _ = tokio::time::timeout(
                                    DEFAULT_WORKER_SHUTDOWN_TIMEOUT,
                                    pack_guard,
                                )
                                .await;
                                Ok((have_list, stats.pack_bytes))
                            }
                            Err(ReceivePackBridgeError::Cancelled) => {
                                guard_cancel.cancel();
                                let _ = tokio::time::timeout(
                                    DEFAULT_WORKER_SHUTDOWN_TIMEOUT,
                                    pack_guard,
                                )
                                .await;
                                Err(WorkerAttemptOutcome::Cancelled { row_id })
                            }
                            Err(err) => {
                                guard_cancel.cancel();
                                let _ = tokio::time::timeout(
                                    DEFAULT_WORKER_SHUTDOWN_TIMEOUT,
                                    pack_guard,
                                )
                                .await;
                                Err(WorkerAttemptOutcome::Failed {
                                    row_id,
                                    error: err.to_string(),
                                })
                            }
                        }
                    }
                }
            }
        };

        watcher_stop.cancel();
        let _ = tokio::time::timeout(DEFAULT_WORKER_SHUTDOWN_TIMEOUT, gen_watcher).await;

        let (have_list, pack_bytes) = match send_phase_res {
            Ok(v) => v,
            Err(outcome) => return Ok(outcome),
        };

        // Step 7 (AC-6 & OX-26 AC-2): Atomically advance cursor and complete outbox
        // row with OX-186 lease token via OX-14 SQL CAS. A stale `preflight_generation`
        // (e.g. from a cross-replica park) MUST NOT overwrite the newer park.
        match cursor_storage.complete_push_atomic(&cas_pre).await {
            Ok(done) => {
                // OX-52 AC-1..AC-4: Best-effort post-commit `pushed` event after
                // OX-14 cursor CAS commits. Drop dispositions never alter the
                // committed push outcome.
                let _disposition = emit_committed_pushed_event(
                    &self.storage.storage_event_emitter,
                    &done.cursor,
                    row_id,
                    cas_pre.expected_last_pushed.as_deref(),
                    &fenced_new_oid,
                );
                Ok(WorkerAttemptOutcome::Pushed {
                    row_id,
                    new_oid: fenced_new_oid,
                    have_used: have_list,
                    pack_bytes,
                    generation: done.cursor.generation,
                })
            }
            Err(CursorStorageError::PreconditionMismatch { reason, .. }) => {
                if let Ok(Some(actual_generation)) =
                    cursor_storage.current_generation(&binding_id).await
                    && actual_generation != preflight_generation
                {
                    return Ok(WorkerAttemptOutcome::StaleGeneration {
                        row_id,
                        expected_generation: preflight_generation,
                        actual_generation,
                    });
                }
                Ok(WorkerAttemptOutcome::Failed {
                    row_id,
                    error: format!("atomic cursor/outbox completion failed: {reason}"),
                })
            }
            Err(err) => Ok(WorkerAttemptOutcome::Failed {
                row_id,
                error: format!("atomic cursor/outbox completion failed: {err}"),
            }),
        }
    }
}

/// Best-effort post-commit `pushed` event admission for a committed worker push
/// CAS (`OX-52` AC-1..AC-4).
///
/// Projects safe fields via `OX-138`, derives deterministic `event_id` via
/// `OX-60`/`OX-88`, logs redacted diagnostic via `OX-140`, and admits through
/// `OX-89`'s `StorageEventEmitter::try_emit_github_sync`. Any drop disposition
/// is observational only and never alters committed sync state.
pub fn emit_committed_pushed_event(
    emitter: &StorageEventEmitter,
    cursor: &github_sync_cursor::Model,
    outbox_row_id: i64,
    old_oid: Option<&str>,
    new_oid: &str,
) -> Option<AdmissionDisposition> {
    let installation_id = emitter.installation_id().unwrap_or("");
    let occurred_at = cursor.updated_at.timestamp().max(0) as u64;
    let snapshot = SyncTransitionSnapshot {
        binding_id: &cursor.binding_id,
        path: Some(&cursor.path),
        outbox_row_id: Some(outbox_row_id),
        reason: None,
        old_oid,
        new_oid: Some(new_oid),
        observed_remote_oid: None,
    };
    let fields = match project_safe_sync_event_fields(&snapshot) {
        Ok(fields) => fields,
        Err(_) => {
            emitter.record_invalid_event(EventType::GithubSyncStateChanged);
            return None;
        }
    };
    let payload =
        build_github_sync_pushed_payload(installation_id, cursor.generation, occurred_at, &fields);
    let diag = project_github_sync_event_diagnostic(&payload);
    log_github_sync_event_diagnostic(emitter.installation_id(), &diag);
    Some(emitter.try_emit_github_sync(payload))
}

fn non_zero_oid_opt(raw: &str) -> Option<&str> {
    if raw.is_empty() || is_all_zero_oid(raw) {
        None
    } else {
        Some(raw)
    }
}

fn policy_abort_reason_code(reason: &str) -> &'static str {
    if reason.contains("identity mismatch") {
        "policy_abort_identity_mismatch"
    } else if reason.contains("delete") {
        "policy_abort_delete_rejected"
    } else {
        "policy_abort_remote_diverged"
    }
}

/// Best-effort post-commit `aborted` event admission for a worker pre-send
/// policy abort park CAS (`OX-112` AC-1..AC-4).
///
/// Reuses `OX-138` (`project_safe_sync_event_fields`), `OX-88`
/// (`build_github_sync_aborted_payload`), `OX-60` (`github_sync_event_id`),
/// `OX-140` diagnostic projection, and `OX-89` bounded admission. Any drop
/// disposition is observational only and never alters committed parked state.
pub fn emit_committed_policy_abort_event(
    emitter: &StorageEventEmitter,
    cursor: &github_sync_cursor::Model,
    outbox_row_id: Option<i64>,
    reason_code: &str,
    old_oid: Option<&str>,
    new_oid: Option<&str>,
    observed_remote_oid: Option<&str>,
) -> Option<AdmissionDisposition> {
    let installation_id = emitter.installation_id().unwrap_or("");
    let occurred_at = cursor.updated_at.timestamp().max(0) as u64;
    let snapshot = SyncTransitionSnapshot {
        binding_id: &cursor.binding_id,
        path: Some(&cursor.path),
        outbox_row_id,
        reason: Some(reason_code),
        old_oid,
        new_oid,
        observed_remote_oid,
    };
    let fields = match project_safe_sync_event_fields(&snapshot) {
        Ok(fields) => fields,
        Err(_) => {
            emitter.record_invalid_event(EventType::GithubSyncStateChanged);
            return None;
        }
    };
    let payload =
        build_github_sync_aborted_payload(installation_id, cursor.generation, occurred_at, &fields);
    let diag = project_github_sync_event_diagnostic(&payload);
    log_github_sync_event_diagnostic(emitter.installation_id(), &diag);
    Some(emitter.try_emit_github_sync(payload))
}

/// Parameters identifying the parked binding and expected tips for converging an
/// `OX-106` [`ForceReportOutcome`] onto `github_sync_cursor` (`OX-102`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ForceConvergenceInput {
    pub binding_id: String,
    pub expected_generation: i64,
    pub expected_remote_tip: String,
    pub expected_local_oid: String,
}

/// Typed outcome of converging an `OX-106` [`ForceReportOutcome`] onto
/// `github_sync_cursor` (`OX-102` AC-1/AC-2).
// Cold-path operator return value built once per force call; boxing buys
// nothing and churns public match sites.
#[allow(clippy::large_enum_variant)]
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ForceConvergenceOutcome {
    /// `ForceReportOutcome::Success` converged via generation CAS (`last_pushed`
    /// advanced, `in_flight` cleared, binding unparked to `idle`, `generation + 1`).
    Converged {
        cursor: Box<github_sync_cursor::Model>,
    },
    /// `ForceReportOutcome::Failure` preserved `parked` state and original
    /// `last_pushed` with zero cursor mutation.
    PreservedParked {
        failure_kind: ForceReportFailureKind,
    },
    /// `ForceReportOutcome::Success` could not apply because `state`/`generation`
    /// changed concurrently; cursor left untouched.
    CasConflict { reason: String },
}

/// Converge an `OX-106` [`ForceReportOutcome`] onto `github_sync_cursor` without
/// performing any network I/O (`OX-102` AC-1/AC-2).
///
/// - `ForceReportOutcome::Success` -> executes generation CAS
///   [`GithubSyncCursorStorage::complete_force_push_cas`] to advance `last_pushed`,
///   clear `in_flight`, and unpark to `idle`.
/// - `ForceReportOutcome::Failure { kind }` -> executes ZERO cursor writes,
///   preserving `parked` state and original `last_pushed`.
pub async fn converge_force_report_outcome(
    cursor_storage: &GithubSyncCursorStorage,
    input: &ForceConvergenceInput,
    report: ForceReportOutcome,
) -> Result<ForceConvergenceOutcome, MegaError> {
    match report {
        ForceReportOutcome::Failure { kind } => {
            Ok(ForceConvergenceOutcome::PreservedParked { failure_kind: kind })
        }
        ForceReportOutcome::Success => match cursor_storage
            .complete_force_push_cas(
                &input.binding_id,
                input.expected_generation,
                &input.expected_remote_tip,
                &input.expected_local_oid,
            )
            .await
        {
            Ok(cursor) => Ok(ForceConvergenceOutcome::Converged {
                cursor: Box::new(cursor),
            }),
            Err(CursorStorageError::PreconditionMismatch { reason, .. }) => {
                Ok(ForceConvergenceOutcome::CasConflict { reason })
            }
            Err(err) => Err(MegaError::Other(err.to_string())),
        },
    }
}

/// Sealed, immutable input to the internal `force` send primitive (`OX-79` AC-1).
///
/// Can ONLY be constructed from an `OX-45`/`OX-78` [`RevalidatedOperatorTips`]
/// proof whose remote tip is a diverged third OID (neither equal to `local_oid`
/// nor equal to persisted `last_pushed`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ValidatedForce {
    binding_id: String,
    path: String,
    remote: String,
    observed_generation: i64,
    expected_remote_tip: String,
    expected_local_oid: String,
    idempotency_key: SyncIntentKey,
}

impl ValidatedForce {
    /// Construct a [`ValidatedForce`] strictly from an `OX-78` revalidated proof
    /// and the binding's persisted `last_pushed` (`OX-79` AC-1, Q7 AC-6 #4).
    ///
    /// Rejects with `409 precondition_mismatch` when:
    /// - `local_oid` is all-zero;
    /// - `remote_tip == local_oid` (use `cursor-reset`, not `force`);
    /// - `Some(remote_tip) == persisted_last_pushed` (not a third-OID divergence).
    pub fn from_revalidated(
        proof: &RevalidatedOperatorTips,
        persisted_last_pushed: Option<&str>,
    ) -> Result<Self, GithubSyncOperatorError> {
        if proof.local_oid().is_empty() || is_all_zero_oid(proof.local_oid()) {
            return Err(GithubSyncOperatorError::Conflict(
                GithubSyncOperatorConflictKind::PreconditionMismatch,
            ));
        }
        if proof.tips_equal() {
            return Err(GithubSyncOperatorError::Conflict(
                GithubSyncOperatorConflictKind::PreconditionMismatch,
            ));
        }
        if persisted_last_pushed == Some(proof.remote_tip()) {
            return Err(GithubSyncOperatorError::Conflict(
                GithubSyncOperatorConflictKind::PreconditionMismatch,
            ));
        }
        let idempotency_key = SyncIntentKey {
            binding_id: proof.binding_id().to_owned(),
            remote: proof.remote().to_owned(),
            local_oid: proof.local_oid().to_owned(),
            remote_old: proof.remote_tip().to_owned(),
        };
        Ok(Self {
            binding_id: proof.binding_id().to_owned(),
            path: proof.path().to_owned(),
            remote: proof.remote().to_owned(),
            observed_generation: proof.observed_generation(),
            expected_remote_tip: proof.remote_tip().to_owned(),
            expected_local_oid: proof.local_oid().to_owned(),
            idempotency_key,
        })
    }

    pub fn binding_id(&self) -> &str {
        &self.binding_id
    }

    pub fn path(&self) -> &str {
        &self.path
    }

    pub fn remote(&self) -> &str {
        &self.remote
    }

    pub fn observed_generation(&self) -> i64 {
        self.observed_generation
    }

    pub fn expected_remote_tip(&self) -> &str {
        &self.expected_remote_tip
    }

    pub fn expected_local_oid(&self) -> &str {
        &self.expected_local_oid
    }

    /// Q5 compensation idempotency key `(binding, remote, local_oid, expected_remote_tip)`.
    pub fn idempotency_key(&self) -> &SyncIntentKey {
        &self.idempotency_key
    }
}

/// Result returned by [`GithubSyncWorker::execute_force_push`] (`OX-79`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ForceExecutionResult {
    pub intent_key: SyncIntentKey,
    pub intent_id: i64,
    pub report_outcome: ForceReportOutcome,
    pub convergence: ForceConvergenceOutcome,
}

impl GithubSyncWorker {
    /// Record or reuse the Q5 compensation idempotency key
    /// `(binding_id, remote, local_oid, expected_remote_tip)` in
    /// `github_sync_intent` without touching `github_sync_cursor` (`OX-79` AC-4).
    async fn record_force_compensation_intent(
        &self,
        key: &SyncIntentKey,
    ) -> Result<i64, MegaError> {
        use sea_orm::{ConnectionTrait, DbBackend, Statement};

        let mono = self.storage.mono_storage();
        let conn = mono.base.get_connection();
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO github_sync_intent \
                 (outbox_row_id, binding_id, remote, local_oid, remote_old, config_identity, status) \
             VALUES (NULL, $1, $2, $3, $4, NULL, 'in_flight') \
             ON CONFLICT (binding_id, remote, local_oid, remote_old) DO NOTHING",
            [
                key.binding_id.clone().into(),
                key.remote.clone().into(),
                key.local_oid.clone().into(),
                key.remote_old.clone().into(),
            ],
        ))
        .await?;
        let row = conn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT intent_id FROM github_sync_intent \
                 WHERE binding_id = $1 AND remote = $2 AND local_oid = $3 AND remote_old = $4",
                [
                    key.binding_id.clone().into(),
                    key.remote.clone().into(),
                    key.local_oid.clone().into(),
                    key.remote_old.clone().into(),
                ],
            ))
            .await?
            .ok_or_else(|| {
                MegaError::Other("github_sync_intent row missing after Q5 upsert".to_owned())
            })?;
        let intent_id: i64 = row.try_get("", "intent_id")?;
        Ok(intent_id)
    }

    /// Internal `force` send primitive using production receive-pack deadlines
    /// (`OX-79` AC-1..AC-4). Does NOT expose any HTTP route.
    pub async fn execute_force_push(
        &self,
        validated: &ValidatedForce,
    ) -> Result<ForceExecutionResult, MegaError> {
        self.execute_force_push_with_deadlines(
            validated,
            ReceivePackDeadlines::from_config(&self.config),
        )
        .await
    }

    /// Internal `force` send primitive with configurable deadlines for
    /// deterministic timeout testing (`OX-79` AC-1..AC-4).
    ///
    /// - AC-1: Accepts ONLY immutable [`ValidatedForce`] derived from `OX-45`/`OX-78`.
    /// - AC-2: Sends `old=expected_remote_tip`, `new=expected_local_oid` to `refs/heads/main`.
    /// - AC-3: Delegates GS-15 report or transport timeout exclusively to `OX-102`
    ///   [`converge_force_report_outcome`]; never mutates `github_sync_cursor` here.
    /// - AC-4: Reuses durable Q5 idempotency key `(binding, remote, local_oid, expected_remote_tip)`.
    pub async fn execute_force_push_with_deadlines(
        &self,
        validated: &ValidatedForce,
        deadlines: ReceivePackDeadlines,
    ) -> Result<ForceExecutionResult, MegaError> {
        let intent_key = validated.idempotency_key().clone();
        let intent_id = self.record_force_compensation_intent(&intent_key).await?;

        let cursor_storage = GithubSyncCursorStorage::new(self.storage.mono_storage().base.clone());
        let conv_input = ForceConvergenceInput {
            binding_id: validated.binding_id().to_owned(),
            expected_generation: validated.observed_generation(),
            expected_remote_tip: validated.expected_remote_tip().to_owned(),
            expected_local_oid: validated.expected_local_oid().to_owned(),
        };

        let mut session = match ssh::connect(&self.config).await {
            Ok(s) => s,
            Err(err) => {
                let report_outcome = ForceReportOutcome::Failure {
                    kind: classify_force_report_error(&MegaError::Other(err.to_string())),
                };
                let convergence =
                    converge_force_report_outcome(&cursor_storage, &conv_input, report_outcome)
                        .await?;
                return Ok(ForceExecutionResult {
                    intent_key,
                    intent_id,
                    report_outcome,
                    convergence,
                });
            }
        };

        let mut receive = match send_pack::begin_with_deadlines(
            &mut session,
            validated.remote(),
            deadlines,
        )
        .await
        {
            Ok(r) => r,
            Err(err) => {
                let report_outcome = ForceReportOutcome::Failure {
                    kind: classify_force_report_error(&err),
                };
                let convergence =
                    converge_force_report_outcome(&cursor_storage, &conv_input, report_outcome)
                        .await?;
                return Ok(ForceExecutionResult {
                    intent_key,
                    intent_id,
                    report_outcome,
                    convergence,
                });
            }
        };

        let live_adv = if receive.advertisement.main_tip.is_empty() {
            ZERO_OID.to_owned()
        } else {
            receive.advertisement.main_tip.clone()
        };
        if live_adv != validated.expected_remote_tip() {
            receive.abort().await;
            return Ok(ForceExecutionResult {
                intent_key,
                intent_id,
                report_outcome: ForceReportOutcome::Failure {
                    kind: ForceReportFailureKind::IncompleteOrDisconnect,
                },
                convergence: ForceConvergenceOutcome::CasConflict {
                    reason: format!(
                        "live remote tip '{live_adv}' drifted from expected '{}'",
                        validated.expected_remote_tip()
                    ),
                },
            });
        }

        // Produce full pack for `expected_local_oid` (`have=[]` because diverged
        // remote tip is a third OID not guaranteed to be a local ancestor).
        let monorepo = self.build_monorepo(validated.path());
        let pack_stream = match monorepo
            .incremental_pack_reported(vec![validated.expected_local_oid().to_owned()], vec![])
            .await
        {
            Ok(stream) => stream,
            Err(err) => {
                receive.abort().await;
                let report_outcome = ForceReportOutcome::Failure {
                    kind: ForceReportFailureKind::IncompleteOrDisconnect,
                };
                let convergence =
                    converge_force_report_outcome(&cursor_storage, &conv_input, report_outcome)
                        .await?;
                tracing::warn!(
                    binding_id = validated.binding_id(),
                    error = %err,
                    "github_sync force pack generation failed"
                );
                return Ok(ForceExecutionResult {
                    intent_key,
                    intent_id,
                    report_outcome,
                    convergence,
                });
            }
        };

        let (fwd_tx, fwd_rx) = tokio::sync::mpsc::channel::<Result<Bytes, PackStreamError>>(1);
        let pack_guard = tokio::spawn(async move {
            let mut pack_stream = pack_stream;
            while let Some(item) = pack_stream.next().await {
                match item {
                    Ok(chunk) => {
                        if fwd_tx.send(Ok(chunk)).await.is_err() {
                            break;
                        }
                    }
                    Err(err) => {
                        let _ = fwd_tx.send(Err(err)).await;
                        break;
                    }
                }
            }
            pack_stream.cancel_and_join().await;
        });

        let bridge = PackBridge::spawn(ReceiverStream::new(fwd_rx));
        let report_outcome = match receive
            .write_bridged_pack_with_old(
                validated.expected_remote_tip(),
                validated.expected_local_oid(),
                bridge,
            )
            .await
        {
            Ok(stats) => {
                let _ = tokio::time::timeout(DEFAULT_WORKER_SHUTDOWN_TIMEOUT, pack_guard).await;
                let report_res = receive.read_report(!stats.missing_sideband).await;
                classify_force_report_result(&report_res)
            }
            Err(ReceivePackBridgeError::Transport(err)) => {
                let _ = tokio::time::timeout(DEFAULT_WORKER_SHUTDOWN_TIMEOUT, pack_guard).await;
                ForceReportOutcome::Failure {
                    kind: classify_force_report_error(&err),
                }
            }
            Err(_) => {
                let _ = tokio::time::timeout(DEFAULT_WORKER_SHUTDOWN_TIMEOUT, pack_guard).await;
                ForceReportOutcome::Failure {
                    kind: ForceReportFailureKind::IncompleteOrDisconnect,
                }
            }
        };

        // AC-3: delegate cursor convergence exclusively to `OX-102`.
        let convergence =
            converge_force_report_outcome(&cursor_storage, &conv_input, report_outcome).await?;
        Ok(ForceExecutionResult {
            intent_key,
            intent_id,
            report_outcome,
            convergence,
        })
    }
}

#[cfg(test)]
mod tests {
    use chrono::Utc;

    use super::*;

    fn cursor_model(remote: &str, last_pushed: Option<&str>) -> github_sync_cursor::Model {
        github_sync_cursor::Model {
            binding_id: "bind-q2".to_owned(),
            path: "/org/app".to_owned(),
            remote: remote.to_owned(),
            last_pushed: last_pushed.map(str::to_owned),
            generation: 1,
            state: "idle".to_owned(),
            park_reason: None,
            config_identity: Some("cfg-1".to_owned()),
            in_flight_new_oid: None,
            in_flight_remote_old: None,
            in_flight_outbox_row_id: None,
            updated_at: Utc::now().fixed_offset(),
        }
    }

    #[test]
    fn have_selection_requires_proven_remote_base() {
        let oid_c = "a".repeat(40);
        let oid_other = "b".repeat(40);
        let oid_zero = "0".repeat(40);
        let remote_a = "acme/app";
        let remote_b = "acme/other";

        // AC-1: No cursor or `last_pushed = None` or all-zero -> `have=[]`.
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: None,
                current_remote: remote_a,
                advertised_main_tip: &oid_c,
                local_commit_exists: true,
            })
            .into_have_list(),
            Vec::<String>::new()
        );
        let cur_none = cursor_model(remote_a, None);
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_none),
                current_remote: remote_a,
                advertised_main_tip: &oid_c,
                local_commit_exists: true,
            })
            .into_have_list(),
            Vec::<String>::new()
        );
        let cur_zero = cursor_model(remote_a, Some(&oid_zero));
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_zero),
                current_remote: remote_a,
                advertised_main_tip: &oid_zero,
                local_commit_exists: true,
            })
            .into_have_list(),
            Vec::<String>::new()
        );

        // AC-2: Remote changed relative to cursor -> `have=[]`.
        let cur_c = cursor_model(remote_a, Some(&oid_c));
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_b,
                advertised_main_tip: &oid_c,
                local_commit_exists: true,
            }),
            HaveSelection::Full("remote_changed")
        );

        // AC-3: `last_pushed` missing from local object store -> `have=[]`.
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_a,
                advertised_main_tip: &oid_c,
                local_commit_exists: false,
            }),
            HaveSelection::Full("local_commit_missing")
        );

        // AC-4: SSH advertisement does not equal `last_pushed` -> `have=[]`.
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_a,
                advertised_main_tip: &oid_other,
                local_commit_exists: true,
            }),
            HaveSelection::Full("advertisement_mismatch")
        );
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_a,
                advertised_main_tip: &oid_zero,
                local_commit_exists: true,
            }),
            HaveSelection::Full("advertisement_mismatch")
        );

        // AC-5 & AC-6: Proven `last_pushed == C` on same remote, matching advertisement,
        // and present in local storage -> `have=[C]` (and never any unnegotiated/queue-wide OID).
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_a,
                advertised_main_tip: &oid_c,
                local_commit_exists: true,
            }),
            HaveSelection::Incremental(oid_c.clone())
        );
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_a,
                advertised_main_tip: &oid_c,
                local_commit_exists: true,
            })
            .into_have_list(),
            vec![oid_c]
        );
    }

    #[tokio::test]
    async fn pre_send_fence_parks_without_command() {
        use crate::jupiter::{
            storage::github_sync_cursor::{PrepareIntentRequest, SyncIntentKey},
            tests::test_storage,
        };

        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

        let old_oid = "1".repeat(40);
        let new_oid = "2".repeat(40);
        let third_oid = "9".repeat(40);

        let prepare_case = |binding_id: &str| {
            let cs = cursor_storage.clone();
            let old_oid = old_oid.clone();
            let new_oid = new_oid.clone();
            let binding_id = binding_id.to_owned();
            async move {
                cs.prepare_in_flight_intent(&PrepareIntentRequest {
                    key: SyncIntentKey {
                        binding_id: binding_id.clone(),
                        remote: format!("acme/{binding_id}"),
                        local_oid: new_oid,
                        remote_old: old_oid,
                    },
                    path: format!("/org/{binding_id}"),
                    config_identity: Some("cfg-digest-ok".to_owned()),
                    outbox_row_id: Some(1),
                })
                .await
                .expect("prepare intent")
            }
        };

        // Happy path: all identities + generation + advertised == in_flight.remote_old -> AllowSend.
        let prep_ok = prepare_case("ok").await;
        let allowed = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "ok".into(),
                expected_path: "/org/ok".into(),
                expected_remote: "acme/ok".into(),
                expected_config_identity: "cfg-digest-ok".into(),
                preflight_generation: prep_ok.cursor.generation,
                advertised_main_tip: old_oid.clone(),
                cas_precondition: None,
            },
        )
        .await
        .expect("allow send");
        assert!(matches!(allowed, PreSendDecision::AllowSend { .. }));

        // AC-1: Path identity mismatch -> park via OX-36 and forbid send.
        let prep_path = prepare_case("bad-path").await;
        let res_path = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "bad-path".into(),
                expected_path: "/org/changed-path".into(),
                expected_remote: "acme/bad-path".into(),
                expected_config_identity: "cfg-digest-ok".into(),
                preflight_generation: prep_path.cursor.generation,
                advertised_main_tip: old_oid.clone(),
                cas_precondition: None,
            },
        )
        .await
        .unwrap();
        assert!(matches!(res_path, PreSendDecision::Parked { .. }));
        assert_eq!(
            cursor_storage
                .get_cursor("bad-path")
                .await
                .unwrap()
                .unwrap()
                .state,
            "parked"
        );

        // AC-2: Remote identity mismatch -> park via OX-36 and forbid send.
        let prep_rem = prepare_case("bad-remote").await;
        let res_rem = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "bad-remote".into(),
                expected_path: "/org/bad-remote".into(),
                expected_remote: "acme/other-remote".into(),
                expected_config_identity: "cfg-digest-ok".into(),
                preflight_generation: prep_rem.cursor.generation,
                advertised_main_tip: old_oid.clone(),
                cas_precondition: None,
            },
        )
        .await
        .unwrap();
        assert!(matches!(res_rem, PreSendDecision::Parked { .. }));
        assert_eq!(
            cursor_storage
                .get_cursor("bad-remote")
                .await
                .unwrap()
                .unwrap()
                .state,
            "parked"
        );

        // AC-3: Config identity mismatch -> park via OX-36 and forbid send.
        let prep_cfg = prepare_case("bad-cfg").await;
        let res_cfg = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "bad-cfg".into(),
                expected_path: "/org/bad-cfg".into(),
                expected_remote: "acme/bad-cfg".into(),
                expected_config_identity: "cfg-digest-changed".into(),
                preflight_generation: prep_cfg.cursor.generation,
                advertised_main_tip: old_oid.clone(),
                cas_precondition: None,
            },
        )
        .await
        .unwrap();
        assert!(matches!(res_cfg, PreSendDecision::Parked { .. }));
        assert_eq!(
            cursor_storage
                .get_cursor("bad-cfg")
                .await
                .unwrap()
                .unwrap()
                .state,
            "parked"
        );

        // AC-4 & AC-7: Third remote OID (e.g. GitHub-side merge) != in_flight.remote_old ->
        // park via OX-36 and forbid send (never treated as auto-resume!).
        let prep_div = prepare_case("bad-tip").await;
        let res_div = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "bad-tip".into(),
                expected_path: "/org/bad-tip".into(),
                expected_remote: "acme/bad-tip".into(),
                expected_config_identity: "cfg-digest-ok".into(),
                preflight_generation: prep_div.cursor.generation,
                advertised_main_tip: third_oid,
                cas_precondition: None,
            },
        )
        .await
        .unwrap();
        assert!(matches!(res_div, PreSendDecision::Parked { .. }));
        assert_eq!(
            cursor_storage
                .get_cursor("bad-tip")
                .await
                .unwrap()
                .unwrap()
                .state,
            "parked"
        );

        // AC-6: Preflight generation mutated before send -> StaleGeneration refuses reuse.
        let prep_gen = prepare_case("stale-gen").await;
        let _parked_by_concurrent = cursor_storage
            .park_binding("stale-gen", prep_gen.cursor.generation, "concurrent abort")
            .await
            .unwrap();
        let res_gen = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "stale-gen".into(),
                expected_path: "/org/stale-gen".into(),
                expected_remote: "acme/stale-gen".into(),
                expected_config_identity: "cfg-digest-ok".into(),
                preflight_generation: prep_gen.cursor.generation, // stale!
                advertised_main_tip: old_oid,
                cas_precondition: None,
            },
        )
        .await
        .unwrap();
        assert_eq!(
            res_gen,
            PreSendDecision::StaleGeneration {
                expected_generation: prep_gen.cursor.generation,
                actual_generation: prep_gen.cursor.generation + 1,
            }
        );
    }
}
