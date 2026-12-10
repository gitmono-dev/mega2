use std::{collections::HashSet, sync::LazyLock};

use axum::{
    Json, Router,
    body::{Body, to_bytes},
    extract::{Path, Request, State},
    http::{
        HeaderMap, HeaderValue, Method, StatusCode,
        header::{
            ACCEPT_RANGES, CONTENT_LENGTH, CONTENT_RANGE, CONTENT_TYPE, ETAG, IF_NONE_MATCH,
            IF_RANGE, LINK, LOCATION, RANGE,
        },
    },
    response::{IntoResponse, Response},
    routing::{any, get},
};
use bytes::Bytes;
use futures::StreamExt;
use regex::Regex;
use serde::{Deserialize, Serialize};
use url::form_urlencoded;
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{MonoApiServiceState, api_doc::OCI_TAG},
    ceres::oci::{
        auth::{
            ResolvedCredentials, authorize_resolved_read, authorize_resolved_write,
            registry_ping_allowed, resolve_credentials,
        },
        digest::{compute_digest, parse_digest},
        error::OciError,
        model::{
            DOCKER_MANIFEST_LIST_MEDIA_TYPE, DOCKER_SCHEMA2_MANIFEST_MEDIA_TYPE, Manifest,
            ManifestIndex, OCI_INDEX_MEDIA_TYPE, OCI_MANIFEST_MEDIA_TYPE,
        },
    },
    common::oci_name::valid_repository_name,
    config::{PushAuth, PushPolicy},
    contract::{
        git_protocol::token_covers_repo,
        policy::{
            ActionEnum,
            enforcement::Enforcement,
            guard::cedar_guard::{ANONYMOUS_PRINCIPAL_ID, GuardResource, authorize_http_action},
            scope::RequestScope,
        },
    },
    jupiter::utils::into_obj_stream::IntoObjectStream,
};

fn authorize_registry_resolved(
    state: &MonoApiServiceState,
    resolved: &ResolvedCredentials<'_>,
    repo: &str,
    write: bool,
) -> Result<(), OciError> {
    if !valid_repository_name(repo) {
        return Err(OciError::NameInvalid);
    }
    let config = state.storage.config();
    let git = &config.git;
    let enforcement = Enforcement::parse(&config.cedar.enforcement).ok_or(OciError::Internal)?;
    if config.monorepo.push_policy == PushPolicy::Review && enforcement.builds() {
        let principal = match resolved {
            ResolvedCredentials::User(user) => user.username(),
            ResolvedCredentials::Missing if !write || enforcement == Enforcement::Shadow => {
                ANONYMOUS_PRINCIPAL_ID
            }
            ResolvedCredentials::Static(token) if enforcement == Enforcement::Shadow => {
                token.name.as_str()
            }
            ResolvedCredentials::Missing
            | ResolvedCredentials::Invalid
            | ResolvedCredentials::Static(_) => return Err(OciError::Unauthorized),
        };
        let decision = authorize_http_action(
            state,
            "User",
            principal,
            if write {
                ActionEnum::PushRepo
            } else {
                ActionEnum::ViewRepo
            },
            &GuardResource::Path(format!("/{repo}")),
            &RequestScope::Unconstrained,
        );
        if enforcement == Enforcement::Enforce {
            return decision.map_err(|_| OciError::Denied);
        }
    }
    if write {
        authorize_resolved_write(git, resolved, repo)
    } else {
        authorize_resolved_read(git, resolved, repo)
    }
}

async fn authorize_registry(
    state: &MonoApiServiceState,
    headers: &HeaderMap,
    repo: &str,
    write: bool,
) -> Result<(), OciError> {
    let config = state.storage.config();
    if (config.monorepo.push_policy == PushPolicy::Trunk
        || Enforcement::parse(&config.cedar.enforcement) == Some(Enforcement::Off))
        && write
        && matches!(config.git.push_auth, Some(PushAuth::None))
    {
        return Ok(());
    }
    let user_storage = state.storage.user_storage();
    let resolved = resolve_credentials(&config.git, &user_storage, headers).await?;
    authorize_registry_resolved(state, &resolved, repo, write)
}

const MAX_MANIFEST_BYTES: usize = 4 * 1024 * 1024;
const MAX_CONFIG_INSPECT_BYTES: usize = 256 * 1024;
const REGISTRY_API_VERSION: &str = "registry/2.0";
/// Default / max page size for `GET .../tags/list` (`n` query).
const DEFAULT_TAGS_PAGE_SIZE: u64 = 100;
const DEFAULT_METADATA_PAGE_SIZE: u64 = 20;
const MAX_METADATA_PAGE_SIZE: u64 = 100;

static TAG_NAME: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[\w][\w.-]{0,127}$").expect("tag name regex"));

/// Runtime routes for the OCI Distribution API, mounted at `/v2` by DR-11.
pub fn oci_routes() -> Router<MonoApiServiceState> {
    Router::new()
        .route("/", get(ping))
        .route("/{*tail}", any(dispatch))
}

/// OCI's OpenAPI contribution (merged when `include_oci=true`).
///
/// Runtime traffic uses [`oci_routes`]; this router documents the `/v2` surface
/// for Swagger / OpenAPI assembly.
pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new()
        .routes(routes!(openapi_registry_ping))
        .routes(routes!(openapi_catalog))
        .routes(routes!(openapi_tags_list))
}

#[utoipa::path(
    get,
    path = "/v2/_catalog",
    params(
        ("n" = Option<u64>, Query, description = "Maximum number of repositories"),
        ("last" = Option<String>, Query, description = "Last repository from the preceding page"),
        ("q" = Option<String>, Query, description = "Repository name filter")
    ),
    responses((status = 200, description = "Registry repository catalog")),
    tag = OCI_TAG
)]
async fn openapi_catalog() -> StatusCode {
    StatusCode::OK
}

#[derive(Serialize)]
struct TagsListResponse {
    name: String,
    tags: Vec<String>,
}

/// OpenAPI-only stub: registry base path.
#[utoipa::path(
    get,
    path = "/v2/",
    responses((status = 200, description = "Registry API version check")),
    tag = OCI_TAG
)]
async fn openapi_registry_ping() -> StatusCode {
    StatusCode::OK
}

/// OpenAPI-only stub: tags list path.
#[utoipa::path(
    get,
    path = "/v2/{name}/tags/list",
    params(
        ("name" = String, Path, description = "Repository name (may contain `/`)"),
        ("n" = Option<u64>, Query, description = "Maximum tags to return (default/max 100)"),
        ("last" = Option<String>, Query, description = "Return tags lexicographically after this tag"),
    ),
    responses((status = 200, description = "Tag list for the repository")),
    tag = OCI_TAG
)]
async fn openapi_tags_list() -> StatusCode {
    StatusCode::OK
}

async fn ping(
    State(state): State<MonoApiServiceState>,
    request: Request,
) -> Result<Response, OciError> {
    let user_storage = state.storage.user_storage();
    registry_ping_allowed(
        &state.storage.config().git,
        &user_storage,
        request.headers(),
    )
    .await?;
    let mut response = StatusCode::OK.into_response();
    response.headers_mut().insert(
        "Docker-Distribution-API-Version",
        HeaderValue::from_static(REGISTRY_API_VERSION),
    );
    Ok(response)
}

async fn dispatch(
    State(state): State<MonoApiServiceState>,
    Path(tail): Path<String>,
    request: Request,
) -> Result<Response, OciError> {
    let segments: Vec<&str> = tail.split('/').collect();
    match segments.as_slice() {
        ["_catalog"] if request.method() == Method::GET => catalog(state, request).await,
        ["_mega", "repositories"] if request.method() == Method::GET => {
            list_repositories_metadata(state, request).await
        }
        ["_mega", "repository"] if request.method() == Method::GET => {
            get_repository_metadata(state, request).await
        }
        [name @ .., "manifests", reference]
            if !name.is_empty() && request.method() == Method::PUT =>
        {
            put_manifest(state, name.join("/"), reference, request).await
        }
        [name @ .., "manifests", reference]
            if !name.is_empty()
                && (*request.method() == Method::GET || *request.method() == Method::HEAD) =>
        {
            get_or_head_manifest(state, name.join("/"), reference, request).await
        }
        [name @ .., "manifests", _reference]
            if !name.is_empty() && request.method() == Method::DELETE =>
        {
            Err(OciError::Unsupported)
        }
        [name @ .., "blobs", digest]
            if !name.is_empty()
                && *digest != "uploads"
                && (*request.method() == Method::GET || *request.method() == Method::HEAD) =>
        {
            get_or_head_blob(state, name.join("/"), digest, request).await
        }
        [name @ .., "blobs", digest]
            if !name.is_empty() && *digest != "uploads" && request.method() == Method::DELETE =>
        {
            Err(OciError::Unsupported)
        }
        [name @ .., "blobs", "uploads"] | [name @ .., "blobs", "uploads", ""]
            if !name.is_empty() && request.method() == Method::POST =>
        {
            post_blob_upload(state, name.join("/"), request).await
        }
        [name @ .., "blobs", "uploads", uuid]
            if !name.is_empty() && !uuid.is_empty() && request.method() == Method::PATCH =>
        {
            patch_blob_upload(state, name.join("/"), uuid, request).await
        }
        [name @ .., "blobs", "uploads", uuid]
            if !name.is_empty() && !uuid.is_empty() && request.method() == Method::PUT =>
        {
            put_blob_upload_complete(state, name.join("/"), uuid, request).await
        }
        [name @ .., "blobs", "uploads", uuid]
            if !name.is_empty() && !uuid.is_empty() && request.method() == Method::GET =>
        {
            get_blob_upload_status(state, name.join("/"), uuid, request).await
        }
        [name @ .., "blobs", "uploads", uuid]
            if !name.is_empty() && !uuid.is_empty() && request.method() == Method::DELETE =>
        {
            delete_blob_upload(state, name.join("/"), uuid, request).await
        }
        [name @ .., "tags", "list"] if !name.is_empty() && request.method() == Method::GET => {
            list_tags(state, name.join("/"), request).await
        }
        _ => Err(OciError::NameInvalid),
    }
}

async fn catalog(state: MonoApiServiceState, request: Request) -> Result<Response, OciError> {
    let user_storage = state.storage.user_storage();
    registry_ping_allowed(
        &state.storage.config().git,
        &user_storage,
        request.headers(),
    )
    .await?;
    let query = request.uri().query();
    let limit = parse_tags_page_limit(query)?;
    let after = query_param(query, "last");
    let search = query_param(query, "q");
    let mut repositories = state
        .storage
        .oci_service
        .oci_storage
        .list_repositories(after.as_deref(), search.as_deref(), limit.saturating_add(1))
        .await
        .map_err(|_| OciError::Internal)?;
    let more = repositories.len() as u64 > limit;
    repositories.truncate(limit as usize);
    let mut response = Json(serde_json::json!({ "repositories": repositories })).into_response();
    if more && let Some(last) = repositories.last() {
        let mut params = form_urlencoded::Serializer::new(String::new());
        params
            .append_pair("n", &limit.to_string())
            .append_pair("last", last);
        if let Some(search) = search.as_deref() {
            params.append_pair("q", search);
        }
        let link = format!("</v2/_catalog?{}>; rel=\"next\"", params.finish());
        response.headers_mut().insert(
            LINK,
            HeaderValue::from_str(&link).map_err(|_| OciError::NameInvalid)?,
        );
    }
    Ok(response)
}

#[derive(Serialize)]
struct RepositorySummaryItem {
    name: String,
    latest_tag: Option<String>,
    last_pushed_at: String,
    tag_count: u64,
    repository_size_bytes: u64,
}

#[derive(Serialize)]
struct RepositoriesMetadataResponse {
    items: Vec<RepositorySummaryItem>,
    total: u64,
    page: u64,
    per_page: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
struct TagPlatformMetadata {
    os: String,
    architecture: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    variant: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    digest: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    size_bytes: Option<u64>,
}

#[derive(Serialize)]
struct TagMetadataItem {
    tag: String,
    digest: String,
    pushed_at: String,
    media_type: Option<String>,
    artifact_type: String,
    size_bytes: u64,
    platforms: Vec<TagPlatformMetadata>,
}

#[derive(Serialize)]
struct RepositoryMetadataResponse {
    name: String,
    latest_tag: Option<String>,
    last_pushed_at: String,
    repository_size_bytes: u64,
    tag_count: u64,
    tags: Vec<TagMetadataItem>,
    tags_total: u64,
    page: u64,
    per_page: u64,
}

#[derive(Deserialize)]
struct ImageConfigInspect {
    os: Option<String>,
    architecture: Option<String>,
    variant: Option<String>,
}

#[derive(Deserialize)]
struct ManifestInspect {
    #[serde(rename = "mediaType")]
    media_type: Option<String>,
    #[serde(rename = "artifactType")]
    artifact_type: Option<String>,
    config: Option<crate::ceres::oci::model::Descriptor>,
    #[serde(default)]
    layers: Vec<crate::ceres::oci::model::Descriptor>,
}

async fn list_repositories_metadata(
    state: MonoApiServiceState,
    request: Request,
) -> Result<Response, OciError> {
    let user_storage = state.storage.user_storage();
    registry_ping_allowed(
        &state.storage.config().git,
        &user_storage,
        request.headers(),
    )
    .await?;

    let query = request.uri().query();
    let search = query_param(query, "q");
    let page = parse_positive_u64_param(query, "page", 1)?;
    let per_page = parse_positive_u64_param(query, "per_page", DEFAULT_METADATA_PAGE_SIZE)?
        .min(MAX_METADATA_PAGE_SIZE);

    let (rows, total) = state
        .storage
        .oci_service
        .oci_storage
        .list_repository_summaries(search.as_deref(), page, per_page)
        .await
        .map_err(|_| OciError::Internal)?;

    let items = rows
        .into_iter()
        .map(|row| RepositorySummaryItem {
            name: row.repo_name,
            latest_tag: row.latest_tag,
            last_pushed_at: format_rfc3339_utc(row.last_pushed_at),
            tag_count: row.tag_count.max(0) as u64,
            repository_size_bytes: row.repository_size_bytes.max(0) as u64,
        })
        .collect();

    Ok(Json(RepositoriesMetadataResponse {
        items,
        total,
        page,
        per_page,
    })
    .into_response())
}

async fn get_repository_metadata(
    state: MonoApiServiceState,
    request: Request,
) -> Result<Response, OciError> {
    let query = request.uri().query();
    let repo = query_param(query, "name").ok_or(OciError::NameInvalid)?;
    if !valid_repository_name(&repo) {
        return Err(OciError::NameInvalid);
    }

    authorize_registry(&state, request.headers(), &repo, false).await?;

    let search = query_param(query, "q");
    let page = parse_positive_u64_param(query, "page", 1)?;
    let per_page = parse_positive_u64_param(query, "per_page", DEFAULT_METADATA_PAGE_SIZE)?
        .min(MAX_METADATA_PAGE_SIZE);

    let oci_storage = &state.storage.oci_service.oci_storage;
    let Some(summary) = oci_storage
        .get_repository_summary(&repo)
        .await
        .map_err(|_| OciError::Internal)?
    else {
        return Err(OciError::NameUnknown);
    };

    let (tag_rows, tags_total) = oci_storage
        .list_tags_by_pushed(&repo, search.as_deref(), page, per_page)
        .await
        .map_err(|_| OciError::Internal)?;

    let mut tags = Vec::with_capacity(tag_rows.len());
    for row in tag_rows {
        tags.push(inspect_tag_metadata(&state, &repo, row).await);
    }

    Ok(Json(RepositoryMetadataResponse {
        name: summary.repo_name,
        latest_tag: summary.latest_tag,
        last_pushed_at: format_rfc3339_utc(summary.last_pushed_at),
        repository_size_bytes: summary.repository_size_bytes.max(0) as u64,
        tag_count: summary.tag_count.max(0) as u64,
        tags,
        tags_total,
        page,
        per_page,
    })
    .into_response())
}

fn format_rfc3339_utc(ts: chrono::DateTime<chrono::FixedOffset>) -> String {
    ts.to_utc()
        .to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}

fn parse_positive_u64_param(
    query: Option<&str>,
    name: &str,
    default: u64,
) -> Result<u64, OciError> {
    let Some(raw) = query_param(query, name) else {
        return Ok(default);
    };
    let parsed = raw
        .parse::<i64>()
        .map_err(|_| OciError::PaginationNumberInvalid)?;
    if parsed < 1 {
        return Err(OciError::PaginationNumberInvalid);
    }
    Ok(parsed as u64)
}

async fn read_bounded_stream(
    mut stream: crate::orbit_api::object_storage::ObjectByteStream,
    max_bytes: usize,
) -> Option<Vec<u8>> {
    let mut out = Vec::new();
    while let Some(chunk) = stream.next().await {
        let bytes = chunk.ok()?;
        if out.len().saturating_add(bytes.len()) > max_bytes {
            return None;
        }
        out.extend_from_slice(&bytes);
    }
    Some(out)
}

async fn read_manifest_bytes(state: &MonoApiServiceState, digest: &str) -> Option<Vec<u8>> {
    let parsed = parse_digest(digest).ok()?;
    let (stream, _meta) = state
        .storage
        .oci_service
        .get_manifest(parsed.hex())
        .await
        .ok()?;
    read_bounded_stream(stream, MAX_MANIFEST_BYTES).await
}

async fn read_config_platform(
    state: &MonoApiServiceState,
    config_digest: &str,
) -> Option<(String, String, Option<String>)> {
    let parsed = parse_digest(config_digest).ok()?;
    let (stream, _meta) = state
        .storage
        .oci_service
        .get_blob(parsed.hex())
        .await
        .ok()?;
    let bytes = read_bounded_stream(stream, MAX_CONFIG_INSPECT_BYTES).await?;
    let config: ImageConfigInspect = serde_json::from_slice(&bytes).ok()?;
    let os = config.os?.trim().to_owned();
    let arch = config.architecture?.trim().to_owned();
    if !is_real_platform_token(&os) || !is_real_platform_token(&arch) {
        return None;
    }
    let variant = config
        .variant
        .map(|value| value.trim().to_owned())
        .filter(|value| !value.is_empty());
    Some((os, arch, variant))
}

fn is_real_platform_token(value: &str) -> bool {
    !value.is_empty() && !value.eq_ignore_ascii_case("unknown")
}

fn is_attestation_descriptor(descriptor: &crate::ceres::oci::model::Descriptor) -> bool {
    if descriptor
        .annotations
        .get("vnd.docker.reference.type")
        .is_some_and(|value| value == "attestation-manifest")
    {
        return true;
    }
    if let Some(platform) = &descriptor.platform
        && (!is_real_platform_token(&platform.os)
            || !is_real_platform_token(&platform.architecture))
    {
        return true;
    }
    false
}

fn classify_artifact_type(manifest: &ManifestInspect) -> String {
    if let Some(artifact_type) = manifest.artifact_type.as_deref()
        && !artifact_type.is_empty()
        && !artifact_type.contains("image")
    {
        return "Artifact".to_owned();
    }
    if let Some(config) = &manifest.config {
        let mt = config.media_type.as_str();
        if !mt.is_empty()
            && mt != "application/vnd.oci.image.config.v1+json"
            && mt != "application/vnd.docker.container.image.v1+json"
        {
            return "Artifact".to_owned();
        }
    }
    "Image".to_owned()
}

fn accumulate_manifest_blob_sizes(
    manifest: &ManifestInspect,
    seen_blobs: &mut HashSet<String>,
) -> u64 {
    let mut sum = 0u64;
    if let Some(config) = &manifest.config
        && seen_blobs.insert(config.digest.clone())
    {
        sum = sum.saturating_add(config.size.max(0) as u64);
    }
    for layer in &manifest.layers {
        if seen_blobs.insert(layer.digest.clone()) {
            sum = sum.saturating_add(layer.size.max(0) as u64);
        }
    }
    sum
}

async fn inspect_tag_metadata(
    state: &MonoApiServiceState,
    repo: &str,
    row: crate::callisto::oci_tag::Model,
) -> TagMetadataItem {
    let pushed_at = format_rfc3339_utc(row.updated_at);
    let manifest_row = state
        .storage
        .oci_service
        .oci_storage
        .get_manifest(repo, &row.digest)
        .await
        .ok()
        .flatten();

    let mut media_type = manifest_row.as_ref().map(|m| m.media_type.clone());
    let fallback_size = manifest_row
        .as_ref()
        .map(|m| m.size.max(0) as u64)
        .unwrap_or(0);

    let Some(bytes) = read_manifest_bytes(state, &row.digest).await else {
        return TagMetadataItem {
            tag: row.tag,
            digest: row.digest,
            pushed_at,
            media_type,
            artifact_type: "Image".to_owned(),
            size_bytes: fallback_size,
            platforms: Vec::new(),
        };
    };

    let detected_mt = media_type.clone().or_else(|| {
        serde_json::from_slice::<serde_json::Value>(&bytes)
            .ok()
            .and_then(|value| value.get("mediaType")?.as_str().map(str::to_owned))
    });
    if media_type.is_none() {
        media_type = detected_mt.clone();
    }

    if matches!(
        detected_mt.as_deref(),
        Some(OCI_INDEX_MEDIA_TYPE | DOCKER_MANIFEST_LIST_MEDIA_TYPE)
    ) && let Ok(index) = serde_json::from_slice::<ManifestIndex>(&bytes)
    {
        let mut seen_blobs = HashSet::new();
        let mut seen_platforms = HashSet::new();
        let mut platforms = Vec::new();
        let mut total_size = 0u64;
        let mut artifact_type = "Image".to_owned();

        for descriptor in &index.manifests {
            if is_attestation_descriptor(descriptor) {
                continue;
            }
            let child_bytes = read_manifest_bytes(state, &descriptor.digest).await;
            let child_manifest = child_bytes
                .as_deref()
                .and_then(|raw| serde_json::from_slice::<ManifestInspect>(raw).ok());

            let child_size = if let Some(child) = &child_manifest {
                if classify_artifact_type(child) == "Artifact" {
                    artifact_type = "Artifact".to_owned();
                }
                let mut child_seen = HashSet::new();
                let own_size = accumulate_manifest_blob_sizes(child, &mut child_seen);
                total_size = total_size
                    .saturating_add(accumulate_manifest_blob_sizes(child, &mut seen_blobs));
                Some(own_size)
            } else {
                let sz = descriptor.size.max(0) as u64;
                total_size = total_size.saturating_add(sz);
                Some(sz)
            };

            let resolved_platform = if let Some(platform) = &descriptor.platform
                && is_real_platform_token(&platform.os)
                && is_real_platform_token(&platform.architecture)
            {
                Some((
                    platform.os.clone(),
                    platform.architecture.clone(),
                    platform.variant.clone(),
                ))
            } else if let Some(config_digest) = child_manifest
                .as_ref()
                .and_then(|child| child.config.as_ref())
                .map(|cfg| cfg.digest.as_str())
            {
                read_config_platform(state, config_digest).await
            } else {
                None
            };

            if let Some((os, architecture, variant)) = resolved_platform
                && seen_platforms.insert((os.clone(), architecture.clone(), variant.clone()))
            {
                platforms.push(TagPlatformMetadata {
                    os,
                    architecture,
                    variant,
                    digest: Some(descriptor.digest.clone()),
                    size_bytes: child_size,
                });
            }
        }

        return TagMetadataItem {
            tag: row.tag,
            digest: row.digest,
            pushed_at,
            media_type,
            artifact_type,
            size_bytes: if total_size > 0 {
                total_size
            } else {
                fallback_size
            },
            platforms,
        };
    }

    if let Ok(manifest) = serde_json::from_slice::<ManifestInspect>(&bytes) {
        if media_type.is_none() {
            media_type = manifest.media_type.clone();
        }
        let artifact_type = classify_artifact_type(&manifest);
        let mut seen_blobs = HashSet::new();
        let size_bytes = accumulate_manifest_blob_sizes(&manifest, &mut seen_blobs);
        let mut platforms = Vec::new();
        if let Some(config) = &manifest.config
            && let Some((os, architecture, variant)) =
                read_config_platform(state, &config.digest).await
        {
            platforms.push(TagPlatformMetadata {
                os,
                architecture,
                variant,
                digest: Some(row.digest.clone()),
                size_bytes: Some(size_bytes),
            });
        }
        return TagMetadataItem {
            tag: row.tag,
            digest: row.digest,
            pushed_at,
            media_type,
            artifact_type,
            size_bytes: if size_bytes > 0 {
                size_bytes
            } else {
                fallback_size
            },
            platforms,
        };
    }

    TagMetadataItem {
        tag: row.tag,
        digest: row.digest,
        pushed_at,
        media_type,
        artifact_type: "Image".to_owned(),
        size_bytes: fallback_size,
        platforms: Vec::new(),
    }
}

async fn list_tags(
    state: MonoApiServiceState,
    repo: String,
    request: Request,
) -> Result<Response, OciError> {
    if !valid_repository_name(&repo) {
        return Err(OciError::NameInvalid);
    }
    authorize_registry(&state, request.headers(), &repo, false).await?;

    let query = request.uri().query();
    let limit = parse_tags_page_limit(query)?;
    let last = query_param(query, "last");

    let oci_storage = &state.storage.oci_service.oci_storage;
    if !oci_storage
        .manifest_exists(&repo)
        .await
        .map_err(|_| OciError::NameUnknown)?
    {
        return Err(OciError::NameUnknown);
    }

    // Fetch one extra row to detect a following page (distribution Link style).
    let fetch_limit = if limit == 0 {
        0
    } else {
        limit.saturating_add(1)
    };
    let rows = if fetch_limit == 0 {
        Vec::new()
    } else {
        oci_storage
            .list_tags(&repo, last.as_deref(), fetch_limit)
            .await
            .map_err(|_| OciError::NameUnknown)?
    };

    let more = limit > 0 && rows.len() as u64 > limit;
    let tags: Vec<String> = rows
        .into_iter()
        .take(limit as usize)
        .map(|row| row.tag)
        .collect();

    let mut response = Json(TagsListResponse {
        name: repo.clone(),
        tags: tags.clone(),
    })
    .into_response();

    if more {
        let last_tag = tags.last().ok_or(OciError::NameUnknown)?;
        let link = format!(
            "</v2/{repo}/tags/list?n={limit}&last={}>; rel=\"next\"",
            form_urlencoded::byte_serialize(last_tag.as_bytes()).collect::<String>()
        );
        response.headers_mut().insert(
            LINK,
            HeaderValue::from_str(&link).map_err(|_| OciError::NameInvalid)?,
        );
    }

    Ok(response)
}

fn parse_tags_page_limit(query: Option<&str>) -> Result<u64, OciError> {
    let Some(raw) = query_param(query, "n") else {
        return Ok(DEFAULT_TAGS_PAGE_SIZE);
    };
    let parsed = raw
        .parse::<i64>()
        .map_err(|_| OciError::PaginationNumberInvalid)?;
    if parsed < 0 {
        return Err(OciError::PaginationNumberInvalid);
    }
    Ok((parsed as u64).min(DEFAULT_TAGS_PAGE_SIZE))
}

async fn get_or_head_blob(
    state: MonoApiServiceState,
    repo: String,
    digest_raw: &str,
    request: Request,
) -> Result<Response, OciError> {
    if !valid_repository_name(&repo) {
        return Err(OciError::NameInvalid);
    }
    authorize_registry(&state, request.headers(), &repo, false).await?;

    let digest = parse_digest(digest_raw)?;
    let blob_ref = state
        .storage
        .oci_service
        .oci_storage
        .get_blob_ref(&repo, digest.as_str())
        .await
        .map_err(|_| OciError::BlobUnknown)?
        .ok_or(OciError::BlobUnknown)?;
    let size = blob_ref.size.max(0) as u64;

    if request.method() == Method::HEAD {
        let mut response = StatusCode::OK.into_response();
        insert_blob_headers(response.headers_mut(), digest.as_str(), size)?;
        return Ok(response);
    }

    match resolve_blob_range(request.headers(), size)? {
        BlobGetMode::Full => {
            let (byte_stream, _meta) = state
                .storage
                .oci_service
                .get_blob(digest.hex())
                .await
                .map_err(|_| OciError::BlobUnknown)?;
            let mut response = Body::from_stream(byte_stream).into_response();
            *response.status_mut() = StatusCode::OK;
            insert_blob_headers(response.headers_mut(), digest.as_str(), size)?;
            Ok(response)
        }
        BlobGetMode::Partial { start, end } => {
            let length = end - start + 1;
            let (byte_stream, _meta) = state
                .storage
                .oci_service
                .get_blob_range(digest.hex(), start, Some(end + 1))
                .await
                .map_err(|_| OciError::BlobUnknown)?;
            let mut response = Body::from_stream(byte_stream).into_response();
            *response.status_mut() = StatusCode::PARTIAL_CONTENT;
            let headers = response.headers_mut();
            insert_blob_headers(headers, digest.as_str(), length)?;
            headers.insert(
                CONTENT_RANGE,
                HeaderValue::from_str(&format!("bytes {start}-{end}/{size}"))
                    .map_err(|_| OciError::BlobUnknown)?,
            );
            Ok(response)
        }
    }
}

fn insert_blob_headers(
    headers: &mut HeaderMap,
    digest: &str,
    content_length: u64,
) -> Result<(), OciError> {
    headers.insert(
        CONTENT_LENGTH,
        HeaderValue::from_str(&content_length.to_string()).map_err(|_| OciError::BlobUnknown)?,
    );
    headers.insert(
        "Docker-Content-Digest",
        HeaderValue::from_str(digest).map_err(|_| OciError::BlobUnknown)?,
    );
    headers.insert(ACCEPT_RANGES, HeaderValue::from_static("bytes"));
    Ok(())
}

#[derive(Debug, PartialEq, Eq)]
enum BlobGetMode {
    Full,
    Partial { start: u64, end: u64 },
}

/// Resolve a single `bytes=` Range. Multi-range and `If-Range` are ignored
/// (full 200), matching distribution-compatible registry behavior.
fn resolve_blob_range(headers: &HeaderMap, size: u64) -> Result<BlobGetMode, OciError> {
    if headers.contains_key(IF_RANGE) {
        return Ok(BlobGetMode::Full);
    }
    let Some(value) = headers.get(RANGE) else {
        return Ok(BlobGetMode::Full);
    };
    let Ok(value) = value.to_str() else {
        return Ok(BlobGetMode::Full);
    };
    let Some(spec) = value.strip_prefix("bytes=") else {
        return Ok(BlobGetMode::Full);
    };
    if spec.contains(',') {
        return Ok(BlobGetMode::Full);
    }
    let Some((start_spec, end_spec)) = spec.split_once('-') else {
        return Ok(BlobGetMode::Full);
    };
    let start_spec = start_spec.trim();
    let end_spec = end_spec.trim();
    if start_spec.is_empty() {
        return Ok(BlobGetMode::Full);
    }
    let Ok(start) = start_spec.parse::<u64>() else {
        return Ok(BlobGetMode::Full);
    };
    if start >= size {
        return Err(OciError::RangeInvalid);
    }
    let end = if end_spec.is_empty() {
        size.saturating_sub(1)
    } else {
        let Ok(requested_end) = end_spec.parse::<u64>() else {
            return Ok(BlobGetMode::Full);
        };
        if requested_end < start {
            return Ok(BlobGetMode::Full);
        }
        requested_end.min(size.saturating_sub(1))
    };
    Ok(BlobGetMode::Partial { start, end })
}

async fn post_blob_upload(
    state: MonoApiServiceState,
    repo: String,
    request: Request,
) -> Result<Response, OciError> {
    if !valid_repository_name(&repo) {
        return Err(OciError::NameInvalid);
    }

    let query = request.uri().query();
    let mount = query_param(query, "mount");
    let from = query_param(query, "from");
    let digest = query_param(query, "digest");

    if mount.is_some() {
        return mount_blob(state, repo, mount, from, request).await;
    }
    if let Some(digest) = digest {
        return monolithic_blob_upload(state, repo, &digest, request).await;
    }

    authorize_registry(&state, request.headers(), &repo, true).await?;
    start_upload_session(state, &repo).await
}

async fn start_upload_session(
    state: MonoApiServiceState,
    repo: &str,
) -> Result<Response, OciError> {
    let uuid = state
        .storage
        .oci_service
        .create_upload_session(repo)
        .await
        .map_err(|_| OciError::BlobUploadInvalid)?;
    upload_session_response(StatusCode::ACCEPTED, repo, &uuid, 0)
}

async fn mount_blob(
    state: MonoApiServiceState,
    repo: String,
    mount: Option<String>,
    from: Option<String>,
    request: Request,
) -> Result<Response, OciError> {
    let Some(mount) = mount else {
        return Err(OciError::DigestInvalid);
    };
    let Some(from) = from else {
        return Err(OciError::NameInvalid);
    };
    if !valid_repository_name(&from) {
        return Err(OciError::NameInvalid);
    }

    let git = &state.storage.config().git;
    let user_storage = state.storage.user_storage();
    let resolved = resolve_credentials(git, &user_storage, request.headers()).await?;
    authorize_registry_resolved(&state, &resolved, &repo, true)?;
    if state.storage.config().monorepo.push_policy == PushPolicy::Review
        && Enforcement::parse(&state.storage.config().cedar.enforcement)
            .is_some_and(|mode| mode.builds())
    {
        authorize_registry_resolved(&state, &resolved, &from, false)?;
    } else {
        authorize_mount_source(git, &resolved, &from)?;
    }

    let digest = parse_digest(&mount)?;
    let source_ref = state
        .storage
        .oci_service
        .oci_storage
        .get_blob_ref(&from, digest.as_str())
        .await
        .map_err(|_| OciError::BlobUploadInvalid)?;

    let Some(source_ref) = source_ref else {
        return start_upload_session(state, &repo).await;
    };

    state
        .storage
        .oci_service
        .oci_storage
        .put_blob_ref(&repo, digest.as_str(), source_ref.size)
        .await
        .map_err(|_| OciError::BlobUploadInvalid)?;
    completed_blob_response(&repo, digest.as_str())
}

/// Mount requires target write auth plus source pull auth (GC-DR-02). Under
/// `push_auth=token`, a static push token must also cover the source path and
/// a user token must satisfy its repository read rule; under `push_auth=none`,
/// read authorization alone permits the mount without path or username scoping.
fn authorize_mount_source(
    git: &crate::config::GitConfig,
    resolved: &ResolvedCredentials<'_>,
    source: &str,
) -> Result<(), OciError> {
    authorize_resolved_read(git, resolved, source)?;
    if !matches!(git.push_auth, Some(PushAuth::Token)) {
        return Ok(());
    }
    match resolved {
        ResolvedCredentials::Static(token) => {
            if token_covers_repo(token, &format!("/{source}")) {
                Ok(())
            } else {
                Err(OciError::Denied)
            }
        }
        ResolvedCredentials::User(_) | ResolvedCredentials::Missing => Ok(()),
        ResolvedCredentials::Invalid => Err(OciError::Unauthorized),
    }
}

async fn monolithic_blob_upload(
    state: MonoApiServiceState,
    repo: String,
    digest_raw: &str,
    request: Request,
) -> Result<Response, OciError> {
    authorize_registry(&state, request.headers(), &repo, true).await?;
    let expected = parse_digest(digest_raw)?;

    let uuid = state
        .storage
        .oci_service
        .create_upload_session(&repo)
        .await
        .map_err(|_| OciError::BlobUploadInvalid)?;

    let upload = state
        .storage
        .oci_service
        .get_upload_session(&uuid, &repo)
        .await
        .map_err(|_| OciError::BlobUploadUnknown)?
        .ok_or(OciError::BlobUploadUnknown)?;

    let (chunks, size) =
        append_optional_upload_chunk(&state, &repo, &uuid, upload.offset, upload.chunks, request)
            .await?;

    finalize_upload_session(&state, &repo, &uuid, chunks, size, expected.as_str()).await
}

async fn put_blob_upload_complete(
    state: MonoApiServiceState,
    repo: String,
    uuid: &str,
    request: Request,
) -> Result<Response, OciError> {
    if !valid_repository_name(&repo) {
        return Err(OciError::NameInvalid);
    }
    authorize_registry(&state, request.headers(), &repo, true).await?;

    let expected_raw =
        query_param(request.uri().query(), "digest").ok_or(OciError::DigestInvalid)?;
    let expected = parse_digest(&expected_raw)?;

    let upload = state
        .storage
        .oci_service
        .get_upload_session(uuid, &repo)
        .await
        .map_err(|_| OciError::BlobUploadUnknown)?
        .ok_or(OciError::BlobUploadUnknown)?;

    let (chunks, size) =
        append_optional_upload_chunk(&state, &repo, uuid, upload.offset, upload.chunks, request)
            .await?;

    finalize_upload_session(&state, &repo, uuid, chunks, size, expected.as_str()).await
}

async fn delete_blob_upload(
    state: MonoApiServiceState,
    repo: String,
    uuid: &str,
    request: Request,
) -> Result<Response, OciError> {
    if !valid_repository_name(&repo) {
        return Err(OciError::NameInvalid);
    }
    authorize_registry(&state, request.headers(), &repo, true).await?;

    let upload = state
        .storage
        .oci_service
        .get_upload_session(uuid, &repo)
        .await
        .map_err(|_| OciError::BlobUploadUnknown)?
        .ok_or(OciError::BlobUploadUnknown)?;

    state
        .storage
        .oci_service
        .delete_chunks(uuid, upload.chunks.max(0) as u64)
        .await
        .map_err(|_| OciError::BlobUploadInvalid)?;
    state
        .storage
        .oci_service
        .oci_storage
        .delete_upload(uuid)
        .await
        .map_err(|_| OciError::BlobUploadInvalid)?;
    Ok(StatusCode::NO_CONTENT.into_response())
}

/// Apply PATCH-equivalent rules when a trailing body is present; empty bodies
/// leave the session unchanged. Returns `(chunks, offset)`.
async fn append_optional_upload_chunk(
    state: &MonoApiServiceState,
    repo: &str,
    uuid: &str,
    offset: i64,
    chunks: i64,
    request: Request,
) -> Result<(u64, i64), OciError> {
    let content_range = parse_upload_content_range(request.headers())?;
    if let Some((start, _)) = content_range
        && start != offset as u64
    {
        return Err(OciError::RangeInvalid);
    }

    let content_length = parse_content_length(request.headers())?;
    if let (Some(cl), Some((start, end))) = (content_length, content_range)
        && cl != end.saturating_sub(start).saturating_add(1)
    {
        return Err(OciError::SizeInvalid);
    }

    let max_chunk = state.storage.config().oci.max_upload_chunk();
    let body = to_bytes(request.into_body(), max_chunk.saturating_add(1))
        .await
        .map_err(|_| OciError::SizeInvalid)?;
    if body.len() > max_chunk {
        return Err(OciError::SizeInvalid);
    }
    if let Some(cl) = content_length
        && body.len() as u64 != cl
    {
        return Err(OciError::SizeInvalid);
    }

    if body.is_empty() {
        let _ = repo;
        return Ok((chunks.max(0) as u64, offset));
    }

    let chunk_len = body.len() as i64;
    let updated = state
        .storage
        .oci_service
        .append_upload_chunk(uuid, offset, chunks, chunk_len, body.into_stream())
        .await
        .map_err(|_| OciError::BlobUploadInvalid)?
        .ok_or(OciError::RangeInvalid)?;
    Ok((updated.1.max(0) as u64, updated.0))
}

async fn finalize_upload_session(
    state: &MonoApiServiceState,
    repo: &str,
    uuid: &str,
    chunks: u64,
    size: i64,
    expected_digest: &str,
) -> Result<Response, OciError> {
    match state
        .storage
        .oci_service
        .finalize_blob(uuid, chunks, expected_digest)
        .await
    {
        Ok(digest) => {
            state
                .storage
                .oci_service
                .oci_storage
                .put_blob_ref(repo, &digest, size)
                .await
                .map_err(|_| OciError::BlobUploadInvalid)?;
            state
                .storage
                .oci_service
                .delete_chunks(uuid, chunks)
                .await
                .map_err(|_| OciError::BlobUploadInvalid)?;
            state
                .storage
                .oci_service
                .oci_storage
                .delete_upload(uuid)
                .await
                .map_err(|_| OciError::BlobUploadInvalid)?;
            completed_blob_response(repo, &digest)
        }
        Err(error) if error.to_string().contains("digest mismatch") => Err(OciError::DigestInvalid),
        Err(_) => Err(OciError::BlobUploadInvalid),
    }
}

fn completed_blob_response(repo: &str, digest: &str) -> Result<Response, OciError> {
    let location = format!("/v2/{repo}/blobs/{digest}");
    let mut response = StatusCode::CREATED.into_response();
    let headers = response.headers_mut();
    headers.insert(
        LOCATION,
        HeaderValue::from_str(&location).map_err(|_| OciError::BlobUploadInvalid)?,
    );
    headers.insert(
        "Docker-Content-Digest",
        HeaderValue::from_str(digest).map_err(|_| OciError::BlobUploadInvalid)?,
    );
    Ok(response)
}

async fn patch_blob_upload(
    state: MonoApiServiceState,
    repo: String,
    uuid: &str,
    request: Request,
) -> Result<Response, OciError> {
    if !valid_repository_name(&repo) {
        return Err(OciError::NameInvalid);
    }
    authorize_registry(&state, request.headers(), &repo, true).await?;

    let upload = state
        .storage
        .oci_service
        .get_upload_session(uuid, &repo)
        .await
        .map_err(|_| OciError::BlobUploadUnknown)?
        .ok_or(OciError::BlobUploadUnknown)?;

    let content_range = parse_upload_content_range(request.headers())?;
    if let Some((start, _)) = content_range
        && start != upload.offset as u64
    {
        return Err(OciError::RangeInvalid);
    }

    let content_length = parse_content_length(request.headers())?;
    if let (Some(cl), Some((start, end))) = (content_length, content_range)
        && cl != end.saturating_sub(start).saturating_add(1)
    {
        return Err(OciError::SizeInvalid);
    }

    let max_chunk = state.storage.config().oci.max_upload_chunk();
    let body = to_bytes(request.into_body(), max_chunk.saturating_add(1))
        .await
        .map_err(|_| OciError::SizeInvalid)?;
    if body.len() > max_chunk {
        return Err(OciError::SizeInvalid);
    }
    if let Some(cl) = content_length
        && body.len() as u64 != cl
    {
        return Err(OciError::SizeInvalid);
    }

    let chunk_len = body.len() as i64;
    let updated = state
        .storage
        .oci_service
        .append_upload_chunk(
            uuid,
            upload.offset,
            upload.chunks,
            chunk_len,
            body.into_stream(),
        )
        .await
        .map_err(|_| OciError::BlobUploadInvalid)?
        .ok_or(OciError::RangeInvalid)?;
    upload_session_response(StatusCode::ACCEPTED, &repo, uuid, updated.0)
}

async fn get_blob_upload_status(
    state: MonoApiServiceState,
    repo: String,
    uuid: &str,
    request: Request,
) -> Result<Response, OciError> {
    if !valid_repository_name(&repo) {
        return Err(OciError::NameInvalid);
    }
    authorize_registry(&state, request.headers(), &repo, true).await?;

    let upload = state
        .storage
        .oci_service
        .get_upload_session(uuid, &repo)
        .await
        .map_err(|_| OciError::BlobUploadUnknown)?
        .ok_or(OciError::BlobUploadUnknown)?;
    upload_session_response(StatusCode::NO_CONTENT, &repo, uuid, upload.offset)
}

fn upload_session_response(
    status: StatusCode,
    repo: &str,
    uuid: &str,
    offset: i64,
) -> Result<Response, OciError> {
    let location = format!("/v2/{repo}/blobs/uploads/{uuid}");
    let range = upload_range_header(offset);
    let mut response = status.into_response();
    let headers = response.headers_mut();
    headers.insert(
        LOCATION,
        HeaderValue::from_str(&location).map_err(|_| OciError::BlobUploadInvalid)?,
    );
    headers.insert(
        "Docker-Upload-UUID",
        HeaderValue::from_str(uuid).map_err(|_| OciError::BlobUploadInvalid)?,
    );
    headers.insert(
        RANGE,
        HeaderValue::from_str(&range).map_err(|_| OciError::BlobUploadInvalid)?,
    );
    Ok(response)
}

fn upload_range_header(offset: i64) -> String {
    if offset <= 0 {
        "0-0".to_owned()
    } else {
        format!("0-{}", offset - 1)
    }
}

fn query_param(query: Option<&str>, name: &str) -> Option<String> {
    let query = query?;
    for (key, value) in form_urlencoded::parse(query.as_bytes()) {
        if key == name {
            let value = value.into_owned();
            if !value.is_empty() {
                return Some(value);
            }
        }
    }
    None
}

/// Parse upload `Content-Range` as `start-end`, optional `bytes ` prefix and
/// optional `/*` total (distribution + HTTP forms).
fn parse_upload_content_range(headers: &HeaderMap) -> Result<Option<(u64, u64)>, OciError> {
    let Some(value) = headers.get(CONTENT_RANGE) else {
        return Ok(None);
    };
    let value = value.to_str().map_err(|_| OciError::RangeInvalid)?;
    let mut spec = value.trim();
    if let Some(rest) = spec.strip_prefix("bytes") {
        spec = rest.trim_start();
    }
    if let Some((range, _total)) = spec.split_once('/') {
        spec = range.trim();
    }
    let Some((start_spec, end_spec)) = spec.split_once('-') else {
        return Err(OciError::RangeInvalid);
    };
    let start = start_spec
        .trim()
        .parse::<u64>()
        .map_err(|_| OciError::RangeInvalid)?;
    let end = end_spec
        .trim()
        .parse::<u64>()
        .map_err(|_| OciError::RangeInvalid)?;
    if start > end {
        return Err(OciError::RangeInvalid);
    }
    Ok(Some((start, end)))
}

fn parse_content_length(headers: &HeaderMap) -> Result<Option<u64>, OciError> {
    let Some(value) = headers.get(CONTENT_LENGTH) else {
        return Ok(None);
    };
    let value = value.to_str().map_err(|_| OciError::SizeInvalid)?;
    Ok(Some(
        value.parse::<u64>().map_err(|_| OciError::SizeInvalid)?,
    ))
}

async fn get_or_head_manifest(
    state: MonoApiServiceState,
    repo: String,
    reference: &str,
    request: Request,
) -> Result<Response, OciError> {
    if !valid_repository_name(&repo) {
        return Err(OciError::NameInvalid);
    }
    authorize_registry(&state, request.headers(), &repo, false).await?;

    let oci_storage = &state.storage.oci_service.oci_storage;
    let digest = if reference.starts_with("sha256:") {
        parse_digest(reference)?.as_str().to_owned()
    } else {
        match oci_storage
            .get_tag(&repo, reference)
            .await
            .map_err(|_| OciError::ManifestUnknown)?
        {
            Some(tag) => tag.digest,
            None => {
                return if oci_storage
                    .repo_exists(&repo)
                    .await
                    .map_err(|_| OciError::ManifestUnknown)?
                {
                    Err(OciError::ManifestUnknown)
                } else {
                    Err(OciError::NameUnknown)
                };
            }
        }
    };

    let row = oci_storage
        .get_manifest(&repo, &digest)
        .await
        .map_err(|_| OciError::ManifestUnknown)?
        .ok_or(OciError::ManifestUnknown)?;

    let etag = format!("\"{digest}\"");
    if etag_match(request.headers(), &digest) {
        let mut response = StatusCode::NOT_MODIFIED.into_response();
        let headers = response.headers_mut();
        headers.insert(
            "Docker-Content-Digest",
            HeaderValue::from_str(&digest).map_err(|_| OciError::ManifestInvalid)?,
        );
        headers.insert(
            ETAG,
            HeaderValue::from_str(&etag).map_err(|_| OciError::ManifestInvalid)?,
        );
        return Ok(response);
    }

    let mut response = if request.method() == Method::HEAD {
        StatusCode::OK.into_response()
    } else {
        let hex = parse_digest(&digest)?.hex().to_owned();
        let (byte_stream, _meta) = state
            .storage
            .oci_service
            .get_manifest(&hex)
            .await
            .map_err(|_| OciError::ManifestUnknown)?;
        Body::from_stream(byte_stream).into_response()
    };

    let headers = response.headers_mut();
    headers.insert(
        CONTENT_TYPE,
        HeaderValue::from_str(&row.media_type).map_err(|_| OciError::ManifestInvalid)?,
    );
    headers.insert(
        "Docker-Content-Digest",
        HeaderValue::from_str(&digest).map_err(|_| OciError::ManifestInvalid)?,
    );
    headers.insert(
        ETAG,
        HeaderValue::from_str(&etag).map_err(|_| OciError::ManifestInvalid)?,
    );
    headers.insert(
        CONTENT_LENGTH,
        HeaderValue::from_str(&row.size.to_string()).map_err(|_| OciError::ManifestInvalid)?,
    );
    Ok(response)
}

fn etag_match(headers: &HeaderMap, digest: &str) -> bool {
    let quoted = format!("\"{digest}\"");
    headers
        .get_all(IF_NONE_MATCH)
        .iter()
        .filter_map(|value| value.to_str().ok())
        .any(|value| value == digest || value == quoted)
}

async fn put_manifest(
    state: MonoApiServiceState,
    repo: String,
    reference: &str,
    request: Request,
) -> Result<Response, OciError> {
    if !valid_repository_name(&repo) {
        return Err(OciError::NameInvalid);
    }
    authorize_registry(&state, request.headers(), &repo, true).await?;

    let body = to_bytes(request.into_body(), MAX_MANIFEST_BYTES + 1)
        .await
        .map_err(|_| OciError::ManifestInvalid)?;
    if body.len() > MAX_MANIFEST_BYTES {
        return Err(OciError::ManifestInvalid);
    }

    let media_type = manifest_media_type(&body)?;
    let digest = compute_digest(&body);
    if reference.starts_with("sha256:") {
        let expected = parse_digest(reference)?;
        if expected != digest {
            return Err(OciError::DigestInvalid);
        }
    } else if !valid_tag(reference) {
        return Err(OciError::TagInvalid);
    }
    validate_references(&state, &repo, &media_type, &body).await?;

    state
        .storage
        .oci_service
        .put_manifest(digest.hex(), Bytes::from(body.to_vec()).into_stream())
        .await
        .map_err(|_| OciError::ManifestInvalid)?;
    state
        .storage
        .oci_service
        .oci_storage
        .put_manifest(&repo, digest.as_str(), &media_type, body.len() as i64)
        .await
        .map_err(|_| OciError::ManifestInvalid)?;
    if !reference.starts_with("sha256:") {
        state
            .storage
            .oci_service
            .oci_storage
            .upsert_tag(&repo, reference, digest.as_str())
            .await
            .map_err(|_| OciError::ManifestInvalid)?;
    }

    // WH-04 (plan-20260912 / ADR-WH-04): exactly one `oci.manifest.published`
    // per fully successful publication (object + manifest row + optional tag
    // upsert all done), built from this request's own snapshot; a later tag
    // overwrite does not alter it and a repeat PUT may notify again. A
    // builder/emitter failure never changes the committed publication.
    if state.storage.config().git.storage_only() {
        let event = crate::jupiter::service::storage_event::CommittedEvent {
            event_id: uuid::Uuid::new_v4(),
            event_type: crate::jupiter::service::storage_event::EventType::OciManifestPublished,
            occurred_at: chrono::Utc::now().timestamp() as u64,
            source: crate::jupiter::service::storage_event::EventSource::Oci,
            scope: crate::jupiter::service::storage_event::EventScope::Oci {
                oci_repository: repo.clone(),
            },
            data: crate::jupiter::service::storage_event::EventData::OciManifestPublished {
                digest: digest.as_str().to_owned(),
                reference: reference.to_owned(),
                media_type: media_type.clone(),
                size: body.len() as u64,
            },
        };
        let _ = state.storage.storage_event_emitter.try_emit(event);
    }

    let location = format!("/v2/{repo}/manifests/{digest}");
    let mut response = StatusCode::CREATED.into_response();
    let headers = response.headers_mut();
    headers.insert(
        "Location",
        HeaderValue::from_str(&location).map_err(|_| OciError::ManifestInvalid)?,
    );
    headers.insert(
        "Docker-Content-Digest",
        HeaderValue::from_str(digest.as_str()).map_err(|_| OciError::ManifestInvalid)?,
    );
    headers.insert(
        CONTENT_TYPE,
        HeaderValue::from_str(&media_type).map_err(|_| OciError::ManifestInvalid)?,
    );
    Ok(response)
}

fn manifest_media_type(body: &[u8]) -> Result<String, OciError> {
    let value: serde_json::Value =
        serde_json::from_slice(body).map_err(|_| OciError::ManifestInvalid)?;
    let media_type = value
        .get("mediaType")
        .and_then(serde_json::Value::as_str)
        .ok_or(OciError::ManifestInvalid)?;
    if supported_media_type(media_type) {
        Ok(media_type.to_owned())
    } else {
        Err(OciError::ManifestInvalid)
    }
}

async fn validate_references(
    state: &MonoApiServiceState,
    repo: &str,
    media_type: &str,
    body: &[u8],
) -> Result<(), OciError> {
    if matches!(
        media_type,
        DOCKER_SCHEMA2_MANIFEST_MEDIA_TYPE | OCI_MANIFEST_MEDIA_TYPE
    ) {
        let manifest: Manifest =
            serde_json::from_slice(body).map_err(|_| OciError::ManifestInvalid)?;
        for descriptor in std::iter::once(&manifest.config).chain(&manifest.layers) {
            parse_digest(&descriptor.digest).map_err(|_| OciError::ManifestInvalid)?;
            if !state
                .storage
                .oci_service
                .oci_storage
                .blob_ref_exists(repo, &descriptor.digest)
                .await
                .map_err(|_| OciError::ManifestInvalid)?
            {
                return Err(OciError::ManifestBlobUnknown);
            }
        }
    } else {
        let index: ManifestIndex =
            serde_json::from_slice(body).map_err(|_| OciError::ManifestInvalid)?;
        for descriptor in &index.manifests {
            parse_digest(&descriptor.digest).map_err(|_| OciError::ManifestInvalid)?;
            if state
                .storage
                .oci_service
                .oci_storage
                .get_manifest(repo, &descriptor.digest)
                .await
                .map_err(|_| OciError::ManifestInvalid)?
                .is_none()
            {
                return Err(OciError::ManifestBlobUnknown);
            }
        }
    }
    Ok(())
}

fn supported_media_type(media_type: &str) -> bool {
    matches!(
        media_type,
        DOCKER_SCHEMA2_MANIFEST_MEDIA_TYPE
            | DOCKER_MANIFEST_LIST_MEDIA_TYPE
            | OCI_MANIFEST_MEDIA_TYPE
            | OCI_INDEX_MEDIA_TYPE
    )
}

fn valid_tag(tag: &str) -> bool {
    TAG_NAME.is_match(tag)
}

#[cfg(test)]
mod tests {
    use std::{sync::Arc, time::Duration};

    use axum::{
        body::{Body, to_bytes},
        http::{
            Request, StatusCode,
            header::{
                ACCEPT_RANGES, AUTHORIZATION, CONTENT_LENGTH, CONTENT_RANGE, CONTENT_TYPE, ETAG,
                IF_NONE_MATCH, RANGE, WWW_AUTHENTICATE,
            },
        },
    };
    use base64::{Engine, engine::general_purpose::STANDARD};
    use bytes::Bytes;
    use tower::ServiceExt;

    use super::oci_routes;
    use crate::{
        api::{
            MonoApiServiceState,
            oauth::api_store::{BrowserSessionStore, CountingSessionStore},
        },
        ceres::{api_service::cache::GitObjectCache, oci::digest::compute_digest},
        config::{
            DEFAULT_OCI_MAX_UPLOAD_CHUNK_BYTES, GitConfig, PushAuth, PushTokenConfig,
            testing::isolated_config,
        },
        contract::policy::entitystore::SharedEntityStore,
        jupiter::{
            service::oci_service::OciService,
            storage::{Storage, object_storage::mock_object_storage},
            tests::{test_db_config, test_storage_with_config},
            utils::into_obj_stream::IntoObjectStream,
        },
    };

    async fn state(anonymous_access: bool) -> MonoApiServiceState {
        state_with_max_upload_chunk(anonymous_access, DEFAULT_OCI_MAX_UPLOAD_CHUNK_BYTES).await
    }

    async fn state_with_max_upload_chunk(
        anonymous_access: bool,
        max_upload_chunk_bytes: u64,
    ) -> MonoApiServiceState {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut config = isolated_config(temp_dir.path().join("config"));
        let (db_config, _db_schema) = test_db_config(temp_dir.path()).await;
        config.database = db_config;
        config.oci.max_upload_chunk_bytes = max_upload_chunk_bytes;
        config.git = GitConfig {
            anonymous_access,
            push_auth: Some(PushAuth::Token),
            push_tokens: vec![PushTokenConfig {
                name: "test".to_owned(),
                token: "secret".to_owned(),
                paths: Some(vec!["/team".to_owned()]),
            }],
            ssh_receive_pack: Some(false),
        };
        let mut storage = test_storage_with_config(temp_dir.path(), config).await;
        storage.oci_service = OciService {
            oci_storage: storage.oci_db_storage(),
            obj_storage: mock_object_storage(),
        };
        storage
            .oci_service
            .oci_storage
            .put_blob_ref(
                "team/image",
                "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                0,
            )
            .await
            .expect("seed manifest config blob");
        state_with_storage(storage)
    }

    #[tokio::test]
    async fn catalog_obeys_registry_read_policy_and_pages() {
        let closed = oci_routes().with_state(state(false).await);
        let response = closed
            .oneshot(
                Request::builder()
                    .uri("/_catalog")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);

        let state = state(true).await;
        for repo in ["team/a", "team/b"] {
            state
                .storage
                .oci_service
                .oci_storage
                .put_manifest(
                    repo,
                    "sha256:synthetic",
                    "application/vnd.oci.image.manifest.v1+json",
                    1,
                )
                .await
                .unwrap();
        }
        let router = oci_routes().with_state(state);
        let first = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/_catalog?n=1")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(first.status(), StatusCode::OK);
        assert!(first.headers().contains_key(axum::http::header::LINK));
        let body = to_bytes(first.into_body(), 4096).await.unwrap();
        assert_eq!(
            serde_json::from_slice::<serde_json::Value>(&body).unwrap()["repositories"],
            serde_json::json!(["team/a"])
        );
        let second = router
            .oneshot(
                Request::builder()
                    .uri("/_catalog?n=1&last=team%2Fa")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let body = to_bytes(second.into_body(), 4096).await.unwrap();
        assert_eq!(
            serde_json::from_slice::<serde_json::Value>(&body).unwrap()["repositories"],
            serde_json::json!(["team/b"])
        );
    }

    fn state_with_storage(storage: Storage) -> MonoApiServiceState {
        MonoApiServiceState {
            session_store: BrowserSessionStore::Counting(CountingSessionStore::new(vec![Ok(None)])),
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open("redis://127.0.0.1:6379").expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: "oci-router-test".to_owned(),
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        }
    }

    fn manifest() -> String {
        r#"{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json","config":{"mediaType":"application/vnd.oci.image.config.v1+json","digest":"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","size":0},"layers":[]}"#.to_owned()
    }

    fn authenticated(request: axum::http::request::Builder) -> axum::http::request::Builder {
        request.header(
            AUTHORIZATION,
            format!("Basic {}", STANDARD.encode("any:secret")),
        )
    }

    async fn seed_blob(state: &MonoApiServiceState, bytes: &[u8]) -> String {
        let digest = compute_digest(bytes);
        state
            .storage
            .oci_service
            .put_blob(digest.hex(), Bytes::copy_from_slice(bytes).into_stream())
            .await
            .expect("put blob bytes");
        state
            .storage
            .oci_service
            .oci_storage
            .put_blob_ref("team/image", digest.as_str(), bytes.len() as i64)
            .await
            .expect("put blob ref");
        digest.as_str().to_owned()
    }

    #[tokio::test]
    async fn ping_anonymous_open_ok() {
        let response = oci_routes()
            .with_state(state(true).await)
            .oneshot(Request::get("/").body(Body::empty()).expect("request"))
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            response
                .headers()
                .get("Docker-Distribution-API-Version")
                .expect("version"),
            "registry/2.0"
        );
    }

    #[tokio::test]
    async fn ping_anonymous_closed_401() {
        let response = oci_routes()
            .with_state(state(false).await)
            .oneshot(Request::get("/").body(Body::empty()).expect("request"))
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
        assert!(response.headers().contains_key(WWW_AUTHENTICATE));
    }

    #[tokio::test]
    async fn ping_invalid_credentials_401() {
        let response = oci_routes()
            .with_state(state(true).await)
            .oneshot(
                Request::get("/")
                    .header(AUTHORIZATION, "Bearer invalid")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn put_manifest_by_tag_201() {
        let response = oci_routes()
            .with_state(state(true).await)
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v1"))
                    .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::CREATED);
        assert!(response.headers().contains_key("Location"));
        assert!(response.headers().contains_key("Docker-Content-Digest"));
    }

    #[tokio::test]
    async fn put_manifest_sets_tag_row() {
        let state = state(true).await;
        let storage = state.storage.clone();
        let response = oci_routes()
            .with_state(state)
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v1"))
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("response");
        let digest = response
            .headers()
            .get("Docker-Content-Digest")
            .expect("digest")
            .to_str()
            .expect("valid digest");
        assert_eq!(response.status(), StatusCode::CREATED);
        assert_eq!(
            storage
                .oci_service
                .oci_storage
                .get_tag("team/image", "v1")
                .await
                .expect("tag")
                .expect("tag exists")
                .digest,
            digest
        );
    }

    #[tokio::test]
    async fn put_manifest_by_digest_mismatch() {
        let response = oci_routes()
            .with_state(state(true).await)
            .oneshot(
                authenticated(Request::put(format!(
                    "/team/image/manifests/sha256:{}",
                    "0".repeat(64)
                )))
                .body(Body::from(manifest()))
                .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("DIGEST_INVALID")
        );
    }

    #[tokio::test]
    async fn put_manifest_invalid_name() {
        let response = oci_routes()
            .with_state(state(true).await)
            .oneshot(
                authenticated(Request::put("/team/../image/manifests/v1"))
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("NAME_INVALID")
        );
    }

    #[tokio::test]
    async fn get_manifest_by_tag_200() {
        let state = state(true).await;
        let put = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v1"))
                    .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("put");
        assert_eq!(put.status(), StatusCode::CREATED);

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get("/team/image/manifests/v1")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("get");
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            response
                .headers()
                .get(CONTENT_TYPE)
                .expect("content-type")
                .to_str()
                .expect("valid"),
            "application/vnd.oci.image.manifest.v1+json"
        );
        assert!(response.headers().contains_key("Docker-Content-Digest"));
    }

    #[tokio::test]
    async fn get_manifest_by_digest_200() {
        let state = state(true).await;
        let put = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v1"))
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("put");
        let digest = put
            .headers()
            .get("Docker-Content-Digest")
            .expect("digest")
            .to_str()
            .expect("valid digest")
            .to_owned();

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get(format!("/team/image/manifests/{digest}"))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("get");
        assert_eq!(response.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn get_manifest_if_none_match_304() {
        let state = state(true).await;
        let put = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v1"))
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("put");
        let digest = put
            .headers()
            .get("Docker-Content-Digest")
            .expect("digest")
            .to_str()
            .expect("valid digest")
            .to_owned();

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get("/team/image/manifests/v1")
                    .header(IF_NONE_MATCH, &digest)
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("get");
        assert_eq!(response.status(), StatusCode::NOT_MODIFIED);
        assert!(response.headers().contains_key("Docker-Content-Digest"));
        assert!(response.headers().contains_key(ETAG));
    }

    #[tokio::test]
    async fn get_manifest_unknown_repo() {
        let response = oci_routes()
            .with_state(state(true).await)
            .oneshot(
                Request::get("/missing/repo/manifests/v1")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("NAME_UNKNOWN")
        );
    }

    #[tokio::test]
    async fn get_manifest_unknown_tag() {
        // `state()` seeds an `oci_blob_ref` for team/image (no tags), so the
        // repo is known and a missing tag must be MANIFEST_UNKNOWN, not NAME_UNKNOWN.
        let response = oci_routes()
            .with_state(state(true).await)
            .oneshot(
                Request::get("/team/image/manifests/missing")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("get");
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("MANIFEST_UNKNOWN")
        );
    }

    #[tokio::test]
    async fn head_manifest_headers_no_body() {
        let state = state(true).await;
        let put = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v1"))
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("put");
        assert_eq!(put.status(), StatusCode::CREATED);

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::head("/team/image/manifests/v1")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("head");
        assert_eq!(response.status(), StatusCode::OK);
        assert!(response.headers().contains_key(CONTENT_TYPE));
        assert!(response.headers().contains_key("Docker-Content-Digest"));
        assert!(response.headers().contains_key(ETAG));
        assert!(response.headers().contains_key(CONTENT_LENGTH));
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("body");
        assert_eq!(body.len(), 0);
    }

    #[tokio::test]
    async fn manifest_read_auth_anonymous_off() {
        let response = oci_routes()
            .with_state(state(false).await)
            .oneshot(
                Request::get("/team/image/manifests/v1")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn head_blob_sets_three_headers() {
        let state = state(true).await;
        let digest = seed_blob(&state, b"blob-bytes").await;

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::head(format!("/team/image/blobs/{digest}"))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("head");
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            response
                .headers()
                .get(CONTENT_LENGTH)
                .expect("content-length")
                .to_str()
                .expect("valid"),
            "10"
        );
        assert_eq!(
            response
                .headers()
                .get("Docker-Content-Digest")
                .expect("digest")
                .to_str()
                .expect("valid"),
            digest
        );
        assert_eq!(
            response
                .headers()
                .get(ACCEPT_RANGES)
                .expect("accept-ranges")
                .to_str()
                .expect("valid"),
            "bytes"
        );
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("body");
        assert_eq!(body.len(), 0);
    }

    #[tokio::test]
    async fn get_blob_returns_source_bytes() {
        let state = state(true).await;
        let payload = b"source-blob-payload";
        let digest = seed_blob(&state, payload).await;

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get(format!("/team/image/blobs/{digest}"))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("get");
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            response
                .headers()
                .get("Docker-Content-Digest")
                .expect("digest")
                .to_str()
                .expect("valid"),
            digest
        );
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("body");
        assert_eq!(body.as_ref(), payload);
    }

    #[tokio::test]
    async fn get_blob_range_206_content_range() {
        let state = state(true).await;
        let payload = b"0123456789";
        let digest = seed_blob(&state, payload).await;

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get(format!("/team/image/blobs/{digest}"))
                    .header(RANGE, "bytes=2-5")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("get");
        assert_eq!(response.status(), StatusCode::PARTIAL_CONTENT);
        assert_eq!(
            response
                .headers()
                .get(CONTENT_RANGE)
                .expect("content-range")
                .to_str()
                .expect("valid"),
            "bytes 2-5/10"
        );
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("body");
        assert_eq!(body.as_ref(), b"2345");
    }

    #[tokio::test]
    async fn get_blob_range_start_ge_size_416() {
        let state = state(true).await;
        let digest = seed_blob(&state, b"abcd").await;

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get(format!("/team/image/blobs/{digest}"))
                    .header(RANGE, "bytes=4-7")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("get");
        assert_eq!(response.status(), StatusCode::RANGE_NOT_SATISFIABLE);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("RANGE_INVALID")
        );
    }

    #[tokio::test]
    async fn get_blob_unknown_404() {
        let digest = format!("sha256:{}", "b".repeat(64));
        let response = oci_routes()
            .with_state(state(true).await)
            .oneshot(
                Request::get(format!("/team/image/blobs/{digest}"))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("get");
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("BLOB_UNKNOWN")
        );
    }

    #[tokio::test]
    async fn blob_read_auth_anonymous_off() {
        let state = state(false).await;
        let digest = seed_blob(&state, b"auth-check").await;

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get(format!("/team/image/blobs/{digest}"))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("get");
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    }

    async fn init_upload(state: MonoApiServiceState) -> (MonoApiServiceState, String) {
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::post("/team/image/blobs/uploads/"))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("init");
        assert_eq!(response.status(), StatusCode::ACCEPTED);
        let uuid = response
            .headers()
            .get("Docker-Upload-UUID")
            .expect("uuid")
            .to_str()
            .expect("valid uuid")
            .to_owned();
        (state, uuid)
    }

    #[tokio::test]
    async fn init_returns_session_headers() {
        let response = oci_routes()
            .with_state(state(true).await)
            .oneshot(
                authenticated(Request::post("/team/image/blobs/uploads/"))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("init");
        assert_eq!(response.status(), StatusCode::ACCEPTED);
        let uuid = response
            .headers()
            .get("Docker-Upload-UUID")
            .expect("uuid")
            .to_str()
            .expect("valid uuid");
        assert_eq!(
            response
                .headers()
                .get("Location")
                .expect("location")
                .to_str()
                .expect("valid"),
            format!("/v2/team/image/blobs/uploads/{uuid}")
        );
        assert_eq!(
            response
                .headers()
                .get(RANGE)
                .expect("range")
                .to_str()
                .expect("valid"),
            "0-0"
        );
    }

    #[tokio::test]
    async fn patch_updates_offset() {
        let (state, uuid) = init_upload(state(true).await).await;
        let payload = b"chunk-one";
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::patch(format!("/team/image/blobs/uploads/{uuid}")))
                    .header(CONTENT_LENGTH, payload.len().to_string())
                    .body(Body::from(payload.as_slice()))
                    .expect("request"),
            )
            .await
            .expect("patch");
        assert_eq!(response.status(), StatusCode::ACCEPTED);
        assert_eq!(
            response
                .headers()
                .get(RANGE)
                .expect("range")
                .to_str()
                .expect("valid"),
            format!("0-{}", payload.len() - 1)
        );
        let upload = state
            .storage
            .oci_service
            .oci_storage
            .get_upload(&uuid)
            .await
            .expect("get upload")
            .expect("upload exists");
        assert_eq!(upload.offset, payload.len() as i64);
    }

    #[tokio::test]
    async fn patch_updates_chunks() {
        let (state, uuid) = init_upload(state(true).await).await;
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::patch(format!("/team/image/blobs/uploads/{uuid}")))
                    .body(Body::from(&b"abc"[..]))
                    .expect("request"),
            )
            .await
            .expect("patch");
        assert_eq!(response.status(), StatusCode::ACCEPTED);
        let upload = state
            .storage
            .oci_service
            .oci_storage
            .get_upload(&uuid)
            .await
            .expect("get upload")
            .expect("upload exists");
        assert_eq!(upload.chunks, 1);
    }

    #[tokio::test]
    async fn patch_range_mismatch_keeps_session() {
        let (state, uuid) = init_upload(state(true).await).await;
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::patch(format!("/team/image/blobs/uploads/{uuid}")))
                    .header(CONTENT_RANGE, "bytes 5-8/*")
                    .header(CONTENT_LENGTH, "4")
                    .body(Body::from(&b"abcd"[..]))
                    .expect("request"),
            )
            .await
            .expect("patch");
        assert_eq!(response.status(), StatusCode::RANGE_NOT_SATISFIABLE);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("RANGE_INVALID")
        );
        let upload = state
            .storage
            .oci_service
            .oci_storage
            .get_upload(&uuid)
            .await
            .expect("get upload")
            .expect("session kept");
        assert_eq!((upload.offset, upload.chunks), (0, 0));
    }

    #[tokio::test]
    async fn patch_size_mismatch_keeps_session() {
        let (state, uuid) = init_upload(state(true).await).await;
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::patch(format!("/team/image/blobs/uploads/{uuid}")))
                    .header(CONTENT_RANGE, "bytes 0-3/*")
                    .header(CONTENT_LENGTH, "9")
                    .body(Body::from(&b"abcd"[..]))
                    .expect("request"),
            )
            .await
            .expect("patch");
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("SIZE_INVALID")
        );
        let upload = state
            .storage
            .oci_service
            .oci_storage
            .get_upload(&uuid)
            .await
            .expect("get upload")
            .expect("session kept");
        assert_eq!((upload.offset, upload.chunks), (0, 0));
    }

    #[tokio::test]
    async fn status_204_with_range_header() {
        let (state, uuid) = init_upload(state(true).await).await;
        let patch = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::patch(format!("/team/image/blobs/uploads/{uuid}")))
                    .body(Body::from(&b"hello"[..]))
                    .expect("request"),
            )
            .await
            .expect("patch");
        assert_eq!(patch.status(), StatusCode::ACCEPTED);

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                authenticated(Request::get(format!("/team/image/blobs/uploads/{uuid}")))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("status");
        assert_eq!(response.status(), StatusCode::NO_CONTENT);
        assert_eq!(
            response
                .headers()
                .get(RANGE)
                .expect("range")
                .to_str()
                .expect("valid"),
            "0-4"
        );
        assert_eq!(
            response
                .headers()
                .get("Docker-Upload-UUID")
                .expect("uuid")
                .to_str()
                .expect("valid"),
            uuid
        );
    }

    #[tokio::test]
    async fn session_survives_restart() {
        let (state, uuid) = init_upload(state(true).await).await;
        let patch = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::patch(format!("/team/image/blobs/uploads/{uuid}")))
                    .body(Body::from(&b"persist"[..]))
                    .expect("request"),
            )
            .await
            .expect("patch");
        assert_eq!(patch.status(), StatusCode::ACCEPTED);

        // Drop in-memory API state and rebuild from the same Storage (DB + CAS).
        let restarted = state_with_storage(state.storage.clone());
        let response = oci_routes()
            .with_state(restarted)
            .oneshot(
                authenticated(Request::get(format!("/team/image/blobs/uploads/{uuid}")))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("status after restart");
        assert_eq!(response.status(), StatusCode::NO_CONTENT);
        assert_eq!(
            response
                .headers()
                .get(RANGE)
                .expect("range")
                .to_str()
                .expect("valid"),
            "0-6"
        );
    }

    #[tokio::test]
    async fn unknown_upload_uuid_404() {
        let response = oci_routes()
            .with_state(state(true).await)
            .oneshot(
                authenticated(Request::get(
                    "/team/image/blobs/uploads/00000000-0000-4000-8000-000000000000",
                ))
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("status");
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("BLOB_UPLOAD_UNKNOWN")
        );
    }

    async fn patch_payload(
        state: &MonoApiServiceState,
        uuid: &str,
        payload: &[u8],
    ) -> axum::http::Response<Body> {
        oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::patch(format!("/team/image/blobs/uploads/{uuid}")))
                    .header(CONTENT_LENGTH, payload.len().to_string())
                    .body(Body::from(payload.to_vec()))
                    .expect("request"),
            )
            .await
            .expect("patch")
    }

    async fn put_complete(
        state: &MonoApiServiceState,
        uuid: &str,
        digest: &str,
        body: Body,
    ) -> axum::http::Response<Body> {
        oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put(format!(
                    "/team/image/blobs/uploads/{uuid}?digest={digest}"
                )))
                .body(body)
                .expect("request"),
            )
            .await
            .expect("complete")
    }

    #[tokio::test]
    async fn complete_creates_blob_ref() {
        let (state, uuid) = init_upload(state(true).await).await;
        let payload = b"complete-blob-ref";
        let digest = compute_digest(payload);
        assert_eq!(
            patch_payload(&state, &uuid, payload).await.status(),
            StatusCode::ACCEPTED
        );

        let response = put_complete(&state, &uuid, digest.as_str(), Body::empty()).await;
        assert_eq!(response.status(), StatusCode::CREATED);
        let blob_ref = state
            .storage
            .oci_service
            .oci_storage
            .get_blob_ref("team/image", digest.as_str())
            .await
            .expect("get blob ref")
            .expect("blob ref exists");
        assert_eq!(blob_ref.size, payload.len() as i64);

        let get = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get(format!("/team/image/blobs/{}", digest.as_str()))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("blob get");
        assert_eq!(get.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn complete_removes_chunks() {
        let (state, uuid) = init_upload(state(true).await).await;
        let payload = b"remove-chunks";
        let digest = compute_digest(payload);
        assert_eq!(
            patch_payload(&state, &uuid, payload).await.status(),
            StatusCode::ACCEPTED
        );
        assert!(
            state
                .storage
                .oci_service
                .get_chunk_stream(&uuid, 0)
                .await
                .is_ok()
        );

        let response = put_complete(&state, &uuid, digest.as_str(), Body::empty()).await;
        assert_eq!(response.status(), StatusCode::CREATED);
        assert!(
            state
                .storage
                .oci_service
                .get_chunk_stream(&uuid, 0)
                .await
                .is_err()
        );
    }

    #[tokio::test]
    async fn complete_returns_dcd_header() {
        let (state, uuid) = init_upload(state(true).await).await;
        let payload = b"dcd-header";
        let digest = compute_digest(payload);
        assert_eq!(
            patch_payload(&state, &uuid, payload).await.status(),
            StatusCode::ACCEPTED
        );

        let response = put_complete(&state, &uuid, digest.as_str(), Body::empty()).await;
        assert_eq!(response.status(), StatusCode::CREATED);
        assert_eq!(
            response
                .headers()
                .get("Docker-Content-Digest")
                .expect("dcd")
                .to_str()
                .expect("utf8"),
            digest.as_str()
        );
        assert_eq!(
            response
                .headers()
                .get("Location")
                .expect("location")
                .to_str()
                .expect("utf8"),
            format!("/v2/team/image/blobs/{}", digest.as_str())
        );
        assert!(
            state
                .storage
                .oci_service
                .oci_storage
                .get_upload(&uuid)
                .await
                .expect("get upload")
                .is_none()
        );
    }

    #[tokio::test]
    async fn digest_mismatch_keeps_session() {
        let (state, uuid) = init_upload(state(true).await).await;
        let payload = b"actual-bytes";
        assert_eq!(
            patch_payload(&state, &uuid, payload).await.status(),
            StatusCode::ACCEPTED
        );
        let wrong = compute_digest(b"other-bytes");

        let response = put_complete(&state, &uuid, wrong.as_str(), Body::empty()).await;
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("DIGEST_INVALID")
        );
        let upload = state
            .storage
            .oci_service
            .oci_storage
            .get_upload(&uuid)
            .await
            .expect("get upload")
            .expect("session kept");
        assert_eq!(upload.chunks, 1);
        assert!(
            state
                .storage
                .oci_service
                .get_chunk_stream(&uuid, 0)
                .await
                .is_ok()
        );
    }

    #[tokio::test]
    async fn retry_after_mismatch_succeeds() {
        let (state, uuid) = init_upload(state(true).await).await;
        let payload = b"retry-bytes";
        let digest = compute_digest(payload);
        assert_eq!(
            patch_payload(&state, &uuid, payload).await.status(),
            StatusCode::ACCEPTED
        );
        let wrong = compute_digest(b"nope");
        assert_eq!(
            put_complete(&state, &uuid, wrong.as_str(), Body::empty())
                .await
                .status(),
            StatusCode::BAD_REQUEST
        );

        let response = put_complete(&state, &uuid, digest.as_str(), Body::empty()).await;
        assert_eq!(response.status(), StatusCode::CREATED);
        assert!(
            state
                .storage
                .oci_service
                .oci_storage
                .blob_ref_exists("team/image", digest.as_str())
                .await
                .expect("exists")
        );
    }

    #[tokio::test]
    async fn monolithic_upload_201() {
        let state = state(true).await;
        let payload = b"monolithic-body";
        let digest = compute_digest(payload);
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::post(format!(
                    "/team/image/blobs/uploads/?digest={}",
                    digest.as_str()
                )))
                .header(CONTENT_LENGTH, payload.len().to_string())
                .body(Body::from(payload.as_slice()))
                .expect("request"),
            )
            .await
            .expect("monolithic");
        assert_eq!(response.status(), StatusCode::CREATED);
        assert_eq!(
            response
                .headers()
                .get("Docker-Content-Digest")
                .expect("dcd")
                .to_str()
                .expect("utf8"),
            digest.as_str()
        );
        assert!(
            state
                .storage
                .oci_service
                .oci_storage
                .blob_ref_exists("team/image", digest.as_str())
                .await
                .expect("exists")
        );
    }

    #[tokio::test]
    async fn pass_b_crash_retry_safe() {
        let (state, uuid) = init_upload(state(true).await).await;
        let payload = b"pass-b-retry";
        let digest = compute_digest(payload);
        assert_eq!(
            patch_payload(&state, &uuid, payload).await.status(),
            StatusCode::ACCEPTED
        );

        // Simulate pass-B crash: CAS key exists without a blob_ref row.
        state
            .storage
            .oci_service
            .put_blob(
                digest.hex(),
                Bytes::from_static(b"partial-or-stale").into_stream(),
            )
            .await
            .expect("seed stale cas");
        assert!(
            !state
                .storage
                .oci_service
                .oci_storage
                .blob_ref_exists("team/image", digest.as_str())
                .await
                .expect("exists check")
        );

        let response = put_complete(&state, &uuid, digest.as_str(), Body::empty()).await;
        assert_eq!(response.status(), StatusCode::CREATED);
        assert!(
            state
                .storage
                .oci_service
                .oci_storage
                .blob_ref_exists("team/image", digest.as_str())
                .await
                .expect("exists")
        );

        let get = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get(format!("/team/image/blobs/{}", digest.as_str()))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("blob get");
        assert_eq!(get.status(), StatusCode::OK);
        let body = to_bytes(get.into_body(), usize::MAX).await.expect("body");
        assert_eq!(&body[..], payload);
    }

    #[tokio::test]
    async fn mount_returns_201() {
        let state = state(true).await;
        let digest = seed_blob(&state, b"mount-source").await;
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::post(format!(
                    "/team/app/blobs/uploads/?mount={digest}&from=team/image"
                )))
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("mount");
        assert_eq!(response.status(), StatusCode::CREATED);
        assert_eq!(
            response
                .headers()
                .get("Location")
                .expect("location")
                .to_str()
                .expect("utf8"),
            format!("/v2/team/app/blobs/{digest}")
        );
        assert!(
            state
                .storage
                .oci_service
                .oci_storage
                .blob_ref_exists("team/app", &digest)
                .await
                .expect("exists")
        );
    }

    #[tokio::test]
    async fn mount_source_denied() {
        let state = state(true).await;
        let digest = seed_blob(&state, b"denied-source").await;
        // Seed a source the token cannot pull from under path-scoped mount auth.
        state
            .storage
            .oci_service
            .oci_storage
            .put_blob_ref("other/image", &digest, 13)
            .await
            .expect("seed other ref");

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                authenticated(Request::post(format!(
                    "/team/image/blobs/uploads/?mount={digest}&from=other/image"
                )))
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("mount");
        assert_eq!(response.status(), StatusCode::FORBIDDEN);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(std::str::from_utf8(&body).expect("utf8").contains("DENIED"));
    }

    #[tokio::test]
    async fn mount_fallback_session() {
        let state = state(true).await;
        let digest = format!("sha256:{}", "c".repeat(64));
        let response = oci_routes()
            .with_state(state)
            .oneshot(
                authenticated(Request::post(format!(
                    "/team/image/blobs/uploads/?mount={digest}&from=team/image"
                )))
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("mount");
        assert_eq!(response.status(), StatusCode::ACCEPTED);
        assert!(response.headers().contains_key("Docker-Upload-UUID"));
        assert!(
            response
                .headers()
                .get("Location")
                .expect("location")
                .to_str()
                .expect("utf8")
                .contains("/blobs/uploads/")
        );
    }

    #[tokio::test]
    async fn delete_upload_204() {
        let (state, uuid) = init_upload(state(true).await).await;
        assert_eq!(
            patch_payload(&state, &uuid, b"to-delete").await.status(),
            StatusCode::ACCEPTED
        );

        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::delete(format!("/team/image/blobs/uploads/{uuid}")))
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("delete");
        assert_eq!(response.status(), StatusCode::NO_CONTENT);
        assert!(
            state
                .storage
                .oci_service
                .oci_storage
                .get_upload(&uuid)
                .await
                .expect("get upload")
                .is_none()
        );
        assert!(
            state
                .storage
                .oci_service
                .get_chunk_stream(&uuid, 0)
                .await
                .is_err()
        );

        let missing = oci_routes()
            .with_state(state)
            .oneshot(
                authenticated(Request::delete(
                    "/team/image/blobs/uploads/00000000-0000-4000-8000-000000000000",
                ))
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("delete missing");
        assert_eq!(missing.status(), StatusCode::NOT_FOUND);
        let body = to_bytes(missing.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("BLOB_UPLOAD_UNKNOWN")
        );
    }

    #[test]
    fn repository_name_matches_distribution_remote_name() {
        assert!(super::valid_repository_name("team/image"));
        assert!(super::valid_repository_name("team/foo.bar"));
        assert!(super::valid_repository_name("team/foo_bar"));
        assert!(super::valid_repository_name("team/foo__bar"));
        assert!(super::valid_repository_name("team/foo--bar"));
        assert!(!super::valid_repository_name("team/image."));
        assert!(!super::valid_repository_name("team/image__"));
        assert!(!super::valid_repository_name("team/../image"));
        assert!(!super::valid_repository_name(""));
    }

    async fn put_tagged_manifest(state: &MonoApiServiceState, tag: &str) {
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put(format!("/team/image/manifests/{tag}")))
                    .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("put manifest");
        assert_eq!(response.status(), StatusCode::CREATED);
    }

    #[tokio::test]
    async fn tags_list_returns_name_tags_shape() {
        let state = state(true).await;
        for tag in ["v1", "v2", "v3"] {
            put_tagged_manifest(&state, tag).await;
        }

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get("/team/image/tags/list?n=2")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("tags list");
        assert_eq!(response.status(), StatusCode::OK);
        let link = response
            .headers()
            .get(axum::http::header::LINK)
            .expect("Link header")
            .to_str()
            .expect("utf8");
        assert!(
            link.contains("rel=\"next\"") && link.contains("last="),
            "unexpected Link: {link}"
        );

        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("body");
        let json: serde_json::Value = serde_json::from_slice(&body).expect("json");
        assert_eq!(json["name"], "team/image");
        let tags = json["tags"].as_array().expect("tags array");
        assert_eq!(tags.len(), 2);
        assert_eq!(tags[0], "v1");
        assert_eq!(tags[1], "v2");
    }

    #[tokio::test]
    async fn tags_list_pagination_n() {
        let state = state(true).await;
        for tag in ["a", "b", "c"] {
            put_tagged_manifest(&state, tag).await;
        }

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get("/team/image/tags/list?n=1")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("tags list");
        assert_eq!(response.status(), StatusCode::OK);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("body");
        let json: serde_json::Value = serde_json::from_slice(&body).expect("json");
        assert_eq!(json["tags"].as_array().expect("tags").len(), 1);
        assert_eq!(json["tags"][0], "a");
    }

    #[tokio::test]
    async fn tags_list_pagination_last() {
        let state = state(true).await;
        for tag in ["a", "b", "c"] {
            put_tagged_manifest(&state, tag).await;
        }

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get("/team/image/tags/list?n=10&last=a")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("tags list");
        assert_eq!(response.status(), StatusCode::OK);
        assert!(response.headers().get(axum::http::header::LINK).is_none());
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("body");
        let json: serde_json::Value = serde_json::from_slice(&body).expect("json");
        let tags = json["tags"].as_array().expect("tags");
        assert_eq!(tags.len(), 2);
        assert_eq!(tags[0], "b");
        assert_eq!(tags[1], "c");
    }

    #[tokio::test]
    async fn tags_list_invalid_n() {
        let state = state(true).await;
        put_tagged_manifest(&state, "v1").await;

        let response = oci_routes()
            .with_state(state)
            .oneshot(
                Request::get("/team/image/tags/list?n=abc")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("tags list");
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("PAGINATION_NUMBER_INVALID")
        );
    }

    #[tokio::test]
    async fn tags_list_unknown_repo_without_manifest() {
        let response = oci_routes()
            .with_state(state(true).await)
            .oneshot(
                Request::get("/team/image/tags/list")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("tags list");
        // `state()` seeds a blob_ref but no manifest → NAME_UNKNOWN (ADR-DR-03).
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("NAME_UNKNOWN")
        );
    }

    #[tokio::test]
    async fn body_limit_default_accepts_large_chunk() {
        use axum::extract::DefaultBodyLimit;

        let (state, uuid) = init_upload(state(true).await).await;
        let max_chunk = state.storage.config().oci.max_upload_chunk();
        assert_eq!(max_chunk as u64, DEFAULT_OCI_MAX_UPLOAD_CHUNK_BYTES);
        // Larger than axum's default 2MiB limit; within the configured limit.
        let payload = vec![0u8; 2 * 1024 * 1024 + 1];
        let router = oci_routes()
            .route_layer(DefaultBodyLimit::max(max_chunk))
            .with_state(state);

        let response = router
            .oneshot(
                authenticated(Request::patch(format!("/team/image/blobs/uploads/{uuid}")))
                    .header(CONTENT_LENGTH, payload.len().to_string())
                    .body(Body::from(payload))
                    .expect("request"),
            )
            .await
            .expect("patch large chunk");
        assert_eq!(response.status(), StatusCode::ACCEPTED);
        assert_eq!(
            response
                .headers()
                .get(RANGE)
                .expect("range")
                .to_str()
                .expect("valid"),
            &format!("0-{}", 2 * 1024 * 1024)
        );
    }

    #[tokio::test]
    async fn configured_upload_limit_accepts_exact_and_rejects_larger_chunk() {
        let (state, uuid) = init_upload(state_with_max_upload_chunk(true, 8).await).await;
        let router = oci_routes().with_state(state.clone());

        let oversized = router
            .clone()
            .oneshot(
                authenticated(Request::patch(format!("/team/image/blobs/uploads/{uuid}")))
                    .header(CONTENT_LENGTH, "9")
                    .body(Body::from(&b"123456789"[..]))
                    .expect("request"),
            )
            .await
            .expect("patch oversized chunk");
        assert_eq!(oversized.status(), StatusCode::BAD_REQUEST);
        let body = to_bytes(oversized.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("SIZE_INVALID")
        );
        let upload = state
            .storage
            .oci_service
            .oci_storage
            .get_upload(&uuid)
            .await
            .expect("get upload")
            .expect("session kept");
        assert_eq!((upload.offset, upload.chunks), (0, 0));

        let exact = router
            .oneshot(
                authenticated(Request::patch(format!("/team/image/blobs/uploads/{uuid}")))
                    .header(CONTENT_LENGTH, "8")
                    .body(Body::from(&b"12345678"[..]))
                    .expect("request"),
            )
            .await
            .expect("patch exact-limit chunk");
        assert_eq!(exact.status(), StatusCode::ACCEPTED);
        assert_eq!(
            exact
                .headers()
                .get(RANGE)
                .expect("range")
                .to_str()
                .expect("valid"),
            "0-7"
        );
    }

    #[tokio::test]
    async fn configured_upload_limit_rejects_larger_monolithic_upload() {
        let state = state_with_max_upload_chunk(true, 8).await;
        let payload = b"123456789";
        let digest = sha256_digest_of(payload);
        let response = oci_routes()
            .with_state(state)
            .oneshot(
                authenticated(Request::post(format!(
                    "/team/image/blobs/uploads/?digest={digest}"
                )))
                .header(CONTENT_LENGTH, payload.len().to_string())
                .body(Body::from(&payload[..]))
                .expect("request"),
            )
            .await
            .expect("monolithic upload");
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("error body");
        assert!(
            std::str::from_utf8(&body)
                .expect("utf8")
                .contains("SIZE_INVALID")
        );
    }

    // ------------------------------------------------------------------
    // WH-04 (plan-20260912 / ADR-WH-04): one `oci.manifest.published` per
    // fully successful publication; failures and non-publication requests
    // deliver nothing.
    // ------------------------------------------------------------------

    /// Recording fake transport (WH-09 seam): exact bodies + call counter.
    #[derive(Default)]
    struct RecordingTransport {
        calls: std::sync::atomic::AtomicUsize,
        bodies: std::sync::Mutex<Vec<bytes::Bytes>>,
        fail: bool,
    }

    impl RecordingTransport {
        fn calls(&self) -> usize {
            self.calls.load(std::sync::atomic::Ordering::SeqCst)
        }

        fn bodies(&self) -> Vec<bytes::Bytes> {
            self.bodies.lock().expect("bodies").clone()
        }
    }

    impl crate::jupiter::service::storage_event_transport::EventTransport for RecordingTransport {
        fn post(
            &self,
            _target: &crate::jupiter::service::storage_event_transport::EventTarget,
            body: bytes::Bytes,
        ) -> std::pin::Pin<
            Box<
                dyn std::future::Future<
                        Output = Result<
                            crate::jupiter::service::storage_event_transport::TransportSuccess,
                            crate::jupiter::service::storage_event_transport::TransportError,
                        >,
                    > + Send,
            >,
        > {
            self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            self.bodies.lock().expect("bodies").push(body);
            let fail = self.fail;
            Box::pin(async move {
                if fail {
                    Err(crate::jupiter::service::storage_event_transport::TransportError::Timeout)
                } else {
                    Ok(
                        crate::jupiter::service::storage_event_transport::TransportSuccess::Accepted2xx {
                            status: 200,
                        },
                    )
                }
            })
        }
    }

    /// Blocking recording transport for the AC4 delayed-send case: records at
    /// call time, then holds the future until released.
    struct BlockingTransport {
        calls: std::sync::atomic::AtomicUsize,
        bodies: std::sync::Mutex<Vec<bytes::Bytes>>,
        release: tokio::sync::watch::Sender<bool>,
    }

    impl BlockingTransport {
        fn new() -> Arc<Self> {
            let (release, _) = tokio::sync::watch::channel(false);
            Arc::new(Self {
                calls: std::sync::atomic::AtomicUsize::new(0),
                bodies: std::sync::Mutex::new(Vec::new()),
                release,
            })
        }

        fn calls(&self) -> usize {
            self.calls.load(std::sync::atomic::Ordering::SeqCst)
        }

        fn bodies(&self) -> Vec<bytes::Bytes> {
            self.bodies.lock().expect("bodies").clone()
        }

        fn release(&self) {
            let _ = self.release.send(true);
        }
    }

    impl crate::jupiter::service::storage_event_transport::EventTransport for BlockingTransport {
        fn post(
            &self,
            _target: &crate::jupiter::service::storage_event_transport::EventTarget,
            body: bytes::Bytes,
        ) -> std::pin::Pin<
            Box<
                dyn std::future::Future<
                        Output = Result<
                            crate::jupiter::service::storage_event_transport::TransportSuccess,
                            crate::jupiter::service::storage_event_transport::TransportError,
                        >,
                    > + Send,
            >,
        > {
            self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            self.bodies.lock().expect("bodies").push(body);
            let mut release = self.release.subscribe();
            Box::pin(async move {
                if !*release.borrow() {
                    let _ = release.changed().await;
                }
                Ok(
                    crate::jupiter::service::storage_event_transport::TransportSuccess::Accepted2xx {
                        status: 200,
                    },
                )
            })
        }
    }

    const WH04_INSTALLATION: &str = "it-wh04";

    fn wh04_emitter(
        config: &crate::config::Config,
        enabled: bool,
        transport: Arc<dyn crate::jupiter::service::storage_event_transport::EventTransport>,
        oci_repositories: Vec<String>,
    ) -> crate::jupiter::service::storage_event_emitter::StorageEventEmitter {
        let target_config = crate::config::StorageEventsTargetConfig {
            id: "ops-main".to_owned(),
            url: "https://events.example.invalid/ingest".to_owned(),
            secret_ref: "vault://secret/config/it/storage_events/targets/ops-main/hmac#value"
                .to_owned(),
            events: vec!["oci.manifest.published".to_owned()],
            git_paths: Vec::new(),
            oci_repositories,
            lfs_paths: Vec::new(),
            include_unscoped_lfs: false,
        };
        let secret = crate::config::secret::SecretString::new(
            "hex:1111111111111111111111111111111111111111111111111111111111111111",
        );
        let compiled = crate::jupiter::service::storage_event_transport::EventTarget::compile(
            &target_config.id,
            &target_config.url,
            &secret,
        )
        .expect("compile target");
        let mut config = config.clone();
        config.storage_events.enabled = enabled;
        config.storage_events.installation_id = Some(WH04_INSTALLATION.to_owned());
        crate::jupiter::service::storage_event_emitter::StorageEventEmitter::new_with_transport(
            &config,
            transport,
            vec![(target_config, compiled)],
        )
    }

    /// `state(true)` shape plus a recording emitter installed as the owner.
    async fn state_with_events(
        transport: Arc<RecordingTransport>,
        enabled: bool,
        oci_repositories: Vec<String>,
    ) -> MonoApiServiceState {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut config = isolated_config(temp_dir.path().join("config"));
        let (db_config, _db_schema) = test_db_config(temp_dir.path()).await;
        config.database = db_config;
        config.git = GitConfig {
            anonymous_access: true,
            push_auth: Some(PushAuth::Token),
            push_tokens: vec![PushTokenConfig {
                name: "test".to_owned(),
                token: "secret".to_owned(),
                paths: Some(vec!["/team".to_owned()]),
            }],
            ssh_receive_pack: Some(false),
        };
        config.storage_events.enabled = enabled;
        config.storage_events.installation_id = Some(WH04_INSTALLATION.to_owned());
        let mut storage = test_storage_with_config(temp_dir.path(), config.clone()).await;
        storage.oci_service = OciService {
            oci_storage: storage.oci_db_storage(),
            obj_storage: mock_object_storage(),
        };
        storage.set_storage_event_emitter(wh04_emitter(
            &config,
            enabled,
            transport,
            oci_repositories,
        ));
        storage
            .oci_service
            .oci_storage
            .put_blob_ref(
                "team/image",
                "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                0,
            )
            .await
            .expect("seed manifest config blob");
        state_with_storage(storage)
    }

    async fn wh04_shutdown(state: &MonoApiServiceState) {
        tokio::time::timeout(
            Duration::from_secs(3),
            state.storage.storage_event_emitter.shutdown(),
        )
        .await
        .expect("emitter shutdown within 3s");
    }

    async fn wh04_wait_calls(transport: &RecordingTransport, n: usize) {
        tokio::time::timeout(Duration::from_secs(2), async {
            loop {
                if transport.calls() >= n {
                    return;
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .expect("delivery within 2s");
    }

    fn wh04_envelope(body: &bytes::Bytes) -> serde_json::Value {
        serde_json::from_slice(body).expect("envelope json")
    }

    /// Sha256 hex digest of arbitrary bytes (blob seeding).
    fn sha256_digest_of(bytes: &[u8]) -> String {
        use sha2::Digest;
        let mut hasher = sha2::Sha256::new();
        hasher.update(bytes);
        format!("sha256:{}", hex::encode(hasher.finalize()))
    }

    #[tokio::test]
    async fn storage_event_publication_matrix() {
        // A fully successful tag publication delivers exactly one event whose
        // envelope carries this request's snapshot.
        let transport = Arc::new(RecordingTransport::default());
        let state = state_with_events(transport.clone(), true, vec!["team/image".to_owned()]).await;
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v1"))
                    .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::CREATED);
        wh04_wait_calls(&transport, 1).await;
        let bodies = transport.bodies();
        assert_eq!(bodies.len(), 1, "exactly one publication event");
        let envelope = wh04_envelope(&bodies[0]);
        let digest = compute_digest(manifest().as_bytes());
        assert_eq!(envelope["schema_version"], 1);
        assert_eq!(envelope["event_type"], "oci.manifest.published");
        assert_eq!(envelope["source"], "oci");
        assert_eq!(envelope["scope"]["oci_repository"], "team/image");
        assert!(envelope["scope"]["tenant_id"].is_null());
        assert!(envelope["scope"]["repo_path"].is_null());
        assert_eq!(envelope["data"]["digest"], digest.as_str());
        assert_eq!(envelope["data"]["reference"], "v1");
        assert_eq!(
            envelope["data"]["media_type"],
            "application/vnd.oci.image.manifest.v1+json"
        );
        assert_eq!(
            envelope["data"]["size"].as_u64().expect("size"),
            manifest().len() as u64
        );

        // A digest-form publication also delivers (reference = the digest).
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put(format!(
                    "/team/image/manifests/sha256:{}",
                    digest.hex()
                )))
                .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                .body(Body::from(manifest()))
                .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::CREATED);
        wh04_wait_calls(&transport, 2).await;
        let bodies = transport.bodies();
        assert_eq!(bodies.len(), 2, "repeat publication repeats the event");
        let envelope = wh04_envelope(&bodies[1]);
        assert_eq!(
            envelope["data"]["reference"],
            format!("sha256:{}", digest.hex())
        );

        // A different tag publishes its own snapshot.
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v2"))
                    .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::CREATED);
        wh04_wait_calls(&transport, 3).await;
        let bodies = transport.bodies();
        assert_eq!(bodies.len(), 3);
        assert_eq!(wh04_envelope(&bodies[2])["data"]["reference"], "v2");

        // A same-tag overwrite (v1 repointed at a changed manifest) publishes
        // the NEW content under the SAME reference — its own snapshot.
        let manifest_overwrite = manifest().replace(
            "\"layers\":[]",
            "\"layers\":[],\"annotations\":{\"it\":\"over\"}",
        );
        let digest_overwrite = compute_digest(manifest_overwrite.as_bytes());
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v1"))
                    .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                    .body(Body::from(manifest_overwrite.clone()))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::CREATED);
        wh04_wait_calls(&transport, 4).await;
        wh04_shutdown(&state).await;
        let bodies = transport.bodies();
        assert_eq!(bodies.len(), 4, "overwrite publishes its own event");
        let envelope = wh04_envelope(&bodies[3]);
        assert_eq!(envelope["data"]["reference"], "v1");
        assert_eq!(envelope["data"]["digest"], digest_overwrite.as_str());
        assert_eq!(
            envelope["data"]["size"].as_u64().expect("size"),
            manifest_overwrite.len() as u64
        );
        assert_eq!(
            envelope["data"]["media_type"],
            "application/vnd.oci.image.manifest.v1+json"
        );
        // Every publication gets a fresh UUID v4, pairwise distinct.
        let ids: Vec<String> = bodies
            .iter()
            .map(|body| {
                wh04_envelope(body)["event_id"]
                    .as_str()
                    .expect("id")
                    .to_owned()
            })
            .collect();
        let mut unique = ids.clone();
        unique.sort();
        unique.dedup();
        assert_eq!(unique.len(), ids.len(), "publication event ids must differ");
        for id in &ids {
            let parsed = uuid::Uuid::parse_str(id).expect("uuid");
            assert_eq!(
                parsed.get_version(),
                Some(uuid::Version::Random),
                "UUID v4 layout"
            );
        }
        assert_eq!(transport.calls(), 4, "no late delivery after drain");

        // Digest mismatch: publication rejected, nothing delivered; a blob
        // upload (not a manifest publication) delivers nothing either.
        let transport = Arc::new(RecordingTransport::default());
        let state = state_with_events(transport.clone(), true, vec!["team/image".to_owned()]).await;
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put(format!(
                    "/team/image/manifests/sha256:{}",
                    "0".repeat(64)
                )))
                .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                .body(Body::from(manifest()))
                .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let blob = b"wh04 blob bytes".to_vec();
        let blob_digest = sha256_digest_of(&blob);
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::post(format!(
                    "/team/image/blobs/uploads/?digest={blob_digest}"
                )))
                .header(CONTENT_LENGTH, blob.len().to_string())
                .body(Body::from(blob))
                .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::CREATED);
        tokio::time::sleep(Duration::from_millis(150)).await;
        assert_eq!(transport.calls(), 0, "no delivery for failures/blobs");
        wh04_shutdown(&state).await;
        assert_eq!(transport.calls(), 0, "no delivery after drain");

        // Filter mismatch: an authorized but unsubscribed repo publishes
        // successfully without any event (ADR-WH-01 exact repo match).
        let transport = Arc::new(RecordingTransport::default());
        let state = state_with_events(transport.clone(), true, vec!["team/image".to_owned()]).await;
        // Seed the config blob ref for the other repo so its publication is
        // a fully valid write.
        state
            .storage
            .oci_service
            .oci_storage
            .put_blob_ref(
                "team/other",
                "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                0,
            )
            .await
            .expect("seed other repo config blob");
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/other/manifests/v1"))
                    .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("response");
        // team/other is authorized by the /team token prefix but not in the
        // target's oci_repositories; the publication itself succeeds.
        assert_eq!(response.status(), StatusCode::CREATED);
        tokio::time::sleep(Duration::from_millis(150)).await;
        assert_eq!(transport.calls(), 0, "filter mismatch delivers nothing");
        wh04_shutdown(&state).await;
        assert_eq!(transport.calls(), 0, "no delivery after drain");

        // Emitter failure never changes the committed publication.
        let failing = Arc::new(RecordingTransport {
            fail: true,
            ..Default::default()
        });
        let state = state_with_events(failing.clone(), true, vec!["team/image".to_owned()]).await;
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v1"))
                    .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::CREATED);
        wh04_wait_calls(&failing, 1).await;
        wh04_shutdown(&state).await;
        assert_eq!(failing.calls(), 1);

        // Disabled emitter: publication succeeds, nothing delivered.
        let transport = Arc::new(RecordingTransport::default());
        let state =
            state_with_events(transport.clone(), false, vec!["team/image".to_owned()]).await;
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v1"))
                    .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::CREATED);
        tokio::time::sleep(Duration::from_millis(150)).await;
        assert_eq!(transport.calls(), 0, "disabled emitter delivers nothing");
        wh04_shutdown(&state).await;
        assert_eq!(transport.calls(), 0, "no delivery after drain");
    }

    /// AC4: a delivery blocked past a later publication still carries its own
    /// request's snapshot.
    #[tokio::test]
    async fn storage_event_delayed_snapshot() {
        let blocking = BlockingTransport::new();
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut config = isolated_config(temp_dir.path().join("config"));
        let (db_config, _db_schema) = test_db_config(temp_dir.path()).await;
        config.database = db_config;
        config.git = GitConfig {
            anonymous_access: true,
            push_auth: Some(PushAuth::Token),
            push_tokens: vec![PushTokenConfig {
                name: "test".to_owned(),
                token: "secret".to_owned(),
                paths: Some(vec!["/team".to_owned()]),
            }],
            ssh_receive_pack: Some(false),
        };
        config.storage_events.enabled = true;
        config.storage_events.installation_id = Some(WH04_INSTALLATION.to_owned());
        let mut storage = test_storage_with_config(temp_dir.path(), config.clone()).await;
        storage.oci_service = OciService {
            oci_storage: storage.oci_db_storage(),
            obj_storage: mock_object_storage(),
        };
        storage.set_storage_event_emitter(wh04_emitter(
            &config,
            true,
            blocking.clone(),
            vec!["team/image".to_owned()],
        ));
        storage
            .oci_service
            .oci_storage
            .put_blob_ref(
                "team/image",
                "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                0,
            )
            .await
            .expect("seed manifest config blob");
        let state = state_with_storage(storage);

        // Publication A lands while its delivery is blocked in transport.
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v1"))
                    .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                    .body(Body::from(manifest()))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::CREATED);
        tokio::time::timeout(Duration::from_secs(2), async {
            loop {
                if blocking.calls() >= 1 {
                    return;
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .expect("first delivery started");

        // Publication B (another manifest) lands while A's send is in flight.
        let manifest_b = manifest().replace(
            "\"layers\":[]",
            "\"layers\":[],\"annotations\":{\"it\":\"b\"}",
        );
        let response = oci_routes()
            .with_state(state.clone())
            .oneshot(
                authenticated(Request::put("/team/image/manifests/v2"))
                    .header(CONTENT_TYPE, "application/vnd.oci.image.manifest.v1+json")
                    .body(Body::from(manifest_b.clone()))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(response.status(), StatusCode::CREATED);
        tokio::time::timeout(Duration::from_secs(2), async {
            loop {
                if blocking.calls() >= 2 {
                    return;
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .expect("second delivery started");

        blocking.release();
        wh04_shutdown(&state).await;
        let bodies = blocking.bodies();
        assert_eq!(bodies.len(), 2, "exactly two deliveries after drain");
        let digest_a = compute_digest(manifest().as_bytes());
        let digest_b = compute_digest(manifest_b.as_bytes());
        let env_for = |digest: &str| {
            bodies
                .iter()
                .map(wh04_envelope)
                .find(|env| env["data"]["digest"] == digest)
                .unwrap_or_else(|| panic!("missing delivery for {digest}"))
        };
        let env_a = env_for(digest_a.as_str());
        assert_eq!(env_a["data"]["reference"], "v1");
        assert_eq!(
            env_a["data"]["media_type"],
            "application/vnd.oci.image.manifest.v1+json"
        );
        assert_eq!(
            env_a["data"]["size"].as_u64().expect("size"),
            manifest().len() as u64
        );
        let env_b = env_for(digest_b.as_str());
        assert_eq!(env_b["data"]["reference"], "v2");
        assert_eq!(
            env_b["data"]["media_type"],
            "application/vnd.oci.image.manifest.v1+json"
        );
        assert_eq!(
            env_b["data"]["size"].as_u64().expect("size"),
            manifest_b.len() as u64
        );
        assert_ne!(env_a["event_id"], env_b["event_id"]);
    }

    async fn state_with_push_auth(
        anonymous_access: bool,
        push_auth: PushAuth,
    ) -> (
        tempfile::TempDir,
        crate::jupiter::tests::TestSchemaGuard,
        MonoApiServiceState,
    ) {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut config = isolated_config(temp_dir.path().join("config"));
        let (db_config, db_schema) = test_db_config(temp_dir.path()).await;
        config.database = db_config;
        config.git = GitConfig {
            anonymous_access,
            push_auth: Some(push_auth),
            push_tokens: vec![PushTokenConfig {
                name: "test".to_owned(),
                token: "secret".to_owned(),
                paths: Some(vec!["/team".to_owned()]),
            }],
            ssh_receive_pack: Some(false),
        };
        let mut storage = test_storage_with_config(temp_dir.path(), config).await;
        storage.oci_service = OciService {
            oci_storage: storage.oci_db_storage(),
            obj_storage: mock_object_storage(),
        };
        (temp_dir, db_schema, state_with_storage(storage))
    }

    async fn seed_user_token(state: &MonoApiServiceState, id: i64, username: &str, token: &str) {
        use sea_orm::{ActiveModelTrait, Set};

        use crate::jupiter::storage::base_storage::StorageConnector;

        crate::callisto::access_token::ActiveModel {
            id: Set(id),
            username: Set(username.to_owned()),
            token: Set(token.to_owned()),
            created_at: Set(chrono::Utc::now().naive_utc()),
            ..Default::default()
        }
        .insert(state.storage.user_storage().get_connection())
        .await
        .expect("insert access_token");
    }

    async fn seed_blob_for_repo(state: &MonoApiServiceState, repo: &str, payload: &[u8]) -> String {
        let digest = compute_digest(payload);
        state
            .storage
            .oci_service
            .put_blob(digest.hex(), Bytes::copy_from_slice(payload).into_stream())
            .await
            .expect("put blob");
        state
            .storage
            .oci_service
            .oci_storage
            .put_blob_ref(repo, digest.as_str(), payload.len() as i64)
            .await
            .expect("put blob ref");
        digest.as_str().to_owned()
    }

    #[tokio::test]
    async fn user_token_scope_matrix() {
        let alice_token = "ocr03-alice-token";
        let upper_token = "ocr03-upper-token";
        let slash_token = "ocr03-slash-token";

        let (_token_dir, _token_schema, token_state) =
            state_with_push_auth(false, PushAuth::Token).await;
        seed_user_token(&token_state, 3001, "alice", alice_token).await;
        seed_user_token(&token_state, 3002, "Alice", upper_token).await;
        seed_user_token(&token_state, 3003, "alice/team", slash_token).await;

        let alice_digest = seed_blob_for_repo(&token_state, "alice/source", b"alice-layer").await;
        let other_digest = seed_blob_for_repo(&token_state, "other/source", b"other-layer").await;

        let with_token = |builder: axum::http::request::Builder, tok: &str| {
            builder.header(AUTHORIZATION, format!("Bearer {tok}"))
        };

        // AC1: push_auth=token, user token writes repo whose first segment == username -> succeeds.
        let write_own = oci_routes()
            .with_state(token_state.clone())
            .oneshot(
                with_token(Request::post("/alice/app/blobs/uploads/"), alice_token)
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("write own");
        assert_eq!(write_own.status(), StatusCode::ACCEPTED);

        // AC2: push_auth=token, user token writes repo whose first segment != username -> DENIED.
        let write_other = oci_routes()
            .with_state(token_state.clone())
            .oneshot(
                with_token(Request::post("/other/app/blobs/uploads/"), alice_token)
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("write other");
        assert_eq!(write_other.status(), StatusCode::FORBIDDEN);
        let body = to_bytes(write_other.into_body(), usize::MAX)
            .await
            .expect("body");
        assert!(std::str::from_utf8(&body).expect("utf8").contains("DENIED"));

        // Non-canonical usernames (uppercase or containing `/`) fail closed as DENIED.
        for (tok, repo) in [(upper_token, "alice/app"), (slash_token, "alice/team/app")] {
            let resp = oci_routes()
                .with_state(token_state.clone())
                .oneshot(
                    with_token(Request::post(format!("/{repo}/blobs/uploads/")), tok)
                        .body(Body::empty())
                        .expect("request"),
                )
                .await
                .expect("invalid username write");
            assert_eq!(resp.status(), StatusCode::FORBIDDEN);
            let body = to_bytes(resp.into_body(), usize::MAX).await.expect("body");
            assert!(std::str::from_utf8(&body).expect("utf8").contains("DENIED"));
        }

        // AC3: push_auth=token, user token reads repo whose first segment == username -> succeeds.
        let read_own = oci_routes()
            .with_state(token_state.clone())
            .oneshot(
                with_token(
                    Request::get(format!("/alice/source/blobs/{alice_digest}")),
                    alice_token,
                )
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("read own");
        assert_eq!(read_own.status(), StatusCode::OK);

        // AC6: push_auth=token, user token reads repo whose first segment != username -> DENIED.
        let read_other = oci_routes()
            .with_state(token_state.clone())
            .oneshot(
                with_token(
                    Request::get(format!("/other/source/blobs/{other_digest}")),
                    alice_token,
                )
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("read other");
        assert_eq!(read_other.status(), StatusCode::FORBIDDEN);
        let body = to_bytes(read_other.into_body(), usize::MAX)
            .await
            .expect("body");
        assert!(std::str::from_utf8(&body).expect("utf8").contains("DENIED"));

        // AC5: push_auth=token, user token mounts when source first segment == username -> succeeds.
        let mount_own = oci_routes()
            .with_state(token_state.clone())
            .oneshot(
                with_token(
                    Request::post(format!(
                        "/alice/target/blobs/uploads/?mount={alice_digest}&from=alice/source"
                    )),
                    alice_token,
                )
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("mount own");
        assert_eq!(mount_own.status(), StatusCode::CREATED);

        // AC7: push_auth=token, user token mounts when source first segment != username -> DENIED.
        let mount_other = oci_routes()
            .with_state(token_state.clone())
            .oneshot(
                with_token(
                    Request::post(format!(
                        "/alice/target/blobs/uploads/?mount={other_digest}&from=other/source"
                    )),
                    alice_token,
                )
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("mount other");
        assert_eq!(mount_other.status(), StatusCode::FORBIDDEN);
        let body = to_bytes(mount_other.into_body(), usize::MAX)
            .await
            .expect("body");
        assert!(std::str::from_utf8(&body).expect("utf8").contains("DENIED"));

        // push_auth=none (anonymous_access=false): valid user token reads and mounts across other segments.
        let (_none_dir, _none_schema, none_state) =
            state_with_push_auth(false, PushAuth::None).await;
        seed_user_token(&none_state, 3004, "alice", alice_token).await;
        let none_other_digest =
            seed_blob_for_repo(&none_state, "other/source", b"none-other-layer").await;

        // AC4: push_auth=none, valid user token reads repo whose first segment != username -> succeeds.
        let none_read_other = oci_routes()
            .with_state(none_state.clone())
            .oneshot(
                with_token(
                    Request::get(format!("/other/source/blobs/{none_other_digest}")),
                    alice_token,
                )
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("none read other");
        assert_eq!(none_read_other.status(), StatusCode::OK);

        // AC8: push_auth=none, user token mounts when source first segment != username -> succeeds.
        let none_mount_other = oci_routes()
            .with_state(none_state.clone())
            .oneshot(
                with_token(
                    Request::post(format!(
                        "/target/app/blobs/uploads/?mount={none_other_digest}&from=other/source"
                    )),
                    alice_token,
                )
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("none mount other");
        assert_eq!(none_mount_other.status(), StatusCode::CREATED);
    }

    #[tokio::test]
    async fn mega_repositories_and_repository_metadata_endpoints() {
        // Unauthorized when anonymous_access is false.
        let closed = oci_routes().with_state(state(false).await);
        let unauth_list = closed
            .clone()
            .oneshot(
                Request::get("/_mega/repositories")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(unauth_list.status(), StatusCode::UNAUTHORIZED);

        let unauth_detail = closed
            .oneshot(
                Request::get("/_mega/repository?name=team/app")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(unauth_detail.status(), StatusCode::UNAUTHORIZED);

        let app_state = state(true).await;

        // Seed a single-arch OCI image (team/single:v1) with config blob carrying os/arch.
        let cfg_bytes = br#"{"architecture":"arm64","os":"linux"}"#;
        let cfg_digest = compute_digest(cfg_bytes);
        app_state
            .storage
            .oci_service
            .put_blob(
                cfg_digest.hex(),
                Bytes::from_static(cfg_bytes).into_stream(),
            )
            .await
            .unwrap();
        app_state
            .storage
            .oci_service
            .oci_storage
            .put_blob_ref("team/single", cfg_digest.as_str(), cfg_bytes.len() as i64)
            .await
            .unwrap();
        let layer_bytes = b"compressed-layer-payload";
        let layer_digest = compute_digest(layer_bytes);
        app_state
            .storage
            .oci_service
            .oci_storage
            .put_blob_ref("team/single", layer_digest.as_str(), 4096)
            .await
            .unwrap();
        let single_manifest_json = serde_json::json!({
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": cfg_digest.as_str(),
                "size": cfg_bytes.len() as i64
            },
            "layers": [{
                "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                "digest": layer_digest.as_str(),
                "size": 4096
            }]
        });
        let single_manifest_bytes = serde_json::to_vec(&single_manifest_json).unwrap();
        let single_manifest_digest = compute_digest(&single_manifest_bytes);
        app_state
            .storage
            .oci_service
            .put_manifest(
                single_manifest_digest.hex(),
                Bytes::from(single_manifest_bytes.clone()).into_stream(),
            )
            .await
            .unwrap();
        app_state
            .storage
            .oci_service
            .oci_storage
            .put_manifest(
                "team/single",
                single_manifest_digest.as_str(),
                "application/vnd.oci.image.manifest.v1+json",
                single_manifest_bytes.len() as i64,
            )
            .await
            .unwrap();
        app_state
            .storage
            .oci_service
            .oci_storage
            .upsert_tag("team/single", "v1", single_manifest_digest.as_str())
            .await
            .unwrap();

        tokio::time::sleep(Duration::from_millis(20)).await;

        // Seed an OCI index image (team/multi:latest) with real platform + attestation entry.
        let child_layer_bytes = b"multi-layer";
        let child_layer_digest = compute_digest(child_layer_bytes);
        app_state
            .storage
            .oci_service
            .oci_storage
            .put_blob_ref("team/multi", child_layer_digest.as_str(), 10_000)
            .await
            .unwrap();
        let child_manifest_bytes = serde_json::to_vec(&serde_json::json!({
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": cfg_digest.as_str(),
                "size": 500
            },
            "layers": [{
                "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                "digest": child_layer_digest.as_str(),
                "size": 10_000
            }]
        }))
        .unwrap();
        let child_manifest_digest = compute_digest(&child_manifest_bytes);
        app_state
            .storage
            .oci_service
            .put_manifest(
                child_manifest_digest.hex(),
                Bytes::from(child_manifest_bytes.clone()).into_stream(),
            )
            .await
            .unwrap();
        app_state
            .storage
            .oci_service
            .oci_storage
            .put_manifest(
                "team/multi",
                child_manifest_digest.as_str(),
                "application/vnd.oci.image.manifest.v1+json",
                child_manifest_bytes.len() as i64,
            )
            .await
            .unwrap();
        let index_bytes = serde_json::to_vec(&serde_json::json!({
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": child_manifest_digest.as_str(),
                    "size": child_manifest_bytes.len() as i64,
                    "platform": { "os": "linux", "architecture": "amd64" }
                },
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": single_manifest_digest.as_str(),
                    "size": 999,
                    "annotations": { "vnd.docker.reference.type": "attestation-manifest" },
                    "platform": { "os": "unknown", "architecture": "unknown" }
                }
            ]
        }))
        .unwrap();
        let index_digest = compute_digest(&index_bytes);
        app_state
            .storage
            .oci_service
            .put_manifest(
                index_digest.hex(),
                Bytes::from(index_bytes.clone()).into_stream(),
            )
            .await
            .unwrap();
        app_state
            .storage
            .oci_service
            .oci_storage
            .put_manifest(
                "team/multi",
                index_digest.as_str(),
                "application/vnd.oci.image.index.v1+json",
                index_bytes.len() as i64,
            )
            .await
            .unwrap();
        app_state
            .storage
            .oci_service
            .oci_storage
            .upsert_tag("team/multi", "latest", index_digest.as_str())
            .await
            .unwrap();

        let router = oci_routes().with_state(app_state);

        // Paginated list ordered by last_pushed_at DESC.
        let list_resp = router
            .clone()
            .oneshot(
                Request::get("/_mega/repositories?page=1&per_page=1")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(list_resp.status(), StatusCode::OK);
        let list_json: serde_json::Value =
            serde_json::from_slice(&to_bytes(list_resp.into_body(), 16_384).await.unwrap())
                .unwrap();
        assert_eq!(list_json["total"], 2);
        assert_eq!(list_json["page"], 1);
        assert_eq!(list_json["per_page"], 1);
        assert_eq!(list_json["items"][0]["name"], "team/multi");
        assert_eq!(list_json["items"][0]["latest_tag"], "latest");
        assert_eq!(list_json["items"][0]["tag_count"], 1);
        assert_eq!(list_json["items"][0]["repository_size_bytes"], 10_000);

        // Single-arch repository detail resolves os/arch from config blob & layer sizes.
        let single_resp = router
            .clone()
            .oneshot(
                Request::get("/_mega/repository?name=team%2Fsingle&page=1&per_page=5")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(single_resp.status(), StatusCode::OK);
        let single_json: serde_json::Value =
            serde_json::from_slice(&to_bytes(single_resp.into_body(), 16_384).await.unwrap())
                .unwrap();
        assert_eq!(single_json["name"], "team/single");
        assert_eq!(single_json["latest_tag"], "v1");
        assert_eq!(single_json["tags_total"], 1);
        assert_eq!(single_json["tags"][0]["tag"], "v1");
        assert_eq!(single_json["tags"][0]["artifact_type"], "Image");
        assert_eq!(
            single_json["tags"][0]["size_bytes"],
            4096 + cfg_bytes.len() as u64
        );
        assert_eq!(single_json["tags"][0]["platforms"][0]["os"], "linux");
        assert_eq!(
            single_json["tags"][0]["platforms"][0]["architecture"],
            "arm64"
        );

        // Multi-arch index filters out attestation manifest and computes child manifest size.
        let multi_resp = router
            .clone()
            .oneshot(
                Request::get("/_mega/repository?name=team%2Fmulti")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(multi_resp.status(), StatusCode::OK);
        let multi_json: serde_json::Value =
            serde_json::from_slice(&to_bytes(multi_resp.into_body(), 16_384).await.unwrap())
                .unwrap();
        assert_eq!(multi_json["tags"][0]["size_bytes"], 10_500);
        assert_eq!(
            multi_json["tags"][0]["platforms"].as_array().unwrap().len(),
            1
        );
        assert_eq!(multi_json["tags"][0]["platforms"][0]["os"], "linux");
        assert_eq!(
            multi_json["tags"][0]["platforms"][0]["architecture"],
            "amd64"
        );

        // Unknown repo -> 404; invalid pagination -> 400.
        let missing = router
            .clone()
            .oneshot(
                Request::get("/_mega/repository?name=team%2Fmissing")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(missing.status(), StatusCode::NOT_FOUND);

        let bad_page = router
            .oneshot(
                Request::get("/_mega/repositories?page=0")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(bad_page.status(), StatusCode::BAD_REQUEST);
    }
}
