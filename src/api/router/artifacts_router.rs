use std::time::Duration;

use axum::{
    Extension, Json,
    body::Body,
    extract::{Path, Query, State},
    http::{HeaderMap, Request, StatusCode},
    response::{IntoResponse, Response},
};
use chrono::Utc;
use futures::{StreamExt, TryStreamExt};
use http::header;
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{
        MonoApiServiceState,
        api_doc::ARTIFACTS_TAG,
        api_write_auth::authorize_trunk_api_write,
        oauth::{MaybeWriteActor, OptionalSessionUser, model::LoginUser},
    },
    common::errors::{ApiError, MegaError},
    config::PushPolicy,
    contract::{
        api::artifacts::{
            ARTIFACT_PRESIGN_URL_TTL_SECS, ArtifactBatchRequest, ArtifactBatchResponse,
            ArtifactCommitRequest, ArtifactCommitResponse, ArtifactDiscoveryResponse, ArtifactLink,
            ArtifactListSetsResponse, ArtifactObjectReadActions, ArtifactObjectReadResponse,
            ArtifactObjectType, ArtifactResolveFileResponse, ArtifactSetDetailResponse,
            DownloadArtifactObjectQuery, GetArtifactSetQuery, ListArtifactSetsQuery,
            ResolveArtifactFileQuery,
        },
        policy::{
            ActionEnum,
            guard::cedar_guard::{ANONYMOUS_PRINCIPAL_ID, GuardResource, authorize_http_action},
            resource::canonicalize_request_path,
            scope::RequestScope,
        },
    },
    jupiter::service::artifact_service::ArtifactService,
};

pub(crate) fn configured(enabled: bool) -> OpenApiRouter<MonoApiServiceState> {
    if enabled {
        routers()
    } else {
        OpenApiRouter::new()
    }
}

/// Artifact HTTP routes merged under [`crate::api::api_router`] → `/api/v1`.
///
/// `#[utoipa::path(path = ...)]` values are **suffixes only**, relative to
/// `nest("/repos/{repo}/artifacts", ...)` here (same pattern as `lfs_router` / `merge_queue_router`).
/// Example: `path = "/discovery"` → OpenAPI `/api/v1/repos/{repo}/artifacts/discovery`.
pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new().nest(
        "/repos/{repo}/artifacts",
        OpenApiRouter::new()
            .routes(routes!(discovery))
            .routes(routes!(list_artifact_sets))
            .routes(routes!(get_artifact_set))
            .routes(routes!(resolve_artifact_file))
            .routes(routes!(download_object, head_artifact_object))
            .routes(routes!(batch))
            .routes(routes!(commit))
            .routes(routes!(upload_object_fallback)),
    )
}

/// Validated single-decoded repository path extracted from Axum `Path<String>` (CPS-05).
///
/// Axum's `Path<String>` extractor already performs strict single-pass UTF-8
/// percent-decoding. We never percent-decode a second time:
/// - `db_key` preserves the historical `artifact_sets.repo` format without a
///   leading `/` (e.g. `org/project`).
/// - `cedar_path` is the canonical `/`-rooted Cedar repository path (e.g.
///   `/org/project`), validated via [`canonicalize_request_path`].
#[derive(Debug, Clone, PartialEq, Eq)]
struct ValidatedArtifactRepo {
    db_key: String,
    cedar_path: String,
}

fn validate_artifact_repo(repo: &str) -> Result<ValidatedArtifactRepo, ApiError> {
    if repo.is_empty()
        || repo.contains('%')
        || repo.contains('\\')
        || repo.starts_with('/')
        || repo.ends_with('/')
        || repo.chars().any(char::is_control)
    {
        return Err(ApiError::bad_request(anyhow::anyhow!(
            "invalid artifact repository path"
        )));
    }
    for segment in repo.split('/') {
        if segment.is_empty() || segment == "." || segment == ".." {
            return Err(ApiError::bad_request(anyhow::anyhow!(
                "invalid artifact repository path"
            )));
        }
    }
    let candidate = format!("/{repo}");
    let cedar_path = canonicalize_request_path(&candidate)
        .map_err(|_| ApiError::bad_request(anyhow::anyhow!("invalid artifact repository path")))?;
    Ok(ValidatedArtifactRepo {
        db_key: repo.to_owned(),
        cedar_path,
    })
}

/// Morphology-aware artifacts write gate (plan-20260921 AR-01 / plan-20261128 BRH-13):
/// - On storage-only (`git.push_auth` is `Some(...)`), authorize through
///   `authorize_trunk_api_write` against the canonical `/`-rooted repo path
///   (ADR-AR-02; `push_auth=none` allows anonymous writes, `push_auth=token` enforces
///   scoped Bearer tokens).
/// - On Review (`git.push_auth` is `None`), require an authenticated identity from
///   `MaybeWriteActor` (browser session cookie or Mono PAT), returning `401` when absent.
fn authorize_artifacts_write(
    state: &MonoApiServiceState,
    headers: &HeaderMap,
    validated_repo: &ValidatedArtifactRepo,
    actor: Option<&LoginUser>,
) -> Result<(), ApiError> {
    let config = state.storage.config();
    if config.git.push_auth.is_none() {
        if actor.is_none() {
            return Err(ApiError::with_status(
                StatusCode::UNAUTHORIZED,
                anyhow::anyhow!("authentication required"),
            ));
        }
        return Ok(());
    }
    authorize_trunk_api_write(&config.git, headers, &validated_repo.cedar_path)?;
    Ok(())
}

fn authorize_review_artifact_push(
    state: &MonoApiServiceState,
    actor: Option<&LoginUser>,
    validated_repo: &ValidatedArtifactRepo,
    scope: Option<RequestScope>,
) -> Result<(), ApiError> {
    if state.storage.config().git.push_auth.is_some() {
        return Ok(());
    }
    let principal_id = actor
        .map(|u| u.username.as_str())
        .unwrap_or(ANONYMOUS_PRINCIPAL_ID);
    let effective_scope = scope.unwrap_or(RequestScope::Unconstrained);
    authorize_http_action(
        state,
        "User",
        principal_id,
        ActionEnum::PushRepo,
        &GuardResource::Path(validated_repo.cedar_path.clone()),
        &effective_scope,
    )
}

fn authorize_artifacts_read(
    state: &MonoApiServiceState,
    user: Option<&LoginUser>,
    repo: &ValidatedArtifactRepo,
) -> Result<(), ApiError> {
    if state.storage.config().monorepo.push_policy == PushPolicy::Trunk {
        return Ok(());
    }
    authorize_http_action(
        state,
        "User",
        user.map_or(ANONYMOUS_PRINCIPAL_ID, |user| user.username.as_str()),
        ActionEnum::ViewRepo,
        &GuardResource::Path(repo.cedar_path.clone()),
        &RequestScope::Unconstrained,
    )
}

fn mega_to_api(err: MegaError) -> ApiError {
    ApiError::from(anyhow::Error::from(err))
}

/// Discover artifact protocol capabilities for a repo (see `docs/artifacts-protocol.md`).
#[utoipa::path(
    get,
    path = "/discovery",
    params(
        ("repo" = String, Path, description = "Single URL path segment identifying the repo (use %2F for `/` inside names, e.g. `org%2Fproject`)")
    ),
    responses(
        (status = 200, description = "Discovery payload", body = ArtifactDiscoveryResponse, content_type = "application/json"),
        (status = 401, description = "Missing or invalid Bearer token when the deployment requires auth")
    ),
    tag = ARTIFACTS_TAG
)]
pub async fn discovery(
    State(state): State<MonoApiServiceState>,
    OptionalSessionUser(user): OptionalSessionUser,
    Path(repo): Path<String>,
) -> Result<Json<ArtifactDiscoveryResponse>, ApiError> {
    let repo = validate_artifact_repo(&repo)?;
    authorize_artifacts_read(&state, user.as_ref(), &repo)?;
    Ok(Json(state.storage.artifact_service.discovery_response()))
}

/// List committed artifact sets for a repo (paginated).
#[utoipa::path(
    get,
    path = "/sets",
    params(
        ("repo" = String, Path, description = "Single URL path segment identifying the repo (use %2F for `/` inside names, e.g. `org%2Fproject`)"),
        ("namespace" = String, Query, description = "Artifact namespace"),
        ("object_type" = ArtifactObjectType, Query, description = "Object type label"),
        ("limit" = Option<u32>, Query, description = "Page size"),
        ("cursor" = Option<String>, Query, description = "Pagination cursor"),
        ("run_id" = Option<String>, Query, description = "Filter metadata.run_id"),
        ("commit_sha" = Option<String>, Query, description = "Filter metadata.commit_sha")
    ),
    responses(
        (status = 200, description = "Paged sets", body = ArtifactListSetsResponse, content_type = "application/json"),
        (status = 400, description = "Invalid cursor", content_type = "application/json"),
        (status = 500, description = "Database error", content_type = "application/json")
    ),
    tag = ARTIFACTS_TAG
)]
pub async fn list_artifact_sets(
    State(state): State<MonoApiServiceState>,
    OptionalSessionUser(user): OptionalSessionUser,
    Path(repo): Path<String>,
    Query(q): Query<ListArtifactSetsQuery>,
) -> Result<Json<ArtifactListSetsResponse>, ApiError> {
    let repo = validate_artifact_repo(&repo)?;
    authorize_artifacts_read(&state, user.as_ref(), &repo)?;
    let body = state
        .storage
        .artifact_service
        .list_artifact_sets(&repo.db_key, &q)
        .await
        .map_err(mega_to_api)?;
    Ok(Json(body))
}

/// Get one artifact set manifest (metadata + files).
#[utoipa::path(
    get,
    path = "/sets/{artifact_set_id}",
    params(
        ("repo" = String, Path, description = "Single URL path segment identifying the repo (use %2F for `/` inside names, e.g. `org%2Fproject`)"),
        ("artifact_set_id" = String, Path, description = "Client commit idempotency key for the set"),
        ("namespace" = String, Query, description = "Artifact namespace"),
        ("object_type" = ArtifactObjectType, Query, description = "Object type label")
    ),
    responses(
        (status = 200, description = "Set detail", body = ArtifactSetDetailResponse, content_type = "application/json"),
        (status = 404, description = "Set not found", content_type = "application/json"),
        (status = 500, description = "Database error", content_type = "application/json")
    ),
    tag = ARTIFACTS_TAG
)]
pub async fn get_artifact_set(
    State(state): State<MonoApiServiceState>,
    OptionalSessionUser(user): OptionalSessionUser,
    Path((repo, artifact_set_id)): Path<(String, String)>,
    Query(q): Query<GetArtifactSetQuery>,
) -> Result<Json<ArtifactSetDetailResponse>, ApiError> {
    let repo = validate_artifact_repo(&repo)?;
    authorize_artifacts_read(&state, user.as_ref(), &repo)?;
    let body = state
        .storage
        .artifact_service
        .get_artifact_set_detail(&repo.db_key, &artifact_set_id, &q)
        .await
        .map_err(mega_to_api)?;
    Ok(Json(body))
}

/// Resolve latest committed file row by logical path and optional metadata filters.
#[utoipa::path(
    get,
    path = "/resolve-file",
    params(
        ("repo" = String, Path, description = "Single URL path segment identifying the repo (use %2F for `/` inside names, e.g. `org%2Fproject`)"),
        ("namespace" = String, Query, description = "Artifact namespace"),
        ("object_type" = ArtifactObjectType, Query, description = "Object type label"),
        ("path" = String, Query, description = "Logical artifact path"),
        ("run_id" = Option<String>, Query, description = "Filter metadata.run_id"),
        ("commit_sha" = Option<String>, Query, description = "Filter metadata.commit_sha")
    ),
    responses(
        (status = 200, description = "Resolved file row", body = ArtifactResolveFileResponse, content_type = "application/json"),
        (status = 404, description = "No matching file", content_type = "application/json"),
        (status = 500, description = "Database error", content_type = "application/json")
    ),
    tag = ARTIFACTS_TAG
)]
pub async fn resolve_artifact_file(
    State(state): State<MonoApiServiceState>,
    OptionalSessionUser(user): OptionalSessionUser,
    Path(repo): Path<String>,
    Query(q): Query<ResolveArtifactFileQuery>,
) -> Result<Json<ArtifactResolveFileResponse>, ApiError> {
    let repo = validate_artifact_repo(&repo)?;
    authorize_artifacts_read(&state, user.as_ref(), &repo)?;
    let body = state
        .storage
        .artifact_service
        .resolve_artifact_file(&repo.db_key, &q)
        .await
        .map_err(mega_to_api)?;
    Ok(Json(body))
}

/// Download object bytes, redirect to signed URL, or return a JSON download link (see protocol §8.7.4).
#[utoipa::path(
    get,
    path = "/objects/{oid}",
    params(
        ("repo" = String, Path, description = "Single URL path segment identifying the repo (use %2F for `/` inside names, e.g. `org%2Fproject`)"),
        ("oid" = String, Path, description = "Artifact object id (UUID string per RFC 4122)"),
        ("mode" = Option<String>, Query, description = "Use `link` for JSON `actions.download` when presigned GET is supported; omit for 302 or proxied bytes")
    ),
    responses(
        (status = 200, description = "Object bytes", content_type = "application/octet-stream"),
        (status = 200, description = "Download link wrapper", body = ArtifactObjectReadResponse, content_type = "application/json"),
        (status = 206, description = "Partial content (Range)", content_type = "application/octet-stream"),
        (status = 302, description = "Redirect to signed GET URL"),
        (status = 304, description = "Not modified (If-None-Match)"),
        (status = 400, description = "Bad query (e.g. mode=link without presign support)", content_type = "application/json"),
        (status = 404, description = "Object not available for this repo", content_type = "application/json"),
        (status = 416, description = "Range not satisfiable", content_type = "application/json"),
        (status = 500, description = "Storage or database error", content_type = "application/json")
    ),
    tag = ARTIFACTS_TAG
)]
pub async fn download_object(
    State(state): State<MonoApiServiceState>,
    OptionalSessionUser(user): OptionalSessionUser,
    Path((repo, oid)): Path<(String, String)>,
    Query(q): Query<DownloadArtifactObjectQuery>,
    headers: HeaderMap,
) -> Result<Response, ApiError> {
    let repo = validate_artifact_repo(&repo)?;
    authorize_artifacts_read(&state, user.as_ref(), &repo)?;
    let svc = &state.storage.artifact_service;

    let model = svc
        .artifact_object_model_for_committed_repo_download(&repo.db_key, &oid)
        .await
        .map_err(mega_to_api)?;

    let etag = ArtifactService::weak_etag_for_oid_size(&model.oid, model.size_bytes);
    let range_hdr = headers.get(header::RANGE).and_then(|v| v.to_str().ok());

    if range_hdr.is_none()
        && let Some(inm) = headers.get(header::IF_NONE_MATCH)
        && inm.to_str().ok().map(str::trim) == Some(etag.trim())
    {
        return Response::builder()
            .status(StatusCode::NOT_MODIFIED)
            .header(header::ETAG, &etag)
            .body(Body::empty())
            .map_err(ApiError::internal);
    }

    if q.mode.as_deref() == Some("link") && !svc.supports_artifact_presigned_urls() {
        return Err(ApiError::bad_request(anyhow::anyhow!(
            "mode=link requires presigned URL support (S3/GCS); omit mode for server-proxied download"
        )));
    }

    let presign_ttl = Duration::from_secs(ARTIFACT_PRESIGN_URL_TTL_SECS);
    let signed_get = svc
        .artifact_object_signed_get_url(&oid, presign_ttl)
        .await
        .map_err(mega_to_api)?;

    if let Some(url) = signed_get {
        if q.mode.as_deref() == Some("link") {
            let expires_at = (Utc::now()
                + chrono::Duration::seconds(ARTIFACT_PRESIGN_URL_TTL_SECS as i64))
            .to_rfc3339_opts(chrono::SecondsFormat::Millis, true);
            let body = ArtifactObjectReadResponse {
                actions: ArtifactObjectReadActions {
                    download: ArtifactLink {
                        href: url,
                        header: None,
                        expires_at: Some(expires_at),
                    },
                },
            };
            return Ok(Json(body).into_response());
        }
        return Response::builder()
            .status(StatusCode::FOUND)
            .header(header::LOCATION, url)
            .body(Body::empty())
            .map_err(ApiError::internal);
    }

    let len = model.size_bytes.max(0) as u64;
    let range_parsed = match ArtifactService::parse_artifact_object_range(range_hdr, len) {
        Ok(v) => v,
        Err(e) => {
            let msg = e.to_string();
            if msg.contains("[code:416]") {
                return Response::builder()
                    .status(StatusCode::RANGE_NOT_SATISFIABLE)
                    .header(header::CONTENT_RANGE, format!("bytes */{len}"))
                    .body(Body::empty())
                    .map_err(ApiError::internal);
            }
            return Err(mega_to_api(e));
        }
    };

    let content_type = model
        .content_type
        .as_deref()
        .unwrap_or("application/octet-stream");

    match range_parsed {
        None => {
            let stream = svc
                .get_artifact_object_byte_stream(&oid)
                .await
                .map_err(mega_to_api)?;
            let mapped = stream.map(|r| r.map_err(std::io::Error::other));
            Response::builder()
                .status(StatusCode::OK)
                .header(header::CONTENT_TYPE, content_type)
                .header(header::CONTENT_LENGTH, model.size_bytes.to_string())
                .header(header::ETAG, &etag)
                .body(Body::from_stream(mapped))
                .map_err(ApiError::internal)
        }
        Some((start, end_exclusive)) => {
            let stream = svc
                .get_artifact_object_range_byte_stream(&oid, start, end_exclusive)
                .await
                .map_err(mega_to_api)?;
            let mapped = stream.map(|r| r.map_err(std::io::Error::other));
            let range_len = end_exclusive.saturating_sub(start);
            let last = end_exclusive.saturating_sub(1);
            let content_range = format!("bytes {start}-{last}/{len}");
            Response::builder()
                .status(StatusCode::PARTIAL_CONTENT)
                .header(header::CONTENT_TYPE, content_type)
                .header(header::CONTENT_LENGTH, range_len.to_string())
                .header(header::CONTENT_RANGE, content_range)
                .header(header::ETAG, &etag)
                .body(Body::from_stream(mapped))
                .map_err(ApiError::internal)
        }
    }
}

/// `HEAD .../objects/{oid}` — metadata only (protocol §8.7.4 optional).
#[utoipa::path(
    head,
    path = "/objects/{oid}",
    params(
        ("repo" = String, Path, description = "Single URL path segment identifying the repo (use %2F for `/` inside names, e.g. `org%2Fproject`)"),
        ("oid" = String, Path, description = "Artifact object id (UUID string per RFC 4122)")
    ),
    responses(
        (status = 200, description = "Headers only", content_type = "application/octet-stream"),
        (status = 404, description = "Object not available for this repo", content_type = "application/json"),
        (status = 500, description = "Storage or database error", content_type = "application/json")
    ),
    tag = ARTIFACTS_TAG
)]
pub async fn head_artifact_object(
    State(state): State<MonoApiServiceState>,
    OptionalSessionUser(user): OptionalSessionUser,
    Path((repo, oid)): Path<(String, String)>,
) -> Result<Response, ApiError> {
    let repo = validate_artifact_repo(&repo)?;
    authorize_artifacts_read(&state, user.as_ref(), &repo)?;
    let svc = &state.storage.artifact_service;
    let model = svc
        .artifact_object_model_for_committed_repo_download(&repo.db_key, &oid)
        .await
        .map_err(mega_to_api)?;
    let etag = ArtifactService::weak_etag_for_oid_size(&model.oid, model.size_bytes);
    let content_type = model
        .content_type
        .as_deref()
        .unwrap_or("application/octet-stream");
    Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, content_type)
        .header(header::CONTENT_LENGTH, model.size_bytes.to_string())
        .header(header::ETAG, etag)
        .body(Body::empty())
        .map_err(ApiError::internal)
}

/// Batch negotiate repo-scoped artifact uploads.
#[utoipa::path(
    post,
    path = "/batch",
    params(
        ("repo" = String, Path, description = "Single URL path segment identifying the repo (use %2F for `/` inside names, e.g. `org%2Fproject`)")
    ),
    request_body = ArtifactBatchRequest,
    responses(
        (status = 200, description = "Batch response with upload actions", body = ArtifactBatchResponse, content_type = "application/json"),
        (status = 400, description = "Invalid request (namespace, oid, path, size, limits)", content_type = "application/json"),
        (status = 401, description = "Authentication required", content_type = "application/json"),
        (status = 403, description = "Forbidden by path authorization", content_type = "application/json"),
        (status = 500, description = "Database error", content_type = "application/json")
    ),
    tag = ARTIFACTS_TAG
)]
pub async fn batch(
    State(state): State<MonoApiServiceState>,
    Path(repo): Path<String>,
    headers: HeaderMap,
    MaybeWriteActor(actor): MaybeWriteActor,
    scope: Option<Extension<RequestScope>>,
    Json(req): Json<ArtifactBatchRequest>,
) -> Result<Json<ArtifactBatchResponse>, ApiError> {
    let repo = validate_artifact_repo(&repo)?;
    authorize_artifacts_write(&state, &headers, &repo, actor.as_ref())?;
    authorize_review_artifact_push(&state, actor.as_ref(), &repo, scope.map(|Extension(s)| s))?;
    let body = state
        .storage
        .artifact_service
        .batch_artifacts(&req)
        .await
        .map_err(mega_to_api)?;
    Ok(Json(body))
}

/// Commit an artifact set manifest to make it queryable.
#[utoipa::path(
    post,
    path = "/commit",
    params(
        ("repo" = String, Path, description = "Single URL path segment identifying the repo (use %2F for `/` inside names, e.g. `org%2Fproject`)")
    ),
    request_body = ArtifactCommitRequest,
    responses(
        (status = 200, description = "Commit response (ok or missing_objects)", body = ArtifactCommitResponse, content_type = "application/json"),
        (status = 400, description = "Invalid request or size mismatch", content_type = "application/json"),
        (status = 401, description = "Authentication required", content_type = "application/json"),
        (status = 403, description = "Forbidden by path authorization", content_type = "application/json"),
        (status = 409, description = "artifact_set_id already committed with a different manifest", content_type = "application/json"),
        (status = 500, description = "Database error", content_type = "application/json")
    ),
    tag = ARTIFACTS_TAG
)]
pub async fn commit(
    State(state): State<MonoApiServiceState>,
    Path(repo): Path<String>,
    headers: HeaderMap,
    MaybeWriteActor(actor): MaybeWriteActor,
    scope: Option<Extension<RequestScope>>,
    Json(req): Json<ArtifactCommitRequest>,
) -> Result<Json<ArtifactCommitResponse>, ApiError> {
    let repo = validate_artifact_repo(&repo)?;
    authorize_artifacts_write(&state, &headers, &repo, actor.as_ref())?;
    authorize_review_artifact_push(&state, actor.as_ref(), &repo, scope.map(|Extension(s)| s))?;
    let body = state
        .storage
        .artifact_service
        .commit_artifacts(&repo.db_key, &req)
        .await
        .map_err(mega_to_api)?;
    Ok(Json(body))
}

/// Fallback endpoint to upload object bytes through the Mono server (when signed URLs are unavailable).
#[utoipa::path(
    put,
    path = "/objects/{oid}",
    params(
        ("repo" = String, Path, description = "Single URL path segment identifying the repo (use %2F for `/` inside names, e.g. `org%2Fproject`)"),
        ("oid" = String, Path, description = "Artifact object id (UUID string per RFC 4122)")
    ),
    request_body(content = Vec<u8>, content_type = "application/octet-stream", description = "Object bytes"),
    responses(
        (status = 204, description = "Uploaded (or already exists)"),
        (status = 400, description = "Invalid oid or body", content_type = "application/json"),
        (status = 401, description = "Authentication required", content_type = "application/json"),
        (status = 403, description = "Forbidden by path authorization", content_type = "application/json"),
        (status = 409, description = "Oid exists with a different size", content_type = "application/json"),
        (status = 500, description = "Storage or database error", content_type = "application/json")
    ),
    tag = ARTIFACTS_TAG
)]
pub async fn upload_object_fallback(
    State(state): State<MonoApiServiceState>,
    Path((repo, oid)): Path<(String, String)>,
    headers: HeaderMap,
    MaybeWriteActor(actor): MaybeWriteActor,
    scope: Option<Extension<RequestScope>>,
    req: Request<Body>,
) -> Result<StatusCode, ApiError> {
    let repo = validate_artifact_repo(&repo)?;
    authorize_artifacts_write(&state, &headers, &repo, actor.as_ref())?;
    authorize_review_artifact_push(&state, actor.as_ref(), &repo, scope.map(|Extension(s)| s))?;
    let content_length = req
        .headers()
        .get(header::CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.parse::<usize>().ok());

    let body_bytes: Vec<u8> = req
        .into_body()
        .into_data_stream()
        .try_fold(Vec::new(), |mut acc, chunk| async move {
            acc.extend_from_slice(&chunk);
            Ok(acc)
        })
        .await
        .map_err(ApiError::internal)?;

    if let Some(expected) = content_length
        && expected != body_bytes.len()
    {
        return Err(ApiError::bad_request(anyhow::anyhow!(
            "Content-Length ({expected}) does not match received body size ({})",
            body_bytes.len()
        )));
    }

    state
        .storage
        .artifact_service
        .upload_artifact_object_bytes(&oid, body_bytes)
        .await
        .map_err(mega_to_api)?;
    Ok(StatusCode::NO_CONTENT)
}

#[cfg(test)]
mod tests {
    use utoipa::OpenApi;
    use utoipa_axum::router::OpenApiRouter;

    use super::*;
    use crate::api::api_doc::ApiDoc;

    fn path_list(router: OpenApiRouter<MonoApiServiceState>) -> Vec<String> {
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

    fn assert_artifacts_paths_present(paths: &[String]) {
        for needle in [
            "/repos/{repo}/artifacts/discovery",
            "/repos/{repo}/artifacts/sets",
            "/repos/{repo}/artifacts/sets/{artifact_set_id}",
            "/repos/{repo}/artifacts/resolve-file",
            "/repos/{repo}/artifacts/objects/{oid}",
            "/repos/{repo}/artifacts/batch",
            "/repos/{repo}/artifacts/commit",
        ] {
            assert!(
                paths.iter().any(|p| p == needle),
                "must register {needle}: {paths:?}"
            );
        }
    }

    /// AR-01: the storage-only / trunk router mounts the artifacts protocol.
    #[test]
    fn storage_only_router_registers_artifacts_paths() {
        let paths = path_list(crate::api::api_router::storage_only_routers());
        assert_artifacts_paths_present(&paths);
    }

    /// AR-01 regression: the review router keeps the artifacts paths (they
    /// were already merged there before this plan).
    #[test]
    fn review_router_keeps_artifacts_paths() {
        let paths = path_list(crate::api::api_router::routers());
        assert_artifacts_paths_present(&paths);
    }

    /// AR-01: artifact writes authorize through `authorize_trunk_api_write`
    /// when `git.push_auth` is set — a missing credential is 401, a token
    /// scoped to another repo is 403, and a covering token passes the gate.
    #[tokio::test]
    async fn artifact_writes_call_trunk_write_gate() {
        use std::sync::Arc;

        use axum::{
            body::Body,
            http::{HeaderValue, Request, StatusCode, header::AUTHORIZATION},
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
        config.git.push_auth = Some(PushAuth::Token);
        config.git.push_tokens = vec![PushTokenConfig {
            name: "ar01-ci".to_owned(),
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
                prefix: "ar01-test".to_string(),
            }),
            listen_addr: "http://127.0.0.1:0".to_string(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        };

        let oid = uuid::Uuid::new_v4().to_string();
        let batch_body = || {
            Json(ArtifactBatchRequest {
                namespace: "ar01".to_owned(),
                object_type: ArtifactObjectType::Snapshot,
                intent: crate::contract::api::artifacts::ArtifactIntent::Upload,
                objects: vec![crate::contract::api::artifacts::ArtifactObjectDescriptor {
                    path: "bin/app".to_owned(),
                    oid: oid.clone(),
                    size: 4,
                    content_type: None,
                }],
                metadata: None,
            })
        };

        // Missing credential → 401 on all three write handlers.
        let Err(err) = batch(
            State(state.clone()),
            Path("project".to_owned()),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            batch_body(),
        )
        .await
        else {
            panic!("batch without credential must be rejected");
        };
        assert_eq!(err.into_response().status(), StatusCode::UNAUTHORIZED);

        let commit_req = |namespace: &str| {
            Json(ArtifactCommitRequest {
                namespace: namespace.to_owned(),
                object_type: ArtifactObjectType::Snapshot,
                artifact_set_id: None,
                files: vec![],
                metadata: None,
                expires_in_seconds: None,
            })
        };
        let Err(err) = commit(
            State(state.clone()),
            Path("project".to_owned()),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            commit_req("ar01"),
        )
        .await
        else {
            panic!("commit without credential must be rejected");
        };
        assert_eq!(err.into_response().status(), StatusCode::UNAUTHORIZED);

        let upload_req = || {
            Request::builder()
                .method("PUT")
                .body(Body::from(vec![1_u8, 2, 3, 4]))
                .expect("upload request")
        };
        let Err(err) = upload_object_fallback(
            State(state.clone()),
            Path(("project".to_owned(), oid.clone())),
            HeaderMap::new(),
            MaybeWriteActor(None),
            None,
            upload_req(),
        )
        .await
        else {
            panic!("upload without credential must be rejected");
        };
        assert_eq!(err.into_response().status(), StatusCode::UNAUTHORIZED);

        // Valid token scoped to /project, repo /other → 403.
        let mut headers = HeaderMap::new();
        headers.insert(AUTHORIZATION, HeaderValue::from_static("Bearer secret-ok"));
        let Err(err) = batch(
            State(state.clone()),
            Path("other".to_owned()),
            headers.clone(),
            MaybeWriteActor(None),
            None,
            batch_body(),
        )
        .await
        else {
            panic!("uncovered repo must be rejected");
        };
        assert_eq!(err.into_response().status(), StatusCode::FORBIDDEN);

        // Covering token passes the gate; the batch itself succeeds.
        let result = batch(
            State(state),
            Path("project".to_owned()),
            headers,
            MaybeWriteActor(None),
            None,
            batch_body(),
        )
        .await;
        let Json(body) = result.expect("covered token must pass the write gate");
        assert_eq!(body.objects.len(), 1);
        assert!(!body.objects[0].exists);
    }

    // --- BRH-13: review artifacts write auth & storage-only push_auth=none invariant ---

    fn brh13_collect_files(
        root: &std::path::Path,
    ) -> std::collections::BTreeSet<std::path::PathBuf> {
        let mut files = std::collections::BTreeSet::new();
        let mut stack = vec![root.to_path_buf()];
        while let Some(dir) = stack.pop() {
            let entries = std::fs::read_dir(&dir)
                .unwrap_or_else(|err| panic!("read_dir {} failed: {err}", dir.display()));
            for entry in entries {
                let entry = entry.unwrap_or_else(|err| {
                    panic!("read_dir entry under {} failed: {err}", dir.display())
                });
                let path = entry.path();
                if path.is_dir() {
                    stack.push(path);
                } else {
                    let rel = path.strip_prefix(root).expect("strip_prefix");
                    files.insert(rel.to_path_buf());
                }
            }
        }
        files
    }

    async fn brh13_state(
        push_policy: crate::config::PushPolicy,
        push_auth: Option<crate::config::PushAuth>,
        session_store: crate::api::oauth::api_store::BrowserSessionStore,
    ) -> (tempfile::TempDir, std::path::PathBuf, MonoApiServiceState) {
        use std::sync::Arc;

        use crate::{
            ceres::api_service::cache::GitObjectCache,
            contract::policy::entitystore::SharedEntityStore,
            jupiter::storage::object_storage::build_object_storage,
            orbit_api::factory::{LocalConfig, ObjectStorageBackend, ObjectStorageConfig},
        };

        let temp = tempfile::tempdir().expect("temp dir");
        let object_root = temp.path().join("artifact-objects");
        std::fs::create_dir_all(&object_root).expect("create object_root");

        let mut config = crate::config::testing::isolated_config(temp.path().join("config"));
        config.monorepo.push_policy = push_policy;
        config.git.push_auth = push_auth;
        let mut storage =
            crate::jupiter::tests::test_storage_with_config(temp.path(), config).await;

        let obj_cfg = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::Local,
            local: LocalConfig {
                root_dir: object_root.to_string_lossy().into_owned(),
            },
            ..Default::default()
        };
        let obj_storage = build_object_storage(&obj_cfg)
            .await
            .expect("build local object storage");
        storage.artifact_service =
            ArtifactService::new(storage.mono_storage().base.clone(), obj_storage);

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
                prefix: format!("brh13-{}", uuid::Uuid::new_v4()),
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        };
        (temp, object_root, state)
    }

    fn brh13_batch_payload(oid: &str, size: i64) -> String {
        serde_json::json!({
            "namespace": "brh13",
            "object_type": "snapshot",
            "intent": "upload",
            "objects": [{
                "path": "bin/app",
                "oid": oid,
                "size": size
            }]
        })
        .to_string()
    }

    fn brh13_commit_payload(oid: &str, size: i64) -> String {
        serde_json::json!({
            "namespace": "brh13",
            "object_type": "snapshot",
            "files": [{
                "path": "bin/app",
                "oid": oid,
                "size": size
            }]
        })
        .to_string()
    }

    #[tokio::test]
    async fn review_artifact_writes_reject_anonymous() {
        use tower::ServiceExt;

        use crate::{api::oauth::api_store::BrowserSessionStore, config::PushPolicy};

        let (_temp, _root, state) =
            brh13_state(PushPolicy::Review, None, BrowserSessionStore::Anonymous).await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();

        // 1. Anonymous batch -> 401
        let batch_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/demo/artifacts/batch")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_batch_payload(&oid, 5)))
                    .unwrap(),
            )
            .await
            .expect("batch response");
        assert_eq!(batch_resp.status(), StatusCode::UNAUTHORIZED);

        // 2. Anonymous upload -> 401
        let upload_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/repos/demo/artifacts/objects/{oid}"))
                    .header(header::CONTENT_TYPE, "application/octet-stream")
                    .body(Body::from(b"hello".to_vec()))
                    .unwrap(),
            )
            .await
            .expect("upload response");
        assert_eq!(upload_resp.status(), StatusCode::UNAUTHORIZED);

        // 3. Anonymous commit -> 401
        let commit_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/demo/artifacts/commit")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_commit_payload(&oid, 5)))
                    .unwrap(),
            )
            .await
            .expect("commit response");
        assert_eq!(commit_resp.status(), StatusCode::UNAUTHORIZED);

        // 4. Invalid Bearer token -> 401
        let invalid_bearer = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/demo/artifacts/batch")
                    .header(header::CONTENT_TYPE, "application/json")
                    .header(header::AUTHORIZATION, "Bearer bot_invalid_token")
                    .body(Body::from(brh13_batch_payload(&oid, 5)))
                    .unwrap(),
            )
            .await
            .expect("invalid bearer batch response");
        assert_eq!(invalid_bearer.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn review_artifact_rejection_keeps_sets() {
        use sea_orm::{EntityTrait, PaginatorTrait};
        use tower::ServiceExt;

        use crate::{
            api::oauth::api_store::BrowserSessionStore,
            callisto::{artifact_objects, artifact_sets},
            config::PushPolicy,
            jupiter::storage::base_storage::StorageConnector,
        };

        let (_temp, _root, state) =
            brh13_state(PushPolicy::Review, None, BrowserSessionStore::Anonymous).await;
        let oid = uuid::Uuid::new_v4().to_string();

        let count_rows = || async {
            let mono = state.storage.mono_storage();
            let conn = mono.get_connection();
            let sets = artifact_sets::Entity::find()
                .count(conn)
                .await
                .expect("count artifact_sets");
            let objects = artifact_objects::Entity::find()
                .count(conn)
                .await
                .expect("count artifact_objects");
            (sets, objects)
        };
        let before = count_rows().await;

        let (router, _) = routers().with_state(state.clone()).split_for_parts();
        let r1 = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/demo/artifacts/batch")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_batch_payload(&oid, 5)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r1.status(), StatusCode::UNAUTHORIZED);

        let r2 = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/repos/demo/artifacts/objects/{oid}"))
                    .header(header::CONTENT_TYPE, "application/octet-stream")
                    .body(Body::from(b"hello".to_vec()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r2.status(), StatusCode::UNAUTHORIZED);

        let r3 = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/demo/artifacts/commit")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_commit_payload(&oid, 5)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r3.status(), StatusCode::UNAUTHORIZED);

        assert_eq!(
            count_rows().await,
            before,
            "rejected anonymous artifact writes must leave artifact_sets and artifact_objects unchanged"
        );
    }

    #[tokio::test]
    async fn review_artifact_rejection_keeps_objects() {
        use tower::ServiceExt;

        use crate::{
            api::oauth::{
                api_store::{BrowserSessionStore, FixedUserSessionStore},
                model::LoginUser,
            },
            config::PushPolicy,
        };

        // Positive witness: authenticated upload writes an object into local object_root.
        let (_temp, object_root, mut state) = brh13_state(
            PushPolicy::Review,
            None,
            BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: LoginUser {
                    username: "alice".to_owned(),
                    ..Default::default()
                },
            }),
        )
        .await;
        let witness_oid = uuid::Uuid::new_v4().to_string();
        let (authed_router, _) = routers().with_state(state.clone()).split_for_parts();
        let witness_resp = authed_router
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/repos/demo/artifacts/objects/{witness_oid}"))
                    .header(header::COOKIE, "better-auth.session_token=alice")
                    .header(header::CONTENT_TYPE, "application/octet-stream")
                    .body(Body::from(b"witness-bytes".to_vec()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(witness_resp.status(), StatusCode::NO_CONTENT);

        let files_before = brh13_collect_files(&object_root);
        assert!(
            !files_before.is_empty(),
            "positive witness: authenticated artifact upload must write into {}",
            object_root.display()
        );

        // Switch to anonymous session store sharing the exact same storage/object_root.
        state.session_store = BrowserSessionStore::Anonymous;
        let rejected_oid = uuid::Uuid::new_v4().to_string();
        let (anon_router, _) = routers().with_state(state).split_for_parts();
        let rejected_resp = anon_router
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/repos/demo/artifacts/objects/{rejected_oid}"))
                    .header(header::CONTENT_TYPE, "application/octet-stream")
                    .body(Body::from(b"rejected-artifact-bytes".to_vec()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(rejected_resp.status(), StatusCode::UNAUTHORIZED);

        let files_after = brh13_collect_files(&object_root);
        assert_eq!(
            files_after, files_before,
            "rejected anonymous artifact upload must write zero new objects to object storage"
        );
    }

    #[tokio::test]
    async fn review_artifact_flow_with_session() {
        use axum::body::to_bytes;
        use tower::ServiceExt;

        use crate::{
            api::oauth::{
                api_store::{BrowserSessionStore, FixedUserSessionStore},
                model::LoginUser,
            },
            config::PushPolicy,
        };

        let (_temp, _root, state) = brh13_state(
            PushPolicy::Review,
            None,
            BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: LoginUser {
                    username: "alice".to_owned(),
                    ..Default::default()
                },
            }),
        )
        .await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let payload = b"brh13-review-artifact-payload";

        let batch_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/demo/artifacts/batch")
                    .header(header::COOKIE, "better-auth.session_token=alice")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_batch_payload(&oid, payload.len() as i64)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(batch_resp.status(), StatusCode::OK);

        let upload_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/repos/demo/artifacts/objects/{oid}"))
                    .header(header::COOKIE, "better-auth.session_token=alice")
                    .header(header::CONTENT_TYPE, "application/octet-stream")
                    .body(Body::from(payload.to_vec()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(upload_resp.status(), StatusCode::NO_CONTENT);

        let commit_resp = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/demo/artifacts/commit")
                    .header(header::COOKIE, "better-auth.session_token=alice")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_commit_payload(&oid, payload.len() as i64)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(commit_resp.status(), StatusCode::OK);
        let body = to_bytes(commit_resp.into_body(), 64 * 1024).await.unwrap();
        let parsed: ArtifactCommitResponse = serde_json::from_slice(&body).expect("commit JSON");
        assert_eq!(parsed.status, "ok");
        assert!(parsed.missing_objects.is_empty());
        assert!(!parsed.artifact_set_id.is_empty());
    }

    #[tokio::test]
    async fn artifacts_push_auth_none_allows_anonymous_writes() {
        use axum::body::to_bytes;
        use tower::ServiceExt;

        use crate::{
            api::oauth::api_store::BrowserSessionStore,
            config::{PushAuth, PushPolicy},
        };

        let (_temp, _root, state) = brh13_state(
            PushPolicy::Trunk,
            Some(PushAuth::None),
            BrowserSessionStore::Anonymous,
        )
        .await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let payload = b"brh13-trunk-anon-artifact";

        let batch_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/demo/artifacts/batch")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_batch_payload(&oid, payload.len() as i64)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(batch_resp.status(), StatusCode::OK);

        let upload_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/repos/demo/artifacts/objects/{oid}"))
                    .header(header::CONTENT_TYPE, "application/octet-stream")
                    .body(Body::from(payload.to_vec()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(upload_resp.status(), StatusCode::NO_CONTENT);

        let commit_resp = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/demo/artifacts/commit")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_commit_payload(&oid, payload.len() as i64)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(commit_resp.status(), StatusCode::OK);
        let body = to_bytes(commit_resp.into_body(), 64 * 1024).await.unwrap();
        let parsed: ArtifactCommitResponse = serde_json::from_slice(&body).expect("commit JSON");
        assert_eq!(parsed.status, "ok");
        assert!(parsed.missing_objects.is_empty());
        assert!(!parsed.artifact_set_id.is_empty());
    }

    #[test]
    fn repo_single_decode_preserves_db_key() {
        // After Axum single-decodes `org%2Fproject`, handler receives `"org/project"`.
        let validated = validate_artifact_repo("org/project").expect("valid repo");
        assert_eq!(validated.db_key, "org/project");
        assert!(!validated.db_key.starts_with('/'));
    }

    #[test]
    fn repo_single_decode_maps_cedar_path() {
        let validated = validate_artifact_repo("org/project").expect("valid repo");
        assert_eq!(validated.cedar_path, "/org/project");
    }

    #[tokio::test]
    async fn repo_rejects_double_encoded_and_traversal_400() {
        use tower::ServiceExt;

        use crate::{
            api::oauth::{
                api_store::{BrowserSessionStore, FixedUserSessionStore},
                model::LoginUser,
            },
            config::PushPolicy,
        };

        let (_temp, _root, state) = brh13_state(
            PushPolicy::Review,
            None,
            BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: LoginUser {
                    username: "alice".to_owned(),
                    ..Default::default()
                },
            }),
        )
        .await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();

        // Double-encoded slash (%252F), double-encoded dot-dot (%252e%252e), single-encoded traversal (..%2F)
        for bad_segment in [
            "org%252Fproject",
            "org%2F..%2Fsecret",
            "..%2Fsecret",
            "org%2F.%2Fproject",
            "org%252e%252e%252Fsecret",
        ] {
            let resp = router
                .clone()
                .oneshot(
                    Request::builder()
                        .method("POST")
                        .uri(format!("/repos/{bad_segment}/artifacts/batch"))
                        .header(header::COOKIE, "better-auth.session_token=alice")
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(brh13_batch_payload(&oid, 4)))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                resp.status(),
                StatusCode::BAD_REQUEST,
                "expected 400 for {bad_segment}"
            );
        }
    }

    #[tokio::test]
    async fn repo_rejects_empty_segment_and_invalid_utf8_400() {
        use tower::ServiceExt;

        use crate::{
            api::oauth::{
                api_store::{BrowserSessionStore, FixedUserSessionStore},
                model::LoginUser,
            },
            config::PushPolicy,
        };

        let (_temp, _root, state) = brh13_state(
            PushPolicy::Review,
            None,
            BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: LoginUser {
                    username: "alice".to_owned(),
                    ..Default::default()
                },
            }),
        )
        .await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();

        for bad_segment in [
            "org%2F%2Fproject",
            "%2Forg%2Fproject",
            "org%2Fproject%2F",
            "%FF",
            "org%2F%FEproject",
        ] {
            let resp = router
                .clone()
                .oneshot(
                    Request::builder()
                        .method("POST")
                        .uri(format!("/repos/{bad_segment}/artifacts/batch"))
                        .header(header::COOKIE, "better-auth.session_token=alice")
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(brh13_batch_payload(&oid, 4)))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                resp.status(),
                StatusCode::BAD_REQUEST,
                "expected 400 for {bad_segment}"
            );
        }
    }

    #[tokio::test]
    async fn upload_fallback_400_aborts_before_body_read() {
        use std::{
            pin::Pin,
            sync::{
                Arc,
                atomic::{AtomicBool, Ordering},
            },
            task::{Context, Poll},
        };

        use bytes::Bytes;
        use futures::Stream;
        use tower::ServiceExt;

        use crate::{
            api::oauth::{
                api_store::{BrowserSessionStore, FixedUserSessionStore},
                model::LoginUser,
            },
            config::PushPolicy,
        };

        struct SpyStream {
            polled: Arc<AtomicBool>,
        }
        impl Stream for SpyStream {
            type Item = Result<Bytes, std::io::Error>;
            fn poll_next(self: Pin<&mut Self>, _cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
                self.polled.store(true, Ordering::SeqCst);
                Poll::Ready(Some(Ok(Bytes::from_static(b"should-not-be-read"))))
            }
        }

        let (_temp, _root, state) = brh13_state(
            PushPolicy::Review,
            None,
            BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: LoginUser {
                    username: "alice".to_owned(),
                    ..Default::default()
                },
            }),
        )
        .await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let polled = Arc::new(AtomicBool::new(false));
        let body = Body::from_stream(SpyStream {
            polled: Arc::clone(&polled),
        });

        let resp = router
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/repos/org%252Fproject/artifacts/objects/{oid}"))
                    .header(header::COOKIE, "better-auth.session_token=alice")
                    .header(header::CONTENT_TYPE, "application/octet-stream")
                    .body(body)
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        assert!(
            !polled.load(Ordering::SeqCst),
            "400 invalid repo must abort before reading request body"
        );
    }

    #[tokio::test]
    async fn artifacts_trunk_valid_single_decode_regression() {
        use axum::body::to_bytes;
        use tower::ServiceExt;

        use crate::{
            api::oauth::api_store::BrowserSessionStore,
            config::{PushAuth, PushPolicy, PushTokenConfig},
        };

        // 1. push_auth = token with single-encoded org%2Fproject
        let (_temp, _root, mut state) = brh13_state(
            PushPolicy::Trunk,
            Some(PushAuth::Token),
            BrowserSessionStore::Anonymous,
        )
        .await;
        let mut cfg = (*state.storage.config()).clone();
        cfg.git.push_tokens = vec![PushTokenConfig {
            name: "cps05-ci".to_owned(),
            token: "cps05-secret".to_owned(),
            paths: Some(vec!["/org/project".to_owned()]),
        }];
        let cfg = std::sync::Arc::new(cfg);
        state.storage.config_handle = crate::config::reload::ConfigHandle::from_arc(cfg.clone());
        state.storage.config = cfg;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let payload = b"cps05-trunk-token-payload";

        let batch_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/org%2Fproject/artifacts/batch")
                    .header(header::AUTHORIZATION, "Bearer cps05-secret")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_batch_payload(&oid, payload.len() as i64)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(batch_resp.status(), StatusCode::OK);

        // Double-encoded repo under trunk returns 400
        let bad_resp = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/org%252Fproject/artifacts/batch")
                    .header(header::AUTHORIZATION, "Bearer cps05-secret")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_batch_payload(&oid, payload.len() as i64)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(bad_resp.status(), StatusCode::BAD_REQUEST);

        // 2. push_auth = none with single-encoded org%2Fproject
        let (_temp2, _root2, state2) = brh13_state(
            PushPolicy::Trunk,
            Some(PushAuth::None),
            BrowserSessionStore::Anonymous,
        )
        .await;
        let (router2, _) = routers().with_state(state2).split_for_parts();
        let oid2 = uuid::Uuid::new_v4().to_string();
        let resp = router2
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/org%2Fproject/artifacts/batch")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_batch_payload(&oid2, payload.len() as i64)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let bytes = to_bytes(resp.into_body(), 64 * 1024).await.unwrap();
        assert!(!bytes.is_empty());
    }

    #[tokio::test]
    async fn artifacts_off_roundtrip_readback_without_leading_slash() {
        use axum::body::to_bytes;
        use sea_orm::{ConnectionTrait, Statement};
        use tower::ServiceExt;

        use crate::{
            api::oauth::{
                api_store::{BrowserSessionStore, FixedUserSessionStore},
                model::LoginUser,
            },
            config::PushPolicy,
            jupiter::storage::base_storage::StorageConnector,
        };

        let (_temp, _root, state) = brh13_state(
            PushPolicy::Review,
            None,
            BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: LoginUser {
                    username: "alice".to_owned(),
                    ..Default::default()
                },
            }),
        )
        .await;
        let (router, _) = routers().with_state(state.clone()).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let payload = b"cps05-roundtrip-payload";

        let batch_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/org%2Fproject/artifacts/batch")
                    .header(header::COOKIE, "better-auth.session_token=alice")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_batch_payload(&oid, payload.len() as i64)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(batch_resp.status(), StatusCode::OK);

        let upload_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/repos/org%2Fproject/artifacts/objects/{oid}"))
                    .header(header::COOKIE, "better-auth.session_token=alice")
                    .header(header::CONTENT_TYPE, "application/octet-stream")
                    .body(Body::from(payload.to_vec()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(upload_resp.status(), StatusCode::NO_CONTENT);

        let commit_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/org%2Fproject/artifacts/commit")
                    .header(header::COOKIE, "better-auth.session_token=alice")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_commit_payload(&oid, payload.len() as i64)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(commit_resp.status(), StatusCode::OK);
        let commit_body = to_bytes(commit_resp.into_body(), 64 * 1024).await.unwrap();
        let committed: ArtifactCommitResponse =
            serde_json::from_slice(&commit_body).expect("commit JSON");
        assert_eq!(committed.status, "ok");

        // Verify persisted artifact_sets.repo has NO leading '/'
        let stg = state.storage.cl_storage();
        let row = stg
            .get_connection()
            .query_one_raw(Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                format!(
                    "SELECT repo FROM artifact_sets WHERE artifact_set_id = '{}'",
                    committed.artifact_set_id
                ),
            ))
            .await
            .expect("query artifact_sets")
            .expect("artifact_set row");
        let stored_repo: String = row.try_get_by_index(0).expect("repo string");
        assert_eq!(stored_repo, "org/project");

        // Read back through existing GET /sets and GET /sets/{id} using org%2Fproject
        let list_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("GET")
                    .uri("/repos/org%2Fproject/artifacts/sets?namespace=brh13&object_type=snapshot")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(list_resp.status(), StatusCode::OK);
        let list_bytes = to_bytes(list_resp.into_body(), 64 * 1024).await.unwrap();
        let listed: ArtifactListSetsResponse =
            serde_json::from_slice(&list_bytes).expect("list JSON");
        assert!(
            listed
                .sets
                .iter()
                .any(|s| s.artifact_set_id == committed.artifact_set_id),
            "committed set must be readable via GET /sets"
        );

        let detail_resp = router
            .oneshot(
                Request::builder()
                    .method("GET")
                    .uri(format!(
                        "/repos/org%2Fproject/artifacts/sets/{}?namespace=brh13&object_type=snapshot",
                        committed.artifact_set_id
                    ))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(detail_resp.status(), StatusCode::OK);
    }

    // --- CPS-18: batch review write route Cedar PushRepo ---

    fn artifacts_cedar_acl_json() -> String {
        serde_json::json!({
            "users": {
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

    async fn review_artifacts_cedar_state(
        enforcement: &str,
        username: Option<&str>,
    ) -> (tempfile::TempDir, std::path::PathBuf, MonoApiServiceState) {
        use std::sync::Arc;

        use crate::{
            api::oauth::api_store::{BrowserSessionStore, FixedUserSessionStore},
            config::PushPolicy,
        };

        let session_store = match username {
            Some(name) => BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: LoginUser {
                    username: name.to_owned(),
                    ..Default::default()
                },
            }),
            None => BrowserSessionStore::Anonymous,
        };
        let (temp, root, mut state) = brh13_state(PushPolicy::Review, None, session_store).await;
        let mut cfg = (*state.storage.config()).clone();
        cfg.cedar.enforcement = enforcement.to_owned();
        let cfg = Arc::new(cfg);
        state.storage.config_handle = crate::config::reload::ConfigHandle::from_arc(cfg.clone());
        state.storage.config = cfg;
        state
            .entity_store
            .ensure(&artifacts_cedar_acl_json())
            .expect("ensure artifacts ACL snapshot");
        (temp, root, state)
    }

    async fn capture_artifacts_warn_logs_async<F, Fut, T>(f: F) -> (T, String)
    where
        F: FnOnce() -> Fut,
        Fut: std::future::Future<Output = T>,
    {
        use std::sync::{Arc, Mutex};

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

    #[tokio::test]
    async fn batch_cedar_enforce_denies_unauthorized_403() {
        use tower::ServiceExt;

        let oid = uuid::Uuid::new_v4().to_string();
        for username in ["root-reader", "other-maint"] {
            let (_temp, _root, state) =
                review_artifacts_cedar_state("enforce", Some(username)).await;
            let (router, _) = routers().with_state(state).split_for_parts();
            let resp = router
                .oneshot(
                    Request::builder()
                        .method("POST")
                        .uri("/repos/org%2Fproject/artifacts/batch")
                        .header(
                            header::COOKIE,
                            format!("better-auth.session_token={username}"),
                        )
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(brh13_batch_payload(&oid, 16)))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                resp.status(),
                StatusCode::FORBIDDEN,
                "unauthorized principal {username} must get 403 on batch"
            );
        }
    }

    #[tokio::test]
    async fn batch_cedar_enforce_403_zero_db_effect() {
        use sea_orm::{ConnectionTrait, Statement};
        use tower::ServiceExt;

        use crate::jupiter::storage::base_storage::StorageConnector;

        let (_temp, _root, state) =
            review_artifacts_cedar_state("enforce", Some("root-reader")).await;
        let conn = state.storage.cl_storage().get_connection().clone();
        let count_rows = |table: &str| {
            let conn = conn.clone();
            let sql = format!("SELECT COUNT(*) FROM {table}");
            async move {
                let row = conn
                    .query_one_raw(Statement::from_string(
                        sea_orm::DatabaseBackend::Postgres,
                        sql,
                    ))
                    .await
                    .expect("count query")
                    .expect("count row");
                row.try_get_by_index::<i64>(0).expect("i64 count")
            }
        };
        let objects_before = count_rows("artifact_objects").await;
        let sets_before = count_rows("artifact_sets").await;

        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let resp = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/org%2Fproject/artifacts/batch")
                    .header(header::COOKIE, "better-auth.session_token=root-reader")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_batch_payload(&oid, 16)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        assert_eq!(count_rows("artifact_objects").await, objects_before);
        assert_eq!(count_rows("artifact_sets").await, sets_before);
    }

    #[tokio::test]
    async fn batch_cedar_enforce_allows_maintainer() {
        use tower::ServiceExt;

        let oid = uuid::Uuid::new_v4().to_string();
        for username in ["proj-maint", "org-maint"] {
            let (_temp, _root, state) =
                review_artifacts_cedar_state("enforce", Some(username)).await;
            let (router, _) = routers().with_state(state).split_for_parts();
            let resp = router
                .oneshot(
                    Request::builder()
                        .method("POST")
                        .uri("/repos/org%2Fproject/artifacts/batch")
                        .header(
                            header::COOKIE,
                            format!("better-auth.session_token={username}"),
                        )
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(brh13_batch_payload(&oid, 16)))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                resp.status(),
                StatusCode::OK,
                "maintainer/ancestor {username} must be allowed on batch"
            );
        }
    }

    #[tokio::test]
    async fn batch_cedar_off_allows() {
        use tower::ServiceExt;

        let (_temp, _root, state) = review_artifacts_cedar_state("off", Some("root-reader")).await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let resp = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/org%2Fproject/artifacts/batch")
                    .header(header::COOKIE, "better-auth.session_token=root-reader")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_batch_payload(&oid, 16)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn batch_cedar_shadow_reader_allows() {
        use tower::ServiceExt;

        let (_temp, _root, state) =
            review_artifacts_cedar_state("shadow", Some("root-reader")).await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let (resp, logs) = capture_artifacts_warn_logs_async(|| async {
            router
                .oneshot(
                    Request::builder()
                        .method("POST")
                        .uri("/repos/org%2Fproject/artifacts/batch")
                        .header(header::COOKIE, "better-auth.session_token=root-reader")
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(brh13_batch_payload(&oid, 16)))
                        .unwrap(),
                )
                .await
                .unwrap()
        })
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
        assert!(
            logs.contains("authz_would_deny"),
            "shadow batch for reader must emit authz_would_deny, got: {logs}"
        );
    }

    #[tokio::test]
    async fn batch_unauth_401() {
        use tower::ServiceExt;

        let (_temp, _root, state) = review_artifacts_cedar_state("enforce", None).await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let resp = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/org%2Fproject/artifacts/batch")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_batch_payload(&oid, 16)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }

    // --- CPS-23: upload_object_fallback review write route Cedar PushRepo ---

    fn spy_body_stream() -> (std::sync::Arc<std::sync::atomic::AtomicBool>, Body) {
        use std::{
            pin::Pin,
            sync::{
                Arc,
                atomic::{AtomicBool, Ordering},
            },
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
                Poll::Ready(Some(Ok(Bytes::from_static(b"should-not-be-read"))))
            }
        }

        let polled = Arc::new(AtomicBool::new(false));
        let body = Body::from_stream(SpyStream {
            polled: Arc::clone(&polled),
        });
        (polled, body)
    }

    #[tokio::test]
    async fn upload_fallback_cedar_403_aborts_before_body_read() {
        use std::sync::atomic::Ordering;

        use tower::ServiceExt;

        let oid = uuid::Uuid::new_v4().to_string();
        for username in ["root-reader", "other-maint"] {
            let (_temp, _root, state) =
                review_artifacts_cedar_state("enforce", Some(username)).await;
            let (router, _) = routers().with_state(state).split_for_parts();
            let (polled, body) = spy_body_stream();
            let resp = router
                .oneshot(
                    Request::builder()
                        .method("PUT")
                        .uri(format!("/repos/org%2Fproject/artifacts/objects/{oid}"))
                        .header(
                            header::COOKIE,
                            format!("better-auth.session_token={username}"),
                        )
                        .header(header::CONTENT_TYPE, "application/octet-stream")
                        .body(body)
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                resp.status(),
                StatusCode::FORBIDDEN,
                "unauthorized principal {username} must get 403 on upload_object_fallback"
            );
            assert!(
                !polled.load(Ordering::SeqCst),
                "403 for {username} must abort before polling request body stream"
            );
        }
    }

    #[tokio::test]
    async fn upload_fallback_cedar_403_zero_object_store_write() {
        use tower::ServiceExt;

        let (_temp, root, state) =
            review_artifacts_cedar_state("enforce", Some("root-reader")).await;
        let files_before = brh13_collect_files(&root);
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let resp = router
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/repos/org%2Fproject/artifacts/objects/{oid}"))
                    .header(header::COOKIE, "better-auth.session_token=root-reader")
                    .header(header::CONTENT_TYPE, "application/octet-stream")
                    .body(Body::from(b"forbidden-bytes".to_vec()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        assert_eq!(brh13_collect_files(&root), files_before);
    }

    #[tokio::test]
    async fn upload_fallback_cedar_allows_maintainer() {
        use tower::ServiceExt;

        for username in ["proj-maint", "org-maint"] {
            let (_temp, root, state) =
                review_artifacts_cedar_state("enforce", Some(username)).await;
            let (router, _) = routers().with_state(state).split_for_parts();
            let oid = uuid::Uuid::new_v4().to_string();
            let resp = router
                .oneshot(
                    Request::builder()
                        .method("PUT")
                        .uri(format!("/repos/org%2Fproject/artifacts/objects/{oid}"))
                        .header(
                            header::COOKIE,
                            format!("better-auth.session_token={username}"),
                        )
                        .header(header::CONTENT_TYPE, "application/octet-stream")
                        .body(Body::from(b"allowed-bytes".to_vec()))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                resp.status(),
                StatusCode::NO_CONTENT,
                "maintainer/ancestor {username} must be allowed on upload_object_fallback"
            );
            assert!(
                !brh13_collect_files(&root).is_empty(),
                "allowed upload must write object to store"
            );
        }
    }

    #[tokio::test]
    async fn upload_fallback_off_allows() {
        use tower::ServiceExt;

        let (_temp, _root, state) = review_artifacts_cedar_state("off", Some("root-reader")).await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let resp = router
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/repos/org%2Fproject/artifacts/objects/{oid}"))
                    .header(header::COOKIE, "better-auth.session_token=root-reader")
                    .header(header::CONTENT_TYPE, "application/octet-stream")
                    .body(Body::from(b"off-bytes".to_vec()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::NO_CONTENT);
    }

    #[tokio::test]
    async fn upload_fallback_shadow_reader_allows() {
        use tower::ServiceExt;

        let (_temp, _root, state) =
            review_artifacts_cedar_state("shadow", Some("root-reader")).await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let (resp, logs) = capture_artifacts_warn_logs_async(|| async {
            router
                .oneshot(
                    Request::builder()
                        .method("PUT")
                        .uri(format!("/repos/org%2Fproject/artifacts/objects/{oid}"))
                        .header(header::COOKIE, "better-auth.session_token=root-reader")
                        .header(header::CONTENT_TYPE, "application/octet-stream")
                        .body(Body::from(b"shadow-bytes".to_vec()))
                        .unwrap(),
                )
                .await
                .unwrap()
        })
        .await;
        assert_eq!(resp.status(), StatusCode::NO_CONTENT);
        assert!(
            logs.contains("authz_would_deny"),
            "shadow upload_object_fallback for reader must emit authz_would_deny, got: {logs}"
        );
    }

    #[tokio::test]
    async fn upload_fallback_unauth_401_before_body() {
        use std::sync::atomic::Ordering;

        use tower::ServiceExt;

        let (_temp, _root, state) = review_artifacts_cedar_state("enforce", None).await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let (polled, body) = spy_body_stream();
        let resp = router
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/repos/org%2Fproject/artifacts/objects/{oid}"))
                    .header(header::CONTENT_TYPE, "application/octet-stream")
                    .body(body)
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        assert!(
            !polled.load(Ordering::SeqCst),
            "401 must abort before polling request body stream"
        );
    }

    // --- CPS-24: commit review write route Cedar PushRepo ---

    #[tokio::test]
    async fn commit_cedar_enforce_denies_unauthorized_403() {
        use tower::ServiceExt;

        let oid = uuid::Uuid::new_v4().to_string();
        for username in ["root-reader", "other-maint"] {
            let (_temp, _root, state) =
                review_artifacts_cedar_state("enforce", Some(username)).await;
            let (router, _) = routers().with_state(state).split_for_parts();
            let resp = router
                .oneshot(
                    Request::builder()
                        .method("POST")
                        .uri("/repos/org%2Fproject/artifacts/commit")
                        .header(
                            header::COOKIE,
                            format!("better-auth.session_token={username}"),
                        )
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(brh13_commit_payload(&oid, 16)))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                resp.status(),
                StatusCode::FORBIDDEN,
                "unauthorized principal {username} must get 403 on commit"
            );
        }
    }

    #[tokio::test]
    async fn commit_cedar_enforce_403_zero_db_effect() {
        use sea_orm::{ConnectionTrait, Statement};
        use tower::ServiceExt;

        use crate::jupiter::storage::base_storage::StorageConnector;

        let (_temp, _root, state) =
            review_artifacts_cedar_state("enforce", Some("root-reader")).await;
        let conn = state.storage.cl_storage().get_connection().clone();
        let count_sets = || {
            let conn = conn.clone();
            async move {
                let row = conn
                    .query_one_raw(Statement::from_string(
                        sea_orm::DatabaseBackend::Postgres,
                        "SELECT COUNT(*) FROM artifact_sets".to_owned(),
                    ))
                    .await
                    .expect("count query")
                    .expect("count row");
                row.try_get_by_index::<i64>(0).expect("i64 count")
            }
        };
        let sets_before = count_sets().await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let resp = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/org%2Fproject/artifacts/commit")
                    .header(header::COOKIE, "better-auth.session_token=root-reader")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_commit_payload(&oid, 16)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        assert_eq!(count_sets().await, sets_before);
    }

    #[tokio::test]
    async fn artifacts_enforce_maintainer_e2e_commit_succeeds() {
        use axum::body::to_bytes;
        use tower::ServiceExt;

        for username in ["proj-maint", "org-maint"] {
            let (_temp, _root, state) =
                review_artifacts_cedar_state("enforce", Some(username)).await;
            let (router, _) = routers().with_state(state).split_for_parts();
            let oid = uuid::Uuid::new_v4().to_string();
            let payload = format!("cps24-e2e-{username}").into_bytes();
            let cookie = format!("better-auth.session_token={username}");

            let batch_resp = router
                .clone()
                .oneshot(
                    Request::builder()
                        .method("POST")
                        .uri("/repos/org%2Fproject/artifacts/batch")
                        .header(header::COOKIE, &cookie)
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(brh13_batch_payload(&oid, payload.len() as i64)))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(batch_resp.status(), StatusCode::OK, "batch for {username}");

            let upload_resp = router
                .clone()
                .oneshot(
                    Request::builder()
                        .method("PUT")
                        .uri(format!("/repos/org%2Fproject/artifacts/objects/{oid}"))
                        .header(header::COOKIE, &cookie)
                        .header(header::CONTENT_TYPE, "application/octet-stream")
                        .body(Body::from(payload.clone()))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                upload_resp.status(),
                StatusCode::NO_CONTENT,
                "upload for {username}"
            );

            let commit_resp = router
                .oneshot(
                    Request::builder()
                        .method("POST")
                        .uri("/repos/org%2Fproject/artifacts/commit")
                        .header(header::COOKIE, &cookie)
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(brh13_commit_payload(&oid, payload.len() as i64)))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                commit_resp.status(),
                StatusCode::OK,
                "commit for {username}"
            );
            let commit_bytes = to_bytes(commit_resp.into_body(), 64 * 1024).await.unwrap();
            let committed: ArtifactCommitResponse =
                serde_json::from_slice(&commit_bytes).expect("commit JSON");
            assert_eq!(committed.status, "ok", "commit status for {username}");
        }
    }

    #[tokio::test]
    async fn commit_cedar_off_allows() {
        use tower::ServiceExt;

        let (_temp, _root, state) = review_artifacts_cedar_state("off", Some("root-reader")).await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let resp = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/org%2Fproject/artifacts/commit")
                    .header(header::COOKIE, "better-auth.session_token=root-reader")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_commit_payload(&oid, 16)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn commit_cedar_shadow_reader_allows() {
        use tower::ServiceExt;

        let (_temp, _root, state) =
            review_artifacts_cedar_state("shadow", Some("root-reader")).await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let (resp, logs) = capture_artifacts_warn_logs_async(|| async {
            router
                .oneshot(
                    Request::builder()
                        .method("POST")
                        .uri("/repos/org%2Fproject/artifacts/commit")
                        .header(header::COOKIE, "better-auth.session_token=root-reader")
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(brh13_commit_payload(&oid, 16)))
                        .unwrap(),
                )
                .await
                .unwrap()
        })
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
        assert!(
            logs.contains("authz_would_deny"),
            "shadow commit for reader must emit authz_would_deny, got: {logs}"
        );
    }

    #[tokio::test]
    async fn commit_unauth_401() {
        use tower::ServiceExt;

        let (_temp, _root, state) = review_artifacts_cedar_state("enforce", None).await;
        let (router, _) = routers().with_state(state).split_for_parts();
        let oid = uuid::Uuid::new_v4().to_string();
        let resp = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/repos/org%2Fproject/artifacts/commit")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(brh13_commit_payload(&oid, 16)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }
}
