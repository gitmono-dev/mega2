//! This module contains handlers for handling requests related to Git LFS (Large File Storage).
//!
//! The handlers in this module are responsible for handling various Git LFS operations such as
//! retrieving locks, verifying locks, creating and deleting locks, processing batch requests,
//! downloading and uploading objects, etc.
//!
//! Each handler corresponds to a specific endpoint or operation in the Git LFS protocol.
//! Error handling is done to return appropriate responses in case of success or failure.
//! These handlers are used in an Axum-based web application to handle Git LFS requests.
//!
//! # References
//!
//! - Git LFS Documentation: [https://git-lfs.github.com/](https://git-lfs.github.com/)
//! - Axum Documentation: [https://docs.rs/axum/](https://docs.rs/axum/)
//!
//! # Note
//!
//! Add more specific details and examples as needed to describe each handler's functionality.
//!
//! # Examples and Usage
//!
//! - `lfs_retrieve_lock`: Handles retrieving locks for Git LFS objects.
//! - `lfs_verify_lock`: Handles verifying locks for Git LFS objects.
//! - `lfs_create_lock`: Handles creating locks for Git LFS objects.
//! - `lfs_delete_lock`: Handles deleting locks for Git LFS objects.
//! - `lfs_process_batch`: Handles batch processing requests for Git LFS objects.
//! - `lfs_download_object`: Handles downloading Git LFS objects.
//! - `lfs_upload_object`: Handles uploading Git LFS objects.
//!
//! # Errors
//!
//! The handlers return `Result<Response, (StatusCode, String)>` to handle success or error cases.
//! Error responses are constructed with appropriate status codes and error messages.
//!
//! # Panics
//!
//! The code in these handlers is designed to handle errors gracefully and avoid panics.
//! However, certain unexpected situations might lead to panics, which should be minimized.
//!
//! # Security Considerations
//!
//! Ensure proper authentication and authorization mechanisms are implemented
//! when using these handlers in a web application to prevent unauthorized access.
use std::fmt;

use axum::{
    Extension, Json,
    body::{Body, HttpBody},
    extract::{Path, Query, State},
    http::{
        HeaderMap, HeaderValue, Request, StatusCode,
        header::{AUTHORIZATION, CONTENT_ENCODING, CONTENT_LENGTH, CONTENT_TYPE, WWW_AUTHENTICATE},
    },
    response::Response,
};
use base64::Engine;
use chrono::{Duration as ChronoDuration, Utc};
use futures::{StreamExt, TryStreamExt};
use rand::RngExt;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{MonoApiServiceState, api_doc::LFS_TAG, oauth::bearer_token_from_authorization_value},
    ceres::lfs::{
        handler,
        lfs_structs::{
            Action, BatchRequest, BatchResponse, LockList, LockListQuery, LockRequest,
            LockResponse, Operation, RequestObject, UnlockRequest, UnlockResponse,
            VerifiableLockList, VerifiableLockRequest,
        },
    },
    common::errors::GitLFSError,
    config::{GitConfig, PushAuth, PushPolicy},
    contract::{
        git_protocol::{lookup_push_token, token_covers_repo},
        policy::{
            ActionEnum,
            enforcement::Enforcement,
            guard::cedar_guard::{ANONYMOUS_PRINCIPAL_ID, GuardResource, authorize_http_action},
            scope::RequestScope,
        },
    },
};

const LFS_CONTENT_TYPE: &str = "application/vnd.git-lfs+json";
const LFS_STREAM_CONTENT_TYPE: &str = "application/octet-stream";
pub(crate) const LFS_UPLOAD_GRANT_HEADER: &str = "X-Mega-LFS-Upload-Grant";
pub(crate) const LFS_UPLOAD_GRANT_TTL_SECS: u64 = 3600;

/// Redacted wrapper for a review-mode LFS fallback upload grant token (BRH-23).
/// Both `Debug` and `Display` always emit `[REDACTED]` so issuer and PUT
/// verifier code paths cannot accidentally leak plaintext grants into logs.
#[derive(Clone, PartialEq, Eq)]
pub(crate) struct RedactedLfsUploadGrant(String);

impl RedactedLfsUploadGrant {
    fn generate() -> Self {
        let mut raw = [0u8; 32];
        rand::rng().fill(&mut raw);
        Self(hex::encode(raw))
    }

    pub(crate) fn sha256_hex(&self) -> String {
        hex::encode(Sha256::digest(self.0.as_bytes()))
    }

    fn into_header_value(self) -> String {
        self.0
    }
}

impl fmt::Debug for RedactedLfsUploadGrant {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("[REDACTED]")
    }
}

impl fmt::Display for RedactedLfsUploadGrant {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("[REDACTED]")
    }
}

/// Redis payload stored under the SHA-256 hashed grant key (BRH-23/BRH-25).
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub(crate) struct LfsUploadGrantRecord {
    pub oid: String,
    pub size: i64,
    pub username: String,
}

pub(crate) fn lfs_upload_grant_redis_key(prefix: &str, grant: &RedactedLfsUploadGrant) -> String {
    format!("{prefix}:lfs:upload_grant:{}", grant.sha256_hex())
}

/// Parses `X-Mega-LFS-Upload-Grant` from request headers into a redacted
/// wrapper (shared between BRH-23 issuer tests and BRH-25 PUT verification).
pub(crate) fn parse_lfs_upload_grant_header(headers: &HeaderMap) -> Option<RedactedLfsUploadGrant> {
    let raw = headers
        .get(LFS_UPLOAD_GRANT_HEADER)
        .and_then(|v| v.to_str().ok())?
        .trim();
    if raw.is_empty() {
        return None;
    }
    Some(RedactedLfsUploadGrant(raw.to_owned()))
}

/// Verifies a review-mode mega2 fallback LFS PUT request's
/// `X-Mega-LFS-Upload-Grant` header against Redis (single hashed-key `GET`,
/// BRH-25) before reading any request body bytes or writing object storage.
async fn verify_review_lfs_upload_grant(
    state: &MonoApiServiceState,
    headers: &HeaderMap,
    oid: &str,
) -> Result<LfsUploadGrantRecord, Box<Response<Body>>> {
    let Some(grant) = parse_lfs_upload_grant_header(headers) else {
        return Err(Box::new(lfs_error_response(
            StatusCode::UNAUTHORIZED,
            "LFS upload grant required".to_owned(),
        )));
    };
    let key = lfs_upload_grant_redis_key(&state.git_object_cache.prefix, &grant);
    let mut conn = state.git_object_cache.connection.clone();
    let stored: Option<String> = match ::redis::cmd("GET").arg(&key).query_async(&mut conn).await {
        Ok(val) => val,
        Err(err) => {
            tracing::error!(error = %err, "Failed to verify review LFS upload grant in Redis");
            return Err(Box::new(lfs_error_response(
                StatusCode::INTERNAL_SERVER_ERROR,
                "failed to verify LFS upload grant".to_owned(),
            )));
        }
    };
    let Some(raw_json) = stored else {
        return Err(Box::new(lfs_error_response(
            StatusCode::UNAUTHORIZED,
            "invalid or expired LFS upload grant".to_owned(),
        )));
    };
    let Ok(record) = serde_json::from_str::<LfsUploadGrantRecord>(&raw_json) else {
        return Err(Box::new(lfs_error_response(
            StatusCode::UNAUTHORIZED,
            "invalid LFS upload grant".to_owned(),
        )));
    };
    if !record.oid.eq_ignore_ascii_case(oid) {
        return Err(Box::new(lfs_error_response(
            StatusCode::UNAUTHORIZED,
            "LFS upload grant does not match object ID".to_owned(),
        )));
    }
    Ok(record)
}

/// Rejects any non-`identity` `Content-Encoding` header on review LFS object
/// PUT requests with `415 Unsupported Media Type` before allocating buffers or
/// reading body bytes (BRH-30). Git LFS `basic` transfers upload raw
/// content-addressed `application/octet-stream` bytes (SHA-256 == `{oid}`).
fn reject_non_identity_content_encoding(headers: &HeaderMap) -> Result<(), Box<Response<Body>>> {
    for raw in headers.get_all(CONTENT_ENCODING) {
        let Ok(value) = raw.to_str() else {
            return Err(Box::new(lfs_error_response(
                StatusCode::UNSUPPORTED_MEDIA_TYPE,
                "Content-Encoding is not supported for LFS object uploads".to_owned(),
            )));
        };
        for coding in value.split(',') {
            let trimmed = coding.trim();
            if !trimmed.is_empty() && !trimmed.eq_ignore_ascii_case("identity") {
                return Err(Box::new(lfs_error_response(
                    StatusCode::UNSUPPORTED_MEDIA_TYPE,
                    "Content-Encoding is not supported for LFS object uploads; send raw uncompressed bytes".to_owned(),
                )));
            }
        }
    }
    Ok(())
}

/// Validates the authorized size (including the BRH-29 32 MiB review fallback
/// hard cap) and any declared `Content-Length` header(s) on a review LFS object
/// PUT before reading body bytes (BRH-32 / BRH-29). Requests without
/// `Content-Length` (such as `libra`'s HTTP/1.1 `Transfer-Encoding: chunked` or
/// `h2c` streaming uploads) are permitted and bounded by `grant_size` during
/// body reading instead of returning 411.
fn validate_review_put_content_length(
    headers: &HeaderMap,
    grant_size: i64,
) -> Result<usize, Box<Response<Body>>> {
    if grant_size > handler::MAX_REVIEW_FALLBACK_LFS_BYTES {
        return Err(Box::new(lfs_error_response(
            StatusCode::BAD_REQUEST,
            format!(
                "LFS upload grant size {} exceeds review fallback limit of {} bytes; configure s3compatible presigned uploads for larger objects",
                grant_size,
                handler::MAX_REVIEW_FALLBACK_LFS_BYTES
            ),
        )));
    }
    let expected = usize::try_from(grant_size).map_err(|_| {
        Box::new(lfs_error_response(
            StatusCode::BAD_REQUEST,
            "invalid authorized LFS object size".to_owned(),
        ))
    })?;
    let expected_u64 = expected as u64;
    for raw in headers.get_all(CONTENT_LENGTH) {
        let parsed = raw.to_str().ok().and_then(|s| s.trim().parse::<u64>().ok());
        if parsed != Some(expected_u64) {
            return Err(Box::new(lfs_error_response(
                StatusCode::BAD_REQUEST,
                "Content-Length does not match authorized LFS object size".to_owned(),
            )));
        }
    }
    Ok(expected)
}

#[cfg(test)]
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
struct ReviewBodyReadStats {
    rejected_by_size_hint: bool,
    ptr_before: usize,
    cap_before: usize,
    ptr_after: usize,
    cap_after: usize,
}

/// Reads a review LFS PUT request body up to `expected_len` bytes (which
/// `validate_review_put_content_length` already guarantees is in
/// `0..=MAX_REVIEW_FALLBACK_LFS_BYTES`, BRH-29). Checks
/// `body.size_hint().lower() > expected_len as u64` before allocating or
/// polling any frame (returning `413` with zero allocation, BRH-31), then
/// preallocates `Vec::with_capacity(expected_len)` for zero-reallocation
/// reading. Aborts immediately with `413` if any incoming chunk pushes the
/// cumulative total past `expected_len` (without polling subsequent frames),
/// or `400` if EOF arrives with fewer than `expected_len` bytes (BRH-32).
async fn read_review_lfs_body_bounded(
    body: Body,
    expected_len: usize,
) -> Result<Vec<u8>, Box<Response<Body>>> {
    read_review_lfs_body_bounded_inner(
        body,
        expected_len,
        #[cfg(test)]
        None,
    )
    .await
}

async fn read_review_lfs_body_bounded_inner(
    body: Body,
    expected_len: usize,
    #[cfg(test)] stats: Option<&mut ReviewBodyReadStats>,
) -> Result<Vec<u8>, Box<Response<Body>>> {
    if body.size_hint().lower() > expected_len as u64 {
        #[cfg(test)]
        if let Some(s) = stats {
            s.rejected_by_size_hint = true;
        }
        return Err(Box::new(lfs_error_response(
            StatusCode::PAYLOAD_TOO_LARGE,
            "LFS object upload exceeds authorized size".to_owned(),
        )));
    }
    let mut buf = Vec::with_capacity(expected_len);
    #[cfg(test)]
    let ptr_before = buf.as_ptr() as usize;
    #[cfg(test)]
    let cap_before = buf.capacity();
    let mut stream = body.into_data_stream();
    while let Some(chunk_res) = stream.next().await {
        let chunk = chunk_res.map_err(|e| {
            Box::new(lfs_error_response(
                StatusCode::BAD_REQUEST,
                format!("failed to read LFS object request body: {e}"),
            ))
        })?;
        if buf
            .len()
            .checked_add(chunk.len())
            .is_none_or(|total| total > expected_len)
        {
            return Err(Box::new(lfs_error_response(
                StatusCode::PAYLOAD_TOO_LARGE,
                "LFS object upload exceeds authorized size".to_owned(),
            )));
        }
        buf.extend_from_slice(&chunk);
    }
    if buf.len() != expected_len {
        return Err(Box::new(lfs_error_response(
            StatusCode::BAD_REQUEST,
            "LFS object upload body shorter than authorized size".to_owned(),
        )));
    }
    #[cfg(test)]
    if let Some(s) = stats {
        s.ptr_before = ptr_before;
        s.cap_before = cap_before;
        s.ptr_after = buf.as_ptr() as usize;
        s.cap_after = buf.capacity();
    }
    Ok(buf)
}

async fn issue_review_fallback_upload_grants(
    state: &MonoApiServiceState,
    username: &str,
    batch_res: &mut handler::BatchProcessResult,
) -> Result<(), String> {
    if batch_res.fallback_upload_indices.is_empty() {
        return Ok(());
    }

    let expires_at =
        (Utc::now() + ChronoDuration::seconds(LFS_UPLOAD_GRANT_TTL_SECS as i64)).to_rfc3339();
    let mut pipe = ::redis::pipe();
    let mut grants: Vec<(usize, RedactedLfsUploadGrant)> =
        Vec::with_capacity(batch_res.fallback_upload_indices.len());

    for &idx in &batch_res.fallback_upload_indices {
        let obj = &batch_res.response.objects[idx];
        let grant = RedactedLfsUploadGrant::generate();
        let key = lfs_upload_grant_redis_key(&state.git_object_cache.prefix, &grant);
        let record = LfsUploadGrantRecord {
            oid: obj.oid.clone(),
            size: obj.size,
            username: username.to_owned(),
        };
        let payload = serde_json::to_string(&record)
            .map_err(|e| format!("failed to serialize LFS upload grant record: {e}"))?;
        pipe.set_ex(key, payload, LFS_UPLOAD_GRANT_TTL_SECS);
        grants.push((idx, grant));
    }

    let mut conn = state.git_object_cache.connection.clone();
    if let Err(err) = pipe.query_async::<()>(&mut conn).await {
        tracing::error!(error = %err, "Failed to persist review LFS upload grant in Redis");
        return Err("failed to persist review LFS upload grant".to_owned());
    }

    for (idx, grant) in grants {
        if let Some(actions) = batch_res.response.objects[idx].actions.as_mut()
            && let Some(link) = actions.get_mut(&Action::Upload)
        {
            link.header.insert(
                LFS_UPLOAD_GRANT_HEADER.to_owned(),
                grant.into_header_value(),
            );
            link.expires_at = expires_at.clone();
        }
    }

    Ok(())
}

/// The repository path prefix of an LFS request (the segment before
/// `/info/lfs/`), captured by `rewrite_lfs_request_uri` before that prefix is
/// stripped for routing. Empty when the request did not carry a repo prefix
/// (e.g. the internal `/api/v1/lfs` mount). Used to namespace LFS locks and
/// FastCDC Media object keys per repository.
#[derive(Clone, Debug, Default)]
pub struct LfsRepoContext(pub String);

/// Resolves the repo path prefix from the optional request extension. The
/// extension is inserted by `rewrite_lfs_request_uri` for every request served
/// through the HTTP server, but the extractor is optional so that handlers
/// reached without that layer (e.g. direct tests of `app()`) degrade to the
/// empty repo (legacy bare-ref lock key) instead of returning `500`.
fn lfs_repo_path(ctx: Option<Extension<LfsRepoContext>>) -> String {
    ctx.map(|Extension(c)| c.0).unwrap_or_default()
}

pub fn lfs_routes() -> OpenApiRouter<MonoApiServiceState> {
    let router = OpenApiRouter::new()
        .routes(routes!(lfs_upload_object))
        .routes(routes!(lfs_download_object))
        .routes(routes!(list_locks))
        .routes(routes!(create_lock))
        .routes(routes!(list_locks_for_verification))
        .routes(routes!(delete_lock))
        .routes(routes!(lfs_process_batch));
    #[cfg(feature = "fastcdc")]
    let router = router.merge(crate::api::router::lfs_media::media_routes());
    router
}

/// The [LFS Server Discovery](https://github.com/git-lfs/git-lfs/blob/main/docs/api/server-discovery.md)
/// document describes the server LFS discovery protocol.
/// Example:
/// Git remote: https://git-server.com/foo/bar
/// LFS server: https://git-server.com/foo/bar.git/info/lfs
/// Locks API: https://git-server.com/foo/bar.git/info/lfs/locks
///
/// We expose both `/info/lfs` (standard Git LFS discovery path) and `/api/v1/lfs`
/// (versioned REST path for internal consistency). Both paths serve identical handlers.
///
/// For OpenAPI documentation, we only register `/api/v1/lfs` paths to avoid duplication.
/// The `/info/lfs` paths are still available at runtime for Git LFS client compatibility.
pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    // Only register /api/v1/lfs for OpenAPI to avoid path duplication
    // /info/lfs paths are still available at runtime via the main router
    OpenApiRouter::new().nest("/api/v1/lfs", lfs_routes())
}

/// Maps GitLFSError to HTTP status code and message.
///
/// This is a temporary workaround until handler layer returns typed errors instead of
/// GitLFSError::GeneralError(String). The string matching approach is fragile but necessary
/// because:
/// 1. LFS routes need to return LFS-specific JSON format (application/vnd.git-lfs+json)
/// 2. Handler layer currently only returns GitLFSError::GeneralError(String)
/// 3. We need to map errors to appropriate HTTP status codes (404/400/500)
///
/// TODO: Refactor handler layer to use typed GitLFSError variants (NotFound, InvalidInput, etc.)
/// and replace this function with direct pattern matching on error types.
fn map_lfs_error<E: ToString>(err: E) -> (StatusCode, String) {
    let msg = err.to_string();
    // Match common error patterns from handler layer (case-sensitive to avoid over-matching).
    if msg.contains("Not found") || msg.contains("not found") || msg.contains("doesn't exist") {
        (StatusCode::NOT_FOUND, msg)
    } else if msg.contains("Invalid") || msg.contains("invalid") || msg.contains("Bad request") {
        (StatusCode::BAD_REQUEST, msg)
    } else {
        (StatusCode::INTERNAL_SERVER_ERROR, msg)
    }
}

fn lfs_error_response(code: StatusCode, msg: String) -> Response<Body> {
    let error_body = serde_json::json!({ "message": msg }).to_string();
    lfs_response(code, LFS_CONTENT_TYPE, Body::from(error_body))
}

fn lfs_json_response(code: StatusCode, body: String) -> Response<Body> {
    lfs_response(code, LFS_CONTENT_TYPE, Body::from(body))
}

fn lfs_response(code: StatusCode, content_type: &'static str, body: Body) -> Response<Body> {
    let mut response = Response::new(body);
    *response.status_mut() = code;
    response
        .headers_mut()
        .insert(CONTENT_TYPE, HeaderValue::from_static(content_type));
    response
}

/// LFS operation category for access control: reads (download / lock listing)
/// vs writes (upload / lock create / unlock).
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum LfsAccess {
    Read,
    Write,
}

/// Pure LFS access-control policy, mirroring the Git smart-protocol model:
/// reads follow `git.anonymous_access` (like upload-pack/fetch), writes always
/// require an authenticated caller (like receive-pack/push).
fn lfs_access_allowed(access: LfsAccess, anonymous_access: bool, authenticated: bool) -> bool {
    match access {
        LfsAccess::Read => anonymous_access || authenticated,
        LfsAccess::Write => authenticated,
    }
}

/// Extracts the mono access token from an `Authorization` header, supporting
/// both `Bearer <token>` and HTTP Basic auth (token in the password field) —
/// the same credential shapes accepted by the Git smart-HTTP transport that
/// git-lfs reuses for the hybrid LFS API.
fn lfs_token_from_headers(headers: &HeaderMap) -> Option<String> {
    let value = headers.get(AUTHORIZATION).and_then(|v| v.to_str().ok())?;
    if let Some(bearer) = bearer_token_from_authorization_value(value) {
        return Some(bearer.to_owned());
    }
    let stripped = value
        .strip_prefix("Basic ")
        .or_else(|| value.strip_prefix("basic "))?;
    let decoded = base64::engine::general_purpose::STANDARD
        .decode(stripped.trim())
        .ok()?;
    let decoded = String::from_utf8(decoded).ok()?;
    // Basic auth is "username:password"; the token lives in the password field.
    decoded.split(':').nth(1).map(str::to_owned)
}

/// Resolves the authenticated username from the request credentials using the
/// unique-owner, no-subscriber PAT query (`authenticate_traces_access_token`,
/// BRH-20), or `None` when no valid unique-owner token is presented.
async fn lfs_authenticated_user(
    state: &MonoApiServiceState,
    headers: &HeaderMap,
) -> Option<String> {
    let token = lfs_token_from_headers(headers)?;
    match state
        .storage
        .user_storage()
        .authenticate_traces_access_token(&token)
        .await
    {
        Ok(Some(auth)) => Some(auth.username().to_owned()),
        _ => None,
    }
}

/// Builds a `401` LFS response that asks the client to retry with credentials.
fn lfs_auth_challenge() -> Response<Body> {
    let mut response = lfs_error_response(
        StatusCode::UNAUTHORIZED,
        "authentication required".to_owned(),
    );
    response.headers_mut().insert(
        WWW_AUTHENTICATE,
        HeaderValue::from_static("Basic realm=\"Mega\", Bearer realm=\"Mega\""),
    );
    response
}

/// Trunk / storage-only LFS gate aligned with `git.push_auth` (ADR-LF-01/02).
/// Does not consult `UserStorage`. Empty `repo_path` is treated as `/`.
fn enforce_trunk_lfs_access(
    git: &GitConfig,
    headers: &HeaderMap,
    access: LfsAccess,
    repo_path: &str,
) -> Result<(), Box<Response<Body>>> {
    let path = if repo_path.is_empty() { "/" } else { repo_path };
    match git.push_auth {
        Some(PushAuth::None) => Ok(()),
        Some(PushAuth::Token) => {
            let matched = lfs_token_from_headers(headers)
                .as_deref()
                .and_then(|presented| lookup_push_token(&git.push_tokens, presented));
            match access {
                LfsAccess::Read => {
                    if git.anonymous_access || matched.is_some() {
                        Ok(())
                    } else {
                        Err(Box::new(lfs_auth_challenge()))
                    }
                }
                LfsAccess::Write => match matched {
                    None => Err(Box::new(lfs_auth_challenge())),
                    Some(token) if token_covers_repo(token, path) => Ok(()),
                    Some(_) => Err(Box::new(lfs_error_response(
                        StatusCode::FORBIDDEN,
                        format!("token is not authorized for path {path}"),
                    ))),
                },
            }
        }
        // Trunk boot requires explicit push_auth; fail-closed if somehow absent.
        None => Err(Box::new(lfs_auth_challenge())),
    }
}

/// Enforces the LFS access policy for the given operation, returning a ready
/// denial response when the caller is not permitted.
///
/// Trunk uses [`enforce_trunk_lfs_access`] (static `push_auth`). Review keeps
/// the `UserStorage` mono access-token model. The challenge is boxed because
/// it is the rare arm: an unboxed `Response<Body>` would put 128 bytes of
/// denial into every permitted request's return value too
/// (`clippy::result_large_err`).
async fn enforce_lfs_access(
    state: &MonoApiServiceState,
    headers: &HeaderMap,
    access: LfsAccess,
    repo_path: &str,
) -> Result<Option<String>, Box<Response<Body>>> {
    let config = state.storage.config();
    if config.monorepo.push_policy == PushPolicy::Trunk {
        return enforce_trunk_lfs_access(&config.git, headers, access, repo_path).map(|()| None);
    }
    let anonymous_access = config.git.anonymous_access;
    let mut user = lfs_authenticated_user(state, headers).await;
    if user.is_none() {
        let cookie = headers
            .get(axum::http::header::COOKIE)
            .and_then(|v| v.to_str().ok());
        user = state
            .session_store
            .load_user(cookie)
            .await
            .ok()
            .flatten()
            .map(|user| user.username);
    }
    let enforcement = Enforcement::parse(&config.cedar.enforcement).unwrap_or(Enforcement::Enforce);
    let path = if repo_path.is_empty() { "/" } else { repo_path };
    let decision = authorize_http_action(
        state,
        "User",
        user.as_deref().unwrap_or(ANONYMOUS_PRINCIPAL_ID),
        match access {
            LfsAccess::Read => ActionEnum::PullRepo,
            LfsAccess::Write => ActionEnum::PushRepo,
        },
        &GuardResource::Path(path.to_owned()),
        &RequestScope::Unconstrained,
    );
    if decision.is_err() {
        return Err(Box::new(lfs_error_response(
            StatusCode::FORBIDDEN,
            "repository access denied".to_owned(),
        )));
    }
    if access == LfsAccess::Read && enforcement == Enforcement::Enforce {
        return Ok(user);
    }
    if lfs_access_allowed(access, anonymous_access, user.is_some()) {
        Ok(user)
    } else {
        Err(Box::new(lfs_auth_challenge()))
    }
}

/// List LFS locks
///
#[utoipa::path(
    get,
    path = "/locks",
    params(
        ("path" = Option<String>, Query, description = "Filter locks by file path"),
        ("id" = Option<String>, Query, description = "Filter locks by lock ID"),
        ("limit" = Option<String>, Query, description = "Maximum number of locks to return"),
        ("refspec" = Option<String>, Query, description = "Git reference specifier"),
    ),
    responses(
        (status = 200, description = "List of locks", body = LockList, content_type = "application/vnd.git-lfs+json"),
        (status = 400, description = "Invalid request", content_type = "application/vnd.git-lfs+json"),
        (status = 404, description = "Lock not found", content_type = "application/vnd.git-lfs+json"),
        (status = 500, description = "Internal server error")
    ),
    tag = LFS_TAG,
    description = "List LFS locks. This handler is also available at `/info/lfs/locks` for Git LFS client compatibility."
)]
pub async fn list_locks(
    state: State<MonoApiServiceState>,
    repo: Option<Extension<LfsRepoContext>>,
    headers: HeaderMap,
    Query(query): Query<LockListQuery>,
) -> Result<Response<Body>, (StatusCode, String)> {
    let repo = lfs_repo_path(repo);
    if let Err(resp) = enforce_lfs_access(&state, &headers, LfsAccess::Read, &repo).await {
        return Ok(*resp);
    }
    let result: Result<LockList, GitLFSError> =
        handler::lfs_retrieve_lock(state.storage.lfs_db_storage(), &repo, query).await;
    match result {
        Ok(lock_list) => {
            let body = serde_json::to_string(&lock_list).unwrap_or_default();
            Ok(lfs_json_response(StatusCode::OK, body))
        }
        Err(err) => {
            let (code, msg) = map_lfs_error(err);
            Ok(lfs_error_response(code, msg))
        }
    }
}

/// Verify LFS locks
///
/// Verifies locks for a given ref, returning locks that belong to the current user (ours) and others (theirs).
#[utoipa::path(
    post,
    path = "/locks/verify",
    request_body = VerifiableLockRequest,
    responses(
        (status = 200, description = "Verifiable lock list", body = VerifiableLockList, content_type = "application/vnd.git-lfs+json"),
        (status = 400, description = "Invalid request", content_type = "application/vnd.git-lfs+json"),
        (status = 404, description = "Lock not found", content_type = "application/vnd.git-lfs+json"),
        (status = 500, description = "Internal server error")
    ),
    tag = LFS_TAG,
    description = "Verify LFS locks. This handler is also available at `/info/lfs/locks/verify` for Git LFS client compatibility."
)]
pub async fn list_locks_for_verification(
    state: State<MonoApiServiceState>,
    repo: Option<Extension<LfsRepoContext>>,
    headers: HeaderMap,
    Json(json): Json<VerifiableLockRequest>,
) -> Result<Response<Body>, (StatusCode, String)> {
    let repo = lfs_repo_path(repo);
    if let Err(resp) = enforce_lfs_access(&state, &headers, LfsAccess::Read, &repo).await {
        return Ok(*resp);
    }
    let result = handler::lfs_verify_lock(state.storage.lfs_db_storage(), &repo, json).await;
    match result {
        Ok(lock_list) => {
            let body = serde_json::to_string(&lock_list).unwrap_or_default();
            Ok(lfs_json_response(StatusCode::OK, body))
        }
        Err(err) => {
            let (code, msg) = map_lfs_error(err);
            Ok(lfs_error_response(code, msg))
        }
    }
}

/// Create an LFS lock
///
/// Creates a lock for a file path in the repository. The lock prevents other users from modifying the file.
#[utoipa::path(
    post,
    path = "/locks",
    request_body = LockRequest,
    responses(
        (status = 201, description = "Lock created successfully", body = LockResponse, content_type = "application/vnd.git-lfs+json"),
        (status = 400, description = "Invalid request or parameters", content_type = "application/vnd.git-lfs+json"),
        (status = 404, description = "Resource not found", content_type = "application/vnd.git-lfs+json"),
        (status = 500, description = "Internal server error or lock already exists")
    ),
    tag = LFS_TAG,
    description = "Create an LFS lock. This handler is also available at `/info/lfs/locks` for Git LFS client compatibility."
)]
pub async fn create_lock(
    state: State<MonoApiServiceState>,
    repo: Option<Extension<LfsRepoContext>>,
    headers: HeaderMap,
    Json(json): Json<LockRequest>,
) -> Result<Response<Body>, (StatusCode, String)> {
    let repo = lfs_repo_path(repo);
    if let Err(resp) = enforce_lfs_access(&state, &headers, LfsAccess::Write, &repo).await {
        return Ok(*resp);
    }
    let result = handler::lfs_create_lock(state.storage.lfs_db_storage(), &repo, json).await;
    match result {
        Ok(lock) => {
            let lock_response = LockResponse {
                lock,
                message: "".to_string(),
            };
            let body = serde_json::to_string(&lock_response).unwrap_or_default();
            Ok(lfs_json_response(StatusCode::CREATED, body))
        }
        Err(err) => {
            let (code, msg) = map_lfs_error(err);
            Ok(lfs_error_response(code, msg))
        }
    }
}

/// Delete an LFS lock
///
/// Deletes a lock by its ID. Requires the lock to belong to the current user unless force is set to true.
#[utoipa::path(
    post,
    path = "/locks/{id}/unlock",
    params(
        ("id" = String, Path, description = "Lock ID to unlock"),
    ),
    request_body = UnlockRequest,
    responses(
        (status = 200, description = "Lock deleted successfully", body = UnlockResponse, content_type = "application/vnd.git-lfs+json"),
        (status = 400, description = "Invalid request", content_type = "application/vnd.git-lfs+json"),
        (status = 404, description = "Lock not found", content_type = "application/vnd.git-lfs+json"),
        (status = 500, description = "Internal server error or lock not found")
    ),
    tag = LFS_TAG,
    description = "Delete an LFS lock. This handler is also available at `/info/lfs/locks/{id}/unlock` for Git LFS client compatibility."
)]
pub async fn delete_lock(
    state: State<MonoApiServiceState>,
    Path(id): Path<String>,
    repo: Option<Extension<LfsRepoContext>>,
    headers: HeaderMap,
    Json(json): Json<UnlockRequest>,
) -> Result<Response, (StatusCode, String)> {
    let repo = lfs_repo_path(repo);
    if let Err(resp) = enforce_lfs_access(&state, &headers, LfsAccess::Write, &repo).await {
        return Ok(*resp);
    }
    let result = handler::lfs_delete_lock(state.storage.lfs_db_storage(), &repo, &id, json).await;

    match result {
        Ok(lock) => {
            let unlock_response = UnlockResponse {
                lock,
                message: "".to_string(),
            };
            let body = serde_json::to_string(&unlock_response).unwrap_or_default();
            Ok(lfs_json_response(StatusCode::OK, body))
        }
        Err(err) => {
            let (code, msg) = map_lfs_error(err);
            Ok(lfs_error_response(code, msg))
        }
    }
}

/// Process LFS batch request
///
/// Processes a batch of LFS objects for upload or download operations.
/// Returns URLs and actions for each object.
#[utoipa::path(
    post,
    path = "/objects/batch",
    request_body = BatchRequest,
    responses(
        (status = 200, description = "Batch response with object actions", body = BatchResponse, content_type = "application/vnd.git-lfs+json"),
        (status = 400, description = "Bad request", content_type = "application/vnd.git-lfs+json"),
        (status = 404, description = "Object(s) not found", content_type = "application/vnd.git-lfs+json"),
        (status = 500, description = "Internal server error")
    ),
    tag = LFS_TAG,
    description = "Process LFS batch request. This handler is also available at `/info/lfs/objects/batch` for Git LFS client compatibility."
)]
pub async fn lfs_process_batch(
    state: State<MonoApiServiceState>,
    repo: Option<Extension<LfsRepoContext>>,
    headers: HeaderMap,
    Json(json): Json<BatchRequest>,
) -> Result<Response<Body>, (StatusCode, String)> {
    // Batch is a single endpoint for both directions; the requested operation
    // decides whether it is a read (download) or a write (upload).
    let access = if json.operation == Operation::Upload {
        LfsAccess::Write
    } else {
        LfsAccess::Read
    };
    let repo = lfs_repo_path(repo);
    let authenticated_user = match enforce_lfs_access(&state, &headers, access, &repo).await {
        Ok(user) => user,
        Err(resp) => return Ok(*resp),
    };
    let is_review = state.storage.config().monorepo.push_policy != PushPolicy::Trunk;
    let result = handler::lfs_process_batch(
        &state.storage.lfs_service,
        json,
        &state.listen_addr,
        is_review,
    )
    .await;

    match result {
        Ok(mut batch_res) => {
            if is_review && !batch_res.fallback_upload_indices.is_empty() {
                let Some(username) = authenticated_user.as_deref() else {
                    return Ok(lfs_auth_challenge());
                };
                if let Err(err) =
                    issue_review_fallback_upload_grants(&state, username, &mut batch_res).await
                {
                    tracing::error!("Error issuing LFS upload grants: {}", err);
                    return Ok(lfs_error_response(StatusCode::INTERNAL_SERVER_ERROR, err));
                }
            }
            let body = serde_json::to_string(&batch_res.response).unwrap_or_default();
            Ok(lfs_json_response(StatusCode::OK, body))
        }
        Err(err) => {
            let (code, msg) = map_lfs_error(err);
            tracing::error!("Error: {}", msg);
            Ok(lfs_error_response(code, msg))
        }
    }
}

/// Download an LFS object
///
/// Downloads an LFS object by its OID. Returns the object data as a stream.
#[utoipa::path(
    get,
    path = "/objects/{object_id}",
    params(
        ("object_id" = String, Path, description = "Object ID (OID) to download"),
    ),
    responses(
        (status = 200, description = "Object data stream", content_type = "application/octet-stream"),
        (status = 400, description = "Bad request", content_type = "application/vnd.git-lfs+json"),
        (status = 404, description = "Object not found", content_type = "application/vnd.git-lfs+json"),
        (status = 500, description = "Internal server error or object not found")
    ),
    tag = LFS_TAG,
    description = "Download an LFS object. This handler is also available at `/info/lfs/objects/{object_id}` for Git LFS client compatibility."
)]
pub async fn lfs_download_object(
    state: State<MonoApiServiceState>,
    Path(oid): Path<String>,
    headers: HeaderMap,
    repo: Option<Extension<LfsRepoContext>>,
) -> Result<Response, (StatusCode, String)> {
    let config = state.storage.config();
    if config.monorepo.push_policy == PushPolicy::Review
        && Enforcement::parse(&config.cedar.enforcement).is_some_and(|mode| mode.builds())
    {
        let repo = lfs_repo_path(repo);
        if let Err(response) = enforce_lfs_access(&state, &headers, LfsAccess::Read, &repo).await {
            return Ok(*response);
        }
    }
    let result = handler::lfs_download_object(state.storage.lfs_service.clone(), oid.clone()).await;
    match result {
        Ok(byte_stream) => Ok(lfs_response(
            StatusCode::OK,
            LFS_STREAM_CONTENT_TYPE,
            Body::from_stream(byte_stream),
        )),
        Err(err) => {
            let (code, msg) = map_lfs_error(err);
            Ok(lfs_error_response(code, msg))
        }
    }
}

/// Upload an LFS object
///
/// Uploads an LFS object to the server. The object data should be sent in the request body.
#[utoipa::path(
    put,
    path = "/objects/{object_id}",
    params(
        ("object_id" = String, Path, description = "Object ID (OID) to upload"),
    ),
    request_body(content = Vec<u8>, content_type = "application/octet-stream", description = "Object data"),
    responses(
        (status = 200, description = "Object uploaded successfully", content_type = "application/vnd.git-lfs+json"),
        (status = 400, description = "Bad request", content_type = "application/vnd.git-lfs+json"),
        (status = 401, description = "Unauthorized (review mode requires a valid upload grant)", content_type = "application/vnd.git-lfs+json"),
        (status = 404, description = "Object not found", content_type = "application/vnd.git-lfs+json"),
        (status = 413, description = "Payload too large (review LFS object upload exceeds authorized size)", content_type = "application/vnd.git-lfs+json"),
        (status = 415, description = "Unsupported Content-Encoding on review LFS object upload", content_type = "application/vnd.git-lfs+json"),
        (status = 500, description = "Internal server error")
    ),
    tag = LFS_TAG,
    description = "Upload an LFS object. This handler is also available at `/info/lfs/objects/{object_id}` for Git LFS client compatibility."
)]
pub async fn lfs_upload_object(
    state: State<MonoApiServiceState>,
    Path(oid): Path<String>,
    repo: Option<Extension<LfsRepoContext>>,
    req: Request<Body>,
) -> Result<Response<Body>, (StatusCode, String)> {
    // Under review morphology (push_policy != Trunk), both `/info/lfs/objects/{oid}`
    // and `/api/v1/lfs/objects/{oid}` require a valid `X-Mega-LFS-Upload-Grant`
    // issued by `lfs_process_batch` (BRH-23/BRH-25), reject any non-`identity`
    // `Content-Encoding` with 415 (BRH-30), enforce the 32 MiB fallback grant cap
    // (400, BRH-29) and authorized `grant.size` length bound (400/413 while
    // preserving chunked/h2c uploads without `Content-Length`, BRH-32), and
    // precheck `size_hint().lower()` before fixed-capacity reading (BRH-31)
    // before touching object storage, regardless of backend. Under
    // trunk/storage-only morphology, the existing capability-URL model remains
    // unchanged (ADR-BRH-02).
    let is_review = state.storage.config().monorepo.push_policy != PushPolicy::Trunk;
    let review_expected_len = if is_review {
        let grant = match verify_review_lfs_upload_grant(&state, req.headers(), &oid).await {
            Ok(record) => record,
            Err(resp) => return Ok(*resp),
        };
        let repo = lfs_repo_path(repo);
        let path = if repo.is_empty() { "/" } else { &repo };
        if authorize_http_action(
            &state,
            "User",
            &grant.username,
            ActionEnum::PushRepo,
            &GuardResource::Path(path.to_owned()),
            &RequestScope::Unconstrained,
        )
        .is_err()
        {
            return Ok(lfs_error_response(
                StatusCode::FORBIDDEN,
                "repository access denied".to_owned(),
            ));
        }
        if let Err(resp) = reject_non_identity_content_encoding(req.headers()) {
            return Ok(*resp);
        }
        match validate_review_put_content_length(req.headers(), grant.size) {
            Ok(expected) => Some(expected),
            Err(resp) => return Ok(*resp),
        }
    } else {
        None
    };

    let req_obj = RequestObject {
        oid,
        ..Default::default()
    };

    let body_bytes: Vec<u8> = if let Some(expected_len) = review_expected_len {
        match read_review_lfs_body_bounded(req.into_body(), expected_len).await {
            Ok(bytes) => bytes,
            Err(resp) => return Ok(*resp),
        }
    } else {
        // Trunk/storage-only path: collect bytes asynchronously unchanged.
        req.into_body()
            .into_data_stream()
            .try_fold(Vec::new(), |mut acc, chunk| async move {
                acc.extend_from_slice(&chunk);
                Ok(acc)
            })
            .await
            .map_err(|e| {
                (
                    StatusCode::BAD_REQUEST,
                    format!("failed to read LFS object request body: {e}"),
                )
            })?
    };

    let result = handler::lfs_upload_object(&state.storage.lfs_service, &req_obj, body_bytes).await;
    match result {
        Ok(_) => Ok(lfs_json_response(StatusCode::OK, String::new())),
        Err(err) => {
            let (code, msg) = map_lfs_error(err);
            Ok(lfs_error_response(code, msg))
        }
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use axum::http::StatusCode;

    use super::*;

    #[test]
    fn lfs_access_policy_matrix() {
        // Reads mirror upload-pack: allowed when anonymous access is enabled,
        // or when the caller is authenticated.
        assert!(lfs_access_allowed(LfsAccess::Read, true, false));
        assert!(lfs_access_allowed(LfsAccess::Read, true, true));
        assert!(!lfs_access_allowed(LfsAccess::Read, false, false));
        assert!(lfs_access_allowed(LfsAccess::Read, false, true));
        // Writes mirror receive-pack: always require authentication, regardless
        // of the anonymous-access flag.
        assert!(!lfs_access_allowed(LfsAccess::Write, true, false));
        assert!(lfs_access_allowed(LfsAccess::Write, true, true));
        assert!(!lfs_access_allowed(LfsAccess::Write, false, false));
        assert!(lfs_access_allowed(LfsAccess::Write, false, true));
    }

    #[test]
    fn lfs_token_from_headers_parses_bearer_and_basic() {
        let mut bearer = HeaderMap::new();
        bearer.insert(AUTHORIZATION, HeaderValue::from_static("Bearer tok-123"));
        assert_eq!(lfs_token_from_headers(&bearer).as_deref(), Some("tok-123"));

        let mut basic = HeaderMap::new();
        let encoded = base64::engine::general_purpose::STANDARD.encode("git:tok-basic");
        basic.insert(
            AUTHORIZATION,
            HeaderValue::from_str(&format!("Basic {encoded}")).unwrap(),
        );
        assert_eq!(lfs_token_from_headers(&basic).as_deref(), Some("tok-basic"));

        // Missing header yields no token.
        assert_eq!(lfs_token_from_headers(&HeaderMap::new()), None);
        // Malformed Basic payload yields no token instead of panicking.
        let mut malformed = HeaderMap::new();
        malformed.insert(
            AUTHORIZATION,
            HeaderValue::from_static("Basic not-base64!!"),
        );
        assert_eq!(lfs_token_from_headers(&malformed), None);
    }

    #[test]
    fn lfs_auth_challenge_is_401_with_www_authenticate() {
        let resp = lfs_auth_challenge();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        assert!(resp.headers().contains_key(WWW_AUTHENTICATE));
    }

    fn push_token(
        name: &str,
        secret: &str,
        paths: Option<Vec<&str>>,
    ) -> crate::config::PushTokenConfig {
        crate::config::PushTokenConfig {
            name: name.to_owned(),
            token: secret.to_owned(),
            paths: paths.map(|p| p.into_iter().map(str::to_owned).collect()),
        }
    }

    fn bearer_headers(secret: &str) -> HeaderMap {
        let mut headers = HeaderMap::new();
        headers.insert(
            AUTHORIZATION,
            HeaderValue::from_str(&format!("Bearer {secret}")).unwrap(),
        );
        headers
    }

    /// Trunk + `push_auth=token` never consults UserStorage: the gate is the
    /// pure [`enforce_trunk_lfs_access`] helper (ADR-LF-01).
    #[test]
    fn trunk_token_write_gate_does_not_need_user_storage() {
        let git = GitConfig {
            push_auth: Some(PushAuth::Token),
            push_tokens: vec![push_token("ci", "secret-ci", Some(vec!["/project"]))],
            ..GitConfig::default()
        };

        // Missing credential → 401 challenge (no DB).
        let denied =
            enforce_trunk_lfs_access(&git, &HeaderMap::new(), LfsAccess::Write, "/project")
                .expect_err("anonymous write denied");
        assert_eq!(denied.status(), StatusCode::UNAUTHORIZED);
        assert!(denied.headers().contains_key(WWW_AUTHENTICATE));

        // Valid token covering path → allow.
        enforce_trunk_lfs_access(
            &git,
            &bearer_headers("secret-ci"),
            LfsAccess::Write,
            "/project/foo",
        )
        .expect("covering token allows write");

        // Valid token outside paths → 403.
        let forbidden = enforce_trunk_lfs_access(
            &git,
            &bearer_headers("secret-ci"),
            LfsAccess::Write,
            "/other",
        )
        .expect_err("out-of-path write denied");
        assert_eq!(forbidden.status(), StatusCode::FORBIDDEN);
    }

    #[test]
    fn trunk_none_allows_anonymous_read_and_write() {
        let git = GitConfig {
            push_auth: Some(PushAuth::None),
            ..GitConfig::default()
        };
        enforce_trunk_lfs_access(&git, &HeaderMap::new(), LfsAccess::Write, "/project")
            .expect("none write");
        enforce_trunk_lfs_access(&git, &HeaderMap::new(), LfsAccess::Read, "/project")
            .expect("none read");
    }

    #[test]
    fn trunk_token_read_respects_anonymous_access() {
        let mut git = GitConfig {
            push_auth: Some(PushAuth::Token),
            anonymous_access: true,
            push_tokens: vec![push_token("ci", "secret-ci", None)],
            ..GitConfig::default()
        };
        enforce_trunk_lfs_access(&git, &HeaderMap::new(), LfsAccess::Read, "/")
            .expect("anonymous read when anonymous_access");

        git.anonymous_access = false;
        let denied = enforce_trunk_lfs_access(&git, &HeaderMap::new(), LfsAccess::Read, "/")
            .expect_err("read denied without token when anonymous_access=false");
        assert_eq!(denied.status(), StatusCode::UNAUTHORIZED);

        enforce_trunk_lfs_access(&git, &bearer_headers("secret-ci"), LfsAccess::Read, "/")
            .expect("token allows read");
    }

    #[test]
    fn empty_repo_path_is_treated_as_root_for_token_paths() {
        let whole_repo = GitConfig {
            push_auth: Some(PushAuth::Token),
            push_tokens: vec![push_token("root-only", "s", None)],
            ..GitConfig::default()
        };
        enforce_trunk_lfs_access(&whole_repo, &bearer_headers("s"), LfsAccess::Write, "")
            .expect("empty repo + whole-repo token");

        let scoped = GitConfig {
            push_auth: Some(PushAuth::Token),
            push_tokens: vec![push_token("scoped", "s", Some(vec!["/project"]))],
            ..GitConfig::default()
        };
        let forbidden =
            enforce_trunk_lfs_access(&scoped, &bearer_headers("s"), LfsAccess::Write, "")
                .expect_err("empty repo is /, scoped token does not cover");
        assert_eq!(forbidden.status(), StatusCode::FORBIDDEN);
    }

    #[test]
    fn test_map_lfs_error_not_found() {
        // Test "Not found" error mapping
        let error = "Object not found";
        let (code, msg) = map_lfs_error(error);
        assert_eq!(code, StatusCode::NOT_FOUND);
        assert_eq!(msg, "Object not found");

        // Test case-insensitive "not found"
        let error = "Lock not found in database";
        let (code, _) = map_lfs_error(error);
        assert_eq!(code, StatusCode::NOT_FOUND);
    }

    #[test]
    fn test_map_lfs_error_bad_request() {
        // Test "Invalid" error mapping
        let error = "Invalid object ID format";
        let (code, msg) = map_lfs_error(error);
        assert_eq!(code, StatusCode::BAD_REQUEST);
        assert_eq!(msg, "Invalid object ID format");

        // Test other invalid cases
        let error = "Invalid request parameters";
        let (code, _) = map_lfs_error(error);
        assert_eq!(code, StatusCode::BAD_REQUEST);
    }

    /// SYNC-04 (mega@2398a92, #2175): the exact lock-list limit rejection
    /// message, passed through `lfs_retrieve_lock` unmasked, maps to 400.
    #[test]
    fn invalid_limit_rejection_maps_to_400() {
        let (code, msg) = map_lfs_error("Invalid limit parameter: -1");
        assert_eq!(code, StatusCode::BAD_REQUEST);
        assert!(msg.starts_with("Invalid limit parameter"));
    }

    #[test]
    fn test_map_lfs_error_internal_server_error() {
        // Test default error mapping
        let error = "Database connection failed";
        let (code, msg) = map_lfs_error(error);
        assert_eq!(code, StatusCode::INTERNAL_SERVER_ERROR);
        assert_eq!(msg, "Database connection failed");

        // Test generic error
        let error = "Unexpected error occurred";
        let (code, _) = map_lfs_error(error);
        assert_eq!(code, StatusCode::INTERNAL_SERVER_ERROR);
    }

    #[test]
    fn test_map_lfs_error_with_gitlfs_error() {
        use crate::common::errors::GitLFSError;

        // Test with GitLFSError that contains "Not found"
        let error = GitLFSError::GeneralError("Object not found".to_string());
        let (code, msg) = map_lfs_error(&error);
        assert_eq!(code, StatusCode::NOT_FOUND);
        assert!(msg.contains("not found"));

        // Test with GitLFSError that contains "Invalid"
        let error = GitLFSError::GeneralError("Invalid OID format".to_string());
        let (code, msg) = map_lfs_error(&error);
        assert_eq!(code, StatusCode::BAD_REQUEST);
        assert!(msg.contains("Invalid"));

        // Test with GitLFSError that doesn't match patterns
        let error = GitLFSError::GeneralError("Storage error".to_string());
        let (code, _) = map_lfs_error(&error);
        assert_eq!(code, StatusCode::INTERNAL_SERVER_ERROR);
    }

    #[test]
    fn test_map_lfs_error_edge_cases() {
        // Test empty string
        let error = "";
        let (code, msg) = map_lfs_error(error);
        assert_eq!(code, StatusCode::INTERNAL_SERVER_ERROR);
        assert_eq!(msg, "");

        // Test string with both patterns (should match first)
        let error = "Not found: Invalid request";
        let (code, _) = map_lfs_error(error);
        assert_eq!(code, StatusCode::NOT_FOUND); // "Not found" comes first

        // Test case variations
        let error = "NOT FOUND";
        let (code, _) = map_lfs_error(error);
        assert_eq!(code, StatusCode::INTERNAL_SERVER_ERROR); // Case sensitive

        let error = "not found";
        let (code, _) = map_lfs_error(error);
        assert_eq!(code, StatusCode::NOT_FOUND); // Lowercase works
    }

    #[test]
    fn test_lfs_content_types() {
        // Test content type constants
        assert_eq!(LFS_CONTENT_TYPE, "application/vnd.git-lfs+json");
        assert_eq!(LFS_STREAM_CONTENT_TYPE, "application/octet-stream");
        assert_eq!(LFS_TAG, "Git LFS");
    }

    #[test]
    fn test_lfs_routes_structure() {
        // Smoke test: ensure the LFS routes can be constructed without panicking.
        // This verifies that route registration does not cause runtime failures
        // during router creation. It does NOT assert individual routes exist;
        // those should be covered by more targeted endpoint tests if needed.
        let _routes = lfs_routes();
    }

    #[test]
    fn test_lfs_download_chunk_parameter_validation() {
        // Test parameter validation logic for lfs_download_chunk
        // This tests the query parameter parsing logic

        // Valid parameters
        let mut valid_params = HashMap::new();
        valid_params.insert("offset".to_string(), "0".to_string());
        valid_params.insert("size".to_string(), "1024".to_string());

        let offset = valid_params
            .get("offset")
            .and_then(|offset| offset.parse::<u64>().ok());
        let size = valid_params
            .get("size")
            .and_then(|size| size.parse::<u64>().ok());

        assert!(offset.is_some());
        assert!(size.is_some());
        assert_eq!(offset.unwrap(), 0);
        assert_eq!(size.unwrap(), 1024);

        // Missing offset
        let mut missing_offset = HashMap::new();
        missing_offset.insert("size".to_string(), "1024".to_string());
        let offset = missing_offset
            .get("offset")
            .and_then(|offset| offset.parse::<u64>().ok());
        assert!(offset.is_none());

        // Missing size
        let mut missing_size = HashMap::new();
        missing_size.insert("offset".to_string(), "0".to_string());
        let size = missing_size
            .get("size")
            .and_then(|size| size.parse::<u64>().ok());
        assert!(size.is_none());

        // Invalid offset format
        let mut invalid_offset = HashMap::new();
        invalid_offset.insert("offset".to_string(), "invalid".to_string());
        invalid_offset.insert("size".to_string(), "1024".to_string());
        let offset = invalid_offset
            .get("offset")
            .and_then(|offset| offset.parse::<u64>().ok());
        assert!(offset.is_none());

        // Invalid size format
        let mut invalid_size = HashMap::new();
        invalid_size.insert("offset".to_string(), "0".to_string());
        invalid_size.insert("size".to_string(), "not_a_number".to_string());
        let size = invalid_size
            .get("size")
            .and_then(|size| size.parse::<u64>().ok());
        assert!(size.is_none());
    }

    #[test]
    fn test_lfs_download_chunk_parameter_edge_cases() {
        // Test edge cases for parameter parsing
        let mut params = HashMap::new();

        // Test with zero values
        params.insert("offset".to_string(), "0".to_string());
        params.insert("size".to_string(), "0".to_string());
        let offset = params.get("offset").and_then(|o| o.parse::<u64>().ok());
        let size = params.get("size").and_then(|s| s.parse::<u64>().ok());
        assert_eq!(offset, Some(0));
        assert_eq!(size, Some(0));

        // Test with large values
        params.insert("offset".to_string(), "18446744073709551615".to_string()); // u64::MAX
        params.insert("size".to_string(), "1000000".to_string());
        let offset = params.get("offset").and_then(|o| o.parse::<u64>().ok());
        let size = params.get("size").and_then(|s| s.parse::<u64>().ok());
        assert_eq!(offset, Some(u64::MAX));
        assert_eq!(size, Some(1000000));

        // Test with negative number (should fail to parse as u64)
        params.insert("offset".to_string(), "-1".to_string());
        let offset = params.get("offset").and_then(|o| o.parse::<u64>().ok());
        assert!(offset.is_none());
    }

    #[test]
    fn test_request_object_default() {
        // Test RequestObject default values
        let req_obj = RequestObject {
            oid: "test_oid".to_string(),
            ..Default::default()
        };
        assert_eq!(req_obj.oid, "test_oid");
    }

    #[test]
    fn test_lfs_router_paths() {
        // Smoke test: ensure the LFS router can be constructed without panicking.
        // This verifies that route registration (including standard and versioned
        // LFS paths such as /info/lfs and /api/v1/lfs) does not cause runtime
        // failures during router creation. It does NOT assert individual paths;
        // those should be covered by more targeted endpoint tests if needed.
        let _router = routers();
    }

    #[test]
    fn test_error_response_format() {
        // Test error response format consistency - verify both map_lfs_error and lfs_error_response
        let test_cases = vec![
            ("Not found error", StatusCode::NOT_FOUND),
            ("Invalid parameter", StatusCode::BAD_REQUEST),
            ("Generic error", StatusCode::INTERNAL_SERVER_ERROR),
        ];

        for (msg, expected_code) in test_cases {
            // Test map_lfs_error mapping
            let (code, mapped_msg) = map_lfs_error(msg);
            assert_eq!(code, expected_code, "Error mapping for message: {}", msg);

            // Test lfs_error_response function - verify response structure, status code, and Content-Type
            let response = lfs_error_response(code, mapped_msg.clone());
            assert_eq!(response.status(), expected_code);

            // Verify Content-Type header
            let content_type = response
                .headers()
                .get("Content-Type")
                .and_then(|h| h.to_str().ok());
            assert_eq!(
                content_type,
                Some(LFS_CONTENT_TYPE),
                "Content-Type should be {}",
                LFS_CONTENT_TYPE
            );

            // Verify response body is valid JSON with "message" field
            // Note: In a real test, we'd need to extract and parse the body,
            // but for unit tests we verify the structure is created correctly
        }
    }

    #[test]
    fn test_content_type_constants_consistency() {
        // Verify content type constants match LFS specification
        // JSON responses should use application/vnd.git-lfs+json
        assert_eq!(LFS_CONTENT_TYPE, "application/vnd.git-lfs+json");

        // Binary streams should use application/octet-stream
        assert_eq!(LFS_STREAM_CONTENT_TYPE, "application/octet-stream");

        // Verify they are different
        assert_ne!(LFS_CONTENT_TYPE, LFS_STREAM_CONTENT_TYPE);
    }

    #[test]
    fn test_map_lfs_error_priority() {
        // Test that "Not found" takes priority over "Invalid" when both are present
        let error = "Not found: Invalid request format";
        let (code, _) = map_lfs_error(error);
        assert_eq!(code, StatusCode::NOT_FOUND);

        // Test that "Not found" takes priority even if it appears after "Invalid"
        let error = "Invalid: Not found";
        let (code, _) = map_lfs_error(error);
        // Should match "Not found" first due to function's matching order
        assert_eq!(code, StatusCode::NOT_FOUND);
    }

    #[test]
    fn test_map_lfs_error_unicode_support() {
        // Test error messages with unicode characters
        let error = "对象未找到"; // "Object not found" in Chinese
        let (code, _) = map_lfs_error(error);
        assert_eq!(code, StatusCode::INTERNAL_SERVER_ERROR); // No match, default

        let error = "Object not found: 对象";
        let (code, _) = map_lfs_error(error);
        assert_eq!(code, StatusCode::NOT_FOUND); // Should still match
    }

    #[test]
    fn test_lfs_routes_all_endpoints() {
        // Verify all expected routes are registered
        let routes = lfs_routes();
        // Routes should be created without panicking
        // This is a smoke test to ensure route registration works
        drop(routes);
    }

    fn lfs_openapi_paths() -> Vec<String> {
        routers()
            .split_for_parts()
            .1
            .paths
            .paths
            .keys()
            .cloned()
            .collect()
    }

    #[cfg(not(feature = "fastcdc"))]
    #[tokio::test]
    async fn feature_off_openapi_omits_media_and_path_is_404() {
        let paths = lfs_openapi_paths();
        assert!(
            paths.iter().all(|p| !p.contains("libra/media")),
            "feature-off OpenAPI must not list Media routes: {paths:?}"
        );

        use std::sync::Arc;

        use axum::{Router, body::Body, http::Request};
        use tower::ServiceExt;

        use crate::{
            api::oauth::api_store::{BrowserSessionStore, CountingSessionStore},
            ceres::api_service::cache::GitObjectCache,
            contract::policy::entitystore::SharedEntityStore,
            jupiter::storage::Storage,
        };

        let storage = Storage::mock();
        let state = MonoApiServiceState {
            session_store: BrowserSessionStore::Counting(CountingSessionStore::new(vec![Ok(None)])),
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open("redis://127.0.0.1:6379").expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: "lfs-media-off".to_owned(),
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        };
        let lfs: Router = lfs_routes().with_state(state).into();
        let app = Router::new().nest("/info/lfs", lfs);
        let response = app
            .oneshot(
                Request::get("/info/lfs/libra/media/v1/capabilities")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
    }

    #[cfg(feature = "fastcdc")]
    #[test]
    fn feature_on_openapi_lists_media_under_lfs_mount() {
        let paths = lfs_openapi_paths();
        assert!(
            paths
                .iter()
                .any(|p| p == "/api/v1/lfs/libra/media/v1/capabilities"),
            "feature-on OpenAPI must list Media: {paths:?}"
        );
    }

    async fn review_lfs_state(anonymous_access: bool) -> (tempfile::TempDir, MonoApiServiceState) {
        use std::sync::Arc;

        use crate::{
            api::oauth::api_store::BrowserSessionStore,
            ceres::api_service::cache::GitObjectCache,
            config::{Config, PushPolicy},
            contract::policy::entitystore::SharedEntityStore,
            jupiter::{
                service::{lfs_service::LfsService, storage_event_emitter::StorageEventEmitter},
                storage::object_storage::mock_object_storage,
                tests::test_storage_with_config,
            },
        };

        let temp = tempfile::TempDir::new().expect("temp dir");
        let mut config = Config::mock();
        config.monorepo.push_policy = PushPolicy::Review;
        config.git.anonymous_access = anonymous_access;
        let mut storage = test_storage_with_config(temp.path(), config).await;
        storage.lfs_service = LfsService {
            lfs_storage: storage.lfs_db_storage(),
            obj_storage: mock_object_storage(),
            storage_event_emitter: StorageEventEmitter::disabled(),
        };
        let redis_url = std::env::var("MEGA_REDIS__URL")
            .unwrap_or_else(|_| "redis://127.0.0.1:16379".to_owned());
        let state = MonoApiServiceState {
            session_store: BrowserSessionStore::Anonymous,
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open(redis_url).expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: format!("brh-lfs-test-{}", uuid::Uuid::new_v4()),
            }),
            listen_addr: "http://127.0.0.1:8000".to_owned(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        };
        (temp, state)
    }

    async fn insert_pat(state: &MonoApiServiceState, id: i64, username: &str, token: &str) {
        use sea_orm::{ActiveModelTrait, Set};

        use crate::{callisto::access_token, jupiter::storage::base_storage::StorageConnector};

        let user_storage = state.storage.user_storage();
        access_token::ActiveModel {
            id: Set(id),
            username: Set(username.to_owned()),
            token: Set(token.to_owned()),
            created_at: Set(chrono::Utc::now().naive_utc()),
            ..Default::default()
        }
        .insert(user_storage.get_connection())
        .await
        .expect("insert access token");
    }

    fn basic_headers(user: &str, secret: &str) -> HeaderMap {
        let mut headers = HeaderMap::new();
        let encoded = base64::engine::general_purpose::STANDARD.encode(format!("{user}:{secret}"));
        headers.insert(
            AUTHORIZATION,
            HeaderValue::from_str(&format!("Basic {encoded}")).unwrap(),
        );
        headers
    }

    fn lfs_app(state: MonoApiServiceState) -> axum::Router {
        let lfs: axum::Router = lfs_routes().with_state(state).into();
        axum::Router::new().nest("/info/lfs", lfs)
    }

    fn batch_request(
        operation: &str,
        oid: &str,
        size: i64,
        auth_header: Option<&HeaderValue>,
    ) -> Request<Body> {
        let payload = serde_json::json!({
            "operation": operation,
            "transfers": ["basic"],
            "objects": [{ "oid": oid, "size": size }],
        })
        .to_string();
        let mut builder = Request::post("/info/lfs/objects/batch")
            .header(axum::http::header::CONTENT_TYPE, LFS_CONTENT_TYPE);
        if let Some(auth) = auth_header {
            builder = builder.header(AUTHORIZATION, auth.clone());
        }
        builder.body(Body::from(payload)).unwrap()
    }

    #[tokio::test]
    async fn lfs_basic_pat_resolves_owner() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh20-basic-pat-owner";
        insert_pat(&state, 101, "alice", pat).await;
        let headers = basic_headers("git", pat);

        let owner = enforce_lfs_access(&state, &headers, LfsAccess::Write, "/project")
            .await
            .expect("valid Basic PAT should authorize upload batch");
        assert_eq!(owner.as_deref(), Some("alice"));

        let resp = lfs_app(state)
            .oneshot(batch_request(
                "upload",
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                16,
                headers.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn lfs_bearer_pat_resolves_owner() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh20-bearer-pat-owner";
        insert_pat(&state, 102, "bob", pat).await;
        let headers = bearer_headers(pat);

        let owner = enforce_lfs_access(&state, &headers, LfsAccess::Write, "/project")
            .await
            .expect("valid Bearer PAT should authorize upload batch");
        assert_eq!(owner.as_deref(), Some("bob"));

        let resp = lfs_app(state)
            .oneshot(batch_request(
                "upload",
                "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                32,
                headers.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn lfs_upload_batch_duplicate_pat_is_401() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let dup_pat = "brh20-duplicate-upload-pat";
        let good_pat = "brh20-unique-upload-pat";
        insert_pat(&state, 201, "alice", dup_pat).await;
        insert_pat(&state, 202, "bob", dup_pat).await;
        insert_pat(&state, 203, "carol", good_pat).await;

        let basic_dup = basic_headers("git", dup_pat);
        let bearer_dup = bearer_headers(dup_pat);
        let bearer_good = bearer_headers(good_pat);
        let oid = "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc";

        let app = lfs_app(state.clone());
        let resp_basic = app
            .clone()
            .oneshot(batch_request(
                "upload",
                oid,
                64,
                basic_dup.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp_basic.status(), StatusCode::UNAUTHORIZED);
        assert!(resp_basic.headers().contains_key(WWW_AUTHENTICATE));

        let resp_bearer = app
            .clone()
            .oneshot(batch_request(
                "upload",
                oid,
                64,
                bearer_dup.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp_bearer.status(), StatusCode::UNAUTHORIZED);
        assert!(resp_bearer.headers().contains_key(WWW_AUTHENTICATE));

        // Positive control: unique-owner PAT on the same router succeeds.
        let resp_good = app
            .oneshot(batch_request(
                "upload",
                oid,
                64,
                bearer_good.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp_good.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn lfs_download_batch_duplicate_pat_is_401() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(false).await;
        let dup_pat = "brh20-duplicate-download-pat";
        let good_pat = "brh20-unique-download-pat";
        insert_pat(&state, 301, "alice", dup_pat).await;
        insert_pat(&state, 302, "bob", dup_pat).await;
        insert_pat(&state, 303, "carol", good_pat).await;

        let basic_dup = basic_headers("git", dup_pat);
        let bearer_dup = bearer_headers(dup_pat);
        let bearer_good = bearer_headers(good_pat);
        let oid = "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd";

        let app = lfs_app(state.clone());
        let resp_basic = app
            .clone()
            .oneshot(batch_request(
                "download",
                oid,
                64,
                basic_dup.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp_basic.status(), StatusCode::UNAUTHORIZED);

        let resp_bearer = app
            .clone()
            .oneshot(batch_request(
                "download",
                oid,
                64,
                bearer_dup.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp_bearer.status(), StatusCode::UNAUTHORIZED);

        // Read locks under anonymous_access=false also reject duplicate PAT.
        let resp_list_locks = app
            .clone()
            .oneshot(
                Request::get("/info/lfs/locks")
                    .header(
                        AUTHORIZATION,
                        bearer_dup.get(AUTHORIZATION).unwrap().clone(),
                    )
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp_list_locks.status(), StatusCode::UNAUTHORIZED);

        // Positive control: unique-owner PAT passes download batch auth gate.
        let resp_good = app
            .oneshot(batch_request(
                "download",
                oid,
                64,
                bearer_good.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp_good.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn lfs_lock_duplicate_pat_is_401() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let dup_pat = "brh20-duplicate-lock-pat";
        let good_pat = "brh20-unique-lock-pat";
        insert_pat(&state, 401, "alice", dup_pat).await;
        insert_pat(&state, 402, "bob", dup_pat).await;
        insert_pat(&state, 403, "carol", good_pat).await;

        let basic_dup = basic_headers("git", dup_pat);
        let bearer_dup = bearer_headers(dup_pat);
        let bearer_good = bearer_headers(good_pat);
        let app = lfs_app(state);

        let lock_body = serde_json::json!({
            "path": "assets/model.bin",
            "ref": { "name": "refs/heads/main" },
        })
        .to_string();
        let resp_create_basic = app
            .clone()
            .oneshot(
                Request::post("/info/lfs/locks")
                    .header(axum::http::header::CONTENT_TYPE, LFS_CONTENT_TYPE)
                    .header(AUTHORIZATION, basic_dup.get(AUTHORIZATION).unwrap().clone())
                    .body(Body::from(lock_body.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp_create_basic.status(), StatusCode::UNAUTHORIZED);

        let resp_create_bearer = app
            .clone()
            .oneshot(
                Request::post("/info/lfs/locks")
                    .header(axum::http::header::CONTENT_TYPE, LFS_CONTENT_TYPE)
                    .header(
                        AUTHORIZATION,
                        bearer_dup.get(AUTHORIZATION).unwrap().clone(),
                    )
                    .body(Body::from(lock_body.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp_create_bearer.status(), StatusCode::UNAUTHORIZED);

        let unlock_body = serde_json::json!({
            "force": true,
            "ref": { "name": "refs/heads/main" },
        })
        .to_string();
        let resp_unlock = app
            .clone()
            .oneshot(
                Request::post("/info/lfs/locks/lock-1/unlock")
                    .header(axum::http::header::CONTENT_TYPE, LFS_CONTENT_TYPE)
                    .header(
                        AUTHORIZATION,
                        bearer_dup.get(AUTHORIZATION).unwrap().clone(),
                    )
                    .body(Body::from(unlock_body))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp_unlock.status(), StatusCode::UNAUTHORIZED);

        // Positive control: unique-owner PAT creates lock successfully.
        let resp_good = app
            .oneshot(
                Request::post("/info/lfs/locks")
                    .header(axum::http::header::CONTENT_TYPE, LFS_CONTENT_TYPE)
                    .header(
                        AUTHORIZATION,
                        bearer_good.get(AUTHORIZATION).unwrap().clone(),
                    )
                    .body(Body::from(lock_body))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp_good.status(), StatusCode::CREATED);
    }

    #[tokio::test]
    async fn lfs_pat_not_logged() {
        use std::{
            io::Write,
            sync::{Arc, Mutex},
        };

        use tower::ServiceExt;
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

        let (_temp, state) = review_lfs_state(true).await;
        let secret = "brh20-super-secret-lfs-pat-do-not-log";
        insert_pat(&state, 501, "alice", secret).await;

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

        let basic = basic_headers("git", secret);
        let bearer = bearer_headers(secret);
        let app = lfs_app(state);

        let (resp_basic, resp_bearer) = async {
            tracing::debug!("brh20_lfs_pat_capture_start");
            let resp_basic = app
                .clone()
                .oneshot(batch_request(
                    "upload",
                    "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
                    128,
                    basic.get(AUTHORIZATION),
                ))
                .await
                .unwrap();
            let resp_bearer = app
                .oneshot(batch_request(
                    "upload",
                    "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
                    128,
                    bearer.get(AUTHORIZATION),
                ))
                .await
                .unwrap();
            tracing::debug!("brh20_lfs_pat_capture_end");
            (resp_basic, resp_bearer)
        }
        .with_subscriber(subscriber)
        .await;

        assert_eq!(resp_basic.status(), StatusCode::OK);
        assert_eq!(resp_bearer.status(), StatusCode::OK);

        let logs = String::from_utf8(capture.0.lock().unwrap().clone()).unwrap();
        assert!(
            logs.contains("brh20_lfs_pat_capture_start")
                && logs.contains("brh20_lfs_pat_capture_end"),
            "expected debug subscriber to capture logs, got: {logs}"
        );
        assert!(
            !logs.contains(secret),
            "debug logs must never contain plaintext PAT: {logs}"
        );
    }

    struct PresigningObjectStorage {
        inner: std::sync::Arc<dyn crate::orbit_api::factory::MegaObjectStorageWithLog>,
    }

    impl PresigningObjectStorage {
        fn wrapper() -> crate::jupiter::storage::object_storage::MegaObjectStorageWrapper {
            let store = std::sync::Arc::new(Self {
                inner: crate::jupiter::storage::object_storage::mock_object_storage().inner,
            });
            crate::jupiter::storage::object_storage::MegaObjectStorageWrapper { inner: store }
        }
    }

    #[async_trait::async_trait]
    impl crate::orbit_api::object_storage::MegaObjectStorage for PresigningObjectStorage {
        async fn put_stream(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            data: crate::orbit_api::object_storage::ObjectByteStream,
            meta: crate::orbit_api::object_storage::ObjectMeta,
        ) -> crate::orbit_api::error::OrbitResult<()> {
            self.inner.put_stream(key, data, meta).await
        }

        async fn get_stream(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
        ) -> crate::orbit_api::error::OrbitResult<(
            crate::orbit_api::object_storage::ObjectByteStream,
            crate::orbit_api::object_storage::ObjectMeta,
        )> {
            self.inner.get_stream(key).await
        }

        async fn get_range_stream(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            start: u64,
            end: Option<u64>,
        ) -> crate::orbit_api::error::OrbitResult<(
            crate::orbit_api::object_storage::ObjectByteStream,
            crate::orbit_api::object_storage::ObjectMeta,
        )> {
            self.inner.get_range_stream(key, start, end).await
        }

        async fn exists(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
        ) -> crate::orbit_api::error::OrbitResult<bool> {
            self.inner.exists(key).await
        }

        async fn signed_url(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            method: axum::http::Method,
            _expiry: std::time::Duration,
        ) -> crate::orbit_api::error::OrbitResult<Option<String>> {
            Ok(Some(format!(
                "https://signed.example.invalid/{}?method={}",
                key.key,
                method.as_str()
            )))
        }

        async fn put_many(
            &self,
            objects: crate::orbit_api::object_storage::MultiObjectByteStream<'_>,
            concurrency: usize,
        ) -> crate::orbit_api::error::OrbitResult<()> {
            self.inner.put_many(objects, concurrency).await
        }

        async fn delete(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
        ) -> crate::orbit_api::error::OrbitResult<()> {
            self.inner.delete(key).await
        }
    }

    #[async_trait::async_trait]
    impl crate::orbit_api::log_storage::LogStorage for PresigningObjectStorage {
        async fn append(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            data: crate::orbit_api::object_storage::ObjectByteStream,
            meta: crate::orbit_api::object_storage::ObjectMeta,
        ) -> crate::orbit_api::error::OrbitResult<()> {
            self.inner.append(key, data, meta).await
        }

        async fn read_range(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            start: u64,
            end: u64,
        ) -> crate::orbit_api::error::OrbitResult<crate::orbit_api::object_storage::ObjectByteStream>
        {
            self.inner.read_range(key, start, end).await
        }

        async fn read_lines_range(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            start_line: u64,
            end_line: u64,
        ) -> crate::orbit_api::error::OrbitResult<crate::orbit_api::object_storage::ObjectByteStream>
        {
            self.inner.read_lines_range(key, start_line, end_line).await
        }

        async fn append_concurrently(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            data: crate::orbit_api::object_storage::ObjectByteStream,
            meta: crate::orbit_api::object_storage::ObjectMeta,
        ) -> crate::orbit_api::error::OrbitResult<()> {
            self.inner.append_concurrently(key, data, meta).await
        }

        async fn load_manifest(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
        ) -> crate::orbit_api::error::OrbitResult<crate::orbit_api::log_storage::LogManifest>
        {
            self.inner.load_manifest(key).await
        }

        async fn log_exists(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
        ) -> crate::orbit_api::error::OrbitResult<bool> {
            self.inner.log_exists(key).await
        }
    }

    async fn read_batch_response(resp: Response<Body>) -> BatchResponse {
        let bytes = axum::body::to_bytes(resp.into_body(), usize::MAX)
            .await
            .expect("read batch response body");
        serde_json::from_slice(&bytes).expect("parse BatchResponse JSON")
    }

    async fn redis_keys_with_prefix(state: &MonoApiServiceState) -> Vec<String> {
        let mut conn = state.git_object_cache.connection.clone();
        let pattern = format!("{}:*", state.git_object_cache.prefix);
        ::redis::cmd("KEYS")
            .arg(pattern)
            .query_async(&mut conn)
            .await
            .expect("query redis keys")
    }

    async fn cleanup_redis_prefix(state: &MonoApiServiceState) {
        let keys = redis_keys_with_prefix(state).await;
        if !keys.is_empty() {
            let mut conn = state.git_object_cache.connection.clone();
            let _: i64 = ::redis::cmd("DEL")
                .arg(keys)
                .query_async(&mut conn)
                .await
                .expect("cleanup redis keys");
        }
    }

    async fn trunk_lfs_state_local(token: &str) -> (tempfile::TempDir, MonoApiServiceState) {
        use std::sync::Arc;

        use crate::{
            api::oauth::api_store::BrowserSessionStore,
            ceres::api_service::cache::GitObjectCache,
            config::{Config, PushAuth, PushPolicy},
            contract::policy::entitystore::SharedEntityStore,
            jupiter::{
                service::{lfs_service::LfsService, storage_event_emitter::StorageEventEmitter},
                storage::object_storage::build_object_storage,
                tests::test_storage_with_config,
            },
            orbit_api::factory::ObjectStorageBackend,
        };

        let temp = tempfile::TempDir::new().expect("temp dir");
        let mut config = Config::mock();
        config.monorepo.push_policy = PushPolicy::Trunk;
        config.git.push_auth = Some(PushAuth::Token);
        config.git.push_tokens = vec![push_token("ci", token, None)];
        config.object_storage.storage_type = ObjectStorageBackend::Local;
        config.object_storage.local.root_dir =
            temp.path().join("objects").to_string_lossy().into_owned();
        let obj_storage = build_object_storage(&config.object_storage)
            .await
            .expect("build local object storage");
        let mut storage = test_storage_with_config(temp.path(), config).await;
        storage.lfs_service = LfsService {
            lfs_storage: storage.lfs_db_storage(),
            obj_storage,
            storage_event_emitter: StorageEventEmitter::disabled(),
        };
        let redis_url = std::env::var("MEGA_REDIS__URL")
            .unwrap_or_else(|_| "redis://127.0.0.1:16379".to_owned());
        let state = MonoApiServiceState {
            session_store: BrowserSessionStore::Anonymous,
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open(redis_url).expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: format!("brh-trunk-lfs-test-{}", uuid::Uuid::new_v4()),
            }),
            listen_addr: "http://127.0.0.1:8000".to_owned(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        };
        (temp, state)
    }

    #[tokio::test]
    async fn review_batch_issues_grant_for_fallback() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh23-fallback-grant-pat";
        insert_pat(&state, 601, "alice", pat).await;
        let headers = bearer_headers(pat);

        let oid1 = "1111111111111111111111111111111111111111111111111111111111111111";
        let oid2 = "2222222222222222222222222222222222222222222222222222222222222222";
        let payload = serde_json::json!({
            "operation": "upload",
            "transfers": ["basic"],
            "objects": [
                { "oid": oid1, "size": 42 },
                { "oid": oid2, "size": 99 }
            ],
        })
        .to_string();
        let req = Request::post("/info/lfs/objects/batch")
            .header(axum::http::header::CONTENT_TYPE, LFS_CONTENT_TYPE)
            .header(AUTHORIZATION, headers.get(AUTHORIZATION).unwrap().clone())
            .body(Body::from(payload))
            .unwrap();

        let resp = lfs_app(state.clone()).oneshot(req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        assert_eq!(batch.objects.len(), 2);

        let link1 = &batch.objects[0].actions.as_ref().unwrap()[&Action::Upload];
        let link2 = &batch.objects[1].actions.as_ref().unwrap()[&Action::Upload];
        assert!(link1.href.ends_with(&format!("/info/lfs/objects/{oid1}")));
        assert!(link2.href.ends_with(&format!("/info/lfs/objects/{oid2}")));

        let grant1 = link1
            .header
            .get(LFS_UPLOAD_GRANT_HEADER)
            .expect("first fallback action must carry upload grant header");
        let grant2 = link2
            .header
            .get(LFS_UPLOAD_GRANT_HEADER)
            .expect("second fallback action must carry upload grant header");
        assert_eq!(grant1.len(), 64, "32 random bytes hex-encoded");
        assert_eq!(grant2.len(), 64, "32 random bytes hex-encoded");
        assert_ne!(grant1, grant2, "each object must get a distinct grant");

        let keys = redis_keys_with_prefix(&state).await;
        assert_eq!(keys.len(), 2, "single pipeline must persist both grants");
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn fallback_action_expires_at_matches_grant_ttl() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh23-expires-at-pat";
        insert_pat(&state, 602, "alice", pat).await;
        let headers = bearer_headers(pat);
        let oid = "3333333333333333333333333333333333333333333333333333333333333333";

        let before = Utc::now();
        let resp = lfs_app(state.clone())
            .oneshot(batch_request(
                "upload",
                oid,
                128,
                headers.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        let after = Utc::now();
        assert_eq!(resp.status(), StatusCode::OK);

        let batch = read_batch_response(resp).await;
        let link = &batch.objects[0].actions.as_ref().unwrap()[&Action::Upload];
        let parsed = chrono::DateTime::parse_from_rfc3339(&link.expires_at)
            .expect("expires_at must be valid RFC3339")
            .with_timezone(&Utc);
        let min_expected = before + ChronoDuration::seconds(LFS_UPLOAD_GRANT_TTL_SECS as i64 - 5);
        let max_expected = after + ChronoDuration::seconds(LFS_UPLOAD_GRANT_TTL_SECS as i64 + 5);
        assert!(
            parsed >= min_expected && parsed <= max_expected,
            "fallback upload expires_at ({parsed}) must match 3600s grant TTL window [{min_expected}, {max_expected}]"
        );
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn grant_stored_hashed_only() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh23-hashed-only-pat";
        insert_pat(&state, 603, "alice", pat).await;
        let headers = bearer_headers(pat);
        let oid = "4444444444444444444444444444444444444444444444444444444444444444";

        let resp = lfs_app(state.clone())
            .oneshot(batch_request(
                "upload",
                oid,
                256,
                headers.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        let raw_grant = batch.objects[0].actions.as_ref().unwrap()[&Action::Upload]
            .header
            .get(LFS_UPLOAD_GRANT_HEADER)
            .expect("grant header")
            .clone();

        let keys = redis_keys_with_prefix(&state).await;
        assert_eq!(keys.len(), 1);
        let expected_key = lfs_upload_grant_redis_key(
            &state.git_object_cache.prefix,
            &RedactedLfsUploadGrant(raw_grant.clone()),
        );
        assert_eq!(keys[0], expected_key);
        assert!(
            !keys[0].contains(&raw_grant),
            "Redis key must store SHA-256 hash only, never plaintext grant"
        );

        let mut conn = state.git_object_cache.connection.clone();
        let stored_raw: String = ::redis::cmd("GET")
            .arg(&expected_key)
            .query_async(&mut conn)
            .await
            .expect("fetch grant payload from Redis");
        assert!(
            !stored_raw.contains(&raw_grant),
            "Redis value must not contain plaintext grant"
        );
        let record: LfsUploadGrantRecord =
            serde_json::from_str(&stored_raw).expect("parse stored grant JSON");
        assert_eq!(
            record,
            LfsUploadGrantRecord {
                oid: oid.to_owned(),
                size: 256,
                username: "alice".to_owned(),
            }
        );
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn grant_ttl_is_3600() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh23-ttl-pat";
        insert_pat(&state, 604, "bob", pat).await;
        let headers = bearer_headers(pat);
        let oid = "5555555555555555555555555555555555555555555555555555555555555555";

        let resp = lfs_app(state.clone())
            .oneshot(batch_request(
                "upload",
                oid,
                512,
                headers.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        let raw_grant = batch.objects[0].actions.as_ref().unwrap()[&Action::Upload]
            .header
            .get(LFS_UPLOAD_GRANT_HEADER)
            .expect("grant header")
            .clone();
        let key = lfs_upload_grant_redis_key(
            &state.git_object_cache.prefix,
            &RedactedLfsUploadGrant(raw_grant),
        );

        let mut conn = state.git_object_cache.connection.clone();
        let ttl: i64 = ::redis::cmd("TTL")
            .arg(&key)
            .query_async(&mut conn)
            .await
            .expect("query Redis TTL");
        assert!(
            (3540..=3600).contains(&ttl),
            "expected Redis grant TTL near 3600s, got {ttl}"
        );
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn signed_action_has_no_grant() {
        use tower::ServiceExt;

        let (_temp, mut state) = review_lfs_state(true).await;
        state.storage.lfs_service.obj_storage = PresigningObjectStorage::wrapper();
        let pat = "brh23-signed-no-grant-pat";
        insert_pat(&state, 605, "carol", pat).await;
        let headers = bearer_headers(pat);
        let oid = "6666666666666666666666666666666666666666666666666666666666666666";

        let resp = lfs_app(state.clone())
            .oneshot(batch_request(
                "upload",
                oid,
                1024,
                headers.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        let link = &batch.objects[0].actions.as_ref().unwrap()[&Action::Upload];
        assert!(
            link.href.starts_with("https://signed.example.invalid/"),
            "expected presigned URL, got {}",
            link.href
        );
        assert!(
            !link.header.contains_key(LFS_UPLOAD_GRANT_HEADER),
            "presigned upload action must not include fallback grant header"
        );
        let keys = redis_keys_with_prefix(&state).await;
        assert!(
            keys.is_empty(),
            "presigned upload action must not write Redis grant keys"
        );
    }

    #[tokio::test]
    async fn grant_header_not_logged() {
        use std::{
            io::Write,
            sync::{Arc, Mutex},
        };

        use tower::ServiceExt;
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

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh23-issuer-log-pat";
        insert_pat(&state, 606, "dave", pat).await;
        let headers = bearer_headers(pat);
        let oid = "7777777777777777777777777777777777777777777777777777777777777777";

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

        let resp = async {
            tracing::debug!("brh23_grant_issuer_start");
            let resp = lfs_app(state.clone())
                .oneshot(batch_request("upload", oid, 64, headers.get(AUTHORIZATION)))
                .await
                .unwrap();
            tracing::debug!("brh23_grant_issuer_end");
            resp
        }
        .with_subscriber(subscriber)
        .await;

        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        let raw_grant = batch.objects[0].actions.as_ref().unwrap()[&Action::Upload]
            .header
            .get(LFS_UPLOAD_GRANT_HEADER)
            .expect("grant header")
            .clone();

        let logs = String::from_utf8(capture.0.lock().unwrap().clone()).unwrap();
        assert!(
            logs.contains("brh23_grant_issuer_start") && logs.contains("brh23_grant_issuer_end"),
            "expected debug subscriber to capture logs, got: {logs}"
        );
        assert!(
            !logs.contains(&raw_grant),
            "debug logs must never contain plaintext grant header value"
        );
        cleanup_redis_prefix(&state).await;
    }

    #[test]
    fn grant_parser_not_logged() {
        use std::{
            io::Write,
            sync::{Arc, Mutex},
        };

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

        let secret_grant = "brh23-super-secret-put-grant-token-value";
        let mut headers = HeaderMap::new();
        headers.insert(
            LFS_UPLOAD_GRANT_HEADER,
            HeaderValue::from_str(secret_grant).unwrap(),
        );

        let capture = CapturedLogs(Arc::new(Mutex::new(Vec::new())));
        let writer = capture.clone();
        let subscriber = tracing_subscriber::fmt()
            .with_ansi(false)
            .without_time()
            .with_max_level(tracing::Level::DEBUG)
            .with_writer(move || writer.clone())
            .finish();

        let parsed = tracing::subscriber::with_default(subscriber, || {
            let parsed = parse_lfs_upload_grant_header(&headers).expect("parsed grant");
            tracing::debug!(?parsed, display = %parsed, "brh23_parsed_upload_grant");
            parsed
        });

        assert_eq!(format!("{parsed:?}"), "[REDACTED]");
        assert_eq!(format!("{parsed}"), "[REDACTED]");
        assert_eq!(parse_lfs_upload_grant_header(&HeaderMap::new()), None);

        let logs = String::from_utf8(capture.0.lock().unwrap().clone()).unwrap();
        assert!(logs.contains("brh23_parsed_upload_grant") && logs.contains("[REDACTED]"));
        assert!(
            !logs.contains(secret_grant),
            "PUT grant parser must never emit plaintext grant into debug logs: {logs}"
        );
    }

    #[tokio::test]
    async fn trunk_fallback_batch_issues_no_grant() {
        use tower::ServiceExt;

        let token = "brh23-trunk-push-token";
        let (_temp, state) = trunk_lfs_state_local(token).await;
        let headers = bearer_headers(token);
        let oid = "8888888888888888888888888888888888888888888888888888888888888888";

        let before = Utc::now();
        let resp = lfs_app(state.clone())
            .oneshot(batch_request(
                "upload",
                oid,
                200,
                headers.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        let link = &batch.objects[0].actions.as_ref().unwrap()[&Action::Upload];
        assert!(link.href.ends_with(&format!("/info/lfs/objects/{oid}")));
        assert!(
            !link.header.contains_key(LFS_UPLOAD_GRANT_HEADER),
            "trunk fallback batch must not issue upload grant header"
        );
        let parsed = chrono::DateTime::parse_from_rfc3339(&link.expires_at)
            .expect("expires_at RFC3339")
            .with_timezone(&Utc);
        assert!(
            parsed > before + ChronoDuration::seconds(43200),
            "trunk fallback expires_at must retain default 24h window, got {parsed}"
        );
        let keys = redis_keys_with_prefix(&state).await;
        assert!(
            keys.is_empty(),
            "trunk fallback batch must not write Redis grant keys"
        );
    }

    struct CountingObjectStorage {
        inner: std::sync::Arc<dyn crate::orbit_api::factory::MegaObjectStorageWithLog>,
        put_calls: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    }

    impl CountingObjectStorage {
        fn wrap(
            inner: crate::jupiter::storage::object_storage::MegaObjectStorageWrapper,
        ) -> (
            crate::jupiter::storage::object_storage::MegaObjectStorageWrapper,
            std::sync::Arc<std::sync::atomic::AtomicUsize>,
        ) {
            let put_calls = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
            let store = std::sync::Arc::new(Self {
                inner: inner.inner,
                put_calls: put_calls.clone(),
            });
            (
                crate::jupiter::storage::object_storage::MegaObjectStorageWrapper { inner: store },
                put_calls,
            )
        }
    }

    #[async_trait::async_trait]
    impl crate::orbit_api::object_storage::MegaObjectStorage for CountingObjectStorage {
        async fn put_stream(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            data: crate::orbit_api::object_storage::ObjectByteStream,
            meta: crate::orbit_api::object_storage::ObjectMeta,
        ) -> crate::orbit_api::error::OrbitResult<()> {
            self.put_calls
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            self.inner.put_stream(key, data, meta).await
        }

        async fn get_stream(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
        ) -> crate::orbit_api::error::OrbitResult<(
            crate::orbit_api::object_storage::ObjectByteStream,
            crate::orbit_api::object_storage::ObjectMeta,
        )> {
            self.inner.get_stream(key).await
        }

        async fn get_range_stream(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            start: u64,
            end: Option<u64>,
        ) -> crate::orbit_api::error::OrbitResult<(
            crate::orbit_api::object_storage::ObjectByteStream,
            crate::orbit_api::object_storage::ObjectMeta,
        )> {
            self.inner.get_range_stream(key, start, end).await
        }

        async fn exists(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
        ) -> crate::orbit_api::error::OrbitResult<bool> {
            self.inner.exists(key).await
        }

        async fn signed_url(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            method: axum::http::Method,
            expiry: std::time::Duration,
        ) -> crate::orbit_api::error::OrbitResult<Option<String>> {
            self.inner.signed_url(key, method, expiry).await
        }

        async fn put_many(
            &self,
            objects: crate::orbit_api::object_storage::MultiObjectByteStream<'_>,
            concurrency: usize,
        ) -> crate::orbit_api::error::OrbitResult<()> {
            self.put_calls
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            self.inner.put_many(objects, concurrency).await
        }

        async fn delete(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
        ) -> crate::orbit_api::error::OrbitResult<()> {
            self.inner.delete(key).await
        }
    }

    #[async_trait::async_trait]
    impl crate::orbit_api::log_storage::LogStorage for CountingObjectStorage {
        async fn append(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            data: crate::orbit_api::object_storage::ObjectByteStream,
            meta: crate::orbit_api::object_storage::ObjectMeta,
        ) -> crate::orbit_api::error::OrbitResult<()> {
            self.inner.append(key, data, meta).await
        }

        async fn read_range(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            start: u64,
            end: u64,
        ) -> crate::orbit_api::error::OrbitResult<crate::orbit_api::object_storage::ObjectByteStream>
        {
            self.inner.read_range(key, start, end).await
        }

        async fn read_lines_range(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            start_line: u64,
            end_line: u64,
        ) -> crate::orbit_api::error::OrbitResult<crate::orbit_api::object_storage::ObjectByteStream>
        {
            self.inner.read_lines_range(key, start_line, end_line).await
        }

        async fn append_concurrently(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
            data: crate::orbit_api::object_storage::ObjectByteStream,
            meta: crate::orbit_api::object_storage::ObjectMeta,
        ) -> crate::orbit_api::error::OrbitResult<()> {
            self.inner.append_concurrently(key, data, meta).await
        }

        async fn load_manifest(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
        ) -> crate::orbit_api::error::OrbitResult<crate::orbit_api::log_storage::LogManifest>
        {
            self.inner.load_manifest(key).await
        }

        async fn log_exists(
            &self,
            key: &crate::orbit_api::object_storage::ObjectKey,
        ) -> crate::orbit_api::error::OrbitResult<bool> {
            self.inner.log_exists(key).await
        }
    }

    fn lfs_dual_alias_app(state: MonoApiServiceState) -> axum::Router {
        let api_lfs: axum::Router = routers().with_state(state.clone()).into();
        let info_lfs: axum::Router = lfs_routes().with_state(state).into();
        api_lfs.nest("/info/lfs", info_lfs)
    }

    fn lfs_test_object_key(oid: &str) -> crate::orbit_api::object_storage::ObjectKey {
        crate::orbit_api::object_storage::ObjectKey {
            namespace: crate::orbit_api::object_storage::ObjectNamespace::Lfs,
            key: oid.to_owned(),
        }
    }

    async fn issue_batch_grant(
        state: &MonoApiServiceState,
        auth_header: &HeaderValue,
        payload: &[u8],
    ) -> (String, String) {
        use tower::ServiceExt;

        let oid = hex::encode(Sha256::digest(payload));
        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(batch_request(
                "upload",
                &oid,
                payload.len() as i64,
                Some(auth_header),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        let grant = batch.objects[0].actions.as_ref().unwrap()[&Action::Upload]
            .header
            .get(LFS_UPLOAD_GRANT_HEADER)
            .expect("review fallback batch must issue upload grant")
            .clone();
        (oid, grant)
    }

    #[tokio::test]
    async fn review_put_with_grant() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh25-put-with-grant-pat";
        insert_pat(&state, 701, "alice", pat).await;
        let auth = bearer_headers(pat);
        let payload = b"brh25 review fallback upload payload".to_vec();
        let (oid, grant) =
            issue_batch_grant(&state, auth.get(AUTHORIZATION).unwrap(), &payload).await;

        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, grant)
                    .body(Body::from(payload.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert!(
            state
                .storage
                .lfs_service
                .obj_storage
                .inner
                .exists(&lfs_test_object_key(&oid))
                .await
                .unwrap(),
            "authorized review PUT must persist object"
        );
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn review_put_info_alias_without_grant_is_401() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh25-info-no-grant-pat";
        insert_pat(&state, 702, "alice", pat).await;
        let auth = bearer_headers(pat);
        let payload = b"brh25 info alias missing grant".to_vec();
        let (oid, _grant) =
            issue_batch_grant(&state, auth.get(AUTHORIZATION).unwrap(), &payload).await;

        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid}"))
                    .body(Body::from(payload))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn review_put_api_alias_without_grant_is_401() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh25-api-no-grant-pat";
        insert_pat(&state, 703, "alice", pat).await;
        let auth = bearer_headers(pat);
        let payload = b"brh25 api alias missing grant".to_vec();
        let (oid, grant) =
            issue_batch_grant(&state, auth.get(AUTHORIZATION).unwrap(), &payload).await;

        let app = lfs_dual_alias_app(state.clone());
        let resp_denied = app
            .clone()
            .oneshot(
                Request::put(format!("/api/v1/lfs/objects/{oid}"))
                    .body(Body::from(payload.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp_denied.status(), StatusCode::UNAUTHORIZED);

        // Positive control: `/api/v1/lfs/objects/{oid}` accepts valid grant.
        let resp_ok = app
            .oneshot(
                Request::put(format!("/api/v1/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, grant)
                    .body(Body::from(payload))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp_ok.status(), StatusCode::OK);
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn review_put_s3_backend_without_grant_is_401() {
        use tower::ServiceExt;

        let (_temp, mut state) = review_lfs_state(true).await;
        state.storage.lfs_service.obj_storage = PresigningObjectStorage::wrapper();
        let pat = "brh25-s3-no-grant-pat";
        insert_pat(&state, 704, "carol", pat).await;
        let auth = bearer_headers(pat);
        let payload = b"brh25 s3 direct put without grant".to_vec();
        let oid = hex::encode(Sha256::digest(&payload));

        // Register metadata via review batch on presigning (s3compatible-like) backend.
        let batch_resp = lfs_dual_alias_app(state.clone())
            .oneshot(batch_request(
                "upload",
                &oid,
                payload.len() as i64,
                auth.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(batch_resp.status(), StatusCode::OK);

        let app = lfs_dual_alias_app(state.clone());
        let resp_info = app
            .clone()
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid}"))
                    .body(Body::from(payload.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp_info.status(), StatusCode::UNAUTHORIZED);

        let resp_api = app
            .oneshot(
                Request::put(format!("/api/v1/lfs/objects/{oid}"))
                    .body(Body::from(payload))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp_api.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn review_put_expired_grant_is_401() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh25-expired-grant-pat";
        insert_pat(&state, 705, "dave", pat).await;
        let auth = bearer_headers(pat);
        let payload = b"brh25 expired grant payload".to_vec();
        let (oid, grant) =
            issue_batch_grant(&state, auth.get(AUTHORIZATION).unwrap(), &payload).await;

        let key = lfs_upload_grant_redis_key(
            &state.git_object_cache.prefix,
            &RedactedLfsUploadGrant(grant.clone()),
        );
        let mut conn = state.git_object_cache.connection.clone();
        let _: i64 = ::redis::cmd("PEXPIRE")
            .arg(&key)
            .arg(1)
            .query_async(&mut conn)
            .await
            .expect("expire grant key");
        for _ in 0..50 {
            let exists: i64 = ::redis::cmd("EXISTS")
                .arg(&key)
                .query_async(&mut conn)
                .await
                .expect("check expired key");
            if exists == 0 {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }

        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, grant)
                    .body(Body::from(payload))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn review_put_wrong_oid_is_401() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh25-wrong-oid-pat";
        insert_pat(&state, 706, "eve", pat).await;
        let auth = bearer_headers(pat);
        let payload_a = b"brh25 object A".to_vec();
        let payload_b = b"brh25 object B".to_vec();
        let (_oid_a, grant_a) =
            issue_batch_grant(&state, auth.get(AUTHORIZATION).unwrap(), &payload_a).await;
        let (oid_b, _grant_b) =
            issue_batch_grant(&state, auth.get(AUTHORIZATION).unwrap(), &payload_b).await;

        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid_b}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, grant_a)
                    .body(Body::from(payload_b))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn review_put_rejection_writes_nothing() {
        use std::sync::atomic::Ordering;

        use tower::ServiceExt;

        let (_temp, mut state) = review_lfs_state(true).await;
        let (counted_store, put_calls) =
            CountingObjectStorage::wrap(state.storage.lfs_service.obj_storage.clone());
        state.storage.lfs_service.obj_storage = counted_store;

        let pat = "brh25-rejection-writes-nothing-pat";
        insert_pat(&state, 707, "frank", pat).await;
        let auth = bearer_headers(pat);
        let payload_a = b"brh25 reject writes nothing A".to_vec();
        let payload_b = b"brh25 reject writes nothing B".to_vec();
        let (oid_a, grant_a) =
            issue_batch_grant(&state, auth.get(AUTHORIZATION).unwrap(), &payload_a).await;
        let (oid_b, _grant_b) =
            issue_batch_grant(&state, auth.get(AUTHORIZATION).unwrap(), &payload_b).await;

        let app = lfs_dual_alias_app(state.clone());

        // Missing grant -> 401
        let r1 = app
            .clone()
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid_a}"))
                    .body(Body::from(payload_a.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r1.status(), StatusCode::UNAUTHORIZED);

        // Invalid grant -> 401
        let r2 = app
            .clone()
            .oneshot(
                Request::put(format!("/api/v1/lfs/objects/{oid_a}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, "not-a-registered-grant")
                    .body(Body::from(payload_a.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r2.status(), StatusCode::UNAUTHORIZED);

        // Wrong OID -> 401
        let r3 = app
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid_b}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, grant_a)
                    .body(Body::from(payload_b))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r3.status(), StatusCode::UNAUTHORIZED);

        assert_eq!(
            put_calls.load(Ordering::SeqCst),
            0,
            "rejected review PUTs must never invoke object storage put_stream"
        );
        assert!(
            !state
                .storage
                .lfs_service
                .obj_storage
                .inner
                .exists(&lfs_test_object_key(&oid_a))
                .await
                .unwrap()
        );
        assert!(
            !state
                .storage
                .lfs_service
                .obj_storage
                .inner
                .exists(&lfs_test_object_key(&oid_b))
                .await
                .unwrap()
        );
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn trunk_put_without_grant_succeeds() {
        use tower::ServiceExt;

        let token = "brh25-trunk-put-token";
        let (_temp, state) = trunk_lfs_state_local(token).await;
        let auth = bearer_headers(token);
        let payload = b"brh25 trunk local put without grant".to_vec();
        let oid = hex::encode(Sha256::digest(&payload));

        let app = lfs_dual_alias_app(state.clone());
        let batch_resp = app
            .clone()
            .oneshot(batch_request(
                "upload",
                &oid,
                payload.len() as i64,
                auth.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(batch_resp.status(), StatusCode::OK);
        let batch = read_batch_response(batch_resp).await;
        assert!(
            !batch.objects[0].actions.as_ref().unwrap()[&Action::Upload]
                .header
                .contains_key(LFS_UPLOAD_GRANT_HEADER)
        );

        let put_resp = app
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid}"))
                    .body(Body::from(payload))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(put_resp.status(), StatusCode::OK);
        assert!(
            state
                .storage
                .lfs_service
                .obj_storage
                .inner
                .exists(&lfs_test_object_key(&oid))
                .await
                .unwrap(),
            "trunk PUT without grant must persist object to local storage"
        );
    }

    fn gzip_stored(data: &[u8]) -> Vec<u8> {
        assert!(data.len() <= u16::MAX as usize);
        let mut crc: u32 = 0xffff_ffff;
        for &byte in data {
            crc ^= u32::from(byte);
            for _ in 0..8 {
                let mask = (crc & 1).wrapping_neg();
                crc = (crc >> 1) ^ (0xedb8_8320 & mask);
            }
        }
        crc = !crc;

        let len = data.len() as u16;
        let nlen = !len;
        let mut out = Vec::with_capacity(10 + 5 + data.len() + 8);
        // RFC 1952 gzip header
        out.extend_from_slice(&[0x1f, 0x8b, 0x08, 0x00, 0, 0, 0, 0, 0x00, 0xff]);
        // RFC 1951 final uncompressed DEFLATE block (BFINAL=1, BTYPE=00)
        out.push(0x01);
        out.extend_from_slice(&len.to_le_bytes());
        out.extend_from_slice(&nlen.to_le_bytes());
        out.extend_from_slice(data);
        // RFC 1952 trailer: CRC32 + ISIZE
        out.extend_from_slice(&crc.to_le_bytes());
        out.extend_from_slice(&(data.len() as u32).to_le_bytes());
        out
    }

    async fn review_full_app(
        obj_storage: Option<crate::jupiter::storage::object_storage::MegaObjectStorageWrapper>,
    ) -> (tempfile::TempDir, MonoApiServiceState, axum::Router) {
        use std::sync::Arc;

        use tokio_util::sync::CancellationToken;

        use crate::{
            api::oauth::api_store::BrowserSessionStore,
            ceres::api_service::cache::GitObjectCache,
            config::{Config, OAuthConfig, PushPolicy, reload::ConfigHandle},
            context::AppContext,
            contract::{
                policy::entitystore::SharedEntityStore, vault::integration::vault_core::VaultCore,
            },
            jupiter::{
                service::{lfs_service::LfsService, storage_event_emitter::StorageEventEmitter},
                storage::object_storage::mock_object_storage,
                tests::test_storage_with_config,
            },
        };

        let temp = tempfile::TempDir::new().expect("temp dir");
        let mut config = Config::mock();
        config.monorepo.push_policy = PushPolicy::Review;
        config.git.anonymous_access = true;
        config.oauth = Some(OAuthConfig {
            website_api_base_url: "http://127.0.0.1:3000".to_owned(),
            ..OAuthConfig::default()
        });
        let mut storage = test_storage_with_config(temp.path(), config.clone()).await;
        storage.lfs_service = LfsService {
            lfs_storage: storage.lfs_db_storage(),
            obj_storage: obj_storage.unwrap_or_else(mock_object_storage),
            storage_event_emitter: StorageEventEmitter::disabled(),
        };

        let redis_url = std::env::var("MEGA_REDIS__URL")
            .unwrap_or_else(|_| "redis://127.0.0.1:16379".to_owned());
        let connection = ::redis::aio::ConnectionManager::new_lazy_with_config(
            ::redis::Client::open(redis_url).expect("open redis client"),
            ::redis::aio::ConnectionManagerConfig::new(),
        )
        .expect("lazy connection manager");
        let vault = VaultCore::config(storage.vault_storage(), temp.path().join("vault.key"))
            .await
            .expect("init test vault");
        let entity_store = Arc::new(SharedEntityStore::new());
        let config_arc = Arc::new(config.clone());
        let config_handle = ConfigHandle::new(config);
        let ctx = AppContext {
            storage: storage.clone(),
            vault,
            config: config_arc,
            config_handle,
            connection: connection.clone(),
            notification_shutdown: CancellationToken::new(),
            service_shutdown: CancellationToken::new(),
            entity_store: entity_store.clone(),
            github_sync_worker: None,
        };
        let router = crate::server::http_server::app(ctx, "127.0.0.1".to_owned(), 0)
            .await
            .expect("build full review http_server::app");

        let state = MonoApiServiceState {
            session_store: BrowserSessionStore::Anonymous,
            git_object_cache: Arc::new(GitObjectCache {
                connection,
                prefix: std::env::var("MEGA_GIT_OBJECT_CACHE_PREFIX")
                    .unwrap_or_else(|_| "git-object-rkyv:v1".to_owned()),
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store,
            storage,
        };
        (temp, state, router)
    }

    async fn issue_batch_grant_via_router(
        router: &axum::Router,
        auth_header: &HeaderValue,
        payload: &[u8],
    ) -> (String, String) {
        use tower::ServiceExt;

        let oid = hex::encode(Sha256::digest(payload));
        let resp = router
            .clone()
            .oneshot(batch_request(
                "upload",
                &oid,
                payload.len() as i64,
                Some(auth_header),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        let grant = batch.objects[0].actions.as_ref().unwrap()[&Action::Upload]
            .header
            .get(LFS_UPLOAD_GRANT_HEADER)
            .expect("review fallback batch via full app must issue upload grant")
            .clone();
        (oid, grant)
    }

    #[tokio::test]
    async fn review_put_api_alias_encoded_is_415() {
        use tower::ServiceExt;

        let (_temp, state, router) = review_full_app(None).await;
        let pat = "brh30-api-alias-415-pat";
        insert_pat(&state, 801, "alice", pat).await;
        let auth = bearer_headers(pat);
        let payload = b"brh30 api alias gzip rejected payload".to_vec();
        let (oid, grant) =
            issue_batch_grant_via_router(&router, auth.get(AUTHORIZATION).unwrap(), &payload).await;
        let compressed = gzip_stored(&payload);

        let resp = router
            .oneshot(
                Request::put(format!("/api/v1/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, grant)
                    .header(CONTENT_ENCODING, "gzip")
                    .body(Body::from(compressed))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNSUPPORTED_MEDIA_TYPE);
        assert!(!resp.headers().contains_key(WWW_AUTHENTICATE));
    }

    #[tokio::test]
    async fn review_put_info_alias_encoded_is_415() {
        use tower::ServiceExt;

        let (_temp, state, router) = review_full_app(None).await;
        let pat = "brh30-info-alias-415-pat";
        insert_pat(&state, 802, "bob", pat).await;
        let auth = bearer_headers(pat);
        let payload = b"brh30 info alias gzip rejected payload".to_vec();
        let (oid, grant) =
            issue_batch_grant_via_router(&router, auth.get(AUTHORIZATION).unwrap(), &payload).await;
        let compressed = gzip_stored(&payload);

        let resp = router
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, grant)
                    .header(CONTENT_ENCODING, "gzip")
                    .body(Body::from(compressed))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNSUPPORTED_MEDIA_TYPE);
        assert!(!resp.headers().contains_key(WWW_AUTHENTICATE));
    }

    #[tokio::test]
    async fn review_non_put_decompression_preserved() {
        use tower::ServiceExt;

        let (_temp, state, router) = review_full_app(None).await;
        let pat = "brh30-non-put-gzip-pat";
        insert_pat(&state, 803, "carol", pat).await;
        let auth = bearer_headers(pat);
        let oid = "abababababababababababababababababababababababababababababababab";
        let json_body = serde_json::json!({
            "operation": "upload",
            "transfers": ["basic"],
            "objects": [{ "oid": oid, "size": 64 }],
        })
        .to_string();
        let compressed = gzip_stored(json_body.as_bytes());

        let resp = router
            .oneshot(
                Request::post("/api/v1/lfs/objects/batch")
                    .header(CONTENT_TYPE, LFS_CONTENT_TYPE)
                    .header(CONTENT_ENCODING, "gzip")
                    .header(AUTHORIZATION, auth.get(AUTHORIZATION).unwrap().clone())
                    .body(Body::from(compressed))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(
            resp.status(),
            StatusCode::OK,
            "non-PUT review route POST /api/v1/lfs/objects/batch must still decompress gzip bodies"
        );
        let batch = read_batch_response(resp).await;
        assert_eq!(batch.objects.len(), 1);
        assert!(
            batch.objects[0].actions.as_ref().unwrap()[&Action::Upload]
                .header
                .contains_key(LFS_UPLOAD_GRANT_HEADER)
        );
    }

    #[tokio::test]
    async fn review_put_415_writes_nothing() {
        use std::sync::atomic::Ordering;

        use tower::ServiceExt;

        let (counted_store, put_calls) = CountingObjectStorage::wrap(
            crate::jupiter::storage::object_storage::mock_object_storage(),
        );
        let (_temp, state, router) = review_full_app(Some(counted_store)).await;
        let pat = "brh30-415-writes-nothing-pat";
        insert_pat(&state, 804, "dave", pat).await;
        let auth = bearer_headers(pat);
        let payload = b"brh30 415 writes nothing payload".to_vec();
        let (oid, grant) =
            issue_batch_grant_via_router(&router, auth.get(AUTHORIZATION).unwrap(), &payload).await;
        let compressed = gzip_stored(&payload);

        let r_api = router
            .clone()
            .oneshot(
                Request::put(format!("/api/v1/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, grant.clone())
                    .header(CONTENT_ENCODING, "gzip")
                    .body(Body::from(compressed.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r_api.status(), StatusCode::UNSUPPORTED_MEDIA_TYPE);

        let r_info = router
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, grant)
                    .header(CONTENT_ENCODING, "gzip")
                    .body(Body::from(compressed))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r_info.status(), StatusCode::UNSUPPORTED_MEDIA_TYPE);

        assert_eq!(
            put_calls.load(Ordering::SeqCst),
            0,
            "415-rejected review PUTs must never invoke object storage put_stream"
        );
        assert!(
            !state
                .storage
                .lfs_service
                .obj_storage
                .inner
                .exists(&lfs_test_object_key(&oid))
                .await
                .unwrap()
        );
    }

    struct LoopbackReviewServer {
        _temp: tempfile::TempDir,
        state: MonoApiServiceState,
        addr: std::net::SocketAddr,
        shutdown: Option<tokio::sync::oneshot::Sender<()>>,
        handle: Option<tokio::task::JoinHandle<()>>,
    }

    impl Drop for LoopbackReviewServer {
        fn drop(&mut self) {
            if let Some(tx) = self.shutdown.take() {
                let _ = tx.send(());
            }
            if let Some(handle) = self.handle.take() {
                handle.abort();
            }
        }
    }

    async fn spawn_review_loopback(
        obj_storage: Option<crate::jupiter::storage::object_storage::MegaObjectStorageWrapper>,
    ) -> LoopbackReviewServer {
        let (temp, state, router) = review_full_app(obj_storage).await;
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback listener");
        let addr = listener.local_addr().expect("listener local_addr");
        let (tx, rx) = tokio::sync::oneshot::channel::<()>();
        let handle = tokio::spawn(async move {
            let _ = axum::serve(listener, router)
                .with_graceful_shutdown(async {
                    let _ = rx.await;
                })
                .await;
        });
        LoopbackReviewServer {
            _temp: temp,
            state,
            addr,
            shutdown: Some(tx),
            handle: Some(handle),
        }
    }

    async fn issue_batch_grant_http(
        addr: std::net::SocketAddr,
        pat: &str,
        payload: &[u8],
    ) -> (String, String) {
        let oid = hex::encode(Sha256::digest(payload));
        let client = reqwest::Client::builder()
            .no_proxy()
            .build()
            .expect("build reqwest client");
        let resp = client
            .post(format!("http://{addr}/info/lfs/objects/batch"))
            .header(AUTHORIZATION, format!("Bearer {pat}"))
            .header(CONTENT_TYPE, LFS_CONTENT_TYPE)
            .json(&serde_json::json!({
                "operation": "upload",
                "transfers": ["basic"],
                "objects": [{ "oid": oid, "size": payload.len() as i64 }],
            }))
            .send()
            .await
            .expect("batch request over loopback");
        assert_eq!(resp.status(), reqwest::StatusCode::OK);
        let batch: BatchResponse = resp.json().await.expect("parse BatchResponse");
        let grant = batch.objects[0].actions.as_ref().unwrap()[&Action::Upload]
            .header
            .get(LFS_UPLOAD_GRANT_HEADER)
            .expect("fallback grant header")
            .clone();
        (oid, grant)
    }

    async fn send_raw_http1(addr: std::net::SocketAddr, raw: &[u8]) -> (u16, String) {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};

        let mut stream = tokio::net::TcpStream::connect(addr)
            .await
            .expect("connect loopback tcp");
        stream
            .write_all(raw)
            .await
            .expect("write raw http1 request");
        let mut resp_buf = Vec::new();
        let mut chunk = [0u8; 1024];
        loop {
            let n =
                tokio::time::timeout(std::time::Duration::from_secs(5), stream.read(&mut chunk))
                    .await
                    .expect("http1 response timeout")
                    .expect("read http1 response");
            if n == 0 {
                break;
            }
            resp_buf.extend_from_slice(&chunk[..n]);
            if resp_buf.windows(4).any(|w| w == b"\r\n\r\n") {
                break;
            }
        }
        let text = String::from_utf8_lossy(&resp_buf).into_owned();
        let status_line = text.lines().next().expect("HTTP status line");
        let code: u16 = status_line
            .split_whitespace()
            .nth(1)
            .expect("status code")
            .parse()
            .expect("numeric status code");
        (code, text)
    }

    fn encode_http1_chunked(chunks: &[&[u8]]) -> Vec<u8> {
        let mut out = Vec::new();
        for c in chunks {
            out.extend_from_slice(format!("{:x}\r\n", c.len()).as_bytes());
            out.extend_from_slice(c);
            out.extend_from_slice(b"\r\n");
        }
        out.extend_from_slice(b"0\r\n\r\n");
        out
    }

    #[tokio::test]
    async fn review_put_http1_chunked_exact_size_succeeds() {
        let srv = spawn_review_loopback(None).await;
        let pat = "brh32-chunked-exact-pat";
        insert_pat(&srv.state, 901, "alice", pat).await;
        let payload = b"brh32-libra-compatible-chunked-upload".to_vec();
        let (oid, grant) = issue_batch_grant_http(srv.addr, pat, &payload).await;

        let mut raw = format!(
            "PUT /info/lfs/objects/{oid} HTTP/1.1\r\n\
             Host: {}\r\n\
             {LFS_UPLOAD_GRANT_HEADER}: {grant}\r\n\
             Transfer-Encoding: chunked\r\n\
             Connection: close\r\n\r\n",
            srv.addr
        )
        .into_bytes();
        raw.extend_from_slice(&encode_http1_chunked(&[&payload[..12], &payload[12..]]));

        let (code, _head) = send_raw_http1(srv.addr, &raw).await;
        assert_eq!(code, 200);
        let (mut stream, _) = srv
            .state
            .storage
            .lfs_service
            .obj_storage
            .inner
            .get_stream(&lfs_test_object_key(&oid))
            .await
            .expect("stored chunked object");
        let mut stored = Vec::new();
        while let Some(part) = stream.next().await {
            stored.extend_from_slice(&part.expect("chunk bytes"));
        }
        assert_eq!(stored, payload);
    }

    #[tokio::test]
    async fn review_put_http1_chunked_overrun_is_413() {
        let srv = spawn_review_loopback(None).await;
        let pat = "brh32-chunked-overrun-pat";
        insert_pat(&srv.state, 902, "bob", pat).await;
        let payload = b"0123456789abcdef".to_vec();
        let (oid, grant) = issue_batch_grant_http(srv.addr, pat, &payload).await;

        let mut raw = format!(
            "PUT /info/lfs/objects/{oid} HTTP/1.1\r\n\
             Host: {}\r\n\
             {LFS_UPLOAD_GRANT_HEADER}: {grant}\r\n\
             Transfer-Encoding: chunked\r\n\
             Connection: close\r\n\r\n",
            srv.addr
        )
        .into_bytes();
        raw.extend_from_slice(&encode_http1_chunked(&[&payload[..], b"EXTRA"]));

        let (code, head) = send_raw_http1(srv.addr, &raw).await;
        assert_eq!(code, 413);
        assert!(!head.to_ascii_lowercase().contains("www-authenticate"));
    }

    #[tokio::test]
    async fn review_put_h2c_overrun_is_413() {
        let srv = spawn_review_loopback(None).await;
        let pat = "brh32-h2c-overrun-pat";
        insert_pat(&srv.state, 903, "carol", pat).await;
        let payload = b"0123456789abcdef".to_vec();
        let (oid, grant) = issue_batch_grant_http(srv.addr, pat, &payload).await;

        let h2_client = reqwest::Client::builder()
            .http2_prior_knowledge()
            .no_proxy()
            .build()
            .expect("build h2c reqwest client");
        let body_stream = futures::stream::iter(vec![
            Ok::<bytes::Bytes, std::io::Error>(bytes::Bytes::from_static(b"0123456789abcdef")),
            Ok::<bytes::Bytes, std::io::Error>(bytes::Bytes::from_static(b"overflow-bytes")),
        ]);
        let resp = h2_client
            .put(format!("http://{}/info/lfs/objects/{oid}", srv.addr))
            .header(LFS_UPLOAD_GRANT_HEADER, grant)
            .body(reqwest::Body::wrap_stream(body_stream))
            .send()
            .await
            .expect("h2c PUT request");
        assert_eq!(resp.version(), reqwest::Version::HTTP_2);
        assert_eq!(resp.status(), reqwest::StatusCode::PAYLOAD_TOO_LARGE);
        assert!(!resp.headers().contains_key(WWW_AUTHENTICATE));
    }

    #[tokio::test]
    async fn review_put_mismatched_cl_is_400() {
        let srv = spawn_review_loopback(None).await;
        let pat = "brh32-mismatched-cl-pat";
        insert_pat(&srv.state, 904, "dave", pat).await;
        let payload = b"brh32-exact-size-18".to_vec();
        let (oid, grant) = issue_batch_grant_http(srv.addr, pat, &payload).await;

        // Larger Content-Length than grant.size
        let mut raw_larger = format!(
            "PUT /info/lfs/objects/{oid} HTTP/1.1\r\n\
             Host: {}\r\n\
             {LFS_UPLOAD_GRANT_HEADER}: {grant}\r\n\
             Content-Length: {}\r\n\
             Connection: close\r\n\r\n",
            srv.addr,
            payload.len() + 5
        )
        .into_bytes();
        raw_larger.extend_from_slice(&payload);
        raw_larger.extend_from_slice(b"12345");
        let (code_larger, head_larger) = send_raw_http1(srv.addr, &raw_larger).await;
        assert_eq!(code_larger, 400);
        assert!(
            !head_larger
                .to_ascii_lowercase()
                .contains("www-authenticate")
        );

        // Smaller Content-Length than grant.size
        let mut raw_smaller = format!(
            "PUT /api/v1/lfs/objects/{oid} HTTP/1.1\r\n\
             Host: {}\r\n\
             {LFS_UPLOAD_GRANT_HEADER}: {grant}\r\n\
             Content-Length: {}\r\n\
             Connection: close\r\n\r\n",
            srv.addr,
            payload.len() - 4
        )
        .into_bytes();
        raw_smaller.extend_from_slice(&payload[..payload.len() - 4]);
        let (code_smaller, _) = send_raw_http1(srv.addr, &raw_smaller).await;
        assert_eq!(code_smaller, 400);
    }

    #[tokio::test]
    async fn review_put_chunked_underflow_is_400() {
        let srv = spawn_review_loopback(None).await;
        let pat = "brh32-underflow-pat";
        insert_pat(&srv.state, 905, "eve", pat).await;
        let payload = b"brh32-underflow-full-body".to_vec();
        let (oid, grant) = issue_batch_grant_http(srv.addr, pat, &payload).await;

        let mut raw = format!(
            "PUT /info/lfs/objects/{oid} HTTP/1.1\r\n\
             Host: {}\r\n\
             {LFS_UPLOAD_GRANT_HEADER}: {grant}\r\n\
             Transfer-Encoding: chunked\r\n\
             Connection: close\r\n\r\n",
            srv.addr
        )
        .into_bytes();
        raw.extend_from_slice(&encode_http1_chunked(&[&payload[..10]]));

        let (code, head) = send_raw_http1(srv.addr, &raw).await;
        assert_eq!(code, 400);
        assert!(!head.to_ascii_lowercase().contains("www-authenticate"));
    }

    #[tokio::test]
    async fn review_put_tcp_exact_cl_bounds_body() {
        let srv = spawn_review_loopback(None).await;
        let pat = "brh32-tcp-cl-bound-pat";
        insert_pat(&srv.state, 906, "frank", pat).await;
        let payload = b"brh32-exact-cl-payload".to_vec();
        let (oid, grant) = issue_batch_grant_http(srv.addr, pat, &payload).await;

        let mut raw = format!(
            "PUT /info/lfs/objects/{oid} HTTP/1.1\r\n\
             Host: {}\r\n\
             {LFS_UPLOAD_GRANT_HEADER}: {grant}\r\n\
             Content-Length: {}\r\n\r\n",
            srv.addr,
            payload.len()
        )
        .into_bytes();
        raw.extend_from_slice(&payload);
        // Trailing malformed bytes on the same TCP connection after Content-Length boundary.
        raw.extend_from_slice(b"NOT_A_VALID_HTTP_REQUEST_GARBAGE\r\n\r\n");

        let (code, _head) = send_raw_http1(srv.addr, &raw).await;
        assert_eq!(code, 200);
        let (mut stream, meta) = srv
            .state
            .storage
            .lfs_service
            .obj_storage
            .inner
            .get_stream(&lfs_test_object_key(&oid))
            .await
            .expect("stored object");
        let mut stored = Vec::new();
        while let Some(part) = stream.next().await {
            stored.extend_from_slice(&part.expect("object bytes"));
        }
        assert_eq!(meta.size as usize, payload.len());
        assert_eq!(stored.len(), payload.len());
        assert_eq!(stored, payload);
    }

    #[tokio::test]
    async fn review_put_413_writes_nothing() {
        use std::sync::atomic::Ordering;

        let (counted_store, put_calls) = CountingObjectStorage::wrap(
            crate::jupiter::storage::object_storage::mock_object_storage(),
        );
        let srv = spawn_review_loopback(Some(counted_store)).await;
        let pat = "brh32-413-zero-write-pat";
        insert_pat(&srv.state, 907, "grace", pat).await;
        let payload = b"0123456789".to_vec();
        let (oid, grant) = issue_batch_grant_http(srv.addr, pat, &payload).await;

        let mut raw = format!(
            "PUT /info/lfs/objects/{oid} HTTP/1.1\r\n\
             Host: {}\r\n\
             {LFS_UPLOAD_GRANT_HEADER}: {grant}\r\n\
             Transfer-Encoding: chunked\r\n\
             Connection: close\r\n\r\n",
            srv.addr
        )
        .into_bytes();
        raw.extend_from_slice(&encode_http1_chunked(&[&payload[..], b"overflow"]));

        let (code, _) = send_raw_http1(srv.addr, &raw).await;
        assert_eq!(code, 413);
        assert_eq!(
            put_calls.load(Ordering::SeqCst),
            0,
            "413-rejected PUT must never write to object storage"
        );
        assert!(
            !srv.state
                .storage
                .lfs_service
                .obj_storage
                .inner
                .exists(&lfs_test_object_key(&oid))
                .await
                .unwrap()
        );
    }

    #[tokio::test]
    async fn review_put_400_writes_nothing() {
        use std::sync::atomic::Ordering;

        let (counted_store, put_calls) = CountingObjectStorage::wrap(
            crate::jupiter::storage::object_storage::mock_object_storage(),
        );
        let srv = spawn_review_loopback(Some(counted_store)).await;
        let pat = "brh32-400-zero-write-pat";
        insert_pat(&srv.state, 908, "heidi", pat).await;
        let payload = b"brh32-400-zero-write-body".to_vec();
        let (oid, grant) = issue_batch_grant_http(srv.addr, pat, &payload).await;

        // Mismatched Content-Length -> 400
        let mut raw_cl = format!(
            "PUT /info/lfs/objects/{oid} HTTP/1.1\r\n\
             Host: {}\r\n\
             {LFS_UPLOAD_GRANT_HEADER}: {grant}\r\n\
             Content-Length: {}\r\n\
             Connection: close\r\n\r\n",
            srv.addr,
            payload.len() + 3
        )
        .into_bytes();
        raw_cl.extend_from_slice(&payload);
        raw_cl.extend_from_slice(b"xyz");
        let (code_cl, _) = send_raw_http1(srv.addr, &raw_cl).await;
        assert_eq!(code_cl, 400);

        // Chunked underflow -> 400
        let mut raw_under = format!(
            "PUT /api/v1/lfs/objects/{oid} HTTP/1.1\r\n\
             Host: {}\r\n\
             {LFS_UPLOAD_GRANT_HEADER}: {grant}\r\n\
             Transfer-Encoding: chunked\r\n\
             Connection: close\r\n\r\n",
            srv.addr
        )
        .into_bytes();
        raw_under.extend_from_slice(&encode_http1_chunked(&[&payload[..5]]));
        let (code_under, _) = send_raw_http1(srv.addr, &raw_under).await;
        assert_eq!(code_under, 400);

        assert_eq!(
            put_calls.load(Ordering::SeqCst),
            0,
            "400-rejected PUTs must never write to object storage"
        );
        assert!(
            !srv.state
                .storage
                .lfs_service
                .obj_storage
                .inner
                .exists(&lfs_test_object_key(&oid))
                .await
                .unwrap()
        );
    }

    async fn seed_raw_grant_in_redis(
        state: &MonoApiServiceState,
        raw_grant: &str,
        record: &LfsUploadGrantRecord,
    ) {
        let grant = RedactedLfsUploadGrant(raw_grant.to_owned());
        let key = lfs_upload_grant_redis_key(&state.git_object_cache.prefix, &grant);
        let payload = serde_json::to_string(record).expect("serialize grant record");
        let mut conn = state.git_object_cache.connection.clone();
        let _: () = ::redis::cmd("SET")
            .arg(&key)
            .arg(payload)
            .arg("EX")
            .arg(LFS_UPLOAD_GRANT_TTL_SECS)
            .query_async(&mut conn)
            .await
            .expect("seed raw grant in Redis");
    }

    #[tokio::test]
    async fn fallback_batch_rejects_oversize_object_422() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh29-oversize-422-pat";
        insert_pat(&state, 951, "alice", pat).await;
        let auth = bearer_headers(pat);
        let oid = "1212121212121212121212121212121212121212121212121212121212121212";
        let oversize = handler::MAX_REVIEW_FALLBACK_LFS_BYTES + 1;

        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(batch_request(
                "upload",
                oid,
                oversize,
                auth.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        assert_eq!(batch.objects.len(), 1);
        assert!(batch.objects[0].actions.is_none());
        let err = batch.objects[0]
            .error
            .as_ref()
            .expect("oversize fallback object must return object error");
        assert_eq!(err.code, 422);
        assert!(err.message.contains("s3compatible"));
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn fallback_batch_oversize_issues_no_grant() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh29-oversize-no-grant-pat";
        insert_pat(&state, 952, "bob", pat).await;
        let auth = bearer_headers(pat);
        let oid = "1313131313131313131313131313131313131313131313131313131313131313";
        let oversize = handler::MAX_REVIEW_FALLBACK_LFS_BYTES + 1;

        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(batch_request(
                "upload",
                oid,
                oversize,
                auth.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        assert_eq!(batch.objects[0].error.as_ref().unwrap().code, 422);
        let keys = redis_keys_with_prefix(&state).await;
        assert!(
            keys.is_empty(),
            "oversize rejected fallback batch must not persist any Redis grant key"
        );
    }

    #[tokio::test]
    async fn fallback_batch_oversize_creates_no_meta_row() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh29-oversize-no-meta-pat";
        insert_pat(&state, 953, "carol", pat).await;
        let auth = bearer_headers(pat);
        let oid = "1414141414141414141414141414141414141414141414141414141414141414";
        let oversize = handler::MAX_REVIEW_FALLBACK_LFS_BYTES + 1;

        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(batch_request(
                "upload",
                oid,
                oversize,
                auth.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        assert_eq!(batch.objects[0].error.as_ref().unwrap().code, 422);
        let meta = state
            .storage
            .lfs_db_storage()
            .get_lfs_object(oid)
            .await
            .expect("query lfs_objects");
        assert!(
            meta.is_none(),
            "oversize rejected fallback batch must not insert orphan lfs_objects metadata row"
        );
    }

    #[tokio::test]
    async fn fallback_batch_existing_oversize_is_idempotent() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh29-existing-oversize-pat";
        insert_pat(&state, 954, "dave", pat).await;
        let auth = bearer_headers(pat);
        let oid = "1515151515151515151515151515151515151515151515151515151515151515";
        let oversize = handler::MAX_REVIEW_FALLBACK_LFS_BYTES + 4096;

        // Seed existing DB metadata row and object presence in object storage.
        let meta = crate::ceres::lfs::lfs_structs::MetaObject {
            oid: oid.to_owned(),
            size: oversize,
            exist: true,
        };
        state
            .storage
            .lfs_db_storage()
            .new_lfs_object(meta.into())
            .await
            .expect("seed existing oversize metadata");
        state
            .storage
            .lfs_service
            .obj_storage
            .inner
            .put_stream(
                &lfs_test_object_key(oid),
                Box::pin(futures::stream::iter([Ok(bytes::Bytes::from_static(b"x"))])),
                crate::orbit_api::object_storage::ObjectMeta {
                    size: oversize,
                    ..Default::default()
                },
            )
            .await
            .expect("seed existing object key");

        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(batch_request(
                "upload",
                oid,
                oversize,
                auth.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        assert_eq!(batch.objects.len(), 1);
        assert!(
            batch.objects[0].error.is_none(),
            "already-stored oversize object must succeed idempotently"
        );
        assert!(
            batch.objects[0].actions.is_none(),
            "already-stored oversize object must omit upload action"
        );
        let keys = redis_keys_with_prefix(&state).await;
        assert!(keys.is_empty());
    }

    #[tokio::test]
    async fn trunk_fallback_batch_has_no_size_cap() {
        use tower::ServiceExt;

        let token = "brh29-trunk-uncapped-token";
        let (_temp, state) = trunk_lfs_state_local(token).await;
        let auth = bearer_headers(token);
        let oid = "1616161616161616161616161616161616161616161616161616161616161616";
        let oversize = handler::MAX_REVIEW_FALLBACK_LFS_BYTES + 1;

        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(batch_request(
                "upload",
                oid,
                oversize,
                auth.get(AUTHORIZATION),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let batch = read_batch_response(resp).await;
        assert_eq!(batch.objects.len(), 1);
        assert!(
            batch.objects[0].error.is_none(),
            "trunk fallback batch must not enforce the 32 MiB review cap"
        );
        let upload = &batch.objects[0].actions.as_ref().unwrap()[&Action::Upload];
        assert!(upload.href.ends_with(&format!("/info/lfs/objects/{oid}")));
        assert!(!upload.header.contains_key(LFS_UPLOAD_GRANT_HEADER));
    }

    #[tokio::test]
    async fn review_put_oversize_grant_is_400() {
        use tower::ServiceExt;

        let (_temp, state) = review_lfs_state(true).await;
        let oid = "1717171717171717171717171717171717171717171717171717171717171717";
        let oversize = handler::MAX_REVIEW_FALLBACK_LFS_BYTES + 1;
        let raw_grant = "brh29-legacy-oversize-grant-token-value";
        seed_raw_grant_in_redis(
            &state,
            raw_grant,
            &LfsUploadGrantRecord {
                oid: oid.to_owned(),
                size: oversize,
                username: "alice".to_owned(),
            },
        )
        .await;

        let app = lfs_dual_alias_app(state.clone());
        let r_info = app
            .clone()
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, raw_grant)
                    .body(Body::from("ignored"))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r_info.status(), StatusCode::BAD_REQUEST);
        assert!(!r_info.headers().contains_key(WWW_AUTHENTICATE));

        let r_api = app
            .oneshot(
                Request::put(format!("/api/v1/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, raw_grant)
                    .body(Body::from("ignored"))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(r_api.status(), StatusCode::BAD_REQUEST);
        assert!(!r_api.headers().contains_key(WWW_AUTHENTICATE));
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn review_put_oversize_grant_writes_nothing() {
        use std::sync::atomic::Ordering;

        use tower::ServiceExt;

        let (_temp, mut state) = review_lfs_state(true).await;
        let (counted_store, put_calls) =
            CountingObjectStorage::wrap(state.storage.lfs_service.obj_storage.clone());
        state.storage.lfs_service.obj_storage = counted_store;

        let oid = "1818181818181818181818181818181818181818181818181818181818181818";
        let oversize = handler::MAX_REVIEW_FALLBACK_LFS_BYTES + 1;
        let raw_grant = "brh29-oversize-zero-write-grant";
        seed_raw_grant_in_redis(
            &state,
            raw_grant,
            &LfsUploadGrantRecord {
                oid: oid.to_owned(),
                size: oversize,
                username: "bob".to_owned(),
            },
        )
        .await;

        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, raw_grant)
                    .body(Body::from("ignored"))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        assert_eq!(
            put_calls.load(Ordering::SeqCst),
            0,
            "oversize-grant 400 rejection must never invoke object storage put_stream"
        );
        assert!(
            !state
                .storage
                .lfs_service
                .obj_storage
                .inner
                .exists(&lfs_test_object_key(oid))
                .await
                .unwrap()
        );
        cleanup_redis_prefix(&state).await;
    }

    // ------------------------------------------------------------------
    // BRH-31: review fallback PUT size_hint precheck & zero-realloc read
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn review_put_size_hint_overrun_returns_413() {
        use std::sync::atomic::Ordering;

        use tower::ServiceExt;

        let (_temp, mut state) = review_lfs_state(true).await;
        let (counted_store, put_calls) =
            CountingObjectStorage::wrap(state.storage.lfs_service.obj_storage.clone());
        state.storage.lfs_service.obj_storage = counted_store;

        let payload = vec![b's'; 33];
        let probe_body = Body::from(payload.clone());
        assert_eq!(probe_body.size_hint().lower(), 33);

        // Directly verify the pre-allocation size_hint gate fires before
        // `Vec::with_capacity` or polling any frames.
        let mut stats = ReviewBodyReadStats::default();
        let err_resp = read_review_lfs_body_bounded_inner(probe_body, 32, Some(&mut stats))
            .await
            .expect_err("body with size_hint().lower() > expected_len must fail with 413");
        assert_eq!(err_resp.status(), StatusCode::PAYLOAD_TOO_LARGE);
        assert!(
            stats.rejected_by_size_hint,
            "rejection must happen in the pre-allocation size_hint check"
        );
        assert_eq!(
            stats.cap_before, 0,
            "must not preallocate before size_hint check"
        );
        assert_eq!(
            stats.ptr_before, 0,
            "must not allocate before size_hint check"
        );

        // End-to-end in-process review PUT across both aliases without a
        // Content-Length header so the body size_hint gate is exercised.
        let oid = "1919191919191919191919191919191919191919191919191919191919191919";
        let raw_grant = "brh31-size-hint-overrun-grant";
        seed_raw_grant_in_redis(
            &state,
            raw_grant,
            &LfsUploadGrantRecord {
                oid: oid.to_owned(),
                size: 32,
                username: "alice".to_owned(),
            },
        )
        .await;

        for path in [
            format!("/info/lfs/objects/{oid}"),
            format!("/api/v1/lfs/objects/{oid}"),
        ] {
            let resp = lfs_dual_alias_app(state.clone())
                .oneshot(
                    Request::put(&path)
                        .header(LFS_UPLOAD_GRANT_HEADER, raw_grant)
                        .body(Body::from(payload.clone()))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                resp.status(),
                StatusCode::PAYLOAD_TOO_LARGE,
                "size_hint overrun on {path} must return 413"
            );
            assert!(!resp.headers().contains_key(WWW_AUTHENTICATE));
        }
        assert_eq!(put_calls.load(Ordering::SeqCst), 0);
        assert!(
            !state
                .storage
                .lfs_service
                .obj_storage
                .inner
                .exists(&lfs_test_object_key(oid))
                .await
                .unwrap()
        );
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn review_put_stream_overrun_stops_polling() {
        use std::{
            sync::{
                Arc,
                atomic::{AtomicUsize, Ordering},
            },
            task::Poll,
        };

        use tower::ServiceExt;

        let (_temp, mut state) = review_lfs_state(true).await;
        let (counted_store, put_calls) =
            CountingObjectStorage::wrap(state.storage.lfs_service.obj_storage.clone());
        state.storage.lfs_service.obj_storage = counted_store;

        let oid = "1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a";
        let raw_grant = "brh31-stream-overrun-stop-poll-grant";
        seed_raw_grant_in_redis(
            &state,
            raw_grant,
            &LfsUploadGrantRecord {
                oid: oid.to_owned(),
                size: 16,
                username: "alice".to_owned(),
            },
        )
        .await;

        let polls = Arc::new(AtomicUsize::new(0));
        let polls_clone = polls.clone();
        let synthetic_stream = futures::stream::poll_fn(move |_cx| {
            let step = polls_clone.fetch_add(1, Ordering::SeqCst);
            match step {
                0 => Poll::Ready(Some(Ok::<bytes::Bytes, std::io::Error>(
                    bytes::Bytes::from_static(&[b'a'; 10]),
                ))),
                1 => Poll::Ready(Some(Ok(bytes::Bytes::from_static(&[b'b'; 7])))),
                _ => panic!("tail chunk must never be polled after overrun exceeds grant.size"),
            }
        });
        let body = Body::from_stream(synthetic_stream);
        assert_eq!(
            body.size_hint().lower(),
            0,
            "streaming body must bypass size_hint gate to test chunk-level overrun stop"
        );

        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(
                Request::put(format!("/api/v1/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, raw_grant)
                    .body(body)
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::PAYLOAD_TOO_LARGE);
        assert!(!resp.headers().contains_key(WWW_AUTHENTICATE));
        assert_eq!(
            polls.load(Ordering::SeqCst),
            2,
            "reader must stop polling immediately upon the overflowing chunk"
        );
        assert_eq!(put_calls.load(Ordering::SeqCst), 0);
        assert!(
            !state
                .storage
                .lfs_service
                .obj_storage
                .inner
                .exists(&lfs_test_object_key(oid))
                .await
                .unwrap()
        );
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn review_put_no_realloc_ptr_unchanged() {
        use tower::ServiceExt;

        let chunks: Vec<Result<bytes::Bytes, std::io::Error>> = (0..4u8)
            .map(|idx| Ok(bytes::Bytes::from(vec![b'a' + idx; 4096])))
            .collect();
        let expected_len = 4 * 4096;
        let body = Body::from_stream(futures::stream::iter(chunks));
        assert_eq!(body.size_hint().lower(), 0);

        let mut stats = ReviewBodyReadStats::default();
        let bytes = read_review_lfs_body_bounded_inner(body, expected_len, Some(&mut stats))
            .await
            .expect("multi-chunk body matching expected_len must succeed");
        assert_eq!(bytes.len(), expected_len);
        assert!(!stats.rejected_by_size_hint);
        assert_ne!(stats.ptr_before, 0);
        assert_eq!(
            stats.ptr_before, stats.ptr_after,
            "preallocated buffer pointer must stay unchanged across all chunks (zero realloc)"
        );

        // End-to-end review batch + multi-chunk PUT with the same payload succeeds.
        let (_temp, state) = review_lfs_state(true).await;
        let pat = "brh31-no-realloc-ptr-pat";
        insert_pat(&state, 811, "alice", pat).await;
        let auth = bearer_headers(pat);
        let (oid, grant) =
            issue_batch_grant(&state, auth.get(AUTHORIZATION).unwrap(), &bytes).await;
        let e2e_chunks: Vec<Result<bytes::Bytes, std::io::Error>> = (0..4u8)
            .map(|idx| Ok(bytes::Bytes::from(vec![b'a' + idx; 4096])))
            .collect();
        let resp = lfs_dual_alias_app(state.clone())
            .oneshot(
                Request::put(format!("/info/lfs/objects/{oid}"))
                    .header(LFS_UPLOAD_GRANT_HEADER, grant)
                    .body(Body::from_stream(futures::stream::iter(e2e_chunks)))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert!(
            state
                .storage
                .lfs_service
                .obj_storage
                .inner
                .exists(&lfs_test_object_key(&oid))
                .await
                .unwrap()
        );
        cleanup_redis_prefix(&state).await;
    }

    #[tokio::test]
    async fn review_put_no_realloc_cap_unchanged() {
        // Non-power-of-two total length (5 * 4000 = 20_000 bytes) across
        // multiple chunks ensures `Vec::new()` doubling would have diverged
        // from `expected_len`, whereas `Vec::with_capacity(expected_len)` keeps
        // capacity identical before and after reading.
        let chunks: Vec<Result<bytes::Bytes, std::io::Error>> = (0..5u8)
            .map(|idx| Ok(bytes::Bytes::from(vec![b'0' + idx; 4000])))
            .collect();
        let expected_len = 5 * 4000;
        let body = Body::from_stream(futures::stream::iter(chunks));
        assert_eq!(body.size_hint().lower(), 0);

        let mut stats = ReviewBodyReadStats::default();
        let bytes = read_review_lfs_body_bounded_inner(body, expected_len, Some(&mut stats))
            .await
            .expect("multi-chunk body matching expected_len must succeed");
        assert_eq!(bytes.len(), expected_len);
        assert!(!stats.rejected_by_size_hint);
        assert_eq!(stats.cap_before, expected_len);
        assert_eq!(
            stats.cap_before, stats.cap_after,
            "preallocated buffer capacity must remain identical before and after reading"
        );
    }
}
