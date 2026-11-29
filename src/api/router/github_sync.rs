//! Operator HTTP authentication, DTOs, and control-plane endpoints for
//! outbound GitHub sync (`plan-20260920` Track 5: `OX-48`, `OX-37`, `OX-76`,
//! `OX-101`, `OX-15`, `OX-77`, `OX-111`, `OX-154`, `OX-46`, `OX-110`, `OX-135`,
//! `OX-16`, `OX-45`, `OX-17`, `OX-18`, `OX-117`).

use axum::http::{HeaderMap, header::AUTHORIZATION};
use base64::Engine;

use crate::{
    common::errors::{GithubSyncOperatorError, GithubSyncOperatorErrorDto},
    config::{GithubSyncConfig, GithubSyncOperatorAction, GithubSyncOperatorToken},
};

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
}
