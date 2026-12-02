//! Buck upload API router
//!
//! This module provides HTTP routes for the Buck upload batch API.

use axum::{
    Extension, Json,
    body::Body,
    extract::{Path, State},
    http::{HeaderMap, Request, StatusCode},
};
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{MonoApiServiceState, api_doc::BUCK_TAG, oauth::model::LoginUser},
    ceres::model::buck::*,
    common::errors::ApiError,
    contract::{
        api::common::CommonResult,
        policy::{
            ActionEnum,
            guard::cedar_guard::{GuardResource, authorize_http_action},
            scope::RequestScope,
        },
    },
};

fn authorize_buck_path(
    state: &MonoApiServiceState,
    username: &str,
    path: &str,
    scope: Option<RequestScope>,
) -> Result<(), ApiError> {
    let effective_scope = scope.unwrap_or(RequestScope::Unconstrained);
    authorize_http_action(
        state,
        "User",
        username,
        ActionEnum::EditChangeList,
        &GuardResource::Path(path.to_owned()),
        &effective_scope,
    )
}

async fn authorize_buck_cl(
    state: &MonoApiServiceState,
    username: &str,
    cl_link: &str,
    scope: Option<RequestScope>,
) -> Result<(), ApiError> {
    let resource = match state
        .storage
        .cl_storage()
        .get_cl(cl_link)
        .await
        .map_err(|e| ApiError::from(anyhow::Error::from(e)))?
    {
        Some(cl) => GuardResource::Path(cl.path),
        None => GuardResource::UnknownLink(cl_link.to_owned()),
    };
    let effective_scope = scope.unwrap_or(RequestScope::Unconstrained);
    authorize_http_action(
        state,
        "User",
        username,
        ActionEnum::EditChangeList,
        &resource,
        &effective_scope,
    )
}

pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new().nest(
        "/buck",
        OpenApiRouter::new()
            .routes(routes!(create_session))
            .routes(routes!(upload_manifest))
            .routes(routes!(upload_file))
            .routes(routes!(complete_upload)),
    )
}

/// Create upload session
///
/// Creates a new upload session and pre-creates a Draft CL.
#[utoipa::path(
    post,
    path = "/session/start",
    request_body = CreateSessionPayload,
    responses(
        (status = 200, body = CommonResult<SessionResponse>),
        (status = 400, description = "Invalid request parameters"),
        (status = 401, description = "Unauthorized"),
        (status = 403, description = "Forbidden"),
        (status = 404, description = "Path not found"),
    ),
    tag = BUCK_TAG
)]
async fn create_session(
    user: LoginUser,
    state: State<MonoApiServiceState>,
    scope: Option<Extension<RequestScope>>,
    Json(payload): Json<CreateSessionPayload>,
) -> Result<Json<CommonResult<SessionResponse>>, ApiError> {
    // Validate path
    let path = payload.path.trim();
    if path.is_empty() {
        return Err(ApiError::bad_request(anyhow::anyhow!(
            "Path cannot be empty"
        )));
    }

    authorize_buck_path(&state, &user.username, path, scope.map(|Extension(s)| s))?;

    let service_resp = state
        .monorepo()
        .create_buck_session(&user.username, path)
        .await
        .map_err(ApiError::from)?;

    let response = SessionResponse {
        cl_link: service_resp.cl_link,
        expires_at: service_resp.expires_at,
        max_file_size: service_resp.max_file_size,
        max_files: service_resp.max_files,
        max_concurrent_uploads: service_resp.max_concurrent_uploads,
    };

    Ok(Json(CommonResult::success(Some(response))))
}

/// Upload file manifest
///
/// Submit file manifest and get list of files that need to be uploaded.
#[utoipa::path(
    post,
    params(
        ("cl_link" = String, Path, description = "CL link (8-character alphanumeric identifier)")
    ),
    path = "/session/{cl_link}/manifest",
    request_body = ManifestPayload,
    responses(
        (status = 200, body = CommonResult<ManifestResponse>),
        (status = 400, description = "Invalid manifest format or empty"),
        (status = 401, description = "Unauthorized"),
        (status = 403, description = "Forbidden"),
        (status = 404, description = "Session not found"),
        (status = 409, description = "Invalid session status"),
    ),
    tag = BUCK_TAG
)]
async fn upload_manifest(
    user: LoginUser,
    Path(cl_link): Path<String>,
    state: State<MonoApiServiceState>,
    scope: Option<Extension<RequestScope>>,
    Json(payload): Json<ManifestPayload>,
) -> Result<Json<CommonResult<ManifestResponse>>, ApiError> {
    authorize_buck_cl(
        &state,
        &user.username,
        &cl_link,
        scope.map(|Extension(s)| s),
    )
    .await?;
    let response = state
        .monorepo()
        .process_buck_manifest(&user.username, &cl_link, payload)
        .await
        .map_err(ApiError::from)?;

    Ok(Json(CommonResult::success(Some(response))))
}

/// Upload file
///
/// Upload a single file content. Can be called concurrently for different files.
#[utoipa::path(
    post,
    params(
        ("cl_link" = String, Path, description = "CL link (8-character alphanumeric identifier)")
    ),
    path = "/session/{cl_link}/file",
    responses(
        (status = 200, body = CommonResult<FileUploadResponse>),
        (status = 400, description = "Invalid parameters or validation failed"),
        (status = 401, description = "Unauthorized"),
        (status = 403, description = "Forbidden"),
        (status = 404, description = "Session not found or file not in manifest"),
        (status = 413, description = "File too large"),
        (status = 415, description = "Invalid Content-Type"),
    ),
    tag = BUCK_TAG
)]
async fn upload_file(
    user: LoginUser,
    Path(cl_link): Path<String>,
    state: State<MonoApiServiceState>,
    scope: Option<Extension<RequestScope>>,
    headers: HeaderMap,
    req: Request<Body>,
) -> Result<Json<CommonResult<FileUploadResponse>>, ApiError> {
    use axum::body::to_bytes;
    use percent_encoding::percent_decode_str;

    authorize_buck_cl(
        &state,
        &user.username,
        &cl_link,
        scope.map(|Extension(s)| s),
    )
    .await?;

    // Parse file_size from header
    let file_size: u64 = headers
        .get("x-file-size")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.parse().ok())
        .ok_or_else(|| {
            ApiError::bad_request(anyhow::anyhow!("Missing or invalid X-File-Size header"))
        })?;

    // Get max_file_size from BuckService
    let max_size = state.storage.buck_service.max_file_size();
    if file_size > max_size {
        return Err(ApiError::with_status(
            StatusCode::PAYLOAD_TOO_LARGE,
            anyhow::anyhow!("File size {} exceeds limit {}", file_size, max_size),
        ));
    }

    // Acquire permits through BuckService
    let (_global_permit, _large_file_permit) = state
        .storage
        .buck_service
        .try_acquire_upload_permits(file_size)
        .map_err(|e| {
            tracing::warn!(
                "Buck upload rate limited: cl_link={}, file_size={}, user={}, error={}",
                cl_link,
                file_size,
                user.username,
                e
            );
            ApiError::from(e)
        })?;

    tracing::debug!(
        "Buck upload started: cl_link={}, file_size={}, is_large_file={}, user={}",
        cl_link,
        file_size,
        _large_file_permit.is_some(),
        user.username
    );

    // Validate Content-Type (must be present and application/octet-stream)
    match headers.get("content-type") {
        Some(ct) if ct == "application/octet-stream" => {}
        _ => {
            return Err(ApiError::with_status(
                StatusCode::UNSUPPORTED_MEDIA_TYPE,
                anyhow::anyhow!("Content-Type must be application/octet-stream"),
            ));
        }
    }

    // Parse remaining headers
    let file_path = headers
        .get("x-file-path")
        .and_then(|v| v.to_str().ok())
        .ok_or_else(|| ApiError::bad_request(anyhow::anyhow!("Missing X-File-Path header")))?;

    let file_path = percent_decode_str(file_path)
        .decode_utf8()
        .map_err(|e| ApiError::bad_request(anyhow::anyhow!("Invalid X-File-Path encoding: {}", e)))?
        .to_string();

    let file_hash = headers
        .get("x-file-hash")
        .and_then(|v| v.to_str().ok())
        .map(String::from);

    // Read body
    let body_bytes = to_bytes(req.into_body(), max_size as usize)
        .await
        .map_err(|e| ApiError::bad_request(anyhow::anyhow!("Failed to read body: {}", e)))?;

    let svc_resp = state
        .storage
        .buck_service
        .upload_file(
            &user.username,
            &cl_link,
            &file_path,
            file_size,
            file_hash.as_deref(),
            body_bytes,
        )
        .await
        .map_err(ApiError::from)?;

    Ok(Json(CommonResult::success(Some(FileUploadResponse {
        file_path: svc_resp.file_path,
        uploaded_size: svc_resp.uploaded_size,
        verified: svc_resp.verified,
    }))))
}

/// Complete upload
///
/// Complete the upload session, create Git commit, and activate CL.
/// Returns immediately - CI build is triggered asynchronously.
///
/// Request body is optional. Commit message is read from session.
#[utoipa::path(
    post,
    params(
        ("cl_link" = String, Path, description = "CL link (8-character alphanumeric identifier)")
    ),
    path = "/session/{cl_link}/complete",
    request_body(
        content = Option<CompletePayload>,
        description = "Optional empty payload. Can be omitted or sent as {}",
        content_type = "application/json"
    ),
    responses(
        (status = 200, body = CommonResult<CompleteResponse>),
        (status = 400, description = "Files not fully uploaded"),
        (status = 401, description = "Unauthorized"),
        (status = 403, description = "Forbidden"),
        (status = 404, description = "Session not found"),
        (status = 409, description = "Invalid session status"),
    ),
    tag = BUCK_TAG
)]
async fn complete_upload(
    user: LoginUser,
    Path(cl_link): Path<String>,
    state: State<MonoApiServiceState>,
    scope: Option<Extension<RequestScope>>,
    payload: Option<Json<CompletePayload>>,
) -> Result<Json<CommonResult<CompleteResponse>>, ApiError> {
    authorize_buck_cl(
        &state,
        &user.username,
        &cl_link,
        scope.map(|Extension(s)| s),
    )
    .await?;
    let payload = payload.map(|p| p.0).unwrap_or(CompletePayload {});
    let response = state
        .monorepo()
        .complete_buck_upload(&user.username, &cl_link, payload)
        .await
        .map_err(ApiError::from)?;

    Ok(Json(CommonResult::success(Some(response))))
}

#[cfg(test)]
mod tests {
    use std::sync::{Arc, Mutex};

    use axum::{
        body::{Body, to_bytes},
        http::{Request, StatusCode, header},
    };
    use git_internal::{
        hash::ObjectHash,
        internal::object::{
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use sea_orm::{ConnectionTrait, Statement};
    use tokio::sync::Semaphore;
    use tower::ServiceExt;
    use utoipa_axum::router::OpenApiRouter;

    use super::*;
    use crate::{
        api::oauth::{
            api_store::{BrowserSessionStore, FixedUserSessionStore},
            model::LoginUser,
        },
        ceres::api_service::cache::GitObjectCache,
        common::utils::MEGA_BRANCH_NAME,
        config::PushPolicy,
        contract::policy::entitystore::SharedEntityStore,
        jupiter::{
            service::{
                buck_service::BuckService, cl_service::CLService, git_service::GitService,
                mono_service::MonoService,
            },
            storage::{
                Storage, base_storage::StorageConnector, object_storage::mock_object_storage,
            },
        },
    };

    fn buck_cedar_acl_json() -> String {
        serde_json::json!({
            "users": {
                "User::\"root-maint\"": { "euid": "User::\"root-maint\"", "parents": ["UserGroup::\"root-maintainers\""] },
                "User::\"org-maint\"": { "euid": "User::\"org-maint\"", "parents": ["UserGroup::\"org-maintainers\""] },
                "User::\"proj-maint\"": { "euid": "User::\"proj-maint\"", "parents": ["UserGroup::\"proj-maintainers\""] },
                "User::\"other-maint\"": { "euid": "User::\"other-maint\"", "parents": ["UserGroup::\"other-maintainers\""] },
                "User::\"root-reader\"": { "euid": "User::\"root-reader\"", "parents": ["UserGroup::\"root-readers\""] }
            },
            "repos": {
                "Repository::\"/\"": {
                    "euid": "Repository::\"/\"",
                    "is_private": true,
                    "admins": "UserGroup::\"root-admins\"",
                    "maintainers": "UserGroup::\"root-maintainers\"",
                    "readers": "UserGroup::\"root-readers\"",
                    "parents": []
                },
                "Repository::\"/org\"": {
                    "euid": "Repository::\"/org\"",
                    "is_private": true,
                    "admins": "UserGroup::\"org-admins\"",
                    "maintainers": "UserGroup::\"org-maintainers\"",
                    "readers": "UserGroup::\"org-readers\"",
                    "parents": []
                },
                "Repository::\"/org/project\"": {
                    "euid": "Repository::\"/org/project\"",
                    "is_private": true,
                    "admins": "UserGroup::\"proj-admins\"",
                    "maintainers": "UserGroup::\"proj-maintainers\"",
                    "readers": "UserGroup::\"proj-readers\"",
                    "parents": []
                },
                "Repository::\"/org/other\"": {
                    "euid": "Repository::\"/org/other\"",
                    "is_private": true,
                    "admins": "UserGroup::\"other-admins\"",
                    "maintainers": "UserGroup::\"other-maintainers\"",
                    "readers": "UserGroup::\"other-readers\"",
                    "parents": []
                }
            },
            "user_groups": {
                "UserGroup::\"root-admins\"": { "euid": "UserGroup::\"root-admins\"", "parents": ["UserGroup::\"root-maintainers\""] },
                "UserGroup::\"root-maintainers\"": { "euid": "UserGroup::\"root-maintainers\"", "parents": ["UserGroup::\"root-readers\""] },
                "UserGroup::\"root-readers\"": { "euid": "UserGroup::\"root-readers\"", "parents": [] },
                "UserGroup::\"org-admins\"": { "euid": "UserGroup::\"org-admins\"", "parents": ["UserGroup::\"org-maintainers\""] },
                "UserGroup::\"org-maintainers\"": { "euid": "UserGroup::\"org-maintainers\"", "parents": ["UserGroup::\"org-readers\""] },
                "UserGroup::\"org-readers\"": { "euid": "UserGroup::\"org-readers\"", "parents": [] },
                "UserGroup::\"proj-admins\"": { "euid": "UserGroup::\"proj-admins\"", "parents": ["UserGroup::\"proj-maintainers\""] },
                "UserGroup::\"proj-maintainers\"": { "euid": "UserGroup::\"proj-maintainers\"", "parents": ["UserGroup::\"proj-readers\""] },
                "UserGroup::\"proj-readers\"": { "euid": "UserGroup::\"proj-readers\"", "parents": [] },
                "UserGroup::\"other-admins\"": { "euid": "UserGroup::\"other-admins\"", "parents": ["UserGroup::\"other-maintainers\""] },
                "UserGroup::\"other-maintainers\"": { "euid": "UserGroup::\"other-maintainers\"", "parents": ["UserGroup::\"other-readers\""] },
                "UserGroup::\"other-readers\"": { "euid": "UserGroup::\"other-readers\"", "parents": [] }
            },
            "changelists": {},
            "issues": {}
        })
        .to_string()
    }

    async fn seed_buck_repo_ref(storage: &Storage, path: &str) {
        let mono = storage.mono_storage();
        let tree = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            ObjectHash::from_bytes(&[0xab; 20]).expect("hash"),
            ".gitkeep".to_owned(),
        )])
        .expect("tree");
        let commit = Commit::from_tree_id(tree.id, vec![], "buck base");
        mono.save_mega_trees(vec![tree.clone()], commit.id, None)
            .await
            .expect("save trees");
        mono.save_mega_commits(vec![commit.clone()], None)
            .await
            .expect("save commits");
        mono.save_refs(
            crate::callisto::mega_refs::Model {
                id: 1,
                path: path.to_owned(),
                ref_name: MEGA_BRANCH_NAME.to_owned(),
                ref_commit_hash: commit.id.to_string(),
                ref_tree_hash: tree.id.to_string(),
                created_at: chrono::Utc::now().naive_utc(),
                updated_at: chrono::Utc::now().naive_utc(),
                is_cl: false,
            },
            None,
        )
        .await
        .expect("save ref");
    }

    async fn buck_cedar_state(
        enforcement: &str,
        username: Option<&str>,
    ) -> (tempfile::TempDir, Storage, MonoApiServiceState) {
        let temp = tempfile::tempdir().expect("temp dir");
        let mut config = crate::config::testing::isolated_config(temp.path().join("config"));
        config.monorepo.push_policy = PushPolicy::Review;
        config.cedar.enforcement = enforcement.to_owned();
        let buck_cfg = config.buck.clone().unwrap_or_default();
        let mut storage =
            crate::jupiter::tests::test_storage_with_config(temp.path(), config).await;
        let base = storage.mono_storage().base.clone();
        let git_service = GitService {
            obj_storage: mock_object_storage(),
        };
        storage.git_service = git_service.clone();
        storage.mono_service = MonoService {
            mono_storage: storage.mono_storage(),
            git_service: git_service.clone(),
        };
        let cl_service = CLService::new(base.clone());
        storage.buck_service = BuckService::new(
            base,
            cl_service,
            Arc::new(Semaphore::new(4)),
            Arc::new(Semaphore::new(2)),
            buck_cfg,
            git_service,
        )
        .expect("build BuckService");

        seed_buck_repo_ref(&storage, "/org/project").await;

        let session_store = match username {
            Some(name) => BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: LoginUser {
                    username: name.to_owned(),
                    ..Default::default()
                },
            }),
            None => BrowserSessionStore::Anonymous,
        };
        let entity_store = Arc::new(SharedEntityStore::new());
        entity_store
            .ensure(&buck_cedar_acl_json())
            .expect("ensure buck ACL snapshot");
        let redis_url =
            std::env::var("MEGA_REDIS__URL").unwrap_or_else(|_| "redis://127.0.0.1:16379".into());
        let state = MonoApiServiceState {
            session_store,
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open(redis_url).expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: format!("buck-test-{}", uuid::Uuid::new_v4()),
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store,
            storage: storage.clone(),
        };
        (temp, storage, state)
    }

    fn buck_app(state: MonoApiServiceState) -> axum::Router {
        let (router, _api) = OpenApiRouter::new().merge(routers()).split_for_parts();
        router.with_state(state)
    }

    async fn post_start(
        state: MonoApiServiceState,
        path: &str,
        cookie: Option<&str>,
    ) -> axum::response::Response {
        let mut req = Request::builder()
            .method("POST")
            .uri("/buck/session/start")
            .header(header::CONTENT_TYPE, "application/json");
        if let Some(c) = cookie {
            req = req.header(header::COOKIE, c);
        }
        buck_app(state)
            .oneshot(
                req.body(Body::from(serde_json::json!({ "path": path }).to_string()))
                    .expect("build request"),
            )
            .await
            .expect("router responds")
    }

    async fn capture_buck_warn_logs_async<F, Fut, T>(f: F) -> (T, String)
    where
        F: FnOnce() -> Fut,
        Fut: std::future::Future<Output = T>,
    {
        #[derive(Clone, Default)]
        struct BufWriter(Arc<Mutex<Vec<u8>>>);
        impl std::io::Write for BufWriter {
            fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
                self.0.lock().expect("lock").extend_from_slice(buf);
                Ok(buf.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }
        impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for BufWriter {
            type Writer = Self;
            fn make_writer(&'a self) -> Self::Writer {
                self.clone()
            }
        }

        let buf = Arc::new(Mutex::new(Vec::new()));
        let subscriber = tracing_subscriber::fmt()
            .with_max_level(tracing::Level::WARN)
            .with_ansi(false)
            .with_writer(BufWriter(buf.clone()))
            .finish();
        let _guard = tracing::subscriber::set_default(subscriber);
        tracing::callsite::rebuild_interest_cache();
        let out = f().await;
        let captured = String::from_utf8(buf.lock().expect("lock").clone()).expect("utf8 logs");
        (out, captured)
    }

    async fn count_table_rows(storage: &Storage, table: &str) -> i64 {
        let row = storage
            .cl_storage()
            .get_connection()
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                format!("SELECT COUNT(*) FROM {table}"),
            ))
            .await
            .expect("count query")
            .expect("count row");
        row.try_get_by_index::<i64>(0).expect("i64 count")
    }

    #[tokio::test]
    async fn buck_start_enforce_denies_reader_403() {
        for username in ["root-reader", "other-maint"] {
            let (_temp, _storage, state) = buck_cedar_state("enforce", Some(username)).await;
            let resp = post_start(
                state,
                "/org/project",
                Some(&format!("better-auth.session_token={username}")),
            )
            .await;
            assert_eq!(
                resp.status(),
                StatusCode::FORBIDDEN,
                "unauthorized {username} must get 403 on POST /buck/session/start"
            );
        }
    }

    #[tokio::test]
    async fn buck_start_enforce_403_no_dead_session() {
        let (_temp, storage, state) = buck_cedar_state("enforce", Some("root-reader")).await;
        let cl_before = count_table_rows(&storage, "mega_cl").await;
        let sess_before = count_table_rows(&storage, "buck_session").await;

        let resp = post_start(
            state,
            "/org/project",
            Some("better-auth.session_token=root-reader"),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        assert_eq!(count_table_rows(&storage, "mega_cl").await, cl_before);
        assert_eq!(
            count_table_rows(&storage, "buck_session").await,
            sess_before
        );
    }

    #[tokio::test]
    async fn buck_start_enforce_allows_maintainer() {
        let (_temp, _storage, state) = buck_cedar_state("enforce", Some("proj-maint")).await;
        let resp = post_start(
            state,
            "/org/project",
            Some("better-auth.session_token=proj-maint"),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
        let body = to_bytes(resp.into_body(), 64 * 1024).await.unwrap();
        let parsed: serde_json::Value =
            serde_json::from_slice(&body).expect("parse session response");
        assert_eq!(parsed["req_result"].as_bool(), Some(true));
        assert!(parsed["data"]["cl_link"].as_str().is_some());
    }

    #[tokio::test]
    async fn buck_start_enforce_allows_ancestor_maintainer() {
        for username in ["org-maint", "root-maint"] {
            let (_temp, _storage, state) = buck_cedar_state("enforce", Some(username)).await;
            let resp = post_start(
                state,
                "/org/project",
                Some(&format!("better-auth.session_token={username}")),
            )
            .await;
            assert_eq!(
                resp.status(),
                StatusCode::OK,
                "ancestor maintainer {username} must be allowed on /org/project"
            );
        }
    }

    #[tokio::test]
    async fn buck_start_off_allows() {
        let (_temp, _storage, state) = buck_cedar_state("off", Some("root-reader")).await;
        let resp = post_start(
            state,
            "/org/project",
            Some("better-auth.session_token=root-reader"),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn buck_start_shadow_reader_allows() {
        let (_temp, _storage, state) = buck_cedar_state("shadow", Some("root-reader")).await;
        let _ = post_start(
            state.clone(),
            "/org/project",
            Some("better-auth.session_token=root-reader"),
        )
        .await;
        let (resp, logs) = capture_buck_warn_logs_async(|| async {
            post_start(
                state,
                "/org/project",
                Some("better-auth.session_token=root-reader"),
            )
            .await
        })
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
        assert!(
            logs.contains("authz_would_deny"),
            "shadow /buck/session/start for reader must emit authz_would_deny, got: {logs}"
        );
    }

    #[tokio::test]
    async fn buck_start_unauth_401() {
        let (_temp, _storage, state) = buck_cedar_state("enforce", None).await;
        let resp = post_start(state, "/org/project", None).await;
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }

    // --- CPS-26: POST /buck/session/{cl_link}/file Cedar EditChangeList ---

    const HELLO_BYTES: &[u8] = b"hello";
    const HELLO_SHA1: &str = "sha1:aaf4c61ddcc5e8a2dabede0f3b482cd9aea9434d";

    async fn start_and_manifest(state: MonoApiServiceState, username: &str) -> String {
        let cookie = format!("better-auth.session_token={username}");
        let start_resp = post_start(state.clone(), "/org/project", Some(&cookie)).await;
        assert_eq!(start_resp.status(), StatusCode::OK);
        let start_bytes = to_bytes(start_resp.into_body(), 64 * 1024).await.unwrap();
        let start_json: serde_json::Value =
            serde_json::from_slice(&start_bytes).expect("parse start json");
        let cl_link = start_json["data"]["cl_link"]
            .as_str()
            .expect("cl_link")
            .to_owned();

        let manifest_resp = buck_app(state)
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(format!("/buck/session/{cl_link}/manifest"))
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        serde_json::json!({
                            "files": [{
                                "path": "hello.txt",
                                "size": HELLO_BYTES.len(),
                                "hash": HELLO_SHA1
                            }],
                            "commit_message": "buck test"
                        })
                        .to_string(),
                    ))
                    .expect("manifest request"),
            )
            .await
            .expect("manifest responds");
        assert_eq!(manifest_resp.status(), StatusCode::OK);
        cl_link
    }

    fn buck_spy_body() -> (Arc<std::sync::atomic::AtomicBool>, Body) {
        use std::{
            pin::Pin,
            sync::atomic::{AtomicBool, Ordering},
            task::{Context, Poll},
        };

        use bytes::Bytes;
        use futures::Stream;

        struct SpyStream {
            polled: Arc<AtomicBool>,
        }
        impl Stream for SpyStream {
            type Item = Result<Bytes, std::io::Error>;
            fn poll_next(self: Pin<&mut Self>, _cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
                self.polled.store(true, Ordering::SeqCst);
                Poll::Ready(Some(Ok(Bytes::from_static(HELLO_BYTES))))
            }
        }

        let polled = Arc::new(AtomicBool::new(false));
        let body = Body::from_stream(SpyStream {
            polled: Arc::clone(&polled),
        });
        (polled, body)
    }

    fn with_user(state: &MonoApiServiceState, username: Option<&str>) -> MonoApiServiceState {
        let mut cloned = state.clone();
        cloned.session_store = match username {
            Some(name) => BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: LoginUser {
                    username: name.to_owned(),
                    ..Default::default()
                },
            }),
            None => BrowserSessionStore::Anonymous,
        };
        cloned
    }

    async fn post_file(
        state: MonoApiServiceState,
        cl_link: &str,
        cookie: Option<&str>,
        body: Body,
    ) -> axum::response::Response {
        let mut req = Request::builder()
            .method("POST")
            .uri(format!("/buck/session/{cl_link}/file"))
            .header(header::CONTENT_TYPE, "application/octet-stream")
            .header("x-file-size", HELLO_BYTES.len().to_string())
            .header("x-file-path", "hello.txt")
            .header("x-file-hash", HELLO_SHA1);
        if let Some(c) = cookie {
            req = req.header(header::COOKIE, c);
        }
        buck_app(state)
            .oneshot(req.body(body).expect("file request"))
            .await
            .expect("file responds")
    }

    #[tokio::test]
    async fn buck_file_enforce_403_aborts_before_permit() {
        let (_temp, _storage, mut state) = buck_cedar_state("enforce", Some("proj-maint")).await;
        let cl_link = start_and_manifest(state.clone(), "proj-maint").await;

        // Replace BuckService with zero upload permits: if permit acquisition ran
        // before Cedar, the handler would return 429 instead of 403.
        let base = state.storage.mono_storage().base.clone();
        let buck_cfg = state.storage.config().buck.clone().unwrap_or_default();
        let git_service = state.storage.git_service.clone();
        state.storage.buck_service = BuckService::new(
            base.clone(),
            CLService::new(base),
            Arc::new(Semaphore::new(0)),
            Arc::new(Semaphore::new(0)),
            buck_cfg,
            git_service,
        )
        .expect("zero-permit BuckService");

        let reader_state = with_user(&state, Some("root-reader"));
        let resp = post_file(
            reader_state,
            &cl_link,
            Some("better-auth.session_token=root-reader"),
            Body::from(HELLO_BYTES.to_vec()),
        )
        .await;
        assert_eq!(
            resp.status(),
            StatusCode::FORBIDDEN,
            "Cedar 403 must run before try_acquire_upload_permits (otherwise 429)"
        );
    }

    #[tokio::test]
    async fn buck_file_enforce_403_aborts_before_body_read() {
        use std::sync::atomic::Ordering;

        let (_temp, _storage, state) = buck_cedar_state("enforce", Some("proj-maint")).await;
        let cl_link = start_and_manifest(state.clone(), "proj-maint").await;

        for username in ["root-reader", "other-maint"] {
            let unauth_state = with_user(&state, Some(username));
            let (polled, body) = buck_spy_body();
            let resp = post_file(
                unauth_state,
                &cl_link,
                Some(&format!("better-auth.session_token={username}")),
                body,
            )
            .await;
            assert_eq!(resp.status(), StatusCode::FORBIDDEN);
            assert!(
                !polled.load(Ordering::SeqCst),
                "403 for {username} must abort before reading request body"
            );
        }
    }

    #[tokio::test]
    async fn buck_file_unknown_cl_fail_closed() {
        let (_temp, _storage, state) = buck_cedar_state("enforce", Some("root-maint")).await;
        let resp = post_file(
            state,
            "UNKNOWN1",
            Some("better-auth.session_token=root-maint"),
            Body::from(HELLO_BYTES.to_vec()),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn buck_file_enforce_allows_maintainer() {
        for username in ["proj-maint", "org-maint", "root-maint"] {
            let (_temp, _storage, state) = buck_cedar_state("enforce", Some(username)).await;
            let cl_link = start_and_manifest(state.clone(), username).await;
            let resp = post_file(
                state,
                &cl_link,
                Some(&format!("better-auth.session_token={username}")),
                Body::from(HELLO_BYTES.to_vec()),
            )
            .await;
            assert_eq!(
                resp.status(),
                StatusCode::OK,
                "maintainer/ancestor {username} must be allowed on /buck/session/{{cl_link}}/file"
            );
        }
    }

    #[tokio::test]
    async fn buck_file_off_allows() {
        let (_temp, _storage, state) = buck_cedar_state("off", Some("root-reader")).await;
        let cl_link = start_and_manifest(state.clone(), "root-reader").await;
        let resp = post_file(
            state,
            &cl_link,
            Some("better-auth.session_token=root-reader"),
            Body::from(HELLO_BYTES.to_vec()),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn buck_file_shadow_reader_allows() {
        let (_temp, _storage, state) = buck_cedar_state("shadow", Some("root-reader")).await;
        let cl_link = start_and_manifest(state.clone(), "root-reader").await;
        let (resp, logs) = capture_buck_warn_logs_async(|| async {
            post_file(
                state,
                &cl_link,
                Some("better-auth.session_token=root-reader"),
                Body::from(HELLO_BYTES.to_vec()),
            )
            .await
        })
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
        assert!(
            logs.contains("authz_would_deny"),
            "shadow /buck/session/{{cl_link}}/file for reader must emit authz_would_deny, got: {logs}"
        );
    }

    #[tokio::test]
    async fn buck_file_unauth_401() {
        let (_temp, _storage, state) = buck_cedar_state("enforce", Some("proj-maint")).await;
        let cl_link = start_and_manifest(state.clone(), "proj-maint").await;
        let anon_state = with_user(&state, None);
        let resp = post_file(anon_state, &cl_link, None, Body::from(HELLO_BYTES.to_vec())).await;
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }

    // --- CPS-27: POST /buck/session/{cl_link}/manifest Cedar EditChangeList ---

    async fn start_only(state: MonoApiServiceState, username: &str) -> String {
        let cookie = format!("better-auth.session_token={username}");
        let start_resp = post_start(state, "/org/project", Some(&cookie)).await;
        assert_eq!(start_resp.status(), StatusCode::OK);
        let start_bytes = to_bytes(start_resp.into_body(), 64 * 1024).await.unwrap();
        let start_json: serde_json::Value =
            serde_json::from_slice(&start_bytes).expect("parse start json");
        start_json["data"]["cl_link"]
            .as_str()
            .expect("cl_link")
            .to_owned()
    }

    async fn post_manifest(
        state: MonoApiServiceState,
        cl_link: &str,
        cookie: Option<&str>,
    ) -> axum::response::Response {
        let mut req = Request::builder()
            .method("POST")
            .uri(format!("/buck/session/{cl_link}/manifest"))
            .header(header::CONTENT_TYPE, "application/json");
        if let Some(c) = cookie {
            req = req.header(header::COOKIE, c);
        }
        buck_app(state)
            .oneshot(
                req.body(Body::from(
                    serde_json::json!({
                        "files": [{
                            "path": "hello.txt",
                            "size": HELLO_BYTES.len(),
                            "hash": HELLO_SHA1
                        }],
                        "commit_message": "buck manifest test"
                    })
                    .to_string(),
                ))
                .expect("manifest request"),
            )
            .await
            .expect("manifest responds")
    }

    #[tokio::test]
    async fn buck_manifest_enforce_denies_unauthorized_403() {
        let (_temp, _storage, state) = buck_cedar_state("enforce", Some("proj-maint")).await;
        let cl_link = start_only(state.clone(), "proj-maint").await;

        for username in ["root-reader", "other-maint"] {
            let unauth_state = with_user(&state, Some(username));
            let resp = post_manifest(
                unauth_state,
                &cl_link,
                Some(&format!("better-auth.session_token={username}")),
            )
            .await;
            assert_eq!(
                resp.status(),
                StatusCode::FORBIDDEN,
                "unauthorized {username} must get 403 on /buck/session/{{cl_link}}/manifest"
            );
        }
    }

    #[tokio::test]
    async fn buck_manifest_enforce_403_zero_state_write() {
        let (_temp, storage, state) = buck_cedar_state("enforce", Some("proj-maint")).await;
        let cl_link = start_only(state.clone(), "proj-maint").await;
        let files_before = count_table_rows(&storage, "buck_session_file").await;
        assert_eq!(files_before, 0);

        let reader_state = with_user(&state, Some("root-reader"));
        let resp = post_manifest(
            reader_state,
            &cl_link,
            Some("better-auth.session_token=root-reader"),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        assert_eq!(
            count_table_rows(&storage, "buck_session_file").await,
            files_before,
            "403 rejection on /manifest must write zero buck_session_file rows"
        );
    }

    #[tokio::test]
    async fn buck_manifest_unknown_cl_fail_closed() {
        let (_temp, _storage, state) = buck_cedar_state("enforce", Some("root-maint")).await;
        let resp = post_manifest(
            state,
            "UNKNOWN2",
            Some("better-auth.session_token=root-maint"),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn buck_manifest_enforce_allows_maintainer() {
        for username in ["proj-maint", "org-maint", "root-maint"] {
            let (_temp, _storage, state) = buck_cedar_state("enforce", Some(username)).await;
            let cl_link = start_only(state.clone(), username).await;
            let resp = post_manifest(
                state,
                &cl_link,
                Some(&format!("better-auth.session_token={username}")),
            )
            .await;
            assert_eq!(
                resp.status(),
                StatusCode::OK,
                "maintainer/ancestor {username} must be allowed on /buck/session/{{cl_link}}/manifest"
            );
        }
    }

    #[tokio::test]
    async fn buck_manifest_off_allows() {
        let (_temp, _storage, state) = buck_cedar_state("off", Some("root-reader")).await;
        let cl_link = start_only(state.clone(), "root-reader").await;
        let resp = post_manifest(
            state,
            &cl_link,
            Some("better-auth.session_token=root-reader"),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn buck_manifest_shadow_reader_allows() {
        let (_temp, _storage, state) = buck_cedar_state("shadow", Some("root-reader")).await;
        let cl_link = start_only(state.clone(), "root-reader").await;
        let (resp, logs) = capture_buck_warn_logs_async(|| async {
            post_manifest(
                state,
                &cl_link,
                Some("better-auth.session_token=root-reader"),
            )
            .await
        })
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
        assert!(
            logs.contains("authz_would_deny"),
            "shadow /buck/session/{{cl_link}}/manifest for reader must emit authz_would_deny, got: {logs}"
        );
    }

    #[tokio::test]
    async fn buck_manifest_unauth_401() {
        let (_temp, _storage, state) = buck_cedar_state("enforce", Some("proj-maint")).await;
        let cl_link = start_only(state.clone(), "proj-maint").await;
        let anon_state = with_user(&state, None);
        let resp = post_manifest(anon_state, &cl_link, None).await;
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }

    async fn buck_cedar_state_with_vault(
        enforcement: &str,
        username: Option<&str>,
    ) -> (tempfile::TempDir, Storage, MonoApiServiceState) {
        let (temp, storage, mut state) = buck_cedar_state(enforcement, username).await;
        let vault = crate::contract::vault::integration::vault_core::VaultCore::config(
            storage.vault_storage(),
            temp.path().join("buck_vault_key.json"),
        )
        .await
        .expect("init test vault");
        let storage = storage.with_vault(vault);
        state.storage = storage.clone();
        (temp, storage, state)
    }

    async fn post_complete(
        state: MonoApiServiceState,
        cl_link: &str,
        cookie: Option<&str>,
    ) -> axum::response::Response {
        let mut req = Request::builder()
            .method("POST")
            .uri(format!("/buck/session/{cl_link}/complete"))
            .header(header::CONTENT_TYPE, "application/json");
        if let Some(c) = cookie {
            req = req.header(header::COOKIE, c);
        }
        buck_app(state)
            .oneshot(req.body(Body::from("{}")).expect("build complete request"))
            .await
            .expect("oneshot complete")
    }

    async fn start_manifest_and_upload_file(state: MonoApiServiceState, username: &str) -> String {
        let cl_link = start_and_manifest(state.clone(), username).await;
        let cookie = format!("better-auth.session_token={username}");
        let resp = post_file(
            state,
            &cl_link,
            Some(&cookie),
            Body::from(HELLO_BYTES.to_vec()),
        )
        .await;
        assert_eq!(
            resp.status(),
            StatusCode::OK,
            "file upload setup must succeed for {username}"
        );
        cl_link
    }

    #[tokio::test]
    async fn buck_complete_enforce_denies_unauthorized_403() {
        let (_temp, _storage, state) =
            buck_cedar_state_with_vault("enforce", Some("proj-maint")).await;
        let cl_link = start_manifest_and_upload_file(state.clone(), "proj-maint").await;

        for username in ["root-reader", "other-maint"] {
            let denied_state = with_user(&state, Some(username));
            let resp = post_complete(
                denied_state,
                &cl_link,
                Some(&format!("better-auth.session_token={username}")),
            )
            .await;
            assert_eq!(
                resp.status(),
                StatusCode::FORBIDDEN,
                "{username} must be denied 403 on /buck/session/{{cl_link}}/complete"
            );
        }
    }

    #[tokio::test]
    async fn buck_complete_enforce_403_zero_commit() {
        let (_temp, storage, state) =
            buck_cedar_state_with_vault("enforce", Some("proj-maint")).await;
        let cl_link = start_manifest_and_upload_file(state.clone(), "proj-maint").await;
        let commits_before = count_table_rows(&storage, "mega_commit").await;

        let reader_state = with_user(&state, Some("root-reader"));
        let resp = post_complete(
            reader_state,
            &cl_link,
            Some("better-auth.session_token=root-reader"),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        assert_eq!(
            count_table_rows(&storage, "mega_commit").await,
            commits_before,
            "403 rejection on /complete must create zero Git commits"
        );
        let cl_ref = storage
            .mono_storage()
            .get_ref_by_name(&format!("refs/cl/{cl_link}"))
            .await
            .expect("query cl ref");
        assert!(
            cl_ref.is_none(),
            "403 rejection on /complete must not create refs/cl/{{cl_link}}"
        );
    }

    #[tokio::test]
    async fn buck_complete_unknown_cl_fail_closed() {
        let (_temp, _storage, state) =
            buck_cedar_state_with_vault("enforce", Some("root-maint")).await;
        let resp = post_complete(
            state,
            "UNKNOWN3",
            Some("better-auth.session_token=root-maint"),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn buck_complete_enforce_e2e_maintainer_succeeds() {
        for username in ["proj-maint", "org-maint", "root-maint"] {
            let (_temp, storage, state) =
                buck_cedar_state_with_vault("enforce", Some(username)).await;
            let commits_before = count_table_rows(&storage, "mega_commit").await;
            let cl_link = start_manifest_and_upload_file(state.clone(), username).await;
            let resp = post_complete(
                state,
                &cl_link,
                Some(&format!("better-auth.session_token={username}")),
            )
            .await;
            assert_eq!(
                resp.status(),
                StatusCode::OK,
                "maintainer/ancestor {username} must complete full /start -> /manifest -> /file -> /complete flow"
            );
            assert_eq!(
                count_table_rows(&storage, "mega_commit").await,
                commits_before + 1,
                "successful /complete must create one new commit for {username}"
            );
        }
    }

    #[tokio::test]
    async fn buck_complete_off_allows() {
        let (_temp, storage, state) = buck_cedar_state_with_vault("off", Some("root-reader")).await;
        let commits_before = count_table_rows(&storage, "mega_commit").await;
        let cl_link = start_manifest_and_upload_file(state.clone(), "root-reader").await;
        let resp = post_complete(
            state,
            &cl_link,
            Some("better-auth.session_token=root-reader"),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(
            count_table_rows(&storage, "mega_commit").await,
            commits_before + 1
        );
    }

    #[tokio::test]
    async fn buck_complete_shadow_reader_allows() {
        let (_temp, _storage, state) =
            buck_cedar_state_with_vault("shadow", Some("root-reader")).await;
        let cl_link = start_manifest_and_upload_file(state.clone(), "root-reader").await;
        let (resp, logs) = capture_buck_warn_logs_async(|| async {
            post_complete(
                state,
                &cl_link,
                Some("better-auth.session_token=root-reader"),
            )
            .await
        })
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
        assert!(
            logs.contains("authz_would_deny"),
            "shadow /buck/session/{{cl_link}}/complete for reader must emit authz_would_deny, got: {logs}"
        );
    }

    #[tokio::test]
    async fn buck_complete_unauth_401() {
        let (_temp, _storage, state) =
            buck_cedar_state_with_vault("enforce", Some("proj-maint")).await;
        let cl_link = start_manifest_and_upload_file(state.clone(), "proj-maint").await;
        let anon_state = with_user(&state, None);
        let resp = post_complete(anon_state, &cl_link, None).await;
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }
}
