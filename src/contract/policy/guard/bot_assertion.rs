//! Delegated service-principal bot HS256 assertion verifier (`X-Mega-Service-Assertion`,
//! `ADR-SPB-03`, `SPB-03`).
//!
//! Verifies short-lived (fixed `<= 60s` TTL) HMAC-SHA256 JWT assertions issued by the trusted
//! internal `megaui` BFF on behalf of a human delegator (`delegator_username`), enforcing strict
//! credential mutual exclusion, 2-slot `kid` rotation, exact double-skew time bounds, and
//! `DEP-SPB-06` defensive receiver limits.

use std::{
    collections::HashSet,
    time::{SystemTime, UNIX_EPOCH},
};

use axum::{
    body::Body,
    extract::State,
    http::{HeaderMap, Method, Request, StatusCode, header},
    middleware::Next,
    response::{IntoResponse, Response},
};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use serde::Deserialize;

use crate::{
    config::{
        BOT_ASSERTION_MAX_TTL_SECS, BOT_AUTH_MAX_SKEW_SECS, BOT_AUTH_MIN_HMAC_SECRET_BYTES,
        BotAuthConfig, PushPolicy,
    },
    contract::policy::{
        ActionEnum,
        scope::{CanonicalPathPrefix, RequestScope},
    },
    jupiter::storage::Storage,
};

/// Canonical lowercase HTTP header name carrying the delegated bot HS256 assertion.
pub const BOT_ASSERTION_HEADER: &str = "x-mega-service-assertion";
/// Maximum allowed raw byte length of the `X-Mega-Service-Assertion` header value (`DEP-SPB-06`).
pub const BOT_ASSERTION_MAX_BYTES: usize = 4096;
/// Maximum allowed character/byte length for `jti`, `bot_id`, and `grant_id` (`DEP-SPB-06`).
pub const BOT_ASSERTION_MAX_ID_LEN: usize = 128;
/// Maximum allowed number of `path_prefixes` entries (`DEP-SPB-06`).
pub const BOT_ASSERTION_MAX_PATH_PREFIXES: usize = 64;
/// Reserved anonymous principal identifier that can never be delegated (`DEP-SPB-06`).
pub const RESERVED_ANONYMOUS_USER: &str = "__anonymous__";

/// Closed four-scope allowlist granted to delegated service-principal bots (`ADR-SPB-03`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum BotScope {
    CodeRead,
    ClRead,
    ClCollabWrite,
    TracesRead,
}

impl BotScope {
    pub fn parse(raw: &str) -> Option<Self> {
        match raw {
            "code:read" => Some(Self::CodeRead),
            "cl:read" => Some(Self::ClRead),
            "cl:collab_write" => Some(Self::ClCollabWrite),
            "traces:read" => Some(Self::TracesRead),
            _ => None,
        }
    }

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::CodeRead => "code:read",
            Self::ClRead => "cl:read",
            Self::ClCollabWrite => "cl:collab_write",
            Self::TracesRead => "traces:read",
        }
    }

    pub const fn cedar_action(self) -> ActionEnum {
        match self {
            Self::CodeRead | Self::ClRead | Self::TracesRead => ActionEnum::ViewRepo,
            Self::ClCollabWrite => ActionEnum::CollaborateChangeList,
        }
    }
}

/// Verified delegated bot identity and narrowed authorization scope attached to Axum request
/// extensions after cryptographic and structural validation succeeds.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DelegatedBotContext {
    pub jti: String,
    pub bot_id: String,
    pub bot_slug: String,
    pub delegator_username: String,
    pub grant_id: String,
    pub scopes: HashSet<BotScope>,
    pub path_prefixes: Vec<CanonicalPathPrefix>,
    pub request_scope: RequestScope,
    pub iat: i64,
    pub exp: i64,
    pub kid: String,
}

impl DelegatedBotContext {
    pub fn has_scope(&self, scope: BotScope) -> bool {
        self.scopes.contains(&scope)
    }
}

/// Verified identity metadata retained when an authenticated assertion fails an authorization
/// check (e.g. an unknown scope outside the 4-scope allowlist), allowing outer audit layers to
/// emit a dual-principal `403` record without exposing raw JWT material.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VerifiedBotIdentity {
    pub jti: String,
    pub bot_id: String,
    pub bot_slug: String,
    pub delegator_username: String,
    pub grant_id: String,
    pub kid: String,
}

/// Deterministic `401` (authentication/format) vs `403` (authorization) failure outcomes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BotAssertionError {
    Unauthorized {
        reason: &'static str,
    },
    Forbidden {
        reason: &'static str,
        identity: Box<VerifiedBotIdentity>,
    },
}

impl BotAssertionError {
    pub const fn status_code(&self) -> StatusCode {
        match self {
            Self::Unauthorized { .. } => StatusCode::UNAUTHORIZED,
            Self::Forbidden { .. } => StatusCode::FORBIDDEN,
        }
    }

    pub const fn reason(&self) -> &'static str {
        match self {
            Self::Unauthorized { reason } | Self::Forbidden { reason, .. } => reason,
        }
    }
}

#[derive(Deserialize)]
struct JwtHeader {
    alg: String,
    #[serde(default)]
    typ: Option<String>,
    #[serde(default)]
    kid: Option<String>,
}

#[derive(Deserialize)]
struct RawAssertionClaims {
    iss: String,
    aud: String,
    jti: String,
    iat: i64,
    exp: i64,
    bot_id: String,
    bot_slug: String,
    delegator_username: String,
    grant_id: String,
    scopes: Vec<String>,
    path_prefixes: Vec<String>,
}

/// Returns `true` if `headers` contains at least one `X-Mega-Service-Assertion` header.
pub fn has_bot_assertion_header(headers: &HeaderMap) -> bool {
    headers.contains_key(BOT_ASSERTION_HEADER)
}

/// Verify `X-Mega-Service-Assertion` against the active `[bot_auth]` configuration using the
/// current system Unix timestamp.
pub fn verify_service_assertion(
    headers: &HeaderMap,
    config: &BotAuthConfig,
    push_policy: PushPolicy,
) -> Result<DelegatedBotContext, BotAssertionError> {
    let now_unix_secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| BotAssertionError::Unauthorized {
            reason: "system_clock_before_unix_epoch",
        })?
        .as_secs();
    let now_i64 = i64::try_from(now_unix_secs).map_err(|_| BotAssertionError::Unauthorized {
        reason: "system_clock_overflow",
    })?;
    verify_service_assertion_at(headers, config, push_policy, now_i64)
}

/// Deterministic verifier accepting an explicit Unix timestamp (`now_unix_secs`) for boundary
/// testing and pure verification.
pub fn verify_service_assertion_at(
    headers: &HeaderMap,
    config: &BotAuthConfig,
    push_policy: PushPolicy,
    now_unix_secs: i64,
) -> Result<DelegatedBotContext, BotAssertionError> {
    // 1. Feature & mode fail-closed check (401 before any claim parsing).
    if !config.enabled {
        return Err(BotAssertionError::Unauthorized {
            reason: "bot_auth_disabled",
        });
    }
    if push_policy != PushPolicy::Review {
        return Err(BotAssertionError::Unauthorized {
            reason: "bot_auth_requires_review_mode",
        });
    }

    // 2. Credential mutual exclusion: never combine X-Mega-Service-Assertion with Cookie or
    //    Authorization (zero fallback to human session or Mono PAT).
    if headers.contains_key(header::COOKIE) || headers.contains_key(header::AUTHORIZATION) {
        return Err(BotAssertionError::Unauthorized {
            reason: "credential_mutual_exclusion",
        });
    }

    // 3. Extract exactly one valid UTF-8 X-Mega-Service-Assertion header within 4096 bytes.
    let mut header_values = headers.get_all(BOT_ASSERTION_HEADER).iter();
    let Some(first_val) = header_values.next() else {
        return Err(BotAssertionError::Unauthorized {
            reason: "missing_assertion_header",
        });
    };
    if header_values.next().is_some() {
        return Err(BotAssertionError::Unauthorized {
            reason: "duplicate_assertion_header",
        });
    }
    let raw_token = first_val
        .to_str()
        .map_err(|_| BotAssertionError::Unauthorized {
            reason: "invalid_assertion_encoding",
        })?;
    if raw_token.is_empty() || raw_token.len() > BOT_ASSERTION_MAX_BYTES {
        return Err(BotAssertionError::Unauthorized {
            reason: "assertion_size_out_of_bounds",
        });
    }
    if raw_token.bytes().any(|b| b.is_ascii_whitespace()) {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_assertion_whitespace",
        });
    }

    // 4. Split compact JWS into exactly 3 non-empty segments.
    let mut parts = raw_token.split('.');
    let (Some(header_b64), Some(payload_b64), Some(sig_b64), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Err(BotAssertionError::Unauthorized {
            reason: "malformed_jwt_segments",
        });
    };
    if header_b64.is_empty() || payload_b64.is_empty() || sig_b64.is_empty() {
        return Err(BotAssertionError::Unauthorized {
            reason: "empty_jwt_segment",
        });
    }

    // 5. Decode and validate JWS header (alg == "HS256", typ omitted or "JWT", known kid).
    let header_bytes =
        URL_SAFE_NO_PAD
            .decode(header_b64)
            .map_err(|_| BotAssertionError::Unauthorized {
                reason: "invalid_jwt_header_base64",
            })?;
    let jwt_header: JwtHeader =
        serde_json::from_slice(&header_bytes).map_err(|_| BotAssertionError::Unauthorized {
            reason: "invalid_jwt_header_json",
        })?;
    if jwt_header.alg != "HS256" {
        return Err(BotAssertionError::Unauthorized {
            reason: "unsupported_jwt_alg",
        });
    }
    if let Some(typ) = jwt_header.typ.as_deref()
        && typ != "JWT"
    {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_jwt_typ",
        });
    }
    let kid = jwt_header
        .kid
        .as_deref()
        .filter(|k| !k.trim().is_empty())
        .ok_or(BotAssertionError::Unauthorized {
            reason: "missing_jwt_kid",
        })?;

    let signing_secret =
        resolve_signing_secret(config, kid).ok_or(BotAssertionError::Unauthorized {
            reason: "unknown_jwt_kid",
        })?;

    // 6. Constant-time HMAC-SHA256 verification before trusting any payload claim.
    let sig_bytes =
        URL_SAFE_NO_PAD
            .decode(sig_b64)
            .map_err(|_| BotAssertionError::Unauthorized {
                reason: "invalid_jwt_signature_base64",
            })?;
    let mut signing_input = String::with_capacity(header_b64.len() + 1 + payload_b64.len());
    signing_input.push_str(header_b64);
    signing_input.push('.');
    signing_input.push_str(payload_b64);

    let hmac_key = ring::hmac::Key::new(ring::hmac::HMAC_SHA256, signing_secret.as_bytes());
    ring::hmac::verify(&hmac_key, signing_input.as_bytes(), &sig_bytes).map_err(|_| {
        BotAssertionError::Unauthorized {
            reason: "invalid_jwt_signature",
        }
    })?;

    // 7. Decode and validate claims against shared wire protocol + DEP-SPB-06 strict bounds.
    let payload_bytes =
        URL_SAFE_NO_PAD
            .decode(payload_b64)
            .map_err(|_| BotAssertionError::Unauthorized {
                reason: "invalid_jwt_payload_base64",
            })?;
    let claims: RawAssertionClaims =
        serde_json::from_slice(&payload_bytes).map_err(|_| BotAssertionError::Unauthorized {
            reason: "invalid_jwt_payload_json",
        })?;

    if claims.iss != config.issuer {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_jwt_issuer",
        });
    }
    if claims.aud != config.audience {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_jwt_audience",
        });
    }

    // Exact time inequalities:
    //   0 < exp - iat <= 60
    //   now >= iat - max_skew_secs
    //   now <= exp + max_skew_secs
    if config.max_skew_secs > BOT_AUTH_MAX_SKEW_SECS {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_server_skew_config",
        });
    }
    let ttl = claims
        .exp
        .checked_sub(claims.iat)
        .ok_or(BotAssertionError::Unauthorized {
            reason: "invalid_jwt_time_overflow",
        })?;
    let max_ttl =
        i64::try_from(BOT_ASSERTION_MAX_TTL_SECS).map_err(|_| BotAssertionError::Unauthorized {
            reason: "invalid_server_ttl_const",
        })?;
    if ttl <= 0 || ttl > max_ttl {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_jwt_ttl",
        });
    }
    let skew =
        i64::try_from(config.max_skew_secs).map_err(|_| BotAssertionError::Unauthorized {
            reason: "invalid_server_skew_config",
        })?;
    let earliest_valid = claims
        .iat
        .checked_sub(skew)
        .ok_or(BotAssertionError::Unauthorized {
            reason: "invalid_jwt_time_overflow",
        })?;
    let latest_valid = claims
        .exp
        .checked_add(skew)
        .ok_or(BotAssertionError::Unauthorized {
            reason: "invalid_jwt_time_overflow",
        })?;
    if now_unix_secs < earliest_valid {
        return Err(BotAssertionError::Unauthorized {
            reason: "assertion_not_yet_valid",
        });
    }
    if now_unix_secs > latest_valid {
        return Err(BotAssertionError::Unauthorized {
            reason: "assertion_expired",
        });
    }

    // DEP-SPB-06 identifier and delegator bounds (401 on malformed identity claims).
    if !is_valid_bounded_id(&claims.jti) {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_jti",
        });
    }
    if !is_valid_bounded_id(&claims.bot_id) {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_bot_id",
        });
    }
    if !is_valid_bounded_id(&claims.grant_id) {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_grant_id",
        });
    }
    if !is_valid_bot_slug(&claims.bot_slug) {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_bot_slug",
        });
    }
    if !is_valid_delegator_username(&claims.delegator_username) {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_delegator_username",
        });
    }

    // Path prefixes: 1..=64 canonical CPS prefixes (401 on empty/overflow/non-canonical).
    if claims.path_prefixes.is_empty()
        || claims.path_prefixes.len() > BOT_ASSERTION_MAX_PATH_PREFIXES
    {
        return Err(BotAssertionError::Unauthorized {
            reason: "invalid_path_prefixes_count",
        });
    }
    let mut parsed_prefixes = Vec::with_capacity(claims.path_prefixes.len());
    for raw_prefix in &claims.path_prefixes {
        if !raw_prefix.starts_with('/') {
            return Err(BotAssertionError::Unauthorized {
                reason: "invalid_path_prefix",
            });
        }
        let prefix =
            CanonicalPathPrefix::new(raw_prefix).map_err(|_| BotAssertionError::Unauthorized {
                reason: "invalid_path_prefix",
            })?;
        if prefix.as_str() != raw_prefix {
            return Err(BotAssertionError::Unauthorized {
                reason: "non_canonical_path_prefix",
            });
        }
        parsed_prefixes.push(prefix);
    }

    // Empty scopes array is a structural error -> 401 Unauthorized.
    if claims.scopes.is_empty() {
        return Err(BotAssertionError::Unauthorized {
            reason: "empty_scopes",
        });
    }

    // 8. Authorization scope allowlist check: any scope outside the 4-scope allowlist after valid
    //    cryptographic verification fails closed with 403 Forbidden (for outer audit capture).
    let mut scopes = HashSet::with_capacity(claims.scopes.len());
    let mut allowed_actions = HashSet::new();
    for raw_scope in &claims.scopes {
        let Some(parsed_scope) = BotScope::parse(raw_scope) else {
            return Err(BotAssertionError::Forbidden {
                reason: "unknown_bot_scope",
                identity: Box::new(VerifiedBotIdentity {
                    jti: claims.jti,
                    bot_id: claims.bot_id,
                    bot_slug: claims.bot_slug,
                    delegator_username: claims.delegator_username,
                    grant_id: claims.grant_id,
                    kid: kid.to_string(),
                }),
            });
        };
        allowed_actions.insert(parsed_scope.cedar_action());
        scopes.insert(parsed_scope);
    }

    let request_scope = RequestScope::restricted(allowed_actions, parsed_prefixes.clone());

    Ok(DelegatedBotContext {
        jti: claims.jti,
        bot_id: claims.bot_id,
        bot_slug: claims.bot_slug,
        delegator_username: claims.delegator_username,
        grant_id: claims.grant_id,
        scopes,
        path_prefixes: parsed_prefixes,
        request_scope,
        iat: claims.iat,
        exp: claims.exp,
        kid: kid.to_string(),
    })
}

fn resolve_signing_secret<'a>(config: &'a BotAuthConfig, kid: &str) -> Option<&'a str> {
    if config.kid.as_deref().map(str::trim) == Some(kid) {
        let raw = config.hmac_secret.as_ref()?.expose_secret();
        if !raw.trim().is_empty() && raw.len() >= BOT_AUTH_MIN_HMAC_SECRET_BYTES {
            return Some(raw);
        }
        return None;
    }
    if config.previous_kid.as_deref().map(str::trim) == Some(kid) {
        let raw = config.previous_hmac_secret.as_ref()?.expose_secret();
        if !raw.trim().is_empty() && raw.len() >= BOT_AUTH_MIN_HMAC_SECRET_BYTES {
            return Some(raw);
        }
        return None;
    }
    None
}

fn is_valid_bounded_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= BOT_ASSERTION_MAX_ID_LEN
        && value.trim() == value
        && !value.chars().any(char::is_control)
}

/// Validates `^[a-z0-9][a-z0-9._-]{1,62}$` (`DEP-SPB-06`).
fn is_valid_bot_slug(slug: &str) -> bool {
    let bytes = slug.as_bytes();
    if !(2..=63).contains(&bytes.len()) {
        return false;
    }
    let first = bytes[0];
    if !(first.is_ascii_lowercase() || first.is_ascii_digit()) {
        return false;
    }
    bytes[1..]
        .iter()
        .all(|&b| b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'.' | b'_' | b'-'))
}

fn is_valid_delegator_username(username: &str) -> bool {
    !username.is_empty()
        && username.trim() == username
        && username != RESERVED_ANONYMOUS_USER
        && !username.chars().any(char::is_control)
}

fn is_valid_route_segment(seg: &str) -> bool {
    if seg.is_empty() || seg == "." || seg == ".." {
        return false;
    }
    if seg
        .bytes()
        .any(|b| b == b'\\' || b == 0 || b.is_ascii_control())
    {
        return false;
    }
    let lower = seg.to_ascii_lowercase();
    !lower.contains("%2f") && !lower.contains("%5c") && !lower.contains("%00")
}

/// Exact-segment classifier for the closed 28-route delegated bot allowlist (`ADR-SPB-03`,
/// `SPB-10`).
///
/// Never performs prefix matching: `GET /api/v1/tree` does **not** match
/// `GET /api/v1/tree/path-can-clone`, and any traversal segment (`.` / `..`), duplicate/trailing
/// slash, control byte, backslash, or percent-encoded slash (`%2f`/`%2F`/`%5c`) returns `None`.
pub fn classify_bot_route(method: &Method, path: &str) -> Option<BotScope> {
    let rest = path.strip_prefix('/')?;
    if rest.is_empty() {
        return None;
    }
    let segments: Vec<&str> = rest.split('/').collect();
    if !segments.iter().all(|s| is_valid_route_segment(s)) {
        return None;
    }

    match (method, segments.as_slice()) {
        // code:read (8 routes)
        (&Method::GET, ["api", "v1", "latest-commit"])
        | (&Method::GET, ["api", "v1", "tree", "commit-info"])
        | (&Method::GET, ["api", "v1", "blame"])
        | (&Method::GET, ["api", "v1", "tree", "content-hash"])
        | (&Method::GET, ["api", "v1", "tree", "dir-hash"])
        | (&Method::GET, ["api", "v1", "tree"])
        | (&Method::GET, ["api", "v1", "blob"])
        | (&Method::POST, ["api", "v1", "edit", "diff-preview"]) => Some(BotScope::CodeRead),

        // cl:read (8 routes)
        (&Method::POST, ["api", "v1", "cl", "list"])
        | (&Method::GET, ["api", "v1", "cl", _, "detail"])
        | (&Method::GET, ["api", "v1", "cl", _, "merge-box"])
        | (&Method::GET, ["api", "v1", "cl", _, "mui-tree"])
        | (&Method::GET, ["api", "v1", "cl", _, "files-list"])
        | (&Method::GET, ["api", "v1", "cl", _, "update-status"])
        | (&Method::GET, ["api", "v1", "cl", _, "commits"])
        | (&Method::POST, ["api", "v1", "cl", _, "files-changed"]) => Some(BotScope::ClRead),

        // cl:collab_write (3 routes)
        (&Method::POST, ["api", "v1", "cl", _, "comment"])
        | (&Method::POST, ["api", "v1", "cl", _, "title"])
        | (&Method::POST, ["api", "v1", "cl", _, "status"]) => Some(BotScope::ClCollabWrite),

        // traces:read (9 routes)
        (&Method::GET, ["api", "v1", "traces", "capabilities"])
        | (&Method::GET, ["api", "v1", "traces", "targets", "resolve"])
        | (&Method::GET, ["api", "v1", "traces", "targets", _, "streams"])
        | (&Method::GET, ["api", "v1", "traces", "streams", _, "search"])
        | (&Method::GET, ["api", "v1", "traces", "streams", _, "sessions"])
        | (&Method::GET, ["api", "v1", "traces", "streams", _, "sessions", _])
        | (
            &Method::GET,
            [
                "api",
                "v1",
                "traces",
                "streams",
                _,
                "sessions",
                _,
                "checkpoints",
            ],
        )
        | (
            &Method::GET,
            [
                "api",
                "v1",
                "traces",
                "streams",
                _,
                "sessions",
                _,
                "checkpoints",
                _,
            ],
        )
        | (
            &Method::GET,
            [
                "api",
                "v1",
                "traces",
                "streams",
                _,
                "sessions",
                _,
                "checkpoints",
                _,
                "transcript",
            ],
        ) => Some(BotScope::TracesRead),

        _ => None,
    }
}

/// Global outermost default-deny middleware for delegated bot assertions (`SPB-10`).
///
/// Mounted outside `reject_disabled_traces` on the root `http_server` router so it covers every
/// surface uniformly (`/api/v1/*`, `/api/v1/lfs/*`, `/info/lfs/*`, `/api/v2/*`, `/v2/*`, Git
/// Smart HTTP `/{*path}`, and storage-only routes):
/// 1. Requests without `X-Mega-Service-Assertion` pass through in O(1) with zero allocations.
/// 2. Requests carrying the header fail closed with `401` on authentication/format/disabled/mode
///    errors before any authorization or inner middleware runs.
/// 3. Cryptographically verified assertions fail closed with `403` on unknown scopes, non-`enforce`
///    Cedar mode, non-allowlisted routes, or missing required `BotScope`.
/// 4. Passing requests receive `DelegatedBotContext` in Axum request extensions.
#[allow(clippy::too_many_arguments)]
async fn audit_bot_deny(
    storage: &Storage,
    bot_id: &str,
    bot_slug: &str,
    delegator_username: &str,
    grant_id: &str,
    jti: &str,
    action: &str,
    method: &Method,
    path: &str,
    reason: &str,
) {
    use crate::{
        callisto::sea_orm_active_enums::AuditActionEnum,
        jupiter::storage::audit_storage::BotAuditEvent,
    };

    let event = match BotAuditEvent::new(
        bot_id,
        bot_slug,
        delegator_username,
        grant_id,
        jti,
        action,
        method.as_str(),
        path,
        "deny",
        reason,
    ) {
        Ok(event) => event,
        Err(err) => {
            tracing::error!(
                event = "bot_deny_audit_event_invalid",
                bot_id,
                bot_slug,
                jti,
                reason,
                error = %err,
                "failed to construct bot 403 deny audit event; preserving 403 response"
            );
            return;
        }
    };

    if let Err(err) = storage
        .audit_storage()
        .log_bot_audit(AuditActionEnum::Access, 0, &event)
        .await
    {
        tracing::error!(
            event = "bot_deny_audit_persist_failed",
            bot_id,
            bot_slug,
            jti,
            reason,
            error = %err,
            "failed to persist bot 403 deny audit row; preserving 403 response"
        );
    }
}

pub async fn bot_assertion_guard(
    State(storage): State<Storage>,
    mut req: Request<Body>,
    next: Next,
) -> Response {
    if !has_bot_assertion_header(req.headers()) {
        return next.run(req).await;
    }

    let method = req.method().clone();
    let path = req.uri().path().to_string();
    let config = storage.config();

    let ctx = match verify_service_assertion(
        req.headers(),
        &config.bot_auth,
        config.monorepo.push_policy.clone(),
    ) {
        Ok(ctx) => ctx,
        Err(BotAssertionError::Unauthorized { reason }) => {
            // SPB-06: unverified 401 rejections log a sanitized warning ONLY
            // and write 0 rows to `audit_logs` to prevent forged write amplification.
            tracing::warn!(
                event = "bot_assertion_unauthorized",
                reason,
                method = %method,
                path = %path,
                "delegated bot assertion rejected with 401"
            );
            return StatusCode::UNAUTHORIZED.into_response();
        }
        Err(BotAssertionError::Forbidden { reason, identity }) => {
            tracing::warn!(
                event = "bot_assertion_forbidden",
                reason,
                bot_id = %identity.bot_id,
                bot_slug = %identity.bot_slug,
                delegator_username = %identity.delegator_username,
                jti = %identity.jti,
                method = %method,
                path = %path,
                "delegated bot assertion rejected with 403"
            );
            audit_bot_deny(
                &storage,
                &identity.bot_id,
                &identity.bot_slug,
                &identity.delegator_username,
                &identity.grant_id,
                &identity.jti,
                "bot_assertion",
                &method,
                &path,
                reason,
            )
            .await;
            return StatusCode::FORBIDDEN.into_response();
        }
    };

    if config.cedar.enforcement != "enforce" {
        tracing::warn!(
            event = "bot_assertion_forbidden",
            reason = "cedar_not_enforced",
            bot_id = %ctx.bot_id,
            bot_slug = %ctx.bot_slug,
            delegator_username = %ctx.delegator_username,
            jti = %ctx.jti,
            method = %method,
            path = %path,
            "delegated bot request rejected because cedar.enforcement != enforce"
        );
        audit_bot_deny(
            &storage,
            &ctx.bot_id,
            &ctx.bot_slug,
            &ctx.delegator_username,
            &ctx.grant_id,
            &ctx.jti,
            "bot_assertion",
            &method,
            &path,
            "cedar_not_enforced",
        )
        .await;
        return StatusCode::FORBIDDEN.into_response();
    }

    let Some(required_scope) = classify_bot_route(&method, &path) else {
        tracing::warn!(
            event = "bot_assertion_forbidden",
            reason = "route_not_allowlisted",
            bot_id = %ctx.bot_id,
            bot_slug = %ctx.bot_slug,
            delegator_username = %ctx.delegator_username,
            jti = %ctx.jti,
            method = %method,
            path = %path,
            "delegated bot request rejected on non-allowlisted route"
        );
        audit_bot_deny(
            &storage,
            &ctx.bot_id,
            &ctx.bot_slug,
            &ctx.delegator_username,
            &ctx.grant_id,
            &ctx.jti,
            "bot_assertion",
            &method,
            &path,
            "route_not_allowlisted",
        )
        .await;
        return StatusCode::FORBIDDEN.into_response();
    };

    if !ctx.has_scope(required_scope) {
        tracing::warn!(
            event = "bot_assertion_forbidden",
            reason = "missing_required_scope",
            required_scope = required_scope.as_str(),
            bot_id = %ctx.bot_id,
            bot_slug = %ctx.bot_slug,
            delegator_username = %ctx.delegator_username,
            jti = %ctx.jti,
            method = %method,
            path = %path,
            "delegated bot request rejected for missing required scope"
        );
        audit_bot_deny(
            &storage,
            &ctx.bot_id,
            &ctx.bot_slug,
            &ctx.delegator_username,
            &ctx.grant_id,
            &ctx.jti,
            required_scope.as_str(),
            &method,
            &path,
            "missing_required_scope",
        )
        .await;
        return StatusCode::FORBIDDEN.into_response();
    }

    let audit_bot_id = ctx.bot_id.clone();
    let audit_bot_slug = ctx.bot_slug.clone();
    let audit_delegator = ctx.delegator_username.clone();
    let audit_grant_id = ctx.grant_id.clone();
    let audit_jti = ctx.jti.clone();
    req.extensions_mut().insert(ctx);

    let response = next.run(req).await;
    // SPB-06: Single-point capture of ALL downstream verified 403 denials
    // (`cedar_guard`, all 8 `preview_router` `code:read` routes, and `cl_router`
    // `update_cl_status` 403). Traces uniform 404 responses write 0 rows.
    if response.status() == StatusCode::FORBIDDEN {
        audit_bot_deny(
            &storage,
            &audit_bot_id,
            &audit_bot_slug,
            &audit_delegator,
            &audit_grant_id,
            &audit_jti,
            required_scope.as_str(),
            &method,
            &path,
            "downstream_forbidden",
        )
        .await;
    }
    response
}

#[cfg(test)]
pub(crate) mod tests {
    use axum::http::HeaderValue;
    use serde_json::{Value, json};

    use super::*;
    use crate::config::secret::SecretString;

    #[tokio::test]
    async fn k8s_readiness_forged_assertion_401() {
        use axum::{body::Body, http::Request};
        use tower::ServiceExt;

        for policy in [
            crate::config::PushPolicy::Trunk,
            crate::config::PushPolicy::Review,
        ] {
            let (_dir, app, _storage, _redis) =
                crate::server::http_server::tests::probe_app(policy).await;
            for path in ["/healthz", "/readyz"] {
                let request = Request::get(path)
                    .header(BOT_ASSERTION_HEADER, "invalid")
                    .body(Body::empty())
                    .unwrap();
                let response = app.clone().oneshot(request).await.unwrap();
                assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
            }
        }
    }

    pub(crate) const GOLDEN_PRIMARY_KID: &str = "bot-hmac-2026-12";
    pub(crate) const GOLDEN_PRIMARY_SECRET: &str = "mega2-golden-primary-hmac-secret-0123456789";
    pub(crate) const GOLDEN_PREVIOUS_KID: &str = "bot-hmac-2026-11";
    pub(crate) const GOLDEN_PREVIOUS_SECRET: &str = "mega2-golden-previous-hmac-secret-987654321";
    pub(crate) const GOLDEN_IAT: i64 = 1_796_400_000;

    pub(crate) fn test_bot_auth_config() -> BotAuthConfig {
        BotAuthConfig {
            enabled: true,
            issuer: "megaui".to_string(),
            audience: "mega2".to_string(),
            kid: Some(GOLDEN_PRIMARY_KID.to_string()),
            hmac_secret: Some(SecretString::new(GOLDEN_PRIMARY_SECRET)),
            previous_kid: Some(GOLDEN_PREVIOUS_KID.to_string()),
            previous_hmac_secret: Some(SecretString::new(GOLDEN_PREVIOUS_SECRET)),
            max_skew_secs: 10,
        }
    }

    pub(crate) fn sign_hs256_jwt(header: &Value, claims: &Value, secret: &str) -> String {
        let header_b64 = URL_SAFE_NO_PAD.encode(serde_json::to_vec(header).unwrap());
        let payload_b64 = URL_SAFE_NO_PAD.encode(serde_json::to_vec(claims).unwrap());
        let signing_input = format!("{header_b64}.{payload_b64}");
        let key = ring::hmac::Key::new(ring::hmac::HMAC_SHA256, secret.as_bytes());
        let sig = ring::hmac::sign(&key, signing_input.as_bytes());
        let sig_b64 = URL_SAFE_NO_PAD.encode(sig.as_ref());
        format!("{signing_input}.{sig_b64}")
    }

    pub(crate) fn golden_header(kid: &str) -> Value {
        json!({
            "alg": "HS256",
            "typ": "JWT",
            "kid": kid,
        })
    }

    pub(crate) fn golden_claims() -> Value {
        json!({
            "iss": "megaui",
            "aud": "mega2",
            "jti": "jti-golden-0001",
            "iat": GOLDEN_IAT,
            "exp": GOLDEN_IAT + 60,
            "bot_id": "bot-uuid-0001",
            "bot_slug": "review.helper-1",
            "delegator_username": "alice",
            "grant_id": "grant-uuid-0001",
            "scopes": ["code:read", "cl:read", "cl:collab_write", "traces:read"],
            "path_prefixes": ["/project/core", "/third-party/sdk"],
        })
    }

    fn headers_with_token(token: &str) -> HeaderMap {
        let mut headers = HeaderMap::new();
        headers.insert(
            BOT_ASSERTION_HEADER,
            HeaderValue::from_str(token).expect("valid header value"),
        );
        headers
    }

    #[test]
    fn spb03_golden_vectors_primary_and_previous_kid_succeed() {
        let cfg = test_bot_auth_config();
        let claims = golden_claims();

        // Primary kid with typ="JWT"
        let primary_token = sign_hs256_jwt(
            &golden_header(GOLDEN_PRIMARY_KID),
            &claims,
            GOLDEN_PRIMARY_SECRET,
        );
        let ctx = verify_service_assertion_at(
            &headers_with_token(&primary_token),
            &cfg,
            PushPolicy::Review,
            GOLDEN_IAT + 15,
        )
        .expect("primary kid golden vector must succeed");
        assert_eq!(ctx.jti, "jti-golden-0001");
        assert_eq!(ctx.bot_id, "bot-uuid-0001");
        assert_eq!(ctx.bot_slug, "review.helper-1");
        assert_eq!(ctx.delegator_username, "alice");
        assert_eq!(ctx.grant_id, "grant-uuid-0001");
        assert_eq!(ctx.kid, GOLDEN_PRIMARY_KID);
        assert!(ctx.has_scope(BotScope::CodeRead));
        assert!(ctx.has_scope(BotScope::ClRead));
        assert!(ctx.has_scope(BotScope::ClCollabWrite));
        assert!(ctx.has_scope(BotScope::TracesRead));
        assert!(
            ctx.request_scope
                .allows(ActionEnum::ViewRepo, "/project/core/src/lib.rs")
        );
        assert!(
            ctx.request_scope
                .allows(ActionEnum::CollaborateChangeList, "/third-party/sdk")
        );
        assert!(
            !ctx.request_scope
                .allows(ActionEnum::ViewRepo, "/project/core2")
        );
        assert!(
            !ctx.request_scope
                .allows(ActionEnum::PushRepo, "/project/core")
        );

        // Previous kid (2-slot rotation) and omitted `typ`
        let prev_header = json!({
            "alg": "HS256",
            "kid": GOLDEN_PREVIOUS_KID,
        });
        let prev_token = sign_hs256_jwt(&prev_header, &claims, GOLDEN_PREVIOUS_SECRET);
        let prev_ctx = verify_service_assertion_at(
            &headers_with_token(&prev_token),
            &cfg,
            PushPolicy::Review,
            GOLDEN_IAT + 15,
        )
        .expect("previous kid with omitted typ must succeed");
        assert_eq!(prev_ctx.kid, GOLDEN_PREVIOUS_KID);
    }

    #[test]
    fn spb03_disabled_trunk_and_credential_mutual_exclusion_return_401() {
        let cfg = test_bot_auth_config();
        let token = sign_hs256_jwt(
            &golden_header(GOLDEN_PRIMARY_KID),
            &golden_claims(),
            GOLDEN_PRIMARY_SECRET,
        );

        // bot_auth.enabled == false -> 401
        let mut disabled = cfg.clone();
        disabled.enabled = false;
        let err = verify_service_assertion_at(
            &headers_with_token(&token),
            &disabled,
            PushPolicy::Review,
            GOLDEN_IAT,
        )
        .expect_err("disabled bot_auth must fail with 401");
        assert_eq!(err.status_code(), StatusCode::UNAUTHORIZED);

        // PushPolicy::Trunk -> 401
        let err = verify_service_assertion_at(
            &headers_with_token(&token),
            &cfg,
            PushPolicy::Trunk,
            GOLDEN_IAT,
        )
        .expect_err("trunk mode must fail with 401");
        assert_eq!(err.status_code(), StatusCode::UNAUTHORIZED);

        // Mutual exclusion with Cookie -> 401
        let mut with_cookie = headers_with_token(&token);
        with_cookie.insert(
            header::COOKIE,
            HeaderValue::from_static("better-auth.session_token=abc"),
        );
        let err = verify_service_assertion_at(&with_cookie, &cfg, PushPolicy::Review, GOLDEN_IAT)
            .expect_err("assertion + Cookie must fail with 401");
        assert_eq!(err.status_code(), StatusCode::UNAUTHORIZED);

        // Mutual exclusion with Authorization -> 401
        let mut with_auth = headers_with_token(&token);
        with_auth.insert(
            header::AUTHORIZATION,
            HeaderValue::from_static("Bearer mono_pat_123"),
        );
        let err = verify_service_assertion_at(&with_auth, &cfg, PushPolicy::Review, GOLDEN_IAT)
            .expect_err("assertion + Authorization must fail with 401");
        assert_eq!(err.status_code(), StatusCode::UNAUTHORIZED);
    }

    #[test]
    fn spb03_header_size_alg_typ_kid_and_signature_checks_return_401() {
        let cfg = test_bot_auth_config();
        let claims = golden_claims();

        // > 4096 bytes -> 401
        let oversized = "a".repeat(BOT_ASSERTION_MAX_BYTES + 1);
        let err = verify_service_assertion_at(
            &headers_with_token(&oversized),
            &cfg,
            PushPolicy::Review,
            GOLDEN_IAT,
        )
        .expect_err(">4096B assertion must fail with 401");
        assert_eq!(err.status_code(), StatusCode::UNAUTHORIZED);

        // alg != HS256 -> 401
        for bad_alg in ["none", "HS512", "RS256", "EdDSA"] {
            let tok = sign_hs256_jwt(
                &json!({"alg": bad_alg, "typ": "JWT", "kid": GOLDEN_PRIMARY_KID}),
                &claims,
                GOLDEN_PRIMARY_SECRET,
            );
            let err = verify_service_assertion_at(
                &headers_with_token(&tok),
                &cfg,
                PushPolicy::Review,
                GOLDEN_IAT,
            )
            .expect_err("bad alg must fail with 401");
            assert_eq!(err.status_code(), StatusCode::UNAUTHORIZED);
        }

        // Invalid typ -> 401 (DEP-SPB-06)
        let bad_typ = sign_hs256_jwt(
            &json!({"alg": "HS256", "typ": "at+jwt", "kid": GOLDEN_PRIMARY_KID}),
            &claims,
            GOLDEN_PRIMARY_SECRET,
        );
        assert_eq!(
            verify_service_assertion_at(
                &headers_with_token(&bad_typ),
                &cfg,
                PushPolicy::Review,
                GOLDEN_IAT,
            )
            .unwrap_err()
            .status_code(),
            StatusCode::UNAUTHORIZED
        );

        // Unknown kid -> 401
        let unknown_kid = sign_hs256_jwt(
            &golden_header("kid-unknown"),
            &claims,
            GOLDEN_PRIMARY_SECRET,
        );
        assert_eq!(
            verify_service_assertion_at(
                &headers_with_token(&unknown_kid),
                &cfg,
                PushPolicy::Review,
                GOLDEN_IAT,
            )
            .unwrap_err()
            .status_code(),
            StatusCode::UNAUTHORIZED
        );

        // Wrong secret / tampered signature -> 401
        let wrong_sig = sign_hs256_jwt(
            &golden_header(GOLDEN_PRIMARY_KID),
            &claims,
            "wrong-secret-012345678901234567890123456789",
        );
        assert_eq!(
            verify_service_assertion_at(
                &headers_with_token(&wrong_sig),
                &cfg,
                PushPolicy::Review,
                GOLDEN_IAT,
            )
            .unwrap_err()
            .status_code(),
            StatusCode::UNAUTHORIZED
        );

        // Wrong iss / aud -> 401
        let mut bad_iss = claims.clone();
        bad_iss["iss"] = json!("other-issuer");
        let tok_iss = sign_hs256_jwt(
            &golden_header(GOLDEN_PRIMARY_KID),
            &bad_iss,
            GOLDEN_PRIMARY_SECRET,
        );
        assert_eq!(
            verify_service_assertion_at(
                &headers_with_token(&tok_iss),
                &cfg,
                PushPolicy::Review,
                GOLDEN_IAT,
            )
            .unwrap_err()
            .status_code(),
            StatusCode::UNAUTHORIZED
        );

        let mut bad_aud = claims.clone();
        bad_aud["aud"] = json!("other-aud");
        let tok_aud = sign_hs256_jwt(
            &golden_header(GOLDEN_PRIMARY_KID),
            &bad_aud,
            GOLDEN_PRIMARY_SECRET,
        );
        assert_eq!(
            verify_service_assertion_at(
                &headers_with_token(&tok_aud),
                &cfg,
                PushPolicy::Review,
                GOLDEN_IAT,
            )
            .unwrap_err()
            .status_code(),
            StatusCode::UNAUTHORIZED
        );
    }

    #[test]
    fn spb03_exact_time_inequalities_and_double_skew_revocation_bound() {
        let cfg = test_bot_auth_config(); // max_skew_secs = 10
        let skew = cfg.max_skew_secs as i64;

        // exp <= iat -> 401
        for bad_exp in [GOLDEN_IAT, GOLDEN_IAT - 1] {
            let mut c = golden_claims();
            c["exp"] = json!(bad_exp);
            let tok = sign_hs256_jwt(
                &golden_header(GOLDEN_PRIMARY_KID),
                &c,
                GOLDEN_PRIMARY_SECRET,
            );
            assert_eq!(
                verify_service_assertion_at(
                    &headers_with_token(&tok),
                    &cfg,
                    PushPolicy::Review,
                    GOLDEN_IAT,
                )
                .unwrap_err()
                .status_code(),
                StatusCode::UNAUTHORIZED
            );
        }

        // exp - iat > 60 -> 401
        let mut long_ttl = golden_claims();
        long_ttl["exp"] = json!(GOLDEN_IAT + 61);
        let tok_long = sign_hs256_jwt(
            &golden_header(GOLDEN_PRIMARY_KID),
            &long_ttl,
            GOLDEN_PRIMARY_SECRET,
        );
        assert_eq!(
            verify_service_assertion_at(
                &headers_with_token(&tok_long),
                &cfg,
                PushPolicy::Review,
                GOLDEN_IAT,
            )
            .unwrap_err()
            .status_code(),
            StatusCode::UNAUTHORIZED
        );

        // Worst-case double-skew boundary: issuer clock is +max_skew_secs ahead of verifier `now0`.
        // iat = now0 + max_skew_secs, exp = iat + 60.
        let now0 = GOLDEN_IAT;
        let mut ahead_claims = golden_claims();
        ahead_claims["iat"] = json!(now0 + skew);
        ahead_claims["exp"] = json!(now0 + skew + 60);
        let tok = sign_hs256_jwt(
            &golden_header(GOLDEN_PRIMARY_KID),
            &ahead_claims,
            GOLDEN_PRIMARY_SECRET,
        );

        // now0 - 1 < iat - skew -> 401
        assert_eq!(
            verify_service_assertion_at(
                &headers_with_token(&tok),
                &cfg,
                PushPolicy::Review,
                now0 - 1,
            )
            .unwrap_err()
            .status_code(),
            StatusCode::UNAUTHORIZED
        );
        // now0 == iat - skew -> valid
        assert!(
            verify_service_assertion_at(&headers_with_token(&tok), &cfg, PushPolicy::Review, now0)
                .is_ok()
        );
        // now0 + 60 + 2 * skew == exp + skew -> last valid second
        assert!(
            verify_service_assertion_at(
                &headers_with_token(&tok),
                &cfg,
                PushPolicy::Review,
                now0 + 60 + 2 * skew,
            )
            .is_ok()
        );
        // now0 + 60 + 2 * skew + 1 -> rejected 401 (exact worst-case natural expiry bound!)
        assert_eq!(
            verify_service_assertion_at(
                &headers_with_token(&tok),
                &cfg,
                PushPolicy::Review,
                now0 + 60 + 2 * skew + 1,
            )
            .unwrap_err()
            .status_code(),
            StatusCode::UNAUTHORIZED
        );
    }

    #[test]
    fn spb03_dep_spb06_claims_bounds_empty_scopes_401_and_unknown_scopes_403() {
        let cfg = test_bot_auth_config();
        let over_128 = "x".repeat(BOT_ASSERTION_MAX_ID_LEN + 1);

        // Empty or >128 jti/bot_id/grant_id -> 401
        for field in ["jti", "bot_id", "grant_id"] {
            for bad_val in ["", "   ", over_128.as_str()] {
                let mut c = golden_claims();
                c[field] = json!(bad_val);
                let tok = sign_hs256_jwt(
                    &golden_header(GOLDEN_PRIMARY_KID),
                    &c,
                    GOLDEN_PRIMARY_SECRET,
                );
                assert_eq!(
                    verify_service_assertion_at(
                        &headers_with_token(&tok),
                        &cfg,
                        PushPolicy::Review,
                        GOLDEN_IAT,
                    )
                    .unwrap_err()
                    .status_code(),
                    StatusCode::UNAUTHORIZED,
                    "field {field}={bad_val:?} must return 401"
                );
            }
        }

        // Invalid bot_slug -> 401
        let slug_64 = "a".repeat(64);
        for bad_slug in [
            "",
            "a",
            "BadUpper",
            "-leading-dash",
            "bad/slash",
            "bad space",
            slug_64.as_str(),
        ] {
            let mut c = golden_claims();
            c["bot_slug"] = json!(bad_slug);
            let tok = sign_hs256_jwt(
                &golden_header(GOLDEN_PRIMARY_KID),
                &c,
                GOLDEN_PRIMARY_SECRET,
            );
            assert_eq!(
                verify_service_assertion_at(
                    &headers_with_token(&tok),
                    &cfg,
                    PushPolicy::Review,
                    GOLDEN_IAT,
                )
                .unwrap_err()
                .status_code(),
                StatusCode::UNAUTHORIZED,
                "bot_slug={bad_slug:?} must return 401"
            );
        }

        // Empty or __anonymous__ delegator_username -> 401
        for bad_user in ["", "  ", "__anonymous__", " alice "] {
            let mut c = golden_claims();
            c["delegator_username"] = json!(bad_user);
            let tok = sign_hs256_jwt(
                &golden_header(GOLDEN_PRIMARY_KID),
                &c,
                GOLDEN_PRIMARY_SECRET,
            );
            assert_eq!(
                verify_service_assertion_at(
                    &headers_with_token(&tok),
                    &cfg,
                    PushPolicy::Review,
                    GOLDEN_IAT,
                )
                .unwrap_err()
                .status_code(),
                StatusCode::UNAUTHORIZED,
                "delegator_username={bad_user:?} must return 401"
            );
        }

        // path_prefixes empty, > 64, or non-canonical -> 401
        let mut empty_prefixes = golden_claims();
        empty_prefixes["path_prefixes"] = json!([]);
        let tok_ep = sign_hs256_jwt(
            &golden_header(GOLDEN_PRIMARY_KID),
            &empty_prefixes,
            GOLDEN_PRIMARY_SECRET,
        );
        assert_eq!(
            verify_service_assertion_at(
                &headers_with_token(&tok_ep),
                &cfg,
                PushPolicy::Review,
                GOLDEN_IAT,
            )
            .unwrap_err()
            .status_code(),
            StatusCode::UNAUTHORIZED
        );

        let too_many: Vec<String> = (0..=BOT_ASSERTION_MAX_PATH_PREFIXES)
            .map(|i| format!("/p/{i}"))
            .collect();
        let mut over_prefixes = golden_claims();
        over_prefixes["path_prefixes"] = json!(too_many);
        let tok_op = sign_hs256_jwt(
            &golden_header(GOLDEN_PRIMARY_KID),
            &over_prefixes,
            GOLDEN_PRIMARY_SECRET,
        );
        assert_eq!(
            verify_service_assertion_at(
                &headers_with_token(&tok_op),
                &cfg,
                PushPolicy::Review,
                GOLDEN_IAT,
            )
            .unwrap_err()
            .status_code(),
            StatusCode::UNAUTHORIZED
        );

        for bad_path in ["project/a", "/project/a/", "/project//a", "/project/../etc"] {
            let mut c = golden_claims();
            c["path_prefixes"] = json!([bad_path]);
            let tok = sign_hs256_jwt(
                &golden_header(GOLDEN_PRIMARY_KID),
                &c,
                GOLDEN_PRIMARY_SECRET,
            );
            assert_eq!(
                verify_service_assertion_at(
                    &headers_with_token(&tok),
                    &cfg,
                    PushPolicy::Review,
                    GOLDEN_IAT,
                )
                .unwrap_err()
                .status_code(),
                StatusCode::UNAUTHORIZED,
                "path_prefix={bad_path:?} must return 401"
            );
        }

        // Empty scopes array -> 401
        let mut empty_scopes = golden_claims();
        empty_scopes["scopes"] = json!([]);
        let tok_es = sign_hs256_jwt(
            &golden_header(GOLDEN_PRIMARY_KID),
            &empty_scopes,
            GOLDEN_PRIMARY_SECRET,
        );
        assert_eq!(
            verify_service_assertion_at(
                &headers_with_token(&tok_es),
                &cfg,
                PushPolicy::Review,
                GOLDEN_IAT,
            )
            .unwrap_err()
            .status_code(),
            StatusCode::UNAUTHORIZED
        );

        // Valid signature + valid claims + unknown scope -> 403 Forbidden (carrying verified identity)
        for bad_scope in ["docs:write", "channels:write", "repo:write", "admin"] {
            let mut c = golden_claims();
            c["scopes"] = json!(["code:read", bad_scope]);
            let tok = sign_hs256_jwt(
                &golden_header(GOLDEN_PRIMARY_KID),
                &c,
                GOLDEN_PRIMARY_SECRET,
            );
            let err = verify_service_assertion_at(
                &headers_with_token(&tok),
                &cfg,
                PushPolicy::Review,
                GOLDEN_IAT,
            )
            .expect_err("unknown scope must fail closed with 403");
            assert_eq!(
                err.status_code(),
                StatusCode::FORBIDDEN,
                "unknown scope {bad_scope} must return 403"
            );
            match err {
                BotAssertionError::Forbidden { identity, .. } => {
                    assert_eq!(identity.bot_id, "bot-uuid-0001");
                    assert_eq!(identity.delegator_username, "alice");
                    assert_eq!(identity.jti, "jti-golden-0001");
                }
                BotAssertionError::Unauthorized { .. } => {
                    panic!("expected Forbidden for unknown scope {bad_scope}")
                }
            }
        }
    }

    #[test]
    fn spb10_classify_bot_route_exact_28_allowlist_and_negative_matrix() {
        let allowed: &[(Method, &str, BotScope)] = &[
            // 8 code:read
            (Method::GET, "/api/v1/latest-commit", BotScope::CodeRead),
            (Method::GET, "/api/v1/tree/commit-info", BotScope::CodeRead),
            (Method::GET, "/api/v1/blame", BotScope::CodeRead),
            (Method::GET, "/api/v1/tree/content-hash", BotScope::CodeRead),
            (Method::GET, "/api/v1/tree/dir-hash", BotScope::CodeRead),
            (Method::GET, "/api/v1/tree", BotScope::CodeRead),
            (Method::GET, "/api/v1/blob", BotScope::CodeRead),
            (
                Method::POST,
                "/api/v1/edit/diff-preview",
                BotScope::CodeRead,
            ),
            // 8 cl:read
            (Method::POST, "/api/v1/cl/list", BotScope::ClRead),
            (Method::GET, "/api/v1/cl/CL123/detail", BotScope::ClRead),
            (Method::GET, "/api/v1/cl/CL123/merge-box", BotScope::ClRead),
            (Method::GET, "/api/v1/cl/CL123/mui-tree", BotScope::ClRead),
            (Method::GET, "/api/v1/cl/CL123/files-list", BotScope::ClRead),
            (
                Method::GET,
                "/api/v1/cl/CL123/update-status",
                BotScope::ClRead,
            ),
            (Method::GET, "/api/v1/cl/CL123/commits", BotScope::ClRead),
            (
                Method::POST,
                "/api/v1/cl/CL123/files-changed",
                BotScope::ClRead,
            ),
            // 3 cl:collab_write
            (
                Method::POST,
                "/api/v1/cl/CL123/comment",
                BotScope::ClCollabWrite,
            ),
            (
                Method::POST,
                "/api/v1/cl/CL123/title",
                BotScope::ClCollabWrite,
            ),
            (
                Method::POST,
                "/api/v1/cl/CL123/status",
                BotScope::ClCollabWrite,
            ),
            // 9 traces:read
            (
                Method::GET,
                "/api/v1/traces/capabilities",
                BotScope::TracesRead,
            ),
            (
                Method::GET,
                "/api/v1/traces/targets/resolve",
                BotScope::TracesRead,
            ),
            (
                Method::GET,
                "/api/v1/traces/targets/t1/streams",
                BotScope::TracesRead,
            ),
            (
                Method::GET,
                "/api/v1/traces/streams/s1/search",
                BotScope::TracesRead,
            ),
            (
                Method::GET,
                "/api/v1/traces/streams/s1/sessions",
                BotScope::TracesRead,
            ),
            (
                Method::GET,
                "/api/v1/traces/streams/s1/sessions/sess1",
                BotScope::TracesRead,
            ),
            (
                Method::GET,
                "/api/v1/traces/streams/s1/sessions/sess1/checkpoints",
                BotScope::TracesRead,
            ),
            (
                Method::GET,
                "/api/v1/traces/streams/s1/sessions/sess1/checkpoints/cp1",
                BotScope::TracesRead,
            ),
            (
                Method::GET,
                "/api/v1/traces/streams/s1/sessions/sess1/checkpoints/cp1/transcript",
                BotScope::TracesRead,
            ),
        ];
        assert_eq!(
            allowed.len(),
            28,
            "allowlist must contain exactly 28 routes"
        );

        for (method, path, expected) in allowed {
            assert_eq!(
                classify_bot_route(method, path),
                Some(*expected),
                "{method} {path} must classify as {expected:?}"
            );
        }

        // Negative matrix: exact-segment boundaries, path traversal, encoded slashes,
        // LFS, non-/api/v1, removed routes, write/admin routes, wrong methods.
        let denied: &[(Method, &str)] = &[
            (Method::GET, "/api/v1/tree/path-can-clone"),
            (Method::GET, "/api/v1/tree/"),
            (Method::POST, "/api/v1/tree"),
            (Method::GET, "/api/v1/edit/diff-preview"),
            (Method::POST, "/api/v1/edit/save"),
            (Method::POST, "/api/v1/create-entry"),
            (Method::POST, "/api/v1/delete-entry"),
            (Method::POST, "/api/v1/move-entry"),
            (Method::POST, "/api/v1/tags"),
            (Method::DELETE, "/api/v1/tags/v1"),
            (Method::POST, "/api/v1/cl/CL123/merge"),
            (Method::POST, "/api/v1/cl/CL123/close"),
            (Method::POST, "/api/v1/cl/CL123/reopen"),
            (Method::POST, "/api/v1/cl/CL123/update-branch"),
            (Method::PUT, "/api/v1/cl/CL123/checks/ci"),
            (Method::GET, "/api/v1/cl/CL123/ci-authz"),
            (Method::POST, "/api/v1/cl/labels"),
            (Method::POST, "/api/v1/cl/assignees"),
            (Method::POST, "/api/v1/cl/CL123/reviewers"),
            (Method::POST, "/api/v1/repo/clone"),
            (Method::PUT, "/api/v1/commits/deadbeef/binding"),
            (Method::POST, "/api/v1/webhooks"),
            (Method::GET, "/api/v1/webhooks"),
            (Method::DELETE, "/api/v1/webhooks/1"),
            (Method::POST, "/api/v1/lfs/objects/batch"),
            (Method::PUT, "/api/v1/lfs/objects/deadbeef"),
            (Method::POST, "/info/lfs/objects/batch"),
            (Method::POST, "/api/v2/snapshots/resolve"),
            (Method::GET, "/v2/"),
            (Method::GET, "/project/info/refs"),
            // Path traversal & encoded slash deformations
            (Method::GET, "/api/v1/cl/../cl/CL123/detail"),
            (Method::GET, "/api/v1/cl/..%2fCL123/detail"),
            (Method::GET, "/api/v1/cl/a%2Fb/detail"),
            (Method::GET, "/api/v1/cl/a%5cb/detail"),
            (Method::GET, "/api/v1/cl//detail"),
            (Method::GET, "/api/v1/cl/./detail"),
            (Method::GET, "/api/v1/cl/../detail"),
            (Method::POST, "/api/v1/cl/a%2fb/comment"),
            (Method::GET, "/api/v1/traces/streams/s1%2fs2/sessions/sess1"),
        ];
        for (method, path) in denied {
            assert_eq!(
                classify_bot_route(method, path),
                None,
                "{method} {path} must NOT be allowlisted for delegated bots"
            );
        }
    }

    #[tokio::test]
    async fn spb06_outermost_guard_audits_outer_and_downstream_403_handles_db_fault_and_skips_401_and_traces_404()
     {
        use axum::{
            Router, middleware,
            routing::{get, post},
        };
        use sea_orm::{ColumnTrait, EntityTrait, QueryFilter, QueryOrder};
        use tower::ServiceExt;

        use crate::{
            callisto::{
                audit_logs,
                sea_orm_active_enums::{ActorTypeEnum, AuditActionEnum, TargetTypeEnum},
            },
            config::testing::isolated_config,
            jupiter::{storage::base_storage::StorageConnector, tests::test_storage_with_config},
        };

        let secret = "spb06-outermost-audit-secret-at-least-32-bytes!!";
        let now = chrono::Utc::now().timestamp();
        let sign = |scopes: Value, jti: &str| {
            let claims = json!({
                "iss": "megaui",
                "aud": "mega2",
                "jti": jti,
                "iat": now,
                "exp": now + 60,
                "bot_id": "bot-spb06",
                "bot_slug": "audit-bot",
                "delegator_username": "alice",
                "grant_id": "grant-spb06",
                "scopes": scopes,
                "path_prefixes": ["/project/a"]
            });
            sign_hs256_jwt(
                &json!({"alg": "HS256", "typ": "JWT", "kid": "k1"}),
                &claims,
                secret,
            )
        };

        let dir = tempfile::tempdir().expect("tempdir");
        let mut config = isolated_config(dir.path().join("config"));
        config.monorepo.push_policy = PushPolicy::Review;
        config.cedar.enforcement = "enforce".to_string();
        config.bot_auth.enabled = true;
        config.bot_auth.kid = Some("k1".to_string());
        config.bot_auth.hmac_secret = Some(SecretString::new(secret.to_string()));

        let storage = test_storage_with_config(dir.path(), config).await;

        let app = Router::new()
            .route("/api/v1/blob", get(|| async { StatusCode::FORBIDDEN }))
            .route(
                "/api/v1/cl/{link}/detail",
                get(|| async { StatusCode::FORBIDDEN }),
            )
            .route(
                "/api/v1/cl/{link}/status",
                post(|| async { StatusCode::FORBIDDEN }),
            )
            .route(
                "/api/v1/traces/targets/resolve",
                get(|| async { StatusCode::NOT_FOUND }),
            )
            .layer(middleware::from_fn_with_state(
                storage.clone(),
                bot_assertion_guard,
            ));

        async fn send(app: Router, method: Method, uri: &str, jwt: &str) -> StatusCode {
            app.oneshot(
                Request::builder()
                    .method(method)
                    .uri(uri)
                    .header(BOT_ASSERTION_HEADER, jwt)
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("resp")
            .status()
        }

        // 1. Unverified 401s -> 401 and ZERO audit_logs rows!
        assert_eq!(
            send(app.clone(), Method::GET, "/api/v1/blob", "not.a.valid.jwt").await,
            StatusCode::UNAUTHORIZED
        );
        let bad_sig = sign_hs256_jwt(
            &json!({"alg": "HS256", "typ": "JWT", "kid": "k1"}),
            &json!({"iss":"megaui","aud":"mega2","jti":"jti-401","iat":now,"exp":now+60,"bot_id":"b","bot_slug":"s","delegator_username":"a","grant_id":"g","scopes":["code:read"],"path_prefixes":["/"]}),
            "wrong-secret-at-least-32-bytes-long-invalid!!",
        );
        assert_eq!(
            send(app.clone(), Method::GET, "/api/v1/blob", &bad_sig).await,
            StatusCode::UNAUTHORIZED
        );

        // 2. Traces uniform 404 -> 404 and ZERO audit_logs rows!
        let traces_jwt = sign(json!(["traces:read"]), "jti-traces-404");
        assert_eq!(
            send(
                app.clone(),
                Method::GET,
                "/api/v1/traces/targets/resolve?path=/secret",
                &traces_jwt,
            )
            .await,
            StatusCode::NOT_FOUND
        );

        let audit_stg = storage.audit_storage();
        let conn = audit_stg.get_connection();
        let rows_before_403 = audit_logs::Entity::find()
            .filter(audit_logs::Column::ActorType.eq(ActorTypeEnum::Bot))
            .all(conn)
            .await
            .expect("query audit rows before 403");
        assert!(
            rows_before_403.is_empty(),
            "unverified 401 and Traces 404 must write 0 rows to audit_logs"
        );

        // 3. Outer 403s (unknown scope, non-allowlisted route, missing scope) AND downstream
        //    inner 403s (preview_router / cedar_guard / update_cl_status) are ALL audited!
        let cases = [
            (
                Method::GET,
                "/api/v1/blob",
                sign(json!(["admin:write"]), "jti-outer-unknown-scope"),
                "unknown_bot_scope",
            ),
            (
                Method::POST,
                "/api/v1/lfs/objects/batch",
                sign(json!(["code:read"]), "jti-outer-route"),
                "route_not_allowlisted",
            ),
            (
                Method::POST,
                "/api/v1/cl/CL1/comment",
                sign(json!(["code:read"]), "jti-outer-missing-scope"),
                "missing_required_scope",
            ),
            (
                Method::GET,
                "/api/v1/blob",
                sign(json!(["code:read"]), "jti-inner-preview"),
                "downstream_forbidden",
            ),
            (
                Method::GET,
                "/api/v1/cl/CL1/detail",
                sign(json!(["cl:read"]), "jti-inner-cedar"),
                "downstream_forbidden",
            ),
            (
                Method::POST,
                "/api/v1/cl/CL1/status",
                sign(json!(["cl:collab_write"]), "jti-inner-status"),
                "downstream_forbidden",
            ),
        ];

        for (method, uri, jwt, expected_reason) in &cases {
            assert_eq!(
                send(app.clone(), method.clone(), uri, jwt).await,
                StatusCode::FORBIDDEN,
                "expected 403 for {expected_reason}"
            );
        }

        let deny_rows = audit_logs::Entity::find()
            .filter(audit_logs::Column::ActorType.eq(ActorTypeEnum::Bot))
            .order_by_asc(audit_logs::Column::Id)
            .all(conn)
            .await
            .expect("query deny audit rows");
        assert_eq!(deny_rows.len(), cases.len());
        for (row, (_, _, jwt, expected_reason)) in deny_rows.iter().zip(cases.iter()) {
            assert_eq!(row.actor_id, 0);
            assert_eq!(row.actor_type, ActorTypeEnum::Bot);
            assert_eq!(row.action, AuditActionEnum::Access);
            assert_eq!(row.target_type, TargetTypeEnum::Repository);
            assert_eq!(row.target_id, 0);
            let meta = row.metadata.as_ref().expect("metadata");
            assert_eq!(meta["schema"], "spb.audit.v1");
            assert_eq!(meta["outcome"], "deny");
            assert_eq!(meta["reason"], *expected_reason);
            assert_eq!(meta["bot_id"], "bot-spb06");
            assert_eq!(meta["delegator_username"], "alice");
            assert!(
                !meta.to_string().contains(jwt),
                "audit metadata must never contain raw JWT"
            );
        }

        // 4. Audit DB failure (disconnected Storage::mock()) NEVER masks 403!
        let mut mock_storage = Storage::mock();
        let mut mock_cfg = (*mock_storage.config).clone();
        mock_cfg.monorepo.push_policy = PushPolicy::Review;
        mock_cfg.cedar.enforcement = "enforce".to_string();
        mock_cfg.bot_auth.enabled = true;
        mock_cfg.bot_auth.kid = Some("k1".to_string());
        mock_cfg.bot_auth.hmac_secret = Some(SecretString::new(secret.to_string()));
        let mock_cfg = std::sync::Arc::new(mock_cfg);
        mock_storage.config_handle =
            crate::config::reload::ConfigHandle::from_arc(mock_cfg.clone());
        mock_storage.config = mock_cfg;

        let fault_app = Router::new()
            .route("/api/v1/blob", get(|| async { StatusCode::FORBIDDEN }))
            .layer(middleware::from_fn_with_state(
                mock_storage,
                bot_assertion_guard,
            ));
        assert_eq!(
            send(
                fault_app.clone(),
                Method::POST,
                "/api/v1/lfs/objects/batch",
                &sign(json!(["code:read"]), "jti-db-fault-outer"),
            )
            .await,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            send(
                fault_app,
                Method::GET,
                "/api/v1/blob",
                &sign(json!(["code:read"]), "jti-db-fault-inner"),
            )
            .await,
            StatusCode::FORBIDDEN
        );

        // 5. Premise check (plan-template.md:256): empty EntityStore still fails closed.
        let empty = crate::contract::policy::builder::build_from_json(
            r#"{"users":{},"repos":{},"user_groups":{},"changelists":{},"issues":{}}"#,
        )
        .expect("empty snapshot");
        assert!(empty.store().is_empty());
    }
}
