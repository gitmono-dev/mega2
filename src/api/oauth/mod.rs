//! OAuth / session extractors for Axum API routes.
//!
//! Git smart HTTP (`/git-receive-pack`, etc.) is handled by [`crate::server::http_server::handle_smart_protocol`],
//! which takes a raw [`axum::http::Request`] and does not run `FromRequestParts`. For the same Mono access-token
//! validation as [`AccessTokenUser`], call [`bearer_token_from_authorization_value`] and
//! [`login_user_from_mono_access_token`] from that code path instead of the extractor.

use axum::{
    RequestPartsExt,
    extract::{FromRef, FromRequestParts},
    http::StatusCode,
    response::{IntoResponse, Response},
};
use axum_extra::{
    TypedHeader,
    headers::{Authorization, authorization::Bearer},
};
use http::{
    header::{AUTHORIZATION, COOKIE},
    request::Parts,
};
use model::LoginUser;

use crate::{
    api::{MonoApiServiceState, oauth::api_store::BrowserSessionStore},
    common::errors::MegaError,
    config::PushPolicy,
    jupiter::storage::user_storage::UserStorage,
};

pub mod api_store;
pub mod model;
pub mod website_session_store;

pub struct AuthRedirect;

impl IntoResponse for AuthRedirect {
    fn into_response(self) -> Response {
        (StatusCode::UNAUTHORIZED, "Login first").into_response()
    }
}

pub struct AccessTokenUser(pub LoginUser);

/// Authenticated user resolved from a website browser-session cookie, not from
/// `Authorization: Bearer` or the Mono DB access-token table.
///
/// The Axum extractor reads the HTTP `Cookie` header and delegates matching
/// configured Better Auth cookie names to [`BrowserSessionStore`].
/// For API clients that send a Mono access token in `Authorization`, use [`AccessTokenUser`] instead.
pub struct SessionUser(pub LoginUser);

/// Authenticated user resolved from a browser session, or `None` for an
/// anonymous request. Unlike [`SessionUser`] this extractor **never rejects**:
/// callers that must serve anonymous requests (and decide for themselves what
/// that means) use it instead of turning "no session" into a 401.
pub struct OptionalSessionUser(pub Option<LoginUser>);

/// Authenticated write actor for review-mode HTTP write endpoints (BRH-18).
///
/// Resolution order:
/// 1. Browser session cookie via [`resolve_session_principal`] (request-cached).
/// 2. Fallback `Authorization: Bearer <token>` via
///    [`UserStorage::authenticate_traces_access_token`] (unique non-empty owner,
///    `limit 2`, `NoSubscriber` to avoid logging secret bind values).
/// 3. Otherwise rejects with HTTP `401 Unauthorized` ([`AuthRedirect`]).
pub struct WriteActor(pub LoginUser);

/// Profile-aware optional write actor for shared review/trunk endpoints (BRH-22).
///
/// Never rejects (`Rejection = Infallible`):
/// - Under [`PushPolicy::Trunk`] (storage-only), immediately returns `None`
///   without calling any identity backend (neither website session store nor PAT DB).
/// - Under [`PushPolicy::Review`], reuses [`resolve_write_actor`] and maps
///   missing/invalid credentials to `None`.
pub struct MaybeWriteActor(pub Option<LoginUser>);

impl FromRef<MonoApiServiceState> for PushPolicy {
    fn from_ref(state: &MonoApiServiceState) -> Self {
        state.storage.config().monorepo.push_policy.clone()
    }
}

/// Shared write-actor resolution helper: cookie session first, then safe PAT
/// lookup via [`UserStorage::authenticate_traces_access_token`]. Never logs
/// the raw Bearer credential.
pub(crate) async fn resolve_write_actor(
    parts: &mut Parts,
    session_store: &BrowserSessionStore,
    user_storage: &UserStorage,
) -> Option<LoginUser> {
    if let ResolvedSessionPrincipal(Some(user)) =
        resolve_session_principal(parts, session_store).await
    {
        return Some(user);
    }

    let token = parts
        .headers
        .get(AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .and_then(bearer_token_from_authorization_value)?;

    match user_storage.authenticate_traces_access_token(token).await {
        Ok(Some(auth_token)) => Some(LoginUser {
            username: auth_token.username().to_string(),
            ..Default::default()
        }),
        Ok(None) => {
            tracing::debug!("WriteActor: bearer token did not match a unique active access token");
            None
        }
        Err(_) => {
            tracing::warn!("WriteActor: access token lookup failed");
            None
        }
    }
}

/// Request-scoped result of resolving the authenticated subject (UN-22).
///
/// The session store is consulted **once per request**; every consumer — the
/// authorization guard and the handler extractors alike — reads this cached
/// extension. Resolving twice was not merely wasteful: the guard and the
/// handler could observe different subjects for the same request if the
/// session expired or was revoked in between.
///
/// Three source outcomes are normalized into one value: a live session becomes
/// `Some(user)`; no session and a store failure both become `None`. Collapsing
/// the failure case keeps the existing behavior (a lookup error has always been
/// treated as "not logged in", ADR-WA-03) while still logging a warning at the
/// point of resolution.
#[derive(Clone, Debug)]
pub struct ResolvedSessionPrincipal(pub Option<LoginUser>);

/// Resolve the request's subject once, caching the result in the request
/// extensions. A second call on the same request returns the cached value
/// without touching the session store.
pub async fn resolve_session_principal(
    parts: &mut Parts,
    session_store: &BrowserSessionStore,
) -> ResolvedSessionPrincipal {
    if let Some(cached) = parts.extensions.get::<ResolvedSessionPrincipal>() {
        return cached.clone();
    }

    let cookie_header = parts
        .headers
        .get(COOKIE)
        .and_then(|value| value.to_str().ok());

    let resolved = match session_store.load_user(cookie_header).await {
        Ok(user) => ResolvedSessionPrincipal(user),
        Err(error) => {
            tracing::warn!("session lookup failed, treating request as anonymous: {error}");
            ResolvedSessionPrincipal(None)
        }
    };

    parts.extensions.insert(resolved.clone());
    resolved
}

/// Parses a raw `Authorization` header value for `Bearer <token>` (case-insensitive `bearer` prefix).
/// Matches the Git HTTP receive-pack path so CLI clients and API routes share one rule.
pub fn bearer_token_from_authorization_value(value: &str) -> Option<&str> {
    value
        .strip_prefix("Bearer ")
        .or_else(|| value.strip_prefix("bearer "))
        .map(str::trim)
}

/// Validates a Mono DB access token; same as [`AccessTokenUser`] but usable outside Axum extractors.
pub async fn login_user_from_mono_access_token(
    user_storage: &UserStorage,
    token: &str,
) -> Result<Option<LoginUser>, MegaError> {
    let Some(username) = user_storage.find_user_by_token(token).await? else {
        return Ok(None);
    };
    Ok(Some(LoginUser {
        username,
        ..Default::default()
    }))
}

impl<S> FromRequestParts<S> for AccessTokenUser
where
    UserStorage: FromRef<S>,
    S: Send + Sync,
{
    type Rejection = AuthRedirect;

    async fn from_request_parts(parts: &mut Parts, state: &S) -> Result<Self, Self::Rejection> {
        let user_storage = UserStorage::from_ref(state);

        let TypedHeader(Authorization(bearer)) = parts
            .extract::<TypedHeader<Authorization<Bearer>>>()
            .await
            .map_err(|e| {
                tracing::debug!("AccessTokenUser: missing or invalid bearer token: {e}");
                AuthRedirect
            })?;

        match login_user_from_mono_access_token(&user_storage, bearer.token()).await {
            Ok(Some(user)) => Ok(AccessTokenUser(user)),
            Ok(None) => {
                tracing::debug!("AccessTokenUser: invalid or expired bearer token");
                Err(AuthRedirect)
            }
            Err(e) => {
                tracing::warn!("AccessTokenUser: error validating bearer token: {e:?}");
                Err(AuthRedirect)
            }
        }
    }
}

impl<S> FromRequestParts<S> for SessionUser
where
    BrowserSessionStore: FromRef<S>,
    S: Send + Sync,
{
    type Rejection = AuthRedirect;

    /// Resolves the request's subject (once per request, UN-22) and rejects
    /// anonymous requests — unchanged behavior.
    async fn from_request_parts(parts: &mut Parts, state: &S) -> Result<Self, Self::Rejection> {
        let session_store = BrowserSessionStore::from_ref(state);
        match resolve_session_principal(parts, &session_store).await {
            ResolvedSessionPrincipal(Some(user)) => Ok(Self(user)),
            ResolvedSessionPrincipal(None) => Err(AuthRedirect),
        }
    }
}

impl<S> FromRequestParts<S> for OptionalSessionUser
where
    BrowserSessionStore: FromRef<S>,
    S: Send + Sync,
{
    type Rejection = std::convert::Infallible;

    /// Same single resolution as [`SessionUser`], but an anonymous request is a
    /// value rather than a rejection: this extractor never produces a 401.
    async fn from_request_parts(parts: &mut Parts, state: &S) -> Result<Self, Self::Rejection> {
        let session_store = BrowserSessionStore::from_ref(state);
        let ResolvedSessionPrincipal(user) = resolve_session_principal(parts, &session_store).await;
        Ok(Self(user))
    }
}

impl<S> FromRequestParts<S> for WriteActor
where
    BrowserSessionStore: FromRef<S>,
    UserStorage: FromRef<S>,
    S: Send + Sync,
{
    type Rejection = AuthRedirect;

    async fn from_request_parts(parts: &mut Parts, state: &S) -> Result<Self, Self::Rejection> {
        let session_store = BrowserSessionStore::from_ref(state);
        let user_storage = UserStorage::from_ref(state);
        match resolve_write_actor(parts, &session_store, &user_storage).await {
            Some(user) => Ok(Self(user)),
            None => Err(AuthRedirect),
        }
    }
}

impl<S> FromRequestParts<S> for MaybeWriteActor
where
    BrowserSessionStore: FromRef<S>,
    UserStorage: FromRef<S>,
    PushPolicy: FromRef<S>,
    S: Send + Sync,
{
    type Rejection = std::convert::Infallible;

    async fn from_request_parts(parts: &mut Parts, state: &S) -> Result<Self, Self::Rejection> {
        if PushPolicy::from_ref(state) == PushPolicy::Trunk {
            return Ok(Self(None));
        }
        let session_store = BrowserSessionStore::from_ref(state);
        let user_storage = UserStorage::from_ref(state);
        Ok(Self(
            resolve_write_actor(parts, &session_store, &user_storage).await,
        ))
    }
}

// Backward-compatible extractor: `LoginUser` now maps to cookie session only.
// Use `AccessTokenUser` explicitly where bearer token auth is required.
impl<S> FromRequestParts<S> for LoginUser
where
    BrowserSessionStore: FromRef<S>,
    S: Send + Sync,
{
    type Rejection = AuthRedirect;

    async fn from_request_parts(parts: &mut Parts, state: &S) -> Result<Self, Self::Rejection> {
        let SessionUser(user) = SessionUser::from_request_parts(parts, state).await?;
        Ok(user)
    }
}

#[cfg(test)]
mod tests {
    use axum::{
        Router,
        body::{Body, to_bytes},
        http::{Request, StatusCode, header::COOKIE},
        routing::get,
    };
    use http::request::Parts;
    use tower::ServiceExt;

    use super::{
        AuthRedirect, OptionalSessionUser, ResolvedSessionPrincipal, SessionUser,
        api_store::{BrowserSessionStore, CountingSessionStore, FixedUserSessionStore},
        model::LoginUser,
        resolve_session_principal,
    };
    use crate::{
        common::errors::MegaError,
        config::PushPolicy,
        jupiter::storage::{base_storage::StorageConnector, user_storage::UserStorage},
    };

    async fn current_username(SessionUser(user): SessionUser) -> String {
        user.username
    }

    fn user(name: &str) -> LoginUser {
        LoginUser {
            website_user_id: format!("website-{name}"),
            username: name.to_string(),
            avatar_url: String::new(),
            email: format!("{name}@example.invalid"),
        }
    }

    fn counting_state(
        answers: Vec<Result<Option<LoginUser>, MegaError>>,
    ) -> (BrowserSessionStore, CountingSessionStore) {
        let store = CountingSessionStore::new(answers);
        (BrowserSessionStore::Counting(store.clone()), store)
    }

    /// Two consumers in one request: the answer they see must be identical,
    /// which with a drifting store is only possible if the resolution was cached.
    async fn two_consumers(
        OptionalSessionUser(optional): OptionalSessionUser,
        SessionUser(session): SessionUser,
    ) -> String {
        format!(
            "{}|{}",
            optional.map(|u| u.username).unwrap_or_else(|| "-".into()),
            session.username
        )
    }

    async fn optional_only(OptionalSessionUser(user): OptionalSessionUser) -> String {
        user.map(|u| u.username)
            .unwrap_or_else(|| "anonymous".into())
    }

    async fn session_only(SessionUser(user): SessionUser) -> String {
        user.username
    }

    fn app(
        state: BrowserSessionStore,
        handler: axum::routing::MethodRouter<BrowserSessionStore>,
    ) -> Router {
        Router::new().route("/probe", handler).with_state(state)
    }

    async fn call(router: Router) -> (StatusCode, String) {
        let response = router
            .oneshot(
                Request::builder()
                    .uri("/probe")
                    .header(COOKIE, "better-auth.session_token=whatever")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .expect("router responds");
        let status = response.status();
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("read body");
        (status, String::from_utf8_lossy(&body).to_string())
    }

    #[tokio::test]
    async fn fixed_user_session_is_visible_to_handler() {
        let app = Router::new()
            .route("/me", get(current_username))
            .with_state(BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: LoginUser {
                    website_user_id: "website-user-1".to_string(),
                    username: "fixed-session-user".to_string(),
                    avatar_url: String::new(),
                    email: "fixed-session@example.com".to_string(),
                },
            }));

        let response = app
            .oneshot(Request::builder().uri("/me").body(Body::empty()).unwrap())
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            to_bytes(response.into_body(), usize::MAX).await.unwrap(),
            "fixed-session-user"
        );
    }

    #[tokio::test]
    async fn resolves_the_session_store_at_most_once_per_request() {
        // The store hands out a different user on the second call, so agreement
        // between the two extractors can only come from the cached resolution.
        let (state, counter) = counting_state(vec![
            Ok(Some(user("first-answer"))),
            Ok(Some(user("second-answer"))),
        ]);
        let (status, body) = call(app(state, get(two_consumers))).await;

        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            body, "first-answer|first-answer",
            "both consumers must see the same resolution"
        );
        assert_eq!(
            counter.call_count(),
            1,
            "the session store must be consulted once per request"
        );
    }

    #[tokio::test]
    async fn optional_session_user_never_rejects_an_anonymous_request() {
        let (state, counter) = counting_state(vec![Ok(None)]);
        let (status, body) = call(app(state, get(optional_only))).await;

        assert_eq!(
            status,
            StatusCode::OK,
            "OptionalSessionUser must not turn 'no session' into a 401"
        );
        assert_eq!(body, "anonymous");
        assert_eq!(counter.call_count(), 1);
    }

    #[tokio::test]
    async fn session_user_still_rejects_an_anonymous_request() {
        let (state, _counter) = counting_state(vec![Ok(None)]);
        let (status, _body) = call(app(state, get(session_only))).await;

        assert_eq!(
            status,
            StatusCode::UNAUTHORIZED,
            "SessionUser keeps its existing reject-anonymous behavior"
        );
    }

    #[tokio::test]
    async fn store_failure_is_normalized_to_anonymous() {
        let (state, counter) = counting_state(vec![Err(MegaError::Other("store down".into()))]);
        let (status, body) = call(app(state.clone(), get(optional_only))).await;
        assert_eq!(status, StatusCode::OK, "a store failure is not a 401 here");
        assert_eq!(body, "anonymous");
        assert_eq!(counter.call_count(), 1);

        // The same failure still rejects on the mandatory extractor. A lookup
        // error has always read as "not logged in".
        let (state, _counter) = counting_state(vec![Err(MegaError::Other("store down".into()))]);
        let (status, _body) = call(app(state, get(session_only))).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn resolution_is_cached_in_the_request_extensions() {
        let (state, counter) = counting_state(vec![
            Ok(Some(user("cached"))),
            Ok(Some(user("must-not-be-read"))),
        ]);
        let request = Request::builder()
            .uri("/probe")
            .body(Body::empty())
            .unwrap();
        let (mut parts, _body): (Parts, _) = request.into_parts();

        assert!(parts.extensions.get::<ResolvedSessionPrincipal>().is_none());
        let first = resolve_session_principal(&mut parts, &state).await;
        assert!(parts.extensions.get::<ResolvedSessionPrincipal>().is_some());

        let second = resolve_session_principal(&mut parts, &state).await;
        assert_eq!(
            first.0.map(|u| u.username),
            second.0.map(|u| u.username),
            "the second call must return the cached value"
        );
        assert_eq!(counter.call_count(), 1);
    }

    #[tokio::test]
    async fn login_user_consumes_the_same_resolution() {
        async fn login_user_handler(user: LoginUser) -> String {
            user.username
        }
        let (state, counter) = counting_state(vec![Ok(Some(user("login-user")))]);
        let (status, body) = call(app(state, get(login_user_handler))).await;

        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "login-user");
        assert_eq!(counter.call_count(), 1);
    }

    /// A middleware resolves the subject before the handler does, exactly as
    /// `cedar_guard` does. The handler must observe that answer, not a fresh lookup.
    #[tokio::test]
    async fn pre_handler_resolution_is_reused_by_the_handler() {
        async fn guard_like(
            axum::extract::State(state): axum::extract::State<BrowserSessionStore>,
            request: Request<Body>,
            next: axum::middleware::Next,
        ) -> Result<axum::response::Response, AuthRedirect> {
            let (mut parts, body) = request.into_parts();
            let _ = resolve_session_principal(&mut parts, &state).await;
            Ok(next.run(Request::from_parts(parts, body)).await)
        }

        let (state, counter) = counting_state(vec![
            Ok(Some(user("guard-saw-this"))),
            Ok(Some(user("handler-must-not-see-this"))),
        ]);
        let router = Router::new()
            .route("/probe", get(optional_only))
            .layer(axum::middleware::from_fn_with_state(
                state.clone(),
                guard_like,
            ))
            .with_state(state);

        let (status, body) = call(router).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            body, "guard-saw-this",
            "the handler must reuse the guard's resolution"
        );
        assert_eq!(
            counter.call_count(),
            1,
            "guard + handler must share one lookup"
        );
    }

    #[derive(Clone)]
    struct WriteActorTestState {
        session_store: BrowserSessionStore,
        user_storage: UserStorage,
    }

    impl axum::extract::FromRef<WriteActorTestState> for BrowserSessionStore {
        fn from_ref(state: &WriteActorTestState) -> Self {
            state.session_store.clone()
        }
    }

    impl axum::extract::FromRef<WriteActorTestState> for UserStorage {
        fn from_ref(state: &WriteActorTestState) -> Self {
            state.user_storage.clone()
        }
    }

    async fn write_actor_only(super::WriteActor(user): super::WriteActor) -> String {
        user.username
    }

    async fn write_actor_storage_fixture() -> (tempfile::TempDir, UserStorage) {
        let temp = tempfile::TempDir::new().unwrap();
        let db = crate::jupiter::tests::test_db_connection(temp.path()).await;
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .unwrap();
        (
            temp,
            UserStorage {
                base: crate::jupiter::storage::base_storage::BaseStorage::new(std::sync::Arc::new(
                    db,
                )),
            },
        )
    }

    async fn insert_access_token(storage: &UserStorage, id: i64, username: &str, token: &str) {
        use sea_orm::{ActiveModelTrait, Set};

        crate::callisto::access_token::ActiveModel {
            id: Set(id),
            username: Set(username.into()),
            token: Set(token.into()),
            created_at: Set(chrono::Utc::now().naive_utc()),
            ..Default::default()
        }
        .insert(storage.get_connection())
        .await
        .unwrap();
    }

    async fn spawn_stub_website(
        status: StatusCode,
        body: &'static str,
    ) -> (String, tokio::task::JoinHandle<()>) {
        let app = Router::new().route(
            "/api/auth/get-session",
            get(move || async move { (status, [("content-type", "application/json")], body) }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let handle = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        (format!("http://{addr}"), handle)
    }

    async fn call_write_actor(
        state: WriteActorTestState,
        request: Request<Body>,
    ) -> (StatusCode, String) {
        let router = Router::new()
            .route("/write", get(write_actor_only))
            .with_state(state);
        let response = router.oneshot(request).await.expect("router responds");
        let status = response.status();
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("read body");
        (status, String::from_utf8_lossy(&body).to_string())
    }

    #[tokio::test]
    async fn write_actor_cookie() {
        let (session_store, counter) = counting_state(vec![Ok(Some(user("alice-cookie")))]);
        let state = WriteActorTestState {
            session_store,
            user_storage: UserStorage::mock(),
        };
        let (status, body) = call_write_actor(
            state,
            Request::builder()
                .uri("/write")
                .header(COOKIE, "better-auth.session_token=tok")
                .body(Body::empty())
                .unwrap(),
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "alice-cookie");
        assert_eq!(counter.call_count(), 1);
    }

    #[tokio::test]
    async fn write_actor_feishu_projection() {
        let (base_url, server) = spawn_stub_website(
            StatusCode::OK,
            r#"{"session":{"id":"s"},"user":{"id":"u","name":"fs_u","email":null,"image":null,"banned":false,"displayName":"张三"}}"#,
        )
        .await;
        let session_store = BrowserSessionStore::Website(
            super::website_session_store::WebsiteSessionStore::new(
                base_url,
                vec!["better-auth.session_token".to_string()],
            )
            .unwrap(),
        );
        let state = WriteActorTestState {
            session_store,
            user_storage: UserStorage::mock(),
        };

        let (status, body) = call_write_actor(
            state,
            Request::builder()
                .uri("/write")
                .header(COOKIE, "better-auth.session_token=feishu-sess")
                .body(Body::empty())
                .unwrap(),
        )
        .await;
        server.abort();

        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "fs_u");
    }

    #[tokio::test]
    async fn write_actor_pat() {
        let (_temp, user_storage) = write_actor_storage_fixture().await;
        let token = "brh18-valid-pat-token-1";
        insert_access_token(&user_storage, 18001, "bob-pat", token).await;
        let state = WriteActorTestState {
            session_store: BrowserSessionStore::Anonymous,
            user_storage,
        };

        let (status, body) = call_write_actor(
            state,
            Request::builder()
                .uri("/write")
                .header(http::header::AUTHORIZATION, format!("Bearer {token}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "bob-pat");
    }

    #[tokio::test]
    async fn write_actor_no_credential_is_401() {
        let state = WriteActorTestState {
            session_store: BrowserSessionStore::Anonymous,
            user_storage: UserStorage::mock(),
        };
        let (status, _body) = call_write_actor(
            state,
            Request::builder()
                .uri("/write")
                .body(Body::empty())
                .unwrap(),
        )
        .await;

        assert_eq!(status, StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn write_actor_invalid_bearer_is_401() {
        let (_temp, user_storage) = write_actor_storage_fixture().await;
        let state = WriteActorTestState {
            session_store: BrowserSessionStore::Anonymous,
            user_storage,
        };
        let (status, _body) = call_write_actor(
            state,
            Request::builder()
                .uri("/write")
                .header(http::header::AUTHORIZATION, "Bearer bot_x")
                .body(Body::empty())
                .unwrap(),
        )
        .await;

        assert_eq!(status, StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn write_actor_session_failure_is_401() {
        let (base_url, server) =
            spawn_stub_website(StatusCode::INTERNAL_SERVER_ERROR, "upstream failure").await;
        let session_store = BrowserSessionStore::Website(
            super::website_session_store::WebsiteSessionStore::new(
                base_url,
                vec!["better-auth.session_token".to_string()],
            )
            .unwrap(),
        );
        let state = WriteActorTestState {
            session_store,
            user_storage: UserStorage::mock(),
        };

        let (status, _body) = call_write_actor(
            state,
            Request::builder()
                .uri("/write")
                .header(COOKIE, "better-auth.session_token=broken-sess")
                .body(Body::empty())
                .unwrap(),
        )
        .await;
        server.abort();

        assert_eq!(status, StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn write_actor_duplicate_pat_owner_is_401() {
        let (_temp, user_storage) = write_actor_storage_fixture().await;
        let dup_token = "brh18-duplicate-pat-token";
        insert_access_token(&user_storage, 18002, "owner-one", dup_token).await;
        insert_access_token(&user_storage, 18003, "owner-two", dup_token).await;
        let state = WriteActorTestState {
            session_store: BrowserSessionStore::Anonymous,
            user_storage,
        };

        let (status, _body) = call_write_actor(
            state,
            Request::builder()
                .uri("/write")
                .header(http::header::AUTHORIZATION, format!("Bearer {dup_token}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;

        assert_eq!(status, StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn write_actor_pat_not_logged() {
        use std::{
            io::Write,
            sync::{Arc, Mutex},
        };

        use tracing::instrument::WithSubscriber;

        #[derive(Clone)]
        struct CapturedLogs(Arc<Mutex<Vec<u8>>>);

        impl Write for CapturedLogs {
            fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
                self.0.lock().unwrap().extend_from_slice(bytes);
                Ok(bytes.len())
            }

            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }

        let (_temp, user_storage) = write_actor_storage_fixture().await;
        let valid_pat = "brh18-secret-pat-valid-999111";
        let invalid_pat = "brh18-secret-pat-invalid-888222";
        insert_access_token(&user_storage, 18004, "carol-pat", valid_pat).await;

        let capture = CapturedLogs(Arc::new(Mutex::new(Vec::new())));
        let writer = capture.clone();
        let subscriber = tracing::Dispatch::new(
            tracing_subscriber::fmt()
                .with_ansi(false)
                .without_time()
                .with_max_level(tracing::Level::DEBUG)
                .with_writer(move || writer.clone())
                .finish(),
        );

        let state = WriteActorTestState {
            session_store: BrowserSessionStore::Anonymous,
            user_storage,
        };

        let (valid_status, valid_body, invalid_status) = async {
            tracing::debug!("brh18_log_capture_start");
            let (s1, b1) = call_write_actor(
                state.clone(),
                Request::builder()
                    .uri("/write")
                    .header(http::header::AUTHORIZATION, format!("Bearer {valid_pat}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await;
            let (s2, _b2) = call_write_actor(
                state,
                Request::builder()
                    .uri("/write")
                    .header(http::header::AUTHORIZATION, format!("Bearer {invalid_pat}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await;
            tracing::debug!("brh18_log_capture_end");
            (s1, b1, s2)
        }
        .with_subscriber(subscriber)
        .await;

        assert_eq!(valid_status, StatusCode::OK);
        assert_eq!(valid_body, "carol-pat");
        assert_eq!(invalid_status, StatusCode::UNAUTHORIZED);

        let logs = String::from_utf8(capture.0.lock().unwrap().clone()).unwrap();
        assert!(
            logs.contains("brh18_log_capture_start") && logs.contains("brh18_log_capture_end"),
            "debug tracing capture must be active"
        );
        assert!(
            !logs.contains(valid_pat),
            "valid PAT plaintext must never appear in debug logs"
        );
        assert!(
            !logs.contains(invalid_pat),
            "invalid PAT plaintext must never appear in debug logs"
        );
    }

    async fn mono_state_for_policy(
        policy: PushPolicy,
        push_auth: Option<crate::config::PushAuth>,
        session_store: BrowserSessionStore,
        use_real_db: bool,
    ) -> (Option<tempfile::TempDir>, super::MonoApiServiceState) {
        use std::sync::Arc;

        use crate::{
            ceres::api_service::cache::GitObjectCache,
            config::{PushTokenConfig, reload::ConfigHandle},
            contract::policy::entitystore::SharedEntityStore,
            jupiter::storage::Storage,
        };

        let (temp, mut storage) = if use_real_db {
            let temp = tempfile::TempDir::new().unwrap();
            let storage = crate::jupiter::tests::test_storage(temp.path()).await;
            (Some(temp), storage)
        } else {
            (None, Storage::mock())
        };

        let mut config = (*storage.config()).clone();
        config.monorepo.push_policy = policy;
        config.git.push_auth = push_auth.clone();
        if push_auth == Some(crate::config::PushAuth::Token) {
            config.git.push_tokens = vec![PushTokenConfig {
                name: "brh22-ci".to_owned(),
                token: "brh22-push-token".to_owned(),
                paths: Some(vec!["/".to_owned()]),
            }];
        }
        let config = Arc::new(config);
        storage.config_handle = ConfigHandle::from_arc(config.clone());
        storage.config = config;

        let state = super::MonoApiServiceState {
            session_store,
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open("redis://127.0.0.1:6379").expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: "brh22-test".to_owned(),
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        };
        (temp, state)
    }

    async fn maybe_write_actor_only(
        super::MaybeWriteActor(user): super::MaybeWriteActor,
    ) -> String {
        user.map(|u| u.username).unwrap_or_else(|| "none".into())
    }

    async fn write_and_maybe_actor(
        super::WriteActor(required): super::WriteActor,
        super::MaybeWriteActor(optional): super::MaybeWriteActor,
    ) -> String {
        format!(
            "{}|{}",
            required.username,
            optional.map(|u| u.username).unwrap_or_else(|| "-".into())
        )
    }

    async fn call_mono_router(
        state: super::MonoApiServiceState,
        handler: axum::routing::MethodRouter<super::MonoApiServiceState>,
        request: Request<Body>,
    ) -> (StatusCode, String) {
        let router = Router::new().route("/probe", handler).with_state(state);
        let response = router.oneshot(request).await.expect("router responds");
        let status = response.status();
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("read body");
        (status, String::from_utf8_lossy(&body).to_string())
    }

    #[tokio::test]
    async fn maybe_actor_review_session() {
        let (session_store, counter) = counting_state(vec![Ok(Some(user("review-alice")))]);
        let (_temp, state) =
            mono_state_for_policy(PushPolicy::Review, None, session_store, false).await;

        let (status, body) = call_mono_router(
            state,
            get(maybe_write_actor_only),
            Request::builder()
                .uri("/probe")
                .header(COOKIE, "better-auth.session_token=review-sess")
                .body(Body::empty())
                .unwrap(),
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "review-alice");
        assert_eq!(counter.call_count(), 1);
    }

    #[tokio::test]
    async fn maybe_actor_review_none() {
        let (session_store, counter) = counting_state(vec![Ok(None)]);
        let (_temp, state) =
            mono_state_for_policy(PushPolicy::Review, None, session_store, false).await;

        let (status, body) = call_mono_router(
            state,
            get(maybe_write_actor_only),
            Request::builder()
                .uri("/probe")
                .body(Body::empty())
                .unwrap(),
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "none");
        assert_eq!(counter.call_count(), 1);
    }

    #[tokio::test]
    async fn maybe_actor_trunk_token_none() {
        let (session_store, _counter) = counting_state(vec![Ok(Some(user("should-not-resolve")))]);
        let (_temp, state) = mono_state_for_policy(
            PushPolicy::Trunk,
            Some(crate::config::PushAuth::Token),
            session_store,
            true,
        )
        .await;
        let pat = "brh22-valid-pat-trunk-token";
        insert_access_token(&state.storage.user_storage(), 22001, "pat-owner", pat).await;

        let (status, body) = call_mono_router(
            state,
            get(maybe_write_actor_only),
            Request::builder()
                .uri("/probe")
                .header(COOKIE, "better-auth.session_token=ignored")
                .header(http::header::AUTHORIZATION, format!("Bearer {pat}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "none");
    }

    #[tokio::test]
    async fn maybe_actor_trunk_token_no_backend_calls() {
        use std::{
            io::Write,
            sync::{Arc, Mutex},
        };

        use tracing::instrument::WithSubscriber;

        #[derive(Clone)]
        struct WarnCapture(Arc<Mutex<Vec<u8>>>);
        impl Write for WarnCapture {
            fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
                self.0.lock().unwrap().extend_from_slice(bytes);
                Ok(bytes.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }

        // First: real DB containing a valid PAT + CountingSessionStore returning None
        // (so if trunk short-circuit were absent, session store would increment AND PAT would resolve).
        let (session_store, counter) = counting_state(vec![Ok(None)]);
        let (_temp, state) = mono_state_for_policy(
            PushPolicy::Trunk,
            Some(crate::config::PushAuth::Token),
            session_store,
            true,
        )
        .await;
        let pat = "brh22-trunk-token-no-backend-pat";
        insert_access_token(&state.storage.user_storage(), 22002, "pat-owner", pat).await;

        let (status, body) = call_mono_router(
            state,
            get(maybe_write_actor_only),
            Request::builder()
                .uri("/probe")
                .header(COOKIE, "better-auth.session_token=ignored")
                .header(http::header::AUTHORIZATION, format!("Bearer {pat}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "none");
        assert_eq!(
            counter.call_count(),
            0,
            "trunk + push_auth=token must make 0 session-store calls"
        );

        // Second: disconnected mock DB + Bearer header must produce 0 PAT lookup failures/calls.
        let (mock_session_store, mock_counter) = counting_state(vec![Ok(None)]);
        let (_temp2, mock_state) = mono_state_for_policy(
            PushPolicy::Trunk,
            Some(crate::config::PushAuth::Token),
            mock_session_store,
            false,
        )
        .await;
        let capture = WarnCapture(Arc::new(Mutex::new(Vec::new())));
        let writer = capture.clone();
        let subscriber = tracing::Dispatch::new(
            tracing_subscriber::fmt()
                .with_ansi(false)
                .without_time()
                .with_max_level(tracing::Level::DEBUG)
                .with_writer(move || writer.clone())
                .finish(),
        );
        let (mock_status, mock_body) = call_mono_router(
            mock_state,
            get(maybe_write_actor_only),
            Request::builder()
                .uri("/probe")
                .header(http::header::AUTHORIZATION, "Bearer any-token")
                .body(Body::empty())
                .unwrap(),
        )
        .with_subscriber(subscriber)
        .await;
        assert_eq!(mock_status, StatusCode::OK);
        assert_eq!(mock_body, "none");
        assert_eq!(mock_counter.call_count(), 0);
        let logs = String::from_utf8(capture.0.lock().unwrap().clone()).unwrap();
        assert!(
            !logs.contains("WriteActor:"),
            "trunk + push_auth=token must never touch PAT lookup backend"
        );
    }

    #[tokio::test]
    async fn maybe_actor_trunk_open_none() {
        let (session_store, _counter) = counting_state(vec![Ok(Some(user("should-not-resolve")))]);
        let (_temp, state) = mono_state_for_policy(
            PushPolicy::Trunk,
            Some(crate::config::PushAuth::None),
            session_store,
            true,
        )
        .await;
        let pat = "brh22-valid-pat-trunk-open";
        insert_access_token(&state.storage.user_storage(), 22003, "pat-owner", pat).await;

        let (status, body) = call_mono_router(
            state,
            get(maybe_write_actor_only),
            Request::builder()
                .uri("/probe")
                .header(COOKIE, "better-auth.session_token=ignored")
                .header(http::header::AUTHORIZATION, format!("Bearer {pat}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "none");
    }

    #[tokio::test]
    async fn maybe_actor_trunk_open_no_backend_calls() {
        use std::{
            io::Write,
            sync::{Arc, Mutex},
        };

        use tracing::instrument::WithSubscriber;

        #[derive(Clone)]
        struct WarnCapture(Arc<Mutex<Vec<u8>>>);
        impl Write for WarnCapture {
            fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
                self.0.lock().unwrap().extend_from_slice(bytes);
                Ok(bytes.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }

        let (session_store, counter) = counting_state(vec![Ok(None)]);
        let (_temp, state) = mono_state_for_policy(
            PushPolicy::Trunk,
            Some(crate::config::PushAuth::None),
            session_store,
            true,
        )
        .await;
        let pat = "brh22-trunk-open-no-backend-pat";
        insert_access_token(&state.storage.user_storage(), 22004, "pat-owner", pat).await;

        let (status, body) = call_mono_router(
            state,
            get(maybe_write_actor_only),
            Request::builder()
                .uri("/probe")
                .header(COOKIE, "better-auth.session_token=ignored")
                .header(http::header::AUTHORIZATION, format!("Bearer {pat}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "none");
        assert_eq!(
            counter.call_count(),
            0,
            "trunk + push_auth=none must make 0 session-store calls"
        );

        let (mock_session_store, mock_counter) = counting_state(vec![Ok(None)]);
        let (_temp2, mock_state) = mono_state_for_policy(
            PushPolicy::Trunk,
            Some(crate::config::PushAuth::None),
            mock_session_store,
            false,
        )
        .await;
        let capture = WarnCapture(Arc::new(Mutex::new(Vec::new())));
        let writer = capture.clone();
        let subscriber = tracing::Dispatch::new(
            tracing_subscriber::fmt()
                .with_ansi(false)
                .without_time()
                .with_max_level(tracing::Level::DEBUG)
                .with_writer(move || writer.clone())
                .finish(),
        );
        let (mock_status, mock_body) = call_mono_router(
            mock_state,
            get(maybe_write_actor_only),
            Request::builder()
                .uri("/probe")
                .header(http::header::AUTHORIZATION, "Bearer any-token")
                .body(Body::empty())
                .unwrap(),
        )
        .with_subscriber(subscriber)
        .await;
        assert_eq!(mock_status, StatusCode::OK);
        assert_eq!(mock_body, "none");
        assert_eq!(mock_counter.call_count(), 0);
        let logs = String::from_utf8(capture.0.lock().unwrap().clone()).unwrap();
        assert!(
            !logs.contains("WriteActor:"),
            "trunk + push_auth=none must never touch PAT lookup backend"
        );
    }

    #[tokio::test]
    async fn actor_single_session_lookup() {
        let (session_store, counter) = counting_state(vec![
            Ok(Some(user("first-actor"))),
            Ok(Some(user("second-actor-must-not-be-read"))),
        ]);
        let (_temp, state) =
            mono_state_for_policy(PushPolicy::Review, None, session_store, false).await;

        let (status, body) = call_mono_router(
            state,
            get(write_and_maybe_actor),
            Request::builder()
                .uri("/probe")
                .header(COOKIE, "better-auth.session_token=shared-sess")
                .body(Body::empty())
                .unwrap(),
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            body, "first-actor|first-actor",
            "WriteActor and MaybeWriteActor in the same request must see the same cached subject"
        );
        assert_eq!(
            counter.call_count(),
            1,
            "WriteActor + MaybeWriteActor must consult the session store at most once per request"
        );
    }
}
