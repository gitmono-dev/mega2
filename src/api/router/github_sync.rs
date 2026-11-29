//! Operator HTTP authentication, DTOs, and control-plane endpoints for
//! outbound GitHub sync (`plan-20260920` Track 5: `OX-48`, `OX-37`, `OX-76`,
//! `OX-101`, `OX-15`, `OX-77`, `OX-111`, `OX-154`, `OX-46`, `OX-110`, `OX-135`,
//! `OX-16`, `OX-45`, `OX-17`, `OX-18`, `OX-117`).

use crate::config::{GithubSyncConfig, GithubSyncOperatorToken};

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
}
