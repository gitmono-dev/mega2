use std::{collections::HashMap, path::PathBuf};

use anyhow::Result;
use axum::{
    Extension, Json,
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
    contract::{
        api::{common::CommonResult, git::commit::LatestCommitInfo},
        policy::{
            ActionEnum,
            guard::{
                bot_assertion::DelegatedBotContext,
                cedar_guard::{
                    ANONYMOUS_PRINCIPAL_ID, GuardResource, authorize_delegated_bot_in_state,
                    authorize_http_action,
                },
            },
            scope::RequestScope,
        },
    },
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
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Json<CommonResult<String>>, ApiError> {
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        &query.path,
    )?;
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
    scope: Option<Extension<RequestScope>>,
    Json(mut json): Json<CreateEntryInfo>,
) -> Result<Json<CommonResult<CreateEntryResult>>, ApiError> {
    let requester = write_requester(&state, &headers, actor.as_ref(), &json.path)?;
    authorize_review_push_repo(
        &state,
        requester.as_deref(),
        join_entry_target(&json.path, &json.name),
        scope.map(|Extension(inner)| inner),
    )?;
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
    scope: Option<Extension<RequestScope>>,
    Json(mut json): Json<DeleteEntryInfo>,
) -> Result<Json<CommonResult<DeleteEntryResult>>, ApiError> {
    let requester = write_requester(&state, &headers, actor.as_ref(), &json.path)?;
    authorize_review_push_repo(
        &state,
        requester.as_deref(),
        join_entry_target(&json.path, &json.name),
        scope.map(|Extension(inner)| inner),
    )?;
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
    scope: Option<Extension<RequestScope>>,
    Json(mut json): Json<MoveEntryInfo>,
) -> Result<Json<CommonResult<MoveEntryResult>>, ApiError> {
    let requester = write_requester(&state, &headers, actor.as_ref(), &json.from_path)?;
    // The destination parent needs the same authorization; any failure
    // rejects the whole request before the handler runs.
    write_requester(&state, &headers, actor.as_ref(), &json.to_path)?;
    let scope = scope.map(|Extension(inner)| inner);
    authorize_review_push_repo(
        &state,
        requester.as_deref(),
        join_entry_target(&json.from_path, &json.from_name),
        scope.clone(),
    )?;
    authorize_review_push_repo(
        &state,
        requester.as_deref(),
        join_entry_target(&json.to_path, &json.to_name),
        scope,
    )?;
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
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Json<LatestCommitInfo>, ApiError> {
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        &query.path,
    )?;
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
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Json<CommonResult<TreeResponse>>, ApiError> {
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        &query.path,
    )?;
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
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Json<CommonResult<Vec<TreeCommitItem>>>, ApiError> {
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        &query.path,
    )?;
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
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Json<CommonResult<Vec<TreeHashItem>>>, ApiError> {
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        &query.path,
    )?;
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
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Json<CommonResult<Vec<TreeHashItem>>>, ApiError> {
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        &query.path,
    )?;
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
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Json<CommonResult<bool>>, ApiError> {
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        &query.path,
    )?;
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
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Json<CommonResult<BlameResult>>, ApiError> {
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        &params.path,
    )?;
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
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
    Json(payload): Json<DiffPreviewPayload>,
) -> Result<Json<CommonResult<DiffItemSchema>>, ApiError> {
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        &payload.path,
    )?;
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
    scope: Option<Extension<RequestScope>>,
    Json(mut payload): Json<EditFilePayload>,
) -> Result<Json<CommonResult<EditFileResult>>, ApiError> {
    let requester = write_requester(&state, &headers, actor.as_ref(), &payload.path)?;
    authorize_review_push_repo(
        &state,
        requester.as_deref(),
        join_entry_target(&payload.path, ""),
        scope.map(|Extension(inner)| inner),
    )?;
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

fn join_entry_target(path: &str, name: &str) -> String {
    let trimmed_path = path.trim_end_matches('/');
    let trimmed_name = name.trim();
    if trimmed_name.is_empty() {
        if trimmed_path.is_empty() {
            "/".to_owned()
        } else if trimmed_path.starts_with('/') {
            trimmed_path.to_owned()
        } else {
            format!("/{trimmed_path}")
        }
    } else if trimmed_path.is_empty() || trimmed_path == "/" {
        format!("/{trimmed_name}")
    } else if trimmed_path.starts_with('/') {
        format!("{trimmed_path}/{trimmed_name}")
    } else {
        format!("/{trimmed_path}/{trimmed_name}")
    }
}

fn authorize_review_push_repo(
    state: &MonoApiServiceState,
    requester: Option<&str>,
    target_path: String,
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
        &GuardResource::Path(target_path),
        &effective_scope,
    )
}

/// Authorize preview reads for delegated bots and human or anonymous callers.
pub(crate) fn authorize_bot_code_read(
    state: &MonoApiServiceState,
    bot_ctx: Option<&DelegatedBotContext>,
    actor: Option<&LoginUser>,
    target_path: &str,
) -> Result<(), ApiError> {
    if let Some(ctx) = bot_ctx {
        return authorize_delegated_bot_in_state(state, ctx, ActionEnum::ViewRepo, target_path);
    }
    if state.storage.config().monorepo.push_policy == PushPolicy::Trunk {
        return Ok(());
    }
    authorize_http_action(
        state,
        "User",
        actor.map_or(ANONYMOUS_PRINCIPAL_ID, |user| user.username.as_str()),
        ActionEnum::ViewRepo,
        &GuardResource::Path(target_path.to_owned()),
        &RequestScope::Unconstrained,
    )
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

    fn preview_cedar_acl_json() -> String {
        serde_json::json!({
            "users": {
                "User::\"root-maint\"": { "euid": "User::\"root-maint\"", "parents": ["UserGroup::\"root-maintainers\""] },
                "User::\"proj-a-maint\"": { "euid": "User::\"proj-a-maint\"", "parents": ["UserGroup::\"proj-a-maintainers\""] },
                "User::\"proj-b-maint\"": { "euid": "User::\"proj-b-maint\"", "parents": ["UserGroup::\"proj-b-maintainers\""] },
                "User::\"proj-ab-maint\"": { "euid": "User::\"proj-ab-maint\"", "parents": ["UserGroup::\"proj-a-maintainers\"", "UserGroup::\"proj-b-maintainers\""] },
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
                },
                "Repository::\"/project/b\"": {
                    "euid": "Repository::\"/project/b\"",
                    "is_private": true,
                    "admins": "UserGroup::\"proj-b-admins\"",
                    "maintainers": "UserGroup::\"proj-b-maintainers\"",
                    "readers": "UserGroup::\"proj-b-readers\"",
                    "parents": []
                }
            },
            "user_groups": {
                "UserGroup::\"root-admins\"": { "euid": "UserGroup::\"root-admins\"", "parents": ["UserGroup::\"root-maintainers\""] },
                "UserGroup::\"root-maintainers\"": { "euid": "UserGroup::\"root-maintainers\"", "parents": ["UserGroup::\"root-readers\""] },
                "UserGroup::\"root-readers\"": { "euid": "UserGroup::\"root-readers\"", "parents": [] },
                "UserGroup::\"proj-a-admins\"": { "euid": "UserGroup::\"proj-a-admins\"", "parents": ["UserGroup::\"proj-a-maintainers\""] },
                "UserGroup::\"proj-a-maintainers\"": { "euid": "UserGroup::\"proj-a-maintainers\"", "parents": ["UserGroup::\"proj-a-readers\""] },
                "UserGroup::\"proj-a-readers\"": { "euid": "UserGroup::\"proj-a-readers\"", "parents": [] },
                "UserGroup::\"proj-b-admins\"": { "euid": "UserGroup::\"proj-b-admins\"", "parents": ["UserGroup::\"proj-b-maintainers\""] },
                "UserGroup::\"proj-b-maintainers\"": { "euid": "UserGroup::\"proj-b-maintainers\"", "parents": ["UserGroup::\"proj-b-readers\""] },
                "UserGroup::\"proj-b-readers\"": { "euid": "UserGroup::\"proj-b-readers\"", "parents": [] }
            },
            "changelists": {},
            "issues": {}
        })
        .to_string()
    }

    fn preview_login_user(username: &str) -> LoginUser {
        LoginUser {
            username: username.to_owned(),
            ..Default::default()
        }
    }

    async fn review_preview_state(
        temp: &std::path::Path,
        enforcement: &str,
        init_repo: bool,
    ) -> MonoApiServiceState {
        use std::sync::Arc;

        use crate::{
            api::oauth::api_store::{BrowserSessionStore, CountingSessionStore},
            ceres::api_service::cache::GitObjectCache,
            contract::policy::entitystore::SharedEntityStore,
        };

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
            let vault = crate::contract::vault::integration::vault_core::VaultCore::config(
                storage.vault_storage(),
                temp.join("review_preview_vault_key.json"),
            )
            .await
            .expect("init test vault");
            storage = storage.with_vault(vault);
        }
        let entity_store = Arc::new(SharedEntityStore::new());
        entity_store
            .ensure(&preview_cedar_acl_json())
            .expect("ensure ACL snapshot");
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
            listen_addr: "http://127.0.0.1:0".to_string(),
            entity_store,
            storage,
        }
    }

    fn sample_create_entry(path: &str, name: &str) -> CreateEntryInfo {
        CreateEntryInfo {
            is_directory: false,
            name: name.to_owned(),
            path: path.to_owned(),
            content: Some("hello\n".to_owned()),
            author_email: None,
            author_username: None,
            skip_build: true,
            mode: EditCLMode::ForceCreate,
        }
    }

    async fn capture_preview_warn_logs_async<F, Fut, T>(f: F) -> (T, Vec<String>)
    where
        F: FnOnce() -> Fut,
        Fut: std::future::Future<Output = T>,
    {
        use std::sync::{Arc, Mutex};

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
    async fn create_entry_enforce_denies_reader_403() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", false).await;
        let err = create_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-reader"))),
            None,
            Json(sample_create_entry("/project/a", "doc.txt")),
        )
        .await
        .expect_err("reader must be denied under enforce");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn create_entry_enforce_403_zero_tree_mutation() {
        use sea_orm::{ConnectionTrait, Statement};

        use crate::jupiter::storage::base_storage::StorageConnector;

        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", true).await;
        let cl_storage = state.storage.cl_storage();
        let conn = cl_storage.get_connection();
        let before_refs: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_refs".to_owned(),
            ))
            .await
            .expect("query refs")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        let before_cls: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_cl".to_owned(),
            ))
            .await
            .expect("query cls")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");

        let err = create_entry(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-reader"))),
            None,
            Json(sample_create_entry("/", "denied.txt")),
        )
        .await
        .expect_err("reader must get 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        let after_refs: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_refs".to_owned(),
            ))
            .await
            .expect("query refs after")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        let after_cls: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_cl".to_owned(),
            ))
            .await
            .expect("query cls after")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        assert_eq!(after_refs, before_refs, "403 must not create new refs");
        assert_eq!(after_cls, before_cls, "403 must not create new CLs");
    }

    #[tokio::test]
    async fn create_entry_enforce_allows_maintainer() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", true).await;

        // Direct root ancestor maintainer creating under root
        let res = create_entry(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-maint"))),
            None,
            Json(sample_create_entry("/", "allowed_by_root.txt")),
        )
        .await;
        assert!(res.is_ok(), "root maintainer must be allowed: {res:?}");

        // Subpath maintainer creating under /project/a (verify authorization succeeds cleanly)
        let auth_res = authorize_review_push_repo(
            &state,
            Some("proj-a-maint"),
            join_entry_target("/project/a", "sub.txt"),
            None,
        );
        assert!(
            auth_res.is_ok(),
            "subpath maintainer must be allowed on /project/a/sub.txt"
        );
        let root_anc_res = authorize_review_push_repo(
            &state,
            Some("root-maint"),
            join_entry_target("/project/a", "sub.txt"),
            None,
        );
        assert!(
            root_anc_res.is_ok(),
            "root ancestor maintainer must be allowed on /project/a/sub.txt"
        );
    }

    #[tokio::test]
    async fn create_entry_off_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "off", true).await;
        let res = create_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-reader"))),
            None,
            Json(sample_create_entry("/", "off_allowed.txt")),
        )
        .await;
        assert!(
            res.is_ok(),
            "authenticated user must be allowed under off: {res:?}"
        );
    }

    #[tokio::test]
    async fn create_entry_shadow_reader_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "shadow", true).await;
        // Warm up the callsite once before capturing under tracing::subscriber::set_default
        let _ = authorize_review_push_repo(
            &state,
            Some("root-reader"),
            join_entry_target("/", "warmup.txt"),
            None,
        );

        let (res, logs) = capture_preview_warn_logs_async(|| {
            create_entry(
                State(state),
                HeaderMap::new(),
                MaybeWriteActor(Some(preview_login_user("root-reader"))),
                None,
                Json(sample_create_entry("/", "shadow_allowed.txt")),
            )
        })
        .await;
        assert!(
            res.is_ok(),
            "shadow mode must allow reader through create_entry: {res:?}"
        );
        assert!(
            logs.iter()
                .any(|l| l.contains("authz_would_deny") && l.contains("root-reader")),
            "expected authz_would_deny log from create_entry under shadow, got: {logs:?}"
        );
    }

    #[tokio::test]
    async fn create_entry_join_path_name_target() {
        assert_eq!(join_entry_target("/project", "a"), "/project/a");
        assert_eq!(join_entry_target("/project/", "a"), "/project/a");
        assert_eq!(join_entry_target("", "project"), "/project");
        assert_eq!(join_entry_target("/", "project"), "/project");
        assert_eq!(join_entry_target("/project/a", ""), "/project/a");
        assert_eq!(join_entry_target("", ""), "/");

        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", false).await;

        // proj-a-maint is maintainer ONLY on /project/a (not /project):
        // path="/project", name="a" joins to "/project/a" -> allowed!
        assert!(
            authorize_review_push_repo(
                &state,
                Some("proj-a-maint"),
                join_entry_target("/project", "a"),
                None,
            )
            .is_ok()
        );
        // path="/project", name="b" joins to "/project/b" -> denied 403!
        let err = create_entry(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("proj-a-maint"))),
            None,
            Json(sample_create_entry("/project", "b")),
        )
        .await
        .expect_err("sibling /project/b must be denied");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        // Empty name falls back to path="/project/a" -> allowed!
        assert!(
            authorize_review_push_repo(
                &state,
                Some("proj-a-maint"),
                join_entry_target("/project/a", ""),
                None,
            )
            .is_ok()
        );
    }

    #[tokio::test]
    async fn create_entry_unauth_401() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", false).await;
        let err = create_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            Json(sample_create_entry("/", "anon.txt")),
        )
        .await
        .expect_err("anonymous must return 401 before Cedar");
        assert_eq!(err.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn create_entry_trunk_regression() {
        use std::sync::Arc;

        use axum::http::{HeaderValue, header::AUTHORIZATION};

        use crate::{
            api::oauth::api_store::{BrowserSessionStore, CountingSessionStore},
            ceres::api_service::cache::GitObjectCache,
            config::{PushAuth, PushTokenConfig},
            contract::policy::entitystore::SharedEntityStore,
        };

        let temp = tempfile::tempdir().expect("temp dir");
        let mut config = crate::config::testing::isolated_config(temp.path().join("config"));
        config.monorepo.push_policy = PushPolicy::Trunk;
        config.cedar.enforcement = "enforce".to_owned();
        config.git.push_auth = Some(PushAuth::Token);
        config.git.push_tokens = vec![PushTokenConfig {
            name: "cps04-trunk-ci".to_owned(),
            token: "trunk-secret".to_owned(),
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
        let vault = crate::contract::vault::integration::vault_core::VaultCore::config(
            storage.vault_storage(),
            temp.path().join("cps04_trunk_vault_key.json"),
        )
        .await
        .expect("init test vault");
        let storage = storage.with_vault(vault);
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
            listen_addr: "http://127.0.0.1:0".to_string(),
            // Empty entity store proves trunk bypasses Cedar even when enforcement="enforce"
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        };

        // Missing token -> 401
        let err = create_entry(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            Json(sample_create_entry("/project", "trunk_no_auth.txt")),
        )
        .await
        .expect_err("missing trunk token must return 401");
        assert_eq!(err.status(), StatusCode::UNAUTHORIZED);

        // Valid trunk token -> 200 OK
        let mut headers = HeaderMap::new();
        headers.insert(
            AUTHORIZATION,
            HeaderValue::from_static("Bearer trunk-secret"),
        );
        let res = create_entry(
            State(state),
            headers,
            MaybeWriteActor(None),
            None,
            Json(sample_create_entry("/project", "trunk_ok.txt")),
        )
        .await;
        assert!(res.is_ok(), "trunk push token must succeed: {res:?}");
    }

    async fn seed_provisioned_dir(state: &MonoApiServiceState, dir_path: &str) {
        use std::{sync::Arc, time::Duration};

        let mut seed_storage = state.storage.clone();
        let mut cfg = (*seed_storage.config()).clone();
        cfg.monorepo.push_policy = PushPolicy::Trunk;
        let cfg = Arc::new(cfg);
        seed_storage.config_handle = crate::config::reload::ConfigHandle::from_arc(cfg.clone());
        seed_storage.config = cfg.clone();
        seed_storage.push_queue_service =
            crate::jupiter::service::push_queue_service::PushQueueService::new(
                seed_storage.mono_storage().base.clone(),
                PushPolicy::Trunk,
            )
            .with_timeouts(Duration::from_secs(30), Duration::from_millis(20))
            .with_max_push_commits(cfg.monorepo.max_push_commits)
            .with_native_publication(cfg.mst2.publication_enabled);
        let seed_state = MonoApiServiceState {
            storage: seed_storage,
            ..state.clone()
        };
        let validated = strict_creation_path_input(dir_path).expect("valid seed path");
        let service = seed_state.monorepo();
        run_path_provision(&service, &validated, |_scope: &str| {
            Ok::<_, ApiError>(Some("seed-bot".to_owned()))
        })
        .await
        .expect("seed provisioned dir");
    }

    fn sample_delete_entry(path: &str, name: &str) -> DeleteEntryInfo {
        DeleteEntryInfo {
            path: path.to_owned(),
            name: name.to_owned(),
            is_directory: true,
            author_username: None,
            skip_build: true,
        }
    }

    async fn trunk_preview_state(
        temp: &std::path::Path,
        paths: Vec<String>,
    ) -> MonoApiServiceState {
        use std::sync::Arc;

        use crate::{
            api::oauth::api_store::{BrowserSessionStore, CountingSessionStore},
            ceres::api_service::cache::GitObjectCache,
            config::{PushAuth, PushTokenConfig},
            contract::policy::entitystore::SharedEntityStore,
        };

        let mut config = crate::config::testing::isolated_config(temp.join("config"));
        config.monorepo.push_policy = PushPolicy::Trunk;
        config.cedar.enforcement = "enforce".to_owned();
        config.git.push_auth = Some(PushAuth::Token);
        config.git.push_tokens = vec![PushTokenConfig {
            name: "cps-trunk-ci".to_owned(),
            token: "trunk-secret".to_owned(),
            paths: Some(paths),
        }];
        let mut storage = crate::jupiter::tests::test_storage_with_config(temp, config).await;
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
        let vault = crate::contract::vault::integration::vault_core::VaultCore::config(
            storage.vault_storage(),
            temp.join("cps_trunk_vault_key.json"),
        )
        .await
        .expect("init test vault");
        let storage = storage.with_vault(vault);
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
            listen_addr: "http://127.0.0.1:0".to_string(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        }
    }

    #[tokio::test]
    async fn delete_entry_enforce_denies_reader_403() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", false).await;
        let err = delete_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-reader"))),
            None,
            Json(sample_delete_entry("/project/a", "gone")),
        )
        .await
        .expect_err("reader must be denied under enforce");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn delete_entry_enforce_403_zero_tree_mutation() {
        use sea_orm::{ConnectionTrait, Statement};

        use crate::jupiter::storage::base_storage::StorageConnector;

        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", true).await;
        seed_provisioned_dir(&state, "/project/a/keepme").await;
        let cl_storage = state.storage.cl_storage();
        let conn = cl_storage.get_connection();
        let before_refs: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_refs".to_owned(),
            ))
            .await
            .expect("query refs")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        let before_cls: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_cl".to_owned(),
            ))
            .await
            .expect("query cls")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");

        let err = delete_entry(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-reader"))),
            None,
            Json(sample_delete_entry("/project/a", "keepme")),
        )
        .await
        .expect_err("reader must receive 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        let after_refs: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_refs".to_owned(),
            ))
            .await
            .expect("query refs after")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        let after_cls: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_cl".to_owned(),
            ))
            .await
            .expect("query cls after")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        assert_eq!(after_refs, before_refs, "403 must not create new refs");
        assert_eq!(after_cls, before_cls, "403 must not create new CLs");
    }

    #[tokio::test]
    async fn delete_entry_enforce_allows_maintainer() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", true).await;
        seed_provisioned_dir(&state, "/project/a/sub_del").await;
        seed_provisioned_dir(&state, "/project/a/root_del").await;

        // Direct subpath maintainer on /project/a
        let sub_res = delete_entry(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("proj-a-maint"))),
            None,
            Json(sample_delete_entry("/project/a", "sub_del")),
        )
        .await;
        assert!(
            sub_res.is_ok(),
            "subpath maintainer must be allowed: {sub_res:?}"
        );

        // Root ancestor maintainer deleting under /project/a
        let root_res = delete_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-maint"))),
            None,
            Json(sample_delete_entry("/project/a", "root_del")),
        )
        .await;
        assert!(
            root_res.is_ok(),
            "root ancestor maintainer must be allowed: {root_res:?}"
        );
    }

    #[tokio::test]
    async fn delete_entry_off_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "off", true).await;
        seed_provisioned_dir(&state, "/project/a/off_del").await;
        let res = delete_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-reader"))),
            None,
            Json(sample_delete_entry("/project/a", "off_del")),
        )
        .await;
        assert!(res.is_ok(), "off mode must allow reader: {res:?}");
    }

    #[tokio::test]
    async fn delete_entry_shadow_reader_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "shadow", true).await;
        seed_provisioned_dir(&state, "/project/a/shadow_del").await;
        let _ = authorize_review_push_repo(
            &state,
            Some("root-reader"),
            join_entry_target("/project/a", "warmup"),
            None,
        );

        let (res, logs) = capture_preview_warn_logs_async(|| {
            delete_entry(
                State(state),
                HeaderMap::new(),
                MaybeWriteActor(Some(preview_login_user("root-reader"))),
                None,
                Json(sample_delete_entry("/project/a", "shadow_del")),
            )
        })
        .await;
        assert!(
            res.is_ok(),
            "shadow mode must allow reader through delete_entry: {res:?}"
        );
        assert!(
            logs.iter()
                .any(|l| l.contains("authz_would_deny") && l.contains("root-reader")),
            "expected authz_would_deny log from delete_entry under shadow, got: {logs:?}"
        );
    }

    #[tokio::test]
    async fn delete_entry_join_path_name_target() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", true).await;
        seed_provisioned_dir(&state, "/project/a").await;
        seed_provisioned_dir(&state, "/project/b").await;

        // proj-a-maint is maintainer ONLY on /project/a -> deleting path="/project", name="a" succeeds!
        let ok_res = delete_entry(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("proj-a-maint"))),
            None,
            Json(sample_delete_entry("/project", "a")),
        )
        .await;
        assert!(
            ok_res.is_ok(),
            "join(/project, a) must allow proj-a-maint: {ok_res:?}"
        );

        // path="/project", name="b" joins to "/project/b" -> denied 403!
        let err = delete_entry(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("proj-a-maint"))),
            None,
            Json(sample_delete_entry("/project", "b")),
        )
        .await
        .expect_err("sibling /project/b must be denied");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        // Empty name falls back to path="/project/a" -> authorized (downstream validates name)
        assert!(
            authorize_review_push_repo(
                &state,
                Some("proj-a-maint"),
                join_entry_target("/project/a", ""),
                None,
            )
            .is_ok()
        );
    }

    #[tokio::test]
    async fn delete_entry_unauth_401() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", false).await;
        let err = delete_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            Json(sample_delete_entry("/project/a", "anon")),
        )
        .await
        .expect_err("anonymous must return 401 before Cedar");
        assert_eq!(err.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn delete_entry_trunk_regression() {
        use axum::http::{HeaderValue, header::AUTHORIZATION};

        let temp = tempfile::tempdir().expect("temp dir");
        let state = trunk_preview_state(temp.path(), vec!["/project".to_owned()]).await;
        seed_provisioned_dir(&state, "/project/trunk_del").await;

        let err = delete_entry(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            Json(sample_delete_entry("/project", "trunk_del")),
        )
        .await
        .expect_err("missing trunk token must return 401");
        assert_eq!(err.status(), StatusCode::UNAUTHORIZED);

        let mut headers = HeaderMap::new();
        headers.insert(
            AUTHORIZATION,
            HeaderValue::from_static("Bearer trunk-secret"),
        );
        let res = delete_entry(
            State(state),
            headers,
            MaybeWriteActor(None),
            None,
            Json(sample_delete_entry("/project", "trunk_del")),
        )
        .await;
        assert!(res.is_ok(), "trunk delete must succeed: {res:?}");
    }

    async fn seed_trunk_file(state: &MonoApiServiceState, dir_path: &str, name: &str) {
        use std::{sync::Arc, time::Duration};

        use axum::http::{HeaderValue, header::AUTHORIZATION};

        use crate::config::{PushAuth, PushTokenConfig};

        seed_provisioned_dir(state, dir_path).await;
        let mut seed_storage = state.storage.clone();
        let mut cfg = (*seed_storage.config()).clone();
        cfg.monorepo.push_policy = PushPolicy::Trunk;
        cfg.git.push_auth = Some(PushAuth::Token);
        cfg.git.push_tokens = vec![PushTokenConfig {
            name: "seed-file-bot".to_owned(),
            token: "seed-secret".to_owned(),
            paths: Some(vec!["/project".to_owned()]),
        }];
        let cfg = Arc::new(cfg);
        seed_storage.config_handle = crate::config::reload::ConfigHandle::from_arc(cfg.clone());
        seed_storage.config = cfg.clone();
        seed_storage.push_queue_service =
            crate::jupiter::service::push_queue_service::PushQueueService::new(
                seed_storage.mono_storage().base.clone(),
                PushPolicy::Trunk,
            )
            .with_timeouts(Duration::from_secs(30), Duration::from_millis(20))
            .with_max_push_commits(cfg.monorepo.max_push_commits)
            .with_native_publication(cfg.mst2.publication_enabled);
        let seed_state = MonoApiServiceState {
            storage: seed_storage,
            ..state.clone()
        };
        let mut headers = HeaderMap::new();
        headers.insert(
            AUTHORIZATION,
            HeaderValue::from_static("Bearer seed-secret"),
        );
        let _ = create_entry(
            State(seed_state),
            headers,
            MaybeWriteActor(None),
            None,
            Json(sample_create_entry(dir_path, name)),
        )
        .await
        .expect("seed trunk file");
    }

    fn sample_edit_payload(path: &str) -> EditFilePayload {
        EditFilePayload {
            path: path.to_owned(),
            content: "updated content\n".to_owned(),
            commit_message: "test edit save".to_owned(),
            author_email: None,
            author_username: None,
            skip_build: true,
            mode: EditCLMode::ForceCreate,
        }
    }

    #[tokio::test]
    async fn edit_save_enforce_denies_reader_403() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", false).await;
        let err = save_edit(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-reader"))),
            None,
            Json(sample_edit_payload("/project/a/readme.md")),
        )
        .await
        .expect_err("reader must be denied under enforce");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn edit_save_enforce_403_zero_tree_mutation() {
        use sea_orm::{ConnectionTrait, Statement};

        use crate::jupiter::storage::base_storage::StorageConnector;

        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", true).await;
        seed_trunk_file(&state, "/project/a", "readme.md").await;
        let cl_storage = state.storage.cl_storage();
        let conn = cl_storage.get_connection();
        let before_refs: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_refs".to_owned(),
            ))
            .await
            .expect("query refs")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        let before_cls: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_cl".to_owned(),
            ))
            .await
            .expect("query cls")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");

        let err = save_edit(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-reader"))),
            None,
            Json(sample_edit_payload("/project/a/readme.md")),
        )
        .await
        .expect_err("reader must receive 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        let after_refs: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_refs".to_owned(),
            ))
            .await
            .expect("query refs after")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        let after_cls: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_cl".to_owned(),
            ))
            .await
            .expect("query cls after")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        assert_eq!(after_refs, before_refs, "403 must not create new refs");
        assert_eq!(after_cls, before_cls, "403 must not create new CLs");
    }

    #[tokio::test]
    async fn edit_save_enforce_allows_maintainer() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", true).await;
        seed_trunk_file(&state, "/project/a", "readme.md").await;

        // Direct subpath maintainer on /project/a
        let sub_res = save_edit(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("proj-a-maint"))),
            None,
            Json(sample_edit_payload("/project/a/readme.md")),
        )
        .await;
        assert!(
            sub_res.is_ok(),
            "subpath maintainer must be allowed: {sub_res:?}"
        );

        // Root ancestor maintainer editing under /project/a
        let root_res = save_edit(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-maint"))),
            None,
            Json(sample_edit_payload("/project/a/readme.md")),
        )
        .await;
        assert!(
            root_res.is_ok(),
            "root ancestor maintainer must be allowed: {root_res:?}"
        );
    }

    #[tokio::test]
    async fn edit_save_off_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "off", true).await;
        seed_trunk_file(&state, "/project/a", "readme.md").await;
        let res = save_edit(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-reader"))),
            None,
            Json(sample_edit_payload("/project/a/readme.md")),
        )
        .await;
        assert!(res.is_ok(), "off mode must allow reader: {res:?}");
    }

    #[tokio::test]
    async fn edit_save_shadow_reader_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "shadow", true).await;
        seed_trunk_file(&state, "/project/a", "readme.md").await;
        let _ = authorize_review_push_repo(
            &state,
            Some("root-reader"),
            "/project/a/warmup.md".to_owned(),
            None,
        );

        let (res, logs) = capture_preview_warn_logs_async(|| {
            save_edit(
                State(state),
                HeaderMap::new(),
                MaybeWriteActor(Some(preview_login_user("root-reader"))),
                None,
                Json(sample_edit_payload("/project/a/readme.md")),
            )
        })
        .await;
        assert!(
            res.is_ok(),
            "shadow mode must allow reader through save_edit: {res:?}"
        );
        assert!(
            logs.iter()
                .any(|l| l.contains("authz_would_deny") && l.contains("root-reader")),
            "expected authz_would_deny log from save_edit under shadow, got: {logs:?}"
        );
    }

    #[tokio::test]
    async fn edit_save_unauth_401() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", false).await;
        let err = save_edit(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            Json(sample_edit_payload("/project/a/readme.md")),
        )
        .await
        .expect_err("anonymous must return 401 before Cedar");
        assert_eq!(err.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn edit_save_trunk_regression() {
        use axum::http::{HeaderValue, header::AUTHORIZATION};

        let temp = tempfile::tempdir().expect("temp dir");
        let state = trunk_preview_state(temp.path(), vec!["/project".to_owned()]).await;
        seed_trunk_file(&state, "/project/a", "readme.md").await;

        let err = save_edit(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            Json(sample_edit_payload("/project/a/readme.md")),
        )
        .await
        .expect_err("missing trunk token must return 401");
        assert_eq!(err.status(), StatusCode::UNAUTHORIZED);

        let mut headers = HeaderMap::new();
        headers.insert(
            AUTHORIZATION,
            HeaderValue::from_static("Bearer trunk-secret"),
        );
        let res = save_edit(
            State(state),
            headers,
            MaybeWriteActor(None),
            None,
            Json(sample_edit_payload("/project/a/readme.md")),
        )
        .await;
        assert!(res.is_ok(), "trunk save_edit must succeed: {res:?}");
    }

    fn sample_move_entry(
        from_path: &str,
        from_name: &str,
        to_path: &str,
        to_name: &str,
    ) -> MoveEntryInfo {
        MoveEntryInfo {
            from_path: from_path.to_owned(),
            from_name: from_name.to_owned(),
            to_path: to_path.to_owned(),
            to_name: to_name.to_owned(),
            is_directory: true,
            author_username: None,
            skip_build: true,
        }
    }

    #[tokio::test]
    async fn move_entry_denies_when_from_path_forbidden() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", false).await;
        // proj-b-maint has PushRepo on /project/b only, NOT /project/a
        let err = move_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("proj-b-maint"))),
            None,
            Json(sample_move_entry("/project/a", "src", "/project/b", "dst")),
        )
        .await
        .expect_err("missing from_path permission must return 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn move_entry_denies_when_to_path_forbidden() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", false).await;
        // proj-a-maint has PushRepo on /project/a only, NOT /project/b
        let err = move_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("proj-a-maint"))),
            None,
            Json(sample_move_entry("/project/a", "src", "/project/b", "dst")),
        )
        .await
        .expect_err("missing to_path permission must return 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn move_entry_403_zero_tree_mutation() {
        use sea_orm::{ConnectionTrait, Statement};

        use crate::jupiter::storage::base_storage::StorageConnector;

        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", true).await;
        seed_provisioned_dir(&state, "/project/a/src").await;
        seed_provisioned_dir(&state, "/project/b").await;
        let cl_storage = state.storage.cl_storage();
        let conn = cl_storage.get_connection();
        let before_refs: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_refs".to_owned(),
            ))
            .await
            .expect("query refs")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        let before_cls: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_cl".to_owned(),
            ))
            .await
            .expect("query cls")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");

        let err = move_entry(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("proj-a-maint"))),
            None,
            Json(sample_move_entry("/project/a", "src", "/project/b", "dst")),
        )
        .await
        .expect_err("forbidden destination must return 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        let after_refs: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_refs".to_owned(),
            ))
            .await
            .expect("query refs after")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        let after_cls: i64 = conn
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*) FROM mega_cl".to_owned(),
            ))
            .await
            .expect("query cls after")
            .expect("count row")
            .try_get_by_index(0)
            .expect("count");
        assert_eq!(after_refs, before_refs, "403 must not create new refs");
        assert_eq!(after_cls, before_cls, "403 must not create new CLs");
    }

    #[tokio::test]
    async fn move_entry_allows_both_paths_maintainer() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", true).await;
        seed_provisioned_dir(&state, "/project/a/src1").await;
        seed_provisioned_dir(&state, "/project/a/src2").await;
        seed_provisioned_dir(&state, "/project/b").await;

        // Direct maintainer on both /project/a and /project/b
        let ab_res = move_entry(
            State(state.clone()),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("proj-ab-maint"))),
            None,
            Json(sample_move_entry(
                "/project/a",
                "src1",
                "/project/b",
                "dst1",
            )),
        )
        .await;
        assert!(
            ab_res.is_ok(),
            "maintainer on both paths must be allowed: {ab_res:?}"
        );

        // Root ancestor maintainer covers both /project/a and /project/b
        let root_res = move_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-maint"))),
            None,
            Json(sample_move_entry(
                "/project/a",
                "src2",
                "/project/b",
                "dst2",
            )),
        )
        .await;
        assert!(
            root_res.is_ok(),
            "root ancestor maintainer must be allowed: {root_res:?}"
        );
    }

    #[tokio::test]
    async fn move_entry_off_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "off", true).await;
        seed_provisioned_dir(&state, "/project/a/off_src").await;
        seed_provisioned_dir(&state, "/project/b").await;
        let res = move_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(Some(preview_login_user("root-reader"))),
            None,
            Json(sample_move_entry(
                "/project/a",
                "off_src",
                "/project/b",
                "off_dst",
            )),
        )
        .await;
        assert!(res.is_ok(), "off mode must allow reader: {res:?}");
    }

    #[tokio::test]
    async fn move_entry_shadow_reader_allows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "shadow", true).await;
        seed_provisioned_dir(&state, "/project/a/sh_src").await;
        seed_provisioned_dir(&state, "/project/b").await;
        let _ = authorize_review_push_repo(
            &state,
            Some("root-reader"),
            "/project/a/warmup".to_owned(),
            None,
        );

        let (res, logs) = capture_preview_warn_logs_async(|| {
            move_entry(
                State(state),
                HeaderMap::new(),
                MaybeWriteActor(Some(preview_login_user("root-reader"))),
                None,
                Json(sample_move_entry(
                    "/project/a",
                    "sh_src",
                    "/project/b",
                    "sh_dst",
                )),
            )
        })
        .await;
        assert!(
            res.is_ok(),
            "shadow mode must allow reader through move_entry: {res:?}"
        );
        assert!(
            logs.iter()
                .any(|l| l.contains("authz_would_deny") && l.contains("root-reader")),
            "expected authz_would_deny log from move_entry under shadow, got: {logs:?}"
        );
    }

    #[tokio::test]
    async fn move_entry_unauth_401() {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", false).await;
        let err = move_entry(
            State(state),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            Json(sample_move_entry("/project/a", "src", "/project/b", "dst")),
        )
        .await
        .expect_err("anonymous must return 401 before Cedar");
        assert_eq!(err.status(), StatusCode::UNAUTHORIZED);
    }

    fn spb04_bot_ctx(delegator: &str, prefixes: &[&str]) -> DelegatedBotContext {
        use std::collections::HashSet;

        use crate::contract::policy::{guard::bot_assertion::BotScope, scope::CanonicalPathPrefix};

        let parsed: Vec<_> = prefixes
            .iter()
            .map(|p| CanonicalPathPrefix::new(p).expect("canonical prefix"))
            .collect();
        let request_scope =
            RequestScope::restricted(HashSet::from([ActionEnum::ViewRepo]), parsed.clone());
        DelegatedBotContext {
            jti: "jti-spb04".to_string(),
            bot_id: "bot-spb04".to_string(),
            bot_slug: "code-reader".to_string(),
            delegator_username: delegator.to_string(),
            grant_id: "grant-spb04".to_string(),
            scopes: HashSet::from([BotScope::CodeRead]),
            path_prefixes: parsed,
            request_scope,
            iat: 1_796_400_000,
            exp: 1_796_400_060,
            kid: "k1".to_string(),
        }
    }

    async fn call_all_eight_code_read_statuses(
        state: &MonoApiServiceState,
        bot_ctx: Option<DelegatedBotContext>,
        dir_path: &str,
        file_path: &str,
    ) -> Vec<(&'static str, StatusCode)> {
        let ext = || bot_ctx.clone().map(Extension);
        fn status_of<T>(res: Result<T, ApiError>) -> StatusCode {
            match res {
                Ok(_) => StatusCode::OK,
                Err(err) => err.status(),
            }
        }

        let s_blob = status_of(
            get_blob_string(
                Query(BlobContentQuery {
                    refs: String::new(),
                    path: file_path.to_string(),
                }),
                State(state.clone()),
                ext(),
                MaybeWriteActor(None),
            )
            .await,
        );
        let s_latest = status_of(
            get_latest_commit(
                Query(CodePreviewQuery {
                    refs: String::new(),
                    path: dir_path.to_string(),
                }),
                State(state.clone()),
                ext(),
                MaybeWriteActor(None),
            )
            .await,
        );
        let s_tree = status_of(
            get_tree_info(
                Query(CodePreviewQuery {
                    refs: String::new(),
                    path: dir_path.to_string(),
                }),
                State(state.clone()),
                ext(),
                MaybeWriteActor(None),
            )
            .await,
        );
        let s_commit_info = status_of(
            get_tree_commit_info(
                Query(CodePreviewQuery {
                    refs: String::new(),
                    path: dir_path.to_string(),
                }),
                State(state.clone()),
                ext(),
                MaybeWriteActor(None),
            )
            .await,
        );
        let s_content_hash = status_of(
            get_tree_content_hash(
                Query(CodePreviewQuery {
                    refs: String::new(),
                    path: dir_path.to_string(),
                }),
                State(state.clone()),
                ext(),
                MaybeWriteActor(None),
            )
            .await,
        );
        let s_dir_hash = status_of(
            get_tree_dir_hash(
                Query(CodePreviewQuery {
                    refs: String::new(),
                    path: dir_path.to_string(),
                }),
                State(state.clone()),
                ext(),
                MaybeWriteActor(None),
            )
            .await,
        );
        let s_blame = status_of(
            get_file_blame(
                Query(BlameRequest {
                    refs: String::new(),
                    path: file_path.to_string(),
                    start_line: None,
                    end_line: None,
                    page: None,
                    page_size: None,
                }),
                State(state.clone()),
                ext(),
                MaybeWriteActor(None),
            )
            .await,
        );
        let s_diff = status_of(
            preview_diff(
                State(state.clone()),
                ext(),
                MaybeWriteActor(None),
                Json(DiffPreviewPayload {
                    path: file_path.to_string(),
                    content: "updated\n".to_string(),
                    refs: String::new(),
                }),
            )
            .await,
        );

        vec![
            ("GET /blob", s_blob),
            ("GET /latest-commit", s_latest),
            ("GET /tree", s_tree),
            ("GET /tree/commit-info", s_commit_info),
            ("GET /tree/content-hash", s_content_hash),
            ("GET /tree/dir-hash", s_dir_hash),
            ("GET /blame", s_blame),
            ("POST /edit/diff-preview", s_diff),
        ]
    }

    #[tokio::test]
    async fn spb04_all_eight_code_read_routes_enforce_bot_three_way_authz_and_preserve_human_reads()
    {
        let temp = tempfile::tempdir().expect("temp dir");
        let state = review_preview_state(temp.path(), "enforce", true).await;

        // 1. Authorized Bot: proj-a-maint with /project/a prefix passes guard on all 8 routes
        //    (none return 403 Forbidden; directory routes return 200 OK).
        let allowed_bot = spb04_bot_ctx("proj-a-maint", &["/project/a"]);
        let ok_results = call_all_eight_code_read_statuses(
            &state,
            Some(allowed_bot.clone()),
            "/project/a",
            "/project/a/readme.txt",
        )
        .await;
        for (route, status) in &ok_results {
            assert_ne!(
                *status,
                StatusCode::FORBIDDEN,
                "authorized Bot must pass SPB-04 guard on {route}, got {status}"
            );
        }

        // 2. Out-of-prefix target (/project/b) -> 403 Forbidden on ALL 8 routes.
        for (route, status) in call_all_eight_code_read_statuses(
            &state,
            Some(allowed_bot.clone()),
            "/project/b",
            "/project/b/readme.txt",
        )
        .await
        {
            assert_eq!(
                status,
                StatusCode::FORBIDDEN,
                "out-of-prefix Bot request must return 403 on {route}"
            );
        }

        // 3. Component-boundary prefix collision (/team/a vs /team/ab/file) -> 403 on ALL 8 routes.
        let team_a_bot = spb04_bot_ctx("root-maint", &["/team/a"]);
        for (route, status) in call_all_eight_code_read_statuses(
            &state,
            Some(team_a_bot),
            "/team/ab",
            "/team/ab/file.rs",
        )
        .await
        {
            assert_eq!(
                status,
                StatusCode::FORBIDDEN,
                "/team/a prefix must NOT match /team/ab on {route}"
            );
        }

        // 4. Path traversal (/project/a/../b) -> 403 on ALL 8 routes.
        for (route, status) in call_all_eight_code_read_statuses(
            &state,
            Some(allowed_bot),
            "/project/a/../b",
            "/project/a/../b/file.rs",
        )
        .await
        {
            assert_eq!(
                status,
                StatusCode::FORBIDDEN,
                "path traversal with '..' must return 403 on {route}"
            );
        }

        // 5. Delegator without viewRepo on /project/a (proj-b-maint) -> 403 on ALL 8 routes.
        let unauthorized_delegator_bot = spb04_bot_ctx("proj-b-maint", &["/project/a"]);
        for (route, status) in call_all_eight_code_read_statuses(
            &state,
            Some(unauthorized_delegator_bot),
            "/project/a",
            "/project/a/readme.txt",
        )
        .await
        {
            assert_eq!(
                status,
                StatusCode::FORBIDDEN,
                "delegator lacking viewRepo must return 403 on {route}"
            );
        }

        let allowed_user = LoginUser {
            username: "proj-a-maint".to_owned(),
            ..Default::default()
        };
        let denied_user = LoginUser {
            username: "proj-b-maint".to_owned(),
            ..Default::default()
        };
        assert!(authorize_bot_code_read(&state, None, Some(&allowed_user), "/project/a").is_ok());
        assert_eq!(
            authorize_bot_code_read(&state, None, Some(&denied_user), "/project/a")
                .unwrap_err()
                .status(),
            StatusCode::FORBIDDEN
        );
        for mode in ["off", "shadow"] {
            let other_temp = tempfile::tempdir().expect("temp dir");
            let other_state = review_preview_state(other_temp.path(), mode, false).await;
            assert!(
                authorize_bot_code_read(&other_state, None, Some(&denied_user), "/project/a")
                    .is_ok()
            );
        }

        // 6. Anonymous reads must satisfy the same Cedar policy.
        for (route, status) in
            call_all_eight_code_read_statuses(&state, None, "/project/a", "/project/a/readme.txt")
                .await
        {
            assert_eq!(
                status,
                StatusCode::FORBIDDEN,
                "anonymous preview read must be denied on {route}"
            );
        }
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
        None,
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
        None,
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
