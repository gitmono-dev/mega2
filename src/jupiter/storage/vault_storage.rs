use std::ops::Deref;

use sea_orm::*;
use sea_orm_migration::prelude::OnConflict;

use crate::{
    callisto::{vault::*, vault_create_once},
    common::errors::MegaError,
    jupiter::storage::base_storage::{BaseStorage, StorageConnector},
};

/// Result of attempting to acquire a SQL create-once fence (`vault_create_once`,
/// `plan-20260920` / `OX-04`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CreateOnceFence {
    /// This caller inserted the fence row and owns the first-init write.
    Applied,
    /// Another caller already inserted the fence row; caller must read only.
    Conflict,
}

#[derive(Clone)]
pub struct VaultStorage {
    pub base: BaseStorage,
}

impl Deref for VaultStorage {
    type Target = BaseStorage;
    fn deref(&self) -> &Self::Target {
        &self.base
    }
}

const INITIALIZING: &str = "__vault_bootstrap_in_progress__";
const OWNER_PREFIX: &str = "__vault_bootstrap_owner__:";

#[derive(Debug, Eq, PartialEq)]
pub(crate) enum BootstrapState {
    Pristine,
    InProgress(uuid::Uuid),
    Existing,
}

fn invalid_bootstrap() -> MegaError {
    MegaError::Other("inconsistent vault bootstrap claims".into())
}

async fn bootstrap_state(db: &impl ConnectionTrait) -> Result<BootstrapState, MegaError> {
    let row = db
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT EXISTS (SELECT 1 FROM vault) AS data_present, count(*) AS claims,
            count(*) FILTER (WHERE logical_name = $1) AS initializing,
            min(logical_name) FILTER (WHERE starts_with(logical_name, $2)) AS owner
         FROM vault_create_once",
            [INITIALIZING.into(), OWNER_PREFIX.into()],
        ))
        .await?
        .ok_or_else(invalid_bootstrap)?;
    let count: i64 = row.try_get("", "claims")?;
    let initializing: i64 = row.try_get("", "initializing")?;
    let owner: Option<String> = row.try_get("", "owner")?;
    match (initializing, owner) {
        (0, None) if count == 0 && !row.try_get::<bool>("", "data_present")? => {
            Ok(BootstrapState::Pristine)
        }
        (0, None) => Ok(BootstrapState::Existing),
        (1, Some(name)) if count == 2 => {
            let id = name
                .strip_prefix(OWNER_PREFIX)
                .ok_or_else(invalid_bootstrap)?;
            let owner = uuid::Uuid::parse_str(id).map_err(|_| invalid_bootstrap())?;
            if owner.get_version_num() != 4
                || owner.get_variant() != uuid::Variant::RFC4122
                || owner.to_string() != id
            {
                return Err(invalid_bootstrap());
            }
            Ok(BootstrapState::InProgress(owner))
        }
        _ => Err(invalid_bootstrap()),
    }
}

impl VaultStorage {
    pub(crate) async fn bootstrap_state(&self) -> Result<BootstrapState, MegaError> {
        bootstrap_state(self.get_connection()).await
    }

    async fn checked_bootstrap(
        &self,
        expected: BootstrapState,
    ) -> Result<DatabaseTransaction, MegaError> {
        let txn = self.get_connection().begin().await?;
        txn.execute_unprepared("LOCK TABLE vault, vault_create_once IN SHARE ROW EXCLUSIVE MODE")
            .await?;
        if bootstrap_state(&txn).await? != expected {
            return Err(invalid_bootstrap());
        }
        Ok(txn)
    }

    pub(crate) async fn begin_bootstrap(&self, owner: uuid::Uuid) -> Result<(), MegaError> {
        let txn = self.checked_bootstrap(BootstrapState::Pristine).await?;
        txn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO vault_create_once(logical_name, created_at) VALUES ($1,NOW()), ($2,NOW())",
            [INITIALIZING.into(), format!("{OWNER_PREFIX}{owner}").into()],
        ))
        .await?;
        txn.commit().await?;
        Ok(())
    }

    pub(crate) async fn finish_bootstrap(
        &self,
        owner: uuid::Uuid,
        marker: Option<&str>,
    ) -> Result<(), MegaError> {
        let txn = self
            .checked_bootstrap(BootstrapState::InProgress(owner))
            .await?;
        if let Some(marker) = marker {
            txn.execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO vault_create_once(logical_name, created_at) VALUES ($1,NOW())",
                [marker.into()],
            ))
            .await?;
        }
        let removed = txn
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "DELETE FROM vault_create_once WHERE logical_name IN ($1, $2)",
                [INITIALIZING.into(), format!("{OWNER_PREFIX}{owner}").into()],
            ))
            .await?;
        if removed.rows_affected() != 2 {
            return Err(invalid_bootstrap());
        }
        txn.commit().await?;
        Ok(())
    }

    pub async fn list_keys(&self, prefix: impl AsRef<str>) -> Result<Vec<String>, MegaError> {
        Entity::find()
            .select_only()
            .column(Column::Key)
            .filter(Column::Key.like(format!("{}%", prefix.as_ref()).as_str()))
            .into_tuple::<String>()
            .all(self.get_connection())
            .await
            .map_err(|e| {
                MegaError::Other(format!(
                    "Failed to list vault with prefix: {}, {}",
                    prefix.as_ref(),
                    e
                ))
            })
    }

    pub async fn load(&self, key: impl AsRef<str>) -> Result<Option<Model>, MegaError> {
        let found = Entity::find()
            .filter(Column::Key.eq(key.as_ref()))
            .one(self.get_connection())
            .await?;
        Ok(found)
    }

    pub async fn save(&self, key: impl AsRef<str>, value: Vec<u8>) -> Result<(), MegaError> {
        let model = ActiveModel {
            id: NotSet,
            key: Set(key.as_ref().to_string()),
            value: Set(value),
        };

        match Entity::insert(model)
            .on_conflict(
                OnConflict::column(Column::Key)
                    .update_column(Column::Value)
                    .to_owned(),
            )
            .exec(self.get_connection())
            .await
        {
            Ok(_) => Ok(()),
            Err(e) => Err(MegaError::Other(format!(
                "Failed to save vault entry '{}': {}",
                key.as_ref(),
                e
            ))),
        }
    }

    pub async fn delete(&self, key: impl AsRef<str>) -> Result<(), MegaError> {
        let model = Entity::find()
            .filter(Column::Key.eq(key.as_ref()))
            .one(self.get_connection())
            .await?
            .ok_or_else(|| MegaError::Other(format!("Vault key '{}' not found", key.as_ref())))?;

        match model.delete(self.get_connection()).await {
            Ok(_) => Ok(()),
            Err(e) => Err(MegaError::Other(format!(
                "Failed to delete vault entry '{}': {}",
                key.as_ref(),
                e
            ))),
        }
    }

    pub async fn delete_all(&self) -> Result<(), MegaError> {
        Entity::delete_many()
            .exec(self.get_connection())
            .await
            .map_err(|e| MegaError::Other(format!("Failed to delete all vault entries: {}", e)))?;
        Ok(())
    }

    /// Atomically acquire the SQL create-once fence for `logical_name` using
    /// `INSERT … ON CONFLICT (logical_name) DO NOTHING` (`OX-04`).
    ///
    /// SQL errors propagate directly and are never disguised as `Conflict`.
    pub async fn claim_create_once(
        &self,
        logical_name: impl AsRef<str>,
    ) -> Result<CreateOnceFence, MegaError> {
        let name = logical_name.as_ref();
        let stmt = Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO vault_create_once (logical_name, created_at) \
             VALUES ($1, NOW()) \
             ON CONFLICT (logical_name) DO NOTHING",
            vec![Value::from(name)],
        );
        let result = self.get_connection().execute_raw(stmt).await?;
        if result.rows_affected() == 1 {
            Ok(CreateOnceFence::Applied)
        } else {
            Ok(CreateOnceFence::Conflict)
        }
    }

    /// Delete a single create-once fence row by `logical_name` (targeted repair
    /// primitive; `OX-32` / `OX-08` / `OX-07`).
    pub async fn delete_create_once(
        &self,
        logical_name: impl AsRef<str>,
    ) -> Result<u64, MegaError> {
        let res = vault_create_once::Entity::delete_by_id(logical_name.as_ref().to_string())
            .exec(self.get_connection())
            .await?;
        Ok(res.rows_affected)
    }

    /// Atomically clear both `vault` rows and `vault_create_once` fences in a
    /// single database transaction (`OX-13`).
    pub async fn reset_all_with_claims(&self) -> Result<(), MegaError> {
        self.reset_all_with_claims_if(None).await
    }

    /// Recovery must still own the only pair of claims when deletion begins.
    pub(crate) async fn reset_all_with_claims_if(
        &self,
        owner: Option<uuid::Uuid>,
    ) -> Result<(), MegaError> {
        let txn = match owner {
            Some(owner) => {
                self.checked_bootstrap(BootstrapState::InProgress(owner))
                    .await?
            }
            None => self.get_connection().begin().await?,
        };
        Entity::delete_many()
            .exec(&txn)
            .await
            .map_err(|e| MegaError::Other(format!("Failed to delete all vault entries: {}", e)))?;
        vault_create_once::Entity::delete_many()
            .exec(&txn)
            .await
            .map_err(|e| {
                MegaError::Other(format!(
                    "Failed to delete all vault_create_once fences: {}",
                    e
                ))
            })?;
        txn.commit().await?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use sea_orm::{ConnectionTrait, EntityTrait, QueryOrder};

    use super::*;
    use crate::{
        callisto::{vault, vault_create_once},
        jupiter::{
            migration::apply_migrations,
            tests::{test_blank_db_connection, test_db_connection},
        },
    };

    async fn migrated_vault_storage() -> (tempfile::TempDir, VaultStorage) {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, true).await.expect("apply migrations");
        (
            temp,
            VaultStorage {
                base: BaseStorage::new(Arc::new(db)),
            },
        )
    }

    async fn snapshot_tables(storage: &VaultStorage) -> (Vec<(String, Vec<u8>)>, Vec<String>) {
        let vault_rows = vault::Entity::find()
            .order_by_asc(vault::Column::Key)
            .all(storage.get_connection())
            .await
            .expect("list vault rows")
            .into_iter()
            .map(|r| (r.key, r.value))
            .collect();
        let claim_rows = vault_create_once::Entity::find()
            .order_by_asc(vault_create_once::Column::LogicalName)
            .all(storage.get_connection())
            .await
            .expect("list claim rows")
            .into_iter()
            .map(|r| r.logical_name)
            .collect();
        (vault_rows, claim_rows)
    }

    #[tokio::test]
    async fn interrupted_bootstrap_rechecks_claims_before_reset() {
        let (_temp, storage) = migrated_vault_storage().await;
        let owner = uuid::Uuid::new_v4();
        storage.begin_bootstrap(owner).await.unwrap();
        storage.save("unfinished", vec![1]).await.unwrap();
        let before = snapshot_tables(&storage).await;
        assert!(
            storage
                .reset_all_with_claims_if(Some(uuid::Uuid::new_v4()))
                .await
                .is_err()
        );
        assert_eq!(snapshot_tables(&storage).await, before);
        storage.claim_create_once("other").await.unwrap();
        let changed = snapshot_tables(&storage).await;
        assert!(storage.reset_all_with_claims_if(Some(owner)).await.is_err());
        assert_eq!(snapshot_tables(&storage).await, changed);
        storage.delete_create_once("other").await.unwrap();
        storage.reset_all_with_claims_if(Some(owner)).await.unwrap();
        assert_eq!(
            storage.bootstrap_state().await.unwrap(),
            BootstrapState::Pristine
        );
    }

    #[tokio::test]
    async fn claim_create_once_race() {
        let (_temp, storage) = migrated_vault_storage().await;

        let mut handles = Vec::new();
        for _ in 0..8 {
            let st = storage.clone();
            handles.push(tokio::spawn(async move {
                st.claim_create_once("server-signing/active")
                    .await
                    .expect("claim")
            }));
        }
        let mut applied = 0usize;
        let mut conflicts = 0usize;
        for h in handles {
            match h.await.expect("join") {
                CreateOnceFence::Applied => applied += 1,
                CreateOnceFence::Conflict => conflicts += 1,
            }
        }
        assert_eq!(applied, 1, "exactly one concurrent caller may win claim");
        assert_eq!(
            conflicts, 7,
            "all other concurrent callers must observe Conflict"
        );

        // Subsequent call on the same logical_name returns Conflict.
        assert_eq!(
            storage
                .claim_create_once("server-signing/active")
                .await
                .expect("repeat claim"),
            CreateOnceFence::Conflict
        );

        // Different logical_name still succeeds.
        assert_eq!(
            storage
                .claim_create_once("config/example/github_sync/ssh_key")
                .await
                .expect("distinct claim"),
            CreateOnceFence::Applied
        );

        // AC-6: generic VaultStorage::save remains blind last-writer-wins upsert.
        storage
            .save("generic/k", b"v1".to_vec())
            .await
            .expect("save v1");
        storage
            .save("generic/k", b"v2".to_vec())
            .await
            .expect("save v2");
        assert_eq!(
            storage
                .load("generic/k")
                .await
                .expect("load")
                .expect("row")
                .value,
            b"v2"
        );
    }

    #[tokio::test]
    async fn claim_create_once_sql_error_propagates() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let blank_db = test_blank_db_connection(temp.path()).await;
        let storage = VaultStorage {
            base: BaseStorage::new(Arc::new(blank_db)),
        };

        // Missing vault_create_once table must propagate Err, never masquerade as Conflict.
        let err = storage
            .claim_create_once("server-signing/active")
            .await
            .expect_err("SQL error must propagate");
        assert!(
            !err.to_string().is_empty(),
            "propagated SQL error must carry diagnostics"
        );
    }

    #[tokio::test]
    async fn reset_atomically_deletes_vault_and_claims() {
        let (_temp, storage) = migrated_vault_storage().await;
        storage
            .save("secret/a", b"bytes-a".to_vec())
            .await
            .expect("save a");
        assert_eq!(
            storage.claim_create_once("fence/a").await.expect("claim a"),
            CreateOnceFence::Applied
        );

        storage
            .reset_all_with_claims()
            .await
            .expect("reset_all_with_claims");

        let (vault_rows, claim_rows) = snapshot_tables(&storage).await;
        assert!(
            vault_rows.is_empty(),
            "vault table must be empty after reset"
        );
        assert!(
            claim_rows.is_empty(),
            "vault_create_once table must be empty after reset"
        );

        // Same logical_name can be claimed again after reset.
        assert_eq!(
            storage
                .claim_create_once("fence/a")
                .await
                .expect("re-claim after reset"),
            CreateOnceFence::Applied
        );
    }

    #[tokio::test]
    async fn reset_delete_failure_rolls_back_both_tables() {
        let (_temp, storage) = migrated_vault_storage().await;
        storage
            .save("secret/one", b"val-1".to_vec())
            .await
            .expect("save one");
        storage
            .save("secret/two", b"val-2".to_vec())
            .await
            .expect("save two");
        assert_eq!(
            storage
                .claim_create_once("fence/one")
                .await
                .expect("claim one"),
            CreateOnceFence::Applied
        );
        assert_eq!(
            storage
                .claim_create_once("fence/two")
                .await
                .expect("claim two"),
            CreateOnceFence::Applied
        );

        let before = snapshot_tables(&storage).await;

        storage
            .get_connection()
            .execute_unprepared(
                "CREATE OR REPLACE FUNCTION ox236_fail_delete() RETURNS trigger AS $$ \
                 BEGIN RAISE EXCEPTION 'injected delete failure'; END; \
                 $$ LANGUAGE plpgsql",
            )
            .await
            .expect("create fault trigger fn");

        // AC-1 & AC-2: vault rows delete failure rolls back both tables.
        storage
            .get_connection()
            .execute_unprepared(
                "CREATE TRIGGER ox236_vault_fail BEFORE DELETE ON vault \
                 FOR EACH STATEMENT EXECUTE FUNCTION ox236_fail_delete()",
            )
            .await
            .expect("install vault delete fault");
        assert!(
            storage.reset_all_with_claims().await.is_err(),
            "AC-1: vault delete fault must fail reset"
        );
        assert_eq!(
            snapshot_tables(&storage).await,
            before,
            "AC-2: vault delete failure must leave both tables unchanged"
        );
        storage
            .get_connection()
            .execute_unprepared("DROP TRIGGER ox236_vault_fail ON vault")
            .await
            .expect("drop vault delete fault");

        // AC-3 & AC-4: claim fences delete failure rolls back both tables (including vault DELETE!).
        storage
            .get_connection()
            .execute_unprepared(
                "CREATE TRIGGER ox236_claims_fail BEFORE DELETE ON vault_create_once \
                 FOR EACH STATEMENT EXECUTE FUNCTION ox236_fail_delete()",
            )
            .await
            .expect("install claims delete fault");
        assert!(
            storage.reset_all_with_claims().await.is_err(),
            "AC-3: claim fences delete fault must fail reset"
        );
        assert_eq!(
            snapshot_tables(&storage).await,
            before,
            "AC-4: claim fences delete failure must roll back vault delete too"
        );
        storage
            .get_connection()
            .execute_unprepared("DROP TRIGGER ox236_claims_fail ON vault_create_once")
            .await
            .expect("drop claims delete fault");
    }
}
