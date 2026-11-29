use std::{collections::HashMap, path::PathBuf};

use anyhow::Result;
use axum::{
    Json,
    extract::{Query, State},
    http::{HeaderMap, StatusCode},
};
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{
        MonoApiServiceState,
        api_doc::CODE_PREVIEW,
        api_write_auth::authorize_trunk_api_write,
        oauth::{MaybeWriteActor, model::LoginUser},
    },
    callisto::sea_orm_active_enums::MergeStatusEnum,
    ceres::{
        api_service::mono_api_service::{MonoServiceLogic, run_path_provision},
        code_edit::utils::resolve_build_repo_root,
        model::{
            blame::{BlameQuery, BlameRequest, BlameResult},
            change_list::DiffItemSchema,
            git::{
                BlobContentQuery, CodePreviewQuery, CreateEntryInfo, CreateEntryResult,
                DeleteEntryInfo, DeleteEntryResult, DiffPreviewPayload, EditCLMode,
                EditFilePayload, EditFileResult, FileTreeItem, MoveEntryInfo, MoveEntryResult,
                PathProvisionRequest, PathProvisionResult, TreeCommitItem, TreeHashItem,
                TreeResponse,
            },
        },
        pack::path_policy::strict_creation_path_input,
    },
    common::errors::ApiError,
    config::PushPolicy,
    contract::api::{common::CommonResult, git::commit::LatestCommitInfo},
};

async fn upsert_commit_binding(
    state: &MonoApiServiceState,
    commit_id: &str,
    author_username: Option<&str>,
) -> Result<(), ApiError> {
    let final_username = author_username.and_then(|u| {
        let t = u.trim();
        if t.is_empty() || t.eq_ignore_ascii_case("anonymous") {
            None
        } else {
            Some(t.to_string())
        }
    });
    state
        .storage
        .commit_binding_storage()
        .upsert_binding(commit_id, final_username.clone(), final_username.is_none())
        .await
        .map_err(|e| ApiError::from(anyhow::anyhow!("Failed to save commit binding: {}", e)))
}

pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    readonly_routers()
        .merge(write_routers())
        .routes(routes!(preview_diff))
}

/// POST create-entry / delete-entry / move-entry / edit/save used by review
/// and trunk product API writes.
pub fn write_routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new()
        .routes(routes!(create_entry))
        .routes(routes!(delete_entry))
        .routes(routes!(move_entry))
        .routes(routes!(save_edit))
}

/// Storage-only write routes that the review morphology does not mount
/// (plan-20260923 ADR-FU-05).
pub fn storage_only_write_routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new().routes(routes!(provision_path))
}

/// GET-only code preview used by the storage-only HTTP surface (TP-20).
pub fn readonly_routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new()
        .routes(routes!(get_latest_commit))
        .routes(routes!(get_tree_commit_info))
        .routes(routes!(get_file_blame))
        .routes(routes!(get_tree_content_hash))
        .routes(routes!(get_tree_dir_hash))
        .routes(routes!(path_can_be_cloned))
        .routes(routes!(get_tree_info))
        .routes(routes!(get_blob_string))
}

/// Get blob file as string
#[utoipa::path(
    get,
    params(
        BlobContentQuery
    ),
    path = "/blob",
    responses(
        (status = 200, body = CommonResult<String>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn get_blob_string(
    Query(query): Query<BlobContentQuery>,
    state: State<MonoApiServiceState>,
) -> Result<Json<CommonResult<String>>, ApiError> {
    let data = state
        .api_handler(query.path.as_ref())
        .await?
        .get_blob_as_string(query.path.into(), Some(query.refs.as_str()))
        .await?;
    Ok(Json(CommonResult::success(data)))
}

/// Create file or folder in web UI
#[utoipa::path(
    post,
    path = "/create-entry",
    request_body = CreateEntryInfo,
    responses(
        (status = 200, body = CommonResult<CreateEntryResult>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn create_entry(
    state: State<MonoApiServiceState>,
    headers: HeaderMap,
    MaybeWriteActor(actor): MaybeWriteActor,
    Json(mut json): Json<CreateEntryInfo>,
) -> Result<Json<CommonResult<CreateEntryResult>>, ApiError> {
    let requester = write_requester(&state, &headers, actor.as_ref(), &json.path)?;
    bind_review_author(&state, actor.as_ref(), &mut json.author_username);
    precheck_explicit_cl_reuse(&state, actor.as_ref(), &json.mode, None).await?;
    let handler = state.api_handler(json.path.as_ref()).await?;
    let result = handler
        .create_monorepo_entry(json.clone(), requester)
        .await?;

    upsert_commit_binding(&state, &result.commit_id, json.author_username.as_deref()).await?;
    Ok(Json(CommonResult::success(Some(result))))
}

/// Provision a monorepo path: create it and any missing parent directories in
/// one commit (`mkdir -p`), idempotently (plan-20260923 ADR-FU-05). The token
/// must cover the highest component the request creates (the target itself
/// when nothing is missing).
#[utoipa::path(
    post,
    path = "/path/provision",
    request_body = PathProvisionRequest,
    responses(
        (status = 200, body = CommonResult<PathProvisionResult>, content_type = "application/json"),
        (status = 400, description = "MONO_PATH_NOT_ALLOWED or MONO_PATH_INVALID", body = CommonResult<String>, content_type = "application/json"),
        (status = 401, description = "missing or invalid push token", body = CommonResult<String>, content_type = "application/json"),
        (status = 403, description = "token does not cover the highest new component", body = CommonResult<String>, content_type = "application/json"),
        (status = 409, description = "MONO_PATH_CONFLICT or MONO_PATH_UNINITIALIZED", body = CommonResult<String>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn provision_path(
    state: State<MonoApiServiceState>,
    headers: HeaderMap,
    Json(request): Json<PathProvisionRequest>,
) -> Result<Json<CommonResult<PathProvisionResult>>, ApiError> {
    let path = strict_creation_path_input(&request.path)?;
    let config = state.storage.config();
    let service = state.monorepo();
    let result = run_path_provision(&service, &path, |scope: &str| {
        authorize_trunk_api_write(&config.git, &headers, scope).map(Some)
    })
    .await?;
    Ok(Json(CommonResult::success(Some(result))))
}

/// Delete a directory (plan-20260917 LB-02): parent `path` + `name`, same
/// trunk auth and landing policy as create-entry.
#[utoipa::path(
    post,
    path = "/delete-entry",
    request_body = DeleteEntryInfo,
    responses(
        (status = 200, body = CommonResult<DeleteEntryResult>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn delete_entry(
    state: State<MonoApiServiceState>,
    headers: HeaderMap,
    MaybeWriteActor(actor): MaybeWriteActor,
    Json(mut json): Json<DeleteEntryInfo>,
) -> Result<Json<CommonResult<DeleteEntryResult>>, ApiError> {
    let requester = write_requester(&state, &headers, actor.as_ref(), &json.path)?;
    bind_review_author(&state, actor.as_ref(), &mut json.author_username);
    let handler = state.api_handler(json.path.as_ref()).await?;
    // Bare `?`: the service's `[code:4xx]` prefixes map through
    // `From<E> for ApiError`.
    let result = handler
        .delete_monorepo_entry(json.clone(), requester)
        .await?;

    upsert_commit_binding(&state, &result.commit_id, json.author_username.as_deref()).await?;
    Ok(Json(CommonResult::success(Some(result))))
}

/// Move or rename a directory (plan-20260917 LB-03): both parents must pass
/// the write gate before anything is read or written (ADR-LB-04 / BRH-06).
#[utoipa::path(
    post,
    path = "/move-entry",
    request_body = MoveEntryInfo,
    responses(
        (status = 200, body = CommonResult<MoveEntryResult>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn move_entry(
    state: State<MonoApiServiceState>,
    headers: HeaderMap,
    MaybeWriteActor(actor): MaybeWriteActor,
    Json(mut json): Json<MoveEntryInfo>,
) -> Result<Json<CommonResult<MoveEntryResult>>, ApiError> {
    let requester = write_requester(&state, &headers, actor.as_ref(), &json.from_path)?;
    // The destination parent needs the same authorization; any failure
    // rejects the whole request before the handler runs.
    write_requester(&state, &headers, actor.as_ref(), &json.to_path)?;
    bind_review_author(&state, actor.as_ref(), &mut json.author_username);
    let handler = state.api_handler(json.from_path.as_ref()).await?;
    let result = handler.move_monorepo_entry(json.clone(), requester).await?;

    upsert_commit_binding(&state, &result.commit_id, json.author_username.as_deref()).await?;
    Ok(Json(CommonResult::success(Some(result))))
}

/// Get latest commit by path
#[utoipa::path(
    get,
    path = "/latest-commit",
    params(
        CodePreviewQuery
    ),
    responses(
        (status = 200, body = LatestCommitInfo, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn get_latest_commit(
    Query(query): Query<CodePreviewQuery>,
    state: State<MonoApiServiceState>,
) -> Result<Json<LatestCommitInfo>, ApiError> {
    let query_path: std::path::PathBuf = query.path.into();

    // Pass refs as None if empty, ensuring consistent behavior for both tag and commit SHA
    let refs_opt = if query.refs.is_empty() {
        None
    } else {
        Some(query.refs.as_str())
    };

    tracing::debug!(
        "get_latest_commit with path: {:?}, refs: {:?}",
        query_path,
        refs_opt
    );

    // api_handler automatically determines whether to use monorepo or import handler
    let api_handler = state.api_handler(&query_path).await?;

    let res = api_handler.get_latest_commit(query_path, refs_opt).await?;

    Ok(Json(res))
}

/// Get tree brief info
#[utoipa::path(
    get,
    path = "/tree",
    params(
        CodePreviewQuery
    ),
    responses(
        (status = 200, body = CommonResult<TreeResponse>, content_type = "application/json"),
        (status = 404, description = "Tree path not found", body = CommonResult<TreeResponse>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn get_tree_info(
    Query(query): Query<CodePreviewQuery>,
    state: State<MonoApiServiceState>,
) -> Result<Json<CommonResult<TreeResponse>>, ApiError> {
    let mut parts = Vec::new();

    let normalized_path = PathBuf::from(query.path.clone());
    let mut segments = normalized_path.components().peekable();
    let mut current = String::new();

    while let Some(segment) = segments.next() {
        let part = segment.as_os_str().to_string_lossy().to_string();
        if segments.peek().is_some() {
            if current != "/" && part != "/" {
                current.push('/');
            }
            current.push_str(&part);
            parts.push(current.clone());
        }
    }

    let mut file_tree = HashMap::new();

    for part in parts {
        let path = part.as_ref();
        let handler = state.api_handler(path).await?;
        let tree_items = handler
            .get_tree_info(path, Some(query.refs.as_str()))
            .await?;
        file_tree.insert(
            part,
            FileTreeItem {
                total_count: tree_items.len(),
                tree_items,
            },
        );
    }

    let tree_items = state
        .api_handler(query.path.as_ref())
        .await?
        .get_tree_info(query.path.as_ref(), Some(query.refs.as_str()))
        .await?;
    Ok(Json(CommonResult::success(Some(TreeResponse {
        file_tree,
        tree_items,
    }))))
}

/// List matching trees with commit msg by query
#[utoipa::path(
    get,
    path = "/tree/commit-info",
    params(
        CodePreviewQuery
    ),
    responses(
        (status = 200, body = CommonResult<Vec<TreeCommitItem>>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn get_tree_commit_info(
    Query(query): Query<CodePreviewQuery>,
    state: State<MonoApiServiceState>,
) -> Result<Json<CommonResult<Vec<TreeCommitItem>>>, ApiError> {
    let data = state
        .api_handler(query.path.as_ref())
        .await?
        .get_tree_commit_info(query.path.into(), Some(query.refs.as_str()))
        .await?;
    Ok(Json(CommonResult::success(Some(data))))
}

/// Get tree content hash,the dir's hash as same as old,file's hash is the content hash
#[utoipa::path(
    get,
    path = "/tree/content-hash",
    params(
        CodePreviewQuery
    ),
    responses(
        (status = 200, body = CommonResult<Vec<TreeHashItem>>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn get_tree_content_hash(
    Query(query): Query<CodePreviewQuery>,
    state: State<MonoApiServiceState>,
) -> Result<Json<CommonResult<Vec<TreeHashItem>>>, ApiError> {
    let data = state
        .api_handler(query.path.as_ref())
        .await?
        .get_tree_content_hash(query.path.into(), Some(query.refs.as_str()))
        .await?;
    Ok(Json(CommonResult::success(Some(data))))
}

/// return the dir's hash
#[utoipa::path(
    get,
    path = "/tree/dir-hash",
    params(
        CodePreviewQuery
    ),
    responses(
        (status = 200, body = CommonResult<Vec<TreeHashItem>>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn get_tree_dir_hash(
    Query(query): Query<CodePreviewQuery>,
    state: State<MonoApiServiceState>,
) -> Result<Json<CommonResult<Vec<TreeHashItem>>>, ApiError> {
    let path = std::path::Path::new(&query.path);
    let parent_path = path
        .parent()
        .and_then(|p| p.to_str())
        .unwrap_or("")
        .to_string();
    let target_name = path.file_name().and_then(|n| n.to_str()).unwrap_or("");

    let data = state
        .api_handler(parent_path.as_ref())
        .await?
        .get_tree_dir_hash(parent_path.into(), target_name, Some(query.refs.as_str()))
        .await?;

    Ok(Json(CommonResult::success(Some(data))))
}

/// Check if a path can be cloned
#[utoipa::path(
    get,
    path = "/tree/path-can-clone",
    params(
        BlobContentQuery
    ),
    responses(
        (status = 200, body = CommonResult<bool>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn path_can_be_cloned(
    Query(query): Query<BlobContentQuery>,
    state: State<MonoApiServiceState>,
) -> Result<Json<CommonResult<bool>>, ApiError> {
    let path: PathBuf = query.path.clone().into();
    let import_dir = state.storage.config().monorepo.import_dir.clone();
    let res = if path.starts_with(&import_dir) {
        state
            .storage
            .git_db_storage()
            .find_git_repo_exact_match(path.to_str().unwrap())
            .await
            .unwrap()
            .is_some()
    } else {
        // any path under monorepo can be cloned
        true
    };
    Ok(Json(CommonResult::success(Some(res))))
}

/// Get blame information for a file
#[utoipa::path(
    get,
    path = "/blame",
    params(
        BlameRequest
    ),
    responses(
        (status = 200, body = CommonResult<BlameResult>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn get_file_blame(
    Query(params): Query<BlameRequest>,
    State(state): State<MonoApiServiceState>,
) -> Result<Json<CommonResult<BlameResult>>, ApiError> {
    let ref_name = if params.refs.is_empty() {
        None
    } else {
        Some(params.refs.as_str())
    };

    let query = BlameQuery::from(&params);
    let result = state
        .api_handler(params.path.as_ref())
        .await?
        .get_file_blame(&params.path, ref_name, query)
        .await?;
    Ok(Json(CommonResult::success(Some(result))))
}

/// Preview unified diff for a single file before saving
#[utoipa::path(
    post,
    path = "/edit/diff-preview",
    request_body = DiffPreviewPayload,
    responses(
        (status = 200, body = CommonResult<DiffItemSchema>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn preview_diff(
    state: State<MonoApiServiceState>,
    Json(payload): Json<DiffPreviewPayload>,
) -> Result<Json<CommonResult<DiffItemSchema>>, ApiError> {
    let handler = state.api_handler(payload.path.as_ref()).await?;
    let item = handler.preview_file_diff(payload).await?.map(|x| x.into());
    Ok(Json(CommonResult::success(item)))
}

/// Save edit and create a commit
#[utoipa::path(
    post,
    path = "/edit/save",
    request_body = EditFilePayload,
    responses(
        (status = 200, body = CommonResult<EditFileResult>, content_type = "application/json")
    ),
    tag = CODE_PREVIEW
)]
async fn save_edit(
    state: State<MonoApiServiceState>,
    headers: HeaderMap,
    MaybeWriteActor(actor): MaybeWriteActor,
    Json(mut payload): Json<EditFilePayload>,
) -> Result<Json<CommonResult<EditFileResult>>, ApiError> {
    let requester = write_requester(&state, &headers, actor.as_ref(), &payload.path)?;
    bind_review_author(&state, actor.as_ref(), &mut payload.author_username);
    if state.storage.config().monorepo.push_policy != PushPolicy::Trunk
        && matches!(payload.mode, EditCLMode::TryReuse(Some(_)))
    {
        let expected_path = resolve_save_edit_build_repo_path(&state, &payload.path).await?;
        precheck_explicit_cl_reuse(
            &state,
            actor.as_ref(),
            &payload.mode,
            Some(expected_path.as_str()),
        )
        .await?;
    }
    let handler = state.api_handler(payload.path.as_ref()).await?;
    let res = handler.save_file_edit(payload.clone(), requester).await?;

    upsert_commit_binding(&state, &res.commit_id, payload.author_username.as_deref()).await?;

    Ok(Json(CommonResult::success(Some(res))))
}

/// Resolve the authoritative `build_repo_path` for `save_edit` explicit CL reuse
/// precheck (BRH-24), preserving `handler.rs:30-52` fallback semantics: if
/// `resolve_build_repo_root` returns `Err`, fall back to `cl_root_path`.
async fn resolve_save_edit_build_repo_path(
    state: &MonoApiServiceState,
    raw_path: &str,
) -> Result<String, ApiError> {
    let file_path = PathBuf::from("/").join(PathBuf::from(raw_path));
    let parent_path = file_path
        .parent()
        .ok_or_else(|| ApiError::bad_request(anyhow::anyhow!("Invalid file path")))?;
    let cl_root_path = MonoServiceLogic::subtree_ref_path(parent_path)
        .map_err(|e| ApiError::bad_request(anyhow::anyhow!("{e}")))?;
    let build_repo_path = match resolve_build_repo_root(&state.storage, &cl_root_path).await {
        Ok(path) => path,
        Err(e) => {
            tracing::warn!(
                repo_path = %cl_root_path,
                "Failed to resolve build repo root for explicit CL reuse precheck, fallback to CL subtree root: {}",
                e
            );
            cl_root_path
        }
    };
    Ok(build_repo_path)
}

/// Review-mode handler precheck for explicit `EditCLMode::TryReuse(Some(link))` (BRH-24).
///
/// - Trunk mode (`PushPolicy::Trunk`) skips this precheck completely (ADR-BRH-02).
/// - Non-explicit modes (`ForceCreate`, `TryReuse(None)`) skip this precheck.
/// - Missing CL returns HTTP `404 Not Found`.
/// - Wrong owner, non-`Open` status, or (for `save_edit`) mismatched `build_repo_path`
///   returns HTTP `403 Forbidden` before entering the service layer (zero DB/object writes).
async fn precheck_explicit_cl_reuse(
    state: &MonoApiServiceState,
    actor: Option<&LoginUser>,
    mode: &EditCLMode,
    expected_build_repo_path: Option<&str>,
) -> Result<(), ApiError> {
    if state.storage.config().monorepo.push_policy == PushPolicy::Trunk {
        return Ok(());
    }
    let EditCLMode::TryReuse(Some(link)) = mode else {
        return Ok(());
    };
    let actor = actor.ok_or_else(|| {
        ApiError::with_status(
            StatusCode::UNAUTHORIZED,
            anyhow::anyhow!("authentication required"),
        )
    })?;
    let cl = state
        .cl_stg()
        .get_cl(link)
        .await?
        .ok_or_else(|| ApiError::not_found(anyhow::anyhow!("CL '{link}' not found")))?;

    if cl.username != actor.username {
        return Err(ApiError::forbidden(anyhow::anyhow!(
            "cannot reuse CL owned by another user"
        )));
    }
    if cl.status != MergeStatusEnum::Open {
        return Err(ApiError::forbidden(anyhow::anyhow!(
            "cannot reuse CL that is not open"
        )));
    }
    if let Some(expected_path) = expected_build_repo_path
        && cl.path != expected_path
    {
        return Err(ApiError::forbidden(anyhow::anyhow!(
            "cannot reuse CL for a different build repo path"
        )));
    }
    Ok(())
}

/// Bind `author_username` to the authenticated actor in review mode (BRH-07),
/// ensuring CL creation/reuse, `trigger_check`, and commit binding cannot be
/// spoofed via payload body. Trunk mode keeps the payload unchanged (ADR-BRH-02).
fn bind_review_author(
    state: &MonoApiServiceState,
    actor: Option<&LoginUser>,
    author_username: &mut Option<String>,
) {
    if state.storage.config().monorepo.push_policy != PushPolicy::Trunk
        && let Some(user) = actor
    {
        *author_username = Some(user.username.clone());
    }
}

/// Profile-aware product-write and tag-write authorization gate (BRH-06 / BRH-14):
/// - `push_policy=trunk`: authorizes via `git.push_auth` (`authorize_trunk_api_write`)
///   and returns the trunk requester name.
/// - `push_policy=review`: requires an authenticated `actor` (browser session
///   cookie or Mono PAT via [`MaybeWriteActor`]), rejecting anonymous requests
///   with HTTP `401 Unauthorized`.
pub(crate) fn write_requester(
    state: &MonoApiServiceState,
    headers: &HeaderMap,
    actor: Option<&LoginUser>,
    path: &str,
) -> Result<Option<String>, ApiError> {
    let config = state.storage.config();
    if config.monorepo.push_policy == PushPolicy::Trunk {
        return authorize_trunk_api_write(&config.git, headers, path).map(Some);
    }
    let user = actor.ok_or_else(|| {
        ApiError::with_status(
            StatusCode::UNAUTHORIZED,
            anyhow::anyhow!("authentication required"),
        )
    })?;
    Ok(Some(user.username.clone()))
}

#[cfg(test)]
mod tests {
    use utoipa::OpenApi;
    use utoipa_axum::router::OpenApiRouter;

    use super::*;
    use crate::api::api_doc::ApiDoc;

    pub(super) fn path_list(router: OpenApiRouter<MonoApiServiceState>) -> Vec<String> {
        OpenApiRouter::with_openapi(ApiDoc::openapi())
            .merge(router)
            .split_for_parts()
            .1
            .paths
            .paths
            .keys()
            .cloned()
            .collect()
    }

    #[test]
    fn readonly_preview_keeps_reads_and_omits_cl_writes() {
        let paths = path_list(readonly_routers());
        assert!(
            paths.iter().any(|p| p.contains("/blob")),
            "readonly preview must keep /blob: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("/tree")),
            "readonly preview must keep /tree: {paths:?}"
        );
        for needle in ["create-entry", "/edit/save"] {
            assert!(
                paths.iter().all(|p| !p.contains(needle)),
                "readonly preview must not include {needle}: {paths:?}"
            );
        }
    }

    #[test]
    fn tree_openapi_documents_not_found() {
        let api = OpenApiRouter::with_openapi(ApiDoc::openapi())
            .merge(readonly_routers())
            .split_for_parts()
            .1;
        let get = api
            .paths
            .paths
            .get("/tree")
            .and_then(|item| item.get.as_ref())
            .expect("GET /tree");
        let codes: Vec<&String> = get.responses.responses.keys().collect();
        assert!(codes.iter().any(|code| code.as_str() == "200"), "{codes:?}");
        assert!(codes.iter().any(|code| code.as_str() == "404"), "{codes:?}");
    }

    #[test]
    fn write_routers_register_create_entry_and_save() {
        let paths = path_list(write_routers());
        assert!(
            paths.iter().any(|p| p.contains("create-entry")),
            "{paths:?}"
        );
        assert!(paths.iter().any(|p| p.contains("/edit/save")), "{paths:?}");
        assert!(
            paths.iter().all(|p| !p.contains("preview")),
            "write_routers must omit preview_diff: {paths:?}"
        );
    }

    /// plan-20260923 ADR-FU-05: provisioning is mounted on the storage-only
    /// surface only, never on the review morphology.
    #[test]
    fn path_provision_is_storage_only() {
        let provision = |paths: &[String]| paths.iter().any(|p| p.ends_with("/path/provision"));
        assert!(provision(&path_list(storage_only_write_routers())));
        assert!(provision(&path_list(
            crate::api::api_router::storage_only_routers()
        )));
        assert!(!provision(&path_list(routers())));
        assert!(!provision(&path_list(crate::api::api_router::routers())));
    }

    #[test]
    fn review_preview_registers_create_entry_and_save() {
        let paths = path_list(routers());
        assert!(
            paths.iter().any(|p| p.contains("create-entry")),
            "{paths:?}"
        );
        assert!(paths.iter().any(|p| p.contains("/edit/save")), "{paths:?}");
    }
}

/// LB-02 AC-1: the route is registered on `write_routers` (so both Review and
/// trunk get it) and stays out of the read-only preview surface.
#[cfg(test)]
#[test]
fn delete_entry_registered_on_write_routers() {
    let paths = tests::path_list(write_routers());
    assert!(
        paths.iter().any(|p| p.contains("delete-entry")),
        "{paths:?}"
    );
    let readonly = tests::path_list(readonly_routers());
    assert!(
        readonly.iter().all(|p| !p.contains("delete-entry")),
        "{readonly:?}"
    );
}

/// LB-02 AC-3d: the handler authorizes through `write_requester`
/// before it touches storage — a missing credential is 401 and a credential
/// that does not cover the parent path is 403.
#[cfg(test)]
#[tokio::test]
async fn delete_entry_calls_write_requester() {
    use std::sync::Arc;

    use axum::{
        http::{HeaderValue, StatusCode, header::AUTHORIZATION},
        response::IntoResponse,
    };

    use crate::{
        api::oauth::api_store::{BrowserSessionStore, CountingSessionStore},
        ceres::api_service::cache::GitObjectCache,
        config::{PushAuth, PushTokenConfig},
        contract::policy::entitystore::SharedEntityStore,
    };

    let temp = tempfile::tempdir().expect("temp dir");
    let mut config = crate::config::testing::isolated_config(temp.path().join("config"));
    config.monorepo.push_policy = PushPolicy::Trunk;
    config.git.push_auth = Some(PushAuth::Token);
    config.git.push_tokens = vec![PushTokenConfig {
        name: "lb02-ci".to_owned(),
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
            prefix: "lb02-test".to_string(),
        }),
        listen_addr: "http://127.0.0.1:0".to_string(),
        entity_store: Arc::new(SharedEntityStore::new()),
        storage,
    };
    let body = DeleteEntryInfo {
        path: "/project".to_owned(),
        name: "gone".to_owned(),
        is_directory: true,
        author_username: None,
        skip_build: true,
    };

    let Err(err) = delete_entry(
        State(state.clone()),
        HeaderMap::new(),
        MaybeWriteActor(None),
        Json(body.clone()),
    )
    .await
    else {
        panic!("missing credential must be rejected");
    };
    assert_eq!(err.into_response().status(), StatusCode::UNAUTHORIZED);

    let mut headers = HeaderMap::new();
    headers.insert(AUTHORIZATION, HeaderValue::from_static("Bearer secret-ok"));
    let Err(err) = delete_entry(
        State(state),
        headers,
        MaybeWriteActor(None),
        Json(DeleteEntryInfo {
            path: "/other".to_owned(),
            ..body
        }),
    )
    .await
    else {
        panic!("uncovered path must be rejected");
    };
    assert_eq!(err.into_response().status(), StatusCode::FORBIDDEN);
}

/// LB-03 AC-1: `move-entry` is registered on `write_routers` (Review and
/// trunk) and absent from the read-only preview surface.
#[cfg(test)]
#[test]
fn move_entry_registered_on_write_routers() {
    let paths = tests::path_list(write_routers());
    assert!(paths.iter().any(|p| p.contains("move-entry")), "{paths:?}");
    let readonly = tests::path_list(readonly_routers());
    assert!(
        readonly.iter().all(|p| !p.contains("move-entry")),
        "{readonly:?}"
    );
}
