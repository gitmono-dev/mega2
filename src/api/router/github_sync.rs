//! Operator HTTP authentication, DTOs, and control-plane endpoints for
//! outbound GitHub sync (`plan-20260920` Track 5: `OX-48`, `OX-37`, `OX-76`,
//! `OX-101`, `OX-15`, `OX-77`, `OX-111`, `OX-154`, `OX-46`, `OX-110`, `OX-135`,
//! `OX-16`, `OX-45`, `OX-17`, `OX-18`, `OX-117`).

use axum::{
    Json,
    extract::{Path, State},
    http::{HeaderMap, header::AUTHORIZATION},
};
use base64::Engine;
use serde::{Deserialize, Serialize};
use utoipa::ToSchema;
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::MonoApiServiceState,
    callisto::github_sync_cursor,
    ceres::{
        api_service::cache::GitObjectCache,
        github_sync::{
            send_pack::{self, ForceReportFailureKind, ForceReportOutcome, ZERO_OID},
            ssh,
            worker::{
                ForceConvergenceOutcome, ForceExecutionResult, GithubSyncWorker, ValidatedForce,
            },
        },
    },
    common::errors::{
        GithubSyncOperatorConflictKind, GithubSyncOperatorError, GithubSyncOperatorErrorDto,
    },
    config::{GithubSyncConfig, GithubSyncOperatorAction, GithubSyncOperatorToken},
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
            github_sync_cursor::{
                CursorStorageError, GithubSyncCursorStorage, PersistedRemoteTipObservation,
                is_all_zero_oid,
            },
        },
    },
};

/// Frozen Q7 state machine values for outbound GitHub sync bindings (`OX-101` AC-1).
///
/// `running` and `queued` are intentionally NOT states; they collapse into `in_flight`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, ToSchema)]
#[serde(rename_all = "snake_case")]
pub enum GithubSyncBindingState {
    Idle,
    InFlight,
    Parked,
    Disabled,
}

impl GithubSyncBindingState {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Idle => "idle",
            Self::InFlight => "in_flight",
            Self::Parked => "parked",
            Self::Disabled => "disabled",
        }
    }
}

/// Allowlisted core status DTO containing strictly `binding_id`, frozen Q7
/// `state`, and safe optional `reason` (`OX-101` AC-1..AC-3).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, ToSchema)]
pub struct GithubSyncStatusCoreDto {
    pub binding_id: String,
    pub state: GithubSyncBindingState,
    pub reason: Option<String>,
}

impl GithubSyncStatusCoreDto {
    /// Explicit allowlisted field constructor (`OX-101` AC-3).
    pub fn new(binding_id: String, state: GithubSyncBindingState, reason: Option<String>) -> Self {
        Self {
            binding_id,
            state,
            reason,
        }
    }
}

/// Operator status HTTP response DTO extending [`GithubSyncStatusCoreDto`] with
/// read-only tip observations (`OX-77`) and closed cursor recovery fields
/// (`OX-109`, `OX-53`).
///
/// `last_observed_remote_tip` and `observed_at` reflect ONLY the most recent
/// persisted cursor observation — GET never runs live SSH `advertise` and does
/// not imply real-time freshness.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, ToSchema)]
pub struct GithubSyncStatusResponseDto {
    pub binding_id: String,
    pub state: GithubSyncBindingState,
    pub reason: Option<String>,
    /// Current local native `main` commit OID at the binding's monorepo path,
    /// or `null` if the path has no materialized native `main` ref.
    pub local_main_oid: Option<String>,
    /// Persisted last-observed remote `refs/heads/main` tip from cursor state
    /// (not a live SSH probe), or `null` when never observed.
    pub last_observed_remote_tip: Option<String>,
    /// RFC 3339 timestamp of the last persisted remote tip observation, or
    /// `null` when never observed.
    pub observed_at: Option<String>,
    /// Closed cursor recovery snapshot (`OX-109` / `OX-53`) read from the same
    /// persisted cursor row as write-command CAS (zero extra SSH or DB writes).
    pub cursor: GithubSyncCursorStatusDto,
}

impl GithubSyncStatusResponseDto {
    pub fn from_parts(
        core: GithubSyncStatusCoreDto,
        local_main_oid: Option<String>,
        observation: Option<PersistedRemoteTipObservation>,
        cursor: GithubSyncCursorStatusDto,
    ) -> Self {
        let (last_observed_remote_tip, observed_at) = match observation {
            Some(obs) => (Some(obs.remote_tip), Some(obs.observed_at)),
            None => (None, None),
        };
        Self {
            binding_id: core.binding_id,
            state: core.state,
            reason: core.reason,
            local_main_oid,
            last_observed_remote_tip,
            observed_at,
            cursor,
        }
    }
}

/// Map a stored `park_reason` into a safe, closed reason label so raw SSH
/// diagnostics or secret material can never leak through status DTOs.
pub fn sanitize_status_reason(raw: Option<&str>) -> Option<String> {
    let text = raw?.trim();
    if text.is_empty() {
        return None;
    }
    let lowered = text.to_ascii_lowercase();
    let label = if lowered.contains("operator_abort") {
        "operator_abort"
    } else if lowered.contains("diverged") || lowered.contains("divergence") {
        "remote_diverged"
    } else if lowered.contains("identity mismatch") {
        "binding_identity_mismatch"
    } else if lowered.contains("rejected main delete") || lowered.contains("report_ng") {
        "remote_delete_rejected"
    } else if lowered.contains("non-empty remote") {
        "remote_non_empty"
    } else {
        "parked"
    };
    Some(label.to_owned())
}

/// Closed, allowlisted cursor recovery projection for operator `status`
/// (`OX-109` AC-1..AC-4).
///
/// Projects strictly `last_pushed`, optional `in_flight_new_oid`, and
/// `generation` from the same `github_sync_cursor` snapshot used by write CAS;
/// never serializes raw `github_sync_cursor::Model`, `park_reason`,
/// `config_identity`, `path`, `remote`, or internal outbox IDs.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, ToSchema)]
pub struct GithubSyncCursorStatusDto {
    /// Persisted `github_sync_cursor.last_pushed` OID, or `null` if never pushed.
    pub last_pushed: Option<String>,
    /// Active `in_flight.new_oid`, or `null` when no in-flight intent exists.
    pub in_flight_new_oid: Option<String>,
    /// Persisted `github_sync_cursor.generation` read from the same snapshot as write CAS.
    pub generation: i64,
}

impl GithubSyncCursorStatusDto {
    pub const ALLOWLISTED_FIELDS: [&'static str; 3] =
        ["last_pushed", "in_flight_new_oid", "generation"];
}

/// Project a persisted `github_sync_cursor` snapshot into the closed
/// [`GithubSyncCursorStatusDto`] (`OX-109` AC-1..AC-4).
pub fn project_binding_cursor_status(
    cursor: Option<&github_sync_cursor::Model>,
) -> GithubSyncCursorStatusDto {
    match cursor {
        Some(cur) => GithubSyncCursorStatusDto {
            last_pushed: cur
                .last_pushed
                .as_deref()
                .filter(|s| !s.is_empty())
                .map(str::to_owned),
            in_flight_new_oid: cur
                .in_flight_new_oid
                .as_deref()
                .filter(|s| !s.is_empty())
                .map(str::to_owned),
            generation: cur.generation,
        },
        None => GithubSyncCursorStatusDto {
            last_pushed: None,
            in_flight_new_oid: None,
            generation: 0,
        },
    }
}

/// Project a binding's persisted cursor + enabled flag into the closed four-state
/// core status DTO (`OX-101`).
pub fn project_binding_status_core(
    binding_id: &str,
    sync_enabled: bool,
    cursor: Option<&github_sync_cursor::Model>,
) -> GithubSyncStatusCoreDto {
    if !sync_enabled {
        return GithubSyncStatusCoreDto::new(
            binding_id.to_owned(),
            GithubSyncBindingState::Disabled,
            Some("sync_disabled".to_owned()),
        );
    }
    match cursor {
        Some(cur) if cur.state == "parked" => GithubSyncStatusCoreDto::new(
            binding_id.to_owned(),
            GithubSyncBindingState::Parked,
            sanitize_status_reason(cur.park_reason.as_deref())
                .or_else(|| Some("parked".to_owned())),
        ),
        Some(cur) if cur.in_flight_new_oid.is_some() => GithubSyncStatusCoreDto::new(
            binding_id.to_owned(),
            GithubSyncBindingState::InFlight,
            None,
        ),
        _ => {
            GithubSyncStatusCoreDto::new(binding_id.to_owned(), GithubSyncBindingState::Idle, None)
        }
    }
}

/// Structured operator authentication/authorization classification (`OX-37`).
///
/// Intentionally carries no raw credentials, headers, or unbounded internal
/// diagnostics so downstream HTTP projection (`OX-76`) stays closed and safe.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OperatorAuthError {
    /// Missing or unknown operator token (`OX-37` AC-1, AC-2) -> HTTP 401.
    Unauthenticated,
    /// Authenticated token lacks scope for the requested binding (`OX-37` AC-3) -> HTTP 403.
    ForbiddenBinding,
    /// Authenticated token lacks scope for the requested action (`OX-37` AC-4) -> HTTP 403.
    ForbiddenAction,
}

impl From<OperatorAuthError> for GithubSyncOperatorError {
    fn from(err: OperatorAuthError) -> Self {
        match err {
            OperatorAuthError::Unauthenticated => Self::Unauthenticated,
            OperatorAuthError::ForbiddenBinding | OperatorAuthError::ForbiddenAction => {
                Self::Forbidden
            }
        }
    }
}

/// Project an operator error into its closed HTTP `(StatusCode, GithubSyncOperatorErrorDto)`
/// pair (`OX-76`).
pub fn project_operator_error(
    err: GithubSyncOperatorError,
) -> (axum::http::StatusCode, GithubSyncOperatorErrorDto) {
    (err.status(), err.to_dto())
}

/// Verified operator identity and checked scope produced by
/// [`authorize_operator_request`] for downstream handlers (`OX-37` AC-5).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AuthorizedOperator {
    pub actor_name: String,
    pub binding_id: String,
    pub action: GithubSyncOperatorAction,
}

/// Extract a presented operator secret from `Authorization: Bearer <token>` or
/// `Authorization: Basic <base64(user:token)>` (`OX-37`, Q7 AC-1).
pub fn extract_operator_token_from_headers(headers: &HeaderMap) -> Option<String> {
    let raw = headers.get(AUTHORIZATION).and_then(|v| v.to_str().ok())?;
    let trimmed = raw.trim();
    if let Some(rest) = trimmed
        .strip_prefix("Bearer ")
        .or_else(|| trimmed.strip_prefix("bearer "))
    {
        let token = rest.trim();
        return (!token.is_empty()).then(|| token.to_owned());
    }
    let basic_payload = trimmed
        .strip_prefix("Basic ")
        .or_else(|| trimmed.strip_prefix("basic "))?;
    let decoded = base64::engine::general_purpose::STANDARD
        .decode(basic_payload.trim())
        .ok()?;
    let decoded = String::from_utf8(decoded).ok()?;
    let (_user, password) = decoded.split_once(':')?;
    let password = password.trim();
    (!password.is_empty()).then(|| password.to_owned())
}

/// Resolve an operator token strictly within the `[github_sync].operator_tokens`
/// credential family (`OX-48` AC-1/AC-2, Q7 AC-1/AC-3).
///
/// Isolation guarantees:
/// - Operator tokens NEVER authorize Git push or website/user sessions.
/// - Git push tokens (`[[git.push_tokens]]`) NEVER authorize operator commands.
/// - `git.push_auth = "none"` NEVER synthesizes an `"anonymous"` operator
///   identity or grants any binding/action scope.
pub fn resolve_operator_token_identity<'a>(
    sync_cfg: &'a GithubSyncConfig,
    presented_secret: Option<&str>,
) -> Option<&'a GithubSyncOperatorToken> {
    let secret = presented_secret?.trim();
    if secret.is_empty() {
        return None;
    }
    sync_cfg.lookup_operator_token(secret)
}

/// Authenticate and authorize an operator HTTP request against
/// `[github_sync].operator_tokens` (`OX-37` AC-1..AC-5).
///
/// Order:
/// 1. Missing `Authorization` token -> [`OperatorAuthError::Unauthenticated`].
/// 2. Unknown token -> [`OperatorAuthError::Unauthenticated`].
/// 3. Target `binding_id` outside token's `bindings` -> [`OperatorAuthError::ForbiddenBinding`].
/// 4. Target `action` outside token's `actions` -> [`OperatorAuthError::ForbiddenAction`].
/// 5. Otherwise returns [`AuthorizedOperator`] with `token.name` and verified scope.
pub fn authorize_operator_request(
    sync_cfg: &GithubSyncConfig,
    headers: &HeaderMap,
    binding_id: &str,
    action: GithubSyncOperatorAction,
) -> Result<AuthorizedOperator, OperatorAuthError> {
    let presented =
        extract_operator_token_from_headers(headers).ok_or(OperatorAuthError::Unauthenticated)?;
    let token = resolve_operator_token_identity(sync_cfg, Some(&presented))
        .ok_or(OperatorAuthError::Unauthenticated)?;
    if !token.allows_binding(binding_id) {
        return Err(OperatorAuthError::ForbiddenBinding);
    }
    if !token.allows_action(action) {
        return Err(OperatorAuthError::ForbiddenAction);
    }
    Ok(AuthorizedOperator {
        actor_name: token.name.clone(),
        binding_id: binding_id.to_owned(),
        action,
    })
}

/// Read-only operator status endpoint for one configured `[github_sync]` binding
/// (`OX-15` AC-1..AC-3, `OX-77` AC-1..AC-4).
///
/// Reuses `OX-37` token scope guard and `OX-76` error projection, reads only
/// persisted cursor state and local native `main` ref (never mutates cursor rows
/// and never initiates SSH / receive-pack), and returns `GithubSyncStatusResponseDto`.
#[utoipa::path(
    get,
    path = "/github-sync/bindings/{id}/status",
    params(
        ("id" = String, Path, description = "Configured github_sync binding ID")
    ),
    responses(
        (status = 200, description = "Binding status and persisted tip observations (non-live)", body = GithubSyncStatusResponseDto),
        (status = 401, description = "Missing or unknown operator token", body = GithubSyncOperatorErrorDto),
        (status = 403, description = "Operator token lacks binding or action scope", body = GithubSyncOperatorErrorDto),
        (status = 404, description = "Unknown binding ID", body = GithubSyncOperatorErrorDto),
    ),
    tag = crate::api::api_doc::GITHUB_SYNC_TAG
)]
pub async fn get_binding_status(
    State(state): State<MonoApiServiceState>,
    Path(binding_id): Path<String>,
    headers: HeaderMap,
) -> Result<Json<GithubSyncStatusResponseDto>, GithubSyncOperatorError> {
    let config = state.storage.config();
    let _actor = authorize_operator_request(
        &config.github_sync,
        &headers,
        &binding_id,
        GithubSyncOperatorAction::Status,
    )?;

    let binding = config
        .github_sync
        .bindings
        .iter()
        .find(|b| b.id == binding_id)
        .ok_or(GithubSyncOperatorError::UnknownBinding)?;

    let mono = state.storage.mono_storage();
    let local_main_oid = mono
        .get_main_ref(&binding.path)
        .await
        .map_err(|_| GithubSyncOperatorError::Internal)?
        .map(|r| r.ref_commit_hash);

    let cursor_storage = GithubSyncCursorStorage::new(mono.base.clone());
    let cursor = cursor_storage
        .get_cursor(&binding_id)
        .await
        .map_err(|_| GithubSyncOperatorError::Internal)?;

    let core =
        project_binding_status_core(&binding_id, config.github_sync.enabled, cursor.as_ref());
    let observation = GithubSyncCursorStorage::extract_last_observed_remote_tip(cursor.as_ref());
    let cursor_dto = project_binding_cursor_status(cursor.as_ref());

    Ok(Json(GithubSyncStatusResponseDto::from_parts(
        core,
        local_main_oid,
        observation,
        cursor_dto,
    )))
}

/// Closed outcome code taxonomy for operator write-command audit records
/// (`OX-111` AC-1/AC-3). Free-form diagnostic strings are prohibited.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum OperatorAuditOutcomeCode {
    Aborted,
    AbortNoop,
    CursorReset,
    Forced,
    Conflict,
    Rejected,
}

impl OperatorAuditOutcomeCode {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Aborted => "aborted",
            Self::AbortNoop => "abort_noop",
            Self::CursorReset => "cursor_reset",
            Self::Forced => "forced",
            Self::Conflict => "conflict",
            Self::Rejected => "rejected",
        }
    }
}

/// Validated idempotency key for [`OperatorAuditRecord`] (`OX-111` AC-3).
///
/// Rejects empty strings, lengths > 128, whitespace/control characters,
/// stderr/diagnostic fragments, and credential/key prefixes.
#[derive(Clone, PartialEq, Eq)]
pub struct OperatorAuditIdempotencyKey(String);

impl OperatorAuditIdempotencyKey {
    pub const MAX_LEN: usize = 128;

    pub fn parse(raw: &str) -> Result<Self, &'static str> {
        if raw.is_empty() || raw.len() > Self::MAX_LEN {
            return Err("idempotency key length must be 1..=128");
        }
        if !raw
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b':' | b'.' | b'_' | b'-'))
        {
            return Err("idempotency key must contain only ASCII [A-Za-z0-9:._-]");
        }
        let lowered = raw.to_ascii_lowercase();
        for forbidden in [
            "ghp_",
            "github_pat_",
            "gho_",
            "vault:",
            "bearer",
            "basic",
            "begin",
            "private",
            "stderr",
            "fatal",
        ] {
            if lowered.contains(forbidden) {
                return Err("idempotency key must not contain credential or diagnostic markers");
            }
        }
        Ok(Self(raw.to_owned()))
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

/// Allowlisted, closed-constructor operator audit DTO (`OX-111` AC-1..AC-3).
///
/// Field allowlist: `actor_name`, `binding_id`, `action`, `idempotency_key`,
/// `outcome_code`. Cannot be constructed from arbitrary internal objects or
/// unvalidated diagnostic strings.
#[derive(Clone, PartialEq, Eq)]
pub struct OperatorAuditRecord {
    actor_name: String,
    binding_id: String,
    action: GithubSyncOperatorAction,
    idempotency_key: OperatorAuditIdempotencyKey,
    outcome_code: OperatorAuditOutcomeCode,
}

impl OperatorAuditRecord {
    pub const ALLOWLISTED_FIELDS: [&'static str; 5] = [
        "actor_name",
        "binding_id",
        "action",
        "idempotency_key",
        "outcome_code",
    ];

    /// Restricted constructor accepting ONLY an already-verified
    /// [`AuthorizedOperator`], a validated [`OperatorAuditIdempotencyKey`],
    /// and a closed [`OperatorAuditOutcomeCode`] (`OX-111` AC-2/AC-3).
    pub fn new(
        actor: &AuthorizedOperator,
        idempotency_key: OperatorAuditIdempotencyKey,
        outcome_code: OperatorAuditOutcomeCode,
    ) -> Self {
        Self {
            actor_name: actor.actor_name.clone(),
            binding_id: actor.binding_id.clone(),
            action: actor.action,
            idempotency_key,
            outcome_code,
        }
    }

    pub fn actor_name(&self) -> &str {
        &self.actor_name
    }

    pub fn binding_id(&self) -> &str {
        &self.binding_id
    }

    pub fn action(&self) -> GithubSyncOperatorAction {
        self.action
    }

    pub fn idempotency_key(&self) -> &str {
        self.idempotency_key.as_str()
    }

    pub fn outcome_code(&self) -> OperatorAuditOutcomeCode {
        self.outcome_code
    }
}

/// Defense-in-depth redaction applied when rendering `OperatorAuditRecord`
/// fields for `Serialize` and `Debug` (`OX-154` AC-1..AC-8).
fn safe_audit_label(raw: &str) -> &str {
    let lowered = raw.to_ascii_lowercase();
    let has_forbidden = raw.is_empty()
        || raw.len() > 128
        || raw
            .bytes()
            .any(|b| b.is_ascii_control() || b == b'\n' || b == b'\r')
        || [
            "ghp_",
            "github_pat_",
            "gho_",
            "begin ",
            "private key",
            "openssh",
            "bearer ",
            "basic ",
            "vault://",
            "stderr",
            "fatal:",
            "remote:",
        ]
        .iter()
        .any(|needle| lowered.contains(needle));
    if has_forbidden { "[REDACTED]" } else { raw }
}

impl Serialize for OperatorAuditRecord {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: serde::Serializer,
    {
        use serde::ser::SerializeStruct;
        let mut state = serializer.serialize_struct("OperatorAuditRecord", 5)?;
        state.serialize_field("actor_name", safe_audit_label(&self.actor_name))?;
        state.serialize_field("binding_id", safe_audit_label(&self.binding_id))?;
        state.serialize_field("action", self.action.as_str())?;
        state.serialize_field(
            "idempotency_key",
            safe_audit_label(self.idempotency_key.as_str()),
        )?;
        state.serialize_field("outcome_code", self.outcome_code.as_str())?;
        state.end()
    }
}

impl std::fmt::Debug for OperatorAuditRecord {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("OperatorAuditRecord")
            .field("actor_name", &safe_audit_label(&self.actor_name))
            .field("binding_id", &safe_audit_label(&self.binding_id))
            .field("action", &self.action.as_str())
            .field(
                "idempotency_key",
                &safe_audit_label(self.idempotency_key.as_str()),
            )
            .field("outcome_code", &self.outcome_code.as_str())
            .finish()
    }
}

/// Fail-closed operator audit recording seam consumed by all mutating operator
/// commands (`OX-46`, `OX-16`, `OX-17`, `OX-18`).
pub trait OperatorAuditSink: Send + Sync {
    fn record(&self, event: &OperatorAuditRecord) -> Result<(), GithubSyncOperatorError>;
}

/// Default production audit sink emitting redacted structured audit events on
/// the `github_sync_operator_audit` tracing target (`OX-46`).
#[derive(Debug, Default, Clone, Copy)]
pub struct TracingOperatorAuditSink;

impl OperatorAuditSink for TracingOperatorAuditSink {
    fn record(&self, event: &OperatorAuditRecord) -> Result<(), GithubSyncOperatorError> {
        let payload =
            serde_json::to_string(event).map_err(|_| GithubSyncOperatorError::AuditUnavailable)?;
        tracing::info!(
            target: "github_sync_operator_audit",
            actor_name = %safe_audit_label(event.actor_name()),
            binding_id = %safe_audit_label(event.binding_id()),
            action = %event.action().as_str(),
            idempotency_key = %safe_audit_label(event.idempotency_key()),
            outcome_code = %event.outcome_code().as_str(),
            audit_json = %payload,
            "github_sync_operator_audit_event"
        );
        Ok(())
    }
}

/// Fail-closed audit gate for mutating operator commands (`OX-46` AC-1/AC-2).
///
/// Records `event` through `sink` BEFORE invoking `mutation`. If audit
/// recording fails, returns `Err(GithubSyncOperatorError::AuditUnavailable)`
/// and NEVER executes `mutation` (leaving persisted cursors untouched).
pub async fn execute_audited_operator_write<F, Fut, T>(
    sink: &dyn OperatorAuditSink,
    event: &OperatorAuditRecord,
    mutation: F,
) -> Result<T, GithubSyncOperatorError>
where
    F: FnOnce() -> Fut,
    Fut: std::future::Future<Output = Result<T, GithubSyncOperatorError>>,
{
    sink.record(event)?;
    mutation().await
}

/// Inactive binding states where operator `abort` is an idempotent no-op
/// (`OX-110` AC-1..AC-3, Q7 AC-4/AC-5).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AbortNoopState {
    Idle,
    Parked,
    Disabled,
}

impl AbortNoopState {
    pub const fn as_binding_state(self) -> GithubSyncBindingState {
        match self {
            Self::Idle => GithubSyncBindingState::Idle,
            Self::Parked => GithubSyncBindingState::Parked,
            Self::Disabled => GithubSyncBindingState::Disabled,
        }
    }
}

/// Pure operator `abort` state-machine classification (`OX-110`).
///
/// Inactive states (`idle`, `parked`, `disabled`) return [`Self::Noop`] with
/// zero side effects (no worker cancel, no cursor write, no receive-pack).
/// Only an enabled, non-parked binding with active `in_flight` returns
/// [`Self::AbortActiveInFlight`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OperatorAbortDecision {
    Noop(AbortNoopState),
    AbortActiveInFlight { generation: i64 },
}

/// Pure classifier for operator `abort` (`OX-110` AC-1..AC-6).
pub fn classify_operator_abort(
    sync_enabled: bool,
    cursor: Option<&github_sync_cursor::Model>,
) -> OperatorAbortDecision {
    if !sync_enabled {
        return OperatorAbortDecision::Noop(AbortNoopState::Disabled);
    }
    match cursor {
        Some(cur) if cur.state == "parked" => OperatorAbortDecision::Noop(AbortNoopState::Parked),
        Some(cur) if cur.in_flight_new_oid.is_some() => {
            OperatorAbortDecision::AbortActiveInFlight {
                generation: cur.generation,
            }
        }
        _ => OperatorAbortDecision::Noop(AbortNoopState::Idle),
    }
}

/// Fixed, allowlisted HTTP 200 response DTO for operator `abort` (`OX-135`, `OX-16`).
///
/// Exposes strictly `binding_id`, frozen Q7 `state`, `aborted`, `noop`, and
/// fixed static `outcome` label — never carries operator tokens, vault secrets,
/// SSH keys, or raw diagnostic stderr.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, ToSchema)]
pub struct GithubSyncAbortResponseDto {
    pub binding_id: String,
    pub state: GithubSyncBindingState,
    pub aborted: bool,
    pub noop: bool,
    pub outcome: String,
}

impl GithubSyncAbortResponseDto {
    pub fn aborted(binding_id: &str) -> Self {
        Self {
            binding_id: safe_audit_label(binding_id).to_owned(),
            state: GithubSyncBindingState::Parked,
            aborted: true,
            noop: false,
            outcome: "aborted".to_owned(),
        }
    }
}

/// Map an `OX-110` inactive abort classification (`idle`, `parked`, `disabled`)
/// to its fixed, idempotent HTTP 200 DTO (`OX-135` AC-1..AC-8).
pub fn project_abort_noop_response(
    binding_id: &str,
    noop_state: AbortNoopState,
) -> (axum::http::StatusCode, GithubSyncAbortResponseDto) {
    let outcome = match noop_state {
        AbortNoopState::Idle => "noop_idle",
        AbortNoopState::Parked => "noop_parked",
        AbortNoopState::Disabled => "noop_disabled",
    };
    (
        axum::http::StatusCode::OK,
        GithubSyncAbortResponseDto {
            binding_id: safe_audit_label(binding_id).to_owned(),
            state: noop_state.as_binding_state(),
            aborted: false,
            noop: true,
            outcome: outcome.to_owned(),
        },
    )
}

/// Pure immutable result value of an `OX-16` operator `abort` execution for
/// `OX-113` event eligibility classification.
///
/// Carries zero emitter, cursor, or outbox handles (`OX-113` AC-6).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AbortCommitResult {
    /// Stateful operator `abort` committed the cursor park CAS at `generation`.
    Committed { generation: i64 },
    /// Idempotent HTTP 200 because the binding was already `idle`.
    IdempotentIdle,
    /// Idempotent HTTP 200 because the binding was already `parked`.
    IdempotentParked,
    /// Idempotent HTTP 200 because the binding was already `disabled`.
    IdempotentDisabled,
    /// Stale `generation` cursor CAS failed (409 conflict).
    StaleGenerationCasFailed,
    /// Transaction / storage error rolled back without committing.
    RolledBack,
}

/// Pure immutable proof of a committed operator `abort` transition eligible for
/// `OX-62` `aborted` event emission (`OX-113` AC-1, AC-6).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CommittedAbortTransition {
    pub generation: i64,
}

/// Pure eligibility classifier for operator `abort` `github_sync.state_changed`
/// events (`OX-113` AC-1..AC-6).
///
/// Maps only `AbortCommitResult::Committed { generation }` to
/// `Some(CommittedAbortTransition { generation })`. Idempotent `parked` /
/// `disabled` / `idle` no-ops, stale-generation CAS failures, and transaction
/// rollbacks all map to `None`. Holds no emitter, cursor, or outbox handles.
pub fn classify_operator_abort_event_eligibility(
    result: &AbortCommitResult,
) -> Option<CommittedAbortTransition> {
    match *result {
        AbortCommitResult::Committed { generation } => {
            Some(CommittedAbortTransition { generation })
        }
        AbortCommitResult::IdempotentIdle
        | AbortCommitResult::IdempotentParked
        | AbortCommitResult::IdempotentDisabled
        | AbortCommitResult::StaleGenerationCasFailed
        | AbortCommitResult::RolledBack => None,
    }
}

/// Best-effort post-commit `aborted` event admission for an operator `abort`
/// transition certified by `OX-113` [`CommittedAbortTransition`] (`OX-62` AC-1..AC-4).
///
/// Reuses `OX-138` (`project_safe_sync_event_fields`), `OX-88`
/// (`build_github_sync_aborted_payload`), `OX-60` (`github_sync_event_id`),
/// `OX-140` diagnostic projection, and `OX-89` bounded admission. Any drop
/// disposition is observational only and never alters the HTTP response or cursor.
pub fn emit_committed_operator_abort_event(
    emitter: &StorageEventEmitter,
    cursor: &github_sync_cursor::Model,
    committed: CommittedAbortTransition,
) -> Option<AdmissionDisposition> {
    let installation_id = emitter.installation_id().unwrap_or("");
    let occurred_at = cursor.updated_at.timestamp().max(0) as u64;
    let old_oid = cursor
        .in_flight_remote_old
        .as_deref()
        .filter(|oid| !oid.is_empty() && !is_all_zero_oid(oid))
        .or(cursor.last_pushed.as_deref());
    let new_oid = cursor
        .in_flight_new_oid
        .as_deref()
        .filter(|oid| !oid.is_empty() && !is_all_zero_oid(oid));
    let snapshot = SyncTransitionSnapshot {
        binding_id: &cursor.binding_id,
        path: Some(&cursor.path),
        outbox_row_id: cursor.in_flight_outbox_row_id,
        reason: Some("operator_abort"),
        old_oid,
        new_oid,
        observed_remote_oid: None,
    };
    let fields = match project_safe_sync_event_fields(&snapshot) {
        Ok(fields) => fields,
        Err(_) => {
            emitter.record_invalid_event(EventType::GithubSyncStateChanged);
            return None;
        }
    };
    let payload = build_github_sync_aborted_payload(
        installation_id,
        committed.generation,
        occurred_at,
        &fields,
    );
    let diag = project_github_sync_event_diagnostic(&payload);
    log_github_sync_event_diagnostic(emitter.installation_id(), &diag);
    Some(emitter.try_emit_github_sync(payload))
}

/// Orchestrate operator `abort` across `OX-37` auth, `OX-110`/`OX-135`
/// inactive no-op 200, `OX-46` fail-closed named audit, `OX-136` generation CAS
/// park (preserving `in_flight_*`), `OX-26` active worker cancellation, and
/// `OX-113`/`OX-62` best-effort post-commit `aborted` event emission
/// (`OX-16` AC-1..AC-8, `OX-62` AC-1..AC-4).
pub async fn execute_operator_abort<F>(
    storage: &Storage,
    headers: &HeaderMap,
    binding_id: &str,
    cancel_worker: F,
    audit_sink: &dyn OperatorAuditSink,
) -> Result<(axum::http::StatusCode, GithubSyncAbortResponseDto), GithubSyncOperatorError>
where
    F: FnOnce(&str),
{
    let config = storage.config();
    let actor = authorize_operator_request(
        &config.github_sync,
        headers,
        binding_id,
        GithubSyncOperatorAction::Abort,
    )?;

    if !config
        .github_sync
        .bindings
        .iter()
        .any(|b| b.id == binding_id)
    {
        return Err(GithubSyncOperatorError::UnknownBinding);
    }

    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let cursor = cursor_storage
        .get_cursor(binding_id)
        .await
        .map_err(|_| GithubSyncOperatorError::Internal)?;

    match classify_operator_abort(config.github_sync.enabled, cursor.as_ref()) {
        OperatorAbortDecision::Noop(noop_state) => {
            let commit_result = match noop_state {
                AbortNoopState::Idle => AbortCommitResult::IdempotentIdle,
                AbortNoopState::Parked => AbortCommitResult::IdempotentParked,
                AbortNoopState::Disabled => AbortCommitResult::IdempotentDisabled,
            };
            // OX-62 AC-2: OX-113 returns None for idempotent no-op states -> never call OX-89 admission.
            debug_assert!(classify_operator_abort_event_eligibility(&commit_result).is_none());
            Ok(project_abort_noop_response(binding_id, noop_state))
        }
        OperatorAbortDecision::AbortActiveInFlight { generation } => {
            let key =
                OperatorAuditIdempotencyKey::parse(&format!("abort:{binding_id}:gen-{generation}"))
                    .map_err(|_| GithubSyncOperatorError::Internal)?;
            let audit_record =
                OperatorAuditRecord::new(&actor, key, OperatorAuditOutcomeCode::Aborted);

            execute_audited_operator_write(audit_sink, &audit_record, || async {
                match cursor_storage
                    .operator_abort_in_flight_cas(binding_id, generation)
                    .await
                {
                    Ok(parked_cursor) => {
                        cancel_worker(binding_id);
                        let commit_result = AbortCommitResult::Committed {
                            generation: parked_cursor.generation,
                        };
                        if let Some(committed) =
                            classify_operator_abort_event_eligibility(&commit_result)
                        {
                            let _disposition = emit_committed_operator_abort_event(
                                &storage.storage_event_emitter,
                                &parked_cursor,
                                committed,
                            );
                        }
                        Ok((
                            axum::http::StatusCode::OK,
                            GithubSyncAbortResponseDto::aborted(binding_id),
                        ))
                    }
                    Err(CursorStorageError::PreconditionMismatch { .. }) => {
                        debug_assert!(
                            classify_operator_abort_event_eligibility(
                                &AbortCommitResult::StaleGenerationCasFailed
                            )
                            .is_none()
                        );
                        Err(GithubSyncOperatorError::Conflict(
                            GithubSyncOperatorConflictKind::CursorCasConflict,
                        ))
                    }
                    Err(_) => {
                        debug_assert!(
                            classify_operator_abort_event_eligibility(
                                &AbortCommitResult::RolledBack
                            )
                            .is_none()
                        );
                        Err(GithubSyncOperatorError::Internal)
                    }
                }
            })
            .await
        }
    }
}

/// Operator `abort` HTTP endpoint (`OX-16` AC-1..AC-8).
#[utoipa::path(
    post,
    path = "/github-sync/bindings/{id}/abort",
    params(
        ("id" = String, Path, description = "Configured github_sync binding ID")
    ),
    responses(
        (status = 200, description = "Aborted active in-flight push or idempotent no-op", body = GithubSyncAbortResponseDto),
        (status = 401, description = "Missing or unknown operator token", body = GithubSyncOperatorErrorDto),
        (status = 403, description = "Operator token lacks binding or abort scope", body = GithubSyncOperatorErrorDto),
        (status = 404, description = "Unknown binding ID", body = GithubSyncOperatorErrorDto),
        (status = 409, description = "Cursor generation changed concurrently during abort CAS", body = GithubSyncOperatorErrorDto),
        (status = 500, description = "Audit write failed (fail-closed) or internal error", body = GithubSyncOperatorErrorDto),
    ),
    tag = crate::api::api_doc::GITHUB_SYNC_TAG
)]
pub async fn post_binding_abort(
    State(state): State<MonoApiServiceState>,
    Path(binding_id): Path<String>,
    headers: HeaderMap,
) -> Result<(axum::http::StatusCode, Json<GithubSyncAbortResponseDto>), GithubSyncOperatorError> {
    let (status, dto) = execute_operator_abort(
        &state.storage,
        &headers,
        &binding_id,
        |id| {
            let _ = crate::ceres::github_sync::worker::cancel_active_binding(id);
        },
        &TracingOperatorAuditSink,
    )
    .await?;
    Ok((status, Json(dto)))
}

/// Explicit two-tip precondition payload required by both `cursor-reset`
/// (`OX-17`) and `force` (`OX-18`) operator write commands (`OX-45` AC-1).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, ToSchema)]
pub struct OperatorExpectedTipsRequest {
    /// Operator-confirmed remote `refs/heads/main` 40-hex SHA-1 OID.
    pub expected_remote_tip: String,
    /// Operator-confirmed local monorepo `main` 40-hex SHA-1 OID.
    pub expected_local_oid: String,
    /// Optional expected cursor generation; when supplied, mismatches fail closed with 409.
    #[serde(default)]
    pub expected_generation: Option<i64>,
}

/// Sealed, immutable preflight result produced by [`preflight_operator_expected_tips`]
/// and required as input by `OX-78` live tip revalidation (`OX-45` AC-1/AC-2).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ValidatedExpectedTipsPreflight {
    binding_id: String,
    path: String,
    remote: String,
    expected_remote_tip: String,
    expected_local_oid: String,
    observed_generation: i64,
    park_reason: Option<String>,
}

impl ValidatedExpectedTipsPreflight {
    pub fn binding_id(&self) -> &str {
        &self.binding_id
    }

    pub fn path(&self) -> &str {
        &self.path
    }

    pub fn remote(&self) -> &str {
        &self.remote
    }

    pub fn expected_remote_tip(&self) -> &str {
        &self.expected_remote_tip
    }

    pub fn expected_local_oid(&self) -> &str {
        &self.expected_local_oid
    }

    pub fn observed_generation(&self) -> i64 {
        self.observed_generation
    }

    pub fn park_reason(&self) -> Option<&str> {
        self.park_reason.as_deref()
    }
}

fn is_canonical_sha1_hex(raw: &str) -> bool {
    raw.len() == 40 && raw.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// Fail-closed request shape, `parked` state, and `generation` preflight shared
/// by `cursor-reset` and `force` (`OX-45` AC-1/AC-2).
///
/// Never mutates the cursor row and never rewrites a request into `force`.
pub async fn preflight_operator_expected_tips(
    storage: &Storage,
    binding_id: &str,
    req: &OperatorExpectedTipsRequest,
) -> Result<ValidatedExpectedTipsPreflight, GithubSyncOperatorError> {
    if !is_canonical_sha1_hex(&req.expected_remote_tip)
        || !is_canonical_sha1_hex(&req.expected_local_oid)
    {
        return Err(GithubSyncOperatorError::Conflict(
            GithubSyncOperatorConflictKind::PreconditionMismatch,
        ));
    }

    let config = storage.config();
    let binding = config
        .github_sync
        .bindings
        .iter()
        .find(|b| b.id == binding_id)
        .ok_or(GithubSyncOperatorError::UnknownBinding)?;

    if !config.github_sync.enabled {
        return Err(GithubSyncOperatorError::Conflict(
            GithubSyncOperatorConflictKind::StateNotAllowed,
        ));
    }

    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let cursor = cursor_storage
        .get_cursor(binding_id)
        .await
        .map_err(|_| GithubSyncOperatorError::Internal)?
        .ok_or(GithubSyncOperatorError::Conflict(
            GithubSyncOperatorConflictKind::StateNotAllowed,
        ))?;

    if cursor.state != "parked" {
        return Err(GithubSyncOperatorError::Conflict(
            GithubSyncOperatorConflictKind::StateNotAllowed,
        ));
    }
    if let Some(expected_gen) = req.expected_generation
        && cursor.generation != expected_gen
    {
        return Err(GithubSyncOperatorError::Conflict(
            GithubSyncOperatorConflictKind::CursorCasConflict,
        ));
    }

    Ok(ValidatedExpectedTipsPreflight {
        binding_id: binding_id.to_owned(),
        path: binding.path.clone(),
        remote: binding.remote.clone(),
        expected_remote_tip: req.expected_remote_tip.clone(),
        expected_local_oid: req.expected_local_oid.clone(),
        observed_generation: cursor.generation,
        park_reason: cursor.park_reason,
    })
}

/// Re-check after request preflight that the binding is still `parked` at the
/// same `observed_generation` (`OX-45` AC-2). Returns HTTP 409 without mutating
/// cursor state if `generation` changed mid-request.
pub async fn verify_preflight_generation_unchanged(
    cursor_storage: &GithubSyncCursorStorage,
    preflight: &ValidatedExpectedTipsPreflight,
) -> Result<(), GithubSyncOperatorError> {
    match cursor_storage
        .verify_parked_generation(&preflight.binding_id, preflight.observed_generation)
        .await
    {
        Ok(_) => Ok(()),
        Err(CursorStorageError::PreconditionMismatch { .. }) => Err(
            GithubSyncOperatorError::Conflict(GithubSyncOperatorConflictKind::CursorCasConflict),
        ),
        Err(_) => Err(GithubSyncOperatorError::Internal),
    }
}

/// Sealed, immutable proof that BOTH live remote SSH `refs/heads/main` and
/// fresh local native `main` OID matched the operator's `expected_*` values and
/// `generation` remained unchanged (`OX-78` AC-1..AC-4).
///
/// Consumed exclusively by `OX-137`/`OX-17` (`cursor-reset`) and `OX-79`/`OX-18`
/// (`force`). Cannot be constructed outside [`revalidate_operator_expected_tips`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RevalidatedOperatorTips {
    preflight: ValidatedExpectedTipsPreflight,
    fresh_remote_tip: String,
    fresh_local_main_oid: String,
}

impl RevalidatedOperatorTips {
    pub fn binding_id(&self) -> &str {
        self.preflight.binding_id()
    }

    pub fn path(&self) -> &str {
        self.preflight.path()
    }

    pub fn remote(&self) -> &str {
        self.preflight.remote()
    }

    pub fn observed_generation(&self) -> i64 {
        self.preflight.observed_generation()
    }

    pub fn park_reason(&self) -> Option<&str> {
        self.preflight.park_reason()
    }

    pub fn remote_tip(&self) -> &str {
        &self.fresh_remote_tip
    }

    pub fn local_oid(&self) -> &str {
        &self.fresh_local_main_oid
    }

    pub fn tips_equal(&self) -> bool {
        self.fresh_remote_tip == self.fresh_local_main_oid
    }
}

/// Live two-tip revalidation executed after `OX-45` preflight (`OX-78` AC-1..AC-4).
///
/// - AC-1: Always runs a fresh SSH `git-receive-pack` advertisement for the
///   binding remote; NEVER reuses cached `status` observations.
/// - AC-2: Always re-reads the binding's native local `main` ref from storage;
///   NEVER reuses old request/cached local tips.
/// - AC-3/AC-4: Any mismatch on remote or local tip fails closed with HTTP 409
///   (`precondition_mismatch`) and performs ZERO cursor writes.
pub async fn revalidate_operator_expected_tips(
    storage: &Storage,
    preflight: ValidatedExpectedTipsPreflight,
) -> Result<RevalidatedOperatorTips, GithubSyncOperatorError> {
    let config = storage.config();

    // AC-1: live SSH advertise (never cached status observation).
    let mut session = ssh::connect(&config.github_sync)
        .await
        .map_err(|_| GithubSyncOperatorError::Internal)?;
    let adv = send_pack::advertise(&mut session, preflight.remote())
        .await
        .map_err(|_| GithubSyncOperatorError::Internal)?;
    let fresh_remote_tip = if adv.main_tip.is_empty() {
        ZERO_OID.to_owned()
    } else {
        adv.main_tip
    };

    // AC-3: remote tip mismatch -> 409, zero cursor write.
    if fresh_remote_tip != preflight.expected_remote_tip() {
        return Err(GithubSyncOperatorError::Conflict(
            GithubSyncOperatorConflictKind::PreconditionMismatch,
        ));
    }

    // AC-2: fresh read of native local `main` OID (never stale request value).
    let mono = storage.mono_storage();
    let fresh_local_main_oid = mono
        .get_main_ref(preflight.path())
        .await
        .map_err(|_| GithubSyncOperatorError::Internal)?
        .map(|r| r.ref_commit_hash)
        .ok_or(GithubSyncOperatorError::Conflict(
            GithubSyncOperatorConflictKind::PreconditionMismatch,
        ))?;

    // AC-4: local tip mismatch -> 409, zero cursor write.
    if fresh_local_main_oid != preflight.expected_local_oid() {
        return Err(GithubSyncOperatorError::Conflict(
            GithubSyncOperatorConflictKind::PreconditionMismatch,
        ));
    }

    // Re-check generation after SSH + DB reads before handing out sealed proof.
    let cursor_storage = GithubSyncCursorStorage::new(mono.base.clone());
    verify_preflight_generation_unchanged(&cursor_storage, &preflight).await?;

    Ok(RevalidatedOperatorTips {
        preflight,
        fresh_remote_tip,
        fresh_local_main_oid,
    })
}

/// Fixed, redacted HTTP 200 response DTO for `POST .../cursor-reset` (`OX-17`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, ToSchema)]
pub struct GithubSyncCursorResetResponseDto {
    pub binding_id: String,
    pub state: GithubSyncBindingState,
    pub last_pushed: String,
    pub generation: i64,
    pub outcome: String,
}

/// Orchestrate operator `cursor-reset` across `OX-37` auth, `OX-45` preflight,
/// `OX-78` live two-tip revalidation, `OX-46` fail-closed named audit, and
/// `OX-137` no-push cursor CAS (`OX-17` AC-1..AC-8).
pub async fn execute_operator_cursor_reset_with_revalidator<F, Fut>(
    storage: &Storage,
    headers: &HeaderMap,
    binding_id: &str,
    req: &OperatorExpectedTipsRequest,
    revalidate: F,
    audit_sink: &dyn OperatorAuditSink,
) -> Result<(axum::http::StatusCode, GithubSyncCursorResetResponseDto), GithubSyncOperatorError>
where
    F: FnOnce(ValidatedExpectedTipsPreflight) -> Fut,
    Fut: std::future::Future<Output = Result<RevalidatedOperatorTips, GithubSyncOperatorError>>,
{
    let config = storage.config();
    // AC-2: OX-37 authorization specifically requiring `cursor_reset` scope on this binding.
    let actor = authorize_operator_request(
        &config.github_sync,
        headers,
        binding_id,
        GithubSyncOperatorAction::CursorReset,
    )?;

    // AC-3: OX-45 shape, parked-state, and generation preflight (never writes cursor).
    let preflight = preflight_operator_expected_tips(storage, binding_id, req).await?;

    // AC-4: OX-78 live two-tip revalidation (fresh SSH advertise + fresh local `main`).
    let revalidated = revalidate(preflight).await?;

    // cursor-reset requires equal, non-zero remote & local tips (no receive-pack push).
    if !revalidated.tips_equal() || revalidated.remote_tip() == ZERO_OID {
        return Err(GithubSyncOperatorError::Conflict(
            GithubSyncOperatorConflictKind::PreconditionMismatch,
        ));
    }

    // AC-5: OX-46 fail-closed named audit BEFORE calling OX-137 cursor CAS.
    let oid_prefix = &revalidated.local_oid()[..12.min(revalidated.local_oid().len())];
    let key = OperatorAuditIdempotencyKey::parse(&format!(
        "cursor_reset:{binding_id}:gen-{}:{oid_prefix}",
        revalidated.observed_generation()
    ))
    .map_err(|_| GithubSyncOperatorError::Internal)?;
    let audit_record = OperatorAuditRecord::new(&actor, key, OperatorAuditOutcomeCode::CursorReset);

    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    execute_audited_operator_write(audit_sink, &audit_record, || async {
        // AC-6 & AC-7: zero receive-pack; invoke OX-137 single-SQL CAS.
        match cursor_storage
            .operator_cursor_reset_cas(
                revalidated.binding_id(),
                revalidated.observed_generation(),
                revalidated.remote_tip(),
                revalidated.local_oid(),
            )
            .await
        {
            Ok(updated) => Ok((
                axum::http::StatusCode::OK,
                GithubSyncCursorResetResponseDto {
                    binding_id: safe_audit_label(binding_id).to_owned(),
                    state: GithubSyncBindingState::Idle,
                    last_pushed: updated
                        .last_pushed
                        .unwrap_or_else(|| revalidated.local_oid().to_owned()),
                    generation: updated.generation,
                    outcome: "cursor_reset".to_owned(),
                },
            )),
            // AC-8: CAS contention failure maps cleanly to HTTP 409.
            Err(CursorStorageError::PreconditionMismatch { .. }) => {
                Err(GithubSyncOperatorError::Conflict(
                    GithubSyncOperatorConflictKind::CursorCasConflict,
                ))
            }
            Err(_) => Err(GithubSyncOperatorError::Internal),
        }
    })
    .await
}

/// Production orchestration wrapper for `cursor-reset` using live `OX-78`
/// revalidation (`OX-17` AC-1..AC-8).
pub async fn execute_operator_cursor_reset(
    storage: &Storage,
    headers: &HeaderMap,
    binding_id: &str,
    req: &OperatorExpectedTipsRequest,
    audit_sink: &dyn OperatorAuditSink,
) -> Result<(axum::http::StatusCode, GithubSyncCursorResetResponseDto), GithubSyncOperatorError> {
    execute_operator_cursor_reset_with_revalidator(
        storage,
        headers,
        binding_id,
        req,
        |pre| revalidate_operator_expected_tips(storage, pre),
        audit_sink,
    )
    .await
}

/// Operator `cursor-reset` HTTP endpoint (`OX-17` AC-1..AC-8).
#[utoipa::path(
    post,
    path = "/github-sync/bindings/{id}/cursor-reset",
    params(
        ("id" = String, Path, description = "Configured github_sync binding ID")
    ),
    request_body = OperatorExpectedTipsRequest,
    responses(
        (status = 200, description = "Cursor reset to matching local/remote tip and binding unparked without receive-pack", body = GithubSyncCursorResetResponseDto),
        (status = 401, description = "Missing or unknown operator token", body = GithubSyncOperatorErrorDto),
        (status = 403, description = "Operator token lacks binding or cursor_reset scope", body = GithubSyncOperatorErrorDto),
        (status = 404, description = "Unknown binding ID", body = GithubSyncOperatorErrorDto),
        (status = 409, description = "Precondition mismatch, binding not parked, or concurrent cursor CAS conflict", body = GithubSyncOperatorErrorDto),
        (status = 500, description = "Audit write failed (fail-closed) or internal error", body = GithubSyncOperatorErrorDto),
    ),
    tag = crate::api::api_doc::GITHUB_SYNC_TAG
)]
pub async fn post_binding_cursor_reset(
    State(state): State<MonoApiServiceState>,
    Path(binding_id): Path<String>,
    headers: HeaderMap,
    body: Result<Json<OperatorExpectedTipsRequest>, axum::extract::rejection::JsonRejection>,
) -> Result<
    (
        axum::http::StatusCode,
        Json<GithubSyncCursorResetResponseDto>,
    ),
    GithubSyncOperatorError,
> {
    let Json(req) = match body {
        Ok(json) => json,
        Err(_) => {
            // Preserve fail-closed 401/403 before reporting body precondition failure.
            authorize_operator_request(
                &state.storage.config().github_sync,
                &headers,
                &binding_id,
                GithubSyncOperatorAction::CursorReset,
            )?;
            return Err(GithubSyncOperatorError::Conflict(
                GithubSyncOperatorConflictKind::PreconditionMismatch,
            ));
        }
    };
    let (status, dto) = execute_operator_cursor_reset(
        &state.storage,
        &headers,
        &binding_id,
        &req,
        &TracingOperatorAuditSink,
    )
    .await?;
    Ok((status, Json(dto)))
}

/// Pure immutable route outcome for operator `force` / `cursor-reset` commands
/// used by `OX-114` event eligibility classification.
///
/// Consumes `OX-106`'s already-classified [`ForceReportOutcome`] directly
/// without re-parsing `ng`, unpack, or timeout wire output, and carries zero
/// emitter, cursor, or outbox handles.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum OperatorForceOrResetOutcome {
    /// `OX-106` classified [`ForceReportOutcome::Success`] AND `OX-102` cursor
    /// CAS committed at `generation`.
    ForceCommitted {
        report: ForceReportOutcome,
        generation: i64,
    },
    /// `OX-106` classified a force failure (`ForceReportOutcome::Failure(_)`).
    ForceReportFailed(ForceReportOutcome),
    /// Stale `generation` cursor CAS failed (409 `cursor_cas_conflict`).
    StaleGenerationCasFailed,
    /// Stale expected tips precondition failed (409 `precondition_mismatch`).
    ExpectedTipsConflict409,
    /// Caller lacked explicit `force` scope (403 `forbidden`).
    MissingForceScope403,
    /// `cursor-reset` succeeded (200) — explicitly a non-event transition (`OX-104`).
    CursorResetSucceeded { generation: i64 },
}

/// Pure immutable proof of a committed operator `force` push transition
/// eligible for `OX-90` `pushed` event emission (`OX-114` AC-6).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CommittedOperatorPushTransition {
    pub generation: i64,
}

/// Pure route-outcome eligibility classifier for operator `force` / `cursor-reset`
/// `github_sync.state_changed` events (`OX-114` AC-1..AC-6).
///
/// Maps ONLY `ForceCommitted { report: ForceReportOutcome::Success, generation }`
/// to `Some(CommittedOperatorPushTransition { generation })`. Every other
/// outcome — stale generation CAS failure, stale expected tips 409, missing
/// force scope 403, `cursor-reset` 200, and any `OX-106` failure classification —
/// maps to `None`. Never calls an emitter or re-parses receive-pack wire output.
pub fn classify_operator_force_or_reset_event_eligibility(
    outcome: &OperatorForceOrResetOutcome,
) -> Option<CommittedOperatorPushTransition> {
    match outcome {
        OperatorForceOrResetOutcome::ForceCommitted {
            report: ForceReportOutcome::Success,
            generation,
        } => Some(CommittedOperatorPushTransition {
            generation: *generation,
        }),
        OperatorForceOrResetOutcome::ForceCommitted {
            report: ForceReportOutcome::Failure { .. },
            ..
        }
        | OperatorForceOrResetOutcome::ForceReportFailed(_)
        | OperatorForceOrResetOutcome::StaleGenerationCasFailed
        | OperatorForceOrResetOutcome::ExpectedTipsConflict409
        | OperatorForceOrResetOutcome::MissingForceScope403
        | OperatorForceOrResetOutcome::CursorResetSucceeded { .. } => None,
    }
}

/// Best-effort post-commit `pushed` event admission for an operator `force`
/// push transition certified by `OX-114` [`CommittedOperatorPushTransition`]
/// (`OX-90` AC-1..AC-3).
///
/// Sole owner of `pushed` events for operator `force` (ordinary worker never
/// duplicates it). Reuses `OX-138` safe fields, `OX-88`/`OX-60` deterministic
/// `event_id`, `OX-140` redacted diagnostic log, and `OX-89` bounded admission.
/// Any drop disposition is observational only and never alters HTTP 200 or cursor.
pub fn emit_committed_operator_force_event(
    emitter: &StorageEventEmitter,
    cursor: &github_sync_cursor::Model,
    old_oid: Option<&str>,
    new_oid: &str,
    committed: CommittedOperatorPushTransition,
) -> Option<AdmissionDisposition> {
    let installation_id = emitter.installation_id().unwrap_or("");
    let occurred_at = cursor.updated_at.timestamp().max(0) as u64;
    let snapshot = SyncTransitionSnapshot {
        binding_id: &cursor.binding_id,
        path: Some(&cursor.path),
        outbox_row_id: None,
        reason: Some("operator_force"),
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
    let payload = build_github_sync_pushed_payload(
        installation_id,
        committed.generation,
        occurred_at,
        &fields,
    );
    let diag = project_github_sync_event_diagnostic(&payload);
    log_github_sync_event_diagnostic(emitter.installation_id(), &diag);
    Some(emitter.try_emit_github_sync(payload))
}

/// Fixed, redacted HTTP 200 response DTO for `POST .../force` (`OX-18`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, ToSchema)]
pub struct GithubSyncForceResponseDto {
    pub binding_id: String,
    pub state: GithubSyncBindingState,
    pub last_pushed: String,
    pub generation: i64,
    pub outcome: String,
}

/// Orchestrate operator `force` across `OX-37` (`force` scope), `OX-45`
/// preflight, `OX-78` live two-tip revalidation, `OX-79` third-OID
/// [`ValidatedForce`] gate, `OX-46` fail-closed named audit, and `OX-79` force
/// execution (`OX-18` AC-1..AC-3).
pub async fn execute_operator_force_with_hooks<FR, FutR, FE, FutE>(
    storage: &Storage,
    headers: &HeaderMap,
    binding_id: &str,
    req: &OperatorExpectedTipsRequest,
    revalidate: FR,
    execute_force: FE,
    audit_sink: &dyn OperatorAuditSink,
) -> Result<(axum::http::StatusCode, GithubSyncForceResponseDto), GithubSyncOperatorError>
where
    FR: FnOnce(ValidatedExpectedTipsPreflight) -> FutR,
    FutR: std::future::Future<Output = Result<RevalidatedOperatorTips, GithubSyncOperatorError>>,
    FE: FnOnce(ValidatedForce) -> FutE,
    FutE: std::future::Future<Output = Result<ForceExecutionResult, crate::MegaError>>,
{
    let config = storage.config();
    // AC-1: only a named token with explicit `force` scope on this binding passes;
    // `cursor_reset` scope does NOT grant `force`.
    let actor = authorize_operator_request(
        &config.github_sync,
        headers,
        binding_id,
        GithubSyncOperatorAction::Force,
    )?;

    // AC-2: OX-45 preflight (shape, parked, generation) + OX-78 live two-tip revalidation.
    let preflight = preflight_operator_expected_tips(storage, binding_id, req).await?;
    let revalidated = revalidate(preflight).await?;

    // Verify binding is still parked at the same generation and read persisted `last_pushed`
    // to enforce third-OID `ValidatedForce` construction (rejects `remote == local` and
    // `remote == last_pushed` with 409 without auditing or calling OX-79).
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let persisted = cursor_storage
        .verify_parked_generation(revalidated.binding_id(), revalidated.observed_generation())
        .await
        .map_err(|err| match err {
            CursorStorageError::PreconditionMismatch { .. } => {
                GithubSyncOperatorError::Conflict(GithubSyncOperatorConflictKind::CursorCasConflict)
            }
            _ => GithubSyncOperatorError::Internal,
        })?;
    let validated =
        ValidatedForce::from_revalidated(&revalidated, persisted.last_pushed.as_deref())?;

    // AC-3: OX-46 fail-closed named audit BEFORE invoking OX-79 send primitive;
    // audit failure returns 500 `audit_unavailable` and NEVER sends receive-pack.
    let remote_prefix =
        &validated.expected_remote_tip()[..12.min(validated.expected_remote_tip().len())];
    let local_prefix =
        &validated.expected_local_oid()[..12.min(validated.expected_local_oid().len())];
    let key = OperatorAuditIdempotencyKey::parse(&format!(
        "force:{binding_id}:gen-{}:{remote_prefix}:{local_prefix}",
        validated.observed_generation()
    ))
    .map_err(|_| GithubSyncOperatorError::Internal)?;
    let audit_record = OperatorAuditRecord::new(&actor, key, OperatorAuditOutcomeCode::Forced);

    let previous_last_pushed = persisted.last_pushed.clone();
    execute_audited_operator_write(audit_sink, &audit_record, || async {
        let local_oid_fallback = validated.expected_local_oid().to_owned();
        let exec_res = execute_force(validated)
            .await
            .map_err(|_| GithubSyncOperatorError::Internal)?;
        match exec_res.convergence {
            ForceConvergenceOutcome::Converged { cursor } => {
                let last_pushed = cursor
                    .last_pushed
                    .clone()
                    .unwrap_or_else(|| local_oid_fallback.clone());
                let route_outcome = OperatorForceOrResetOutcome::ForceCommitted {
                    report: exec_res.report_outcome.clone(),
                    generation: cursor.generation,
                };
                if let Some(committed) =
                    classify_operator_force_or_reset_event_eligibility(&route_outcome)
                {
                    let _disposition = emit_committed_operator_force_event(
                        &storage.storage_event_emitter,
                        &cursor,
                        previous_last_pushed.as_deref(),
                        &last_pushed,
                        committed,
                    );
                }
                Ok((
                    axum::http::StatusCode::OK,
                    GithubSyncForceResponseDto {
                        binding_id: safe_audit_label(binding_id).to_owned(),
                        state: GithubSyncBindingState::Idle,
                        last_pushed,
                        generation: cursor.generation,
                        outcome: "forced".to_owned(),
                    },
                ))
            }
            ForceConvergenceOutcome::CasConflict { .. } => {
                debug_assert!(
                    classify_operator_force_or_reset_event_eligibility(
                        &OperatorForceOrResetOutcome::StaleGenerationCasFailed
                    )
                    .is_none()
                );
                Err(GithubSyncOperatorError::Conflict(
                    GithubSyncOperatorConflictKind::CursorCasConflict,
                ))
            }
            ForceConvergenceOutcome::PreservedParked { failure_kind } => {
                debug_assert!(
                    classify_operator_force_or_reset_event_eligibility(
                        &OperatorForceOrResetOutcome::ForceReportFailed(
                            exec_res.report_outcome.clone()
                        )
                    )
                    .is_none()
                );
                match failure_kind {
                    ForceReportFailureKind::RefNg => Err(GithubSyncOperatorError::Conflict(
                        GithubSyncOperatorConflictKind::PreconditionMismatch,
                    )),
                    _ => Err(GithubSyncOperatorError::Internal),
                }
            }
        }
    })
    .await
}

/// Production orchestration wrapper for `POST .../force` invoking `OX-78` live
/// revalidation and `OX-79` [`GithubSyncWorker::execute_force_push`] (`OX-18`).
pub async fn execute_operator_force(
    storage: &Storage,
    git_object_cache: std::sync::Arc<GitObjectCache>,
    headers: &HeaderMap,
    binding_id: &str,
    req: &OperatorExpectedTipsRequest,
    audit_sink: &dyn OperatorAuditSink,
) -> Result<(axum::http::StatusCode, GithubSyncForceResponseDto), GithubSyncOperatorError> {
    let sync_cfg = storage.config().github_sync.clone();
    let worker = GithubSyncWorker::new(storage.clone(), git_object_cache, sync_cfg);
    execute_operator_force_with_hooks(
        storage,
        headers,
        binding_id,
        req,
        |pre| revalidate_operator_expected_tips(storage, pre),
        move |validated| async move { worker.execute_force_push(&validated).await },
        audit_sink,
    )
    .await
}

/// Operator explicit history-rewriting `force` HTTP endpoint (`OX-18` AC-1..AC-3).
#[utoipa::path(
    post,
    path = "/github-sync/bindings/{id}/force",
    params(
        ("id" = String, Path, description = "Configured github_sync binding ID")
    ),
    request_body = OperatorExpectedTipsRequest,
    responses(
        (status = 200, description = "Explicit force push succeeded (unpack ok + ok refs/heads/main + exit 0) and cursor converged to idle", body = GithubSyncForceResponseDto),
        (status = 401, description = "Missing or unknown operator token", body = GithubSyncOperatorErrorDto),
        (status = 403, description = "Operator token lacks binding or force scope (cursor_reset does not grant force)", body = GithubSyncOperatorErrorDto),
        (status = 404, description = "Unknown binding ID", body = GithubSyncOperatorErrorDto),
        (status = 409, description = "Precondition mismatch (not third OID / tip drift / remote ng), binding not parked, or cursor CAS conflict", body = GithubSyncOperatorErrorDto),
        (status = 500, description = "Audit write failed (fail-closed) or remote/transport failure while preserving parked cursor", body = GithubSyncOperatorErrorDto),
    ),
    tag = crate::api::api_doc::GITHUB_SYNC_TAG
)]
pub async fn post_binding_force(
    State(state): State<MonoApiServiceState>,
    Path(binding_id): Path<String>,
    headers: HeaderMap,
    body: Result<Json<OperatorExpectedTipsRequest>, axum::extract::rejection::JsonRejection>,
) -> Result<(axum::http::StatusCode, Json<GithubSyncForceResponseDto>), GithubSyncOperatorError> {
    let Json(req) = match body {
        Ok(json) => json,
        Err(_) => {
            authorize_operator_request(
                &state.storage.config().github_sync,
                &headers,
                &binding_id,
                GithubSyncOperatorAction::Force,
            )?;
            return Err(GithubSyncOperatorError::Conflict(
                GithubSyncOperatorConflictKind::PreconditionMismatch,
            ));
        }
    };
    let (status, dto) = execute_operator_force(
        &state.storage,
        std::sync::Arc::clone(&state.git_object_cache),
        &headers,
        &binding_id,
        &req,
        &TracingOperatorAuditSink,
    )
    .await?;
    Ok((status, Json(dto)))
}

/// Mount `[github_sync]` operator HTTP routes under `/api/v1` (`OX-15`, `OX-16`, `OX-17`, `OX-18`).
pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new()
        .routes(routes!(get_binding_status))
        .routes(routes!(post_binding_abort))
        .routes(routes!(post_binding_cursor_reset))
        .routes(routes!(post_binding_force))
}

#[cfg(test)]
mod tests {
    use axum::http::{HeaderMap, HeaderValue, StatusCode, header::AUTHORIZATION};

    use super::resolve_operator_token_identity;
    use crate::{
        api::api_write_auth::authorize_trunk_api_write,
        config::{
            GitConfig, GithubSyncBinding, GithubSyncConfig, GithubSyncOperatorAction,
            GithubSyncOperatorToken, PushAuth, PushTokenConfig,
        },
        contract::git_protocol::lookup_push_token,
    };

    fn bearer_headers(token: &str) -> HeaderMap {
        let mut h = HeaderMap::new();
        h.insert(
            AUTHORIZATION,
            HeaderValue::from_str(&format!("Bearer {token}")).expect("header value"),
        );
        h
    }

    /// `OX-48` VER-1:
    /// - AC-1: operator tokens NEVER grant Git push or session privileges, and
    ///   Git push tokens NEVER authenticate as operator tokens.
    /// - AC-2: `git.push_auth = "none"` NEVER synthesizes an operator identity
    ///   or scope (no `"anonymous"` fallback in the operator credential family).
    #[test]
    fn operator_credential_family_isolation() {
        let operator_secret = "ox48-operator-only-secret";
        let git_push_secret = "ox48-git-push-only-secret";

        let sync_cfg = GithubSyncConfig {
            enabled: true,
            bindings: vec![GithubSyncBinding {
                id: "core".to_owned(),
                path: "/project/core".to_owned(),
                remote: "acme/core".to_owned(),
            }],
            operator_tokens: vec![GithubSyncOperatorToken {
                name: "ops-admin".to_owned(),
                token: operator_secret.to_owned(),
                bindings: vec!["core".to_owned()],
                actions: vec!["status".to_owned(), "abort".to_owned()],
            }],
            ..GithubSyncConfig::default()
        };

        let git_token_cfg = GitConfig {
            anonymous_access: false,
            push_auth: Some(PushAuth::Token),
            push_tokens: vec![PushTokenConfig {
                name: "ci-pusher".to_owned(),
                token: git_push_secret.to_owned(),
                paths: Some(vec!["/project/core".to_owned()]),
            }],
            ssh_receive_pack: Some(false),
        };

        // AC-1 (operator -> Git push rejected): operator token is NOT accepted by
        // Git push token lookup or trunk API write authorization.
        assert!(
            lookup_push_token(&git_token_cfg.push_tokens, operator_secret).is_none(),
            "operator token must never match git.push_tokens"
        );
        let push_err = authorize_trunk_api_write(
            &git_token_cfg,
            &bearer_headers(operator_secret),
            "/project/core",
        )
        .expect_err("operator token must never authorize trunk API / Git push");
        assert_eq!(push_err.status(), StatusCode::UNAUTHORIZED);

        // AC-1 (operator -> session rejected): operator token only exists inside
        // `github_sync.operator_tokens`, not in OAuth/session cookie stores.
        let matched_op = resolve_operator_token_identity(&sync_cfg, Some(operator_secret))
            .expect("operator token resolves inside operator family");
        assert_eq!(matched_op.name, "ops-admin");
        assert!(matched_op.authorizes("core", GithubSyncOperatorAction::Status));

        // AC-1 (Git push -> operator rejected): git push token is NOT accepted as
        // an operator token.
        assert!(
            resolve_operator_token_identity(&sync_cfg, Some(git_push_secret)).is_none(),
            "git.push_tokens secret must never authenticate as a github_sync operator token"
        );

        // AC-2: `push_auth = "none"` grants anonymous trunk writes, yet MUST NOT
        // generate any operator identity or scope when no operator token is given
        // (nor when literal `"anonymous"` is presented).
        let git_none_cfg = GitConfig {
            anonymous_access: true,
            push_auth: Some(PushAuth::None),
            push_tokens: Vec::new(),
            ssh_receive_pack: Some(false),
        };
        let trunk_anon =
            authorize_trunk_api_write(&git_none_cfg, &HeaderMap::new(), "/project/core")
                .expect("push_auth=none allows anonymous trunk API write");
        assert_eq!(trunk_anon, "anonymous");

        assert!(
            resolve_operator_token_identity(&sync_cfg, None).is_none(),
            "push_auth=none must never synthesize an operator identity"
        );
        assert!(
            resolve_operator_token_identity(&sync_cfg, Some("anonymous")).is_none(),
            "literal 'anonymous' must never resolve to an operator identity"
        );
    }

    fn basic_headers(user: &str, password: &str) -> HeaderMap {
        use base64::Engine;
        let encoded =
            base64::engine::general_purpose::STANDARD.encode(format!("{user}:{password}"));
        let mut h = HeaderMap::new();
        h.insert(
            AUTHORIZATION,
            HeaderValue::from_str(&format!("Basic {encoded}")).expect("header value"),
        );
        h
    }

    /// `OX-37` VER-1:
    /// - AC-1: missing token -> `Unauthenticated`.
    /// - AC-2: unknown token -> `Unauthenticated`.
    /// - AC-3: recognized token out of binding scope -> `ForbiddenBinding`.
    /// - AC-4: recognized token out of action scope -> `ForbiddenAction`.
    /// - AC-5: valid token (Bearer or Basic) -> named `AuthorizedOperator` with verified scope.
    #[test]
    fn operator_auth_guard() {
        use super::{AuthorizedOperator, OperatorAuthError, authorize_operator_request};

        let sync_cfg = GithubSyncConfig {
            enabled: true,
            bindings: vec![
                GithubSyncBinding {
                    id: "core".to_owned(),
                    path: "/project/core".to_owned(),
                    remote: "acme/core".to_owned(),
                },
                GithubSyncBinding {
                    id: "web".to_owned(),
                    path: "/project/web".to_owned(),
                    remote: "acme/web".to_owned(),
                },
            ],
            operator_tokens: vec![
                GithubSyncOperatorToken {
                    name: "ops-core-ro".to_owned(),
                    token: "ox37-secret-core-ro".to_owned(),
                    bindings: vec!["core".to_owned()],
                    actions: vec!["status".to_owned()],
                },
                GithubSyncOperatorToken {
                    name: "ops-wildcard-abort".to_owned(),
                    token: "ox37-secret-wildcard-abort".to_owned(),
                    bindings: vec!["*".to_owned()],
                    actions: vec!["status".to_owned(), "abort".to_owned()],
                },
            ],
            ..GithubSyncConfig::default()
        };

        // AC-1: missing token -> Unauthenticated.
        assert_eq!(
            authorize_operator_request(
                &sync_cfg,
                &HeaderMap::new(),
                "core",
                GithubSyncOperatorAction::Status,
            ),
            Err(OperatorAuthError::Unauthenticated)
        );

        // AC-2: unknown token -> Unauthenticated.
        assert_eq!(
            authorize_operator_request(
                &sync_cfg,
                &bearer_headers("ox37-unknown-token"),
                "core",
                GithubSyncOperatorAction::Status,
            ),
            Err(OperatorAuthError::Unauthenticated)
        );

        // AC-3: recognized token exceeding binding scope -> ForbiddenBinding.
        assert_eq!(
            authorize_operator_request(
                &sync_cfg,
                &bearer_headers("ox37-secret-core-ro"),
                "web",
                GithubSyncOperatorAction::Status,
            ),
            Err(OperatorAuthError::ForbiddenBinding)
        );

        // AC-4: recognized token exceeding action scope -> ForbiddenAction.
        assert_eq!(
            authorize_operator_request(
                &sync_cfg,
                &bearer_headers("ox37-secret-core-ro"),
                "core",
                GithubSyncOperatorAction::Abort,
            ),
            Err(OperatorAuthError::ForbiddenAction)
        );
        assert_eq!(
            authorize_operator_request(
                &sync_cfg,
                &bearer_headers("ox37-secret-wildcard-abort"),
                "web",
                GithubSyncOperatorAction::Force,
            ),
            Err(OperatorAuthError::ForbiddenAction)
        );

        // AC-5: valid Bearer and Basic credentials return named actor + verified scope.
        assert_eq!(
            authorize_operator_request(
                &sync_cfg,
                &bearer_headers("ox37-secret-core-ro"),
                "core",
                GithubSyncOperatorAction::Status,
            ),
            Ok(AuthorizedOperator {
                actor_name: "ops-core-ro".to_owned(),
                binding_id: "core".to_owned(),
                action: GithubSyncOperatorAction::Status,
            })
        );
        assert_eq!(
            authorize_operator_request(
                &sync_cfg,
                &basic_headers("ignored-user", "ox37-secret-wildcard-abort"),
                "web",
                GithubSyncOperatorAction::Abort,
            ),
            Ok(AuthorizedOperator {
                actor_name: "ops-wildcard-abort".to_owned(),
                binding_id: "web".to_owned(),
                action: GithubSyncOperatorAction::Abort,
            })
        );
    }

    /// `OX-76` VER-1:
    /// - AC-1: `Unauthenticated` -> 401, `ForbiddenBinding`/`ForbiddenAction` -> 403.
    /// - AC-2: `UnknownBinding` -> 404, `Conflict(...)` -> 409.
    /// - AC-3: serialized JSON body contains ONLY fixed `code` and `message` fields.
    #[tokio::test]
    async fn operator_error_projection() {
        use axum::response::IntoResponse;

        use super::{OperatorAuthError, project_operator_error};
        use crate::common::errors::{GithubSyncOperatorConflictKind, GithubSyncOperatorError};

        let cases: Vec<(GithubSyncOperatorError, StatusCode, &str)> = vec![
            (
                OperatorAuthError::Unauthenticated.into(),
                StatusCode::UNAUTHORIZED,
                "unauthenticated",
            ),
            (
                OperatorAuthError::ForbiddenBinding.into(),
                StatusCode::FORBIDDEN,
                "forbidden",
            ),
            (
                OperatorAuthError::ForbiddenAction.into(),
                StatusCode::FORBIDDEN,
                "forbidden",
            ),
            (
                GithubSyncOperatorError::UnknownBinding,
                StatusCode::NOT_FOUND,
                "unknown_binding",
            ),
            (
                GithubSyncOperatorError::Conflict(
                    GithubSyncOperatorConflictKind::PreconditionMismatch,
                ),
                StatusCode::CONFLICT,
                "precondition_mismatch",
            ),
            (
                GithubSyncOperatorError::Conflict(
                    GithubSyncOperatorConflictKind::CursorCasConflict,
                ),
                StatusCode::CONFLICT,
                "cursor_cas_conflict",
            ),
        ];

        for (err, expected_status, expected_code) in cases {
            let (status, dto) = project_operator_error(err);
            assert_eq!(status, expected_status);
            assert_eq!(dto.code, expected_code);
            assert!(!dto.message.is_empty());

            let resp = err.into_response();
            assert_eq!(resp.status(), expected_status);
            let bytes = axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .expect("collect body");
            let val: serde_json::Value = serde_json::from_slice(&bytes).expect("valid error json");
            let obj = val.as_object().expect("json object");
            let mut keys: Vec<&str> = obj.keys().map(String::as_str).collect();
            keys.sort_unstable();
            assert_eq!(
                keys,
                vec!["code", "message"],
                "operator error JSON must expose ONLY fixed code/message keys: {val}"
            );
            assert_eq!(obj["code"], expected_code);
        }
    }

    /// `OX-76` VER-2: `GithubSyncOperatorErrorDto` is registered as an OpenAPI
    /// component schema with strictly `code` and `message` string fields.
    #[test]
    fn operator_error_openapi_component() {
        use utoipa::OpenApi;

        let doc = crate::api::api_doc::ApiDoc::openapi();
        let json = serde_json::to_value(&doc).expect("serialize openapi");
        let schema = &json["components"]["schemas"]["GithubSyncOperatorErrorDto"];
        assert!(
            schema.is_object(),
            "GithubSyncOperatorErrorDto must be registered in OpenAPI components: {json}"
        );
        let props = schema["properties"].as_object().expect("schema properties");
        let mut keys: Vec<&str> = props.keys().map(String::as_str).collect();
        keys.sort_unstable();
        assert_eq!(keys, vec!["code", "message"]);
        assert_eq!(props["code"]["type"], "string");
        assert_eq!(props["message"]["type"], "string");
    }

    fn dummy_cursor(
        binding_id: &str,
        state: &str,
        park_reason: Option<&str>,
        in_flight_new_oid: Option<&str>,
    ) -> crate::callisto::github_sync_cursor::Model {
        crate::callisto::github_sync_cursor::Model {
            binding_id: binding_id.to_owned(),
            path: "/project/core".to_owned(),
            remote: "acme/core".to_owned(),
            last_pushed: Some("a".repeat(40)),
            generation: 2,
            state: state.to_owned(),
            park_reason: park_reason.map(str::to_owned),
            config_identity: Some("cfg-digest-1".to_owned()),
            in_flight_new_oid: in_flight_new_oid.map(str::to_owned),
            in_flight_remote_old: in_flight_new_oid.map(|_| "0".repeat(40)),
            in_flight_outbox_row_id: in_flight_new_oid.map(|_| 42),
            updated_at: chrono::Utc::now().fixed_offset(),
        }
    }

    /// `OX-101` VER-1: core status DTO serializes all four frozen Q7 states
    /// (`idle`, `in_flight`, `parked`, `disabled`) with binding ID and reason.
    #[test]
    fn status_core_projection_four_states() {
        use super::{GithubSyncBindingState, project_binding_status_core};

        let idle = project_binding_status_core(
            "core",
            true,
            Some(&dummy_cursor("core", "idle", None, None)),
        );
        assert_eq!(idle.binding_id, "core");
        assert_eq!(idle.state, GithubSyncBindingState::Idle);
        assert_eq!(idle.reason, None);
        assert_eq!(serde_json::to_value(&idle).unwrap()["state"], "idle");

        let in_flight_cur = dummy_cursor("core", "idle", None, Some(&"b".repeat(40)));
        let in_flight = project_binding_status_core("core", true, Some(&in_flight_cur));
        assert_eq!(in_flight.state, GithubSyncBindingState::InFlight);
        assert_eq!(
            serde_json::to_value(&in_flight).unwrap()["state"],
            "in_flight"
        );

        let parked_cur = dummy_cursor(
            "core",
            "parked",
            Some("pre-send remote tip divergence: secret-stderr-not-leaked"),
            None,
        );
        let parked = project_binding_status_core("core", true, Some(&parked_cur));
        assert_eq!(parked.state, GithubSyncBindingState::Parked);
        assert_eq!(parked.reason.as_deref(), Some("remote_diverged"));
        let parked_json = serde_json::to_value(&parked).unwrap();
        assert_eq!(parked_json["state"], "parked");
        assert_eq!(parked_json["reason"], "remote_diverged");

        let disabled = project_binding_status_core("core", false, Some(&in_flight_cur));
        assert_eq!(disabled.state, GithubSyncBindingState::Disabled);
        assert_eq!(disabled.reason.as_deref(), Some("sync_disabled"));
        assert_eq!(
            serde_json::to_value(&disabled).unwrap()["state"],
            "disabled"
        );
    }

    /// `OX-101` VER-2: core status DTO exposes strictly the allowlisted fields
    /// (`binding_id`, `state`, `reason`) in both JSON serialization and OpenAPI.
    #[test]
    fn status_core_projection_allowlist() {
        use utoipa::OpenApi;

        use super::project_binding_status_core;

        let raw_cursor = dummy_cursor(
            "core",
            "parked",
            Some("operator_abort raw-token=secret-should-never-appear"),
            Some(&"c".repeat(40)),
        );
        let dto = project_binding_status_core("core", true, Some(&raw_cursor));
        let val = serde_json::to_value(&dto).expect("serialize core status dto");
        let obj = val.as_object().expect("json object");
        let mut keys: Vec<&str> = obj.keys().map(String::as_str).collect();
        keys.sort_unstable();
        assert_eq!(keys, vec!["binding_id", "reason", "state"]);
        assert_eq!(obj["reason"], "operator_abort");
        assert!(!val.to_string().contains("secret-should-never-appear"));

        let doc = serde_json::to_value(crate::api::api_doc::ApiDoc::openapi()).unwrap();
        let props = doc["components"]["schemas"]["GithubSyncStatusCoreDto"]["properties"]
            .as_object()
            .expect("GithubSyncStatusCoreDto properties");
        let mut schema_keys: Vec<&str> = props.keys().map(String::as_str).collect();
        schema_keys.sort_unstable();
        assert_eq!(schema_keys, vec!["binding_id", "reason", "state"]);
    }

    async fn build_test_api_state(
        dir: &std::path::Path,
        sync_cfg: GithubSyncConfig,
    ) -> crate::api::MonoApiServiceState {
        use std::sync::Arc;

        use crate::{
            api::{MonoApiServiceState, oauth::api_store::BrowserSessionStore},
            ceres::api_service::cache::GitObjectCache,
            config::testing::isolated_config,
            contract::policy::entitystore::SharedEntityStore,
            jupiter::tests::test_storage_with_config,
        };

        let mut cfg = isolated_config(dir.join("cfg"));
        cfg.github_sync = sync_cfg;
        let storage = test_storage_with_config(dir, cfg).await;
        let redis_url = std::env::var("MEGA_REDIS__URL")
            .unwrap_or_else(|_| "redis://127.0.0.1:16379".to_owned());
        let redis_conn = ::redis::aio::ConnectionManager::new_lazy_with_config(
            ::redis::Client::open(redis_url).expect("redis client"),
            ::redis::aio::ConnectionManagerConfig::new(),
        )
        .expect("redis conn");
        let git_object_cache = Arc::new(GitObjectCache {
            connection: redis_conn,
            prefix: String::new(),
        });
        MonoApiServiceState {
            storage,
            session_store: BrowserSessionStore::Anonymous,
            git_object_cache,
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store: Arc::new(SharedEntityStore::new()),
        }
    }

    /// `OX-15` VER-1:
    /// - AC-1: `GET /api/v1/github-sync/bindings/{id}/status` enforces `OX-37` scope
    ///   and returns `OX-101` `GithubSyncStatusCoreDto` for valid operator tokens.
    /// - AC-2: missing/unknown tokens -> 401; insufficient binding/action scope -> 403
    ///   via `OX-76` `{ code, message }` JSON.
    #[tokio::test]
    async fn status_route_auth_and_dto() {
        use axum::{body::Body, http::Request};
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        use tower::ServiceExt;

        use super::routers;
        use crate::jupiter::storage::base_storage::StorageConnector;

        let dir = tempfile::tempdir().expect("temp dir");
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            bindings: vec![
                GithubSyncBinding {
                    id: "core".to_owned(),
                    path: "/project/core".to_owned(),
                    remote: "acme/core".to_owned(),
                },
                GithubSyncBinding {
                    id: "web".to_owned(),
                    path: "/project/web".to_owned(),
                    remote: "acme/web".to_owned(),
                },
            ],
            operator_tokens: vec![
                GithubSyncOperatorToken {
                    name: "ops-status-core".to_owned(),
                    token: "ox15-secret-status-core".to_owned(),
                    bindings: vec!["core".to_owned()],
                    actions: vec!["status".to_owned()],
                },
                GithubSyncOperatorToken {
                    name: "ops-abort-only".to_owned(),
                    token: "ox15-secret-abort-only".to_owned(),
                    bindings: vec!["*".to_owned()],
                    actions: vec!["abort".to_owned()],
                },
            ],
            ..GithubSyncConfig::default()
        };

        let state = build_test_api_state(dir.path(), sync_cfg.clone()).await;
        let app = utoipa_axum::router::OpenApiRouter::new()
            .nest("/api/v1", routers())
            .with_state(state.clone())
            .split_for_parts()
            .0;

        // AC-2: missing token -> 401.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/core/status")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        let body: serde_json::Value = serde_json::from_slice(
            &axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(body["code"], "unauthenticated");

        // AC-2: unknown token -> 401.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/core/status")
                    .header(AUTHORIZATION, "Bearer ox15-unknown-secret")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);

        // AC-2: wrong binding scope -> 403.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/web/status")
                    .header(AUTHORIZATION, "Bearer ox15-secret-status-core")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        let body: serde_json::Value = serde_json::from_slice(
            &axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(body["code"], "forbidden");

        // AC-2: wrong action scope (`abort` only, no `status`) -> 403.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/core/status")
                    .header(AUTHORIZATION, "Bearer ox15-secret-abort-only")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);

        // AC-1: valid status token -> 200 idle DTO when no cursor row exists yet.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/core/status")
                    .header(AUTHORIZATION, "Bearer ox15-secret-status-core")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let body: serde_json::Value = serde_json::from_slice(
            &axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(body["binding_id"], "core");
        assert_eq!(body["state"], "idle");
        assert!(body["reason"].is_null());

        // Seed parked cursor row -> 200 parked DTO with safe reason.
        state
            .storage
            .mono_storage()
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO github_sync_cursor (binding_id, path, remote, generation, state, park_reason) \
                 VALUES ('core', '/project/core', 'acme/core', 3, 'parked', 'operator_abort')",
                [],
            ))
            .await
            .unwrap();
        let resp = app
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/core/status")
                    .header(AUTHORIZATION, "Bearer ox15-secret-status-core")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let body: serde_json::Value = serde_json::from_slice(
            &axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(body["binding_id"], "core");
        assert_eq!(body["state"], "parked");
        assert_eq!(body["reason"], "operator_abort");
    }

    /// `OX-15` VER-2 (AC-3): GET status NEVER modifies persisted cursor rows and
    /// NEVER opens an SSH connection or initiates receive-pack.
    #[tokio::test]
    async fn status_route_read_only() {
        use std::sync::{
            Arc,
            atomic::{AtomicUsize, Ordering},
        };

        use axum::{body::Body, http::Request};
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        use tower::ServiceExt;

        use super::routers;
        use crate::jupiter::storage::{
            base_storage::StorageConnector, github_sync_cursor::GithubSyncCursorStorage,
        };

        // Bind a sentinel loopback TCP listener to prove GET never dials SSH.
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind sentinel");
        let ssh_addr = listener.local_addr().expect("addr");
        let ssh_dials = Arc::new(AtomicUsize::new(0));
        let dials_srv = Arc::clone(&ssh_dials);
        let accept_task = tokio::spawn(async move {
            while listener.accept().await.is_ok() {
                dials_srv.fetch_add(1, Ordering::SeqCst);
            }
        });

        let dir = tempfile::tempdir().expect("temp dir");
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            ssh_host: ssh_addr.to_string(),
            ssh_user: "git".to_owned(),
            bindings: vec![GithubSyncBinding {
                id: "core".to_owned(),
                path: "/project/core".to_owned(),
                remote: "acme/core".to_owned(),
            }],
            operator_tokens: vec![GithubSyncOperatorToken {
                name: "ops-ro".to_owned(),
                token: "ox15-secret-ro".to_owned(),
                bindings: vec!["core".to_owned()],
                actions: vec!["status".to_owned()],
            }],
            ..GithubSyncConfig::default()
        };

        let state = build_test_api_state(dir.path(), sync_cfg).await;
        let mono = state.storage.mono_storage();
        let conn = mono.base.get_connection();
        let last_pushed = "a".repeat(40);
        let in_flight = "b".repeat(40);
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO github_sync_cursor \
                 (binding_id, path, remote, last_pushed, generation, state, in_flight_new_oid, in_flight_remote_old) \
             VALUES ('core', '/project/core', 'acme/core', $1, 7, 'idle', $2, $1)",
            [last_pushed.clone().into(), in_flight.clone().into()],
        ))
        .await
        .unwrap();

        let cursor_storage =
            GithubSyncCursorStorage::new(state.storage.mono_storage().base.clone());
        let before = cursor_storage
            .get_cursor("core")
            .await
            .unwrap()
            .expect("cursor before");

        let app = utoipa_axum::router::OpenApiRouter::new()
            .nest("/api/v1", routers())
            .with_state(state)
            .split_for_parts()
            .0;

        for _ in 0..3 {
            let resp = app
                .clone()
                .oneshot(
                    Request::builder()
                        .uri("/api/v1/github-sync/bindings/core/status")
                        .header(AUTHORIZATION, "Bearer ox15-secret-ro")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(resp.status(), StatusCode::OK);
            let body: serde_json::Value = serde_json::from_slice(
                &axum::body::to_bytes(resp.into_body(), usize::MAX)
                    .await
                    .unwrap(),
            )
            .unwrap();
            assert_eq!(body["state"], "in_flight");
        }

        let after = cursor_storage
            .get_cursor("core")
            .await
            .unwrap()
            .expect("cursor after");
        assert_eq!(before, after, "GET status must not mutate cursor row");
        assert_eq!(
            ssh_dials.load(Ordering::SeqCst),
            0,
            "GET status must never dial SSH or initiate receive-pack"
        );
        accept_task.abort();
    }

    /// `OX-77` VER-1:
    /// - AC-1: includes local native `main` OID (`local_main_oid`).
    /// - AC-2: includes persisted `last_observed_remote_tip` and `observed_at`
    ///   (explicit `null` when never observed).
    /// - AC-3: never performs live SSH advertise on GET.
    /// - AC-4: authorized token querying unknown binding ID returns 404.
    #[tokio::test]
    async fn status_tip_observation() {
        use std::sync::{
            Arc,
            atomic::{AtomicUsize, Ordering},
        };

        use axum::{body::Body, http::Request};
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        use tower::ServiceExt;

        use super::routers;
        use crate::{
            callisto::mega_refs, common::utils::MEGA_BRANCH_NAME,
            jupiter::storage::base_storage::StorageConnector,
        };

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind sentinel");
        let ssh_addr = listener.local_addr().expect("addr");
        let ssh_dials = Arc::new(AtomicUsize::new(0));
        let dials_srv = Arc::clone(&ssh_dials);
        let accept_task = tokio::spawn(async move {
            while listener.accept().await.is_ok() {
                dials_srv.fetch_add(1, Ordering::SeqCst);
            }
        });

        let dir = tempfile::tempdir().expect("temp dir");
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            ssh_host: ssh_addr.to_string(),
            ssh_user: "git".to_owned(),
            bindings: vec![GithubSyncBinding {
                id: "core".to_owned(),
                path: "/project/core".to_owned(),
                remote: "acme/core".to_owned(),
            }],
            operator_tokens: vec![GithubSyncOperatorToken {
                name: "ops-wildcard-ro".to_owned(),
                token: "ox77-secret-wildcard-ro".to_owned(),
                bindings: vec!["*".to_owned()],
                actions: vec!["status".to_owned()],
            }],
            ..GithubSyncConfig::default()
        };

        let state = build_test_api_state(dir.path(), sync_cfg).await;
        let app = utoipa_axum::router::OpenApiRouter::new()
            .nest("/api/v1", routers())
            .with_state(state.clone())
            .split_for_parts()
            .0;

        // Case 1: No local ref & no persisted cursor observation -> explicit nulls.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/core/status")
                    .header(AUTHORIZATION, "Bearer ox77-secret-wildcard-ro")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let body: serde_json::Value = serde_json::from_slice(
            &axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(body["binding_id"], "core");
        assert!(body["local_main_oid"].is_null());
        assert!(body["last_observed_remote_tip"].is_null());
        assert!(body["observed_at"].is_null());

        // Case 2: Seed native local `main` ref + persisted cursor observation.
        let local_oid = "1".repeat(40);
        let remote_oid = "2".repeat(40);
        let now = chrono::Utc::now().naive_utc();
        state
            .storage
            .mono_storage()
            .save_refs(
                mega_refs::Model {
                    id: 7701,
                    path: "/project/core".to_owned(),
                    ref_name: MEGA_BRANCH_NAME.to_owned(),
                    ref_commit_hash: local_oid.clone(),
                    ref_tree_hash: "3".repeat(40),
                    created_at: now,
                    updated_at: now,
                    is_cl: false,
                },
                None,
            )
            .await
            .unwrap();
        let mono = state.storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state) \
                 VALUES ('core', '/project/core', 'acme/core', $1, 4, 'idle')",
                [remote_oid.clone().into()],
            ))
            .await
            .unwrap();

        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/core/status")
                    .header(AUTHORIZATION, "Bearer ox77-secret-wildcard-ro")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let body: serde_json::Value = serde_json::from_slice(
            &axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(body["local_main_oid"], local_oid);
        assert_eq!(body["last_observed_remote_tip"], remote_oid);
        assert!(
            body["observed_at"]
                .as_str()
                .and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok())
                .is_some(),
            "observed_at must be a valid RFC 3339 timestamp: {body}"
        );

        // AC-4: Authorized wildcard token querying unknown binding ID -> 404.
        let resp = app
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/does-not-exist/status")
                    .header(AUTHORIZATION, "Bearer ox77-secret-wildcard-ro")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::NOT_FOUND);
        let err_body: serde_json::Value = serde_json::from_slice(
            &axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(err_body["code"], "unknown_binding");

        // AC-3: Zero SSH connections attempted during GET status.
        assert_eq!(ssh_dials.load(Ordering::SeqCst), 0);
        accept_task.abort();
    }

    /// `OX-77` VER-2: OpenAPI status route & schema expose `local_main_oid`,
    /// `last_observed_remote_tip`, `observed_at`, and 404 response.
    #[test]
    fn status_openapi_observation_shape() {
        use utoipa::OpenApi;

        let doc = utoipa_axum::router::OpenApiRouter::with_openapi(
            crate::api::api_doc::ApiDoc::openapi(),
        )
        .nest("/api/v1", super::routers())
        .split_for_parts()
        .1;
        let json = serde_json::to_value(&doc).expect("serialize openapi");
        let get_op = &json["paths"]["/api/v1/github-sync/bindings/{id}/status"]["get"];
        assert!(
            get_op.is_object(),
            "status GET path must appear in OpenAPI: {json}"
        );
        assert!(get_op["responses"]["200"].is_object());
        assert!(get_op["responses"]["404"].is_object());

        let schema = &json["components"]["schemas"]["GithubSyncStatusResponseDto"];
        let props = schema["properties"]
            .as_object()
            .expect("GithubSyncStatusResponseDto properties");
        for required_field in [
            "binding_id",
            "state",
            "reason",
            "local_main_oid",
            "last_observed_remote_tip",
            "observed_at",
        ] {
            assert!(
                props.contains_key(required_field),
                "missing status observation field '{required_field}' in OpenAPI schema: {schema}"
            );
        }
    }

    /// `OX-111` VER-1:
    /// - AC-1: audit DTO allowlist contains strictly `actor_name`, `binding_id`,
    ///   `action`, `idempotency_key`, and closed `outcome_code`.
    /// - AC-2: constructor accepts ONLY `&AuthorizedOperator`, validated
    ///   `OperatorAuditIdempotencyKey`, and closed `OperatorAuditOutcomeCode`
    ///   (no generic internal objects).
    /// - AC-3: unvalidated external diagnostic strings, whitespace/newlines,
    ///   PAT/PEM/stderr markers are rejected at key validation time.
    #[test]
    fn operator_audit_dto_allowlist_and_constructor() {
        use super::{
            AuthorizedOperator, OperatorAuditIdempotencyKey, OperatorAuditOutcomeCode,
            OperatorAuditRecord,
        };

        assert_eq!(
            OperatorAuditRecord::ALLOWLISTED_FIELDS,
            [
                "actor_name",
                "binding_id",
                "action",
                "idempotency_key",
                "outcome_code",
            ]
        );

        let actor = AuthorizedOperator {
            actor_name: "ops-oncall".to_owned(),
            binding_id: "core".to_owned(),
            action: GithubSyncOperatorAction::Abort,
        };
        let key = OperatorAuditIdempotencyKey::parse("abort:core:gen-3").expect("valid key");
        let record = OperatorAuditRecord::new(&actor, key, OperatorAuditOutcomeCode::Aborted);

        assert_eq!(record.actor_name(), "ops-oncall");
        assert_eq!(record.binding_id(), "core");
        assert_eq!(record.action(), GithubSyncOperatorAction::Abort);
        assert_eq!(record.idempotency_key(), "abort:core:gen-3");
        assert_eq!(record.outcome_code().as_str(), "aborted");

        // AC-3: reject unvalidated diagnostic strings, control/whitespace, PATs, PEMs, stderr.
        for bad in [
            "",
            &"a".repeat(129),
            "remote: fatal: unpack error\n",
            "abort with spaces",
            "ghp_1234567890abcdef",
            "github_pat_secretvalue",
            "-----BEGIN_OPENSSH_PRIVATE_KEY-----",
            "stderr_raw_diagnostic",
        ] {
            assert!(
                OperatorAuditIdempotencyKey::parse(bad).is_err(),
                "must reject unvalidated diagnostic/secret input: {bad:?}"
            );
        }
    }

    /// `OX-154` VER-1 (AC-1..AC-8):
    /// Verifies BOTH `Serialize` (AC-1..4) and `Debug` (AC-5..8) outputs of
    /// `OperatorAuditRecord` never emit raw operator tokens, GitHub PATs,
    /// SSH private keys, or raw stderr diagnostics.
    #[test]
    fn operator_audit_dto_output_redaction() {
        use super::{
            AuthorizedOperator, OperatorAuditIdempotencyKey, OperatorAuditOutcomeCode,
            OperatorAuditRecord, authorize_operator_request,
        };

        let raw_token = "ox154-raw-operator-secret-token";
        let raw_pat = "ghp_Ox154SecretPatValue9999999999";
        let raw_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjE=\n-----END OPENSSH PRIVATE KEY-----";
        let raw_stderr = "remote: fatal: unpack failed with internal trace";

        let sync_cfg = GithubSyncConfig {
            enabled: true,
            bindings: vec![GithubSyncBinding {
                id: "core".to_owned(),
                path: "/project/core".to_owned(),
                remote: "acme/core".to_owned(),
            }],
            operator_tokens: vec![GithubSyncOperatorToken {
                name: "ops-sec".to_owned(),
                token: raw_token.to_owned(),
                bindings: vec!["core".to_owned()],
                actions: vec!["abort".to_owned()],
            }],
            ..GithubSyncConfig::default()
        };

        let actor = authorize_operator_request(
            &sync_cfg,
            &bearer_headers(raw_token),
            "core",
            GithubSyncOperatorAction::Abort,
        )
        .expect("authorized");
        let key = OperatorAuditIdempotencyKey::parse("abort:core:gen-5").expect("valid key");
        let record = OperatorAuditRecord::new(&actor, key, OperatorAuditOutcomeCode::Aborted);

        let serialized = serde_json::to_string(&record).expect("serialize audit record");
        let debug_text = format!("{record:?}");

        // Exact 5 allowlisted keys in JSON output.
        let val: serde_json::Value = serde_json::from_str(&serialized).unwrap();
        let mut keys: Vec<&str> = val
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        keys.sort_unstable();
        assert_eq!(
            keys,
            vec![
                "action",
                "actor_name",
                "binding_id",
                "idempotency_key",
                "outcome_code",
            ]
        );

        // AC-1..4: Serialize never contains raw token, PAT, private key, or stderr.
        assert!(!serialized.contains(raw_token), "AC-1: {serialized}");
        assert!(!serialized.contains(raw_pat), "AC-2: {serialized}");
        assert!(!serialized.contains(raw_private_key), "AC-3: {serialized}");
        assert!(!serialized.contains(raw_stderr), "AC-4: {serialized}");

        // AC-5..8: Debug never contains raw token, PAT, private key, or stderr.
        assert!(!debug_text.contains(raw_token), "AC-5: {debug_text}");
        assert!(!debug_text.contains(raw_pat), "AC-6: {debug_text}");
        assert!(!debug_text.contains(raw_private_key), "AC-7: {debug_text}");
        assert!(!debug_text.contains(raw_stderr), "AC-8: {debug_text}");

        // Defense-in-depth: even if a synthetic actor_name contains any forbidden pattern,
        // both Serialize and Debug redact it to `[REDACTED]`.
        for (label, tainted) in [
            ("pat", raw_pat),
            ("private_key", raw_private_key),
            ("stderr", raw_stderr),
            ("bearer", "Bearer ox154-leaked"),
        ] {
            let tainted_actor = AuthorizedOperator {
                actor_name: tainted.to_owned(),
                binding_id: "core".to_owned(),
                action: GithubSyncOperatorAction::Abort,
            };
            let k = OperatorAuditIdempotencyKey::parse("abort:core:gen-6").unwrap();
            let rec =
                OperatorAuditRecord::new(&tainted_actor, k, OperatorAuditOutcomeCode::Aborted);
            let s = serde_json::to_string(&rec).unwrap();
            let d = format!("{rec:?}");
            assert!(!s.contains(tainted), "Serialize leaked {label}: {s}");
            assert!(
                s.contains("[REDACTED]"),
                "Serialize must redact {label}: {s}"
            );
            assert!(!d.contains(tainted), "Debug leaked {label}: {d}");
            assert!(d.contains("[REDACTED]"), "Debug must redact {label}: {d}");
        }
    }

    /// `OX-46` VER-1:
    /// - AC-1: audit sink records `token.name`, `binding_id`, `action`, and
    ///   `idempotency_key` before executing a mutating operator command.
    /// - AC-2: audit write failure fails closed (`AuditUnavailable`, HTTP 500)
    ///   and prevents the downstream cursor mutation from running at all.
    #[tokio::test]
    async fn operator_audit_record_fails_closed() {
        use std::sync::{
            Arc, Mutex,
            atomic::{AtomicUsize, Ordering},
        };

        use super::{
            AuthorizedOperator, OperatorAuditIdempotencyKey, OperatorAuditOutcomeCode,
            OperatorAuditRecord, OperatorAuditSink, execute_audited_operator_write,
        };
        use crate::common::errors::GithubSyncOperatorError;

        struct RecordingSink(Arc<Mutex<Vec<OperatorAuditRecord>>>);
        impl OperatorAuditSink for RecordingSink {
            fn record(&self, event: &OperatorAuditRecord) -> Result<(), GithubSyncOperatorError> {
                self.0.lock().expect("lock").push(event.clone());
                Ok(())
            }
        }

        struct FailingSink;
        impl OperatorAuditSink for FailingSink {
            fn record(&self, _event: &OperatorAuditRecord) -> Result<(), GithubSyncOperatorError> {
                Err(GithubSyncOperatorError::AuditUnavailable)
            }
        }

        let actor = AuthorizedOperator {
            actor_name: "ops-primary".to_owned(),
            binding_id: "core".to_owned(),
            action: GithubSyncOperatorAction::Abort,
        };
        let key = OperatorAuditIdempotencyKey::parse("abort:core:gen-1").expect("valid key");
        let record = OperatorAuditRecord::new(&actor, key, OperatorAuditOutcomeCode::Aborted);

        // AC-1: successful audit records named actor, binding, action, idempotency key, then runs mutation.
        let recorded = Arc::new(Mutex::new(Vec::new()));
        let rec_sink = RecordingSink(Arc::clone(&recorded));
        let cursor_writes = Arc::new(AtomicUsize::new(0));
        let writes_ok = Arc::clone(&cursor_writes);
        let res = execute_audited_operator_write(&rec_sink, &record, || async move {
            writes_ok.fetch_add(1, Ordering::SeqCst);
            Ok("mutated")
        })
        .await;
        assert_eq!(res, Ok("mutated"));
        assert_eq!(cursor_writes.load(Ordering::SeqCst), 1);
        {
            let events = recorded.lock().expect("lock");
            assert_eq!(events.len(), 1);
            assert_eq!(events[0].actor_name(), "ops-primary");
            assert_eq!(events[0].binding_id(), "core");
            assert_eq!(events[0].action(), GithubSyncOperatorAction::Abort);
            assert_eq!(events[0].idempotency_key(), "abort:core:gen-1");
        }

        // AC-2: failed audit returns `AuditUnavailable` (500) and NEVER runs cursor mutation.
        let fail_writes = Arc::new(AtomicUsize::new(0));
        let writes_fail = Arc::clone(&fail_writes);
        let err = execute_audited_operator_write(&FailingSink, &record, || async move {
            writes_fail.fetch_add(1, Ordering::SeqCst);
            Ok("should-not-run")
        })
        .await
        .expect_err("audit failure must fail closed");
        assert_eq!(err, GithubSyncOperatorError::AuditUnavailable);
        assert_eq!(err.status(), StatusCode::INTERNAL_SERVER_ERROR);
        assert_eq!(
            fail_writes.load(Ordering::SeqCst),
            0,
            "cursor mutation MUST NOT run when audit recording fails"
        );
    }

    /// `OX-110` VER-1 (AC-1..AC-3): `idle`, `parked`, and `disabled` classify
    /// as inactive `Noop` abort decisions; active enabled `in_flight` classifies
    /// as `AbortActiveInFlight`.
    #[test]
    fn abort_noop_state_classifier() {
        use super::{AbortNoopState, OperatorAbortDecision, classify_operator_abort};

        // AC-1: idle (with or without cursor row) -> Noop(Idle).
        assert_eq!(
            classify_operator_abort(true, None),
            OperatorAbortDecision::Noop(AbortNoopState::Idle)
        );
        let idle_cur = dummy_cursor("core", "idle", None, None);
        assert_eq!(
            classify_operator_abort(true, Some(&idle_cur)),
            OperatorAbortDecision::Noop(AbortNoopState::Idle)
        );

        // AC-2: parked (even with preserved in_flight_new_oid) -> Noop(Parked).
        let parked_cur = dummy_cursor(
            "core",
            "parked",
            Some("operator_abort"),
            Some(&"b".repeat(40)),
        );
        assert_eq!(
            classify_operator_abort(true, Some(&parked_cur)),
            OperatorAbortDecision::Noop(AbortNoopState::Parked)
        );

        // AC-3: disabled (regardless of cursor row) -> Noop(Disabled).
        let inflight_cur = dummy_cursor("core", "idle", None, Some(&"c".repeat(40)));
        assert_eq!(
            classify_operator_abort(false, Some(&inflight_cur)),
            OperatorAbortDecision::Noop(AbortNoopState::Disabled)
        );
        assert_eq!(
            classify_operator_abort(false, None),
            OperatorAbortDecision::Noop(AbortNoopState::Disabled)
        );

        // Active enabled in_flight -> AbortActiveInFlight { generation }.
        assert_eq!(
            classify_operator_abort(true, Some(&inflight_cur)),
            OperatorAbortDecision::AbortActiveInFlight {
                generation: inflight_cur.generation,
            }
        );
    }

    /// `OX-110` VER-2 (AC-4..AC-6): inactive abort classifications never cancel
    /// workers, never mutate cursor rows, and never send receive-pack.
    #[tokio::test]
    async fn abort_noop_has_no_side_effects() {
        use std::sync::{
            Arc,
            atomic::{AtomicUsize, Ordering},
        };

        use sea_orm::{ConnectionTrait, DbBackend, Statement};

        use super::{OperatorAbortDecision, classify_operator_abort};
        use crate::jupiter::storage::{
            base_storage::StorageConnector, github_sync_cursor::GithubSyncCursorStorage,
        };

        let dir = tempfile::tempdir().expect("temp dir");
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            bindings: vec![GithubSyncBinding {
                id: "core".to_owned(),
                path: "/project/core".to_owned(),
                remote: "acme/core".to_owned(),
            }],
            ..GithubSyncConfig::default()
        };
        let state = build_test_api_state(dir.path(), sync_cfg).await;
        let mono = state.storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO github_sync_cursor (binding_id, path, remote, generation, state, park_reason) \
                 VALUES ('core', '/project/core', 'acme/core', 5, 'parked', 'remote_diverged')",
                [],
            ))
            .await
            .unwrap();

        let cursor_storage = GithubSyncCursorStorage::new(mono.base.clone());
        let before = cursor_storage
            .get_cursor("core")
            .await
            .unwrap()
            .expect("cursor before");

        let worker_cancels = Arc::new(AtomicUsize::new(0));
        let cursor_writes = Arc::new(AtomicUsize::new(0));
        let receive_packs = Arc::new(AtomicUsize::new(0));

        for (enabled, cur) in [(true, None), (true, Some(&before)), (false, Some(&before))] {
            match classify_operator_abort(enabled, cur) {
                OperatorAbortDecision::Noop(_) => {
                    // No-op branch executes zero side effects.
                }
                OperatorAbortDecision::AbortActiveInFlight { .. } => {
                    worker_cancels.fetch_add(1, Ordering::SeqCst);
                    cursor_writes.fetch_add(1, Ordering::SeqCst);
                    receive_packs.fetch_add(1, Ordering::SeqCst);
                }
            }
        }

        assert_eq!(worker_cancels.load(Ordering::SeqCst), 0);
        assert_eq!(cursor_writes.load(Ordering::SeqCst), 0);
        assert_eq!(receive_packs.load(Ordering::SeqCst), 0);
        let after = cursor_storage
            .get_cursor("core")
            .await
            .unwrap()
            .expect("cursor after");
        assert_eq!(
            before, after,
            "noop abort classification must not mutate cursor"
        );
    }

    /// `OX-135` VER-1 (AC-1..AC-4): `idle`, `parked`, and `disabled` no-op abort
    /// states each map idempotently to HTTP 200 with strictly fixed DTO fields.
    #[test]
    fn abort_noop_states_are_idempotent() {
        use super::{AbortNoopState, GithubSyncBindingState, project_abort_noop_response};

        for (noop_state, expected_state, expected_outcome) in [
            (
                AbortNoopState::Idle,
                GithubSyncBindingState::Idle,
                "noop_idle",
            ),
            (
                AbortNoopState::Parked,
                GithubSyncBindingState::Parked,
                "noop_parked",
            ),
            (
                AbortNoopState::Disabled,
                GithubSyncBindingState::Disabled,
                "noop_disabled",
            ),
        ] {
            let (s1, d1) = project_abort_noop_response("core", noop_state);
            let (s2, d2) = project_abort_noop_response("core", noop_state);
            assert_eq!(s1, StatusCode::OK);
            assert_eq!(s1, s2);
            assert_eq!(d1, d2, "repeat noop abort projection must be identical");
            assert_eq!(d1.binding_id, "core");
            assert_eq!(d1.state, expected_state);
            assert!(!d1.aborted);
            assert!(d1.noop);
            assert_eq!(d1.outcome, expected_outcome);

            let val = serde_json::to_value(&d1).expect("serialize abort dto");
            let mut keys: Vec<&str> = val
                .as_object()
                .unwrap()
                .keys()
                .map(String::as_str)
                .collect();
            keys.sort_unstable();
            assert_eq!(
                keys,
                vec!["aborted", "binding_id", "noop", "outcome", "state"],
                "AC-4: response must contain ONLY fixed DTO fields: {val}"
            );
        }
    }

    /// `OX-135` VER-2 (AC-5..AC-8): no-op abort HTTP 200 response never contains
    /// operator tokens, vault secrets, SSH keys, or raw diagnostic stderr.
    #[tokio::test]
    async fn abort_noop_response_redacts_credentials_and_stderr() {
        use axum::{Json, response::IntoResponse};

        use super::{AbortNoopState, project_abort_noop_response};

        let op_token = "ox135-operator-token-secret";
        let vault_secret = "vault://secret/config/prod/github_sync/ssh_key#value";
        let ssh_secret = "-----BEGIN OPENSSH PRIVATE KEY-----AAAA";
        let raw_stderr = "remote: fatal: unpack failed stderr trace";

        let (status, dto) = project_abort_noop_response("core", AbortNoopState::Parked);
        let resp = (status, Json(dto)).into_response();
        assert_eq!(resp.status(), StatusCode::OK);
        let body = String::from_utf8(
            axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap()
                .to_vec(),
        )
        .unwrap();
        assert!(!body.contains(op_token), "AC-5: {body}");
        assert!(!body.contains(vault_secret), "AC-6: {body}");
        assert!(!body.contains(ssh_secret), "AC-7: {body}");
        assert!(!body.contains(raw_stderr), "AC-8: {body}");

        for (ac, tainted) in [
            ("AC-5", format!("Bearer {op_token}")),
            ("AC-6", vault_secret.to_owned()),
            ("AC-7", ssh_secret.to_owned()),
            ("AC-8", raw_stderr.to_owned()),
        ] {
            let (st, d) = project_abort_noop_response(&tainted, AbortNoopState::Disabled);
            assert_eq!(st, StatusCode::OK);
            let s = serde_json::to_string(&d).unwrap();
            assert!(!s.contains(&tainted), "{ac}: leaked tainted input: {s}");
            assert!(
                s.contains("[REDACTED]"),
                "{ac}: must redact tainted input: {s}"
            );
        }
    }

    /// `OX-16` VER-2 (AC-1..AC-4, AC-6..AC-8):
    /// - 401 on missing/unknown token, 403 on wrong binding/action scope, 404 on unknown binding.
    /// - 200 idempotent no-op on `idle`, `parked`, `disabled`.
    /// - 200 `aborted` on active `in_flight` (parks with `operator_abort`, preserves `in_flight_*`).
    /// - 500 fail-closed when audit sink fails (worker NOT cancelled, cursor NOT mutated).
    /// - 409 `cursor_cas_conflict` when generation changes concurrently before CAS.
    #[tokio::test]
    async fn abort_auth_and_idempotency() {
        use std::sync::{
            Arc,
            atomic::{AtomicUsize, Ordering},
        };

        use axum::{body::Body, http::Request};
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        use tower::ServiceExt;

        use super::{OperatorAuditRecord, OperatorAuditSink, execute_operator_abort, routers};
        use crate::{
            common::errors::GithubSyncOperatorError,
            jupiter::storage::{
                base_storage::StorageConnector, github_sync_cursor::GithubSyncCursorStorage,
            },
        };

        let dir = tempfile::tempdir().expect("temp dir");
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            bindings: vec![
                GithubSyncBinding {
                    id: "core".to_owned(),
                    path: "/project/core".to_owned(),
                    remote: "acme/core".to_owned(),
                },
                GithubSyncBinding {
                    id: "web".to_owned(),
                    path: "/project/web".to_owned(),
                    remote: "acme/web".to_owned(),
                },
            ],
            operator_tokens: vec![
                GithubSyncOperatorToken {
                    name: "ops-abort-core".to_owned(),
                    token: "ox16-secret-abort-core".to_owned(),
                    bindings: vec!["core".to_owned()],
                    actions: vec!["abort".to_owned()],
                },
                GithubSyncOperatorToken {
                    name: "ops-status-only".to_owned(),
                    token: "ox16-secret-status-only".to_owned(),
                    bindings: vec!["*".to_owned()],
                    actions: vec!["status".to_owned()],
                },
                GithubSyncOperatorToken {
                    name: "ops-wildcard-abort".to_owned(),
                    token: "ox16-secret-wildcard-abort".to_owned(),
                    bindings: vec!["*".to_owned()],
                    actions: vec!["abort".to_owned()],
                },
            ],
            ..GithubSyncConfig::default()
        };

        let state = build_test_api_state(dir.path(), sync_cfg).await;
        let app = utoipa_axum::router::OpenApiRouter::new()
            .nest("/api/v1", routers())
            .with_state(state.clone())
            .split_for_parts()
            .0;

        // 401 missing token.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/core/abort")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);

        // 403 wrong action scope (`status` only).
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/core/abort")
                    .header(AUTHORIZATION, "Bearer ox16-secret-status-only")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);

        // 403 wrong binding scope.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/web/abort")
                    .header(AUTHORIZATION, "Bearer ox16-secret-abort-core")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);

        // 404 unknown binding ID (wildcard token).
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/no-such-binding/abort")
                    .header(AUTHORIZATION, "Bearer ox16-secret-wildcard-abort")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::NOT_FOUND);

        // 200 idempotent no-op when binding is `idle`.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/core/abort")
                    .header(AUTHORIZATION, "Bearer ox16-secret-abort-core")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let body: serde_json::Value = serde_json::from_slice(
            &axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(body["state"], "idle");
        assert_eq!(body["aborted"], false);
        assert_eq!(body["noop"], true);

        // Seed active `in_flight` cursor on `core`.
        let oid_old = "a".repeat(40);
        let oid_new = "b".repeat(40);
        {
            let mono = state.storage.mono_storage();
            mono.base
                .get_connection()
                .execute_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    "INSERT INTO github_sync_cursor \
                         (binding_id, path, remote, last_pushed, generation, state, in_flight_new_oid, in_flight_remote_old) \
                     VALUES ('core', '/project/core', 'acme/core', $1, 2, 'idle', $2, $1)",
                    [oid_old.clone().into(), oid_new.clone().into()],
                ))
                .await
                .unwrap();
        }

        // AC-7: audit sink failure fails closed (500), never cancels worker, never mutates cursor.
        struct FailingSink;
        impl OperatorAuditSink for FailingSink {
            fn record(&self, _event: &OperatorAuditRecord) -> Result<(), GithubSyncOperatorError> {
                Err(GithubSyncOperatorError::AuditUnavailable)
            }
        }
        let cancel_calls = Arc::new(AtomicUsize::new(0));
        let c_fail = Arc::clone(&cancel_calls);
        let err = execute_operator_abort(
            &state.storage,
            &bearer_headers("ox16-secret-abort-core"),
            "core",
            move |_| {
                c_fail.fetch_add(1, Ordering::SeqCst);
            },
            &FailingSink,
        )
        .await
        .expect_err("audit failure must fail closed");
        assert_eq!(err, GithubSyncOperatorError::AuditUnavailable);
        assert_eq!(cancel_calls.load(Ordering::SeqCst), 0);

        let cursor_storage =
            GithubSyncCursorStorage::new(state.storage.mono_storage().base.clone());
        let cur_still_active = cursor_storage.get_cursor("core").await.unwrap().unwrap();
        assert_eq!(cur_still_active.state, "idle");
        assert_eq!(cur_still_active.generation, 2);

        // Active `in_flight` POST succeeds -> 200 `aborted`, parks preserving `in_flight_*`.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/core/abort")
                    .header(AUTHORIZATION, "Bearer ox16-secret-abort-core")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let body: serde_json::Value = serde_json::from_slice(
            &axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(body["state"], "parked");
        assert_eq!(body["aborted"], true);
        assert_eq!(body["noop"], false);

        let cur_parked = cursor_storage.get_cursor("core").await.unwrap().unwrap();
        assert_eq!(cur_parked.state, "parked");
        assert_eq!(cur_parked.park_reason.as_deref(), Some("operator_abort"));
        assert_eq!(cur_parked.generation, 3);
        assert_eq!(cur_parked.last_pushed.as_deref(), Some(oid_old.as_str()));
        assert_eq!(
            cur_parked.in_flight_new_oid.as_deref(),
            Some(oid_new.as_str())
        );

        // Repeat POST on now-parked binding -> idempotent 200 no-op without bumping generation.
        let resp = app
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/core/abort")
                    .header(AUTHORIZATION, "Bearer ox16-secret-abort-core")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let body: serde_json::Value = serde_json::from_slice(
            &axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(body["state"], "parked");
        assert_eq!(body["aborted"], false);
        assert_eq!(body["noop"], true);
        assert_eq!(
            cursor_storage
                .get_cursor("core")
                .await
                .unwrap()
                .unwrap()
                .generation,
            3
        );
    }

    /// `OX-17` VER-2 (AC-1..AC-8):
    /// - Auth guard rejects 401 (missing/unknown token), 403 (wrong binding or wrong
    ///   action such as `status`/`abort`/`force`), and 404 (unknown binding).
    /// - Mismatched tips in revalidated proof fail closed with 409 without mutating cursor.
    /// - Audit sink failure fails closed (500 `audit_unavailable`) without calling CAS.
    /// - Concurrent generation CAS contention maps cleanly to 409 `cursor_cas_conflict`
    ///   without overwriting the concurrent state.
    /// - Valid parked + matching tips emits named `cursor_reset` audit and unparks to
    ///   `idle` with `last_pushed = local_oid`, cleared `in_flight_*`, `generation + 1`.
    #[tokio::test]
    async fn cursor_reset_auth_and_conflict() {
        use std::sync::{Arc, Mutex};

        use axum::{
            body::Body,
            http::{Request, header::CONTENT_TYPE},
        };
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        use tower::ServiceExt;

        use super::{
            GithubSyncBindingState, OperatorAuditRecord, OperatorAuditSink,
            OperatorExpectedTipsRequest, RevalidatedOperatorTips,
            execute_operator_cursor_reset_with_revalidator, routers,
        };
        use crate::{
            common::errors::{GithubSyncOperatorConflictKind, GithubSyncOperatorError},
            jupiter::storage::{
                base_storage::StorageConnector, github_sync_cursor::GithubSyncCursorStorage,
            },
        };

        let dir = tempfile::tempdir().expect("temp dir");
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            bindings: vec![
                GithubSyncBinding {
                    id: "core".to_owned(),
                    path: "/project/core".to_owned(),
                    remote: "acme/core".to_owned(),
                },
                GithubSyncBinding {
                    id: "web".to_owned(),
                    path: "/project/web".to_owned(),
                    remote: "acme/web".to_owned(),
                },
            ],
            operator_tokens: vec![
                GithubSyncOperatorToken {
                    name: "ops-reset-core".to_owned(),
                    token: "ox17-secret-reset-core".to_owned(),
                    bindings: vec!["core".to_owned()],
                    actions: vec!["cursor_reset".to_owned()],
                },
                GithubSyncOperatorToken {
                    name: "ops-force-only".to_owned(),
                    token: "ox17-secret-force-only".to_owned(),
                    bindings: vec!["*".to_owned()],
                    actions: vec!["force".to_owned()],
                },
                GithubSyncOperatorToken {
                    name: "ops-wildcard-reset".to_owned(),
                    token: "ox17-secret-wildcard-reset".to_owned(),
                    bindings: vec!["*".to_owned()],
                    actions: vec!["cursor_reset".to_owned()],
                },
            ],
            ..GithubSyncConfig::default()
        };

        let state = build_test_api_state(dir.path(), sync_cfg).await;
        let app = utoipa_axum::router::OpenApiRouter::new()
            .nest("/api/v1", routers())
            .with_state(state.clone())
            .split_for_parts()
            .0;

        let oid_old = "a".repeat(40);
        let oid_aligned = "b".repeat(40);
        let oid_other = "c".repeat(40);
        let req_json = serde_json::to_vec(&OperatorExpectedTipsRequest {
            expected_remote_tip: oid_aligned.clone(),
            expected_local_oid: oid_aligned.clone(),
            expected_generation: Some(2),
        })
        .unwrap();

        // 401 missing token (even with empty/invalid body!).
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/core/cursor-reset")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from("{}"))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);

        // 403 wrong action (`force` does NOT imply `cursor_reset`).
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/core/cursor-reset")
                    .header(AUTHORIZATION, "Bearer ox17-secret-force-only")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from(req_json.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);

        // 403 wrong binding scope.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/web/cursor-reset")
                    .header(AUTHORIZATION, "Bearer ox17-secret-reset-core")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from(req_json.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);

        // 404 unknown binding ID (wildcard token).
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/no-such/cursor-reset")
                    .header(AUTHORIZATION, "Bearer ox17-secret-wildcard-reset")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from(req_json))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::NOT_FOUND);

        // Seed parked cursor on `core` with active in-flight intent at generation 2.
        {
            let mono = state.storage.mono_storage();
            mono.base
                .get_connection()
                .execute_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    "INSERT INTO github_sync_cursor \
                         (binding_id, path, remote, last_pushed, generation, state, park_reason, in_flight_new_oid, in_flight_remote_old) \
                     VALUES ('core', '/project/core', 'acme/core', $1, 2, 'parked', 'remote_diverged', $2, $1)",
                    [oid_old.clone().into(), oid_other.clone().into()],
                ))
                .await
                .unwrap();
        }
        let cursor_storage =
            GithubSyncCursorStorage::new(state.storage.mono_storage().base.clone());

        struct RecordingSink(Arc<Mutex<Vec<OperatorAuditRecord>>>);
        impl OperatorAuditSink for RecordingSink {
            fn record(&self, event: &OperatorAuditRecord) -> Result<(), GithubSyncOperatorError> {
                self.0.lock().unwrap().push(event.clone());
                Ok(())
            }
        }
        struct FailingSink;
        impl OperatorAuditSink for FailingSink {
            fn record(&self, _event: &OperatorAuditRecord) -> Result<(), GithubSyncOperatorError> {
                Err(GithubSyncOperatorError::AuditUnavailable)
            }
        }

        // Mismatched revalidated tips (`remote != local`) -> 409 precondition_mismatch, zero audit/CAS.
        let recorded = Arc::new(Mutex::new(Vec::new()));
        let rec_sink = RecordingSink(Arc::clone(&recorded));
        let mismatch_req = OperatorExpectedTipsRequest {
            expected_remote_tip: oid_other.clone(),
            expected_local_oid: oid_aligned.clone(),
            expected_generation: Some(2),
        };
        let err = execute_operator_cursor_reset_with_revalidator(
            &state.storage,
            &bearer_headers("ox17-secret-reset-core"),
            "core",
            &mismatch_req,
            |pre| {
                let r = oid_other.clone();
                let l = oid_aligned.clone();
                async move {
                    Ok(RevalidatedOperatorTips {
                        preflight: pre,
                        fresh_remote_tip: r,
                        fresh_local_main_oid: l,
                    })
                }
            },
            &rec_sink,
        )
        .await
        .expect_err("unequal tips must fail closed");
        assert_eq!(
            err,
            GithubSyncOperatorError::Conflict(GithubSyncOperatorConflictKind::PreconditionMismatch)
        );
        assert!(recorded.lock().unwrap().is_empty());

        // AC-5: audit sink failure returns 500 `audit_unavailable` and does NOT invoke CAS.
        let valid_req = OperatorExpectedTipsRequest {
            expected_remote_tip: oid_aligned.clone(),
            expected_local_oid: oid_aligned.clone(),
            expected_generation: Some(2),
        };
        let err = execute_operator_cursor_reset_with_revalidator(
            &state.storage,
            &bearer_headers("ox17-secret-reset-core"),
            "core",
            &valid_req,
            |pre| {
                let tip = oid_aligned.clone();
                async move {
                    Ok(RevalidatedOperatorTips {
                        preflight: pre,
                        fresh_remote_tip: tip.clone(),
                        fresh_local_main_oid: tip,
                    })
                }
            },
            &FailingSink,
        )
        .await
        .expect_err("audit failure must fail closed");
        assert_eq!(err, GithubSyncOperatorError::AuditUnavailable);
        let cur_still_parked = cursor_storage.get_cursor("core").await.unwrap().unwrap();
        assert_eq!(cur_still_parked.state, "parked");
        assert_eq!(cur_still_parked.generation, 2);
        assert_eq!(
            cur_still_parked.last_pushed.as_deref(),
            Some(oid_old.as_str())
        );

        // AC-8: concurrent CAS contention (generation bumps 2 -> 3 right before CAS) -> 409 cursor_cas_conflict.
        let cs_race = cursor_storage.clone();
        let oid_aligned_race = oid_aligned.clone();
        let race_err = execute_operator_cursor_reset_with_revalidator(
            &state.storage,
            &bearer_headers("ox17-secret-reset-core"),
            "core",
            &valid_req,
            move |pre| {
                let tip = oid_aligned_race.clone();
                async move {
                    // Simulate concurrent generation change after preflight/revalidation!
                    cs_race
                        .park_binding("core", 2, "concurrent_park")
                        .await
                        .expect("concurrent bump");
                    Ok(RevalidatedOperatorTips {
                        preflight: pre,
                        fresh_remote_tip: tip.clone(),
                        fresh_local_main_oid: tip,
                    })
                }
            },
            &rec_sink,
        )
        .await
        .expect_err("concurrent CAS conflict must return 409");
        assert_eq!(
            race_err,
            GithubSyncOperatorError::Conflict(GithubSyncOperatorConflictKind::CursorCasConflict)
        );
        let cur_after_race = cursor_storage.get_cursor("core").await.unwrap().unwrap();
        assert_eq!(cur_after_race.state, "parked");
        assert_eq!(cur_after_race.generation, 3);
        assert_eq!(
            cur_after_race.last_pushed.as_deref(),
            Some(oid_old.as_str())
        );

        // AC-5/AC-7: valid parked + matching tips at generation 3 succeeds with named audit + CAS.
        recorded.lock().unwrap().clear();
        let ok_req = OperatorExpectedTipsRequest {
            expected_remote_tip: oid_aligned.clone(),
            expected_local_oid: oid_aligned.clone(),
            expected_generation: Some(3),
        };
        let (status, dto) = execute_operator_cursor_reset_with_revalidator(
            &state.storage,
            &bearer_headers("ox17-secret-reset-core"),
            "core",
            &ok_req,
            |pre| {
                let tip = oid_aligned.clone();
                async move {
                    Ok(RevalidatedOperatorTips {
                        preflight: pre,
                        fresh_remote_tip: tip.clone(),
                        fresh_local_main_oid: tip,
                    })
                }
            },
            &rec_sink,
        )
        .await
        .expect("cursor_reset succeeds");
        assert_eq!(status, StatusCode::OK);
        assert_eq!(dto.binding_id, "core");
        assert_eq!(dto.state, GithubSyncBindingState::Idle);
        assert_eq!(dto.last_pushed, oid_aligned);
        assert_eq!(dto.generation, 4);
        assert_eq!(dto.outcome, "cursor_reset");

        {
            let audit_events = recorded.lock().unwrap();
            assert_eq!(audit_events.len(), 1);
            assert_eq!(audit_events[0].actor_name(), "ops-reset-core");
            assert_eq!(audit_events[0].binding_id(), "core");
            assert_eq!(
                audit_events[0].action(),
                GithubSyncOperatorAction::CursorReset
            );
            assert_eq!(audit_events[0].outcome_code().as_str(), "cursor_reset");
        }

        let cur_final = cursor_storage.get_cursor("core").await.unwrap().unwrap();
        assert_eq!(cur_final.state, "idle");
        assert_eq!(cur_final.park_reason, None);
        assert_eq!(cur_final.last_pushed.as_deref(), Some(oid_aligned.as_str()));
        assert_eq!(cur_final.in_flight_new_oid, None);
        assert_eq!(cur_final.in_flight_remote_old, None);
        assert_eq!(cur_final.generation, 4);
    }

    /// `OX-18` VER-2 (AC-1..AC-3):
    /// - OpenAPI documents `POST /api/v1/github-sync/bindings/{id}/force` with
    ///   `OperatorExpectedTipsRequest`, `GithubSyncForceResponseDto`, and 200/401/403/404/409/500.
    /// - `cursor_reset` scope does NOT grant `force` (403); missing/unknown token -> 401;
    ///   unknown binding -> 404.
    /// - Non-third-OID tips (`remote == local` or `remote == last_pushed`) -> 409 without
    ///   auditing or calling `OX-79`.
    /// - Audit sink failure -> 500 `audit_unavailable` without calling `OX-79`.
    /// - `OX-79` `RefNg` -> 409 `precondition_mismatch`, `Timeout` -> 500 `internal_error`,
    ///   `CasConflict` -> 409 `cursor_cas_conflict`, `Converged` -> 200 with named `forced` audit.
    #[tokio::test]
    async fn force_openapi_and_error_projection() {
        use std::sync::{
            Arc, Mutex,
            atomic::{AtomicUsize, Ordering},
        };

        use axum::{
            body::Body,
            http::{Request, header::CONTENT_TYPE},
        };
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        use tower::ServiceExt;
        use utoipa::OpenApi;

        use super::{
            ForceConvergenceOutcome, ForceExecutionResult, ForceReportFailureKind,
            GithubSyncBindingState, OperatorAuditRecord, OperatorAuditSink,
            OperatorExpectedTipsRequest, RevalidatedOperatorTips,
            execute_operator_force_with_hooks, routers,
        };
        use crate::{
            api::api_doc::ApiDoc,
            ceres::github_sync::send_pack::ForceReportOutcome,
            common::errors::{GithubSyncOperatorConflictKind, GithubSyncOperatorError},
            jupiter::storage::{
                base_storage::StorageConnector,
                github_sync_cursor::{GithubSyncCursorStorage, SyncIntentKey},
            },
        };

        // 1. OpenAPI schema check for `POST /api/v1/github-sync/bindings/{id}/force`.
        let doc = utoipa_axum::router::OpenApiRouter::with_openapi(ApiDoc::openapi())
            .nest("/api/v1", routers())
            .split_for_parts()
            .1;
        let openapi_json = serde_json::to_value(&doc).expect("serialize openapi");
        let post_op = &openapi_json["paths"]["/api/v1/github-sync/bindings/{id}/force"]["post"];
        assert!(
            post_op.is_object(),
            "POST /api/v1/github-sync/bindings/{{id}}/force must be in OpenAPI: {openapi_json}"
        );
        assert!(post_op["requestBody"].is_object());
        for code in ["200", "401", "403", "404", "409", "500"] {
            assert!(
                post_op["responses"][code].is_object(),
                "missing HTTP {code} response in force OpenAPI schema: {post_op}"
            );
        }
        assert!(openapi_json["components"]["schemas"]["GithubSyncForceResponseDto"].is_object());

        // 2. Auth / scope / unknown binding routing checks.
        let dir = tempfile::tempdir().expect("temp dir");
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            bindings: vec![
                GithubSyncBinding {
                    id: "core".to_owned(),
                    path: "/project/core".to_owned(),
                    remote: "acme/core".to_owned(),
                },
                GithubSyncBinding {
                    id: "web".to_owned(),
                    path: "/project/web".to_owned(),
                    remote: "acme/web".to_owned(),
                },
            ],
            operator_tokens: vec![
                GithubSyncOperatorToken {
                    name: "ops-force-core".to_owned(),
                    token: "ox18-secret-force-core".to_owned(),
                    bindings: vec!["core".to_owned()],
                    actions: vec!["force".to_owned()],
                },
                GithubSyncOperatorToken {
                    name: "ops-reset-only".to_owned(),
                    token: "ox18-secret-reset-only".to_owned(),
                    bindings: vec!["*".to_owned()],
                    actions: vec!["status".to_owned(), "cursor_reset".to_owned()],
                },
                GithubSyncOperatorToken {
                    name: "ops-wildcard-force".to_owned(),
                    token: "ox18-secret-wildcard-force".to_owned(),
                    bindings: vec!["*".to_owned()],
                    actions: vec!["force".to_owned()],
                },
            ],
            ..GithubSyncConfig::default()
        };

        let state = build_test_api_state(dir.path(), sync_cfg).await;
        let app = utoipa_axum::router::OpenApiRouter::new()
            .nest("/api/v1", routers())
            .with_state(state.clone())
            .split_for_parts()
            .0;

        let oid_last = "1".repeat(40);
        let oid_third = "2".repeat(40);
        let oid_local = "3".repeat(40);
        let req_bytes = serde_json::to_vec(&OperatorExpectedTipsRequest {
            expected_remote_tip: oid_third.clone(),
            expected_local_oid: oid_local.clone(),
            expected_generation: Some(2),
        })
        .unwrap();

        // 401 missing token.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/core/force")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from("{}"))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);

        // AC-1: `cursor_reset` scope does NOT grant `force` -> 403.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/core/force")
                    .header(AUTHORIZATION, "Bearer ox18-secret-reset-only")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from(req_bytes.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);

        // 403 wrong binding scope.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/web/force")
                    .header(AUTHORIZATION, "Bearer ox18-secret-force-core")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from(req_bytes.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);

        // 404 unknown binding ID.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/github-sync/bindings/no-such/force")
                    .header(AUTHORIZATION, "Bearer ox18-secret-wildcard-force")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from(req_bytes))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::NOT_FOUND);

        // Seed parked cursor on `core` with `last_pushed = oid_last`, generation 2.
        {
            let mono = state.storage.mono_storage();
            mono.base
                .get_connection()
                .execute_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    "INSERT INTO github_sync_cursor \
                         (binding_id, path, remote, last_pushed, generation, state, park_reason) \
                     VALUES ('core', '/project/core', 'acme/core', $1, 2, 'parked', 'remote_diverged')",
                    [oid_last.clone().into()],
                ))
                .await
                .unwrap();
        }
        let cursor_storage =
            GithubSyncCursorStorage::new(state.storage.mono_storage().base.clone());

        struct RecordingSink(Arc<Mutex<Vec<OperatorAuditRecord>>>);
        impl OperatorAuditSink for RecordingSink {
            fn record(&self, event: &OperatorAuditRecord) -> Result<(), GithubSyncOperatorError> {
                self.0.lock().unwrap().push(event.clone());
                Ok(())
            }
        }
        struct FailingSink;
        impl OperatorAuditSink for FailingSink {
            fn record(&self, _event: &OperatorAuditRecord) -> Result<(), GithubSyncOperatorError> {
                Err(GithubSyncOperatorError::AuditUnavailable)
            }
        }

        let exec_calls = Arc::new(AtomicUsize::new(0));
        let recorded = Arc::new(Mutex::new(Vec::new()));
        let rec_sink = RecordingSink(Arc::clone(&recorded));

        // AC-2: `remote == local` (not third OID) -> 409 without auditing or calling OX-79!
        let eq_req = OperatorExpectedTipsRequest {
            expected_remote_tip: oid_local.clone(),
            expected_local_oid: oid_local.clone(),
            expected_generation: Some(2),
        };
        let calls_eq = Arc::clone(&exec_calls);
        let err = execute_operator_force_with_hooks(
            &state.storage,
            &bearer_headers("ox18-secret-force-core"),
            "core",
            &eq_req,
            |pre| {
                let tip = oid_local.clone();
                async move {
                    Ok(RevalidatedOperatorTips {
                        preflight: pre,
                        fresh_remote_tip: tip.clone(),
                        fresh_local_main_oid: tip,
                    })
                }
            },
            move |_| async move {
                calls_eq.fetch_add(1, Ordering::SeqCst);
                unreachable!("must not call OX-79 when remote == local")
            },
            &rec_sink,
        )
        .await
        .expect_err("equal tips rejected");
        assert_eq!(
            err,
            GithubSyncOperatorError::Conflict(GithubSyncOperatorConflictKind::PreconditionMismatch)
        );
        assert_eq!(exec_calls.load(Ordering::SeqCst), 0);
        assert!(recorded.lock().unwrap().is_empty());

        // AC-2: `remote == last_pushed` (not third OID) -> 409 without auditing or calling OX-79!
        let last_req = OperatorExpectedTipsRequest {
            expected_remote_tip: oid_last.clone(),
            expected_local_oid: oid_local.clone(),
            expected_generation: Some(2),
        };
        let calls_last = Arc::clone(&exec_calls);
        let err = execute_operator_force_with_hooks(
            &state.storage,
            &bearer_headers("ox18-secret-force-core"),
            "core",
            &last_req,
            |pre| {
                let r = oid_last.clone();
                let l = oid_local.clone();
                async move {
                    Ok(RevalidatedOperatorTips {
                        preflight: pre,
                        fresh_remote_tip: r,
                        fresh_local_main_oid: l,
                    })
                }
            },
            move |_| async move {
                calls_last.fetch_add(1, Ordering::SeqCst);
                unreachable!("must not call OX-79 when remote == last_pushed")
            },
            &rec_sink,
        )
        .await
        .expect_err("remote == last_pushed rejected");
        assert_eq!(
            err,
            GithubSyncOperatorError::Conflict(GithubSyncOperatorConflictKind::PreconditionMismatch)
        );
        assert_eq!(exec_calls.load(Ordering::SeqCst), 0);

        // AC-3: Audit failure fails closed (500 `audit_unavailable`) and NEVER calls OX-79!
        let valid_req = OperatorExpectedTipsRequest {
            expected_remote_tip: oid_third.clone(),
            expected_local_oid: oid_local.clone(),
            expected_generation: Some(2),
        };
        let calls_audit = Arc::clone(&exec_calls);
        let err = execute_operator_force_with_hooks(
            &state.storage,
            &bearer_headers("ox18-secret-force-core"),
            "core",
            &valid_req,
            |pre| {
                let r = oid_third.clone();
                let l = oid_local.clone();
                async move {
                    Ok(RevalidatedOperatorTips {
                        preflight: pre,
                        fresh_remote_tip: r,
                        fresh_local_main_oid: l,
                    })
                }
            },
            move |_| async move {
                calls_audit.fetch_add(1, Ordering::SeqCst);
                unreachable!("must not call OX-79 when audit fails")
            },
            &FailingSink,
        )
        .await
        .expect_err("audit failure must block send");
        assert_eq!(err, GithubSyncOperatorError::AuditUnavailable);
        assert_eq!(exec_calls.load(Ordering::SeqCst), 0);

        // Error projection: `RefNg` -> 409, `Timeout` -> 500, `CasConflict` -> 409.
        for (conv, expected_err) in [
            (
                ForceConvergenceOutcome::PreservedParked {
                    failure_kind: ForceReportFailureKind::RefNg,
                },
                GithubSyncOperatorError::Conflict(
                    GithubSyncOperatorConflictKind::PreconditionMismatch,
                ),
            ),
            (
                ForceConvergenceOutcome::PreservedParked {
                    failure_kind: ForceReportFailureKind::Timeout,
                },
                GithubSyncOperatorError::Internal,
            ),
            (
                ForceConvergenceOutcome::CasConflict {
                    reason: "generation changed".to_owned(),
                },
                GithubSyncOperatorError::Conflict(
                    GithubSyncOperatorConflictKind::CursorCasConflict,
                ),
            ),
        ] {
            let r_c = oid_third.clone();
            let l_c = oid_local.clone();
            let err = execute_operator_force_with_hooks(
                &state.storage,
                &bearer_headers("ox18-secret-force-core"),
                "core",
                &valid_req,
                |pre| async move {
                    Ok(RevalidatedOperatorTips {
                        preflight: pre,
                        fresh_remote_tip: r_c,
                        fresh_local_main_oid: l_c,
                    })
                },
                move |vf| async move {
                    Ok(ForceExecutionResult {
                        intent_key: vf.idempotency_key().clone(),
                        intent_id: 1,
                        report_outcome: ForceReportOutcome::Failure {
                            kind: ForceReportFailureKind::RefNg,
                        },
                        convergence: conv,
                    })
                },
                &rec_sink,
            )
            .await
            .expect_err("non-converged outcome projects error");
            assert_eq!(err, expected_err);
        }

        // Happy path: third-OID `ValidatedForce` emits named `forced` audit and returns 200 DTO.
        recorded.lock().unwrap().clear();
        let cs_ok = cursor_storage.clone();
        let r_ok = oid_third.clone();
        let l_ok = oid_local.clone();
        let (status, dto) = execute_operator_force_with_hooks(
            &state.storage,
            &bearer_headers("ox18-secret-force-core"),
            "core",
            &valid_req,
            |pre| async move {
                Ok(RevalidatedOperatorTips {
                    preflight: pre,
                    fresh_remote_tip: r_ok,
                    fresh_local_main_oid: l_ok,
                })
            },
            move |vf| async move {
                let updated = cs_ok
                    .complete_force_push_cas(
                        vf.binding_id(),
                        vf.observed_generation(),
                        vf.expected_remote_tip(),
                        vf.expected_local_oid(),
                    )
                    .await
                    .unwrap();
                Ok(ForceExecutionResult {
                    intent_key: SyncIntentKey {
                        binding_id: vf.binding_id().to_owned(),
                        remote: vf.remote().to_owned(),
                        local_oid: vf.expected_local_oid().to_owned(),
                        remote_old: vf.expected_remote_tip().to_owned(),
                    },
                    intent_id: 42,
                    report_outcome: ForceReportOutcome::Success,
                    convergence: ForceConvergenceOutcome::Converged {
                        cursor: Box::new(updated),
                    },
                })
            },
            &rec_sink,
        )
        .await
        .expect("force succeeds");
        assert_eq!(status, StatusCode::OK);
        assert_eq!(dto.binding_id, "core");
        assert_eq!(dto.state, GithubSyncBindingState::Idle);
        assert_eq!(dto.last_pushed, oid_local);
        assert_eq!(dto.generation, 3);
        assert_eq!(dto.outcome, "forced");

        let events = recorded.lock().unwrap();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].actor_name(), "ops-force-core");
        assert_eq!(events[0].action(), GithubSyncOperatorAction::Force);
        assert_eq!(events[0].outcome_code().as_str(), "forced");
    }

    /// `OX-109` VER-1 (AC-1..AC-3):
    /// `project_binding_cursor_status` projects persisted `last_pushed`,
    /// `in_flight_new_oid`, and `generation` from the exact same Postgres cursor
    /// snapshot read by write-command CAS (`verify_parked_generation`).
    #[tokio::test]
    async fn status_cursor_projection_values() {
        use sea_orm::{ConnectionTrait, DbBackend, Statement};

        use super::{GithubSyncCursorStatusDto, project_binding_cursor_status};
        use crate::jupiter::storage::{
            base_storage::StorageConnector, github_sync_cursor::GithubSyncCursorStorage,
        };

        let dir = tempfile::tempdir().expect("temp dir");
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            bindings: vec![GithubSyncBinding {
                id: "core".to_owned(),
                path: "/project/core".to_owned(),
                remote: "acme/core".to_owned(),
            }],
            ..GithubSyncConfig::default()
        };
        let state = build_test_api_state(dir.path(), sync_cfg).await;
        let oid_last = "a".repeat(40);
        let oid_inflight = "b".repeat(40);
        {
            let mono = state.storage.mono_storage();
            mono.base
                .get_connection()
                .execute_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    "INSERT INTO github_sync_cursor \
                         (binding_id, path, remote, last_pushed, generation, state, park_reason, in_flight_new_oid, in_flight_remote_old, in_flight_outbox_row_id, config_identity) \
                     VALUES ('core', '/project/core', 'acme/core', $1, 7, 'parked', 'operator_abort', $2, $1, 99, 'cfg-secret-digest')",
                    [oid_last.clone().into(), oid_inflight.clone().into()],
                ))
                .await
                .unwrap();
        }

        let cursor_storage =
            GithubSyncCursorStorage::new(state.storage.mono_storage().base.clone());
        let snap = cursor_storage
            .get_cursor("core")
            .await
            .unwrap()
            .expect("cursor row");
        // Verify generation matches the exact same snapshot seen by write-command CAS preflight.
        let cas_snap = cursor_storage
            .verify_parked_generation("core", snap.generation)
            .await
            .expect("same cursor snapshot generation");
        assert_eq!(cas_snap.generation, 7);

        let dto = project_binding_cursor_status(Some(&snap));
        assert_eq!(
            dto,
            GithubSyncCursorStatusDto {
                last_pushed: Some(oid_last),
                in_flight_new_oid: Some(oid_inflight),
                generation: 7,
            }
        );
    }

    /// `OX-109` VER-2 (AC-2, AC-4):
    /// Absent cursor / absent in-flight intent yields `None` for nullable fields,
    /// and serialized JSON obeys the strict 3-field allowlist without leaking
    /// raw cursor model fields, config_identity, park_reason, or secrets.
    #[test]
    fn status_cursor_projection_nullable_and_safe() {
        use chrono::Utc;

        use super::{GithubSyncCursorStatusDto, project_binding_cursor_status};
        use crate::callisto::github_sync_cursor;

        // Absent cursor -> null OIDs and generation 0.
        let empty = project_binding_cursor_status(None);
        assert_eq!(
            empty,
            GithubSyncCursorStatusDto {
                last_pushed: None,
                in_flight_new_oid: None,
                generation: 0,
            }
        );

        // Cursor without in-flight intent -> `in_flight_new_oid` is `None`.
        let oid_last = "c".repeat(40);
        let raw_cursor = github_sync_cursor::Model {
            binding_id: "core".to_owned(),
            path: "/project/core".to_owned(),
            remote: "acme/core".to_owned(),
            last_pushed: Some(oid_last.clone()),
            generation: 11,
            state: "parked".to_owned(),
            park_reason: Some("fatal: remote stderr token=ghp_secret_leak".to_owned()),
            config_identity: Some("internal-config-identity-hash".to_owned()),
            in_flight_new_oid: None,
            in_flight_remote_old: Some("d".repeat(40)),
            in_flight_outbox_row_id: Some(777),
            updated_at: Utc::now().fixed_offset(),
        };
        let projected = project_binding_cursor_status(Some(&raw_cursor));
        assert_eq!(projected.last_pushed.as_deref(), Some(oid_last.as_str()));
        assert_eq!(projected.in_flight_new_oid, None);
        assert_eq!(projected.generation, 11);

        let json_val = serde_json::to_value(&projected).expect("serialize dto");
        let mut keys: Vec<&str> = json_val
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        keys.sort_unstable();
        assert_eq!(
            keys,
            vec!["generation", "in_flight_new_oid", "last_pushed"],
            "AC-4: closed field allowlist must reject raw cursor fields: {json_val}"
        );
        let json_text = json_val.to_string();
        assert!(!json_text.contains("ghp_secret_leak"));
        assert!(!json_text.contains("internal-config-identity-hash"));
        assert!(!json_text.contains("777"));
        assert!(!json_text.contains("/project/core"));
    }

    /// `OX-53` VER-1 (AC-1, AC-3):
    /// - HTTP `GET /api/v1/github-sync/bindings/{id}/status` with `status` scope
    ///   returns the `OX-109` `cursor` DTO (`last_pushed`, `in_flight_new_oid`,
    ///   `generation`) without altering `OX-37` auth (401/403 preserved).
    /// - Assembling the cursor fields triggers ZERO SSH requests (configured with
    ///   unreachable `127.0.0.1:1` host) and ZERO cursor row mutations.
    #[tokio::test]
    async fn status_ai_cursor_http_shape() {
        use axum::{body::Body, http::Request};
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        use tower::ServiceExt;

        use super::routers;
        use crate::jupiter::storage::{
            base_storage::StorageConnector, github_sync_cursor::GithubSyncCursorStorage,
        };

        let dir = tempfile::tempdir().expect("temp dir");
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            // Unreachable SSH endpoint proves GET status performs zero SSH calls.
            ssh_host: "127.0.0.1:1".to_owned(),
            bindings: vec![GithubSyncBinding {
                id: "core".to_owned(),
                path: "/project/core".to_owned(),
                remote: "acme/core".to_owned(),
            }],
            operator_tokens: vec![
                GithubSyncOperatorToken {
                    name: "ai-ops-status".to_owned(),
                    token: "ox53-secret-status".to_owned(),
                    bindings: vec!["core".to_owned()],
                    actions: vec!["status".to_owned()],
                },
                GithubSyncOperatorToken {
                    name: "ai-ops-reset-only".to_owned(),
                    token: "ox53-secret-reset-only".to_owned(),
                    bindings: vec!["core".to_owned()],
                    actions: vec!["cursor_reset".to_owned()],
                },
            ],
            ..GithubSyncConfig::default()
        };

        let state = build_test_api_state(dir.path(), sync_cfg).await;
        let app = utoipa_axum::router::OpenApiRouter::new()
            .nest("/api/v1", routers())
            .with_state(state.clone())
            .split_for_parts()
            .0;

        // Auth unchanged: missing token -> 401; non-`status` scope -> 403.
        let r401 = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/core/status")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r401.status(), StatusCode::UNAUTHORIZED);
        let r403 = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/core/status")
                    .header(AUTHORIZATION, "Bearer ox53-secret-reset-only")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r403.status(), StatusCode::FORBIDDEN);

        // Seed parked cursor with `last_pushed`, `in_flight_new_oid`, and `generation = 9`.
        let oid_last = "1".repeat(40);
        let oid_inflight = "2".repeat(40);
        {
            let mono = state.storage.mono_storage();
            mono.base
                .get_connection()
                .execute_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    "INSERT INTO github_sync_cursor \
                         (binding_id, path, remote, last_pushed, generation, state, park_reason, in_flight_new_oid, in_flight_remote_old, config_identity) \
                     VALUES ('core', '/project/core', 'acme/core', $1, 9, 'parked', 'operator_abort', $2, $1, 'secret-cfg-id')",
                    [oid_last.clone().into(), oid_inflight.clone().into()],
                ))
                .await
                .unwrap();
        }
        let cursor_storage =
            GithubSyncCursorStorage::new(state.storage.mono_storage().base.clone());
        let cursor_before = cursor_storage.get_cursor("core").await.unwrap().unwrap();

        let resp = app
            .oneshot(
                Request::builder()
                    .uri("/api/v1/github-sync/bindings/core/status")
                    .header(AUTHORIZATION, "Bearer ox53-secret-status")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let bytes = axum::body::to_bytes(resp.into_body(), usize::MAX)
            .await
            .unwrap();
        let text = String::from_utf8(bytes.to_vec()).unwrap();
        assert!(!text.contains("secret-cfg-id"));
        assert!(!text.contains("ox53-secret-status"));

        let body: serde_json::Value = serde_json::from_str(&text).unwrap();
        assert_eq!(body["binding_id"], "core");
        assert_eq!(body["state"], "parked");
        assert_eq!(body["reason"], "operator_abort");
        assert_eq!(body["cursor"]["last_pushed"], oid_last);
        assert_eq!(body["cursor"]["in_flight_new_oid"], oid_inflight);
        assert_eq!(body["cursor"]["generation"], 9);

        let mut cursor_keys: Vec<&str> = body["cursor"]
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        cursor_keys.sort_unstable();
        assert_eq!(
            cursor_keys,
            vec!["generation", "in_flight_new_oid", "last_pushed"]
        );

        // AC-3: zero cursor mutation.
        let cursor_after = cursor_storage.get_cursor("core").await.unwrap().unwrap();
        assert_eq!(cursor_before, cursor_after);
    }

    /// `OX-53` VER-2 (AC-2):
    /// OpenAPI `GithubSyncStatusResponseDto.properties.cursor` reuses the exact
    /// named `OX-109` `GithubSyncCursorStatusDto` component schema.
    #[test]
    fn status_ai_cursor_openapi_shape() {
        use utoipa::OpenApi;

        let doc = utoipa_axum::router::OpenApiRouter::with_openapi(
            crate::api::api_doc::ApiDoc::openapi(),
        )
        .nest("/api/v1", super::routers())
        .split_for_parts()
        .1;
        let json = serde_json::to_value(&doc).expect("serialize openapi");
        let status_schema = &json["components"]["schemas"]["GithubSyncStatusResponseDto"];
        let cursor_prop = &status_schema["properties"]["cursor"];
        assert_eq!(
            cursor_prop["$ref"], "#/components/schemas/GithubSyncCursorStatusDto",
            "status response OpenAPI must reuse named OX-109 GithubSyncCursorStatusDto schema: {status_schema}"
        );
        let cursor_schema = &json["components"]["schemas"]["GithubSyncCursorStatusDto"];
        let props = cursor_schema["properties"]
            .as_object()
            .expect("GithubSyncCursorStatusDto properties");
        let mut keys: Vec<&str> = props.keys().map(String::as_str).collect();
        keys.sort_unstable();
        assert_eq!(
            keys,
            vec!["generation", "in_flight_new_oid", "last_pushed"],
            "named cursor status schema must remain closed: {cursor_schema}"
        );
    }

    /// `OX-113` VER-1 (AC-1..AC-5):
    /// Table-driven verification of operator `abort` event eligibility across
    /// committed CAS generation, idempotent parked/disabled/idle 200s, stale
    /// generation CAS failure, and transaction rollback.
    #[test]
    fn operator_abort_event_eligibility() {
        use super::{
            AbortCommitResult, CommittedAbortTransition, classify_operator_abort_event_eligibility,
        };

        let cases: [(AbortCommitResult, Option<CommittedAbortTransition>); 7] = [
            (
                AbortCommitResult::Committed { generation: 1 },
                Some(CommittedAbortTransition { generation: 1 }),
            ),
            (
                AbortCommitResult::Committed { generation: 42 },
                Some(CommittedAbortTransition { generation: 42 }),
            ),
            (AbortCommitResult::IdempotentParked, None),
            (AbortCommitResult::IdempotentDisabled, None),
            (AbortCommitResult::IdempotentIdle, None),
            (AbortCommitResult::StaleGenerationCasFailed, None),
            (AbortCommitResult::RolledBack, None),
        ];

        for (input, expected) in cases {
            assert_eq!(
                classify_operator_abort_event_eligibility(&input),
                expected,
                "eligibility mismatch for {input:?}"
            );
        }
    }

    /// `OX-113` VER-2 (AC-6):
    /// Compile-time function-pointer assertion proving the classifier accepts
    /// only an immutable `&AbortCommitResult` and returns a pure
    /// `Option<CommittedAbortTransition>` with no emitter/cursor/outbox handles.
    #[test]
    fn operator_abort_eligibility_type_boundary() {
        use super::{
            AbortCommitResult, CommittedAbortTransition, classify_operator_abort_event_eligibility,
        };

        let classifier: fn(&AbortCommitResult) -> Option<CommittedAbortTransition> =
            classify_operator_abort_event_eligibility;
        assert_eq!(
            classifier(&AbortCommitResult::Committed { generation: 9 }),
            Some(CommittedAbortTransition { generation: 9 })
        );
        assert_eq!(classifier(&AbortCommitResult::IdempotentParked), None);
    }

    /// `OX-114` VER-1 (AC-5, AC-6):
    /// - `OX-106` `ForceReportOutcome::Success` + committed cursor CAS maps to
    ///   `Some(CommittedOperatorPushTransition { generation })`.
    /// - Every `OX-106` `ForceReportOutcome::Failure(_)` variant (`RefNg`,
    ///   `UnpackFailed`, `Timeout`, `NonZeroExit`, `ExitSignal`,
    ///   `MissingExitStatus`, `IncompleteOrDisconnect`) maps to `None` directly
    ///   without re-parsing wire output.
    #[test]
    fn operator_event_eligibility_force_results() {
        use super::{
            CommittedOperatorPushTransition, ForceReportFailureKind, ForceReportOutcome,
            OperatorForceOrResetOutcome, classify_operator_force_or_reset_event_eligibility,
        };

        // Compile-time pure classifier boundary.
        let classifier: fn(
            &OperatorForceOrResetOutcome,
        ) -> Option<CommittedOperatorPushTransition> =
            classify_operator_force_or_reset_event_eligibility;

        // AC-6: OX-106 Success + committed cursor CAS -> Some(committed transition).
        assert_eq!(
            classifier(&OperatorForceOrResetOutcome::ForceCommitted {
                report: ForceReportOutcome::Success,
                generation: 17,
            }),
            Some(CommittedOperatorPushTransition { generation: 17 })
        );

        // AC-5: Every OX-106 Failure variant -> None (both via ForceReportFailed
        // and defensively even if paired with ForceCommitted).
        let failures = [
            ForceReportFailureKind::RefNg,
            ForceReportFailureKind::UnpackFailed,
            ForceReportFailureKind::Timeout,
            ForceReportFailureKind::NonZeroExit { exit_code: 1 },
            ForceReportFailureKind::ExitSignal,
            ForceReportFailureKind::MissingExitStatus,
            ForceReportFailureKind::IncompleteOrDisconnect,
        ];
        for kind in failures {
            assert_eq!(
                classifier(&OperatorForceOrResetOutcome::ForceReportFailed(
                    ForceReportOutcome::Failure { kind }
                )),
                None,
                "OX-106 failure {kind:?} must map to None"
            );
            assert_eq!(
                classifier(&OperatorForceOrResetOutcome::ForceCommitted {
                    report: ForceReportOutcome::Failure { kind },
                    generation: 17,
                }),
                None,
                "defensive ForceCommitted with OX-106 failure {kind:?} must map to None"
            );
        }
    }

    /// `OX-114` VER-2 (AC-1..AC-4):
    /// - Stale generation CAS failure -> `None`.
    /// - Stale expected tips 409 -> `None`.
    /// - Missing force scope 403 -> `None`.
    /// - `cursor-reset` 200 success -> `None`.
    #[test]
    fn operator_event_eligibility_rejections_and_reset() {
        use super::{
            OperatorForceOrResetOutcome, classify_operator_force_or_reset_event_eligibility,
        };

        assert_eq!(
            classify_operator_force_or_reset_event_eligibility(
                &OperatorForceOrResetOutcome::StaleGenerationCasFailed
            ),
            None
        );
        assert_eq!(
            classify_operator_force_or_reset_event_eligibility(
                &OperatorForceOrResetOutcome::ExpectedTipsConflict409
            ),
            None
        );
        assert_eq!(
            classify_operator_force_or_reset_event_eligibility(
                &OperatorForceOrResetOutcome::MissingForceScope403
            ),
            None
        );
        assert_eq!(
            classify_operator_force_or_reset_event_eligibility(
                &OperatorForceOrResetOutcome::CursorResetSucceeded { generation: 5 }
            ),
            None
        );
    }
}
