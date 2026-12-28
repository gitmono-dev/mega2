//! One-time replacement of initial root administrator placeholders.
use std::sync::Arc;

use git_internal::{
    hash::ObjectHash,
    internal::object::{blob::Blob, commit::Commit},
};
use sea_orm::TransactionTrait;
use serde::Serialize;
use thiserror::Error;
use utoipa::ToSchema;

use crate::{
    ceres::api_service::mono_api_service::{MonoApiService, MonoServiceLogic},
    common::errors::MegaError,
    contract::policy::{
        builder::{build_from_json, validate_cedar_acl_candidate},
        notify::{authz_barrier_enabled, authz_blob_id, replay_authz_outbox_best_effort},
    },
    jupiter::{
        storage::{base_storage::StorageConnector, push_queue_storage::PushQueueStorage},
        utils::converter::tree_from_mega_model_with_kind,
    },
};

#[derive(Debug, Error)]
pub enum BootstrapError {
    #[error("invalid Feishu username")]
    InvalidUsername,
    #[error("root administrator bootstrap is already sealed")]
    AlreadyBootstrapped,
    #[error("publication bypass blocked: {0}")]
    PublicationBypassBlocked(String),
    #[error("bootstrap failed: {0}")]
    Failed(String),
}

impl From<MegaError> for BootstrapError {
    fn from(error: MegaError) -> Self {
        Self::Failed(error.to_string())
    }
}

#[derive(Debug, Serialize, ToSchema)]
pub struct BootstrapResponse {
    pub bootstrapped: bool,
    pub username: String,
    pub removed_placeholders: Vec<String>,
}

fn inherits_admin_group(
    start: &str,
    root: &str,
    groups: &serde_json::Map<String, serde_json::Value>,
) -> bool {
    let mut pending = vec![start.to_owned()];
    let mut visited = std::collections::HashSet::new();
    while let Some(group) = pending.pop() {
        if group == root {
            return true;
        }
        if !visited.insert(group.clone()) {
            continue;
        }
        if let Some(parents) = groups
            .get(&group)
            .and_then(|v| v.get("parents"))
            .and_then(|v| v.as_array())
        {
            pending.extend(parents.iter().filter_map(|v| v.as_str().map(str::to_owned)));
        }
    }
    false
}

fn candidate_acl(
    source: &[u8],
    username: &str,
    placeholders: &[String],
) -> Result<(String, Vec<String>), BootstrapError> {
    if !username.starts_with("fs_")
        || username.len() <= 3
        || !username
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        return Err(BootstrapError::InvalidUsername);
    }
    let json = std::str::from_utf8(source).map_err(|e| BootstrapError::Failed(e.to_string()))?;
    let snapshot = build_from_json(json).map_err(|e| BootstrapError::Failed(e.to_string()))?;
    if snapshot.store().lookup_canonical_repo("/").is_none() {
        return Err(BootstrapError::Failed("root repository missing".into()));
    }
    let admins = snapshot.effective_root_admins();
    if admins
        .iter()
        .any(|name| name.starts_with("fs_") || !placeholders.contains(name))
    {
        return Err(BootstrapError::AlreadyBootstrapped);
    }
    let mut value: serde_json::Value =
        serde_json::from_str(json).map_err(|e| BootstrapError::Failed(e.to_string()))?;
    let group = value
        .get("repos")
        .and_then(|v| v.get("Repository::\"/\""))
        .and_then(|v| v.get("admins"))
        .and_then(|v| v.as_str())
        .unwrap_or("UserGroup::\"admin\"")
        .to_owned();
    if !value
        .get("user_groups")
        .and_then(|v| v.get(&group))
        .is_some_and(|v| v.is_object())
    {
        return Err(BootstrapError::Failed("root admin group missing".into()));
    }
    let groups = value
        .get("user_groups")
        .and_then(|v| v.as_object())
        .cloned()
        .ok_or_else(|| BootstrapError::Failed("user groups missing".into()))?;
    let users = value
        .get_mut("users")
        .and_then(|v| v.as_object_mut())
        .ok_or_else(|| BootstrapError::Failed("users missing".into()))?;
    for placeholder in &admins {
        let key = format!("User::\"{placeholder}\"");
        let parents = users
            .get_mut(&key)
            .and_then(|v| v.get_mut("parents"))
            .and_then(|v| v.as_array_mut())
            .ok_or_else(|| BootstrapError::Failed("invalid placeholder user".into()))?;
        parents.retain(|parent| {
            parent
                .as_str()
                .is_none_or(|parent| !inherits_admin_group(parent, &group, &groups))
        });
    }
    let key = format!("User::\"{username}\"");
    let user = users
        .entry(key.clone())
        .or_insert_with(|| serde_json::json!({"euid": key, "parents": []}));
    let parents = user
        .get_mut("parents")
        .and_then(|v| v.as_array_mut())
        .ok_or_else(|| BootstrapError::Failed("invalid user parents".into()))?;
    if !parents.iter().any(|parent| parent.as_str() == Some(&group)) {
        parents.push(group.into());
    }
    let json =
        serde_json::to_string_pretty(&value).map_err(|e| BootstrapError::Failed(e.to_string()))?;
    let updated = validate_cedar_acl_candidate(json.as_bytes())
        .map_err(|e| BootstrapError::Failed(e.to_string()))?;
    if !updated
        .is_root_admin(username)
        .map_err(|e| BootstrapError::Failed(e.to_string()))?
        || admins
            .iter()
            .any(|name| updated.is_root_admin(name).unwrap_or(true))
    {
        return Err(BootstrapError::AlreadyBootstrapped);
    }
    Ok((json, admins))
}

impl MonoApiService {
    pub async fn bootstrap_root_admin(
        &self,
        username: &str,
    ) -> Result<BootstrapResponse, BootstrapError> {
        self.bootstrap_root_admin_with_maintenance(username, None)
            .await
    }

    pub async fn bootstrap_root_admin_with_maintenance(
        &self,
        username: &str,
        maintenance_epoch: Option<u64>,
    ) -> Result<BootstrapResponse, BootstrapError> {
        let storage = &self.storage;
        let mono = storage.mono_storage();
        let publication_enabled = storage.config().mst2.publication_enabled;
        let maintenance_epoch = if publication_enabled {
            let epoch = maintenance_epoch.ok_or_else(|| BootstrapError::PublicationBypassBlocked(
                "MST2_ADMIN_BYPASS_BLOCKED: bootstrap_root_admin refused while mst2.publication_enabled is true without explicit maintenance epoch".into(),
            ))?;
            Some(
                i64::try_from(epoch)
                    .ok()
                    .filter(|epoch| *epoch > 0)
                    .ok_or_else(|| {
                        BootstrapError::PublicationBypassBlocked("invalid maintenance epoch".into())
                    })?,
            )
        } else {
            None
        };
        let txn = mono
            .get_connection()
            .begin()
            .await
            .map_err(MegaError::from)?;
        PushQueueStorage::acquire_mono_write_lock(&txn).await?;
        let root = mono
            .get_main_ref_in_txn("/", &txn)
            .await?
            .ok_or_else(|| BootstrapError::Failed("root ref missing".into()))?;
        let kind = storage.config().monorepo.object_hash_kind()?;
        let model = mono
            .get_tree_by_hash_in_txn(&root.ref_tree_hash, &txn)
            .await?
            .ok_or_else(|| BootstrapError::Failed("root tree missing".into()))?;
        let tree = tree_from_mega_model_with_kind(model, kind)?;
        let old_blob = authz_blob_id(&tree)
            .ok_or_else(|| BootstrapError::Failed("root ACL missing".into()))?;
        let source = storage.git_service.get_object_as_bytes(&old_blob).await?;
        let (json, removed_placeholders) =
            candidate_acl(&source, username, &storage.config().monorepo.admin)?;
        let blob = Blob::from_content_with_kind(kind, &json)
            .map_err(|e| BootstrapError::Failed(e.to_string()))?;
        let new_tree =
            MonoServiceLogic::update_tree_hash(Arc::new(tree), ".mega_cedar.json", blob.id)
                .map_err(|e| BootstrapError::Failed(e.to_string()))?;
        let parent = ObjectHash::from_hex_for_kind(kind, &root.ref_commit_hash)
            .map_err(|e| BootstrapError::Failed(e.to_string()))?;
        let commit = Commit::from_tree_id_with_kind(
            kind,
            new_tree.id,
            vec![parent],
            "Bootstrap root administrator",
        )
        .map_err(|e| BootstrapError::Failed(e.to_string()))?;
        let new_commit_id = commit.id.to_string();
        let new_tree_id = new_tree.id.to_string();
        let prepared_pub = if let Some(epoch_i64) = maintenance_epoch {
            let old_root = crate::jupiter::storage::native_publication_storage::NativeRoot {
                commit: root.ref_commit_hash.clone(),
                tree: root.ref_tree_hash.clone(),
            };
            let new_root = crate::jupiter::storage::native_publication_storage::NativeRoot {
                commit: new_commit_id.clone(),
                tree: new_tree_id,
            };
            let op_id = format!(
                "mst2:maintenance:bootstrap-admin:{username}:{}:{}",
                old_root.commit, new_commit_id
            );
            Some(
                mono.begin_maintenance_root_mutation_in_txn(
                    &txn,
                    &op_id,
                    &old_root,
                    &new_root,
                    storage.config().mst2.instance_uuid.as_deref(),
                    epoch_i64,
                )
                .await
                .map_err(|e| BootstrapError::PublicationBypassBlocked(e.to_string()))?,
            )
        } else {
            None
        };
        storage
            .mono_service
            .save_blobs_with_txn(&new_commit_id, vec![blob], Some(&txn))
            .await?;
        mono.attach_to_monorepo_parent_in_txn(
            &txn,
            root.id,
            &root.ref_commit_hash,
            &root.ref_tree_hash,
            commit,
            vec![new_tree],
        )
        .await?;
        if let Some(prepared) = prepared_pub {
            mono.finish_maintenance_root_mutation_in_txn(&txn, prepared)
                .await
                .map_err(|e| BootstrapError::PublicationBypassBlocked(e.to_string()))?;
        }
        PushQueueStorage::insert_authz_outbox(&txn, None, true).await?;
        txn.commit().await.map_err(MegaError::from)?;
        if authz_barrier_enabled(storage) {
            storage.entity_store().mark_dirty();
            replay_authz_outbox_best_effort(storage).await;
        }
        self.invalidate_admin_cache().await;
        Ok(BootstrapResponse {
            bootstrapped: true,
            username: username.to_owned(),
            removed_placeholders,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contract::policy::entitystore::generate_entity;

    #[test]
    fn bootstrap_seals_root_and_preserves_non_admin_memberships() {
        let source = generate_entity(&["mega2".to_owned()], "/").unwrap();
        let (next, removed) =
            candidate_acl(source.as_bytes(), "fs_abc123", &["mega2".into()]).unwrap();
        assert_eq!(removed, ["mega2"]);
        let snapshot = validate_cedar_acl_candidate(next.as_bytes()).unwrap();
        assert_eq!(snapshot.effective_root_admins(), ["fs_abc123"]);
        assert!(matches!(
            candidate_acl(next.as_bytes(), "fs_other", &["mega2".into()]),
            Err(BootstrapError::AlreadyBootstrapped)
        ));
        assert!(matches!(
            candidate_acl(source.as_bytes(), "__anonymous__", &["mega2".into()]),
            Err(BootstrapError::InvalidUsername)
        ));
        assert!(matches!(
            candidate_acl(source.as_bytes(), "fs_bad\"name", &["mega2".into()]),
            Err(BootstrapError::InvalidUsername)
        ));
        assert!(matches!(
            candidate_acl(source.as_bytes(), "fs_other", &[]),
            Err(BootstrapError::AlreadyBootstrapped)
        ));
    }
    #[test]
    fn bootstrap_removes_transitive_placeholder_admin_memberships() {
        let source =
            crate::api::api_common::group_permission::test_support::custom_root_admin_acl_json();
        let (next, removed) = candidate_acl(
            source.as_bytes(),
            "fs_new",
            &["root-admin".into(), "trans-admin".into()],
        )
        .unwrap();
        assert_eq!(removed, ["root-admin", "trans-admin"]);
        assert_eq!(
            validate_cedar_acl_candidate(next.as_bytes())
                .unwrap()
                .effective_root_admins(),
            ["fs_new"]
        );
    }

    #[tokio::test]
    async fn bootstrap_publishes_once_under_concurrent_attempts() {
        use crate::api::api_common::group_permission::test_support::admin_cedar_state;
        let (_temp, state) = admin_cedar_state("off", None, None).await;
        let service = MonoApiService::from(&state);
        let (first, second) = tokio::join!(
            service.bootstrap_root_admin("fs_one"),
            service.bootstrap_root_admin("fs_two")
        );
        assert_ne!(first.is_ok(), second.is_ok());
        let error = if let Err(error) = first {
            error
        } else {
            second.unwrap_err()
        };
        assert!(matches!(error, BootstrapError::AlreadyBootstrapped));
        let admins = service.get_all_admins().await.unwrap();
        assert_eq!(admins.len(), 1);
        assert!(admins[0] == "fs_one" || admins[0] == "fs_two");
    }
}
