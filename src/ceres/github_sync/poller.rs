//! Q4 periodic poller pure classification interface and orchestration
//! (`plan-20260920` Track 7: `OX-126` .. `OX-59`).

use std::{
    collections::HashSet,
    fmt,
    future::Future,
    pin::Pin,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};

use tokio::task::JoinSet;
use tokio_util::sync::CancellationToken;

use crate::{
    callisto::github_sync_cursor,
    ceres::github_sync::{
        send_pack::{self, ReceivePackDeadlines, ZERO_OID},
        ssh::{self, SshStage},
    },
    config::{GithubSyncBinding, GithubSyncConfig},
    jupiter::{
        service::{
            storage_event::{EventType, GithubSyncStateTransition},
            storage_event_emitter::{
                AdmissionDisposition, StorageEventEmitter, SyncTransitionSnapshot,
                build_github_sync_parked_payload, build_github_sync_self_completed_payload,
                log_github_sync_event_diagnostic, project_github_sync_event_diagnostic,
                project_safe_sync_event_fields,
            },
        },
        storage::github_sync_cursor::{
            CursorStorageError, GithubSyncCursorStorage, is_all_zero_oid,
        },
    },
};

/// Read-only projection of an active persisted `in_flight` intent carried by
/// [`PollSnapshot`] (`OX-126` AC-1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PollInFlightSnapshot {
    pub new_oid: String,
    pub remote_old: String,
    pub outbox_row_id: Option<i64>,
}

/// Immutable, I/O-free snapshot of a binding's persisted cursor state for Q4
/// poll classification (`OX-126` AC-1).
///
/// Intentionally holds zero SSH, DB, or Git write handles.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PollSnapshot {
    pub binding_id: String,
    pub path: String,
    pub remote: String,
    pub generation: i64,
    pub is_parked: bool,
    pub last_pushed: Option<String>,
    pub in_flight: Option<PollInFlightSnapshot>,
}

/// Immutable value representing the remote `refs/heads/main` tip advertised by
/// SSH `git-receive-pack` (`OX-126` AC-1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AdvertisedOid {
    /// Remote `refs/heads/main` is absent or all-zero OID.
    AbsentOrZero,
    /// Non-zero lowercase hex OID advertised for `refs/heads/main`.
    Present(String),
}

impl AdvertisedOid {
    /// Normalize a raw SSH-advertised tip string into [`AdvertisedOid`] (`OX-91`).
    pub fn from_raw_tip(raw: &str) -> Self {
        let trimmed = raw.trim();
        if trimmed.is_empty() || trimmed.bytes().all(|b| b == b'0') {
            Self::AbsentOrZero
        } else {
            Self::Present(trimmed.to_owned())
        }
    }
}

/// Closed four-variant Q4 poll classification enum (`OX-126` AC-2).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PollClassification {
    /// Remote tip matches expected baseline; preserves `has_in_flight` so an
    /// active intent is never conflated with `idle`.
    RemoteUnchanged { has_in_flight: bool },
    /// Remote already advertises `in_flight.new_oid` (Q4 crash-after-accept).
    SelfComplete { matched_new_oid: String },
    /// Remote advertises an unexpected third OID (never infers GitHub-side merge).
    RemoteDiverged {
        observed_remote_oid: String,
        has_in_flight: bool,
    },
    /// Empty binding (`last_pushed == None`, no `in_flight`) with absent/zero
    /// remote `refs/heads/main`.
    FirstCreate,
}

/// Pure, I/O-free Q4 poll classification interface (`OX-126` AC-1..AC-2).
///
/// Implementations take ONLY immutable [`PollSnapshot`] and [`AdvertisedOid`]
/// values and return a closed [`PollClassification`], holding zero SSH, DB, or
/// Git write handles. Tip-classification logic lands in `OX-54`, `OX-91`, and
/// `OX-122`.
pub trait PollClassifier {
    fn classify(snapshot: &PollSnapshot, advertised: &AdvertisedOid) -> PollClassification;
}

/// Pure Q4 three-tip classifier for bindings with an existing `last_pushed`
/// cursor (`OX-54` AC-1..AC-2).
///
/// - `advertised == in_flight.new_oid` (distinct from `last_pushed`) -> `SelfComplete`
/// - `advertised == last_pushed` -> `RemoteUnchanged { has_in_flight }` (an
///   active intent is never conflated with `idle`)
/// - Any third OID (or vanished remote branch) -> `RemoteDiverged`, never
///   inferring GitHub-side merge completion.
///
/// Empty-cursor (`last_pushed == None`) classification is deferred to `OX-91`
/// and `OX-122`.
pub struct ExistingCursorPollClassifier;

impl PollClassifier for ExistingCursorPollClassifier {
    fn classify(snapshot: &PollSnapshot, advertised: &AdvertisedOid) -> PollClassification {
        classify_existing_cursor(snapshot, advertised)
    }
}

/// Pure three-tip classification for a binding that already has a persisted
/// `last_pushed` OID (`OX-54` AC-1..AC-2).
pub fn classify_existing_cursor(
    snapshot: &PollSnapshot,
    advertised: &AdvertisedOid,
) -> PollClassification {
    let has_in_flight = snapshot.in_flight.is_some();
    let Some(last_pushed) = snapshot.last_pushed.as_deref() else {
        // Empty cursor without last_pushed is handled by OX-91 / OX-122;
        // remain conservative here.
        return match advertised {
            AdvertisedOid::Present(tip) => PollClassification::RemoteDiverged {
                observed_remote_oid: tip.clone(),
                has_in_flight,
            },
            AdvertisedOid::AbsentOrZero => PollClassification::RemoteUnchanged { has_in_flight },
        };
    };

    match advertised {
        AdvertisedOid::Present(tip) => {
            if let Some(intent) = snapshot.in_flight.as_ref()
                && !intent.new_oid.is_empty()
                && tip == &intent.new_oid
                && tip != last_pushed
            {
                return PollClassification::SelfComplete {
                    matched_new_oid: tip.clone(),
                };
            }
            if tip == last_pushed {
                PollClassification::RemoteUnchanged { has_in_flight }
            } else {
                PollClassification::RemoteDiverged {
                    observed_remote_oid: tip.clone(),
                    has_in_flight,
                }
            }
        }
        AdvertisedOid::AbsentOrZero => PollClassification::RemoteDiverged {
            observed_remote_oid: ZERO_OID.to_owned(),
            has_in_flight,
        },
    }
}

/// Pure Q4 classifier covering both existing cursors (`OX-54`) and empty
/// cursors without an `in_flight` intent (`OX-91` AC-1..AC-3).
///
/// - `last_pushed == None`, `in_flight == None`, remote absent/zero -> `FirstCreate`
/// - `last_pushed == None`, `in_flight == None`, remote non-zero -> `RemoteDiverged`
///   (never infers that remote already accepted a local first push)
/// - `last_pushed == None`, `in_flight == Some(_)` is handled by `OX-122`.
pub struct EmptyWithoutIntentPollClassifier;

impl PollClassifier for EmptyWithoutIntentPollClassifier {
    fn classify(snapshot: &PollSnapshot, advertised: &AdvertisedOid) -> PollClassification {
        classify_empty_without_intent(snapshot, advertised)
    }
}

/// Pure classification for an empty cursor (`last_pushed == None`) without any
/// persisted `in_flight` intent (`OX-91` AC-1..AC-3); falls back to
/// [`classify_existing_cursor`] when `last_pushed.is_some()`.
pub fn classify_empty_without_intent(
    snapshot: &PollSnapshot,
    advertised: &AdvertisedOid,
) -> PollClassification {
    if snapshot.last_pushed.is_none() && snapshot.in_flight.is_none() {
        return match advertised {
            AdvertisedOid::AbsentOrZero => PollClassification::FirstCreate,
            AdvertisedOid::Present(tip) => PollClassification::RemoteDiverged {
                observed_remote_oid: tip.clone(),
                has_in_flight: false,
            },
        };
    }
    classify_existing_cursor(snapshot, advertised)
}

/// Complete, pure, I/O-free Q4 poll classifier unifying existing cursors
/// (`OX-54`), empty cursors without intent (`OX-91`), and empty cursors with a
/// persisted first-create `in_flight` intent (`OX-122` AC-1..AC-4).
pub struct Q4PollClassifier;

impl PollClassifier for Q4PollClassifier {
    fn classify(snapshot: &PollSnapshot, advertised: &AdvertisedOid) -> PollClassification {
        classify_poll_snapshot(snapshot, advertised)
    }
}

/// Complete pure Q4 classification across all cursor/intent shapes
/// (`OX-54` + `OX-91` + `OX-122` AC-1..AC-4).
///
/// For an empty cursor (`last_pushed == None`) with a persisted first-create
/// `in_flight` intent:
/// - remote absent/zero -> `RemoteUnchanged { has_in_flight: true }` (preserves
///   original intent for Q5 idempotent retry)
/// - remote == `in_flight.new_oid` -> `SelfComplete`
/// - any other non-zero remote OID -> `RemoteDiverged { has_in_flight: true }`
///   (never infers GitHub-side merge completion).
pub fn classify_poll_snapshot(
    snapshot: &PollSnapshot,
    advertised: &AdvertisedOid,
) -> PollClassification {
    if snapshot.last_pushed.is_none()
        && let Some(intent) = snapshot.in_flight.as_ref()
    {
        return match advertised {
            AdvertisedOid::AbsentOrZero => PollClassification::RemoteUnchanged {
                has_in_flight: true,
            },
            AdvertisedOid::Present(tip) => {
                if !intent.new_oid.is_empty() && tip == &intent.new_oid {
                    PollClassification::SelfComplete {
                        matched_new_oid: tip.clone(),
                    }
                } else {
                    PollClassification::RemoteDiverged {
                        observed_remote_oid: tip.clone(),
                        has_in_flight: true,
                    }
                }
            }
        };
    }
    classify_empty_without_intent(snapshot, advertised)
}

/// Typed transport / cancellation error returned by `OX-115`'s pinned SSH
/// poll advertiser (`OX-115` AC-2..AC-3).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PollAdvertiseError {
    Auth { message: String },
    HostKey { message: String },
    Connect { message: String },
    Timeout { message: String },
    Cancelled,
    Protocol { message: String },
}

impl fmt::Display for PollAdvertiseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Auth { message } => write!(f, "poll advertise auth error: {message}"),
            Self::HostKey { message } => write!(f, "poll advertise host key error: {message}"),
            Self::Connect { message } => write!(f, "poll advertise connect error: {message}"),
            Self::Timeout { message } => write!(f, "poll advertise timed out: {message}"),
            Self::Cancelled => write!(f, "poll advertise cancelled"),
            Self::Protocol { message } => write!(f, "poll advertise protocol error: {message}"),
        }
    }
}

impl std::error::Error for PollAdvertiseError {}

/// Read-only advertiser trait used by `OX-61` single-round polling (`OX-115`).
/// Implementations hold zero cursor, intent, or Git write handles.
pub trait PollAdvertiser: Send + Sync {
    fn advertise_main_tip<'a>(
        &'a self,
        remote: &'a str,
        cancel: &'a CancellationToken,
    ) -> Pin<Box<dyn Future<Output = Result<AdvertisedOid, PollAdvertiseError>> + Send + 'a>>;
}

/// Pinned host-key SSH `refs/heads/main` tip advertiser for Q4 polling
/// (`OX-115` AC-1..AC-3).
///
/// Uses ONLY the configured host and pinned `ssh_host_key` (`ssh::connect` +
/// `send_pack::begin_with_deadlines`) and holds zero cursor, intent, or Git
/// write handles.
#[derive(Clone)]
pub struct SshPollAdvertiser {
    config: GithubSyncConfig,
    deadlines: ReceivePackDeadlines,
}

impl SshPollAdvertiser {
    pub fn new(config: GithubSyncConfig) -> Self {
        let deadlines = ReceivePackDeadlines::from_config(&config);
        Self { config, deadlines }
    }

    pub fn with_deadlines(mut self, deadlines: ReceivePackDeadlines) -> Self {
        self.deadlines = deadlines;
        self
    }

    /// Perform one read-only SSH `git-receive-pack` advertisement probe for
    /// `remote` respecting `self.deadlines.advertise` and `cancel`.
    ///
    /// On cancellation or error, immediately aborts the underlying SSH TCP
    /// transport so no background SSH task lingers (`OX-115` AC-3).
    pub async fn advertise_main_tip(
        &self,
        remote: &str,
        cancel: &CancellationToken,
    ) -> Result<AdvertisedOid, PollAdvertiseError> {
        if cancel.is_cancelled() {
            return Err(PollAdvertiseError::Cancelled);
        }

        let mut session = tokio::select! {
            biased;
            _ = cancel.cancelled() => return Err(PollAdvertiseError::Cancelled),
            res = tokio::time::timeout(self.deadlines.advertise, ssh::connect(&self.config)) => {
                match res {
                    Ok(Ok(session)) => session,
                    Ok(Err(err)) => {
                        let message = err.to_string();
                        return Err(match err.stage() {
                            SshStage::Auth => PollAdvertiseError::Auth { message },
                            SshStage::HostKey => PollAdvertiseError::HostKey { message },
                            SshStage::Connect => {
                                if message.to_ascii_lowercase().contains("timed out")
                                    || message.to_ascii_lowercase().contains("deadline")
                                {
                                    PollAdvertiseError::Timeout { message }
                                } else {
                                    PollAdvertiseError::Connect { message }
                                }
                            }
                        });
                    }
                    Err(_) => {
                        return Err(PollAdvertiseError::Timeout {
                            message: format!(
                                "ssh connect exceeded advertise deadline ({:?})",
                                self.deadlines.advertise
                            ),
                        });
                    }
                }
            }
        };

        let begin_res = tokio::select! {
            biased;
            _ = cancel.cancelled() => {
                session.abort_transport();
                return Err(PollAdvertiseError::Cancelled);
            }
            res = send_pack::begin_with_deadlines(&mut session, remote, self.deadlines) => res,
        };

        match begin_res {
            Ok(mut receive) => {
                let advertised = AdvertisedOid::from_raw_tip(&receive.advertisement.main_tip);
                receive.abort().await;
                session.abort_transport();
                Ok(advertised)
            }
            Err(err) => {
                session.abort_transport();
                let message = err.to_string();
                let lowered = message.to_ascii_lowercase();
                if lowered.contains("deadline") || lowered.contains("timed out") {
                    Err(PollAdvertiseError::Timeout { message })
                } else {
                    Err(PollAdvertiseError::Protocol { message })
                }
            }
        }
    }
}

impl PollAdvertiser for SshPollAdvertiser {
    fn advertise_main_tip<'a>(
        &'a self,
        remote: &'a str,
        cancel: &'a CancellationToken,
    ) -> Pin<Box<dyn Future<Output = Result<AdvertisedOid, PollAdvertiseError>> + Send + 'a>> {
        Box::pin(async move { SshPollAdvertiser::advertise_main_tip(self, remote, cancel).await })
    }
}

/// Typed error returned by `OX-61`'s read-only single-round poll classification.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PollOnceError {
    /// `OX-115` SSH advertise failed, timed out, or was cancelled — no
    /// classification is produced (`OX-61` AC-1).
    Advertise(PollAdvertiseError),
    /// Reading the persisted cursor snapshot failed.
    CursorRead { message: String },
}

impl fmt::Display for PollOnceError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Advertise(err) => write!(f, "poll once advertise failed: {err}"),
            Self::CursorRead { message } => write!(f, "poll once cursor read failed: {message}"),
        }
    }
}

impl std::error::Error for PollOnceError {}

/// Read-only single-round poll verdict returned by `OX-61` (`OX-61` AC-3).
///
/// Carries ONLY immutable snapshot/identity values and the pure
/// [`PollClassification`] for downstream CAS consumers (`OX-100`, `OX-92`,
/// `OX-127`, `OX-63`, `OX-116`, `OX-121`), holding zero cursor or Git write
/// handles.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PollOnceVerdict {
    pub snapshot: PollSnapshot,
    pub advertised: AdvertisedOid,
    pub classification: PollClassification,
}

/// Project a persisted optional `github_sync_cursor::Model` into an immutable
/// [`PollSnapshot`] (`OX-61` AC-2).
pub fn poll_snapshot_from_cursor(
    binding: &GithubSyncBinding,
    cursor: Option<&github_sync_cursor::Model>,
) -> PollSnapshot {
    match cursor {
        None => PollSnapshot {
            binding_id: binding.id.clone(),
            path: binding.path.clone(),
            remote: binding.remote.clone(),
            generation: 0,
            is_parked: false,
            last_pushed: None,
            in_flight: None,
        },
        Some(row) => {
            let in_flight = match (&row.in_flight_new_oid, &row.in_flight_remote_old) {
                (Some(new_oid), Some(remote_old)) => Some(PollInFlightSnapshot {
                    new_oid: new_oid.clone(),
                    remote_old: remote_old.clone(),
                    outbox_row_id: row.in_flight_outbox_row_id,
                }),
                _ => None,
            };
            PollSnapshot {
                binding_id: row.binding_id.clone(),
                path: row.path.clone(),
                remote: row.remote.clone(),
                generation: row.generation,
                is_parked: row.state == "parked",
                last_pushed: row.last_pushed.clone(),
                in_flight,
            }
        }
    }
}

/// Execute one read-only poll round (`OX-61` AC-1..AC-3):
/// 1. Calls `OX-115`'s [`PollAdvertiser`] to read the remote `refs/heads/main`
///    tip; any failure returns `Err(PollOnceError::Advertise(_))` with no
///    classification.
/// 2. Reads a point-in-time cursor/intent snapshot for `binding` without holding
///    any DB transaction or network lock during classification.
/// 3. Runs `OX-54`/`OX-91`/`OX-122`'s pure [`Q4PollClassifier`] and returns the
///    read-only [`PollOnceVerdict`] without mutating the cursor or sending Git
///    commands.
pub async fn poll_once_classify(
    binding: &GithubSyncBinding,
    cursor_storage: &GithubSyncCursorStorage,
    advertiser: &dyn PollAdvertiser,
    cancel: &CancellationToken,
) -> Result<PollOnceVerdict, PollOnceError> {
    let advertised = advertiser
        .advertise_main_tip(&binding.remote, cancel)
        .await
        .map_err(PollOnceError::Advertise)?;

    let cursor_row = cursor_storage
        .get_cursor(&binding.id)
        .await
        .map_err(|err| PollOnceError::CursorRead {
            message: err.to_string(),
        })?;

    let snapshot = poll_snapshot_from_cursor(binding, cursor_row.as_ref());
    let classification = Q4PollClassifier::classify(&snapshot, &advertised);

    Ok(PollOnceVerdict {
        snapshot,
        advertised,
        classification,
    })
}

/// Outcome of applying `OX-100`'s poll self-complete cursor CAS to an `OX-61`
/// [`PollOnceVerdict`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PollSelfCompleteOutcome {
    /// Verdict was not `SelfComplete` (including repeated observation of an
    /// already-completed OID, which classifies as `RemoteUnchanged`) — zero
    /// cursor mutation (`OX-100` AC-1/AC-3).
    NotApplicable,
    /// Identity/generation CAS committed: `last_pushed` advanced to `new_oid`,
    /// `in_flight_*` cleared, `state = 'idle'`, `generation` incremented (`OX-100` AC-2).
    Completed {
        cursor: Box<github_sync_cursor::Model>,
        previous_last_pushed: Option<String>,
        outbox_row_id: Option<i64>,
    },
    /// CAS matched 0 rows because cursor `generation` or `in_flight` changed
    /// concurrently (e.g. worker already completed); cursor left untouched (`OX-100` AC-3).
    CasConflict { reason: String },
}

/// Consume an `OX-61` [`PollOnceVerdict`] and apply `OX-100`'s identity/generation
/// self-complete cursor CAS exclusively when `classification == SelfComplete`
/// and `advertised == in_flight.new_oid` (`OX-100` AC-1..AC-4).
///
/// Holds zero SSH or Git write handles and never sends pack bytes.
pub async fn apply_poll_self_complete(
    verdict: &PollOnceVerdict,
    cursor_storage: &GithubSyncCursorStorage,
) -> Result<PollSelfCompleteOutcome, CursorStorageError> {
    let PollClassification::SelfComplete { matched_new_oid } = &verdict.classification else {
        return Ok(PollSelfCompleteOutcome::NotApplicable);
    };
    let AdvertisedOid::Present(adv_oid) = &verdict.advertised else {
        return Ok(PollSelfCompleteOutcome::NotApplicable);
    };
    let Some(intent) = verdict.snapshot.in_flight.as_ref() else {
        return Ok(PollSelfCompleteOutcome::NotApplicable);
    };
    if adv_oid != matched_new_oid || intent.new_oid != *matched_new_oid {
        return Ok(PollSelfCompleteOutcome::NotApplicable);
    }

    match cursor_storage
        .poll_self_complete_cas(
            &verdict.snapshot.binding_id,
            &verdict.snapshot.remote,
            verdict.snapshot.generation,
            &intent.new_oid,
            &intent.remote_old,
            intent.outbox_row_id,
        )
        .await
    {
        Ok(cursor) => Ok(PollSelfCompleteOutcome::Completed {
            cursor: Box::new(cursor),
            previous_last_pushed: verdict.snapshot.last_pushed.clone(),
            outbox_row_id: intent.outbox_row_id,
        }),
        Err(CursorStorageError::PreconditionMismatch { reason, .. }) => {
            Ok(PollSelfCompleteOutcome::CasConflict { reason })
        }
        Err(err) => Err(err),
    }
}

/// Sealed proof DTO constructed exclusively from an `OX-61` [`PollOnceVerdict`]
/// classified as `RemoteDiverged` with an active `in_flight` intent on a
/// non-parked binding (`OX-92` AC-1..AC-4).
///
/// Preserves the original binding identity, `generation`, `in_flight.new_oid`,
/// `in_flight.remote_old`, optional `outbox_row_id`, and observed third remote
/// OID. Holds zero Git or SSH handles.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DivergedWithIntent {
    binding_id: String,
    path: String,
    remote: String,
    generation: i64,
    in_flight_new_oid: String,
    in_flight_remote_old: String,
    outbox_row_id: Option<i64>,
    observed_remote_oid: String,
}

impl DivergedWithIntent {
    /// Construct [`DivergedWithIntent`] strictly from an `OX-61` read-only
    /// [`PollOnceVerdict`]. Returns `None` unless the verdict is
    /// `RemoteDiverged { has_in_flight: true }`, carries an `in_flight`
    /// snapshot, and is not already `parked` (`OX-92` AC-1, AC-6).
    pub fn from_verdict(verdict: &PollOnceVerdict) -> Option<Self> {
        if verdict.snapshot.is_parked {
            return None;
        }
        let PollClassification::RemoteDiverged {
            observed_remote_oid,
            has_in_flight: true,
        } = &verdict.classification
        else {
            return None;
        };
        let intent = verdict.snapshot.in_flight.as_ref()?;
        Some(Self {
            binding_id: verdict.snapshot.binding_id.clone(),
            path: verdict.snapshot.path.clone(),
            remote: verdict.snapshot.remote.clone(),
            generation: verdict.snapshot.generation,
            in_flight_new_oid: intent.new_oid.clone(),
            in_flight_remote_old: intent.remote_old.clone(),
            outbox_row_id: intent.outbox_row_id,
            observed_remote_oid: observed_remote_oid.clone(),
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

    pub fn generation(&self) -> i64 {
        self.generation
    }

    pub fn in_flight_new_oid(&self) -> &str {
        &self.in_flight_new_oid
    }

    pub fn in_flight_remote_old(&self) -> &str {
        &self.in_flight_remote_old
    }

    pub fn outbox_row_id(&self) -> Option<i64> {
        self.outbox_row_id
    }

    pub fn observed_remote_oid(&self) -> &str {
        &self.observed_remote_oid
    }
}

/// Cursor-only write capability for `OX-92` third-OID conservative park
/// (`OX-92` AC-7).
///
/// Proxies ONLY `OX-36`'s cursor park CAS; carries zero SSH or Git write handles.
pub trait PollParkCursorWriter: Send + Sync {
    fn park_diverged_with_intent<'a>(
        &'a self,
        diverged: &'a DivergedWithIntent,
    ) -> Pin<
        Box<dyn Future<Output = Result<github_sync_cursor::Model, CursorStorageError>> + Send + 'a>,
    >;
}

impl PollParkCursorWriter for GithubSyncCursorStorage {
    fn park_diverged_with_intent<'a>(
        &'a self,
        diverged: &'a DivergedWithIntent,
    ) -> Pin<
        Box<dyn Future<Output = Result<github_sync_cursor::Model, CursorStorageError>> + Send + 'a>,
    > {
        Box::pin(async move {
            self.poll_park_diverged_with_intent_cas(
                diverged.binding_id(),
                diverged.remote(),
                diverged.generation(),
                diverged.in_flight_new_oid(),
                diverged.in_flight_remote_old(),
                diverged.observed_remote_oid(),
            )
            .await
        })
    }
}

/// Result of executing `OX-92`'s cursor-only park CAS for [`DivergedWithIntent`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PollParkOutcome {
    /// Cursor CAS committed `parked` preserving original `in_flight` and
    /// `remote_old` while recording the observed third remote OID.
    Parked {
        cursor: Box<github_sync_cursor::Model>,
        observed_remote_oid: String,
        outbox_row_id: Option<i64>,
    },
    /// Identity/generation CAS failed (stale snapshot or already parked);
    /// newer cursor left untouched (`OX-92` AC-5, AC-6).
    CasConflict { reason: String },
}

/// Park a binding with an active `in_flight` intent upon observing a third
/// remote OID, accepting ONLY a sealed [`DivergedWithIntent`] and a cursor-only
/// [`PollParkCursorWriter`] (`OX-92` AC-1..AC-7).
pub async fn apply_poll_park_diverged_with_intent(
    diverged: &DivergedWithIntent,
    writer: &dyn PollParkCursorWriter,
) -> Result<PollParkOutcome, CursorStorageError> {
    match writer.park_diverged_with_intent(diverged).await {
        Ok(cursor) => Ok(PollParkOutcome::Parked {
            cursor: Box::new(cursor),
            observed_remote_oid: diverged.observed_remote_oid().to_owned(),
            outbox_row_id: diverged.outbox_row_id(),
        }),
        Err(CursorStorageError::PreconditionMismatch { reason, .. }) => {
            Ok(PollParkOutcome::CasConflict { reason })
        }
        Err(err) => Err(err),
    }
}

/// Sealed proof DTO constructed exclusively from an `OX-61` [`PollOnceVerdict`]
/// classified as `RemoteDiverged` with NO `in_flight` intent on a non-parked
/// binding (`OX-127` AC-1..AC-4).
///
/// Carries zero `github_sync_intent` or `github_sync_outbox` creation handles.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DivergedWithoutIntent {
    binding_id: String,
    path: String,
    remote: String,
    generation: i64,
    last_pushed: Option<String>,
    observed_remote_oid: String,
}

impl DivergedWithoutIntent {
    /// Construct [`DivergedWithoutIntent`] strictly from an `OX-61` read-only
    /// [`PollOnceVerdict`]. Returns `None` unless the verdict is
    /// `RemoteDiverged { has_in_flight: false }`, carries NO `in_flight`
    /// snapshot, and is not already `parked` (`OX-127` AC-1, AC-4).
    pub fn from_verdict(verdict: &PollOnceVerdict) -> Option<Self> {
        if verdict.snapshot.is_parked || verdict.snapshot.in_flight.is_some() {
            return None;
        }
        let PollClassification::RemoteDiverged {
            observed_remote_oid,
            has_in_flight: false,
        } = &verdict.classification
        else {
            return None;
        };
        Some(Self {
            binding_id: verdict.snapshot.binding_id.clone(),
            path: verdict.snapshot.path.clone(),
            remote: verdict.snapshot.remote.clone(),
            generation: verdict.snapshot.generation,
            last_pushed: verdict.snapshot.last_pushed.clone(),
            observed_remote_oid: observed_remote_oid.clone(),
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

    pub fn generation(&self) -> i64 {
        self.generation
    }

    pub fn last_pushed(&self) -> Option<&str> {
        self.last_pushed.as_deref()
    }

    pub fn observed_remote_oid(&self) -> &str {
        &self.observed_remote_oid
    }
}

/// Cursor-only write capability for `OX-127` poll-only third-OID park without
/// any `in_flight` intent (`OX-127` AC-1..AC-3).
///
/// Carries zero intent/outbox creation or Git/SSH write handles.
pub trait PollParkWithoutIntentCursorWriter: Send + Sync {
    fn park_diverged_without_intent<'a>(
        &'a self,
        diverged: &'a DivergedWithoutIntent,
    ) -> Pin<
        Box<dyn Future<Output = Result<github_sync_cursor::Model, CursorStorageError>> + Send + 'a>,
    >;
}

impl PollParkWithoutIntentCursorWriter for GithubSyncCursorStorage {
    fn park_diverged_without_intent<'a>(
        &'a self,
        diverged: &'a DivergedWithoutIntent,
    ) -> Pin<
        Box<dyn Future<Output = Result<github_sync_cursor::Model, CursorStorageError>> + Send + 'a>,
    > {
        Box::pin(async move {
            self.poll_park_diverged_without_intent_cas(
                diverged.binding_id(),
                diverged.path(),
                diverged.remote(),
                diverged.generation(),
                diverged.last_pushed(),
                diverged.observed_remote_oid(),
            )
            .await
        })
    }
}

/// Park a binding with NO `in_flight` intent upon observing a third remote OID,
/// accepting ONLY a sealed [`DivergedWithoutIntent`] and cursor-only
/// [`PollParkWithoutIntentCursorWriter`] (`OX-127` AC-1..AC-4).
pub async fn apply_poll_park_diverged_without_intent(
    diverged: &DivergedWithoutIntent,
    writer: &dyn PollParkWithoutIntentCursorWriter,
) -> Result<PollParkOutcome, CursorStorageError> {
    match writer.park_diverged_without_intent(diverged).await {
        Ok(cursor) => Ok(PollParkOutcome::Parked {
            cursor: Box::new(cursor),
            observed_remote_oid: diverged.observed_remote_oid().to_owned(),
            outbox_row_id: None,
        }),
        Err(CursorStorageError::PreconditionMismatch { reason, .. }) => {
            Ok(PollParkOutcome::CasConflict { reason })
        }
        Err(err) => Err(err),
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum CommittedPollTransitionKind {
    SelfCompleted {
        cursor: Box<github_sync_cursor::Model>,
        previous_last_pushed: Option<String>,
        outbox_row_id: Option<i64>,
    },
    Parked {
        cursor: Box<github_sync_cursor::Model>,
        observed_remote_oid: String,
        outbox_row_id: Option<i64>,
    },
}

/// Sealed proof of a committed poll cursor CAS (`OX-100` self-complete or
/// `OX-92`/`OX-127` third-OID park) eligible for best-effort
/// `github_sync.state_changed` admission (`OX-93` AC-1, AC-2, AC-5).
///
/// Cannot be constructed from `NotApplicable`, `CasConflict`, or error results.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CommittedPollTransition {
    kind: CommittedPollTransitionKind,
}

impl CommittedPollTransition {
    /// Construct a `SelfCompleted` transition strictly from a committed `OX-100`
    /// [`PollSelfCompleteOutcome::Completed`]; returns `None` for `NotApplicable`
    /// and `CasConflict` (`OX-93` AC-1, AC-2).
    pub fn from_self_complete(outcome: &PollSelfCompleteOutcome) -> Option<Self> {
        match outcome {
            PollSelfCompleteOutcome::Completed {
                cursor,
                previous_last_pushed,
                outbox_row_id,
            } => Some(Self {
                kind: CommittedPollTransitionKind::SelfCompleted {
                    cursor: cursor.clone(),
                    previous_last_pushed: previous_last_pushed.clone(),
                    outbox_row_id: *outbox_row_id,
                },
            }),
            PollSelfCompleteOutcome::NotApplicable
            | PollSelfCompleteOutcome::CasConflict { .. } => None,
        }
    }

    /// Construct a `Parked` transition strictly from a committed `OX-92` or
    /// `OX-127` [`PollParkOutcome::Parked`]; returns `None` for `CasConflict`
    /// (`OX-93` AC-1, AC-2, AC-5).
    pub fn from_park(outcome: &PollParkOutcome) -> Option<Self> {
        match outcome {
            PollParkOutcome::Parked {
                cursor,
                observed_remote_oid,
                outbox_row_id,
            } => Some(Self {
                kind: CommittedPollTransitionKind::Parked {
                    cursor: cursor.clone(),
                    observed_remote_oid: observed_remote_oid.clone(),
                    outbox_row_id: *outbox_row_id,
                },
            }),
            PollParkOutcome::CasConflict { .. } => None,
        }
    }

    pub fn transition(&self) -> GithubSyncStateTransition {
        match &self.kind {
            CommittedPollTransitionKind::SelfCompleted { .. } => {
                GithubSyncStateTransition::SelfCompleted
            }
            CommittedPollTransitionKind::Parked { .. } => GithubSyncStateTransition::Parked,
        }
    }

    pub fn binding_id(&self) -> &str {
        match &self.kind {
            CommittedPollTransitionKind::SelfCompleted { cursor, .. }
            | CommittedPollTransitionKind::Parked { cursor, .. } => &cursor.binding_id,
        }
    }

    pub fn generation(&self) -> i64 {
        match &self.kind {
            CommittedPollTransitionKind::SelfCompleted { cursor, .. }
            | CommittedPollTransitionKind::Parked { cursor, .. } => cursor.generation,
        }
    }

    pub fn outbox_row_id(&self) -> Option<i64> {
        match &self.kind {
            CommittedPollTransitionKind::SelfCompleted { outbox_row_id, .. }
            | CommittedPollTransitionKind::Parked { outbox_row_id, .. } => *outbox_row_id,
        }
    }
}

fn non_zero_oid_opt(raw: Option<&str>) -> Option<&str> {
    raw.filter(|s| !s.is_empty() && !is_all_zero_oid(s))
}

/// Best-effort post-commit `github_sync.state_changed` admission for a committed
/// poll transition (`OX-93` AC-1..AC-5).
///
/// Accepts ONLY a sealed [`CommittedPollTransition`] and [`StorageEventEmitter`],
/// derives `event_id` exclusively via `OX-60`/`OX-88` (using committed
/// `generation`, working identically when `outbox_row_id` is `None` for `OX-127`),
/// logs redacted diagnostics via `OX-140`, and admits through `OX-89`'s
/// `try_emit_github_sync`. Holds zero cursor or Git write handles.
pub fn emit_committed_poll_transition(
    emitter: &StorageEventEmitter,
    transition: &CommittedPollTransition,
) -> Option<AdmissionDisposition> {
    let installation_id = emitter.installation_id().unwrap_or("");
    let payload = match &transition.kind {
        CommittedPollTransitionKind::SelfCompleted {
            cursor,
            previous_last_pushed,
            outbox_row_id,
        } => {
            let occurred_at = cursor.updated_at.timestamp().max(0) as u64;
            let new_oid = non_zero_oid_opt(cursor.last_pushed.as_deref());
            let snapshot = SyncTransitionSnapshot {
                binding_id: &cursor.binding_id,
                path: Some(&cursor.path),
                outbox_row_id: *outbox_row_id,
                reason: None,
                old_oid: non_zero_oid_opt(previous_last_pushed.as_deref()),
                new_oid,
                observed_remote_oid: new_oid,
            };
            let fields = match project_safe_sync_event_fields(&snapshot) {
                Ok(fields) => fields,
                Err(_) => {
                    emitter.record_invalid_event(EventType::GithubSyncStateChanged);
                    return None;
                }
            };
            build_github_sync_self_completed_payload(
                installation_id,
                cursor.generation,
                occurred_at,
                &fields,
            )
        }
        CommittedPollTransitionKind::Parked {
            cursor,
            observed_remote_oid,
            outbox_row_id,
        } => {
            let occurred_at = cursor.updated_at.timestamp().max(0) as u64;
            let snapshot = SyncTransitionSnapshot {
                binding_id: &cursor.binding_id,
                path: Some(&cursor.path),
                outbox_row_id: *outbox_row_id,
                reason: Some("remote_diverged"),
                old_oid: non_zero_oid_opt(cursor.last_pushed.as_deref()),
                new_oid: non_zero_oid_opt(cursor.in_flight_new_oid.as_deref()),
                observed_remote_oid: non_zero_oid_opt(Some(observed_remote_oid.as_str())),
            };
            let fields = match project_safe_sync_event_fields(&snapshot) {
                Ok(fields) => fields,
                Err(_) => {
                    emitter.record_invalid_event(EventType::GithubSyncStateChanged);
                    return None;
                }
            };
            build_github_sync_parked_payload(
                installation_id,
                cursor.generation,
                occurred_at,
                &fields,
            )
        }
    };
    let diag = project_github_sync_event_diagnostic(&payload);
    log_github_sync_event_diagnostic(emitter.installation_id(), &diag);
    Some(emitter.try_emit_github_sync(payload))
}

/// Outcome of `OX-63`'s automatic `parked -> idle` recovery CAS when poll
/// observes remote `refs/heads/main` returned to `last_pushed` on a binding
/// with NO `in_flight` intent (`OX-63` AC-1..AC-3).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PollRecoverIdleOutcome {
    /// Snapshot was not `parked`, had an active `in_flight` intent (handled by
    /// `OX-94`/`OX-116` instead), or advertised tip did not equal `last_pushed`.
    NotApplicable,
    /// Generation CAS committed `state = 'idle'`, `park_reason = NULL`,
    /// `generation = generation + 1`. Emits zero `github_sync.state_changed`
    /// events (`OX-63` AC-3, `OX-104`).
    RecoveredToIdle {
        cursor: Box<github_sync_cursor::Model>,
    },
    /// Stale generation or concurrent cursor mutation; cursor left untouched
    /// (`OX-63` AC-2).
    CasConflict { reason: String },
}

/// Recover a `parked` binding WITHOUT any `in_flight` intent back to `idle`
/// when `OX-61`'s read-only verdict proves `advertised == last_pushed`
/// (`OX-63` AC-1..AC-3).
///
/// Intentionally accepts NO [`StorageEventEmitter`] so `parked -> idle`
/// recovery can never emit `github_sync.state_changed` (`OX-63` AC-3, `OX-104`).
pub async fn apply_poll_recover_parked_to_idle(
    verdict: &PollOnceVerdict,
    cursor_storage: &GithubSyncCursorStorage,
) -> Result<PollRecoverIdleOutcome, CursorStorageError> {
    if !verdict.snapshot.is_parked || verdict.snapshot.in_flight.is_some() {
        return Ok(PollRecoverIdleOutcome::NotApplicable);
    }
    let PollClassification::RemoteUnchanged {
        has_in_flight: false,
    } = &verdict.classification
    else {
        return Ok(PollRecoverIdleOutcome::NotApplicable);
    };
    let (Some(last_pushed), AdvertisedOid::Present(adv_tip)) =
        (verdict.snapshot.last_pushed.as_deref(), &verdict.advertised)
    else {
        return Ok(PollRecoverIdleOutcome::NotApplicable);
    };
    if adv_tip != last_pushed {
        return Ok(PollRecoverIdleOutcome::NotApplicable);
    }

    match cursor_storage
        .poll_recover_parked_without_intent_cas(
            &verdict.snapshot.binding_id,
            &verdict.snapshot.remote,
            verdict.snapshot.generation,
            last_pushed,
        )
        .await
    {
        Ok(cursor) => Ok(PollRecoverIdleOutcome::RecoveredToIdle {
            cursor: Box::new(cursor),
        }),
        Err(CursorStorageError::PreconditionMismatch { reason, .. }) => {
            Ok(PollRecoverIdleOutcome::CasConflict { reason })
        }
        Err(err) => Err(err),
    }
}

/// Sealed proof that a `parked` binding carrying a durable `in_flight` intent
/// is eligible for idempotent in-flight retry via `OX-116` (`OX-94` AC-1..AC-2).
///
/// Intentionally carries NO `idle` state variant so `idle + in_flight` can
/// never be represented or produced.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RetryCandidate {
    binding_id: String,
    path: String,
    remote: String,
    generation: i64,
    in_flight_new_oid: String,
    in_flight_remote_old: String,
    outbox_row_id: Option<i64>,
}

impl RetryCandidate {
    pub fn binding_id(&self) -> &str {
        &self.binding_id
    }

    pub fn path(&self) -> &str {
        &self.path
    }

    pub fn remote(&self) -> &str {
        &self.remote
    }

    pub fn generation(&self) -> i64 {
        self.generation
    }

    pub fn in_flight_new_oid(&self) -> &str {
        &self.in_flight_new_oid
    }

    pub fn in_flight_remote_old(&self) -> &str {
        &self.in_flight_remote_old
    }

    pub fn outbox_row_id(&self) -> Option<i64> {
        self.outbox_row_id
    }
}

/// Pure `OX-94` eligibility predicate following `OX-126`'s I/O-free signature
/// (`OX-94` AC-1..AC-2).
///
/// Returns `Some(RetryCandidate)` ONLY when:
/// 1. `snapshot.is_parked` is `true`,
/// 2. `snapshot.in_flight` is `Some(intent)`, and
/// 3. `advertised` equals `last_pushed` (or `AbsentOrZero` for a first-create
///    intent with `last_pushed == None` and all-zero `intent.remote_old`).
///
/// Any other advertised tip, non-parked binding, or binding without `in_flight`
/// returns `None` without mutating any state.
pub fn classify_parked_intent_retry(
    snapshot: &PollSnapshot,
    advertised: &AdvertisedOid,
) -> Option<RetryCandidate> {
    if !snapshot.is_parked {
        return None;
    }
    let intent = snapshot.in_flight.as_ref()?;
    if Q4PollClassifier::classify(snapshot, advertised)
        != (PollClassification::RemoteUnchanged {
            has_in_flight: true,
        })
    {
        return None;
    }
    let matches_expected_base = match (&snapshot.last_pushed, advertised) {
        (Some(last), AdvertisedOid::Present(tip)) => {
            !is_all_zero_oid(last) && tip == last && intent.remote_old == *last
        }
        (None, AdvertisedOid::AbsentOrZero) => is_all_zero_oid(&intent.remote_old),
        _ => false,
    };
    if !matches_expected_base {
        return None;
    }
    Some(RetryCandidate {
        binding_id: snapshot.binding_id.clone(),
        path: snapshot.path.clone(),
        remote: snapshot.remote.clone(),
        generation: snapshot.generation,
        in_flight_new_oid: intent.new_oid.clone(),
        in_flight_remote_old: intent.remote_old.clone(),
        outbox_row_id: intent.outbox_row_id,
    })
}

/// Pure `OX-94` eligibility wrapper over a single-round poll result: any
/// advertise or cursor read error returns `None` (`OX-94` AC-2).
pub fn classify_parked_intent_retry_from_result(
    result: Result<&PollOnceVerdict, &PollOnceError>,
) -> Option<RetryCandidate> {
    let verdict = result.ok()?;
    classify_parked_intent_retry(&verdict.snapshot, &verdict.advertised)
}

/// Outcome of `OX-116`'s identity/generation CAS promoting a `parked` binding's
/// preserved `in_flight` intent back to retryable `in_flight` (`OX-116` AC-1..AC-4).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PollRetryPromoteOutcome {
    /// Atomically promoted `parked -> in_flight` while preserving the exact
    /// original `in_flight_*` tuple and durable command identity.
    PromotedToInFlight {
        cursor: Box<github_sync_cursor::Model>,
    },
    /// Identity/generation CAS failed due to stale generation or concurrent
    /// worker/operator mutation; current cursor state preserved (`OX-116` AC-3).
    CasConflict { reason: String },
}

/// Promote a `parked` binding carrying a preserved `in_flight` intent back to
/// retryable `in_flight`, accepting ONLY an `OX-94` sealed [`RetryCandidate`]
/// (`OX-116` AC-1..AC-4).
///
/// Reuses the exact original command identity without creating any new intent
/// or outbox row and holds zero SSH or Git write handles.
pub async fn apply_poll_parked_intent_retry(
    candidate: &RetryCandidate,
    cursor_storage: &GithubSyncCursorStorage,
) -> Result<PollRetryPromoteOutcome, CursorStorageError> {
    match cursor_storage
        .poll_promote_parked_intent_cas(
            candidate.binding_id(),
            candidate.remote(),
            candidate.generation(),
            candidate.in_flight_new_oid(),
            candidate.in_flight_remote_old(),
            candidate.outbox_row_id(),
        )
        .await
    {
        Ok(cursor) => Ok(PollRetryPromoteOutcome::PromotedToInFlight {
            cursor: Box::new(cursor),
        }),
        Err(CursorStorageError::PreconditionMismatch { reason, .. }) => {
            Ok(PollRetryPromoteOutcome::CasConflict { reason })
        }
        Err(err) => Err(err),
    }
}

/// Typed error returned by a full Q4 poll round (`OX-121` / `OX-132`).
#[derive(Debug)]
pub enum PollRoundError {
    /// Read-only advertise or cursor snapshot read failed before dispatch.
    Once(PollOnceError),
    /// Cursor CAS storage error (database I/O failure).
    CursorCas(CursorStorageError),
}

impl fmt::Display for PollRoundError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Once(err) => write!(f, "poll round once failed: {err}"),
            Self::CursorCas(err) => write!(f, "poll round cursor CAS failed: {err}"),
        }
    }
}

impl std::error::Error for PollRoundError {}

/// Result of dispatching a single read-only `OX-61` [`PollOnceVerdict`] through
/// `OX-121`/`OX-132`'s exhaustive Q4 state-transition dispatcher.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PollRoundDispatchOutcome {
    /// `SelfComplete` dispatched to `OX-100` (+ best-effort `OX-93` event on commit).
    SelfComplete {
        outcome: PollSelfCompleteOutcome,
        event_disposition: Option<AdmissionDisposition>,
    },
    /// `RemoteDiverged` with active `in_flight` dispatched to `OX-92`
    /// (+ best-effort `OX-93` event on commit).
    ParkedWithIntent {
        outcome: PollParkOutcome,
        event_disposition: Option<AdmissionDisposition>,
    },
    /// `RemoteDiverged` without `in_flight` dispatched to `OX-127`
    /// (+ best-effort `OX-93` event on commit).
    ParkedWithoutIntent {
        outcome: PollParkOutcome,
        event_disposition: Option<AdmissionDisposition>,
    },
    /// `RemoteUnchanged` on a `parked` binding without `in_flight` dispatched
    /// to `OX-63` (`parked -> idle`, eventless per `OX-104`, `OX-132` AC-1).
    RecoveredToIdle(PollRecoverIdleOutcome),
    /// `RemoteUnchanged` on a `parked` binding with `in_flight` passed `OX-94`
    /// eligibility and dispatched to `OX-116` (`parked -> in_flight`, `OX-132` AC-2).
    PromotedParkedIntent(PollRetryPromoteOutcome),
    /// No cursor transition applied in this round (non-parked `RemoteUnchanged`,
    /// `FirstCreate`, ineligible `RemoteUnchanged`, or already-`parked`
    /// `RemoteDiverged`).
    NoTransition,
}

/// Exhaustive single-round Q4 verdict dispatcher (`OX-121` AC-1..AC-4,
/// `OX-132` AC-1..AC-4).
///
/// Performs a single exhaustive `match` on `verdict.classification`, executing
/// at most ONE cursor transition (`OX-100`, `OX-92`, `OX-127`, `OX-63`, or
/// `OX-94` + `OX-116`). CAS conflict or storage errors are terminal with zero
/// fallback to another branch. Holds zero SSH or Git write handles.
pub async fn dispatch_poll_verdict(
    verdict: &PollOnceVerdict,
    cursor_storage: &GithubSyncCursorStorage,
    emitter: Option<&StorageEventEmitter>,
) -> Result<PollRoundDispatchOutcome, CursorStorageError> {
    match &verdict.classification {
        PollClassification::SelfComplete { .. } => {
            let outcome = apply_poll_self_complete(verdict, cursor_storage).await?;
            let event_disposition = emitter.and_then(|em| {
                CommittedPollTransition::from_self_complete(&outcome)
                    .and_then(|tx| emit_committed_poll_transition(em, &tx))
            });
            Ok(PollRoundDispatchOutcome::SelfComplete {
                outcome,
                event_disposition,
            })
        }
        PollClassification::RemoteDiverged {
            has_in_flight: true,
            ..
        } => {
            let Some(diverged) = DivergedWithIntent::from_verdict(verdict) else {
                return Ok(PollRoundDispatchOutcome::NoTransition);
            };
            let outcome = apply_poll_park_diverged_with_intent(&diverged, cursor_storage).await?;
            let event_disposition = emitter.and_then(|em| {
                CommittedPollTransition::from_park(&outcome)
                    .and_then(|tx| emit_committed_poll_transition(em, &tx))
            });
            Ok(PollRoundDispatchOutcome::ParkedWithIntent {
                outcome,
                event_disposition,
            })
        }
        PollClassification::RemoteDiverged {
            has_in_flight: false,
            ..
        } => {
            let Some(diverged) = DivergedWithoutIntent::from_verdict(verdict) else {
                return Ok(PollRoundDispatchOutcome::NoTransition);
            };
            let outcome =
                apply_poll_park_diverged_without_intent(&diverged, cursor_storage).await?;
            let event_disposition = emitter.and_then(|em| {
                CommittedPollTransition::from_park(&outcome)
                    .and_then(|tx| emit_committed_poll_transition(em, &tx))
            });
            Ok(PollRoundDispatchOutcome::ParkedWithoutIntent {
                outcome,
                event_disposition,
            })
        }
        PollClassification::RemoteUnchanged {
            has_in_flight: false,
        } if verdict.snapshot.is_parked => {
            let outcome = apply_poll_recover_parked_to_idle(verdict, cursor_storage).await?;
            Ok(PollRoundDispatchOutcome::RecoveredToIdle(outcome))
        }
        PollClassification::RemoteUnchanged {
            has_in_flight: true,
        } if verdict.snapshot.is_parked => {
            let Some(candidate) =
                classify_parked_intent_retry(&verdict.snapshot, &verdict.advertised)
            else {
                return Ok(PollRoundDispatchOutcome::NoTransition);
            };
            let outcome = apply_poll_parked_intent_retry(&candidate, cursor_storage).await?;
            Ok(PollRoundDispatchOutcome::PromotedParkedIntent(outcome))
        }
        PollClassification::RemoteUnchanged { .. } | PollClassification::FirstCreate => {
            Ok(PollRoundDispatchOutcome::NoTransition)
        }
    }
}

/// Execute one complete Q4 poll round (`OX-61` read-only advertise + snapshot
/// classification followed by `OX-121` single-transition dispatch and `OX-93`
/// best-effort event hook). Holds zero Git write handles.
pub async fn run_poll_round(
    binding: &GithubSyncBinding,
    cursor_storage: &GithubSyncCursorStorage,
    advertiser: &dyn PollAdvertiser,
    emitter: Option<&StorageEventEmitter>,
    cancel: &CancellationToken,
) -> Result<PollRoundDispatchOutcome, PollRoundError> {
    let verdict = poll_once_classify(binding, cursor_storage, advertiser, cancel)
        .await
        .map_err(PollRoundError::Once)?;
    dispatch_poll_verdict(&verdict, cursor_storage, emitter)
        .await
        .map_err(PollRoundError::CursorCas)
}

/// Read-only binding identity emitted by `OX-95`'s [`PollTickSelector`]
/// (`OX-95` AC-4). Holds zero GitHub, SSH, or cursor write handles.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct PollBindingIdentity {
    pub id: String,
    pub path: String,
    pub remote: String,
}

impl From<&GithubSyncBinding> for PollBindingIdentity {
    fn from(binding: &GithubSyncBinding) -> Self {
        Self {
            id: binding.id.clone(),
            path: binding.path.clone(),
            remote: binding.remote.clone(),
        }
    }
}

/// Pure, bounded eligible-binding tick selector driven by `OX-55`'s validated
/// `poll_interval_seconds` (`OX-95` AC-1..AC-4).
///
/// - Selects only bindings from an enabled `GithubSyncConfig` (AC-1).
/// - Enforces the validated `poll_interval_seconds` between adjacent ticks (AC-2).
/// - Bounds concurrent active polls per binding to `<= 1` (AC-3).
/// - Emits ONLY read-only [`PollBindingIdentity`] values and holds zero SSH,
///   GitHub, or cursor write handles (AC-4).
#[derive(Debug, Clone)]
pub struct PollTickSelector {
    enabled: bool,
    interval: Duration,
    eligible: Vec<PollBindingIdentity>,
    last_tick_at: Option<Duration>,
    active_bindings: HashSet<String>,
}

impl PollTickSelector {
    /// Construct a selector from a validated `GithubSyncConfig` (`OX-55` / `OX-95`).
    pub fn from_config(config: &GithubSyncConfig) -> Self {
        let eligible = if config.enabled {
            config
                .bindings
                .iter()
                .map(PollBindingIdentity::from)
                .collect()
        } else {
            Vec::new()
        };
        Self {
            enabled: config.enabled,
            interval: Duration::from_secs(config.poll_interval_seconds),
            eligible,
            last_tick_at: None,
            active_bindings: HashSet::new(),
        }
    }

    pub fn is_enabled(&self) -> bool {
        self.enabled
    }

    pub fn interval(&self) -> Duration {
        self.interval
    }

    /// Current eligible binding identities (read-only).
    pub fn eligible_bindings(&self) -> &[PollBindingIdentity] {
        &self.eligible
    }

    /// Number of active polls tracked for `binding_id` (always `0` or `1`, AC-3).
    pub fn active_count(&self, binding_id: &str) -> usize {
        usize::from(self.active_bindings.contains(binding_id))
    }

    /// Duration remaining until the next tick is due relative to monotonic `now`.
    /// Returns `None` when sync is disabled or no bindings are configured.
    pub fn next_tick_delay(&self, now: Duration) -> Option<Duration> {
        if !self.enabled || self.eligible.is_empty() {
            return None;
        }
        match self.last_tick_at {
            None => Some(Duration::ZERO),
            Some(last) => Some(self.interval.saturating_sub(now.saturating_sub(last))),
        }
    }

    /// Select eligible bindings due for polling at monotonic timestamp `now`
    /// (`OX-95` AC-1..AC-4).
    ///
    /// - Returns an empty list if disabled, if no bindings are configured, or
    ///   if `now - last_tick_at < interval`.
    /// - Marks each returned binding active so the same binding can never have
    ///   more than 1 active poll simultaneously; caller releases the slot via
    ///   [`Self::mark_finished`].
    pub fn select_due(&mut self, now: Duration) -> Vec<PollBindingIdentity> {
        if !self.enabled || self.eligible.is_empty() {
            return Vec::new();
        }
        if let Some(last) = self.last_tick_at
            && now.saturating_sub(last) < self.interval
        {
            return Vec::new();
        }
        self.last_tick_at = Some(now);
        let mut selected = Vec::with_capacity(self.eligible.len());
        for binding in &self.eligible {
            if self.active_bindings.insert(binding.id.clone()) {
                selected.push(binding.clone());
            }
        }
        selected
    }

    /// Release the active poll slot for `binding_id` once its poll round completes
    /// or is cancelled (`OX-95` AC-3).
    pub fn mark_finished(&mut self, binding_id: &str) {
        self.active_bindings.remove(binding_id);
    }

    /// Refresh the eligible binding list from an updated config snapshot so
    /// removed or disabled bindings never enter future ticks (`OX-95` AC-1).
    pub fn refresh_eligible(&mut self, config: &GithubSyncConfig) {
        self.enabled = config.enabled;
        self.interval = Duration::from_secs(config.poll_interval_seconds);
        self.eligible = if config.enabled {
            config
                .bindings
                .iter()
                .map(PollBindingIdentity::from)
                .collect()
        } else {
            Vec::new()
        };
    }
}

/// Default bounded shutdown wait for the periodic Q4 poll service (`OX-59` AC-2).
pub const DEFAULT_POLLER_SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(10);

/// Monotonic clock + timer abstraction for [`GithubSyncPollerService`] so
/// production uses `tokio::time` while tests can drive exact `OX-55` cadence
/// deterministically (`OX-59` VER-1).
pub trait PollClock: Send + Sync {
    fn now(&self) -> Duration;
    fn sleep<'a>(&'a self, duration: Duration) -> Pin<Box<dyn Future<Output = ()> + Send + 'a>>;
}

/// Production [`PollClock`] backed by `tokio::time::Instant` and `tokio::time::sleep`.
pub struct TokioPollClock {
    origin: tokio::time::Instant,
}

impl Default for TokioPollClock {
    fn default() -> Self {
        Self::new()
    }
}

impl TokioPollClock {
    pub fn new() -> Self {
        Self {
            origin: tokio::time::Instant::now(),
        }
    }
}

impl PollClock for TokioPollClock {
    fn now(&self) -> Duration {
        self.origin.elapsed()
    }

    fn sleep<'a>(&'a self, duration: Duration) -> Pin<Box<dyn Future<Output = ()> + Send + 'a>> {
        Box::pin(tokio::time::sleep(duration))
    }
}

struct PollerActiveGuard {
    instance_flag: Arc<AtomicBool>,
    service_flag: Option<&'static AtomicBool>,
}

impl Drop for PollerActiveGuard {
    fn drop(&mut self) {
        if let Some(flag) = self.service_flag {
            flag.store(false, Ordering::SeqCst);
        }
        self.instance_flag.store(false, Ordering::SeqCst);
    }
}

/// Periodic Q4 poll background service consuming `OX-95`'s [`PollTickSelector`]
/// ticks and dispatching each eligible binding through `OX-121`/`OX-132`'s
/// [`run_poll_round`] (`OX-59` AC-1..AC-3).
pub struct GithubSyncPollerService {
    config: GithubSyncConfig,
    cursor_storage: GithubSyncCursorStorage,
    advertiser: Arc<dyn PollAdvertiser>,
    clock: Arc<dyn PollClock>,
    emitter: Option<StorageEventEmitter>,
    running: Arc<AtomicBool>,
}

impl GithubSyncPollerService {
    /// Construct a production periodic poller backed by `OX-115`'s pinned
    /// [`SshPollAdvertiser`]. Passive until [`Self::spawn_background`] is called.
    pub fn new(
        config: GithubSyncConfig,
        cursor_storage: GithubSyncCursorStorage,
        emitter: Option<StorageEventEmitter>,
    ) -> Self {
        let advertiser: Arc<dyn PollAdvertiser> = Arc::new(SshPollAdvertiser::new(config.clone()));
        Self::with_advertiser(config, cursor_storage, advertiser, emitter)
    }

    /// Construct a periodic poller with an injected [`PollAdvertiser`] (used by
    /// integration tests with deterministic fake SSH).
    pub fn with_advertiser(
        config: GithubSyncConfig,
        cursor_storage: GithubSyncCursorStorage,
        advertiser: Arc<dyn PollAdvertiser>,
        emitter: Option<StorageEventEmitter>,
    ) -> Self {
        Self::with_advertiser_and_clock(
            config,
            cursor_storage,
            advertiser,
            Arc::new(TokioPollClock::new()),
            emitter,
        )
    }

    /// Construct a periodic poller with injected [`PollAdvertiser`] and
    /// [`PollClock`] for deterministic cadence testing (`OX-59` VER-1).
    pub fn with_advertiser_and_clock(
        config: GithubSyncConfig,
        cursor_storage: GithubSyncCursorStorage,
        advertiser: Arc<dyn PollAdvertiser>,
        clock: Arc<dyn PollClock>,
        emitter: Option<StorageEventEmitter>,
    ) -> Self {
        Self {
            config,
            cursor_storage,
            advertiser,
            clock,
            emitter,
            running: Arc::new(AtomicBool::new(false)),
        }
    }

    pub fn is_running(&self) -> bool {
        self.running.load(Ordering::SeqCst)
    }

    /// Start the single periodic poller task (`OX-59` AC-1..AC-3).
    ///
    /// Returns `None` if `github_sync.enabled` is `false`, `bindings` is empty,
    /// or this poller instance is already running.
    pub fn spawn_background(
        self: Arc<Self>,
        shutdown: CancellationToken,
    ) -> Option<tokio::task::JoinHandle<()>> {
        self.spawn_background_with_singleton(shutdown, None)
    }

    /// Start the single periodic poller task with an optional process-wide
    /// singleton guard (`OX-59` AC-3) so repeated service startups never spawn a
    /// second background poller.
    pub fn spawn_background_with_singleton(
        self: Arc<Self>,
        shutdown: CancellationToken,
        service_flag: Option<&'static AtomicBool>,
    ) -> Option<tokio::task::JoinHandle<()>> {
        if !self.config.enabled || self.config.bindings.is_empty() {
            return None;
        }
        if self
            .running
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .is_err()
        {
            return None;
        }
        if let Some(flag) = service_flag
            && flag
                .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
                .is_err()
        {
            self.running.store(false, Ordering::SeqCst);
            return None;
        }

        let guard = PollerActiveGuard {
            instance_flag: Arc::clone(&self.running),
            service_flag,
        };

        Some(tokio::spawn(async move {
            let _guard = guard;
            let mut selector = PollTickSelector::from_config(&self.config);
            let mut in_flight: JoinSet<(String, Result<PollRoundDispatchOutcome, PollRoundError>)> =
                JoinSet::new();

            loop {
                if shutdown.is_cancelled() {
                    break;
                }

                let now = self.clock.now();
                let due = selector.select_due(now);
                for ident in due {
                    if shutdown.is_cancelled() {
                        selector.mark_finished(&ident.id);
                        break;
                    }
                    let binding = GithubSyncBinding {
                        id: ident.id.clone(),
                        path: ident.path,
                        remote: ident.remote,
                    };
                    let cursor_storage = self.cursor_storage.clone();
                    let advertiser = Arc::clone(&self.advertiser);
                    let emitter = self.emitter.clone();
                    let child_cancel = shutdown.child_token();
                    in_flight.spawn(async move {
                        let res = run_poll_round(
                            &binding,
                            &cursor_storage,
                            advertiser.as_ref(),
                            emitter.as_ref(),
                            &child_cancel,
                        )
                        .await;
                        (binding.id, res)
                    });
                }

                let next_delay = selector.next_tick_delay(self.clock.now());
                tokio::select! {
                    biased;
                    _ = shutdown.cancelled() => {
                        break;
                    }
                    Some(joined) = in_flight.join_next(), if !in_flight.is_empty() => {
                        match joined {
                            Ok((binding_id, Ok(_outcome))) => {
                                selector.mark_finished(&binding_id);
                            }
                            Ok((binding_id, Err(err))) => {
                                selector.mark_finished(&binding_id);
                                tracing::warn!(
                                    binding_id = %binding_id,
                                    error = %err,
                                    "github_sync periodic poll round failed"
                                );
                            }
                            Err(err) => {
                                tracing::error!(error = %err, "github_sync periodic poll task panicked");
                            }
                        }
                    }
                    _ = async {
                        if let Some(delay) = next_delay {
                            self.clock.sleep(delay).await;
                        } else {
                            std::future::pending::<()>().await;
                        }
                    } => {}
                }
            }

            // AC-2 & AC-3: `shutdown` is already cancelled, which propagates to
            // every `child_cancel` token; join every in-flight poll round before
            // exiting so zero background SSH tasks remain after shutdown.
            while let Some(joined) = in_flight.join_next().await {
                if let Ok((binding_id, _)) = joined {
                    selector.mark_finished(&binding_id);
                }
            }
        }))
    }

    /// Cancel `shutdown` and wait for the periodic poller task (and all its
    /// in-flight poll rounds) to exit within `timeout` (`OX-59` AC-2).
    pub async fn shutdown_and_join(
        handle: tokio::task::JoinHandle<()>,
        shutdown: &CancellationToken,
        timeout: Duration,
    ) -> Result<(), String> {
        shutdown.cancel();
        let abort_handle = handle.abort_handle();
        match tokio::time::timeout(timeout, handle).await {
            Ok(Ok(())) => Ok(()),
            Ok(Err(err)) => Err(format!("github_sync poller task join error: {err}")),
            Err(_) => {
                abort_handle.abort();
                Err(format!(
                    "github_sync poller did not stop within {}ms and was aborted",
                    timeout.as_millis()
                ))
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{
        AdvertisedOid, PollClassification, PollClassifier, PollInFlightSnapshot, PollSnapshot,
    };

    /// `OX-126` VER-1 (AC-1..AC-2):
    /// - Constructs an immutable `PollSnapshot` and `AdvertisedOid` with zero
    ///   SSH/DB/write handles.
    /// - Verifies the pure `fn(&PollSnapshot, &AdvertisedOid) -> PollClassification`
    ///   signature via `PollClassifier` and exhaustively matches all four closed
    ///   `PollClassification` variants.
    #[test]
    fn classifier_type_is_pure() {
        struct StubClassifier;
        impl PollClassifier for StubClassifier {
            fn classify(snapshot: &PollSnapshot, advertised: &AdvertisedOid) -> PollClassification {
                match (&snapshot.last_pushed, &snapshot.in_flight, advertised) {
                    (None, None, AdvertisedOid::AbsentOrZero) => PollClassification::FirstCreate,
                    (_, Some(intent), AdvertisedOid::Present(tip)) if tip == &intent.new_oid => {
                        PollClassification::SelfComplete {
                            matched_new_oid: tip.clone(),
                        }
                    }
                    (_, intent, AdvertisedOid::Present(tip)) => {
                        PollClassification::RemoteDiverged {
                            observed_remote_oid: tip.clone(),
                            has_in_flight: intent.is_some(),
                        }
                    }
                    (_, intent, AdvertisedOid::AbsentOrZero) => {
                        PollClassification::RemoteUnchanged {
                            has_in_flight: intent.is_some(),
                        }
                    }
                }
            }
        }

        // AC-1: Compile-time proof that `classify` takes ONLY immutable values.
        let classify_fn: fn(&PollSnapshot, &AdvertisedOid) -> PollClassification =
            StubClassifier::classify;

        let empty_snapshot = PollSnapshot {
            binding_id: "core".to_owned(),
            path: "/project/core".to_owned(),
            remote: "acme/core".to_owned(),
            generation: 0,
            is_parked: false,
            last_pushed: None,
            in_flight: None,
        };
        let in_flight_snapshot = PollSnapshot {
            binding_id: "core".to_owned(),
            path: "/project/core".to_owned(),
            remote: "acme/core".to_owned(),
            generation: 3,
            is_parked: false,
            last_pushed: Some("1".repeat(40)),
            in_flight: Some(PollInFlightSnapshot {
                new_oid: "2".repeat(40),
                remote_old: "1".repeat(40),
                outbox_row_id: Some(7),
            }),
        };

        let samples = [
            classify_fn(&empty_snapshot, &AdvertisedOid::AbsentOrZero),
            classify_fn(&in_flight_snapshot, &AdvertisedOid::AbsentOrZero),
            classify_fn(&in_flight_snapshot, &AdvertisedOid::Present("2".repeat(40))),
            classify_fn(&in_flight_snapshot, &AdvertisedOid::Present("3".repeat(40))),
        ];

        // AC-2: Exhaustive match across all four closed enum variants.
        let labels: Vec<&'static str> = samples
            .iter()
            .map(|c| match c {
                PollClassification::FirstCreate => "first_create",
                PollClassification::RemoteUnchanged { .. } => "remote_unchanged",
                PollClassification::SelfComplete { .. } => "self_complete",
                PollClassification::RemoteDiverged { .. } => "remote_diverged",
            })
            .collect();
        assert_eq!(
            labels,
            vec![
                "first_create",
                "remote_unchanged",
                "self_complete",
                "remote_diverged",
            ]
        );
    }

    /// `OX-54` VER-1 (AC-1..AC-2):
    /// - `advertised == last_pushed` returns `RemoteUnchanged` with accurate
    ///   `has_in_flight` flag (`false` without intent, `true` with intent —
    ///   never conflating an active intent with `idle`).
    /// - `advertised == in_flight.new_oid` returns `SelfComplete`.
    /// - Third remote OID (including a GitHub-side merge commit) or absent
    ///   remote branch returns `RemoteDiverged`.
    #[test]
    fn classify_existing_three_tips() {
        use super::{ExistingCursorPollClassifier, ZERO_OID, classify_existing_cursor};

        let last = "1".repeat(40);
        let new_oid = "2".repeat(40);
        let third_oid = "3".repeat(40);

        let snap_no_intent = PollSnapshot {
            binding_id: "core".to_owned(),
            path: "/project/core".to_owned(),
            remote: "acme/core".to_owned(),
            generation: 5,
            is_parked: false,
            last_pushed: Some(last.clone()),
            in_flight: None,
        };
        let snap_with_intent = PollSnapshot {
            in_flight: Some(PollInFlightSnapshot {
                new_oid: new_oid.clone(),
                remote_old: last.clone(),
                outbox_row_id: Some(11),
            }),
            ..snap_no_intent.clone()
        };

        // AC-1: advertised == last_pushed without intent -> RemoteUnchanged { has_in_flight: false }.
        assert_eq!(
            ExistingCursorPollClassifier::classify(
                &snap_no_intent,
                &AdvertisedOid::Present(last.clone()),
            ),
            PollClassification::RemoteUnchanged {
                has_in_flight: false,
            }
        );

        // AC-1: advertised == last_pushed WITH intent -> RemoteUnchanged { has_in_flight: true } (not idle!).
        let with_intent_unchanged = ExistingCursorPollClassifier::classify(
            &snap_with_intent,
            &AdvertisedOid::Present(last.clone()),
        );
        assert_eq!(
            with_intent_unchanged,
            PollClassification::RemoteUnchanged {
                has_in_flight: true,
            }
        );
        assert_ne!(
            with_intent_unchanged,
            PollClassification::RemoteUnchanged {
                has_in_flight: false,
            }
        );

        // AC-2: advertised == in_flight.new_oid -> SelfComplete.
        assert_eq!(
            classify_existing_cursor(&snap_with_intent, &AdvertisedOid::Present(new_oid.clone())),
            PollClassification::SelfComplete {
                matched_new_oid: new_oid,
            }
        );

        // AC-2: third OID (both with and without intent) -> RemoteDiverged (never infers GitHub merge).
        assert_eq!(
            classify_existing_cursor(&snap_no_intent, &AdvertisedOid::Present(third_oid.clone())),
            PollClassification::RemoteDiverged {
                observed_remote_oid: third_oid.clone(),
                has_in_flight: false,
            }
        );
        assert_eq!(
            classify_existing_cursor(
                &snap_with_intent,
                &AdvertisedOid::Present(third_oid.clone()),
            ),
            PollClassification::RemoteDiverged {
                observed_remote_oid: third_oid,
                has_in_flight: true,
            }
        );

        // AC-2: vanished remote main when last_pushed is Some -> RemoteDiverged.
        assert_eq!(
            classify_existing_cursor(&snap_no_intent, &AdvertisedOid::AbsentOrZero),
            PollClassification::RemoteDiverged {
                observed_remote_oid: ZERO_OID.to_owned(),
                has_in_flight: false,
            }
        );
    }

    /// `OX-91` VER-1 (AC-1..AC-3):
    /// - Empty cursor (`last_pushed == None`, `in_flight == None`) + absent or
    ///   all-zero remote tip -> `FirstCreate`.
    /// - Empty cursor without intent + any non-zero remote OID ->
    ///   `RemoteDiverged { has_in_flight: false }` (never infers remote
    ///   accepted a local first push).
    /// - Strictly implements `OX-126`'s pure `PollClassifier` interface.
    #[test]
    fn classify_empty_without_intent() {
        use super::{EmptyWithoutIntentPollClassifier, ZERO_OID, classify_empty_without_intent};

        // AC-3: Pure signature boundary.
        let classify_fn: fn(&PollSnapshot, &AdvertisedOid) -> PollClassification =
            EmptyWithoutIntentPollClassifier::classify;

        let empty = PollSnapshot {
            binding_id: "new-bind".to_owned(),
            path: "/project/new".to_owned(),
            remote: "acme/new".to_owned(),
            generation: 0,
            is_parked: false,
            last_pushed: None,
            in_flight: None,
        };

        // AC-1: absent or all-zero remote main -> FirstCreate.
        assert_eq!(
            classify_fn(&empty, &AdvertisedOid::AbsentOrZero),
            PollClassification::FirstCreate
        );
        assert_eq!(
            classify_empty_without_intent(&empty, &AdvertisedOid::from_raw_tip("")),
            PollClassification::FirstCreate
        );
        assert_eq!(
            classify_empty_without_intent(&empty, &AdvertisedOid::from_raw_tip(ZERO_OID)),
            PollClassification::FirstCreate
        );

        // AC-2: non-zero remote OID on empty cursor without intent -> RemoteDiverged.
        let remote_oid = "4".repeat(40);
        assert_eq!(
            classify_fn(&empty, &AdvertisedOid::from_raw_tip(&remote_oid)),
            PollClassification::RemoteDiverged {
                observed_remote_oid: remote_oid,
                has_in_flight: false,
            }
        );
    }

    /// `OX-122` VER-1 (AC-1..AC-4):
    /// - Empty cursor (`last_pushed == None`) with persisted first-create
    ///   `in_flight` intent and absent/zero remote main ->
    ///   `RemoteUnchanged { has_in_flight: true }` (retains original intent for
    ///   Q5 idempotent retry).
    /// - Advertised == `in_flight.new_oid` -> `SelfComplete`.
    /// - Any other non-zero remote OID -> `RemoteDiverged { has_in_flight: true }`
    ///   (never infers GitHub-side merge completion).
    /// - Strictly implements `OX-126`'s pure `PollClassifier` interface.
    #[test]
    fn classify_empty_with_persisted_intent() {
        use super::{Q4PollClassifier, ZERO_OID, classify_poll_snapshot};

        // AC-4: Pure OX-126 classifier boundary.
        let classify_fn: fn(&PollSnapshot, &AdvertisedOid) -> PollClassification =
            Q4PollClassifier::classify;

        let first_new_oid = "5".repeat(40);
        let third_oid = "6".repeat(40);
        let snap = PollSnapshot {
            binding_id: "first-create-bind".to_owned(),
            path: "/project/first".to_owned(),
            remote: "acme/first".to_owned(),
            generation: 1,
            is_parked: false,
            last_pushed: None,
            in_flight: Some(PollInFlightSnapshot {
                new_oid: first_new_oid.clone(),
                remote_old: ZERO_OID.to_owned(),
                outbox_row_id: Some(77),
            }),
        };

        // AC-1: remote still has no main (crash-before-accept) -> RemoteUnchanged { has_in_flight: true }.
        assert_eq!(
            classify_fn(&snap, &AdvertisedOid::AbsentOrZero),
            PollClassification::RemoteUnchanged {
                has_in_flight: true,
            }
        );
        assert_eq!(
            classify_poll_snapshot(&snap, &AdvertisedOid::from_raw_tip(ZERO_OID)),
            PollClassification::RemoteUnchanged {
                has_in_flight: true,
            }
        );

        // AC-2: remote advertises first-create intent.new_oid (crash-after-accept) -> SelfComplete.
        assert_eq!(
            classify_fn(&snap, &AdvertisedOid::Present(first_new_oid.clone())),
            PollClassification::SelfComplete {
                matched_new_oid: first_new_oid,
            }
        );

        // AC-3: any other non-zero remote OID -> RemoteDiverged { has_in_flight: true }.
        assert_eq!(
            classify_fn(&snap, &AdvertisedOid::Present(third_oid.clone())),
            PollClassification::RemoteDiverged {
                observed_remote_oid: third_oid,
                has_in_flight: true,
            }
        );
    }

    /// `OX-92` VER-2 (AC-1, AC-6, AC-7):
    /// - Compile-time verification that the park entry accepts ONLY a sealed
    ///   `DivergedWithIntent` and a cursor-only `&dyn PollParkCursorWriter`
    ///   (no SSH or Git write handles).
    /// - `DivergedWithIntent::from_verdict` rejects non-diverged, no-intent,
    ///   and already-parked verdicts.
    #[tokio::test]
    async fn diverged_with_intent_cursor_only_signature() {
        use std::sync::{
            Arc,
            atomic::{AtomicUsize, Ordering},
        };

        use super::{
            CursorStorageError, DivergedWithIntent, Future, Pin, PollOnceVerdict,
            PollParkCursorWriter, PollParkOutcome, apply_poll_park_diverged_with_intent,
            github_sync_cursor,
        };

        struct MockCursorOnlyWriter {
            calls: Arc<AtomicUsize>,
        }
        impl PollParkCursorWriter for MockCursorOnlyWriter {
            fn park_diverged_with_intent<'a>(
                &'a self,
                diverged: &'a DivergedWithIntent,
            ) -> Pin<
                Box<
                    dyn Future<Output = Result<github_sync_cursor::Model, CursorStorageError>>
                        + Send
                        + 'a,
                >,
            > {
                self.calls.fetch_add(1, Ordering::SeqCst);
                Box::pin(async move {
                    Ok(github_sync_cursor::Model {
                        binding_id: diverged.binding_id().to_owned(),
                        path: diverged.path().to_owned(),
                        remote: diverged.remote().to_owned(),
                        last_pushed: Some(diverged.in_flight_remote_old().to_owned()),
                        generation: diverged.generation() + 1,
                        state: "parked".to_owned(),
                        park_reason: Some(format!(
                            "remote_diverged:observed={}",
                            diverged.observed_remote_oid()
                        )),
                        updated_at: chrono::Utc::now().fixed_offset(),
                        config_identity: None,
                        in_flight_new_oid: Some(diverged.in_flight_new_oid().to_owned()),
                        in_flight_remote_old: Some(diverged.in_flight_remote_old().to_owned()),
                        in_flight_outbox_row_id: diverged.outbox_row_id(),
                    })
                })
            }
        }

        let c1 = "1".repeat(40);
        let c2 = "2".repeat(40);
        let c3 = "3".repeat(40);
        let valid_verdict = PollOnceVerdict {
            snapshot: PollSnapshot {
                binding_id: "core".to_owned(),
                path: "/project/core".to_owned(),
                remote: "acme/core".to_owned(),
                generation: 4,
                is_parked: false,
                last_pushed: Some(c1.clone()),
                in_flight: Some(PollInFlightSnapshot {
                    new_oid: c2.clone(),
                    remote_old: c1.clone(),
                    outbox_row_id: Some(9),
                }),
            },
            advertised: AdvertisedOid::Present(c3.clone()),
            classification: PollClassification::RemoteDiverged {
                observed_remote_oid: c3.clone(),
                has_in_flight: true,
            },
        };

        // AC-1: Valid diverged-with-intent verdict produces sealed DTO.
        let diverged = DivergedWithIntent::from_verdict(&valid_verdict).expect("sealed DTO");
        assert_eq!(diverged.generation(), 4);
        assert_eq!(diverged.in_flight_new_oid(), c2);
        assert_eq!(diverged.in_flight_remote_old(), c1);
        assert_eq!(diverged.observed_remote_oid(), c3);

        // AC-6: Already-parked verdict rejected -> None (no duplicate park).
        let mut already_parked = valid_verdict.clone();
        already_parked.snapshot.is_parked = true;
        assert!(DivergedWithIntent::from_verdict(&already_parked).is_none());

        // No-intent diverged verdict belongs to OX-127 -> None here.
        let mut no_intent = valid_verdict.clone();
        no_intent.snapshot.in_flight = None;
        no_intent.classification = PollClassification::RemoteDiverged {
            observed_remote_oid: c3.clone(),
            has_in_flight: false,
        };
        assert!(DivergedWithIntent::from_verdict(&no_intent).is_none());

        // Non-diverged verdict -> None.
        let mut unchanged = valid_verdict;
        unchanged.classification = PollClassification::RemoteUnchanged {
            has_in_flight: true,
        };
        assert!(DivergedWithIntent::from_verdict(&unchanged).is_none());

        // AC-7: Entry accepts ONLY `(&DivergedWithIntent, &dyn PollParkCursorWriter)`.
        let calls = Arc::new(AtomicUsize::new(0));
        let writer = MockCursorOnlyWriter {
            calls: Arc::clone(&calls),
        };
        let outcome = apply_poll_park_diverged_with_intent(&diverged, &writer)
            .await
            .expect("mock park");
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        assert!(matches!(outcome, PollParkOutcome::Parked { .. }));
    }

    /// `OX-94` VER-1 (AC-1..AC-2):
    /// - Pure signature `fn(&PollSnapshot, &AdvertisedOid) -> Option<RetryCandidate>`
    ///   with zero DB/SSH handles and NO `idle` state variant.
    /// - Returns `Some(RetryCandidate)` ONLY when `is_parked == true`, `in_flight`
    ///   is preserved, and `advertised == last_pushed` (or `AbsentOrZero` for
    ///   first-create intent).
    /// - Returns `None` for non-parked bindings, parked bindings without intent,
    ///   self-complete/third-OID/absent tips, mismatched `remote_old`, or
    ///   advertise/cursor errors.
    #[test]
    fn parked_intent_retry_eligibility() {
        use super::{
            PollAdvertiseError, PollOnceError, PollOnceVerdict, RetryCandidate,
            classify_parked_intent_retry, classify_parked_intent_retry_from_result,
        };

        // AC-2: Compile-time proof that classifier uses OX-126's pure signature.
        let pure_fn: fn(&PollSnapshot, &AdvertisedOid) -> Option<RetryCandidate> =
            classify_parked_intent_retry;

        let c1 = "1".repeat(40);
        let c2 = "2".repeat(40);
        let c3 = "3".repeat(40);
        let zero = "0".repeat(40);

        let parked_with_intent = PollSnapshot {
            binding_id: "core".to_owned(),
            path: "/project/core".to_owned(),
            remote: "acme/core".to_owned(),
            generation: 9,
            is_parked: true,
            last_pushed: Some(c1.clone()),
            in_flight: Some(PollInFlightSnapshot {
                new_oid: c2.clone(),
                remote_old: c1.clone(),
                outbox_row_id: Some(94),
            }),
        };

        // AC-1: Parked + in_flight + advertise == last_pushed -> Some(RetryCandidate).
        let candidate = pure_fn(&parked_with_intent, &AdvertisedOid::Present(c1.clone()))
            .expect("eligible retry candidate");
        assert_eq!(candidate.binding_id(), "core");
        assert_eq!(candidate.generation(), 9);
        assert_eq!(candidate.in_flight_new_oid(), c2);
        assert_eq!(candidate.in_flight_remote_old(), c1);
        assert_eq!(candidate.outbox_row_id(), Some(94));

        // First-create parked intent (`last_pushed = None`, `remote_old = zeros`)
        // with empty remote -> Some(RetryCandidate).
        let parked_first_create = PollSnapshot {
            binding_id: "new".to_owned(),
            path: "/project/new".to_owned(),
            remote: "acme/new".to_owned(),
            generation: 3,
            is_parked: true,
            last_pushed: None,
            in_flight: Some(PollInFlightSnapshot {
                new_oid: c1.clone(),
                remote_old: zero,
                outbox_row_id: Some(95),
            }),
        };
        let first_cand = pure_fn(&parked_first_create, &AdvertisedOid::AbsentOrZero)
            .expect("eligible first-create retry candidate");
        assert_eq!(first_cand.in_flight_new_oid(), c1);

        // AC-2: Other tips return None.
        assert!(pure_fn(&parked_with_intent, &AdvertisedOid::Present(c2.clone())).is_none());
        assert!(pure_fn(&parked_with_intent, &AdvertisedOid::Present(c3.clone())).is_none());
        assert!(pure_fn(&parked_with_intent, &AdvertisedOid::AbsentOrZero).is_none());
        assert!(pure_fn(&parked_first_create, &AdvertisedOid::Present(c3.clone())).is_none());

        // Non-parked binding returns None.
        let mut not_parked = parked_with_intent.clone();
        not_parked.is_parked = false;
        assert!(pure_fn(&not_parked, &AdvertisedOid::Present(c1.clone())).is_none());

        // Parked binding WITHOUT intent returns None (belongs to OX-63).
        let mut no_intent = parked_with_intent.clone();
        no_intent.in_flight = None;
        assert!(pure_fn(&no_intent, &AdvertisedOid::Present(c1.clone())).is_none());

        // AC-2: Advertise / cursor errors return None via result wrapper.
        let err = PollOnceError::Advertise(PollAdvertiseError::Cancelled);
        assert!(classify_parked_intent_retry_from_result(Err(&err)).is_none());
        let ok_verdict = PollOnceVerdict {
            snapshot: parked_with_intent,
            advertised: AdvertisedOid::Present(c1),
            classification: PollClassification::RemoteUnchanged {
                has_in_flight: true,
            },
        };
        assert_eq!(
            classify_parked_intent_retry_from_result(Ok(&ok_verdict)),
            Some(candidate)
        );
    }

    /// `OX-95` VER-1 (AC-1..AC-4):
    /// - Fake monotonic clock verifies:
    ///   - Disabled config produces zero ticks; enabled config emits only
    ///     configured bindings (and stops emitting removed bindings on refresh).
    ///   - Adjacent ticks obey `OX-55`'s validated `poll_interval_seconds`.
    ///   - Active polls per binding remain `<= 1`: an unfinished binding is
    ///     skipped on the next tick until `mark_finished` releases it.
    ///   - Returned items are read-only `PollBindingIdentity` values with zero
    ///     GitHub/SSH/cursor write handles.
    #[test]
    fn eligible_cadence_and_bound() {
        use std::time::Duration;

        use super::{PollBindingIdentity, PollTickSelector};
        use crate::config::{GithubSyncBinding, GithubSyncConfig};

        let b_a = GithubSyncBinding {
            id: "alpha".to_owned(),
            path: "/project/alpha".to_owned(),
            remote: "acme/alpha".to_owned(),
        };
        let b_b = GithubSyncBinding {
            id: "beta".to_owned(),
            path: "/project/beta".to_owned(),
            remote: "acme/beta".to_owned(),
        };

        // AC-1: Disabled config yields zero ticks and no next delay.
        let disabled_cfg = GithubSyncConfig {
            enabled: false,
            poll_interval_seconds: 30,
            bindings: vec![b_a.clone()],
            ..GithubSyncConfig::default()
        };
        let mut disabled_sel = PollTickSelector::from_config(&disabled_cfg);
        assert!(!disabled_sel.is_enabled());
        assert_eq!(disabled_sel.next_tick_delay(Duration::ZERO), None);
        assert!(disabled_sel.select_due(Duration::ZERO).is_empty());

        // AC-1 & AC-2: Enabled config emits configured bindings spaced by `poll_interval_seconds`.
        let mut enabled_cfg = GithubSyncConfig {
            enabled: true,
            poll_interval_seconds: 30,
            bindings: vec![b_a.clone(), b_b.clone()],
            ..GithubSyncConfig::default()
        };
        let mut sel = PollTickSelector::from_config(&enabled_cfg);
        assert_eq!(sel.interval(), Duration::from_secs(30));
        assert_eq!(sel.next_tick_delay(Duration::ZERO), Some(Duration::ZERO));

        // Tick 1 at t = 0s emits both configured bindings.
        let tick1: Vec<PollBindingIdentity> = sel.select_due(Duration::from_secs(0));
        assert_eq!(
            tick1,
            vec![
                PollBindingIdentity::from(&b_a),
                PollBindingIdentity::from(&b_b),
            ]
        );
        assert_eq!(sel.active_count("alpha"), 1);
        assert_eq!(sel.active_count("beta"), 1);

        // AC-2: Before 30s elapsed (t = 29s), no tick fires and delay is 1s.
        assert_eq!(
            sel.next_tick_delay(Duration::from_secs(29)),
            Some(Duration::from_secs(1))
        );
        assert!(sel.select_due(Duration::from_secs(29)).is_empty());

        // AC-3: Finish ONLY `beta`; leave `alpha` still active when tick 2 fires at t = 30s.
        sel.mark_finished("beta");
        assert_eq!(sel.active_count("alpha"), 1);
        assert_eq!(sel.active_count("beta"), 0);

        let tick2 = sel.select_due(Duration::from_secs(30));
        assert_eq!(
            tick2,
            vec![PollBindingIdentity::from(&b_b)],
            "AC-3: active binding `alpha` must be skipped so active count stays <= 1"
        );
        assert_eq!(sel.active_count("alpha"), 1);
        assert_eq!(sel.active_count("beta"), 1);

        // Finish both before tick 3 at t = 60s.
        sel.mark_finished("alpha");
        sel.mark_finished("beta");
        assert_eq!(sel.active_count("alpha"), 0);
        assert_eq!(sel.active_count("beta"), 0);

        // AC-1: Refresh config removing `beta`; tick 3 at t = 60s emits ONLY `alpha`.
        enabled_cfg.bindings = vec![b_a.clone()];
        sel.refresh_eligible(&enabled_cfg);
        let tick3 = sel.select_due(Duration::from_secs(60));
        assert_eq!(tick3, vec![PollBindingIdentity::from(&b_a)]);
        assert_eq!(sel.active_count("alpha"), 1);
        assert_eq!(sel.active_count("beta"), 0);

        // AC-4: Selector returns pure read-only values with zero write handles.
        let _: fn(&mut PollTickSelector, Duration) -> Vec<PollBindingIdentity> =
            PollTickSelector::select_due;
    }
}
