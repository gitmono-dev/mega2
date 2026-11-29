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
    crate::api::router::github_sync::GithubSyncStatusResponseDto
)))]
pub struct ApiDoc;
