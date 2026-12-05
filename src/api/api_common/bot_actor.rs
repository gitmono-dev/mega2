//! Delegated-bot-aware actor extractors for review-mode Change List routes
//! (`SPB-12`, `SPB-13`).
//!
//! Both [`ClReadActor`] and [`ClCollabActor`] accept **only**:
//! 1. An already-verified [`DelegatedBotContext`] injected into request
//!    extensions by the outermost `bot_assertion_guard` (carrying the matching
//!    [`BotScope`]), or
//! 2. A website browser-session cookie ([`LoginUser`] via `BrowserSessionStore`).
//!
//! Mono Personal Access Tokens (`Authorization: Bearer ...`) are **never**
//! accepted by these extractors and fail closed with `401 Unauthorized`.

use axum::{
    extract::{FromRef, FromRequestParts},
    http::{StatusCode, request::Parts},
    response::{IntoResponse, Response},
};

use crate::{
    api::oauth::{AuthRedirect, api_store::BrowserSessionStore, model::LoginUser},
    contract::policy::guard::bot_assertion::{BotScope, DelegatedBotContext},
};

/// Actor accepted by `cl:read` endpoints (`GET /cl/{link}/detail`,
/// `GET /cl/{link}/commits`). Accepts Cookie [`LoginUser`] or verified
/// [`DelegatedBotContext`] with [`BotScope::ClRead`]; rejects anonymous and
/// Mono PAT requests with `401`.
#[derive(Debug, Clone)]
pub enum ClReadActor {
    Human(LoginUser),
    Bot(Box<DelegatedBotContext>),
}

impl ClReadActor {
    pub fn acting_username(&self) -> &str {
        match self {
            Self::Human(user) => &user.username,
            Self::Bot(ctx) => &ctx.delegator_username,
        }
    }

    pub fn as_bot(&self) -> Option<&DelegatedBotContext> {
        match self {
            Self::Bot(ctx) => Some(ctx),
            Self::Human(_) => None,
        }
    }

    pub fn as_human(&self) -> Option<&LoginUser> {
        match self {
            Self::Human(user) => Some(user),
            Self::Bot(_) => None,
        }
    }
}

impl<S> FromRequestParts<S> for ClReadActor
where
    BrowserSessionStore: FromRef<S>,
    S: Send + Sync,
{
    type Rejection = Response;

    async fn from_request_parts(parts: &mut Parts, state: &S) -> Result<Self, Self::Rejection> {
        if let Some(bot_ctx) = parts.extensions.get::<DelegatedBotContext>().cloned() {
            if !bot_ctx.has_scope(BotScope::ClRead) {
                return Err(StatusCode::FORBIDDEN.into_response());
            }
            return Ok(Self::Bot(Box::new(bot_ctx)));
        }

        let user = LoginUser::from_request_parts(parts, state)
            .await
            .map_err(AuthRedirect::into_response)?;
        Ok(Self::Human(user))
    }
}

/// Actor accepted by the 3 `cl:collab_write` endpoints
/// (`POST /cl/{link}/{comment,title,status}`). Accepts Cookie [`LoginUser`] or
/// verified [`DelegatedBotContext`] with [`BotScope::ClCollabWrite`]; rejects
/// anonymous and Mono PAT requests with `401`.
#[derive(Debug, Clone)]
pub enum ClCollabActor {
    Human(LoginUser),
    Bot(Box<DelegatedBotContext>),
}

impl ClCollabActor {
    pub fn acting_username(&self) -> &str {
        match self {
            Self::Human(user) => &user.username,
            Self::Bot(ctx) => &ctx.delegator_username,
        }
    }

    pub fn as_bot(&self) -> Option<&DelegatedBotContext> {
        match self {
            Self::Bot(ctx) => Some(ctx),
            Self::Human(_) => None,
        }
    }

    pub fn as_human(&self) -> Option<&LoginUser> {
        match self {
            Self::Human(user) => Some(user),
            Self::Bot(_) => None,
        }
    }
}

impl<S> FromRequestParts<S> for ClCollabActor
where
    BrowserSessionStore: FromRef<S>,
    S: Send + Sync,
{
    type Rejection = Response;

    async fn from_request_parts(parts: &mut Parts, state: &S) -> Result<Self, Self::Rejection> {
        if let Some(bot_ctx) = parts.extensions.get::<DelegatedBotContext>().cloned() {
            if !bot_ctx.has_scope(BotScope::ClCollabWrite) {
                return Err(StatusCode::FORBIDDEN.into_response());
            }
            return Ok(Self::Bot(Box::new(bot_ctx)));
        }

        let user = LoginUser::from_request_parts(parts, state)
            .await
            .map_err(AuthRedirect::into_response)?;
        Ok(Self::Human(user))
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashSet;

    use axum::{
        Router,
        body::Body,
        http::{
            Request, StatusCode,
            header::{AUTHORIZATION, COOKIE},
        },
        routing::get,
    };
    use tower::ServiceExt;

    use super::*;
    use crate::{
        api::oauth::api_store::FixedUserSessionStore,
        contract::policy::{
            ActionEnum,
            scope::{CanonicalPathPrefix, RequestScope},
        },
    };

    fn test_bot_ctx(scopes: &[BotScope]) -> DelegatedBotContext {
        let prefixes = vec![CanonicalPathPrefix::new("/project").expect("prefix")];
        let allowed_actions: HashSet<ActionEnum> =
            scopes.iter().map(|s| s.cedar_action()).collect();
        DelegatedBotContext {
            jti: "jti-actor-test".to_string(),
            bot_id: "bot-actor-test".to_string(),
            bot_slug: "cl-bot".to_string(),
            delegator_username: "alice".to_string(),
            grant_id: "grant-actor-test".to_string(),
            scopes: scopes.iter().copied().collect(),
            path_prefixes: prefixes.clone(),
            request_scope: RequestScope::restricted(allowed_actions, prefixes),
            iat: 1_796_400_000,
            exp: 1_796_400_060,
            kid: "k1".to_string(),
        }
    }

    #[tokio::test]
    async fn spb12_cl_actors_accept_cookie_and_bot_and_reject_pat_and_anonymous_401() {
        let make_app = |store: BrowserSessionStore| {
            Router::new()
                .route(
                    "/read",
                    get(|actor: ClReadActor| async move { actor.acting_username().to_string() }),
                )
                .route(
                    "/collab",
                    get(|actor: ClCollabActor| async move { actor.acting_username().to_string() }),
                )
                .with_state(store)
        };

        let anon_app = make_app(BrowserSessionStore::Anonymous);

        // Anonymous rejected 401
        for path in ["/read", "/collab"] {
            let resp = anon_app
                .clone()
                .oneshot(Request::get(path).body(Body::empty()).expect("req"))
                .await
                .expect("resp");
            assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        }

        // Mono PAT (Authorization: Bearer) rejected 401 on BOTH extractors!
        for path in ["/read", "/collab"] {
            let resp = anon_app
                .clone()
                .oneshot(
                    Request::get(path)
                        .header(AUTHORIZATION, "Bearer mono_pat_secret_123")
                        .body(Body::empty())
                        .expect("req"),
                )
                .await
                .expect("resp");
            assert_eq!(
                resp.status(),
                StatusCode::UNAUTHORIZED,
                "Mono PAT must be rejected with 401 on {path}"
            );
        }

        // Cookie LoginUser accepted 200
        let fixed_app = make_app(BrowserSessionStore::Fixed(FixedUserSessionStore {
            user: LoginUser {
                username: "cookie-user".to_string(),
                ..Default::default()
            },
        }));
        for path in ["/read", "/collab"] {
            let resp = fixed_app
                .clone()
                .oneshot(
                    Request::get(path)
                        .header(COOKIE, "better-auth.session_token=tok")
                        .body(Body::empty())
                        .expect("req"),
                )
                .await
                .expect("resp");
            assert_eq!(resp.status(), StatusCode::OK);
        }

        // Bot with matching scope accepted 200 without touching session store; wrong scope rejected 403
        let mut req_read_ok = Request::get("/read").body(Body::empty()).expect("req");
        req_read_ok
            .extensions_mut()
            .insert(test_bot_ctx(&[BotScope::ClRead]));
        assert_eq!(
            anon_app
                .clone()
                .oneshot(req_read_ok)
                .await
                .unwrap()
                .status(),
            StatusCode::OK
        );

        let mut req_read_bad = Request::get("/read").body(Body::empty()).expect("req");
        req_read_bad
            .extensions_mut()
            .insert(test_bot_ctx(&[BotScope::CodeRead]));
        assert_eq!(
            anon_app
                .clone()
                .oneshot(req_read_bad)
                .await
                .unwrap()
                .status(),
            StatusCode::FORBIDDEN
        );

        let mut req_collab_ok = Request::get("/collab").body(Body::empty()).expect("req");
        req_collab_ok
            .extensions_mut()
            .insert(test_bot_ctx(&[BotScope::ClCollabWrite]));
        assert_eq!(
            anon_app
                .clone()
                .oneshot(req_collab_ok)
                .await
                .unwrap()
                .status(),
            StatusCode::OK
        );

        let mut req_collab_bad = Request::get("/collab").body(Body::empty()).expect("req");
        req_collab_bad
            .extensions_mut()
            .insert(test_bot_ctx(&[BotScope::ClRead]));
        assert_eq!(
            anon_app.oneshot(req_collab_bad).await.unwrap().status(),
            StatusCode::FORBIDDEN
        );
    }
}
