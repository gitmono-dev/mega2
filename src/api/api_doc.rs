use utoipa::OpenApi;

/// Swagger / OpenAPI tag constants for Mono HTTP APIs.
///
/// Keeping them in a dedicated module avoids mixing documentation concerns
/// with runtime server wiring.
pub const SYSTEM_COMMON: &str = "System Common";
pub const CODE_PREVIEW: &str = "Code Preview";
pub const TAG_MANAGE: &str = "Tag Management";
pub const CL_TAG: &str = "Change List";
pub const GPG_TAG: &str = "Gpg Key";
pub const CONV_TAG: &str = "Conversation and Comment";
pub const USER_TAG: &str = "User Management";
pub const REPO_TAG: &str = "Repo creation and synchronisation";
pub const MERGE_QUEUE_TAG: &str = "Merge Queue Management";
pub const PUSH_QUEUE_TAG: &str = "MonoWriteQueue Control";
pub const BUCK_TAG: &str = "Buck Upload API";
pub const LFS_TAG: &str = "Git LFS";
/// OpenAPI tag for OCI Distribution API (`/v2/...`).
pub const OCI_TAG: &str = "OCI Distribution";
pub const GROUP_PERMISSION_TAG: &str = "Group Permission Management";

/// Shared OpenAPI tag for automation / integration–related APIs.
pub const AUTOMATION_TAG: &str = "Automation & Integrations";
pub const BUILD_TRIGGER_TAG: &str = AUTOMATION_TAG;
pub const WEBHOOK_TAG: &str = AUTOMATION_TAG;
pub const BOT_TAG: &str = AUTOMATION_TAG;

/// OpenAPI tag for repo-scoped artifact HTTP APIs (`/api/v1/repos/.../artifacts/...`).
pub const ARTIFACTS_TAG: &str = "Repo Artifacts";

/// OpenAPI tag for outbound GitHub sync operator APIs (`/api/v1/github-sync/...`, `OX-76`).
pub const GITHUB_SYNC_TAG: &str = "GitHub Sync Operator";

#[derive(OpenApi)]
#[openapi(components(schemas(
    crate::common::errors::GithubSyncOperatorErrorDto,
    crate::api::router::github_sync::GithubSyncBindingState,
    crate::api::router::github_sync::GithubSyncStatusCoreDto,
    crate::api::router::github_sync::GithubSyncCursorStatusDto,
    crate::api::router::github_sync::GithubSyncStatusResponseDto,
    crate::api::router::github_sync::GithubSyncAbortResponseDto,
    crate::api::router::github_sync::OperatorExpectedTipsRequest,
    crate::api::router::github_sync::GithubSyncCursorResetResponseDto,
    crate::api::router::github_sync::GithubSyncForceResponseDto
)))]
pub struct ApiDoc;

#[cfg(test)]
mod tests {
    use utoipa::OpenApi;
    use utoipa_axum::router::OpenApiRouter;

    use super::ApiDoc;

    /// `OX-16` VER-3: OpenAPI documents `POST /api/v1/github-sync/bindings/{id}/abort`
    /// with 200, 401, 403, 404, and 409 response schemas.
    #[test]
    fn operator_abort_openapi_schema() {
        let doc = OpenApiRouter::with_openapi(ApiDoc::openapi())
            .nest("/api/v1", crate::api::router::github_sync::routers())
            .split_for_parts()
            .1;
        let json = serde_json::to_value(&doc).expect("serialize openapi");
        let post_op = &json["paths"]["/api/v1/github-sync/bindings/{id}/abort"]["post"];
        assert!(
            post_op.is_object(),
            "POST /api/v1/github-sync/bindings/{{id}}/abort must be documented in OpenAPI: {json}"
        );
        for status in ["200", "401", "403", "404", "409"] {
            assert!(
                post_op["responses"][status].is_object(),
                "missing HTTP {status} response on operator abort OpenAPI schema: {post_op}"
            );
        }
        let abort_schema = &json["components"]["schemas"]["GithubSyncAbortResponseDto"];
        assert!(
            abort_schema.is_object(),
            "GithubSyncAbortResponseDto must be in OpenAPI components"
        );
    }

    /// `OX-17` VER-3: OpenAPI documents `POST /api/v1/github-sync/bindings/{id}/cursor-reset`
    /// with request body (`OperatorExpectedTipsRequest`) and 200/401/403/404/409/500 schemas.
    #[test]
    fn operator_cursor_reset_openapi_schema() {
        let doc = OpenApiRouter::with_openapi(ApiDoc::openapi())
            .nest("/api/v1", crate::api::router::github_sync::routers())
            .split_for_parts()
            .1;
        let json = serde_json::to_value(&doc).expect("serialize openapi");
        let post_op = &json["paths"]["/api/v1/github-sync/bindings/{id}/cursor-reset"]["post"];
        assert!(
            post_op.is_object(),
            "POST /api/v1/github-sync/bindings/{{id}}/cursor-reset must be documented in OpenAPI: {json}"
        );
        assert!(
            post_op["requestBody"].is_object(),
            "cursor-reset OpenAPI must declare requestBody: {post_op}"
        );
        for status in ["200", "401", "403", "404", "409", "500"] {
            assert!(
                post_op["responses"][status].is_object(),
                "missing HTTP {status} response on operator cursor-reset OpenAPI schema: {post_op}"
            );
        }
        assert!(
            json["components"]["schemas"]["OperatorExpectedTipsRequest"].is_object(),
            "OperatorExpectedTipsRequest must be in OpenAPI components"
        );
        assert!(
            json["components"]["schemas"]["GithubSyncCursorResetResponseDto"].is_object(),
            "GithubSyncCursorResetResponseDto must be in OpenAPI components"
        );
    }
}
