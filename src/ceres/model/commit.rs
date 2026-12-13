use serde::{Deserialize, Serialize};
use utoipa::ToSchema;

use crate::{ceres::model::change_list::DiffItemSchema, contract::api::common::CommonPage};

#[derive(Debug, Serialize, Deserialize, ToSchema, Clone, Default)]
#[serde(rename_all = "PascalCase")]
pub enum GpgStatus {
    Verified,
    Unverified,
    #[default]
    NoSignature,
}

#[derive(Debug, Serialize, Deserialize, ToSchema, Clone)]
pub struct LandedChangeList {
    pub link: String,
    pub title: String,
    pub author: String,
}

#[derive(Debug, Serialize, Deserialize, ToSchema, Clone)]
pub struct CommitSummary {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub change_list: Option<LandedChangeList>,
    pub sha: String,
    pub short_message: String,
    pub author: String,
    pub committer: String,
    pub date: String,
    pub parents: Vec<String>,
    /// GPG verification status for this commit.
    #[serde(default)]
    pub gpg_status: GpgStatus,
}

#[derive(Debug, Serialize, Deserialize, ToSchema, Clone, Default)]
pub struct CommitHistoryParams {
    /// path: dir or file path filter
    #[serde(default)]
    pub path: String,
    /// refs: branch/tag
    #[serde(default)]
    pub refs: String,
    /// author: author name filter
    #[serde(default)]
    pub author: Option<String>,
}

#[derive(Debug, Serialize, Deserialize, ToSchema, Clone)]
pub struct CommitFilesChangedPage {
    pub commit: CommitSummary,
    pub page: CommonPage<DiffItemSchema>,
}

#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct CommitBindingResponse {
    pub username: Option<String>,
}
