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
        (status = 404, description = "Session not found"),
        (status = 409, description = "Invalid session status"),
    ),
    tag = BUCK_TAG
)]
async fn upload_manifest(
    user: LoginUser,
    Path(cl_link): Path<String>,
    state: State<MonoApiServiceState>,
    Json(payload): Json<ManifestPayload>,
) -> Result<Json<CommonResult<ManifestResponse>>, ApiError> {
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
    headers: HeaderMap,
    req: Request<Body>,
) -> Result<Json<CommonResult<FileUploadResponse>>, ApiError> {
    use axum::body::to_bytes;
    use percent_encoding::percent_decode_str;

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
        (status = 404, description = "Session not found"),
        (status = 409, description = "Invalid session status"),
    ),
    tag = BUCK_TAG
)]
async fn complete_upload(
    user: LoginUser,
    Path(cl_link): Path<String>,
    state: State<MonoApiServiceState>,
    payload: Option<Json<CompletePayload>>,
) -> Result<Json<CommonResult<CompleteResponse>>, ApiError> {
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
}
