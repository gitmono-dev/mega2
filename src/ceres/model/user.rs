use serde::{Deserialize, Serialize};
use utoipa::ToSchema;

use crate::callisto::{access_token, ssh_keys};

#[derive(Debug, Deserialize, ToSchema)]
pub struct AddSSHKey {
    pub title: String,
    pub ssh_key: String,
}

#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct ListSSHKey {
    pub id: i64,
    pub title: String,
    pub ssh_key: String,
    pub finger: String,
    pub created_at: i64,
}

impl From<ssh_keys::Model> for ListSSHKey {
    fn from(value: ssh_keys::Model) -> Self {
        Self {
            id: value.id,
            title: value.title,
            ssh_key: value.ssh_key,
            finger: value.finger,
            created_at: value.created_at.and_utc().timestamp(),
        }
    }
}

#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct ListToken {
    pub id: i64,
    pub token: String,
    pub created_at: i64,
    pub expires_at: Option<String>,
}

impl From<access_token::Model> for ListToken {
    fn from(value: access_token::Model) -> Self {
        let mut mask_token = value.token;
        mask_token = if mask_token.is_ascii() && mask_token.len() >= 32 {
            mask_token.replace_range(7..32, "-******-");
            mask_token
        } else {
            "******".to_owned()
        };
        Self {
            id: value.id,
            token: mask_token,
            created_at: value.created_at.and_utc().timestamp(),
            expires_at: value.expires_at.map(|time| time.and_utc().to_rfc3339()),
        }
    }
}

#[derive(Debug, Serialize, Deserialize)]
pub struct RepoPermissions {
    pub admin: Vec<String>,
    pub maintainer: Vec<String>,
    pub reader: Vec<String>,
}
