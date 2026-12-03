use axum::{
    http::StatusCode,
    response::{IntoResponse, Json, Response},
};

use super::{BuckError, ImportRepoError, MegaError, PathPolicyError};
use crate::contract::api::common::CommonResult;

/// Parse [code:xxx] format from error message.
/// Returns (status_code, clean_message) if found, None otherwise.
fn parse_error_code(err_str: &str) -> Option<(&str, &str)> {
    // Find [code:xxx] anywhere in the string
    let start = err_str.find("[code:")?;
    let code_start = start + 6; // Skip "[code:"

    // Find the closing bracket after [code:
    let remaining = &err_str[start..];
    let code_end_relative = remaining.find(']')?;

    // Ensure we have at least one character for the code
    if code_end_relative <= 6 {
        return None;
    }

    let code_end = start + code_end_relative;
    let code = &err_str[code_start..code_end];

    // Validate that code is not empty and contains only valid characters
    if code.is_empty() || !code.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }

    // Extract message after the closing bracket; allow empty messages for compatibility
    let msg_start = code_end + 1;
    let msg = err_str.get(msg_start..).unwrap_or("").trim_start();

    Some((code, msg))
}

/// Closed conflict taxonomy for `[github_sync]` operator HTTP responses (`OX-76`, `OX-45`, `OX-17`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GithubSyncOperatorConflictKind {
    /// Request `expected_remote_tip` / `expected_local_oid` did not match current state.
    PreconditionMismatch,
    /// Cursor SQL CAS lost a concurrent generation race.
    CursorCasConflict,
    /// Binding state does not permit the requested operator mutation.
    StateNotAllowed,
}

impl GithubSyncOperatorConflictKind {
    pub const fn code(self) -> &'static str {
        match self {
            Self::PreconditionMismatch => "precondition_mismatch",
            Self::CursorCasConflict => "cursor_cas_conflict",
            Self::StateNotAllowed => "state_not_allowed",
        }
    }

    pub const fn message(self) -> &'static str {
        match self {
            Self::PreconditionMismatch => "operator request precondition did not match",
            Self::CursorCasConflict => "binding cursor changed concurrently",
            Self::StateNotAllowed => "binding state does not allow this operator command",
        }
    }
}

/// Allowlisted HTTP error JSON DTO for `[github_sync]` operator routes (`OX-76` AC-3).
///
/// Contains strictly fixed `code` and `message` fields — raw credentials,
/// request contexts, and arbitrary internal error types cannot be attached.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize, utoipa::ToSchema)]
pub struct GithubSyncOperatorErrorDto {
    pub code: String,
    pub message: String,
}

impl GithubSyncOperatorErrorDto {
    pub fn from_static(code: &'static str, message: &'static str) -> Self {
        Self {
            code: code.to_owned(),
            message: message.to_owned(),
        }
    }
}

/// Uniform HTTP error projection for `[github_sync]` operator APIs (`OX-76`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GithubSyncOperatorError {
    Unauthenticated,
    Forbidden,
    UnknownBinding,
    Conflict(GithubSyncOperatorConflictKind),
    AuditUnavailable,
    Internal,
}

impl GithubSyncOperatorError {
    pub const fn status(self) -> StatusCode {
        match self {
            Self::Unauthenticated => StatusCode::UNAUTHORIZED,
            Self::Forbidden => StatusCode::FORBIDDEN,
            Self::UnknownBinding => StatusCode::NOT_FOUND,
            Self::Conflict(_) => StatusCode::CONFLICT,
            Self::AuditUnavailable | Self::Internal => StatusCode::INTERNAL_SERVER_ERROR,
        }
    }

    pub fn to_dto(self) -> GithubSyncOperatorErrorDto {
        match self {
            Self::Unauthenticated => GithubSyncOperatorErrorDto::from_static(
                "unauthenticated",
                "operator authentication required",
            ),
            Self::Forbidden => GithubSyncOperatorErrorDto::from_static(
                "forbidden",
                "operator token is not authorized for this binding or action",
            ),
            Self::UnknownBinding => GithubSyncOperatorErrorDto::from_static(
                "unknown_binding",
                "github sync binding not found",
            ),
            Self::Conflict(kind) => {
                GithubSyncOperatorErrorDto::from_static(kind.code(), kind.message())
            }
            Self::AuditUnavailable => GithubSyncOperatorErrorDto::from_static(
                "audit_unavailable",
                "operator audit recording failed",
            ),
            Self::Internal => {
                GithubSyncOperatorErrorDto::from_static("internal_error", "internal operator error")
            }
        }
    }
}

impl IntoResponse for GithubSyncOperatorError {
    fn into_response(self) -> Response {
        (self.status(), Json(self.to_dto())).into_response()
    }
}

#[derive(Debug)]
pub struct ApiError {
    inner: anyhow::Error,
    status: StatusCode,
    /// The message is a stable contract (e.g. `PathPolicyError`): send it as
    /// is instead of stripping a `[code:…]` marker it may contain.
    verbatim: bool,
    /// Send the stable text even when the status is 5xx. Traces uses this so
    /// `query_timeout` and `search_unavailable` stay visible. The text is the
    /// contract code, not an internal detail.
    publish_message: bool,
}

impl ApiError {
    // Preserve an API that can be constructed from an anyhow::Error (maps to 500 by default)
    pub fn new(err: impl Into<anyhow::Error>) -> Self {
        Self {
            inner: err.into(),
            status: StatusCode::INTERNAL_SERVER_ERROR,
            verbatim: false,
            publish_message: false,
        }
    }

    // Create an ApiError with explicit status code
    pub fn with_status(status: StatusCode, err: impl Into<anyhow::Error>) -> Self {
        Self {
            inner: err.into(),
            status,
            verbatim: false,
            publish_message: false,
        }
    }

    pub fn bad_request(err: impl Into<anyhow::Error>) -> Self {
        Self::with_status(StatusCode::BAD_REQUEST, err)
    }

    pub fn not_found(err: impl Into<anyhow::Error>) -> Self {
        Self::with_status(StatusCode::NOT_FOUND, err)
    }

    pub fn forbidden(err: impl Into<anyhow::Error>) -> Self {
        Self::with_status(StatusCode::FORBIDDEN, err)
    }

    pub fn internal(err: impl Into<anyhow::Error>) -> Self {
        Self::with_status(StatusCode::INTERNAL_SERVER_ERROR, err)
    }

    /// HTTP status this error answers with (plan-20260923 ADR-FU-10 item 4).
    pub fn status(&self) -> StatusCode {
        self.status
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        let err_str = self.inner.to_string();

        // Remove [code:xxx] prefix from error message for cleaner display
        let err_msg = if self.verbatim {
            err_str
        } else if let Some((_, msg)) = parse_error_code(&err_str) {
            msg.to_string()
        } else {
            err_str
        };

        tracing::error!("Application error: {}", err_msg);

        // Only expose detailed error messages for 4xx (client) errors
        // For 5xx (server) errors, use generic message to avoid leaking internal details
        let response_msg = if self.publish_message || self.status.is_client_error() {
            err_msg
        } else {
            "Internal server error".to_string()
        };

        let body = Json(CommonResult::<()> {
            req_result: false,
            data: None,
            err_message: response_msg,
        });
        (self.status, body).into_response()
    }
}

// Generic From implementation: converts any error to ApiError
// 1. Typed MegaError matching (for type-safe error handling)
// 2. Fallback: parse [code:xxx] format (for backwards compatibility)
// 3. Default: internal server error
impl<E> From<E> for ApiError
where
    E: Into<anyhow::Error>,
{
    fn from(err: E) -> Self {
        let anyhow_err = err.into();

        // Path policy and ImportRepo errors carry a stable `<CODE>: …` text,
        // bare or wrapped.
        let contract_status = anyhow_err
            .downcast_ref::<PathPolicyError>()
            .or_else(|| match anyhow_err.downcast_ref::<MegaError>() {
                Some(MegaError::PathPolicy(policy)) => Some(policy),
                _ => None,
            })
            .map(PathPolicyError::http_status)
            .or_else(|| {
                anyhow_err
                    .downcast_ref::<ImportRepoError>()
                    .or_else(|| match anyhow_err.downcast_ref::<MegaError>() {
                        Some(MegaError::ImportRepo(err)) => Some(err),
                        _ => None,
                    })
                    .map(ImportRepoError::http_status)
            });
        if let Some(status) = contract_status {
            return ApiError {
                inner: anyhow_err,
                status,
                verbatim: true,
                publish_message: false,
            };
        }

        if let Some(MegaError::Traces(traces)) = anyhow_err.downcast_ref::<MegaError>() {
            let status = traces.http_status();
            let code = traces.code();
            let message = traces.public_message();
            let message = if message.starts_with(code) {
                message
            } else {
                code.to_owned()
            };
            return ApiError {
                inner: anyhow::anyhow!(message),
                status,
                verbatim: true,
                publish_message: true,
            };
        }

        // Try typed matching first: check if error is MegaError
        // Use downcast_ref (borrowing) instead of downcast (ownership) to preserve error context
        if let Some(mega_err) = anyhow_err.downcast_ref::<MegaError>() {
            // Handle Buck business errors with specific HTTP status codes
            if let MegaError::Buck(buck_err) = mega_err {
                let status = match buck_err {
                    BuckError::SessionNotFound(_) | BuckError::FileNotInManifest(_) => {
                        StatusCode::NOT_FOUND
                    }
                    BuckError::SessionExpired => StatusCode::GONE,
                    BuckError::RateLimitExceeded => StatusCode::TOO_MANY_REQUESTS,
                    BuckError::FileSizeExceedsLimit(_, _) => StatusCode::PAYLOAD_TOO_LARGE,
                    BuckError::FileAlreadyUploaded(_) => StatusCode::CONFLICT,
                    BuckError::Forbidden(_) => StatusCode::FORBIDDEN,
                    BuckError::HashMismatch { .. }
                    | BuckError::ValidationError(_)
                    | BuckError::InvalidSessionStatus { .. }
                    | BuckError::FilesNotFullyUploaded { .. } => StatusCode::BAD_REQUEST,
                };
                // Use original anyhow_err to preserve stack trace
                return ApiError::with_status(status, anyhow_err);
            }

            // Handle other MegaError variants
            match mega_err {
                MegaError::NotFound(_) => return ApiError::not_found(anyhow_err),
                MegaError::Db(_) | MegaError::Redis(_) | MegaError::Io(_) => {
                    // Hide internal details in production, return generic 500
                    tracing::error!(
                        error_type = %match mega_err {
                            MegaError::Db(_) => "Db",
                            MegaError::Redis(_) => "Redis",
                            MegaError::Io(_) => "Io",
                            _ => "Other",
                        },
                        "Internal error occurred"
                    );
                    tracing::debug!("Internal error: {:?}", mega_err);
                    return ApiError::internal(anyhow::anyhow!("Internal server error"));
                }
                // For other MegaError variants, fall through to parse [code:xxx] format
                _ => {}
            }
        }

        // Fallback: parse [code:xxx] format to set proper HTTP status code
        // This handles legacy error format and non-MegaError types
        let err_str = anyhow_err.to_string();
        if let Some((code, _)) = parse_error_code(&err_str) {
            return match code {
                "400" => ApiError::bad_request(anyhow_err),
                "401" => ApiError::with_status(StatusCode::UNAUTHORIZED, anyhow_err),
                "403" => ApiError::with_status(StatusCode::FORBIDDEN, anyhow_err),
                "404" => ApiError::not_found(anyhow_err),
                "409" => ApiError::with_status(StatusCode::CONFLICT, anyhow_err),
                "413" => ApiError::with_status(StatusCode::PAYLOAD_TOO_LARGE, anyhow_err),
                "416" => ApiError::with_status(StatusCode::RANGE_NOT_SATISFIABLE, anyhow_err),
                "500" => ApiError::internal(anyhow_err),
                // 503 says "the server cannot decide right now, try again",
                // which is exactly the merge face's authorization-unavailable
                // state (UN-25). Without this arm it fell through to 500 —
                // indistinguishable from a bug, and not retryable by contract.
                "503" => ApiError::with_status(StatusCode::SERVICE_UNAVAILABLE, anyhow_err),
                _ => ApiError::internal(anyhow_err),
            };
        }

        // Default: map to internal server error
        ApiError::internal(anyhow_err)
    }
}

// Map ceres-style coded errors ("[code:400|404|409] message"; 409 since
// plan-20260923 FU-19 for IMPORT_REPO_REMOVED) into ApiError with proper status.
pub(crate) fn map_ceres_error<D: std::fmt::Display>(err: D, ctx: &str) -> ApiError {
    let s = err.to_string();

    // Reuse the shared parse_error_code helper
    if let Some((code, msg)) = parse_error_code(&s) {
        let error_msg = anyhow::anyhow!(msg.to_string());
        return match code {
            "400" => ApiError::bad_request(error_msg),
            "404" => ApiError::not_found(error_msg),
            "409" => ApiError::with_status(StatusCode::CONFLICT, error_msg),
            _ => ApiError::internal(error_msg),
        };
    }

    ApiError::internal(anyhow::anyhow!(format!("{}: {}", ctx, s)))
}

#[cfg(test)]
mod tests {
    use axum::{
        Router,
        body::Body,
        http::{Request, StatusCode},
        response::IntoResponse,
        routing::get,
    };
    use sea_orm::DbErr;
    use tower::ServiceExt;

    use super::ApiError;
    use crate::common::errors::{ImportRepoError, MegaError};

    #[test]
    fn api_error_status_matches_response() {
        let cases = [
            (
                ApiError::with_status(StatusCode::UNAUTHORIZED, anyhow::anyhow!("x")),
                StatusCode::UNAUTHORIZED,
            ),
            (
                ApiError::forbidden(anyhow::anyhow!("x")),
                StatusCode::FORBIDDEN,
            ),
            (
                ApiError::bad_request(anyhow::anyhow!("x")),
                StatusCode::BAD_REQUEST,
            ),
            (
                ApiError::not_found(anyhow::anyhow!("x")),
                StatusCode::NOT_FOUND,
            ),
            (
                ApiError::internal(anyhow::anyhow!("x")),
                StatusCode::INTERNAL_SERVER_ERROR,
            ),
            (
                ApiError::new(anyhow::anyhow!("x")),
                StatusCode::INTERNAL_SERVER_ERROR,
            ),
            (
                ApiError::from(ImportRepoError::HasChildren {
                    path: "/third-party/a".to_owned(),
                }),
                StatusCode::CONFLICT,
            ),
            (
                ApiError::from(ImportRepoError::CleanupNotFound {
                    path: "/third-party/a".to_owned(),
                    cleanup_id: "12".to_owned(),
                }),
                StatusCode::NOT_FOUND,
            ),
            (
                ApiError::from(MegaError::Db(DbErr::Custom("x".to_owned()))),
                StatusCode::INTERNAL_SERVER_ERROR,
            ),
            (
                ApiError::from(anyhow::anyhow!("[code:409] x")),
                StatusCode::CONFLICT,
            ),
        ];
        for (error, expected) in cases {
            let status = error.status();
            assert_eq!(status, expected, "{error:?}");
            assert_eq!(error.into_response().status(), status);
        }
    }

    async fn call(router: Router) -> StatusCode {
        router
            .oneshot(
                Request::builder()
                    .uri("/probe")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .expect("router responds")
            .status()
    }

    fn router_returning(code: &'static str) -> Router {
        Router::new().route(
            "/probe",
            get(move || async move {
                Err::<&'static str, ApiError>(ApiError::from(MegaError::Other(format!(
                    "[code:{code}] authorization is unavailable"
                ))))
            }),
        )
    }

    #[tokio::test]
    async fn coded_503_reaches_the_client_as_503() {
        assert_eq!(
            call(router_returning("503")).await,
            StatusCode::SERVICE_UNAVAILABLE,
            "an authorization-unavailable state must be retryable by contract"
        );
    }

    #[tokio::test]
    async fn service_unavailable_is_distinguishable_from_an_internal_error() {
        assert_eq!(
            call(router_returning("500")).await,
            StatusCode::INTERNAL_SERVER_ERROR
        );
        assert_ne!(
            call(router_returning("503")).await,
            StatusCode::INTERNAL_SERVER_ERROR,
            "503 must not collapse back into 500 — a caller cannot retry a bug"
        );
    }

    #[tokio::test]
    async fn unknown_code_falls_back_to_500() {
        assert_eq!(
            call(router_returning("599")).await,
            StatusCode::INTERNAL_SERVER_ERROR
        );
    }

    #[tokio::test]
    async fn existing_status_mappings_are_unchanged() {
        for (code, expected) in [
            ("400", StatusCode::BAD_REQUEST),
            ("401", StatusCode::UNAUTHORIZED),
            ("403", StatusCode::FORBIDDEN),
            ("404", StatusCode::NOT_FOUND),
            ("409", StatusCode::CONFLICT),
        ] {
            assert_eq!(call(router_returning(code)).await, expected, "code {code}");
        }
    }

    async fn traces_body(err: crate::common::errors::TracesError) -> (StatusCode, String) {
        let response = ApiError::from(MegaError::from(err)).into_response();
        let status = response.status();
        let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("body");
        let json: serde_json::Value = serde_json::from_slice(&bytes).expect("json");
        let message = json["err_message"].as_str().unwrap_or("").to_owned();
        (status, message)
    }

    #[tokio::test]
    async fn traces_error_api_mapping_query_timeout_is_503() {
        let (status, message) = traces_body(crate::common::errors::TracesError::QueryTimeout).await;
        assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(message, "query_timeout");
        assert_ne!(message, "Internal server error");
    }

    #[tokio::test]
    async fn traces_error_api_mapping_unsupported_schema_is_409() {
        let (status, message) =
            traces_body(crate::common::errors::TracesError::UnsupportedSchema).await;
        assert_eq!(status, StatusCode::CONFLICT);
        assert_eq!(message, "unsupported_schema");
    }

    #[tokio::test]
    async fn traces_error_api_mapping_table_and_payload() {
        let object_key = "traces/v1/stream/objects/deadbeef";
        let transcript = "secret transcript line";
        let cases = [
            crate::common::errors::TracesError::Unauthenticated,
            crate::common::errors::TracesError::UnknownScope,
            crate::common::errors::TracesError::InvalidParameter,
            crate::common::errors::TracesError::InvalidCursor,
            crate::common::errors::TracesError::InvalidCapture,
            crate::common::errors::TracesError::ObjectIntegrity,
            crate::common::errors::TracesError::ResponseBudget,
            crate::common::errors::TracesError::search_unavailable(object_key),
            crate::common::errors::TracesError::TraceHistoryInCode,
            crate::common::errors::TracesError::StorageStateConflict,
        ];
        for err in cases {
            let expected_status = err.http_status();
            let expected_message = err.public_message();
            let (status, message) = traces_body(err).await;
            assert_eq!(status, expected_status);
            assert_eq!(message, expected_message);
            assert!(!message.contains("deadbeef"), "{message}");
            assert!(!message.contains(transcript), "{message}");
            assert!(!message.contains(object_key), "{message}");
        }
    }

    #[tokio::test]
    async fn ci_merge_gate_error_maps_to_http_409_without_code_prefix() {
        let now = chrono::Utc::now().naive_utc();
        let cl = crate::callisto::mega_cl::Model {
            id: 1,
            link: "CLCI409A".to_owned(),
            title: "ci gate 409".to_owned(),
            merge_date: None,
            status: crate::callisto::sea_orm_active_enums::MergeStatusEnum::Open,
            path: "/project".to_owned(),
            from_hash: "a".repeat(40),
            to_hash: "b".repeat(40),
            created_at: now,
            updated_at: now,
            username: "tester".to_owned(),
            base_branch: "main".to_owned(),
            revision: 0,
            head_revision: 2,
        };
        let failed_ci = crate::callisto::check_result::Model {
            id: 1,
            path: "/project".to_owned(),
            cl_link: cl.link.clone(),
            commit_id: cl.to_hash.clone(),
            check_type_code: crate::callisto::sea_orm_active_enums::CheckTypeEnum::CiStatus,
            status: "FAILED".to_owned(),
            message: "Build failed".to_owned(),
            created_at: now,
            updated_at: now,
            head_revision: 2,
            ci_task_id: Some("task-1".to_owned()),
            ci_attempt_id: Some("att-1".to_owned()),
            ci_generation: 1,
            details_url: None,
        };

        let raw_reason =
            crate::jupiter::storage::cl_storage::ci_check_satisfies_cl(&cl, Some(&failed_ci))
                .expect_err("failed CI must reject merge");
        // Domain/queue message stored in push_queue.error_message must stay clean of transport markers.
        assert!(
            !raw_reason.contains("[code:"),
            "domain CI gate reason must not embed transport marker: {raw_reason}"
        );
        assert!(crate::jupiter::storage::cl_storage::is_ci_merge_gate_rejection(&raw_reason));

        // HTTP conversion boundary wraps the reason with [code:409] and ApiError strips it on output.
        let git_err = git_internal::errors::GitError::CustomError(
            crate::jupiter::storage::cl_storage::format_ci_merge_gate_http_error(&raw_reason),
        );
        let api_err = ApiError::from(git_err);
        assert_eq!(api_err.status(), StatusCode::CONFLICT);

        let resp = api_err.into_response();
        assert_eq!(resp.status(), StatusCode::CONFLICT);
        let body = axum::body::to_bytes(resp.into_body(), usize::MAX)
            .await
            .unwrap();
        let json: serde_json::Value = serde_json::from_slice(&body).unwrap();
        let err_message = json["err_message"].as_str().unwrap();
        assert!(
            !err_message.contains("[code:409]"),
            "response must strip [code:409] prefix: {err_message}"
        );
        assert!(
            err_message.contains("CI status check is FAILED (expected PASSED)"),
            "{err_message}"
        );
    }
}
