use std::{collections::HashMap, str::FromStr};

use axum::{
    Extension,
    extract::{FromRef, FromRequestParts, Request, State},
    middleware::Next,
    response::Response,
};
use cedar_policy::{EntityId, EntityTypeName, EntityUid};
use http::StatusCode;
use once_cell::sync::Lazy;

use crate::{
    api::{MonoApiServiceState, oauth::OptionalSessionUser},
    common::errors::{ApiError, MegaError},
    contract::policy::{
        ActionEnum,
        builder::EntitySnapshot,
        context::evaluate_additive_path_action,
        enforcement::{Enforcement, EnforcementDecision, decide},
        guard::bot_assertion::{DelegatedBotContext, RESERVED_ANONYMOUS_USER},
        scope::RequestScope,
        util::SaturnEUid,
    },
};

/// Guarded endpoints, keyed by `{method, path}`: prefix → lowercase HTTP
/// method → path pattern → action.
///
/// The method is part of the key because the same path serves different
/// actions per method — `GET /{link}/reviewers` only reads the reviewer list
/// while `POST`/`DELETE` on that same path change it. Keying on the path alone
/// collapsed those into one action, so one of them was always mapped wrong.
type EndPointConfig = HashMap<String, HashMap<String, HashMap<String, String>>>;

/// Mount point of the API router the guard protects (`http_server.rs` nests it
/// under this prefix).
const API_PREFIX: &str = "/api/v1";
static GURADED_ENDPOINTS: Lazy<EndPointConfig> = Lazy::new(|| {
    let endpoints_config_dict: &str = include_str!("guarded_endpoints.json");
    serde_json::from_str(endpoints_config_dict).unwrap_or_else(|e| {
        tracing::error!("Failed to read endpoints configuration for guard {:}", e);
        EndPointConfig::new()
    })
});

/// Resolve the guarded action for a `{method, path}` pair.
///
/// A path with no registered entry *for this method* is unprotected: an
/// unmapped operation must not inherit another method's action.
pub fn resolve_cl_action(method: &str, req_path: &str) -> Result<(ActionEnum, String), MegaError> {
    let cl_path_prefix = "/cl";
    // The guard is a route layer on the router nested under `/api/v1`
    // (`http_server.rs`), so a request arrives with that prefix while the
    // mapping is written relative to the router. Without stripping it, no
    // guarded path ever matched and every endpoint fell through as
    // unprotected.
    let req_path = req_path.strip_prefix(API_PREFIX).unwrap_or(req_path);
    // Avoid parsing request of non-CL endpoints
    if !req_path.starts_with(cl_path_prefix) {
        return Ok((ActionEnum::UnprotectedRequest, String::new()));
    }
    let path = req_path.trim_start_matches(cl_path_prefix);

    let cl_config = GURADED_ENDPOINTS.get(cl_path_prefix).ok_or_else(|| {
        MegaError::Other("No CL config found in guarded_endpoints.json".to_string())
    })?;

    let method = method.to_ascii_lowercase();
    let Some(method_config) = cl_config.get(&method) else {
        tracing::warn!("No matching CL action for {} {}", method, req_path);
        return Ok((ActionEnum::UnprotectedRequest, String::new()));
    };

    let Some((action, cl_link)) = match_operation(path, method_config) else {
        tracing::warn!("No matching CL action for {} {}", method, req_path);
        return Ok((ActionEnum::UnprotectedRequest, String::new()));
    };

    Ok((action, cl_link))
}

//TODO: Only match cl api paths for now, extend when need in the future
/// return (ActionEnum, cl_link)
fn match_operation(
    suffix: &str,
    patterns: &HashMap<String, String>,
) -> Option<(ActionEnum, String)> {
    let suffix = suffix.trim_matches('/');

    for (pattern, action) in patterns {
        let pattern_trimmed = pattern.trim_matches('/');

        if pattern_trimmed.contains("{link}") {
            let parts: Vec<&str> = pattern_trimmed.split("{link}").collect();
            if parts.len() == 2 {
                let prefix = parts[0].trim_matches('/');
                let op = parts[1].trim_matches('/');

                if (prefix.is_empty() || suffix.starts_with(prefix))
                    && (op.is_empty() || suffix.ends_with(op))
                {
                    // Bounds check: ensure suffix is long enough
                    let prefix_len = prefix.len();
                    let op_len = op.len();
                    if prefix_len + op_len > suffix.len() {
                        continue;
                    }

                    let start = if prefix.is_empty() { 0 } else { prefix_len };
                    let end = if op.is_empty() {
                        suffix.len()
                    } else {
                        suffix.len() - op_len
                    };

                    if start > end {
                        continue;
                    }

                    let cl_link = &suffix[start..end];

                    return Some((
                        ActionEnum::from(action.as_str()),
                        cl_link.trim_matches('/').to_string(),
                    ));
                }
            }
        } else if suffix == pattern_trimmed {
            return Some((ActionEnum::from(action.as_str()), String::new()));
        }
    }
    None
}

/// Principal id used when a request carries no authenticated subject.
///
/// A reserved literal rather than a plausible username (ADR-UN-06 ⑤): the old
/// `"reader"` fallback collided with a real account named `reader`, which would
/// have handed every anonymous request that account's permissions. UN-14's
/// builder refuses to let ACL input occupy this name.
pub const ANONYMOUS_PRINCIPAL_ID: &str = "__anonymous__";

/// What the guard evaluates the request against.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GuardResource {
    /// Repository path this request touches.
    Path(String),
    /// The mapping produced a CL link, but no such CL exists (or it could not
    /// be read). There is no resource to authorize against, so this is
    /// fail-closed under `enforce`.
    UnknownLink(String),
}

impl GuardResource {
    fn label(&self) -> &str {
        match self {
            Self::Path(path) => path,
            Self::UnknownLink(link) => link,
        }
    }
}

/// Resolve the repository a guarded request acts on.
///
/// A mapped endpoint carrying a CL link resolves through `get_cl(link)` to the
/// CL's real path (UN-10's unique index makes that an equality probe). Mapped
/// endpoints without a link (`/cl/labels`, `/cl/assignees`) act on the monorepo
/// root. A storage failure is treated exactly like a missing CL: the guard must
/// not fall open just because the lookup failed.
async fn resolve_guard_resource(state: &MonoApiServiceState, link: &str) -> GuardResource {
    if link.is_empty() {
        return GuardResource::Path("/".to_owned());
    }
    match state.storage.cl_storage().get_cl(link).await {
        Ok(Some(cl)) => GuardResource::Path(cl.path),
        Ok(None) => GuardResource::UnknownLink(link.to_owned()),
        Err(error) => {
            tracing::warn!(
                event = "authz_resource_lookup_failed",
                link = %link,
                error = %error,
                "CL lookup failed; treating the resource as unresolvable (fail-closed)"
            );
            GuardResource::UnknownLink(link.to_owned())
        }
    }
}

/// Pure three-state guard decision (ADR-UN-01/05, UN-08, CPS-29).
///
/// Evaluates along the canonical ancestor chain using the shared cached
/// `evaluate_additive_path_action` engine; a missing root, an unresolvable CL
/// link, or a policy engine error all count as would-deny. `shadow` allows but
/// records it.
pub fn decide_guard(
    enforcement: Enforcement,
    snapshot: &EntitySnapshot,
    principal_type: &str,
    principal_id: &str,
    action: &str,
    resource: &GuardResource,
) -> Result<(), ApiError> {
    let entity_store = snapshot.store();

    let would_deny = match resource {
        GuardResource::UnknownLink(_) => true,
        GuardResource::Path(path) => match guard_euids(principal_type, principal_id, action) {
            None => true,
            Some((principal, action_euid)) => {
                match evaluate_additive_path_action(snapshot, &principal, &action_euid, path) {
                    Ok(true) => false,
                    Ok(false) => true,
                    Err(error) => {
                        tracing::error!(
                            event = "authz_policy_engine_error",
                            error = %error,
                            "policy engine unavailable; treating as would-deny"
                        );
                        true
                    }
                }
            }
        },
    };

    if enforcement.records_would_deny() && would_deny {
        tracing::warn!(
            event = "authz_would_deny",
            principal = %principal_id,
            principal_type = %principal_type,
            action = %action,
            resource = %resource.label(),
            "would-deny recorded: this request would be denied under enforce"
        );
    }

    match decide(enforcement, would_deny, entity_store.is_empty()) {
        EnforcementDecision::Allow => Ok(()),
        EnforcementDecision::Deny => Err(authorization_denied(
            principal_id,
            action,
            MegaError::Other("not authorized for this operation".to_owned()),
        )),
    }
}

/// Single authoritative synchronous HTTP authorization entry point (ADR-CPS-02, CPS-10).
///
/// Enforces `RequestScope` first, then evaluates Cedar using the shared cached
/// `evaluate_additive_path_action` engine along the canonical ancestor chain.
/// Honors `off` / `shadow` / `enforce` states and fails closed on dirty/missing
/// snapshots, `UnknownLink`, invalid paths, or denied scope/Cedar verdicts.
pub fn authorize_http_action(
    state: &MonoApiServiceState,
    principal_type: &str,
    principal_id: &str,
    action: ActionEnum,
    resource: &GuardResource,
    scope: &RequestScope,
) -> Result<(), ApiError> {
    let enforcement =
        Enforcement::parse(&state.storage.config().cedar.enforcement).ok_or_else(|| {
            ApiError::with_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                MegaError::Other("invalid cedar.enforcement".to_owned()),
            )
        })?;

    if !enforcement.builds() {
        return Ok(());
    }

    let action_name = action.to_string();

    if state.entity_store.is_dirty() {
        if enforcement.records_would_deny() {
            tracing::warn!(
                event = "authz_would_deny",
                principal = %principal_id,
                principal_type = %principal_type,
                action = %action_name,
                resource = %resource.label(),
                reason = "store_dirty",
                "would-deny recorded: this request would be denied under enforce"
            );
        }
        return match decide(enforcement, true, true) {
            EnforcementDecision::Allow => Ok(()),
            EnforcementDecision::Deny => Err(authorization_denied(
                principal_id,
                &action_name,
                MegaError::Other("authorization store is dirty".to_owned()),
            )),
        };
    }

    let Some(snapshot) = state.entity_store.snapshot() else {
        return decide_without_snapshot(
            enforcement,
            principal_type,
            principal_id,
            &action_name,
            resource,
        );
    };

    let (would_deny, deny_reason) = match resource {
        GuardResource::UnknownLink(_) => (true, "unknown_link"),
        GuardResource::Path(path) => {
            if !scope.allows(action, path) {
                (true, "request_scope_denied")
            } else {
                match guard_euids(principal_type, principal_id, &action_name) {
                    None => (true, "invalid_euid"),
                    Some((principal, action_euid)) => {
                        match evaluate_additive_path_action(
                            &snapshot,
                            &principal,
                            &action_euid,
                            path,
                        ) {
                            Ok(true) => (false, ""),
                            Ok(false) => (true, "cedar_denied"),
                            Err(error) => {
                                tracing::error!(
                                    event = "authz_policy_engine_error",
                                    error = %error,
                                    "policy engine unavailable; treating as would-deny"
                                );
                                (true, "policy_engine_error")
                            }
                        }
                    }
                }
            }
        }
    };

    if enforcement.records_would_deny() && would_deny {
        tracing::warn!(
            event = "authz_would_deny",
            principal = %principal_id,
            principal_type = %principal_type,
            action = %action_name,
            resource = %resource.label(),
            reason = %deny_reason,
            "would-deny recorded: this request would be denied under enforce"
        );
    }

    match decide(enforcement, would_deny, snapshot.store().is_empty()) {
        EnforcementDecision::Allow => Ok(()),
        EnforcementDecision::Deny => Err(authorization_denied(
            principal_id,
            &action_name,
            MegaError::Other("not authorized for this operation".to_owned()),
        )),
    }
}

/// Decision for a request that arrives before any snapshot exists.
///
/// Nothing can be authorized, so this is a would-deny: recorded under `shadow`
/// with the same event and fields as every other one, denied under `enforce`.
fn decide_without_snapshot(
    enforcement: Enforcement,
    principal_type: &str,
    principal_id: &str,
    action: &str,
    resource: &GuardResource,
) -> Result<(), ApiError> {
    if enforcement.records_would_deny() {
        tracing::warn!(
            event = "authz_would_deny",
            principal = %principal_id,
            principal_type = %principal_type,
            action = %action,
            resource = %resource.label(),
            reason = "store_not_built",
            "would-deny recorded: this request would be denied under enforce"
        );
    }

    match decide(enforcement, true, true) {
        EnforcementDecision::Allow => Ok(()),
        EnforcementDecision::Deny => Err(authorization_denied(
            principal_id,
            action,
            MegaError::Other("authorization store not built".to_owned()),
        )),
    }
}

/// Check the scope and every member against one live ACL snapshot.
/// Other HTTP routes retain additive ancestor semantics.
pub(crate) fn snapshot_reader_allowed(
    state: &MonoApiServiceState,
    username: &str,
    scope: &RequestScope,
    paths: &[String],
) -> bool {
    use crate::contract::policy::context::evaluate_nearest_path_action;

    let action = ActionEnum::ViewRepo;
    let Some((principal, action_id)) = guard_euids("User", username, &action.to_string()) else {
        return false;
    };
    let Some(snapshot) = state.entity_store.snapshot() else {
        return false;
    };
    !state.entity_store.is_dirty()
        && !paths.is_empty()
        && paths.iter().all(|path| {
            scope.allows(action, path)
                && matches!(
                    evaluate_nearest_path_action(&snapshot, &principal, &action_id, path),
                    Ok(true)
                )
        })
}

/// Build the Cedar principal/action ids, or `None` when either is not a valid
/// entity id (which the caller treats as would-deny rather than as an allow).
fn guard_euids(
    principal_type: &str,
    principal_id: &str,
    action: &str,
) -> Option<(SaturnEUid, SaturnEUid)> {
    let principal_type = EntityTypeName::from_str(principal_type).ok()?;
    let principal_id = EntityId::from_str(principal_id).ok()?;
    let action_type = EntityTypeName::from_str("Action").ok()?;
    let action_id = EntityId::from_str(action).ok()?;
    Some((
        SaturnEUid::from(EntityUid::from_type_name_and_id(
            principal_type,
            principal_id,
        )),
        SaturnEUid::from(EntityUid::from_type_name_and_id(action_type, action_id)),
    ))
}

/// An authorization denial is **403, not 401** (UN-23).
///
/// The two mean different things to a client: 401 says "authenticate", 403 says
/// "you are known and still may not do this". The guard has already resolved a
/// principal by the time it evaluates policy, so 401 would be a lie — and the
/// protected operations declare 403 in their OpenAPI responses.
fn authorization_denied(principal_id: &str, action: &str, error: MegaError) -> ApiError {
    tracing::debug!("Authorization failed for {}: {}", principal_id, action);
    ApiError::with_status(
        StatusCode::FORBIDDEN,
        MegaError::Other(format!("Guard Authorization failed: {}", error)),
    )
}

/// The guard's authorization principal (UN-22).
///
/// The subject comes from the request-scoped browser session resolution, so the
/// guard and the downstream handler extractors always agree: they used to
/// resolve independently, and could observe different subjects for one request
/// if the session expired in between. An anonymous request is a principal, not
/// a rejection — whether it is allowed is the policy's decision, not this
/// function's.
pub(crate) async fn guard_principal<S>(
    parts: &mut http::request::Parts,
    state: &S,
) -> (String, String)
where
    crate::api::oauth::api_store::BrowserSessionStore: FromRef<S>,
    S: Send + Sync,
{
    let OptionalSessionUser(user) = OptionalSessionUser::from_request_parts(parts, state)
        .await
        .unwrap_or(OptionalSessionUser(None));
    match user {
        Some(user) => ("User".to_string(), user.username),
        None => ("User".to_string(), ANONYMOUS_PRINCIPAL_ID.to_string()),
    }
}

/// Single authoritative pure-synchronous three-way intersection evaluator for
/// delegated service-principal bots (`ADR-SPB-02`, `SPB-11`).
///
/// Permits `action` on `target_path` **if and only if** all three independent
/// gates hold simultaneously:
/// 1. `ServicePrincipal::<bot_slug>` passes the static Cedar policy ceiling
///    (reusing the `OnceLock` cached engine; only `viewRepo` and
///    `collaborateChangeList` can pass);
/// 2. `ctx.request_scope.allows(action, target_path)` passes (action allowlist
///    and `CPS` `CanonicalPathPrefix` component-boundary match);
/// 3. `User::<delegator_username>` passes live additive ancestor-chain Cedar
///    evaluation (`evaluate_additive_path_action`) against `snapshot`.
///
/// Missing or empty `EntitySnapshot`, `UnprotectedRequest`, anonymous
/// delegators, invalid paths, or any Cedar engine error fail closed with `403`.
pub(crate) fn evaluate_delegated_bot_action(
    snapshot: Option<&EntitySnapshot>,
    ctx: &DelegatedBotContext,
    action: ActionEnum,
    target_path: &str,
) -> Result<(), ApiError> {
    let action_name = action.to_string();
    let deny = |reason: &'static str| {
        authorization_denied(
            &ctx.bot_slug,
            &action_name,
            MegaError::Other(format!("delegated bot authorization denied: {reason}")),
        )
    };

    if action == ActionEnum::UnprotectedRequest {
        return Err(deny("unprotected_action_disallowed"));
    }

    if ctx.delegator_username.trim().is_empty() || ctx.delegator_username == RESERVED_ANONYMOUS_USER
    {
        return Err(deny("invalid_delegator_principal"));
    }

    let Some(snapshot) = snapshot else {
        return Err(deny("missing_authz_snapshot"));
    };
    if snapshot.store().is_empty() {
        return Err(deny("empty_authz_store"));
    }

    // Gate 1: ServicePrincipal Cedar policy ceiling (cached OnceLock engine).
    let Some((sp_principal, action_euid)) =
        guard_euids("ServicePrincipal", &ctx.bot_slug, &action_name)
    else {
        return Err(deny("invalid_service_principal_euid"));
    };
    match evaluate_additive_path_action(snapshot, &sp_principal, &action_euid, target_path) {
        Ok(true) => {}
        Ok(false) | Err(_) => return Err(deny("service_principal_ceiling_denied")),
    }

    // Gate 2: Grant RequestScope (allowed actions + component-boundary path_prefixes).
    if !ctx.request_scope.allows(action, target_path) {
        return Err(deny("request_scope_denied"));
    }

    // Gate 3: Live delegator User additive ancestor-chain Cedar permissions.
    let Some((user_principal, user_action_euid)) =
        guard_euids("User", &ctx.delegator_username, &action_name)
    else {
        return Err(deny("invalid_delegator_euid"));
    };
    match evaluate_additive_path_action(snapshot, &user_principal, &user_action_euid, target_path) {
        Ok(true) => Ok(()),
        Ok(false) => Err(deny("delegator_cedar_denied")),
        Err(error) => {
            tracing::error!(
                event = "authz_policy_engine_error",
                bot_slug = %ctx.bot_slug,
                delegator_username = %ctx.delegator_username,
                action = %action_name,
                error = %error,
                "delegated bot policy evaluation error; failing closed"
            );
            Err(deny("policy_engine_error"))
        }
    }
}

/// Shared state-aware helper used by `cedar_guard` and allowlisted HTTP routers
/// (`SPB-11` / `SPB-04` / `SPB-12` / `SPB-13`): verifies runtime
/// `cedar.enforcement == "enforce"` and non-dirty `SharedEntityStore` before
/// delegating to [`evaluate_delegated_bot_action`].
pub(crate) fn authorize_delegated_bot_in_state(
    state: &MonoApiServiceState,
    ctx: &DelegatedBotContext,
    action: ActionEnum,
    target_path: &str,
) -> Result<(), ApiError> {
    let action_name = action.to_string();
    let enforcement = Enforcement::parse(&state.storage.config().cedar.enforcement);
    if enforcement != Some(Enforcement::Enforce) {
        return Err(authorization_denied(
            &ctx.bot_slug,
            &action_name,
            MegaError::Other("delegated bot requires cedar.enforcement = enforce".to_owned()),
        ));
    }
    if state.entity_store.is_dirty() {
        return Err(authorization_denied(
            &ctx.bot_slug,
            &action_name,
            MegaError::Other("authorization store is dirty".to_owned()),
        ));
    }
    let snapshot = state.entity_store.snapshot();
    evaluate_delegated_bot_action(snapshot.as_deref(), ctx, action, target_path)
}

pub async fn cedar_guard(
    State(state): State<MonoApiServiceState>,
    scope: Option<Extension<RequestScope>>,
    req: Request,
    next: Next,
) -> Result<Response, ApiError> {
    let request_path = req.uri().path().to_owned();
    tracing::debug!("Processing request: {}", request_path);

    let request_method = req.method().as_str().to_owned();
    let (action, link) = resolve_cl_action(&request_method, &request_path).map_err(|e| {
        tracing::error!("Failed to resolve CL action: {}", e);
        ApiError::with_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            MegaError::Other("Failed to resolve CL action".to_string()),
        )
    })?;
    tracing::debug!("Resolved action: {:?}, link: {}", action, link);

    // Skip authorization for unprotected requests
    if action.eq(&ActionEnum::UnprotectedRequest) {
        tracing::debug!("Unprotected request for path: {}", request_path);
        return Ok(next.run(req).await);
    }

    // Delegated Bot branch (SPB-11): intercept before human session resolution
    // so a Bot request never falls back to OptionalSessionUser or anonymous.
    if let Some(bot_ctx) = req.extensions().get::<DelegatedBotContext>().cloned() {
        let resource = resolve_guard_resource(&state, &link).await;
        match resource {
            GuardResource::UnknownLink(_) => {
                return Err(authorization_denied(
                    &bot_ctx.bot_slug,
                    &action.to_string(),
                    MegaError::Other("delegated bot target CL link not found".to_owned()),
                ));
            }
            GuardResource::Path(target_path) => {
                authorize_delegated_bot_in_state(&state, &bot_ctx, action, &target_path)?;
            }
        }
        return Ok(next.run(req).await);
    }

    let enforcement =
        Enforcement::parse(&state.storage.config().cedar.enforcement).ok_or_else(|| {
            ApiError::with_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                MegaError::Other("invalid cedar.enforcement".to_owned()),
            )
        })?;

    // `off`: no build, no consume — behavior identical to before (ADR-UN-01).
    if !enforcement.builds() {
        return Ok(next.run(req).await);
    }

    let (mut parts, body) = req.into_parts();

    let (principal_type, principal_id) = guard_principal(&mut parts, &state).await;

    let resource = resolve_guard_resource(&state, &link).await;

    let effective_scope = scope
        .map(|Extension(inner)| inner)
        .unwrap_or(RequestScope::Unconstrained);

    authorize_http_action(
        &state,
        &principal_type,
        &principal_id,
        action,
        &resource,
        &effective_scope,
    )?;

    let req = Request::from_parts(parts, body);
    let response = next.run(req).await;

    if response.status().is_client_error() {
        tracing::error!(
            status = %response.status(),
            path = %request_path,
            "Downstream returned a 4xx error"
        );
    }

    Ok(response)
}

#[cfg(test)]
mod tests {
    use axum::body::Body;
    use http::Request;

    use super::*;
    use crate::{
        api::oauth::{
            ResolvedSessionPrincipal,
            api_store::{BrowserSessionStore, CountingSessionStore},
            model::LoginUser,
        },
        common::errors::MegaError,
    };

    fn login_user(name: &str) -> LoginUser {
        LoginUser {
            username: name.to_string(),
            ..Default::default()
        }
    }

    fn counting_state(
        answers: Vec<Result<Option<LoginUser>, MegaError>>,
    ) -> (BrowserSessionStore, CountingSessionStore) {
        let store = CountingSessionStore::new(answers);
        (BrowserSessionStore::Counting(store.clone()), store)
    }

    fn parts() -> http::request::Parts {
        Request::builder()
            .uri("/cl/ABC123/merge")
            .body(Body::empty())
            .unwrap()
            .into_parts()
            .0
    }

    #[tokio::test]
    async fn un22_guard_principal_reads_the_session_subject_once() {
        // The store answers with a different user on a second call, so reading
        // the cached resolution is the only way to get a stable answer.
        let (state, counter) = counting_state(vec![
            Ok(Some(login_user("session-user"))),
            Ok(Some(login_user("drifted-user"))),
        ]);
        let mut parts = parts();

        let first = guard_principal(&mut parts, &state).await;
        assert_eq!(
            first,
            ("User".to_string(), "session-user".to_string()),
            "the guard's principal is the session subject"
        );
        assert_eq!(counter.call_count(), 1);

        // A later consumer on the same request sees the guard's answer.
        let second = guard_principal(&mut parts, &state).await;
        assert_eq!(second, first, "the resolution is reused, not repeated");
        assert_eq!(
            counter.call_count(),
            1,
            "the session store must not be consulted twice for one request"
        );
    }

    #[tokio::test]
    async fn un22_guard_principal_reuses_an_already_resolved_extension() {
        // Whoever resolved first wins; the guard must not go behind its back.
        let (state, counter) = counting_state(vec![Ok(Some(login_user("store-user")))]);
        let mut parts = parts();
        parts
            .extensions
            .insert(ResolvedSessionPrincipal(Some(login_user(
                "resolved-earlier",
            ))));

        let principal = guard_principal(&mut parts, &state).await;
        assert_eq!(
            principal,
            ("User".to_string(), "resolved-earlier".to_string())
        );
        assert_eq!(
            counter.call_count(),
            0,
            "an already resolved request must not hit the session store at all"
        );
    }

    #[tokio::test]
    async fn un22_guard_principal_is_anonymous_without_a_session() {
        let (state, counter) = counting_state(vec![Ok(None)]);
        let mut parts = parts();

        let principal = guard_principal(&mut parts, &state).await;
        assert_eq!(
            principal,
            ("User".to_string(), ANONYMOUS_PRINCIPAL_ID.to_string()),
            "an anonymous request is a principal, not a rejection"
        );
        assert_eq!(counter.call_count(), 1);
    }

    #[tokio::test]
    async fn un22_guard_principal_normalizes_a_session_store_failure_to_anonymous() {
        let (state, counter) = counting_state(vec![Err(MegaError::Other("store down".into()))]);
        let mut parts = parts();

        let principal = guard_principal(&mut parts, &state).await;
        assert_eq!(
            principal,
            ("User".to_string(), ANONYMOUS_PRINCIPAL_ID.to_string())
        );
        assert_eq!(counter.call_count(), 1);
    }

    /// Carrying a `Bearer bot_*` header alongside a Feishu-projected website
    /// session must no longer resolve to a bot principal: `guard_principal`
    /// resolves the browser session via `WebsiteSessionStore` as `User::"fs_u"`.
    #[tokio::test]
    async fn bot_bearer_with_session_resolves_user() {
        use axum::{Json, Router, routing::get};
        use http::header::{AUTHORIZATION, COOKIE};

        use crate::api::oauth::website_session_store::WebsiteSessionStore;

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind stub website listener");
        let addr = listener.local_addr().expect("stub local addr");
        let stub = Router::new().route(
            "/api/auth/get-session",
            get(|| async {
                Json(serde_json::json!({
                    "user": {
                        "id": "feishu-u",
                        "name": "fs_u",
                        "email": null,
                        "image": null,
                        "banned": false,
                        "displayName": "Feishu User"
                    }
                }))
            }),
        );
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, stub).await;
        });

        let store = BrowserSessionStore::Website(
            WebsiteSessionStore::new(
                format!("http://{addr}"),
                vec!["better-auth.session_token".to_string()],
            )
            .expect("build website session store"),
        );

        let mut parts = Request::builder()
            .uri("/cl/ABC123/merge")
            .header(AUTHORIZATION, "Bearer bot_x")
            .header(COOKIE, "better-auth.session_token=feishu-session")
            .body(Body::empty())
            .unwrap()
            .into_parts()
            .0;

        let principal = guard_principal(&mut parts, &store).await;
        server.abort();

        assert_eq!(
            principal,
            ("User".to_string(), "fs_u".to_string()),
            "Bearer bot_x must be ignored in favor of the Feishu-projected session user"
        );
    }

    /// The fixed `{method, path, action}` matrix (UN-23). It is the card's
    /// deliverable: every registered `/cl` operation appears exactly once, so a
    /// route added or renamed without updating the mapping shows up here.
    const UN23_MATRIX: &[(&str, &str, ActionEnum)] = &[
        ("POST", "/cl/list", ActionEnum::UnprotectedRequest),
        ("POST", "/cl/labels", ActionEnum::EditChangeList),
        ("POST", "/cl/assignees", ActionEnum::EditChangeList),
        ("POST", "/cl/ABC123/reopen", ActionEnum::EditChangeList),
        ("POST", "/cl/ABC123/close", ActionEnum::EditChangeList),
        ("POST", "/cl/ABC123/merge", ActionEnum::ApproveChangeList),
        (
            "POST",
            "/cl/ABC123/comment",
            ActionEnum::CollaborateChangeList,
        ),
        (
            "POST",
            "/cl/ABC123/title",
            ActionEnum::CollaborateChangeList,
        ),
        (
            "POST",
            "/cl/ABC123/status",
            ActionEnum::CollaborateChangeList,
        ),
        (
            "POST",
            "/cl/ABC123/update-branch",
            ActionEnum::EditChangeList,
        ),
        ("POST", "/cl/ABC123/files-changed", ActionEnum::ViewRepo),
        ("POST", "/cl/ABC123/reviewers", ActionEnum::EditChangeList),
        (
            "POST",
            "/cl/ABC123/reviewer/approve",
            ActionEnum::ApproveChangeList,
        ),
        (
            "POST",
            "/cl/ABC123/review/resolve",
            ActionEnum::EditChangeList,
        ),
        ("GET", "/cl/ABC123/detail", ActionEnum::ViewRepo),
        // MC-07: the CL commits listing endpoint (GET /cl/{link}/commits).
        ("GET", "/cl/ABC123/commits", ActionEnum::ViewRepo),
        ("GET", "/cl/ABC123/mui-tree", ActionEnum::ViewRepo),
        ("GET", "/cl/ABC123/files-list", ActionEnum::ViewRepo),
        ("GET", "/cl/ABC123/merge-box", ActionEnum::ViewRepo),
        ("GET", "/cl/ABC123/update-status", ActionEnum::ViewRepo),
        // Semantic fix (UN-23): reading the reviewer list is a read, while
        // POST/DELETE on the same path change it. Keying on the path alone
        // could only ever get one of the three right.
        ("GET", "/cl/ABC123/reviewers", ActionEnum::ViewRepo),
        ("DELETE", "/cl/ABC123/reviewers", ActionEnum::EditChangeList),
    ];

    #[test]
    fn un23_method_path_matrix_resolves_every_registered_operation() {
        for (method, path, expected) in UN23_MATRIX {
            let (action, _link) = resolve_cl_action(method, path).expect("resolver must not error");
            assert_eq!(
                action, *expected,
                "{method} {path} must resolve to {expected:?}"
            );
        }
    }

    #[test]
    fn un23_the_same_path_resolves_differently_per_method() {
        let read = resolve_cl_action("GET", "/cl/ABC123/reviewers").unwrap().0;
        let write = resolve_cl_action("POST", "/cl/ABC123/reviewers").unwrap().0;
        let remove = resolve_cl_action("DELETE", "/cl/ABC123/reviewers")
            .unwrap()
            .0;

        assert_eq!(read, ActionEnum::ViewRepo);
        assert_eq!(write, ActionEnum::EditChangeList);
        assert_eq!(remove, ActionEnum::EditChangeList);
        assert_ne!(
            read, write,
            "reading and changing the reviewer list are different actions"
        );
    }

    #[test]
    fn un23_an_unmapped_method_does_not_inherit_another_methods_action() {
        // `/{link}/merge` is only registered for POST. A PUT to the same path
        // must not pick up `approveChangeList` from the POST entry.
        let (action, _) = resolve_cl_action("PUT", "/cl/ABC123/merge").unwrap();
        assert_eq!(action, ActionEnum::UnprotectedRequest);
    }

    #[test]
    fn clb13_put_checks_ci_is_registered_as_unprotected_request() {
        let (action, link) = resolve_cl_action("PUT", "/api/v1/cl/ABC123/checks/ci").unwrap();
        assert_eq!(action, ActionEnum::UnprotectedRequest);
        assert_eq!(link, "ABC123");
    }

    #[test]
    fn clb14_get_ci_authz_is_registered_as_unprotected_request() {
        let (action, link) = resolve_cl_action("GET", "/api/v1/cl/ABC123/ci-authz").unwrap();
        assert_eq!(action, ActionEnum::UnprotectedRequest);
        assert_eq!(link, "ABC123");
    }

    #[test]
    fn un23_the_method_key_is_case_insensitive() {
        let lower = resolve_cl_action("post", "/cl/ABC123/merge").unwrap().0;
        let upper = resolve_cl_action("POST", "/cl/ABC123/merge").unwrap().0;
        assert_eq!(lower, ActionEnum::ApproveChangeList);
        assert_eq!(lower, upper);
    }

    #[test]
    fn un23_the_cl_link_is_extracted_alongside_the_action() {
        let (_, link) = resolve_cl_action("POST", "/cl/ABC123/merge").unwrap();
        assert_eq!(link, "ABC123");
        let (_, link) = resolve_cl_action("POST", "/cl/ABC123/reviewer/approve").unwrap();
        assert_eq!(link, "ABC123");
    }

    /// An authorization denial must be 403, matching what the protected
    /// operations declare in OpenAPI. 401 would tell a known principal to log
    /// in again, which is not the problem.
    #[tokio::test]
    async fn un23_an_authorization_denial_is_403_not_401() {
        use axum::response::IntoResponse;

        let response = authorization_denied(
            "someone",
            "approveChangeList",
            MegaError::Other("denied".to_string()),
        )
        .into_response();

        assert_eq!(response.status(), StatusCode::FORBIDDEN);
        assert_ne!(
            response.status(),
            StatusCode::UNAUTHORIZED,
            "401 is for authentication failures, not authorization denials"
        );
    }

    /// The guard sits on the router nested under `/api/v1`, so this is the
    /// shape a real request actually has. Without stripping the prefix the
    /// resolver matched nothing and every endpoint fell through unprotected.
    #[test]
    fn un08_the_api_prefix_is_stripped_before_matching() {
        let (action, link) = resolve_cl_action("GET", "/api/v1/cl/ABC123/detail").unwrap();
        assert_eq!(action, ActionEnum::ViewRepo);
        assert_eq!(link, "ABC123");

        let (action, _) = resolve_cl_action("POST", "/api/v1/cl/ABC123/merge").unwrap();
        assert_eq!(action, ActionEnum::ApproveChangeList);

        // Non-CL paths under the same prefix stay unprotected.
        let (action, _) = resolve_cl_action("POST", "/api/v1/merge-queue/add").unwrap();
        assert_eq!(action, ActionEnum::UnprotectedRequest);
    }

    #[test]
    fn un23_non_cl_paths_stay_unprotected() {
        let (action, _) = resolve_cl_action("POST", "/merge-queue/add").unwrap();
        assert_eq!(action, ActionEnum::UnprotectedRequest);
    }

    // ---- UN-08: three-state guard evaluation ----

    fn snapshot_with_admin(admin: &str) -> EntitySnapshot {
        let json = crate::contract::policy::entitystore::generate_entity(&[admin.to_string()], "/")
            .expect("generate authz json");
        crate::contract::policy::builder::build_from_json(&json).expect("build snapshot")
    }

    fn empty_snapshot() -> EntitySnapshot {
        crate::contract::policy::builder::build_from_json(
            r#"{"users":{},"repos":{},"user_groups":{},"merge_requests":{},"issues":{}}"#,
        )
        .expect("build empty snapshot")
    }

    fn root_resource() -> GuardResource {
        GuardResource::Path("/".to_owned())
    }

    #[test]
    fn un08_shadow_allows_a_request_that_enforce_would_deny() {
        let snapshot = snapshot_with_admin("admin-user");
        // `outsider` is in no group, so `deleteRepo` is not permitted.
        let shadow = decide_guard(
            Enforcement::Shadow,
            &snapshot,
            "User",
            "outsider",
            "deleteRepo",
            &root_resource(),
        );
        assert!(shadow.is_ok(), "shadow never changes the allow decision");

        let enforced = decide_guard(
            Enforcement::Enforce,
            &snapshot,
            "User",
            "outsider",
            "deleteRepo",
            &root_resource(),
        );
        assert!(
            enforced.is_err(),
            "the same request must be denied under enforce"
        );
    }

    #[test]
    fn un08_enforce_allows_an_authorized_principal() {
        let snapshot = snapshot_with_admin("admin-user");
        assert!(
            decide_guard(
                Enforcement::Enforce,
                &snapshot,
                "User",
                "admin-user",
                "deleteRepo",
                &root_resource(),
            )
            .is_ok(),
            "an admin keeps its admin-only action under enforce"
        );
    }

    #[tokio::test]
    async fn un08_an_enforced_denial_is_403() {
        use axum::response::IntoResponse;

        let snapshot = snapshot_with_admin("admin-user");
        let error = decide_guard(
            Enforcement::Enforce,
            &snapshot,
            "User",
            "outsider",
            "deleteRepo",
            &root_resource(),
        )
        .expect_err("must deny");
        assert_eq!(error.into_response().status(), StatusCode::FORBIDDEN);
    }

    #[test]
    fn un08_an_unknown_cl_link_is_fail_closed() {
        let snapshot = snapshot_with_admin("admin-user");
        let unknown = GuardResource::UnknownLink("NOSUCHCL".to_owned());

        assert!(
            decide_guard(
                Enforcement::Shadow,
                &snapshot,
                "User",
                "admin-user",
                "viewRepo",
                &unknown,
            )
            .is_ok(),
            "shadow records but still allows"
        );
        assert!(
            decide_guard(
                Enforcement::Enforce,
                &snapshot,
                "User",
                "admin-user",
                "viewRepo",
                &unknown,
            )
            .is_err(),
            "an unresolvable resource must be denied under enforce, even for an admin"
        );
    }

    #[test]
    fn un08_an_empty_store_denies_under_enforce() {
        let snapshot = empty_snapshot();
        assert!(
            decide_guard(
                Enforcement::Enforce,
                &snapshot,
                "User",
                "admin-user",
                "viewRepo",
                &root_resource(),
            )
            .is_err(),
            "enforce + empty store = deny (fail-closed, ADR-UN-01)"
        );
        assert!(
            decide_guard(
                Enforcement::Shadow,
                &snapshot,
                "User",
                "admin-user",
                "viewRepo",
                &root_resource(),
            )
            .is_ok()
        );
    }

    #[test]
    fn un08_a_missing_root_repository_is_fail_closed() {
        // Users but no repository entity: nothing to authorize against.
        let json = serde_json::json!({
            "users": { "User::\"solo\"": { "euid": "User::\"solo\"", "parents": [] } },
            "repos": {},
            "user_groups": {},
            "merge_requests": {},
            "issues": {}
        })
        .to_string();
        let snapshot = crate::contract::policy::builder::build_from_json(&json)
            .expect("build snapshot without a root repo");

        assert!(
            decide_guard(
                Enforcement::Enforce,
                &snapshot,
                "User",
                "solo",
                "viewRepo",
                &root_resource(),
            )
            .is_err(),
            "a missing root repository denies under enforce"
        );
    }

    #[test]
    fn un08_the_anonymous_principal_is_the_reserved_literal() {
        assert_eq!(
            ANONYMOUS_PRINCIPAL_ID, "__anonymous__",
            "the anonymous fallback must be a reserved literal, not a name a real \
             account could take (ADR-UN-06)"
        );

        // An ACL that grants `reader` admin must not thereby grant anonymous
        // requests anything.
        let snapshot = snapshot_with_admin("reader");
        assert!(
            decide_guard(
                Enforcement::Enforce,
                &snapshot,
                "User",
                ANONYMOUS_PRINCIPAL_ID,
                "deleteRepo",
                &root_resource(),
            )
            .is_err(),
            "the anonymous principal must not inherit an account's permissions"
        );
    }

    #[test]
    fn un08_a_principal_type_outside_the_schema_is_would_deny() {
        // Any principal type absent from the Cedar schema (only `User` is
        // declared) must fail closed rather than open.
        let snapshot = snapshot_with_admin("admin-user");
        assert!(
            decide_guard(
                Enforcement::Enforce,
                &snapshot,
                "Bot",
                "42",
                "viewRepo",
                &root_resource(),
            )
            .is_err()
        );
    }

    #[test]
    fn un08_any_repository_path_normalizes_to_the_single_root() {
        // ADR-UN-05: a CL under /project inherits the root repository's ACL.
        let snapshot = snapshot_with_admin("admin-user");
        assert!(
            decide_guard(
                Enforcement::Enforce,
                &snapshot,
                "User",
                "admin-user",
                "deleteRepo",
                &GuardResource::Path("/project/sub".to_owned()),
            )
            .is_ok()
        );
    }

    #[tokio::test]
    async fn test_match_operation() {
        let patterns: HashMap<String, String> = HashMap::from([
            (
                "/{link}/approve".to_string(),
                "approveChangeList".to_string(),
            ),
            ("/{link}/close".to_string(), "editChangeList".to_string()),
            (
                "/{link}/review/delete".to_string(),
                "editChangeList".to_string(),
            ),
        ]);

        let suffix = "/my-cl-link/approve";
        let result = match_operation(suffix, &patterns);
        assert_eq!(
            result,
            Some((ActionEnum::ApproveChangeList, "my-cl-link".to_string()))
        );

        let suffix = "/another-cl-link/close";
        let result = match_operation(suffix, &patterns);
        assert_eq!(
            result,
            Some((ActionEnum::EditChangeList, "another-cl-link".to_string()))
        );

        let suffix = "/no-match-link/delete";
        let result = match_operation(suffix, &patterns);
        assert_eq!(result, None);

        let suffix = "/path/subpath/review/delete";
        let result = match_operation(suffix, &patterns);
        assert_eq!(
            result,
            Some((ActionEnum::EditChangeList, "path/subpath".to_string()))
        );
    }

    fn cps10_state(mode: &str, multi_repo: bool) -> MonoApiServiceState {
        use std::sync::Arc;

        use crate::{
            ceres::api_service::cache::GitObjectCache,
            contract::policy::entitystore::SharedEntityStore, jupiter::storage::Storage,
        };

        let mut storage = Storage::mock();
        let mut cfg = (*storage.config).clone();
        cfg.cedar.enforcement = mode.to_owned();
        let cfg = Arc::new(cfg);
        storage.config_handle = crate::config::reload::ConfigHandle::from_arc(cfg.clone());
        storage.config = cfg;

        let entity_store = Arc::new(SharedEntityStore::new());
        if multi_repo {
            let json = serde_json::json!({
                "users": {
                    r#"User::"root-maint""#: {
                        "euid": r#"User::"root-maint""#,
                        "parents": [r#"UserGroup::"matainer""#]
                    },
                    r#"User::"sub-a-maint""#: {
                        "euid": r#"User::"sub-a-maint""#,
                        "parents": [r#"UserGroup::"sub_a_maint""#]
                    },
                    r#"User::"root-reader""#: {
                        "euid": r#"User::"root-reader""#,
                        "parents": [r#"UserGroup::"reader""#]
                    }
                },
                "repos": {
                    r#"Repository::"/""#: {
                        "euid": r#"Repository::"/""#,
                        "is_private": true,
                        "admins": r#"UserGroup::"admin""#,
                        "maintainers": r#"UserGroup::"matainer""#,
                        "readers": r#"UserGroup::"reader""#,
                        "parents": []
                    },
                    r#"Repository::"/project/a""#: {
                        "euid": r#"Repository::"/project/a""#,
                        "is_private": true,
                        "admins": r#"UserGroup::"sub_a_admin""#,
                        "maintainers": r#"UserGroup::"sub_a_maint""#,
                        "readers": r#"UserGroup::"sub_a_reader""#,
                        "parents": []
                    },
                    r#"Repository::"/project/b""#: {
                        "euid": r#"Repository::"/project/b""#,
                        "is_private": true,
                        "admins": r#"UserGroup::"sub_b_admin""#,
                        "maintainers": r#"UserGroup::"sub_b_maint""#,
                        "readers": r#"UserGroup::"sub_b_reader""#,
                        "parents": []
                    }
                },
                "user_groups": {
                    r#"UserGroup::"admin""#: { "euid": r#"UserGroup::"admin""#, "parents": [r#"UserGroup::"matainer""#] },
                    r#"UserGroup::"matainer""#: { "euid": r#"UserGroup::"matainer""#, "parents": [r#"UserGroup::"reader""#] },
                    r#"UserGroup::"reader""#: { "euid": r#"UserGroup::"reader""#, "parents": [] },
                    r#"UserGroup::"sub_a_admin""#: { "euid": r#"UserGroup::"sub_a_admin""#, "parents": [r#"UserGroup::"sub_a_maint""#] },
                    r#"UserGroup::"sub_a_maint""#: { "euid": r#"UserGroup::"sub_a_maint""#, "parents": [r#"UserGroup::"sub_a_reader""#] },
                    r#"UserGroup::"sub_a_reader""#: { "euid": r#"UserGroup::"sub_a_reader""#, "parents": [] },
                    r#"UserGroup::"sub_b_admin""#: { "euid": r#"UserGroup::"sub_b_admin""#, "parents": [r#"UserGroup::"sub_b_maint""#] },
                    r#"UserGroup::"sub_b_maint""#: { "euid": r#"UserGroup::"sub_b_maint""#, "parents": [r#"UserGroup::"sub_b_reader""#] },
                    r#"UserGroup::"sub_b_reader""#: { "euid": r#"UserGroup::"sub_b_reader""#, "parents": [] }
                },
                "changelists": {},
                "issues": {}
            })
            .to_string();
            entity_store.swap(&json).expect("swap multi-repo snapshot");
        }

        MonoApiServiceState {
            session_store: BrowserSessionStore::Counting(CountingSessionStore::new(vec![])),
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open("redis://127.0.0.1:6379").expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: "cps10-test".to_owned(),
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store,
            storage,
        }
    }

    fn capture_warn_logs<F: Fn()>(f: F) -> String {
        use std::{
            io::Write,
            sync::{Arc, Mutex},
        };

        #[derive(Clone)]
        struct BufWriter(Arc<Mutex<Vec<u8>>>);

        impl Write for BufWriter {
            fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
                self.0.lock().expect("lock").extend_from_slice(buf);
                Ok(buf.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }

        // Warm up callsite registration before attaching scoped subscriber.
        f();

        let buf = Arc::new(Mutex::new(Vec::new()));
        let writer_buf = Arc::clone(&buf);
        let subscriber = tracing_subscriber::fmt()
            .with_max_level(tracing::Level::WARN)
            .with_ansi(false)
            .with_writer(move || BufWriter(Arc::clone(&writer_buf)))
            .finish();
        tracing::subscriber::with_default(subscriber, || {
            tracing::callsite::rebuild_interest_cache();
            f();
        });
        String::from_utf8(buf.lock().expect("lock").clone()).expect("utf8")
    }

    #[tokio::test]
    async fn authorize_http_action_enforce_scope_403() {
        use std::collections::HashSet;

        use crate::contract::policy::scope::CanonicalPathPrefix;

        let state = cps10_state("enforce", true);
        let scope = RequestScope::restricted(
            HashSet::from([ActionEnum::PushRepo]),
            vec![CanonicalPathPrefix::new("/project/a").expect("prefix")],
        );
        let err = authorize_http_action(
            &state,
            "User",
            "root-maint",
            ActionEnum::PushRepo,
            &GuardResource::Path("/project/b/file.rs".to_owned()),
            &scope,
        )
        .expect_err("scope mismatch must deny under enforce");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn authorize_http_action_enforce_cedar_403() {
        let state = cps10_state("enforce", true);
        let err = authorize_http_action(
            &state,
            "User",
            "sub-a-maint",
            ActionEnum::PushRepo,
            &GuardResource::Path("/project/b/file.rs".to_owned()),
            &RequestScope::Unconstrained,
        )
        .expect_err("Cedar denial on sibling path must return 403 under enforce");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn authorize_http_action_additive_ancestor_allows() {
        use std::collections::HashSet;

        use crate::contract::policy::scope::CanonicalPathPrefix;

        let state = cps10_state("enforce", true);
        let scope = RequestScope::restricted(
            HashSet::from([ActionEnum::PushRepo]),
            vec![CanonicalPathPrefix::new("/project/a").expect("prefix")],
        );
        assert!(
            authorize_http_action(
                &state,
                "User",
                "root-maint",
                ActionEnum::PushRepo,
                &GuardResource::Path("/project/a/src/lib.rs".to_owned()),
                &scope,
            )
            .is_ok()
        );
        assert!(
            authorize_http_action(
                &state,
                "User",
                "sub-a-maint",
                ActionEnum::PushRepo,
                &GuardResource::Path("/project/a/src/lib.rs".to_owned()),
                &scope,
            )
            .is_ok()
        );
    }

    #[tokio::test]
    async fn authorize_http_action_shadow_scope_allows() {
        use std::collections::HashSet;

        use crate::contract::policy::scope::CanonicalPathPrefix;

        let state = cps10_state("shadow", true);
        let scope = RequestScope::restricted(
            HashSet::from([ActionEnum::ViewRepo]),
            vec![CanonicalPathPrefix::new("/project/a").expect("prefix")],
        );
        assert!(
            authorize_http_action(
                &state,
                "User",
                "root-maint",
                ActionEnum::PushRepo,
                &GuardResource::Path("/project/a".to_owned()),
                &scope,
            )
            .is_ok()
        );
    }

    #[tokio::test]
    async fn authorize_http_action_shadow_cedar_allows() {
        let state = cps10_state("shadow", true);
        assert!(
            authorize_http_action(
                &state,
                "User",
                "root-reader",
                ActionEnum::PushRepo,
                &GuardResource::Path("/project/a".to_owned()),
                &RequestScope::Unconstrained,
            )
            .is_ok()
        );
    }

    #[tokio::test]
    async fn authorize_http_action_shadow_scope_emits_would_deny_log() {
        use std::collections::HashSet;

        use crate::contract::policy::scope::CanonicalPathPrefix;

        let state = cps10_state("shadow", true);
        let scope = RequestScope::restricted(
            HashSet::from([ActionEnum::ViewRepo]),
            vec![CanonicalPathPrefix::new("/project/a").expect("prefix")],
        );
        let logs = capture_warn_logs(|| {
            let res = authorize_http_action(
                &state,
                "User",
                "root-maint",
                ActionEnum::PushRepo,
                &GuardResource::Path("/project/a".to_owned()),
                &scope,
            );
            assert!(res.is_ok());
        });
        assert!(
            logs.contains("authz_would_deny"),
            "expected authz_would_deny log on shadow scope denial, got: {logs}"
        );
        assert!(
            logs.contains("request_scope_denied"),
            "expected request_scope_denied reason, got: {logs}"
        );
    }

    #[tokio::test]
    async fn authorize_http_action_shadow_cedar_emits_would_deny_log() {
        let state = cps10_state("shadow", true);
        let logs = capture_warn_logs(|| {
            let res = authorize_http_action(
                &state,
                "User",
                "root-reader",
                ActionEnum::PushRepo,
                &GuardResource::Path("/project/a".to_owned()),
                &RequestScope::Unconstrained,
            );
            assert!(res.is_ok());
        });
        assert!(
            logs.contains("authz_would_deny"),
            "expected authz_would_deny log on shadow Cedar denial, got: {logs}"
        );
        assert!(
            logs.contains("cedar_denied"),
            "expected cedar_denied reason, got: {logs}"
        );
    }

    #[tokio::test]
    async fn authorize_http_action_off_allows() {
        use std::collections::HashSet;

        let state = cps10_state("off", false);
        let empty_scope = RequestScope::restricted(HashSet::new(), vec![]);
        assert!(
            authorize_http_action(
                &state,
                "User",
                "nobody",
                ActionEnum::DeleteRepo,
                &GuardResource::Path("/".to_owned()),
                &empty_scope,
            )
            .is_ok()
        );
    }

    fn make_bot_ctx(
        delegator: &str,
        scopes: &[crate::contract::policy::guard::bot_assertion::BotScope],
        prefixes: &[&str],
    ) -> DelegatedBotContext {
        use std::collections::HashSet;

        use crate::contract::policy::scope::CanonicalPathPrefix;

        let scope_set: HashSet<_> = scopes.iter().copied().collect();
        let allowed_actions: HashSet<_> = scopes.iter().map(|s| s.cedar_action()).collect();
        let path_prefixes: Vec<_> = prefixes
            .iter()
            .map(|p| CanonicalPathPrefix::new(p).expect("canonical test prefix"))
            .collect();
        let request_scope = RequestScope::restricted(allowed_actions, path_prefixes.clone());
        DelegatedBotContext {
            jti: "jti-spb11-test".to_string(),
            bot_id: "bot-spb11".to_string(),
            bot_slug: "review-bot".to_string(),
            delegator_username: delegator.to_string(),
            grant_id: "grant-spb11".to_string(),
            scopes: scope_set,
            path_prefixes,
            request_scope,
            iat: 1_796_400_000,
            exp: 1_796_400_060,
            kid: "k1".to_string(),
        }
    }

    #[test]
    fn spb11_evaluate_delegated_bot_action_three_way_intersection_matrix() {
        use crate::contract::policy::{
            entitystore::SharedEntityStore, guard::bot_assertion::BotScope,
        };

        // Snapshot where:
        // - root-admin is root admin (inherits matainer -> reader)
        // - app-maint is maintainer ONLY on /app (private)
        // - root-reader is reader on / (private)
        // - revoked-user has no roles anywhere
        let json = serde_json::json!({
            "users": {
                r#"User::"root-admin""#: { "euid": r#"User::"root-admin""#, "parents": [r#"UserGroup::"admin""#] },
                r#"User::"app-maint""#: { "euid": r#"User::"app-maint""#, "parents": [r#"UserGroup::"app_maint""#] },
                r#"User::"root-reader""#: { "euid": r#"User::"root-reader""#, "parents": [r#"UserGroup::"reader""#] },
                r#"User::"revoked-user""#: { "euid": r#"User::"revoked-user""#, "parents": [] }
            },
            "user_groups": {
                r#"UserGroup::"admin""#: { "euid": r#"UserGroup::"admin""#, "parents": [r#"UserGroup::"matainer""#] },
                r#"UserGroup::"matainer""#: { "euid": r#"UserGroup::"matainer""#, "parents": [r#"UserGroup::"reader""#] },
                r#"UserGroup::"reader""#: { "euid": r#"UserGroup::"reader""#, "parents": [] },
                r#"UserGroup::"app_maint""#: { "euid": r#"UserGroup::"app_maint""#, "parents": [r#"UserGroup::"app_reader""#] },
                r#"UserGroup::"app_reader""#: { "euid": r#"UserGroup::"app_reader""#, "parents": [] }
            },
            "repos": {
                r#"Repository::"/""#: {
                    "euid": r#"Repository::"/""#,
                    "is_private": true,
                    "admins": r#"UserGroup::"admin""#,
                    "maintainers": r#"UserGroup::"matainer""#,
                    "readers": r#"UserGroup::"reader""#,
                    "parents": []
                },
                r#"Repository::"/app""#: {
                    "euid": r#"Repository::"/app""#,
                    "is_private": true,
                    "admins": r#"UserGroup::"admin""#,
                    "maintainers": r#"UserGroup::"app_maint""#,
                    "readers": r#"UserGroup::"app_reader""#,
                    "parents": []
                }
            },
            "changelists": {},
            "issues": {}
        });
        let store = SharedEntityStore::new();
        store.ensure(&json.to_string()).expect("build snapshot");
        let snapshot = store.snapshot().expect("snapshot present");

        // Case 1 (T/T/T): ceiling OK + scope OK + delegator OK -> Allow
        let ctx_ok = make_bot_ctx(
            "app-maint",
            &[BotScope::CodeRead, BotScope::ClCollabWrite],
            &["/app"],
        );
        assert!(
            evaluate_delegated_bot_action(
                Some(snapshot.as_ref()),
                &ctx_ok,
                ActionEnum::ViewRepo,
                "/app/src/main.rs"
            )
            .is_ok()
        );
        assert!(
            evaluate_delegated_bot_action(
                Some(snapshot.as_ref()),
                &ctx_ok,
                ActionEnum::CollaborateChangeList,
                "/app"
            )
            .is_ok()
        );

        // Case 2 (F/T/T): Even for root-admin with forged scope action, ServicePrincipal ceiling blocks PushRepo/EditChangeList/ApproveChangeList/AddAdmin -> 403
        let mut forged_ctx = make_bot_ctx("root-admin", &[BotScope::ClCollabWrite], &["/"]);
        forged_ctx.request_scope = RequestScope::restricted(
            std::collections::HashSet::from([
                ActionEnum::PushRepo,
                ActionEnum::EditChangeList,
                ActionEnum::ApproveChangeList,
                ActionEnum::AddAdmin,
            ]),
            forged_ctx.path_prefixes.clone(),
        );
        for blocked_action in [
            ActionEnum::PushRepo,
            ActionEnum::EditChangeList,
            ActionEnum::ApproveChangeList,
            ActionEnum::AddAdmin,
        ] {
            let err = evaluate_delegated_bot_action(
                Some(snapshot.as_ref()),
                &forged_ctx,
                blocked_action,
                "/app",
            )
            .expect_err(
                "ServicePrincipal ceiling must block non-ceiling action even for root admin",
            );
            assert_eq!(err.status(), StatusCode::FORBIDDEN);
        }

        // Case 3 (T/F-path/T): Component boundary /app must NOT match /app2 or / even for root-admin -> 403
        let ctx_admin_scoped = make_bot_ctx("root-admin", &[BotScope::CodeRead], &["/app"]);
        for out_of_scope in ["/app2", "/app2/file.rs", "/"] {
            let err = evaluate_delegated_bot_action(
                Some(snapshot.as_ref()),
                &ctx_admin_scoped,
                ActionEnum::ViewRepo,
                out_of_scope,
            )
            .expect_err("out-of-prefix path must return 403");
            assert_eq!(err.status(), StatusCode::FORBIDDEN);
        }

        // Case 4 (T/F-action/T): Scope has only CodeRead, trying CollaborateChangeList -> 403
        let err = evaluate_delegated_bot_action(
            Some(snapshot.as_ref()),
            &ctx_admin_scoped,
            ActionEnum::CollaborateChangeList,
            "/app",
        )
        .expect_err("missing action in RequestScope must return 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        // Case 5 (T/T/F): Delegator only has reader role (not maintainer) -> CollaborateChangeList 403
        let ctx_reader = make_bot_ctx(
            "root-reader",
            &[BotScope::CodeRead, BotScope::ClCollabWrite],
            &["/"],
        );
        assert!(
            evaluate_delegated_bot_action(
                Some(snapshot.as_ref()),
                &ctx_reader,
                ActionEnum::ViewRepo,
                "/app"
            )
            .is_ok()
        );
        let err = evaluate_delegated_bot_action(
            Some(snapshot.as_ref()),
            &ctx_reader,
            ActionEnum::CollaborateChangeList,
            "/app",
        )
        .expect_err("reader delegator cannot collaborateChangeList");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        // Case 6 (T/T/F): Live revocation — delegator has no roles in refreshed snapshot -> 403
        let ctx_revoked = make_bot_ctx("revoked-user", &[BotScope::CodeRead], &["/"]);
        let err = evaluate_delegated_bot_action(
            Some(snapshot.as_ref()),
            &ctx_revoked,
            ActionEnum::ViewRepo,
            "/app",
        )
        .expect_err("revoked delegator must return 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        // Case 7 (Empty/Missing snapshot): No permit-all fallback; fail-closed 403
        let err_none =
            evaluate_delegated_bot_action(None, &ctx_admin_scoped, ActionEnum::ViewRepo, "/app")
                .expect_err("missing snapshot must fail closed 403");
        assert_eq!(err_none.status(), StatusCode::FORBIDDEN);

        let empty_store = SharedEntityStore::new();
        let err_empty = evaluate_delegated_bot_action(
            empty_store.snapshot().as_deref(),
            &ctx_admin_scoped,
            ActionEnum::ViewRepo,
            "/app",
        )
        .expect_err("empty EntityStore must fail closed 403");
        assert_eq!(err_empty.status(), StatusCode::FORBIDDEN);

        // Case 8 (UnprotectedRequest): Never permit-all for delegated bots -> 403
        let err_unprot = evaluate_delegated_bot_action(
            Some(snapshot.as_ref()),
            &ctx_admin_scoped,
            ActionEnum::UnprotectedRequest,
            "/app",
        )
        .expect_err("UnprotectedRequest must never bypass bot evaluator");
        assert_eq!(err_unprot.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn spb11_cedar_guard_bot_branch_never_reads_human_session_and_rejects_unknown_link_403() {
        use std::sync::Arc;

        use axum::{Router, middleware, routing::post};
        use tower::ServiceExt;

        use crate::{
            contract::policy::guard::bot_assertion::BotScope, jupiter::tests::test_storage,
        };

        let temp = tempfile::tempdir().expect("tempdir for spb11 cedar_guard test");
        let mut storage = test_storage(temp.path()).await;
        let mut cfg = (*storage.config).clone();
        cfg.cedar.enforcement = "enforce".to_string();
        let cfg = Arc::new(cfg);
        storage.config_handle = crate::config::reload::ConfigHandle::from_arc(cfg.clone());
        storage.config = cfg;

        let (session_store, counter) = counting_state(vec![Ok(Some(login_user("root-admin")))]);
        let mut state = cps10_state("enforce", true);
        state.storage = storage;
        state.session_store = session_store;

        let app = Router::new()
            .route("/cl/{link}/comment", post(|| async { StatusCode::OK }))
            .layer(middleware::from_fn_with_state(state.clone(), cedar_guard));

        // Bot request pointing to a non-existent CL link (UnknownLink) -> fail-closed 403,
        // and session_store call count must stay 0 (never falls back to human session!).
        let bot_ctx = make_bot_ctx("root-admin", &[BotScope::ClCollabWrite], &["/"]);
        let mut req = Request::post("/cl/NONEXISTENT99/comment")
            .body(Body::empty())
            .expect("req");
        req.extensions_mut().insert(bot_ctx);

        let resp = app.oneshot(req).await.expect("resp");
        assert_eq!(
            resp.status(),
            StatusCode::FORBIDDEN,
            "Bot request for UnknownLink must fail closed with 403"
        );
        assert_eq!(
            counter.call_count(),
            0,
            "Bot branch in cedar_guard must NEVER invoke human session resolution"
        );
    }
}
