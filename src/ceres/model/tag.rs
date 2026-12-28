use serde::{Deserialize, Serialize};
use utoipa::{IntoParams, ToSchema};

use crate::contract::api::common::CommonPage;

#[derive(PartialEq, Eq, Debug, Clone, Default, Serialize, Deserialize, ToSchema)]
pub struct TagInfo {
    pub name: String,
    pub tag_id: String,
    pub object_id: String,
    pub object_type: String,
    pub tagger: String,
    pub message: String,
    pub created_at: String,
}

/// Request to create a tag
#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct CreateTagRequest {
    /// Tag name
    pub name: String,
    /// Target commit SHA (optional, defaults to current HEAD)
    #[serde(alias = "target_commit")]
    pub target: Option<String>,
    /// Optional path context to indicate which repo or path this tag applies to
    pub path_context: Option<String>,
    /// Tagger name
    pub tagger_name: Option<String>,
    /// Tagger email
    pub tagger_email: Option<String>,
    /// Tag message (if provided creates annotated tag, otherwise creates lightweight tag)
    pub message: Option<String>,
}

/// Tag information response
#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct TagResponse {
    /// Tag name
    pub name: String,
    /// Tag ID (SHA-1)
    pub tag_id: String,
    /// Pointed object ID
    pub object_id: String,
    /// Object type (commit/tag)
    pub object_type: String,
    /// Creator information
    pub tagger: String,
    /// Tag message
    pub message: String,
    /// Creation time
    pub created_at: String,
}

/// Tag list response (paged)
pub type TagListResponse = CommonPage<TagResponse>;

/// Query for `GET /tags/list` (plan-20260918 ADR-FT-02): three required keys.
/// Missing/illegal keys fail in the axum 0.8 `Query` extractor (HTTP 400).
#[derive(Debug, Clone, Deserialize, IntoParams, ToSchema)]
pub struct TagListQuery {
    pub page: u64,
    pub per_page: u64,
    pub path: String,
}

/// Optional `path` selector for `GET|DELETE /tags/{name}` (ADR-FT-03).
/// Omitted or blank is `/`.
#[derive(Debug, Clone, Default, Deserialize, IntoParams, ToSchema)]
pub struct TagPathQuery {
    pub path: Option<String>,
}

pub fn normalize_tag_selector_path(path: Option<&str>) -> &str {
    match path.map(str::trim) {
        None | Some("") => "/",
        Some(p) => p,
    }
}

pub fn strip_tag_ref_prefix(name: &str) -> &str {
    name.strip_prefix("refs/tags/").unwrap_or(name)
}

/// Returns `true` when immutable release-tag policy applies (`release/*`,
/// `releases/*`, `release-*`, or semantic version tags `v<major>.<minor>...`).
/// Ordinary lightweight tags (e.g. `tmp-tag`, `dev`, `wip-1`) return `false`.
pub fn is_immutable_release_tag(name: &str) -> bool {
    let bare = strip_tag_ref_prefix(name);
    if bare.starts_with("release/") || bare.starts_with("releases/") || bare.starts_with("release-")
    {
        return true;
    }
    if let Some(rest) = bare.strip_prefix('v') {
        let mut parts = rest.split('.');
        let Some(major) = parts.next() else {
            return false;
        };
        let Some(minor) = parts.next() else {
            return false;
        };
        return !major.is_empty()
            && major.bytes().all(|b| b.is_ascii_digit())
            && !minor.is_empty()
            && minor.as_bytes()[0].is_ascii_digit();
    }
    false
}

/// Dedicated publication namespace for immutable release tags so creating a tag
/// never spuriously advances the default served branch namespace (`/`, `/project`).
pub fn release_tag_namespace(repo_path: &str) -> String {
    let trimmed = repo_path.trim().trim_end_matches('/');
    if trimmed.is_empty() || trimmed == "/" {
        "/releases".to_owned()
    } else if trimmed.starts_with('/') {
        format!("/releases{trimmed}")
    } else {
        format!("/releases/{trimmed}")
    }
}

pub fn release_tag_operation_id(repo_path: &str, tag_name: &str, target_oid: &str) -> String {
    let trimmed = repo_path.trim().trim_end_matches('/');
    let canonical = if trimmed.is_empty() { "/" } else { trimmed };
    let bare = strip_tag_ref_prefix(tag_name);
    format!("mst2:release-tag:{canonical}:{bare}:{target_oid}")
}

/// Delete tag response
#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct DeleteTagResponse {
    /// Deleted tag name
    pub deleted_tag: String,
    /// Operation message
    pub message: String,
}
