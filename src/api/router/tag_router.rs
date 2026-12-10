use std::path::Path as StdPath;

use anyhow::anyhow;
use axum::{
    Extension, Json,
    extract::{Path, Query, State},
    http::HeaderMap,
};
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{
        MonoApiServiceState,
        api_doc::TAG_MANAGE,
        oauth::MaybeWriteActor,
        router::preview_router::{authorize_bot_code_read, write_requester},
    },
    ceres::model::tag::{
        CreateTagRequest, DeleteTagResponse, TagListQuery, TagListResponse, TagPathQuery,
        TagResponse, normalize_tag_selector_path,
    },
    common::errors::{ApiError, map_ceres_error},
    config::PushPolicy,
    contract::{
        api::common::{CommonResult, Pagination},
        policy::{
            ActionEnum,
            guard::{
                bot_assertion::DelegatedBotContext,
                cedar_guard::{ANONYMOUS_PRINCIPAL_ID, GuardResource, authorize_http_action},
            },
            scope::RequestScope,
        },
    },
};

fn authorize_review_tag_push(
    state: &MonoApiServiceState,
    requester: Option<&str>,
    target_path: &str,
    scope: Option<RequestScope>,
) -> Result<(), ApiError> {
    if state.storage.config().monorepo.push_policy == PushPolicy::Trunk {
        return Ok(());
    }
    let principal_id = requester.unwrap_or(ANONYMOUS_PRINCIPAL_ID);
    let effective_scope = scope.unwrap_or(RequestScope::Unconstrained);
    authorize_http_action(
        state,
        "User",
        principal_id,
        ActionEnum::PushRepo,
        &GuardResource::Path(target_path.to_owned()),
        &effective_scope,
    )
}

pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new()
        .routes(routes!(create_tag))
        .routes(routes!(list_tags))
        .routes(routes!(get_tag))
        .routes(routes!(delete_tag))
}

// Note: query-based path_context is intentionally removed for tag APIs; repo selection is
// resolved from router context (MonoApiServiceState) or request body for create if needed.

/// Resolve a target string (possibly "HEAD" or a commit hash) to an actual commit SHA.
/// If target_opt is Some and not "HEAD", return it directly. If it's None or "HEAD",
/// resolve to the repository's current HEAD/default branch commit.
async fn resolve_target_commit_id(
    state: &MonoApiServiceState,
    path_context: Option<&str>,
    target_opt: Option<&str>,
) -> Result<String, ApiError> {
    // if caller provided a specific non-"HEAD" target, use it directly
    if let Some(t) = target_opt
        && t != "HEAD"
        && !t.is_empty()
    {
        return Ok(t.to_string());
    }

    let import_dir = state.storage.config().monorepo.import_dir.clone();
    if let Some(path) = path_context {
        let std_path = StdPath::new(path);
        if std_path.starts_with(&import_dir) && std_path != StdPath::new(&import_dir) {
            // find repo model (longest-prefix match)
            if let Some(repo_model) = state
                .storage
                .git_db_storage()
                .find_git_repo_like_path(path)
                .await
                .map_err(|e| ApiError::from(anyhow!("Database error: {}", e)))?
            {
                let git = state.storage.git_db_storage();
                // try default branch ref
                if let Ok(Some(r)) = git.get_default_ref(repo_model.id).await {
                    return Ok(r.ref_git_id);
                }
                // fallback: any import ref for repo
                if let Ok(refs) = git.get_ref(repo_model.id).await
                    && let Some(r) = refs.into_iter().next()
                {
                    return Ok(r.ref_git_id);
                }
                return Ok("HEAD".to_string());
            }
            // If db lookup did not find a repo despite prefix, fall through to mono logic
        } else {
            // path is outside import_dir → mono
            let mono = state.storage.mono_storage();
            let resolved_path = path_context.unwrap_or("/");
            if let Ok(Some(r)) = mono.get_main_ref(resolved_path).await {
                return Ok(r.ref_commit_hash);
            }
            if let Ok(Some(root_ref)) = mono.get_main_ref("/").await {
                return Ok(root_ref.ref_commit_hash);
            }
            return Ok("HEAD".to_string());
        }
    }

    // Default fallback: try mono root ref
    let mono = state.storage.mono_storage();
    if let Ok(Some(root_ref)) = mono.get_main_ref("/").await {
        return Ok(root_ref.ref_commit_hash);
    }
    Ok("HEAD".to_string())
}

// Validate tag name against a conservative subset of Git ref rules.
fn validate_tag_name(name: &str) -> Result<(), ApiError> {
    // Basic checks that don't require iterating characters
    if name.is_empty() {
        return Err(ApiError::bad_request(anyhow!("Tag name must not be empty")));
    }

    if name.len() > 255 {
        return Err(ApiError::bad_request(anyhow!("Tag name is too long")));
    }

    if name.contains("..") || name.contains("@{") {
        return Err(ApiError::bad_request(anyhow!(
            "Tag name contains reserved sequence '..' or '@{{'"
        )));
    }

    if name.contains("//") {
        return Err(ApiError::bad_request(anyhow!(
            "Tag name must not contain '//'"
        )));
    }

    if name.ends_with(".lock") {
        return Err(ApiError::bad_request(anyhow!(
            "Tag name must not end with '.lock'"
        )));
    }

    // Single-pass character validation: forbidden chars, NUL, control chars
    let forbidden = [' ', '~', '^', ':', '?', '*', '[', '\\'];
    for c in name.chars() {
        if forbidden.contains(&c) {
            return Err(ApiError::bad_request(anyhow!(format!(
                "Tag name '{}' contains forbidden character '{}'",
                name, c
            ))));
        }
        if c == '\0' || c.is_control() {
            return Err(ApiError::bad_request(anyhow!(
                "Tag name contains invalid control characters"
            )));
        }
    }

    Ok(())
}

/// Create Tag
///
/// plan-20260917 LB-04 (ADR-LB-05 item 5) & BRH-14: authorizes through
/// [`write_requester`] before the name is validated or storage is touched
/// (`git.push_auth` with `path_context` default `/` on trunk / storage-only;
/// authenticated `MaybeWriteActor` required on review). The handler answers
/// **200** (the utoipa annotation used to claim 201).
#[utoipa::path(
    post,
    path = "/tags",
    request_body(
        content = CreateTagRequest,
        content_type = "application/json"
    ),
    responses(
        (status = 200, body = CommonResult<TagResponse>, content_type = "application/json")
    ),
    tag = TAG_MANAGE
)]
async fn create_tag(
    State(state): State<MonoApiServiceState>,
    headers: HeaderMap,
    MaybeWriteActor(actor): MaybeWriteActor,
    scope: Option<Extension<RequestScope>>,
    Json(req): Json<CreateTagRequest>,
) -> Result<Json<CommonResult<TagResponse>>, ApiError> {
    let auth_path = normalize_tag_selector_path(req.path_context.as_deref());
    let requester = write_requester(&state, &headers, actor.as_ref(), auth_path)?;
    authorize_review_tag_push(
        &state,
        requester.as_deref(),
        auth_path,
        scope.map(|Extension(inner)| inner),
    )?;
    // We ignore query path_context for tag creation; use request target commit directly.
    validate_tag_name(&req.name)?;
    // Resolve target commit: if caller provided a target, use it; otherwise resolve using optional path_context.
    let resolved_target = if let Some(t) = req.target.as_deref() {
        if t != "HEAD" && !t.is_empty() {
            t.to_string()
        } else {
            // fallback: resolve using provided path_context if any
            resolve_target_commit_id(&state, req.path_context.as_deref(), None).await?
        }
    } else {
        resolve_target_commit_id(&state, req.path_context.as_deref(), None).await?
    };

    // dispatch to repo-specific handler via ApiHandler using path_context if provided
    let repo_path_ref = req.path_context.as_deref().unwrap_or("/");
    let api = state
        .api_handler(std::path::Path::new(repo_path_ref))
        .await
        .map_err(|e| map_ceres_error(e, "Failed to resolve api handler"))?;

    let tag_info = api
        .create_tag(
            Some(repo_path_ref.to_string()),
            req.name.clone(),
            Some(resolved_target),
            req.tagger_name.clone(),
            req.tagger_email.clone(),
            req.message.clone(),
        )
        .await
        .map_err(|e| map_ceres_error(e, "Failed to create tag"))?;

    let response = TagResponse {
        name: tag_info.name,
        tag_id: tag_info.tag_id,
        object_id: tag_info.object_id,
        object_type: tag_info.object_type,
        tagger: tag_info.tagger,
        message: tag_info.message,
        created_at: tag_info.created_at,
    };
    Ok(Json(CommonResult::success(Some(response))))
}

/// List tags (plan-20260918 ADR-FT-02): GET-only; POST is not registered (405).
#[utoipa::path(
    get,
    path = "/tags/list",
    params(TagListQuery),
    responses(
        (status = 200, body = CommonResult<TagListResponse>, content_type = "application/json")
    ),
    tag = TAG_MANAGE
)]
async fn list_tags(
    State(state): State<MonoApiServiceState>,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
    Query(query): Query<TagListQuery>,
) -> Result<Json<CommonResult<TagListResponse>>, ApiError> {
    if query.per_page == 0 {
        return Err(ApiError::bad_request(anyhow!(
            "[code:400] per_page must be >= 1"
        )));
    }
    let pagination = Pagination {
        page: query.page,
        per_page: query.per_page,
    };
    let repo_path_ref = normalize_tag_selector_path(Some(&query.path));
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        repo_path_ref,
    )?;
    let api = state
        .api_handler(std::path::Path::new(repo_path_ref))
        .await
        .map_err(|e| map_ceres_error(e, "Failed to resolve api handler"))?;
    let (tags, total) = api
        .list_tags(Some(repo_path_ref.to_string()), pagination)
        .await
        .map_err(|e| map_ceres_error(e, "Failed to list tags"))?;
    let tag_responses: Vec<TagResponse> = tags
        .into_iter()
        .map(|t| TagResponse {
            name: t.name,
            tag_id: t.tag_id,
            object_id: t.object_id,
            object_type: t.object_type,
            tagger: t.tagger,
            message: t.message,
            created_at: t.created_at,
        })
        .collect();

    let response = TagListResponse {
        total,
        items: tag_responses,
    };
    Ok(Json(CommonResult::success(Some(response))))
}

/// Get Tag by name
#[utoipa::path(
    get,
    path = "/tags/{name}",
    params(TagPathQuery),
    responses(
        (status = 200, body = CommonResult<TagResponse>, content_type = "application/json"),
        (status = 404, body = CommonResult<String>, content_type = "application/json")
    ),
    tag = TAG_MANAGE
)]
async fn get_tag(
    State(state): State<MonoApiServiceState>,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
    Path(name): Path<String>,
    Query(query): Query<TagPathQuery>,
) -> Result<Json<CommonResult<TagResponse>>, ApiError> {
    let repo_path = normalize_tag_selector_path(query.path.as_deref()).to_string();
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        &repo_path,
    )?;
    let api = state
        .api_handler(std::path::Path::new(&repo_path))
        .await
        .map_err(|e| map_ceres_error(e, "Failed to resolve api handler"))?;

    match api
        .get_tag(Some(repo_path.clone()), name.clone())
        .await
        .map_err(|e| map_ceres_error(e, "Failed to get tag"))?
    {
        Some(t) => {
            let response = TagResponse {
                name: t.name,
                tag_id: t.tag_id,
                object_id: t.object_id,
                object_type: t.object_type,
                tagger: t.tagger,
                message: t.message,
                created_at: t.created_at,
            };
            Ok(Json(CommonResult::success(Some(response))))
        }
        None => Err(ApiError::not_found(anyhow!(format!(
            "Tag '{}' not found",
            name
        )))),
    }
}

/// Delete Tag
///
/// plan-20260918 ADR-FT-03: delete authorization path is the `path` selector
/// (omit / blank = `/`). Checked before any storage access.
#[utoipa::path(
    delete,
    path = "/tags/{name}",
    params(TagPathQuery),
    responses(
        (status = 200, body = CommonResult<DeleteTagResponse>, content_type = "application/json"),
        (status = 404, body = CommonResult<String>, content_type = "application/json")
    ),
    tag = TAG_MANAGE
)]
async fn delete_tag(
    State(state): State<MonoApiServiceState>,
    headers: HeaderMap,
    MaybeWriteActor(actor): MaybeWriteActor,
    scope: Option<Extension<RequestScope>>,
    Path(name): Path<String>,
    Query(query): Query<TagPathQuery>,
) -> Result<Json<CommonResult<DeleteTagResponse>>, ApiError> {
    let repo_path = normalize_tag_selector_path(query.path.as_deref()).to_string();
    let requester = write_requester(&state, &headers, actor.as_ref(), &repo_path)?;
    authorize_review_tag_push(
        &state,
        requester.as_deref(),
        &repo_path,
        scope.map(|Extension(inner)| inner),
    )?;
    let api = state
        .api_handler(std::path::Path::new(&repo_path))
        .await
        .map_err(|e| map_ceres_error(e, "Failed to resolve api handler"))?;
    api.delete_tag(Some(repo_path.clone()), name.clone())
        .await
        .map_err(|e| map_ceres_error(e, "Failed to delete tag"))?;

    let response = DeleteTagResponse {
        deleted_tag: name.clone(),
        message: format!("Tag '{}' successfully deleted", name),
    };
    Ok(Json(CommonResult::success(Some(response))))
}

#[cfg(test)]
fn openapi_of(router: OpenApiRouter<MonoApiServiceState>) -> utoipa::openapi::OpenApi {
    router.split_for_parts().1
}

/// LB-04 AC-1/AC-2: the four tag routes are mounted on the storage-only /
/// trunk surface (Review already had them).
#[cfg(test)]
#[test]
fn tag_routes_registered_on_storage_only_routers() {
    let api = openapi_of(crate::api::api_router::storage_only_routers_with(false));
    let paths: Vec<String> = api.paths.paths.keys().cloned().collect();
    for needle in ["/tags", "/tags/list", "/tags/{name}"] {
        assert!(
            paths.iter().any(|p| p.ends_with(needle)),
            "{needle} missing from storage-only routers: {paths:?}"
        );
    }
    let item = api.paths.paths.get("/tags/{name}").expect("/tags/{name}");
    assert!(
        item.get.is_some() && item.delete.is_some(),
        "get + delete on /tags/{{name}}"
    );
    let list = api.paths.paths.get("/tags/list").expect("/tags/list");
    assert!(list.get.is_some(), "list is GET");
    assert!(list.post.is_none(), "list is not POST");
}

/// LB-04 AC-6: the create-tag OpenAPI response is the handler's real status,
/// 200 — the former 201 annotation must not survive alongside it.
#[cfg(test)]
#[test]
fn tag_create_openapi_status_is_200() {
    let api = openapi_of(routers());
    let post = api
        .paths
        .paths
        .get("/tags")
        .and_then(|item| item.post.as_ref())
        .expect("POST /tags");
    let codes: Vec<&String> = post.responses.responses.keys().collect();
    assert!(codes.iter().any(|c| c.as_str() == "200"), "{codes:?}");
    assert!(codes.iter().all(|c| c.as_str() != "201"), "{codes:?}");
}

/// LB-04 AC-3: both tag writes authorize through `write_requester`
/// before any storage access — a missing credential is 401; a token scoped
/// to `/project` is 403 for delete (authorization path `/`) and for a create
/// whose `path_context` is omitted or `/`, while `path_context = "/project"`
/// passes the gate.
#[cfg(test)]
#[tokio::test]
async fn tag_writes_call_write_requester() {
    use std::sync::Arc;

    use axum::{
        http::{HeaderValue, StatusCode, header::AUTHORIZATION},
        response::IntoResponse,
    };

    use crate::{
        api::oauth::api_store::{BrowserSessionStore, CountingSessionStore},
        ceres::api_service::cache::GitObjectCache,
        config::{PushAuth, PushPolicy, PushTokenConfig},
        contract::policy::entitystore::SharedEntityStore,
    };

    fn body(path_context: Option<&str>) -> Json<CreateTagRequest> {
        Json(CreateTagRequest {
            name: "lb04-v1".to_owned(),
            target: None,
            path_context: path_context.map(str::to_owned),
            tagger_name: None,
            tagger_email: None,
            message: None,
        })
    }

    let temp = tempfile::tempdir().expect("temp dir");
    let mut config = crate::config::testing::isolated_config(temp.path().join("config"));
    config.monorepo.push_policy = PushPolicy::Trunk;
    config.git.push_auth = Some(PushAuth::Token);
    config.git.push_tokens = vec![PushTokenConfig {
        name: "lb04-ci".to_owned(),
        token: "secret-ok".to_owned(),
        paths: Some(vec!["/project".to_owned()]),
    }];
    let storage = crate::jupiter::tests::test_storage_with_config(temp.path(), config).await;
    let state = MonoApiServiceState {
        session_store: BrowserSessionStore::Counting(CountingSessionStore::new(vec![Ok(None)])),
        git_object_cache: Arc::new(GitObjectCache {
            connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                ::redis::Client::open("redis://127.0.0.1:6379").expect("open redis client"),
                ::redis::aio::ConnectionManagerConfig::new(),
            )
            .expect("lazy connection manager"),
            prefix: "lb04-test".to_string(),
        }),
        listen_addr: "http://127.0.0.1:0".to_string(),
        entity_store: Arc::new(SharedEntityStore::new()),
        storage,
    };

    let Err(err) = create_tag(
        State(state.clone()),
        HeaderMap::new(),
        MaybeWriteActor(None),
        None,
        body(None),
    )
    .await
    else {
        panic!("create without credential must be rejected");
    };
    assert_eq!(err.into_response().status(), StatusCode::UNAUTHORIZED);
    let Err(err) = delete_tag(
        State(state.clone()),
        HeaderMap::new(),
        MaybeWriteActor(None),
        None,
        Path("lb04-v1".to_owned()),
        Query(TagPathQuery::default()),
    )
    .await
    else {
        panic!("delete without credential must be rejected");
    };
    assert_eq!(err.into_response().status(), StatusCode::UNAUTHORIZED);

    let mut headers = HeaderMap::new();
    headers.insert(AUTHORIZATION, HeaderValue::from_static("Bearer secret-ok"));
    for path_context in [None, Some("/")] {
        let Err(err) = create_tag(
            State(state.clone()),
            headers.clone(),
            MaybeWriteActor(None),
            None,
            body(path_context),
        )
        .await
        else {
            panic!(
                "create with a /project-scoped token and path_context {path_context:?} must be 403"
            );
        };
        let response = err.into_response();
        assert_eq!(response.status(), StatusCode::FORBIDDEN, "{path_context:?}");
    }
    let Err(err) = delete_tag(
        State(state.clone()),
        headers.clone(),
        MaybeWriteActor(None),
        None,
        Path("lb04-v1".to_owned()),
        Query(TagPathQuery::default()),
    )
    .await
    else {
        panic!("delete with a /project-scoped token must be 403");
    };
    assert_eq!(err.into_response().status(), StatusCode::FORBIDDEN);

    // `path_context = "/project"` is covered: the gate passes and the handler
    // proceeds to storage (no `/project` tip in this bare store, hence not 401/403).
    match create_tag(
        State(state),
        headers,
        MaybeWriteActor(None),
        None,
        body(Some("/project")),
    )
    .await
    {
        Ok(_) => {}
        Err(err) => {
            let status = err.into_response().status();
            assert!(
                status != StatusCode::UNAUTHORIZED && status != StatusCode::FORBIDDEN,
                "covered path_context must pass the auth gate, got {status}"
            );
        }
    }
}

#[cfg(test)]
mod cedar_tests {
    use std::sync::Arc;

    use axum::http::{HeaderValue, StatusCode, header::AUTHORIZATION};
    use sea_orm::{ConnectionTrait, Statement};

    use super::*;
    use crate::{
        api::oauth::{
            api_store::{BrowserSessionStore, CountingSessionStore},
            model::LoginUser,
        },
        ceres::api_service::cache::GitObjectCache,
        config::{PushAuth, PushPolicy, PushTokenConfig},
        contract::policy::entitystore::SharedEntityStore,
        jupiter::storage::base_storage::StorageConnector,
    };

    fn tag_cedar_acl_json() -> String {
        serde_json::json!({
            "users": {
                "User::\"root-maint\"": { "euid": "User::\"root-maint\"", "parents": ["UserGroup::\"root-maintainers\""] },
                "User::\"proj-a-maint\"": { "euid": "User::\"proj-a-maint\"", "parents": ["UserGroup::\"proj-a-maintainers\""] },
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
                "Repository::\"/project/a\"": {
                    "euid": "Repository::\"/project/a\"",
                    "is_private": true,
                    "admins": "UserGroup::\"proj-a-admins\"",
                    "maintainers": "UserGroup::\"proj-a-maintainers\"",
                    "readers": "UserGroup::\"proj-a-readers\"",
                    "parents": []
                }
            },
            "user_groups": {
                "UserGroup::\"root-admins\"": { "euid": "UserGroup::\"root-admins\"", "parents": ["UserGroup::\"root-maintainers\""] },
                "UserGroup::\"root-maintainers\"": { "euid": "UserGroup::\"root-maintainers\"", "parents": ["UserGroup::\"root-readers\""] },
                "UserGroup::\"root-readers\"": { "euid": "UserGroup::\"root-readers\"", "parents": [] },
                "UserGroup::\"proj-a-admins\"": { "euid": "UserGroup::\"proj-a-admins\"", "parents": ["UserGroup::\"proj-a-maintainers\""] },
                "UserGroup::\"proj-a-maintainers\"": { "euid": "UserGroup::\"proj-a-maintainers\"", "parents": ["UserGroup::\"proj-a-readers\""] },
                "UserGroup::\"proj-a-readers\"": { "euid": "UserGroup::\"proj-a-readers\"", "parents": [] }
            },
            "changelists": {},
            "issues": {}
        })
        .to_string()
    }

    fn user(username: &str) -> LoginUser {
        LoginUser {
            username: username.to_owned(),
            ..Default::default()
        }
    }

    async fn review_tag_state(
        temp: &StdPath,
        enforcement: &str,
        init_repo: bool,
    ) -> MonoApiServiceState {
        let mut config = crate::config::testing::isolated_config(temp.join("config"));
        config.monorepo.push_policy = PushPolicy::Review;
        config.cedar.enforcement = enforcement.to_owned();
        let mut storage = crate::jupiter::tests::test_storage_with_config(temp, config).await;
        if init_repo {
            let git_service = crate::jupiter::service::git_service::GitService {
                obj_storage: crate::jupiter::storage::object_storage::mock_object_storage(),
            };
            storage.git_service = git_service.clone();
            storage.mono_service = crate::jupiter::service::mono_service::MonoService {
                mono_storage: storage.mono_storage(),
                git_service,
            };
            storage
                .mono_service
                .init_monorepo(&storage.config().monorepo)
                .await
                .expect("init_monorepo");
        }
        let entity_store = Arc::new(SharedEntityStore::new());
        entity_store
            .ensure(&tag_cedar_acl_json())
            .expect("ensure tag ACL snapshot");
        let redis_url =
            std::env::var("MEGA_REDIS__URL").unwrap_or_else(|_| "redis://127.0.0.1:16379".into());
        MonoApiServiceState {
            session_store: BrowserSessionStore::Counting(CountingSessionStore::new(vec![Ok(None)])),
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new(
                    ::redis::Client::open(redis_url).expect("open redis client"),
                )
                .await
                .expect("redis connection"),
                prefix: String::new(),
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store,
            storage,
        }
    }

    fn tag_req(name: &str, path_context: Option<&str>) -> CreateTagRequest {
        CreateTagRequest {
            name: name.to_owned(),
            target: None,
            path_context: path_context.map(str::to_owned),
            tagger_name: Some("Tester".to_owned()),
            tagger_email: Some("tester@example.com".to_owned()),
            message: Some("tag message".to_owned()),
        }
    }

    async fn count_mega_tags(state: &MonoApiServiceState) -> i64 {
        let stg = state.storage.cl_storage();
        stg.get_connection()
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_tag".to_owned(),
            ))
            .await
            .expect("query mega_tag count")
            .expect("count row")
            .try_get_by_index(0)
            .expect("i64 count")
    }

    async fn capture_tag_warn_logs_async<F, Fut, T>(f: F) -> (T, Vec<String>)
    where
        F: FnOnce() -> Fut,
        Fut: std::future::Future<Output = T>,
    {
        use std::sync::Mutex;

        use tracing::field::{Field, Visit};
        use tracing_subscriber::{Layer, layer::Context as LayerContext, prelude::*};

        struct WarnCollector(Arc<Mutex<Vec<String>>>);
        struct MsgVisitor(String);
        impl Visit for MsgVisitor {
            fn record_debug(&mut self, field: &Field, value: &dyn std::fmt::Debug) {
                if !self.0.is_empty() {
                    self.0.push(' ');
                }
                self.0.push_str(&format!("{}={:?}", field.name(), value));
            }
            fn record_str(&mut self, field: &Field, value: &str) {
                if !self.0.is_empty() {
                    self.0.push(' ');
                }
                self.0.push_str(&format!("{}={}", field.name(), value));
            }
        }
        impl<S: tracing::Subscriber> Layer<S> for WarnCollector {
            fn on_event(&self, event: &tracing::Event<'_>, _ctx: LayerContext<'_, S>) {
                if *event.metadata().level() == tracing::Level::WARN {
                    let mut v = MsgVisitor(String::new());
                    event.record(&mut v);
                    self.0.lock().expect("lock logs").push(v.0);
                }
            }
        }

        let buf = Arc::new(Mutex::new(Vec::new()));
        let subscriber = tracing_subscriber::registry().with(WarnCollector(Arc::clone(&buf)));
        let _guard = tracing::subscriber::set_default(subscriber);
        tracing::callsite::rebuild_interest_cache();
        let out = f().await;
        drop(_guard);
        let logs = buf.lock().expect("lock logs").clone();
        (out, logs)
    }

    #[tokio::test]
    async fn post_tag_enforce_denies_reader_403() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "enforce", false).await;
        let err = create_tag(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("root-reader"))),
            None,
            Json(tag_req("v-denied", Some("/project/a"))),
        )
        .await
        .expect_err("reader must get 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn post_tag_enforce_403_zero_db_insert() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "enforce", true).await;
        let before = count_mega_tags(&state).await;

        let err = create_tag(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("root-reader"))),
            None,
            Json(tag_req("v-zero-insert", Some("/"))),
        )
        .await
        .expect_err("reader must get 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        let after = count_mega_tags(&state).await;
        assert_eq!(after, before, "403 must not insert into mega_tag");
    }

    #[tokio::test]
    async fn post_tag_enforce_allows_maintainer() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "enforce", true).await;

        // Direct root ancestor maintainer on /
        let root_res = create_tag(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("root-maint"))),
            None,
            Json(tag_req("v-root-maint", Some("/"))),
        )
        .await;
        assert!(
            root_res.is_ok(),
            "root maintainer must succeed: {root_res:?}"
        );

        // Subpath maintainer on /project/a
        let sub_res = create_tag(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("proj-a-maint"))),
            None,
            Json(tag_req("v-proj-a-maint", Some("/project/a"))),
        )
        .await;
        assert!(
            sub_res.is_ok(),
            "subpath maintainer on /project/a must succeed: {sub_res:?}"
        );

        // Root ancestor maintainer also allowed on /project/a (additive ancestor union)
        let anc_res = create_tag(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("root-maint"))),
            None,
            Json(tag_req("v-root-on-subpath", Some("/project/a"))),
        )
        .await;
        assert!(
            anc_res.is_ok(),
            "root ancestor maintainer on /project/a must succeed: {anc_res:?}"
        );
    }

    #[tokio::test]
    async fn post_tag_off_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "off", true).await;
        let res = create_tag(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("root-reader"))),
            None,
            Json(tag_req("v-off-ok", Some("/"))),
        )
        .await;
        assert!(res.is_ok(), "off mode must allow reader: {res:?}");
    }

    #[tokio::test]
    async fn post_tag_shadow_reader_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "shadow", true).await;
        let _ = authorize_review_tag_push(&state, Some("root-reader"), "/", None);

        let (res, logs) = capture_tag_warn_logs_async(|| {
            create_tag(
                State(state),
                HeaderMap::new(),
                MaybeWriteActor(Some(user("root-reader"))),
                None,
                Json(tag_req("v-shadow-ok", Some("/"))),
            )
        })
        .await;
        assert!(
            res.is_ok(),
            "shadow mode must allow reader through create_tag: {res:?}"
        );
        assert!(
            logs.iter()
                .any(|l| l.contains("authz_would_deny") && l.contains("root-reader")),
            "expected authz_would_deny log from create_tag under shadow, got: {logs:?}"
        );
    }

    #[tokio::test]
    async fn post_tag_empty_path_falls_back_to_root() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "enforce", true).await;

        // proj-a-maint is maintainer ONLY on /project/a, NOT root "/":
        // None and Some("") both fall back to "/" -> 403!
        for ctx in [None, Some(""), Some("   ")] {
            let err = create_tag(
                State(state.clone()),
                HeaderMap::new(),
                MaybeWriteActor(Some(user("proj-a-maint"))),
                None,
                Json(tag_req("v-empty-denied", ctx)),
            )
            .await
            .expect_err("subpath-only maintainer must be denied when path_context falls back to /");
            assert_eq!(err.status(), StatusCode::FORBIDDEN, "{ctx:?}");
        }

        // root-maint succeeds when path_context is Some("")
        let ok_res = create_tag(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("root-maint"))),
            None,
            Json(tag_req("v-empty-root-ok", Some(""))),
        )
        .await;
        assert!(
            ok_res.is_ok(),
            "root-maint must succeed on empty path_context fallback to /: {ok_res:?}"
        );
    }

    #[tokio::test]
    async fn post_tag_unauth_401() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "enforce", false).await;
        let err = create_tag(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            Json(tag_req("v-unauth", Some("/"))),
        )
        .await
        .expect_err("anonymous must get 401 before Cedar");
        assert_eq!(err.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn post_tag_trunk_regression() {
        let temp = tempfile::tempdir().expect("temp dir");
        let mut config = crate::config::testing::isolated_config(temp.path().join("config"));
        config.monorepo.push_policy = PushPolicy::Trunk;
        config.cedar.enforcement = "enforce".to_owned();
        config.git.push_auth = Some(PushAuth::Token);
        config.git.push_tokens = vec![PushTokenConfig {
            name: "cps11-trunk-ci".to_owned(),
            token: "trunk-tag-secret".to_owned(),
            paths: Some(vec!["/project".to_owned()]),
        }];
        let mut storage =
            crate::jupiter::tests::test_storage_with_config(temp.path(), config).await;
        let git_service = crate::jupiter::service::git_service::GitService {
            obj_storage: crate::jupiter::storage::object_storage::mock_object_storage(),
        };
        storage.git_service = git_service.clone();
        storage.mono_service = crate::jupiter::service::mono_service::MonoService {
            mono_storage: storage.mono_storage(),
            git_service,
        };
        storage
            .mono_service
            .init_monorepo(&storage.config().monorepo)
            .await
            .expect("init_monorepo");
        let redis_url =
            std::env::var("MEGA_REDIS__URL").unwrap_or_else(|_| "redis://127.0.0.1:16379".into());
        let state = MonoApiServiceState {
            session_store: BrowserSessionStore::Counting(CountingSessionStore::new(vec![Ok(None)])),
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new(
                    ::redis::Client::open(redis_url).expect("open redis client"),
                )
                .await
                .expect("redis connection"),
                prefix: String::new(),
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            // Empty entity store proves trunk bypasses Cedar even with enforcement="enforce"
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        };

        let mut headers = HeaderMap::new();
        headers.insert(
            AUTHORIZATION,
            HeaderValue::from_static("Bearer trunk-tag-secret"),
        );
        let res = create_tag(
            State(state),
            headers,
            MaybeWriteActor(None),
            None,
            Json(tag_req("v-trunk-ok", Some("/project"))),
        )
        .await;
        assert!(res.is_ok(), "trunk POST /tags must succeed: {res:?}");
    }

    async fn seed_tag(state: &MonoApiServiceState, name: &str, path_context: Option<&str>) {
        let _ = create_tag(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("root-maint"))),
            None,
            Json(tag_req(name, path_context)),
        )
        .await
        .expect("seed tag");
    }

    #[tokio::test]
    async fn delete_tag_enforce_denies_reader_403() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "enforce", false).await;
        let err = delete_tag(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("root-reader"))),
            None,
            Path("v-del-denied".to_owned()),
            Query(TagPathQuery {
                path: Some("/project/a".to_owned()),
            }),
        )
        .await
        .expect_err("reader must get 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn delete_tag_enforce_403_zero_db_delete() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "enforce", true).await;
        seed_tag(&state, "v-keep", Some("/")).await;
        let before = count_mega_tags(&state).await;
        assert!(before >= 1, "seeded tag must exist");

        let err = delete_tag(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("root-reader"))),
            None,
            Path("v-keep".to_owned()),
            Query(TagPathQuery {
                path: Some("/".to_owned()),
            }),
        )
        .await
        .expect_err("reader must get 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        let after = count_mega_tags(&state).await;
        assert_eq!(after, before, "403 must not delete from mega_tag");
    }

    #[tokio::test]
    async fn delete_tag_enforce_allows_maintainer() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "enforce", true).await;
        seed_tag(&state, "v-sub-del", Some("/project/a")).await;
        seed_tag(&state, "v-root-del", Some("/project/a")).await;

        let sub_res = delete_tag(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("proj-a-maint"))),
            None,
            Path("v-sub-del".to_owned()),
            Query(TagPathQuery {
                path: Some("/project/a".to_owned()),
            }),
        )
        .await;
        assert!(
            sub_res.is_ok(),
            "subpath maintainer must be allowed: {sub_res:?}"
        );

        let root_res = delete_tag(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("root-maint"))),
            None,
            Path("v-root-del".to_owned()),
            Query(TagPathQuery {
                path: Some("/project/a".to_owned()),
            }),
        )
        .await;
        assert!(
            root_res.is_ok(),
            "root ancestor maintainer must be allowed: {root_res:?}"
        );
    }

    #[tokio::test]
    async fn delete_tag_off_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "off", true).await;
        seed_tag(&state, "v-off-del", Some("/")).await;
        let res = delete_tag(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("root-reader"))),
            None,
            Path("v-off-del".to_owned()),
            Query(TagPathQuery {
                path: Some("/".to_owned()),
            }),
        )
        .await;
        assert!(res.is_ok(), "off mode must allow reader: {res:?}");
    }

    #[tokio::test]
    async fn delete_tag_shadow_reader_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "shadow", true).await;
        seed_tag(&state, "v-shadow-del", Some("/")).await;
        let _ = authorize_review_tag_push(&state, Some("root-reader"), "/", None);

        let (res, logs) = capture_tag_warn_logs_async(|| {
            delete_tag(
                State(state),
                HeaderMap::new(),
                MaybeWriteActor(Some(user("root-reader"))),
                None,
                Path("v-shadow-del".to_owned()),
                Query(TagPathQuery {
                    path: Some("/".to_owned()),
                }),
            )
        })
        .await;
        assert!(
            res.is_ok(),
            "shadow mode must allow reader through delete_tag: {res:?}"
        );
        assert!(
            logs.iter()
                .any(|l| l.contains("authz_would_deny") && l.contains("root-reader")),
            "expected authz_would_deny log from delete_tag under shadow, got: {logs:?}"
        );
    }

    #[tokio::test]
    async fn delete_tag_query_path_selector() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "enforce", true).await;
        seed_tag(&state, "v-sel-a", Some("/project/a")).await;

        // Omitted / empty query.path falls back to "/" -> denied for proj-a-maint
        for path in [None, Some(""), Some("   "), Some("/project/b")] {
            let err = delete_tag(
                State(state.clone()),
                HeaderMap::new(),
                MaybeWriteActor(Some(user("proj-a-maint"))),
                None,
                Path("v-sel-a".to_owned()),
                Query(TagPathQuery {
                    path: path.map(str::to_owned),
                }),
            )
            .await
            .expect_err("non-/project/a selector must deny proj-a-maint");
            assert_eq!(err.status(), StatusCode::FORBIDDEN, "{path:?}");
        }

        // Exact ?path=/project/a -> allowed for proj-a-maint
        let ok_res = delete_tag(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(user("proj-a-maint"))),
            None,
            Path("v-sel-a".to_owned()),
            Query(TagPathQuery {
                path: Some("/project/a".to_owned()),
            }),
        )
        .await;
        assert!(
            ok_res.is_ok(),
            "matching ?path=/project/a must allow proj-a-maint: {ok_res:?}"
        );
    }

    #[tokio::test]
    async fn delete_tag_unauth_401() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_tag_state(temp.path(), "enforce", false).await;
        let err = delete_tag(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            Path("v-unauth-del".to_owned()),
            Query(TagPathQuery::default()),
        )
        .await
        .expect_err("anonymous must get 401 before Cedar");
        assert_eq!(err.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn delete_tag_trunk_regression() {
        let temp = tempfile::tempdir().expect("temp dir");
        let mut config = crate::config::testing::isolated_config(temp.path().join("config"));
        config.monorepo.push_policy = PushPolicy::Trunk;
        config.cedar.enforcement = "enforce".to_owned();
        config.git.push_auth = Some(PushAuth::Token);
        config.git.push_tokens = vec![PushTokenConfig {
            name: "cps22-trunk-ci".to_owned(),
            token: "trunk-del-secret".to_owned(),
            paths: Some(vec!["/project".to_owned()]),
        }];
        let mut storage =
            crate::jupiter::tests::test_storage_with_config(temp.path(), config).await;
        let git_service = crate::jupiter::service::git_service::GitService {
            obj_storage: crate::jupiter::storage::object_storage::mock_object_storage(),
        };
        storage.git_service = git_service.clone();
        storage.mono_service = crate::jupiter::service::mono_service::MonoService {
            mono_storage: storage.mono_storage(),
            git_service,
        };
        storage
            .mono_service
            .init_monorepo(&storage.config().monorepo)
            .await
            .expect("init_monorepo");
        let redis_url =
            std::env::var("MEGA_REDIS__URL").unwrap_or_else(|_| "redis://127.0.0.1:16379".into());
        let state = MonoApiServiceState {
            session_store: BrowserSessionStore::Counting(CountingSessionStore::new(vec![Ok(None)])),
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new(
                    ::redis::Client::open(redis_url).expect("open redis client"),
                )
                .await
                .expect("redis connection"),
                prefix: String::new(),
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        };

        let mut headers = HeaderMap::new();
        headers.insert(
            AUTHORIZATION,
            HeaderValue::from_static("Bearer trunk-del-secret"),
        );
        let _ = create_tag(
            State(state.clone()),
            headers.clone(),
            MaybeWriteActor(None),
            None,
            Json(tag_req("v-trunk-del", Some("/project"))),
        )
        .await
        .expect("seed trunk tag");

        let res = delete_tag(
            State(state),
            headers,
            MaybeWriteActor(None),
            None,
            Path("v-trunk-del".to_owned()),
            Query(TagPathQuery {
                path: Some("/project".to_owned()),
            }),
        )
        .await;
        assert!(res.is_ok(), "trunk DELETE /tags must succeed: {res:?}");
    }
}
