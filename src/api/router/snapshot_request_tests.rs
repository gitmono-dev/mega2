use std::{
    convert::Infallible,
    pin::Pin,
    sync::{
        Arc,
        atomic::{AtomicBool, AtomicUsize, Ordering},
    },
    task::{Context, Poll},
    time::Duration,
};

use axum::{
    Router,
    body::{Body, to_bytes},
    http::Request,
    middleware,
    response::Response,
    routing::get,
};
use bytes::Bytes;
use futures::{Stream, stream};
use serde_json::Value;
use tower::ServiceExt;

use super::{JSON_REQUEST_LIMIT, request::JSON_REQUEST_TIMEOUT, routers};
use crate::{
    api::{MonoApiServiceState, oauth::api_store::BrowserSessionStore},
    ceres::{
        api_service::cache::GitObjectCache,
        snapshot::{descriptor::build, runtime::runtime, view::SnapshotView},
    },
    config::testing::isolated_config,
    jupiter::tests::{test_redis_manager, test_storage_with_config},
    server::trace_context::{TraceContext, inject_trace_context},
};

pub(super) struct Fixture {
    app: Router,
    snapshot_id: String,
    lease_id: String,
    expires: u64,
    _temp: tempfile::TempDir,
}

impl Fixture {
    async fn new() -> Self {
        Self::with_mst2(
            crate::config::Mst2Config {
                enabled: true,
                instance_uuid: Some(uuid::Uuid::new_v4().to_string()),
                auth_token: Some(crate::config::secret::SecretString::new("mst2-input-test")),
                ..Default::default()
            },
            "off",
        )
        .await
    }

    pub(super) async fn with_mst2(mst2: crate::config::Mst2Config, enforcement: &str) -> Self {
        let temp = tempfile::TempDir::new().unwrap();
        let mut config = isolated_config(temp.path().join("config"));
        config.mst2 = mst2;
        config.cedar.enforcement = enforcement.to_owned();
        let storage = test_storage_with_config(temp.path(), config).await;
        let state = MonoApiServiceState {
            entity_store: storage.entity_store.clone(),
            storage,
            session_store: BrowserSessionStore::Anonymous,
            git_object_cache: Arc::new(GitObjectCache {
                connection: test_redis_manager().await,
                prefix: String::new(),
            }),
            listen_addr: "127.0.0.1:0".to_string(),
        };
        let view = SnapshotView::from_commit(&"1".repeat(40), &"2".repeat(40));
        let built = build(&state.storage.config().mst2, &view, "/", [3; 32]).unwrap();
        let ctx = runtime()
            .insert_context(built, &view.commit_oid, &view.root_tree_oid, 60)
            .expect("fixture lease registration must succeed");
        // Reproduce the server's nest-after-layer order: MST must establish
        // its own request context even when the earlier layer does not run.
        let app = Router::new()
            .route("/outside", get(|| async { "ok" }))
            .layer(middleware::from_fn(inject_trace_context))
            .nest("/api/v2", routers(state.clone()).with_state(state));
        Self {
            app,
            snapshot_id: ctx.built.snapshot_id,
            lease_id: ctx.lease_id,
            expires: ctx.lease_expires_at_unix,
            _temp: temp,
        }
    }

    fn request(&self, suffix: &str, body: Body) -> Request<Body> {
        Request::builder()
            .method("POST")
            .uri(format!("/api/v2/snapshots/{suffix}"))
            .header("authorization", "Bearer mst2-input-test")
            .header("x-mega-snapshot-lease", &self.lease_id)
            .header("content-type", "application/json")
            .body(body)
            .unwrap()
    }

    fn renew_path(&self) -> String {
        format!("leases/{}/renew", self.lease_id)
    }

    pub(super) async fn renew_with_auth(&self, value: axum::http::HeaderValue) -> Response {
        let mut request = self.request(&self.renew_path(), Body::from(r#"{"lease_seconds":120}"#));
        request.headers_mut().insert("authorization", value);
        let Ok(response) = self.app.clone().oneshot(request).await;
        response
    }

    fn assert_lease_unchanged(&self) {
        let ctx = runtime().context(&self.snapshot_id).unwrap();
        assert_eq!(ctx.lease_id, self.lease_id);
        assert_eq!(ctx.lease_expires_at_unix, self.expires);
    }
}

async fn assert_error(response: Response, status: u16, code: &str, retryable: bool) -> Value {
    assert_eq!(response.status().as_u16(), status);
    assert_eq!(response.headers()["content-type"], "application/json");
    let request_id = response.headers()["x-request-id"]
        .to_str()
        .unwrap()
        .to_string();
    assert!(!request_id.is_empty());
    let body = to_bytes(response.into_body(), 16 * 1024).await.unwrap();
    let value: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(value["error"]["code"], code);
    assert_eq!(value["error"]["request_id"], request_id);
    assert_eq!(value["error"]["retryable"], retryable);
    assert!(!value["error"]["message"].as_str().unwrap().is_empty());
    value
}

fn chunked(bytes: Vec<u8>) -> Body {
    let chunks: Vec<Result<Bytes, Infallible>> = bytes
        .chunks(4096)
        .map(|chunk| Ok(Bytes::copy_from_slice(chunk)))
        .collect();
    Body::from_stream(stream::iter(chunks))
}

#[tokio::test]
async fn mst2_json_actual_chunked_limit_has_typed_errors_on_every_post() {
    let fixture = Fixture::new().await;
    let paths = [
        "resolve".to_string(),
        fixture.renew_path(),
        format!("{}/lookup", fixture.snapshot_id),
        format!("{}/metadata/pages", fixture.snapshot_id),
        format!("{}/objects", fixture.snapshot_id),
        format!("{}/chunks", fixture.snapshot_id),
    ];
    for path in paths {
        for declared in [None, Some("2")] {
            let mut request = fixture.request(&path, chunked(vec![b' '; JSON_REQUEST_LIMIT + 1]));
            if let Some(length) = declared {
                request
                    .headers_mut()
                    .insert("content-length", length.parse().unwrap());
            }
            let response = fixture.app.clone().oneshot(request).await.unwrap();
            assert_error(response, 413, "LIMIT_EXCEEDED", false).await;
            fixture.assert_lease_unchanged();
        }
    }

    let mut body = br#"{"lease_seconds":120}"#.to_vec();
    body.resize(JSON_REQUEST_LIMIT, b' ');
    let response = fixture
        .app
        .clone()
        .oneshot(fixture.request(&fixture.renew_path(), chunked(body)))
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    assert!(!response.headers()["x-request-id"].is_empty());
    let renewed = runtime().context(&fixture.snapshot_id).unwrap();
    assert!(renewed.lease_expires_at_unix > fixture.expires);
}

#[tokio::test]
async fn mst2_json_declared_oversize_is_rejected_without_reading_body() {
    let fixture = Fixture::new().await;
    let polls = Arc::new(AtomicUsize::new(0));
    let observed = polls.clone();
    let body = Body::from_stream(stream::poll_fn(move |_| {
        observed.fetch_add(1, Ordering::SeqCst);
        Poll::<Option<Result<Bytes, Infallible>>>::Pending
    }));
    let mut request = fixture.request(&fixture.renew_path(), body);
    request.headers_mut().insert(
        "content-length",
        (JSON_REQUEST_LIMIT + 1).to_string().parse().unwrap(),
    );
    let response = fixture.app.clone().oneshot(request).await.unwrap();
    assert_error(response, 413, "LIMIT_EXCEEDED", false).await;
    assert_eq!(polls.load(Ordering::SeqCst), 0);
    fixture.assert_lease_unchanged();
}

#[tokio::test]
async fn mst2_json_closed_dtos_duplicates_and_malformed_input_do_not_renew() {
    let fixture = Fixture::new().await;
    let renew = fixture.renew_path();
    let lookup = format!("{}/lookup", fixture.snapshot_id);
    let metadata = format!("{}/metadata/pages", fixture.snapshot_id);
    let objects = format!("{}/objects", fixture.snapshot_id);
    let chunks = format!("{}/chunks", fixture.snapshot_id);
    let cases: Vec<(&str, &[u8])> = vec![
        ("resolve", br#"{"target":{"kind":"latest"},"scope":"/","scope":"/"}"#),
        ("resolve", br#"{"target":{"kind":"latest","kind":"latest"}}"#),
        ("resolve", br#"{"target":{"kind":"latest","extra":true}}"#),
        ("resolve", br#"{"target":{"kind":"latest"},"extra":true}"#),
        (&renew, br#"{"lease_seconds":3600,"lease_seconds":120}"#),
        (&renew, br#"{"lease_seconds":3600,"\u006cease_seconds":120}"#),
        (&renew, br#"{"lease_seconds":null,"lease_seconds":120}"#),
        (&renew, br#"{"lease_seconds":null,"\u006cease_seconds":120}"#),
        (&renew, br#"{"lease_seconds":null,"lease_seconds":null}"#),
        (&renew, br#"{"lease_seconds":3600,"extra":true}"#),
        (&renew, br#"{"lease_seconds":"120"}"#),
        (&renew, br#"{"lease_seconds":1.5}"#),
        (&renew, br#"{"lease_seconds":-1}"#),
        (&renew, br#"{"lease_seconds":NaN}"#),
        (&renew, br#"{"lease_seconds":Infinity}"#),
        (&renew, br#"{"lease_seconds":18446744073709551616}"#),
        (&renew, br#"{"lease_seconds":"#),
        (&renew, b"{\"lease_seconds\":\xff}"),
        (&renew, b"{\"lease_seconds\":3600} {}"),
        (&renew, b"{\"lease_seconds\":3600} x"),
        (&lookup, br#"{"paths":[],"paths":[]}"#),
        (&lookup, br#"{"paths":[],"extra":true}"#),
        (&metadata, br#"{"items":[],"items":[]}"#),
        (&metadata, br#"{"items":[],"extra":true}"#),
        (&metadata, br#"{"items":[{"directory_path":"/","route":[],"route":[]}]}"#),
        (&metadata, br#"{"items":[{"directory_path":"/","extra":true}]}"#),
        (&objects, br#"{"items":[],"items":[]}"#),
        (&objects, br#"{"items":[],"extra":true}"#),
        (&objects, br#"{"items":[{"path":"/a","path":"/b","expected_digest":"x"}]}"#),
        (&objects, br#"{"items":[{"path":"/a","expected_digest":"x","extra":true}]}"#),
        (&chunks, br#"{"items":[],"items":[]}"#),
        (&chunks, br#"{"items":[],"extra":true}"#),
        (&chunks, br#"{"items":[{"path":"/a","expected_digest":"x","map_id":"x","chunk_index":"0","chunk_index":"1"}]}"#),
        (&chunks, br#"{"items":[{"path":"/a","expected_digest":"x","map_id":"x","chunk_index":"0","extra":true}]}"#),
    ];
    for (path, body) in cases {
        let response = fixture
            .app
            .clone()
            .oneshot(fixture.request(path, Body::from(body.to_vec())))
            .await
            .unwrap();
        assert_error(response, 400, "INVALID_REQUEST", false).await;
        fixture.assert_lease_unchanged();
    }

    for body in [Body::empty(), Body::from("{} \r\n\t")] {
        let response = fixture
            .app
            .clone()
            .oneshot(fixture.request(&renew, body))
            .await
            .unwrap();
        assert_eq!(response.status(), 200);
        assert!(!response.headers()["x-request-id"].is_empty());
    }
}

struct SlowBody {
    interval: Option<tokio::time::Interval>,
    chunks: Arc<AtomicUsize>,
    dropped: Arc<AtomicBool>,
}

impl Stream for SlowBody {
    type Item = Result<Bytes, Infallible>;

    fn poll_next(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        let this = self.get_mut();
        match &mut this.interval {
            Some(interval) => match interval.poll_tick(cx) {
                Poll::Ready(_) => {
                    this.chunks.fetch_add(1, Ordering::SeqCst);
                    Poll::Ready(Some(Ok(Bytes::from_static(b" "))))
                }
                Poll::Pending => Poll::Pending,
            },
            None => Poll::Pending,
        }
    }
}

impl Drop for SlowBody {
    fn drop(&mut self) {
        self.dropped.store(true, Ordering::SeqCst);
    }
}

#[tokio::test]
async fn mst2_json_real_post_pending_and_trickle_bodies_hit_overall_deadline() {
    let fixture = Fixture::new().await;
    let exercise = |trickle: bool| {
        let app = fixture.app.clone();
        let dropped = Arc::new(AtomicBool::new(false));
        let chunks = Arc::new(AtomicUsize::new(0));
        let body = Body::from_stream(SlowBody {
            interval: trickle.then(|| tokio::time::interval(Duration::from_millis(50))),
            chunks: chunks.clone(),
            dropped: dropped.clone(),
        });
        let request = fixture.request(&fixture.renew_path(), body);
        async move {
            let response = tokio::time::timeout(
                JSON_REQUEST_TIMEOUT + Duration::from_secs(5),
                app.oneshot(request),
            )
            .await
            .expect("MST input deadline must terminate the request")
            .unwrap();
            assert_error(response, 503, "TEMPORARY_UNAVAILABLE", true).await;
            assert!(dropped.load(Ordering::SeqCst));
            if trickle {
                assert!(chunks.load(Ordering::SeqCst) > 1);
            } else {
                assert_eq!(chunks.load(Ordering::SeqCst), 0);
            }
        }
    };
    tokio::join!(exercise(false), exercise(true));
    fixture.assert_lease_unchanged();
    let response = fixture
        .app
        .clone()
        .oneshot(fixture.request(&fixture.renew_path(), Body::from("{}")))
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
}

#[tokio::test]
async fn mst2_json_body_read_failure_is_typed_and_preserves_request_context() {
    let fixture = Fixture::new().await;
    let body = Body::from_stream(stream::once(async {
        Err::<Bytes, _>(std::io::Error::other("private backend key must not leak"))
    }));
    let mut request = fixture.request(&fixture.renew_path(), body);
    request
        .headers_mut()
        .insert("x-request-id", "different-inbound-id".parse().unwrap());
    request.extensions_mut().insert(TraceContext {
        trace_id: Arc::from("existing-trace-id"),
    });
    let response = fixture.app.clone().oneshot(request).await.unwrap();
    let value = assert_error(response, 400, "INVALID_REQUEST", false).await;
    assert_eq!(value["error"]["request_id"], "existing-trace-id");
    assert_eq!(value["error"]["message"], "could not read request body");
    fixture.assert_lease_unchanged();

    let mut request = fixture.request(&fixture.renew_path(), Body::from("{"));
    request
        .headers_mut()
        .insert("x-request-id", "accepted-inbound-id".parse().unwrap());
    let response = fixture.app.clone().oneshot(request).await.unwrap();
    let value = assert_error(response, 400, "INVALID_REQUEST", false).await;
    assert_eq!(value["error"]["request_id"], "accepted-inbound-id");
}

pub(super) fn session_reader(state: &mut MonoApiServiceState, restrict_nested: bool) {
    use crate::api::oauth::{api_store::FixedUserSessionStore, model::LoginUser};
    let mut config = (*state.storage.config()).clone();
    config.cedar.enforcement = "enforce".into();
    config.monorepo.push_policy = crate::config::PushPolicy::Review;
    state.storage.config = Arc::new(config);
    state.storage.config_handle =
        crate::config::reload::ConfigHandle::from_arc(state.storage.config.clone());
    state.session_store = BrowserSessionStore::Fixed(FixedUserSessionStore {
        user: LoginUser {
            username: "reader".into(),
            ..Default::default()
        },
    });
    let group = r#"UserGroup::"private""#;
    let user = r#"User::"reader""#;
    let mut acl = serde_json::json!({
        "users": {(user): {"euid": user, "parents":[]}},
        "user_groups": {(group): {"euid": group, "parents":[]}},
        "repos": {}, "changelists": {}, "issues": {}
    });
    for (path, private) in [
        ("/", true),
        ("/project", false),
        ("/project/nested", restrict_nested),
    ] {
        let id = format!(r#"Repository::"{path}""#);
        acl["repos"][&id] = serde_json::json!({
            "euid": id, "is_private": private, "admins": group, "maintainers": group,
            "readers": group, "parents": []
        });
    }
    state.entity_store.swap(&acl.to_string()).unwrap();
}

// Descriptor and rejection paths can run with the real middleware and Cedar
// engine without opening a database or fetching a blob.
fn auth_fixture(restrict_nested: bool) -> (MonoApiServiceState, Fixture) {
    let mut storage = crate::jupiter::storage::Storage::mock();
    let mut config = (*storage.config()).clone();
    config.mst2.enabled = true;
    config.mst2.instance_uuid = Some(uuid::Uuid::new_v4().to_string());
    config.mst2.auth_token = Some(crate::config::secret::SecretString::new("mst2-input-test"));
    let view = SnapshotView::from_commit(&"a".repeat(40), &"b".repeat(40));
    let built = build(&config.mst2, &view, "/project", [4; 32]).unwrap();
    let ctx = runtime()
        .insert_context(built, &view.commit_oid, &view.root_tree_oid, 60)
        .unwrap();
    let client = redis::Client::open(config.redis.url.as_str()).unwrap();
    storage.config_handle = crate::config::reload::ConfigHandle::new(config);
    let mut state = MonoApiServiceState {
        entity_store: storage.entity_store.clone(),
        storage,
        session_store: BrowserSessionStore::Anonymous,
        git_object_cache: Arc::new(GitObjectCache {
            connection: redis::aio::ConnectionManager::new_lazy_with_config(
                client,
                redis::aio::ConnectionManagerConfig::new(),
            )
            .unwrap(),
            prefix: String::new(),
        }),
        listen_addr: "127.0.0.1:0".into(),
    };
    session_reader(&mut state, restrict_nested);
    let app = Router::new().nest("/api/v2", routers(state.clone()).with_state(state.clone()));
    (
        state,
        Fixture {
            app,
            snapshot_id: ctx.built.snapshot_id,
            lease_id: ctx.lease_id,
            expires: ctx.lease_expires_at_unix,
            _temp: tempfile::tempdir().unwrap(),
        },
    )
}

#[tokio::test]
async fn mst2_auth_public_capabilities_and_typed_credential_lease_failures() {
    let (_state, fixture) = auth_fixture(true);
    let app = &fixture.app;
    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/v2/snapshots/capabilities")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    assert!(!response.headers()["x-request-id"].is_empty());

    let descriptor = || {
        let mut req = fixture.request(
            &format!("{}/descriptor", fixture.snapshot_id),
            Body::empty(),
        );
        *req.method_mut() = axum::http::Method::GET;
        req
    };
    for header in ["authorization", "x-mega-snapshot-lease"] {
        let mut req = descriptor();
        req.headers_mut().remove(header);
        assert_error(
            app.clone().oneshot(req).await.unwrap(),
            401,
            "UNAUTHENTICATED",
            false,
        )
        .await;
    }
    assert_eq!(
        app.clone().oneshot(descriptor()).await.unwrap().status(),
        200
    );
    let mut wrong = descriptor();
    wrong
        .headers_mut()
        .insert("x-mega-snapshot-lease", "wrong".parse().unwrap());
    assert_error(
        app.clone().oneshot(wrong).await.unwrap(),
        410,
        "LEASE_EXPIRED",
        false,
    )
    .await;
    assert!(runtime().release_lease(&fixture.lease_id));
    assert_error(
        app.clone().oneshot(descriptor()).await.unwrap(),
        410,
        "LEASE_EXPIRED",
        false,
    )
    .await;
}

#[tokio::test]
async fn mst2_auth_session_scope_and_every_path_precede_lookup() {
    let (_state, fixture) = auth_fixture(true);
    let send = |method: &str, route: &str, body: &str| {
        let suffix = if route == "resolve" {
            route.to_owned()
        } else {
            format!("{}/{route}", fixture.snapshot_id)
        };
        let mut req = fixture.request(&suffix, Body::from(body.to_owned()));
        *req.method_mut() = method.parse().unwrap();
        req.headers_mut().remove("authorization");
        req.headers_mut()
            .insert("cookie", "session=test".parse().unwrap());
        fixture.app.clone().oneshot(req)
    };
    assert_eq!(send("GET", "descriptor", "").await.unwrap().status(), 200);
    for (method, route, body) in [
        (
            "POST",
            "resolve",
            r#"{"target":{"kind":"latest"},"scope":"/project/nested"}"#,
        ),
        ("GET", "directory?path=/nested", ""),
        ("POST", "lookup", r#"{"paths":["/file","/nested/absent"]}"#),
        (
            "POST",
            "metadata/pages",
            r#"{"items":[{"directory_path":"/"},{"directory_path":"/nested"}]}"#,
        ),
        ("GET", "blob?path=/nested/file", ""),
        ("GET", "chunk-map?path=/nested/file", ""),
        ("GET", "chunk-map/pages?path=/nested/file", ""),
        (
            "POST",
            "objects",
            r#"{"items":[{"path":"/missing","expected_digest":"x"},{"path":"/nested/file","expected_digest":"x"}]}"#,
        ),
        (
            "POST",
            "chunks",
            r#"{"items":[{"path":"/nested/file","expected_digest":"x","map_id":"x","chunk_index":"0"}]}"#,
        ),
    ] {
        let error = assert_error(
            send(method, route, body).await.unwrap(),
            403,
            "SCOPE_FORBIDDEN",
            false,
        )
        .await;
        assert_eq!(error["error"]["message"], "snapshot access denied");
    }
    assert_eq!(
        send("HEAD", "blob?path=/nested/file", "")
            .await
            .unwrap()
            .status(),
        403
    );
    for path in ["%2F%2E%2E%2Foutside", "/../missing", "//nested", "/./file"] {
        let response = send("GET", &format!("blob?path={path}"), "").await.unwrap();
        assert_error(response, 400, "SCOPE_INVALID", false).await;
    }
}

#[tokio::test]
async fn mst2_auth_rechecks_nested_acl_and_epoch_before_frame_delivery() {
    for change_epoch in [false, true] {
        let (mut state, fixture) = auth_fixture(false);
        let mut request =
            fixture.request(&format!("{}/objects", fixture.snapshot_id), Body::empty());
        request.headers_mut().remove("authorization");
        request
            .headers_mut()
            .insert("cookie", "session=test".parse().unwrap());
        let (access, ctx) = super::auth::authenticate_request(
            &state,
            request.headers(),
            &format!("{}/objects", fixture.snapshot_id),
        )
        .await
        .unwrap();
        let ctx = ctx.unwrap();
        let response = super::REQUEST_ACCESS
            .scope(access, async {
                super::authorize_paths(
                    &state,
                    &ctx.built.descriptor.scope,
                    &["/file".into(), "/nested/file".into()],
                )
                .unwrap();
                super::revalidate_request(&state, &ctx).await.unwrap();
                super::guarded_treeframe_response(
                    &state,
                    &ctx,
                    &fixture.snapshot_id,
                    b"",
                    vec![vec![1]],
                )
                .unwrap()
            })
            .await;
        if change_epoch {
            let mut candidate = (*state.storage.config()).clone();
            candidate.mst2.authorization_epoch = "rotation-2".into();
            state.storage.config_handle().reload(candidate).unwrap();
            let denied = fixture
                .app
                .clone()
                .oneshot(fixture.request(&fixture.renew_path(), Body::empty()))
                .await
                .unwrap();
            assert_error(denied, 403, "SCOPE_FORBIDDEN", false).await;
        } else {
            session_reader(&mut state, true);
        }
        assert!(to_bytes(response.into_body(), 1024).await.is_err());
    }
}

#[tokio::test]
async fn frame_cache_isolates_principals_and_rechecks_cedar_and_epoch_before_bytes() {
    use mst2_codec::treeframe::{Frame, KIND_OBJECT};
    use sha2::{Digest, Sha256};

    use crate::ceres::snapshot::{
        frame_cache::FrameCache,
        frame_stream::{Encoding, FrameStream},
    };

    for revoke_epoch in [false, true] {
        let (mut state, fixture) = auth_fixture(false);
        let mut config = state.storage.config().mst2.clone();
        config.frame_cache_bytes = 8192;
        let cache = Arc::new(FrameCache::new(&config));
        let suffix = format!("{}/objects", fixture.snapshot_id);
        let path = "/nested/file".to_string();
        let data = b"fixed".to_vec();
        let id: [u8; 32] = Sha256::digest(&data).into();
        let mut session = fixture.request(&suffix, Body::empty());
        session.headers_mut().remove("authorization");
        session
            .headers_mut()
            .insert("cookie", "session=test".parse().unwrap());
        let mut delayed = None;
        // This session must miss even when the deployment credential has
        // just populated the exact same scope, path, OID and digest.
        for (i, req) in [&fixture.request(&suffix, Body::empty()), &session, &session]
            .into_iter()
            .enumerate()
        {
            let (access, ctx) = super::auth::authenticate_request(&state, req.headers(), &suffix)
                .await
                .unwrap();
            let ctx = ctx.unwrap();
            let response = super::REQUEST_ACCESS.scope(access, async {
                super::authorize_paths(&state, &ctx.built.descriptor.scope, [&path]).unwrap();
                let mut binding = super::auth::frame_binding(&ctx).unwrap();
                binding.add(path.as_bytes());
                binding.add(b"fixed-oid");
                binding.add(&id);
                let key = binding.key(KIND_OBJECT, Encoding::Identity);
                let mut stream = FrameStream::for_response(&cache, Encoding::Identity);
                let hit = stream.cached(&cache, key, |candidate| {
                    matches!(candidate, Frame::Object(batch) if batch.objects == [(id, data.clone())])
                }).await;
                assert_eq!(hit.is_some(), i == 2);
                let bytes = match hit {
                    Some(bytes) => bytes,
                    None => {
                        let bytes = stream.object(vec![(id, data.clone())]).unwrap();
                        cache.insert(key, &bytes).await;
                        bytes
                    }
                };
                let end = stream.end(1, 1, data.len() as u64, Sha256::digest(b"{}").into());
                super::guarded_treeframe_response(&state, &ctx, &fixture.snapshot_id, b"{}", vec![bytes, end]).unwrap()
            }).await;
            if i == 2 {
                delayed = Some(response);
            } else {
                let bytes = to_bytes(response.into_body(), 1024).await.unwrap();
                assert_eq!(
                    mst2_codec::treeframe::parse_stream(&bytes).unwrap().len(),
                    2
                );
            }
        }
        assert_eq!(cache.hits(), 1);
        if revoke_epoch {
            let mut candidate = (*state.storage.config()).clone();
            candidate.mst2.authorization_epoch = "changed".into();
            state.storage.config_handle().reload(candidate).unwrap();
            assert_error(
                fixture
                    .app
                    .clone()
                    .oneshot(fixture.request(&fixture.renew_path(), Body::empty()))
                    .await
                    .unwrap(),
                403,
                "SCOPE_FORBIDDEN",
                false,
            )
            .await;
        } else {
            session_reader(&mut state, true);
            let (access, ctx) =
                super::auth::authenticate_request(&state, session.headers(), &suffix)
                    .await
                    .unwrap();
            super::REQUEST_ACCESS
                .scope(access, async {
                    let error = super::authorize_paths(
                        &state,
                        &ctx.unwrap().built.descriptor.scope,
                        [&path],
                    )
                    .unwrap_err();
                    assert_eq!(error.code, super::SnapshotErrorCode::ScopeForbidden);
                })
                .await;
        }
        assert!(to_bytes(delayed.unwrap().into_body(), 1024).await.is_err());
        assert_eq!(cache.hits(), 1);
    }
}

#[tokio::test]
async fn mst2_scheduling_and_hints_recheck_real_cedar_members_without_storage() {
    use mst2_codec::metapage::{Entry, EntryKind};

    let (state, fixture) = auth_fixture(true);
    let mut config = (*state.storage.config()).clone();
    let send = |method: &str, route: &str, body: &str| {
        let mut req = fixture.request(
            &format!("{}/{route}", fixture.snapshot_id),
            Body::from(body.to_owned()),
        );
        *req.method_mut() = method.parse().unwrap();
        req.headers_mut().remove("authorization");
        req.headers_mut()
            .insert("cookie", "session=test".parse().unwrap());
        req.headers_mut()
            .insert("x-request-id", "fixed-mst2-reader".parse().unwrap());
        fixture.app.clone().oneshot(req)
    };
    let response = send("GET", "region-hints?path=/", "").await.unwrap();
    assert_error(response, 404, "PATH_NOT_FOUND", false).await;
    let mut baseline = None;
    for on in [false, true, false] {
        config.mst2.scheduling_enabled = on;
        config.mst2.region_hints_enabled = on;
        state
            .storage
            .config_handle()
            .reload(config.clone())
            .unwrap();
        let mut results = Vec::new();
        for (method, route, body, status) in [
            ("GET", "descriptor", "", 200),
            ("POST", "objects", r#"{"region_id":"anything"}"#, 400),
            (
                "POST",
                "objects",
                r#"{"items":[{"path":"/file","expected_digest":"x"},{"path":"/nested/file","expected_digest":"x"}]}"#,
                403,
            ),
            (
                "POST",
                "objects",
                r#"{"items":[{"path":"/file","expected_digest":"x"},{"path":"/../outside","expected_digest":"x"}]}"#,
                400,
            ),
        ] {
            let (parts, body) = send(method, route, body).await.unwrap().into_parts();
            assert_eq!(parts.status.as_u16(), status);
            results.push((parts.headers, to_bytes(body, 16384).await.unwrap()));
        }
        assert_eq!(baseline.get_or_insert_with(|| results.clone()), &results);
        if on {
            assert_error(
                send("GET", "region-hints?path=/nested", "").await.unwrap(),
                403,
                "SCOPE_FORBIDDEN",
                false,
            )
            .await;
            // A public directory can have a private direct member. The
            // catalog must check the generated member paths, too.
            let mut req = fixture.request(
                &format!("{}/region-hints", fixture.snapshot_id),
                Body::empty(),
            );
            req.headers_mut().remove("authorization");
            req.headers_mut()
                .insert("cookie", "session=test".parse().unwrap());
            let (access, _) = super::auth::authenticate_request(
                &state,
                req.headers(),
                &format!("{}/region-hints", fixture.snapshot_id),
            )
            .await
            .unwrap();
            super::REQUEST_ACCESS
                .scope(access, async {
                    super::authorize_paths(&state, "/project", &["/".into()]).unwrap();
                    let entries = [
                        Entry::file(EntryKind::Regular, b"file", 1, [1; 32]),
                        Entry::file(EntryKind::Regular, b"nested", 2, [2; 32]),
                    ];
                    let rejection =
                        super::hint_response(&state, "/project", "/", &[3; 32], &entries, None)
                            .unwrap_err();
                    assert_eq!(rejection.code, super::SnapshotErrorCode::ScopeForbidden);
                })
                .await;
        }
    }
}
