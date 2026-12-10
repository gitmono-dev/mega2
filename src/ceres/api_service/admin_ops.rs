//! Global admin permission operations.
//!
//! This module provides admin permission checking for the monorepo system.
//! All admin permissions are defined in a single `.mega_cedar.json` file
//! located in the root directory (`/`).
//!
//! # Design
//! - A single global admin list applies to the entire monorepo
//! - The admin configuration file is stored at `/.mega_cedar.json`
//! - Live Cedar snapshots answer admin queries when enforcement is enabled

use crate::{
    ceres::api_service::mono_api_service::MonoApiService,
    common::errors::MegaError,
    contract::policy::{
        builder::{EntitySnapshot, build_from_json},
        enforcement::Enforcement,
    },
    jupiter::{redis::AsyncCommands, utils::converter::tree_from_mega_model_with_kind},
};

/// Legacy cache TTL retained for compatibility with existing cache clients.
pub const ADMIN_CACHE_TTL: u64 = 600;

/// The Cedar entity file name in root directory.
pub const ADMIN_FILE: &str = ".mega_cedar.json";

/// Redis cache key suffix for admin list.
const ADMIN_CACHE_KEY_SUFFIX: &str = "admin:list";

impl MonoApiService {
    /// Check if a user is an admin.
    pub async fn check_is_admin(&self, username: &str) -> Result<bool, MegaError> {
        let admins = self.get_effective_admins().await?;
        Ok(admins.contains(&username.to_string()))
    }

    /// Retrieve all admin usernames.
    pub async fn get_all_admins(&self) -> Result<Vec<String>, MegaError> {
        self.get_effective_admins().await
    }

    async fn get_effective_admins(&self) -> Result<Vec<String>, MegaError> {
        let mode = Enforcement::parse(&self.storage.config().cedar.enforcement)
            .ok_or_else(|| MegaError::Other("invalid cedar.enforcement".to_owned()))?;
        if mode.builds() {
            let shared = self.storage.entity_store();
            if shared.is_dirty() {
                return Err(MegaError::Other("authorization store is dirty".to_owned()));
            }
            let snapshot = shared
                .snapshot()
                .ok_or_else(|| MegaError::Other("authorization snapshot unavailable".to_owned()))?;
            return Ok(snapshot.effective_root_admins());
        }
        Ok(self.load_admin_snapshot().await?.effective_root_admins())
    }

    /// Invalidate the admin list cache.
    /// This should be called when the `.mega_cedar.json` file is modified.
    pub async fn invalidate_admin_cache(&self) {
        let mut conn = self.git_object_cache.connection.clone();
        let key = format!(
            "{}:{}",
            self.git_object_cache.prefix, ADMIN_CACHE_KEY_SUFFIX
        );
        if let Err(e) = conn.del::<_, ()>(&key).await {
            tracing::warn!("Failed to invalidate admin cache: {}", e);
        }
    }

    /// Load the current root ACL directly when Cedar is off.
    async fn load_admin_snapshot(&self) -> Result<EntitySnapshot, MegaError> {
        let mono_storage = self.storage.mono_storage();

        let root_ref = mono_storage
            .get_main_ref("/")
            .await?
            .ok_or_else(|| MegaError::Other("Root ref not found".into()))?;

        let root_tree = tree_from_mega_model_with_kind(
            mono_storage
                .get_tree_by_hash(&root_ref.ref_tree_hash)
                .await?
                .ok_or_else(|| MegaError::Other("Root tree not found".into()))?,
            self.storage.config().monorepo.object_hash_kind()?,
        )?;

        let blob_item = root_tree
            .tree_items
            .iter()
            .find(|item| item.name == ADMIN_FILE)
            .ok_or_else(|| {
                MegaError::Other(format!("{} not found in root directory", ADMIN_FILE))
            })?;

        let blob_hash = blob_item.id.to_string();
        let content_bytes = match self
            .storage
            .git_service
            .get_object_as_bytes(&blob_hash)
            .await
        {
            Ok(bytes) => bytes,
            Err(e) => {
                // Best-effort classification/logging for ObjStorageNotFound cases.
                let e = self
                    .storage
                    .classify_blob_objstorage_not_found(&blob_hash, e)
                    .await;
                return Err(e);
            }
        };

        let content = String::from_utf8(content_bytes)
            .map_err(|e| MegaError::Other(format!("UTF-8 decode failed: {}", e)))?;

        build_from_json(&content).map_err(|e| MegaError::Other(format!("ACL build failed: {e}")))
    }
}

#[cfg(test)]
mod tests {
    use std::{str::FromStr, sync::Arc};

    use git_internal::{
        hash::ObjectHash,
        internal::object::tree::{Tree, TreeItem, TreeItemMode},
    };

    use super::*;
    use crate::{
        callisto::mega_refs, ceres::api_service::cache::GitObjectCache,
        common::utils::MEGA_BRANCH_NAME, contract::policy::entitystore::generate_entity,
        jupiter::storage::Storage,
    };

    fn service(storage: &Storage) -> MonoApiService {
        MonoApiService {
            storage: storage.clone(),
            git_object_cache: Arc::new(GitObjectCache {
                // Lazy, and pointed at a port nothing listens on: the cache is
                // an optimization, so the read path must work without it. That
                // is also what keeps this case about the ACL rather than Redis.
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open("redis://127.0.0.1:1").expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: "un04-admin-ops-test".to_string(),
            }),
        }
    }

    /// Put a `/.mega_cedar.json` listing `admins` on main, the way the server
    /// seeds it.
    async fn seed_acl(storage: &Storage, admins: &[&str]) {
        let json = generate_entity(
            &admins.iter().map(|a| a.to_string()).collect::<Vec<_>>(),
            "/",
        )
        .expect("real init product");
        let blob_id = storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(json))
            .await
            .expect("save ACL blob");

        let tree = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            ObjectHash::from_str(&blob_id).expect("blob hash"),
            ADMIN_FILE.to_string(),
        )])
        .expect("build root tree");
        let commit_id = "1111111111111111111111111111111111111111";
        storage
            .mono_storage()
            .save_mega_trees(
                vec![tree.clone()],
                ObjectHash::from_str(commit_id).unwrap(),
                None,
            )
            .await
            .expect("save root tree");
        storage
            .mono_storage()
            .save_refs(
                mega_refs::Model {
                    id: 1,
                    path: "/".to_string(),
                    ref_name: MEGA_BRANCH_NAME.to_string(),
                    ref_commit_hash: commit_id.to_string(),
                    ref_tree_hash: tree.id.to_string(),
                    created_at: chrono::Utc::now().naive_utc(),
                    updated_at: chrono::Utc::now().naive_utc(),
                    is_cl: false,
                },
                None,
            )
            .await
            .expect("save main ref");
    }

    /// UN-04 regression: the admin read path answers from the ACL on main.
    #[tokio::test]
    async fn admin_read_path_answers_from_the_acl_on_main() {
        let temp = tempfile::tempdir().expect("temp dir");
        let storage = crate::jupiter::tests::test_storage(temp.path()).await;
        seed_acl(&storage, &["un04-ops-admin"]).await;

        let service = service(&storage);
        assert!(
            service
                .check_is_admin("un04-ops-admin")
                .await
                .expect("admin check"),
            "a user listed in the ACL is an admin"
        );
        assert!(
            !service
                .check_is_admin("un04-ops-outsider")
                .await
                .expect("admin check"),
            "a user absent from the ACL is not"
        );
        assert_eq!(
            service.get_all_admins().await.expect("admin list"),
            vec!["un04-ops-admin".to_string()]
        );
    }

    /// The names that were hardcoded in the policy file get no privilege from
    /// this path either — it reads the ACL and nothing else.
    #[tokio::test]
    async fn the_formerly_hardcoded_names_are_not_admins_here() {
        let temp = tempfile::tempdir().expect("temp dir");
        let storage = crate::jupiter::tests::test_storage(temp.path()).await;
        seed_acl(&storage, &["un04-ops-admin"]).await;

        let service = service(&storage);
        for name in ["genedna", "benjamin-747"] {
            assert!(
                !service.check_is_admin(name).await.expect("admin check"),
                "{name} must not be an admin unless the ACL says so"
            );
        }
    }
    #[tokio::test]
    async fn live_admin_reads_use_custom_transitive_root_group_and_reject_dirty_store() {
        use crate::api::api_common::group_permission::test_support::{
            admin_cedar_state, custom_root_admin_acl_json,
        };
        let acl = custom_root_admin_acl_json();
        let (_temp, mut state) = admin_cedar_state("enforce", None, Some(&acl)).await;
        state
            .storage
            .set_entity_store_for_test(state.entity_store.clone());
        let service = MonoApiService::from(&state);
        assert_eq!(
            service.get_all_admins().await.unwrap(),
            ["root-admin", "trans-admin"]
        );
        assert!(service.check_is_admin("trans-admin").await.unwrap());
        assert!(!service.check_is_admin("legacy-admin").await.unwrap());
        state.entity_store.mark_dirty();
        assert!(service.get_all_admins().await.is_err());
    }
}
