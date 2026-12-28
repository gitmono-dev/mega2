use std::{
    collections::{HashMap, HashSet},
    ops::Deref,
    sync::Arc,
};

use futures::{StreamExt, stream::FuturesUnordered};
use git_internal::{
    hash::{HashKind, ObjectHash, get_hash_kind},
    internal::{
        metadata::EntryMeta,
        object::{
            ObjectTrait,
            commit::Commit,
            tree::{Tree, TreeItemMode},
        },
    },
};
use sea_orm::{
    ActiveModelTrait,
    ActiveValue::Set,
    ColumnTrait, Condition, ConnectionTrait, DatabaseTransaction, DbErr, EntityTrait,
    IntoActiveModel, PaginatorTrait, QueryFilter, QueryOrder, QuerySelect, TransactionTrait,
    sea_query::{CaseStatement, Expr, ExprTrait, LikeExpr, OnConflict},
};

use crate::{
    callisto::{
        mega_blob, mega_cl, mega_commit, mega_ref_tombstones, mega_refs, mega_tag, mega_tree,
        mst2_verified_object,
    },
    common::{
        errors::MegaError,
        utils::{MEGA_BRANCH_NAME, escape_like, format_commit_msg},
    },
    contract::api::common::Pagination,
    jupiter::{
        storage::{
            base_storage::{BaseStorage, StorageConnector},
            commit_binding_storage::CommitBindingStorage,
            user_storage::UserStorage,
        },
        utils::converter::{FromMegaModel, IntoMegaModel, tree_from_mega_model_with_kind},
    },
};
#[derive(Clone)]
pub struct MonoStorage {
    pub base: BaseStorage,
}

/// Generation 2 hashes the raw file body without guessing a Git envelope.
pub const MST2_VERIFICATION_VERSION: i32 = 2;
const MST2_MAX_FILE_SIZE: i64 = 8_796_093_022_208;

impl Deref for MonoStorage {
    type Target = BaseStorage;
    fn deref(&self) -> &Self::Target {
        &self.base
    }
}

#[derive(Debug, Clone)]
pub struct RefUpdateData {
    pub path: String,
    pub ref_name: String,
    pub commit_id: String,
    pub tree_hash: String,
}

enum DescendantResolve {
    Unchanged,
    Changed(String),
    Delete,
}

/// Provenance proof that a descendant native `refs/heads/main` (`is_cl = false`)
/// was tombstoned and deleted inside [`MonoStorage::advance_descendant_refs_with`]'s
/// `DescendantResolve::Delete` branch (`OX-184`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DeletedDescendantProvenance {
    pub path: String,
    pub old_oid: String,
}

/// Typed report returned by [`MonoStorage::advance_descendant_refs_with`] inside
/// the same B3 transaction (`OX-184`).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct DescendantAdvanceReport {
    pub deleted: Vec<DeletedDescendantProvenance>,
}

/// How to construct descendant continuation commits (TP-16).
/// Review/CL merge keeps [`Self::Legacy`]; trunk push uses [`Self::Trunk`].
pub enum DescendantCommitStyle {
    Legacy,
    Trunk {
        plan: Box<crate::ceres::pack::trunk_provenance::TrunkProvenance>,
        sign: crate::ceres::pack::trunk_provenance::TrunkMegaSign,
    },
}

fn path_slash_depth(path: &str) -> usize {
    path.bytes().filter(|b| *b == b'/').count()
}

fn path_is_under(path: &str, prefix: &str) -> bool {
    if path == prefix {
        return true;
    }
    let prefix = prefix.trim_end_matches('/');
    path.starts_with(&format!("{prefix}/"))
}

fn descendant_relative<'a>(parent: &str, descendant: &'a str) -> Option<&'a str> {
    if parent == "/" {
        return descendant.strip_prefix('/').filter(|s| !s.is_empty());
    }
    let parent = parent.trim_end_matches('/');
    descendant
        .strip_prefix(parent)?
        .strip_prefix('/')
        .filter(|s| !s.is_empty())
}

impl MonoStorage {
    pub fn user_storage(&self) -> UserStorage {
        UserStorage {
            base: self.base.clone(),
        }
    }

    pub fn commit_binding_storage(&self) -> CommitBindingStorage {
        CommitBindingStorage {
            base: self.base.clone(),
        }
    }

    pub async fn save_refs(
        &self,
        model: mega_refs::Model,
        txn: Option<&DatabaseTransaction>,
    ) -> Result<(), MegaError> {
        model
            .into_active_model()
            .insert(&self.build_connection_with_txn(txn))
            .await?;
        Ok(())
    }

    /// Removes non-CL refs under the given path, but keeps the ref matching the path itself.
    pub async fn remove_none_cl_refs(&self, path: &str) -> Result<(), MegaError> {
        mega_refs::Entity::delete_many()
            .filter(mega_refs::Column::Path.starts_with(path))
            .filter(mega_refs::Column::Path.ne(path))
            .filter(mega_refs::Column::IsCl.eq(false))
            .exec(self.get_connection())
            .await?;
        Ok(())
    }

    /// Transactional descendant cleanup (1.10 deliverable 5).
    ///
    /// Unlike [`Self::remove_none_cl_refs`] this:
    /// - accepts `&DatabaseTransaction` (usable inside B3);
    /// - uses a component-boundary `LIKE '{path}/%'` prefix;
    /// - escapes LIKE metacharacters via [`crate::common::utils::escape_like`].
    pub async fn remove_none_cl_refs_in_txn(
        &self,
        path: &str,
        txn: &DatabaseTransaction,
    ) -> Result<(), MegaError> {
        let normalized = if path.is_empty() { "/" } else { path };
        let pattern = if normalized == "/" {
            "/%".to_owned()
        } else {
            format!("{}/%", escape_like(normalized.trim_end_matches('/')))
        };
        mega_refs::Entity::delete_many()
            .filter(mega_refs::Column::Path.like(pattern))
            .filter(mega_refs::Column::Path.ne(normalized.to_owned()))
            .filter(mega_refs::Column::IsCl.eq(false))
            .exec(txn)
            .await?;
        Ok(())
    }

    pub async fn remove_ref(&self, refs: mega_refs::Model) -> Result<(), MegaError> {
        mega_refs::Entity::delete_by_id(refs.id)
            .exec(self.get_connection())
            .await?;
        Ok(())
    }

    /// Deletes the mega ref only if it still points at `expected_commit`.
    /// Returns whether a row was removed.
    pub async fn remove_ref_if_unchanged<C: ConnectionTrait>(
        &self,
        ref_name: &str,
        expected_commit: &str,
        conn: &C,
    ) -> Result<bool, MegaError> {
        let result = mega_refs::Entity::delete_many()
            .filter(mega_refs::Column::RefName.eq(ref_name))
            .filter(mega_refs::Column::RefCommitHash.eq(expected_commit))
            .exec(conn)
            .await?;
        Ok(result.rows_affected > 0)
    }

    pub async fn get_refs_for_paths_and_cls(
        &self,
        paths: &[&str],
        cls: Option<&[&str]>,
    ) -> Result<Vec<mega_refs::Model>, MegaError> {
        let mut query = mega_refs::Entity::find()
            .filter(mega_refs::Column::Path.is_in(paths.iter().copied()))
            .order_by_asc(mega_refs::Column::RefName);

        if let Some(cls_values) = cls {
            query = query.filter(mega_refs::Column::RefName.is_in(cls_values.iter().copied()));
        } else {
            query = query.filter(mega_refs::Column::RefName.eq(MEGA_BRANCH_NAME));
        }

        let result = query.all(self.get_connection()).await?;
        Ok(result)
    }

    pub async fn get_refs_for_paths_and_cls_in_txn(
        &self,
        paths: &[&str],
        cls: Option<&[&str]>,
        txn: &DatabaseTransaction,
    ) -> Result<Vec<mega_refs::Model>, MegaError> {
        let mut query = mega_refs::Entity::find()
            .filter(mega_refs::Column::Path.is_in(paths.iter().copied()))
            .order_by_asc(mega_refs::Column::RefName);

        if let Some(cls_values) = cls {
            query = query.filter(mega_refs::Column::RefName.is_in(cls_values.iter().copied()));
        } else {
            query = query.filter(mega_refs::Column::RefName.eq(MEGA_BRANCH_NAME));
        }

        let result = query.all(txn).await?;
        Ok(result)
    }

    pub async fn get_all_refs(
        &self,
        path: &str,
        filter_cl: bool,
    ) -> Result<Vec<mega_refs::Model>, MegaError> {
        self.get_all_refs_on(self.get_connection(), path, filter_cl)
            .await
    }

    pub async fn get_all_refs_in_txn(
        &self,
        path: &str,
        filter_cl: bool,
        txn: &DatabaseTransaction,
    ) -> Result<Vec<mega_refs::Model>, MegaError> {
        self.get_all_refs_on(txn, path, filter_cl).await
    }

    async fn get_all_refs_on<C: ConnectionTrait>(
        &self,
        conn: &C,
        path: &str,
        filter_cl: bool,
    ) -> Result<Vec<mega_refs::Model>, MegaError> {
        let mut query = mega_refs::Entity::find()
            .filter(mega_refs::Column::Path.eq(path))
            .order_by_asc(mega_refs::Column::RefName);

        if filter_cl {
            query = query.filter(mega_refs::Column::IsCl.eq(false));
        }
        let result = query.all(conn).await?;

        Ok(result)
    }

    pub async fn get_main_ref(&self, path: &str) -> Result<Option<mega_refs::Model>, MegaError> {
        let result = mega_refs::Entity::find()
            .filter(mega_refs::Column::Path.eq(path))
            .filter(mega_refs::Column::RefName.eq(MEGA_BRANCH_NAME.to_owned()))
            .one(self.get_connection())
            .await?;
        Ok(result)
    }

    pub(crate) async fn get_native_main_ref_in_txn(
        &self,
        path: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Option<mega_refs::Model>, MegaError> {
        let rows = mega_refs::Entity::find()
            .filter(mega_refs::Column::Path.eq(path))
            .filter(mega_refs::Column::RefName.eq(MEGA_BRANCH_NAME))
            .filter(mega_refs::Column::IsCl.eq(false))
            .all(txn)
            .await?;
        match rows.len() {
            0 => Ok(None),
            1 => Ok(rows.into_iter().next()),
            _ => Err(MegaError::Other("selected native ref is ambiguous".into())),
        }
    }

    pub(crate) async fn lock_native_root_in_txn(
        &self,
        txn: &DatabaseTransaction,
    ) -> Result<Option<mega_refs::Model>, MegaError> {
        let rows = mega_refs::Entity::find()
            .filter(mega_refs::Column::Path.eq("/"))
            .filter(mega_refs::Column::RefName.eq(MEGA_BRANCH_NAME))
            .filter(mega_refs::Column::IsCl.eq(false))
            .lock_shared()
            .all(txn)
            .await?;
        match rows.len() {
            0 => Ok(None),
            1 => Ok(rows.into_iter().next()),
            _ => Err(MegaError::Other("selected native ref is ambiguous".into())),
        }
    }

    pub async fn get_main_ref_in_txn(
        &self,
        path: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Option<mega_refs::Model>, MegaError> {
        let result = mega_refs::Entity::find()
            .filter(mega_refs::Column::Path.eq(path))
            .filter(mega_refs::Column::RefName.eq(MEGA_BRANCH_NAME.to_owned()))
            .one(txn)
            .await?;
        Ok(result)
    }

    pub async fn get_ref_in_txn(
        &self,
        path: &str,
        ref_name: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Option<mega_refs::Model>, MegaError> {
        Ok(mega_refs::Entity::find()
            .filter(mega_refs::Column::Path.eq(path))
            .filter(mega_refs::Column::RefName.eq(ref_name))
            .one(txn)
            .await?)
    }

    /// Non-transaction wrapper of [`Self::get_ref_in_txn`] (same `(path, ref_name)`).
    pub async fn get_ref(
        &self,
        path: &str,
        ref_name: &str,
    ) -> Result<Option<mega_refs::Model>, MegaError> {
        Ok(mega_refs::Entity::find()
            .filter(mega_refs::Column::Path.eq(path))
            .filter(mega_refs::Column::RefName.eq(ref_name))
            .one(self.get_connection())
            .await?)
    }

    /// Insert a path ref only when no `(path, ref_name)` row exists.
    ///
    /// On a `NOT EXISTS` hit, re-reads and returns the persisted row instead of
    /// the computed model (ADR-TP-20 item 1).
    pub async fn insert_ref_if_not_exists_in_txn(
        &self,
        txn: &DatabaseTransaction,
        model: mega_refs::Model,
    ) -> Result<mega_refs::Model, MegaError> {
        let path = model.path.clone();
        let ref_name = model.ref_name.clone();
        let stmt = sea_orm::Statement::from_sql_and_values(
            sea_orm::DatabaseBackend::Postgres,
            r#"
            INSERT INTO mega_refs (
                id, path, ref_name, ref_commit_hash, ref_tree_hash,
                created_at, updated_at, is_cl
            )
            SELECT $1, $2, $3, $4, $5, $6, $7, $8
            WHERE NOT EXISTS (
                SELECT 1 FROM mega_refs WHERE path = $2 AND ref_name = $3
            )
            RETURNING id
            "#,
            [
                sea_orm::Value::from(model.id),
                sea_orm::Value::from(model.path.clone()),
                sea_orm::Value::from(model.ref_name.clone()),
                sea_orm::Value::from(model.ref_commit_hash.clone()),
                sea_orm::Value::from(model.ref_tree_hash.clone()),
                sea_orm::Value::from(model.created_at),
                sea_orm::Value::from(model.updated_at),
                sea_orm::Value::from(model.is_cl),
            ],
        );
        if txn.query_one_raw(stmt).await?.is_some() {
            return Ok(model);
        }
        self.get_ref_in_txn(&path, &ref_name, txn)
            .await?
            .ok_or_else(|| MegaError::Other("ref row vanished after NOT EXISTS".into()))
    }

    /// Point lookup of a tombstone by primary key `(path, ref_name)`.
    pub async fn get_tombstone(
        &self,
        path: &str,
        ref_name: &str,
    ) -> Result<Option<mega_ref_tombstones::Model>, MegaError> {
        self.get_tombstone_on(self.get_connection(), path, ref_name)
            .await
    }

    pub async fn get_tombstone_in_txn(
        &self,
        path: &str,
        ref_name: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Option<mega_ref_tombstones::Model>, MegaError> {
        self.get_tombstone_on(txn, path, ref_name).await
    }

    async fn get_tombstone_on<C: ConnectionTrait>(
        &self,
        conn: &C,
        path: &str,
        ref_name: &str,
    ) -> Result<Option<mega_ref_tombstones::Model>, MegaError> {
        Ok(
            mega_ref_tombstones::Entity::find_by_id((path.to_owned(), ref_name.to_owned()))
                .one(conn)
                .await?,
        )
    }

    /// Tombstones under `path/` with a component boundary. Uses `escape_like`.
    pub async fn list_tombstones_under_prefix(
        &self,
        path: &str,
    ) -> Result<Vec<mega_ref_tombstones::Model>, MegaError> {
        let normalized = if path.is_empty() { "/" } else { path };
        let pattern = if normalized == "/" {
            "/%".to_owned()
        } else {
            format!("{}/%", escape_like(normalized.trim_end_matches('/')))
        };
        Ok(mega_ref_tombstones::Entity::find()
            .filter(mega_ref_tombstones::Column::Path.like(LikeExpr::new(pattern).escape('\\')))
            .filter(mega_ref_tombstones::Column::Path.ne(normalized.to_owned()))
            .all(self.get_connection())
            .await?)
    }

    /// Insert or replace a tombstone. Idempotent on `(path, ref_name)`.
    pub async fn upsert_tombstone(
        &self,
        path: &str,
        ref_name: &str,
        last_commit_hash: &str,
        last_tree_hash: &str,
    ) -> Result<(), MegaError> {
        self.upsert_tombstone_on(
            self.get_connection(),
            path,
            ref_name,
            last_commit_hash,
            last_tree_hash,
        )
        .await
    }

    pub async fn upsert_tombstone_in_txn(
        &self,
        path: &str,
        ref_name: &str,
        last_commit_hash: &str,
        last_tree_hash: &str,
        txn: &DatabaseTransaction,
    ) -> Result<(), MegaError> {
        self.upsert_tombstone_on(txn, path, ref_name, last_commit_hash, last_tree_hash)
            .await
    }

    async fn upsert_tombstone_on<C: ConnectionTrait>(
        &self,
        conn: &C,
        path: &str,
        ref_name: &str,
        last_commit_hash: &str,
        last_tree_hash: &str,
    ) -> Result<(), MegaError> {
        let now = chrono::Utc::now().fixed_offset();
        let model = mega_ref_tombstones::ActiveModel {
            path: Set(path.to_owned()),
            ref_name: Set(ref_name.to_owned()),
            last_commit_hash: Set(last_commit_hash.to_owned()),
            last_tree_hash: Set(last_tree_hash.to_owned()),
            deleted_at: Set(now),
        };
        match mega_ref_tombstones::Entity::insert(model)
            .on_conflict(
                OnConflict::columns([
                    mega_ref_tombstones::Column::Path,
                    mega_ref_tombstones::Column::RefName,
                ])
                .update_columns([
                    mega_ref_tombstones::Column::LastCommitHash,
                    mega_ref_tombstones::Column::LastTreeHash,
                    mega_ref_tombstones::Column::DeletedAt,
                ])
                .to_owned(),
            )
            .exec(conn)
            .await
        {
            Ok(_) | Err(DbErr::RecordNotInserted) => Ok(()),
            Err(e) => Err(e.into()),
        }
    }

    pub async fn delete_tombstone(&self, path: &str, ref_name: &str) -> Result<(), MegaError> {
        self.delete_tombstone_on(self.get_connection(), path, ref_name)
            .await
    }

    pub async fn delete_tombstone_in_txn(
        &self,
        path: &str,
        ref_name: &str,
        txn: &DatabaseTransaction,
    ) -> Result<(), MegaError> {
        self.delete_tombstone_on(txn, path, ref_name).await
    }

    async fn delete_tombstone_on<C: ConnectionTrait>(
        &self,
        conn: &C,
        path: &str,
        ref_name: &str,
    ) -> Result<(), MegaError> {
        mega_ref_tombstones::Entity::delete_by_id((path.to_owned(), ref_name.to_owned()))
            .exec(conn)
            .await?;
        Ok(())
    }

    /// Best-effort upgrade backfill: insert tombstones from an operator-supplied
    /// deletion list (path, ref_name, last_commit, last_tree). Not complete.
    pub async fn backfill_tombstones_best_effort(
        &self,
        entries: &[(String, String, String, String)],
    ) -> Result<u64, MegaError> {
        if self.mst2_publication_enabled() {
            return Err(MegaError::Other(
                "MST2_BACKFILL_BYPASS_BLOCKED: backfill_tombstones_best_effort refused while mst2.publication_enabled is true without explicit maintenance override"
                    .into(),
            ));
        }
        self.apply_tombstone_backfill(entries).await
    }

    /// Explicit maintenance override for tombstone backfill when
    /// `mst2.publication_enabled = true`: verifies paused write queue and
    /// non-stale maintenance writer epoch.
    pub async fn backfill_tombstones_best_effort_with_maintenance(
        &self,
        entries: &[(String, String, String, String)],
        maintenance_epoch: u64,
    ) -> Result<u64, MegaError> {
        let epoch_i64 = i64::try_from(maintenance_epoch)
            .ok()
            .filter(|e| *e > 0)
            .ok_or_else(|| MegaError::Other("maintenance_epoch must be positive".into()))?;
        // Even an empty request must establish maintenance authority.
        const BATCH_SIZE: usize = 128;
        let mut remaining = entries;
        loop {
            let (batch, rest) = remaining.split_at(remaining.len().min(BATCH_SIZE));
            let txn = self.get_connection().begin().await?;
            crate::jupiter::storage::push_queue_storage::PushQueueStorage::acquire_mono_write_lock(
                &txn,
            )
            .await?;
            self.require_maintenance_in_txn(&txn, epoch_i64, None)
                .await
                .map_err(|e| MegaError::Other(e.to_string()))?;
            for (path, ref_name, commit, tree) in batch {
                self.upsert_tombstone_in_txn(path, ref_name, commit, tree, &txn)
                    .await?;
            }
            txn.commit().await?;
            if rest.is_empty() {
                return Ok(entries.len() as u64);
            }
            remaining = rest;
        }
    }

    async fn apply_tombstone_backfill(
        &self,
        entries: &[(String, String, String, String)],
    ) -> Result<u64, MegaError> {
        let mut n = 0u64;
        for (path, ref_name, commit, tree) in entries {
            self.upsert_tombstone(path, ref_name, commit, tree).await?;
            n += 1;
        }
        Ok(n)
    }

    /// Fail-closed default upgrade path: do not invent tombstones for
    /// pre-upgrade deletions. Returns 0.
    pub fn backfill_tombstones_fail_closed(&self) -> u64 {
        0
    }

    /// Write a tombstone from the current `main` ref at `path` and delete the
    /// ref row, in one transaction (B3 SAVEPOINT repair / reaper I3).
    pub async fn tombstone_and_delete_main_ref_in_txn(
        &self,
        path: &str,
        txn: &DatabaseTransaction,
    ) -> Result<bool, MegaError> {
        let Some(row) = self.get_main_ref_in_txn(path, txn).await? else {
            return Ok(false);
        };
        self.upsert_tombstone_in_txn(
            path,
            MEGA_BRANCH_NAME,
            &row.ref_commit_hash,
            &row.ref_tree_hash,
            txn,
        )
        .await?;
        let deleted = mega_refs::Entity::delete_by_id(row.id).exec(txn).await?;
        Ok(deleted.rows_affected > 0)
    }

    /// Parents for a lazy-materialized commit: tombstone `last_commit_hash` if
    /// present, otherwise an empty parent list (first materialization).
    pub async fn materialize_parents(
        &self,
        path: &str,
        ref_name: &str,
    ) -> Result<Vec<ObjectHash>, MegaError> {
        self.materialize_parents_on(self.get_connection(), path, ref_name)
            .await
    }

    pub async fn materialize_parents_in_txn(
        &self,
        path: &str,
        ref_name: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Vec<ObjectHash>, MegaError> {
        self.materialize_parents_on(txn, path, ref_name).await
    }

    pub async fn materialize_parents_in_txn_for_kind(
        &self,
        path: &str,
        ref_name: &str,
        txn: &DatabaseTransaction,
        kind: HashKind,
    ) -> Result<Vec<ObjectHash>, MegaError> {
        let Some(row) = self.get_tombstone_in_txn(path, ref_name, txn).await? else {
            return Ok(Vec::new());
        };
        let hash = ObjectHash::from_hex_for_kind(kind, &row.last_commit_hash)
            .map_err(|_| MegaError::Other("invalid native tombstone parent identity".into()))?;
        Ok(vec![hash])
    }

    async fn materialize_parents_on<C: ConnectionTrait>(
        &self,
        conn: &C,
        path: &str,
        ref_name: &str,
    ) -> Result<Vec<ObjectHash>, MegaError> {
        let Some(row) = self.get_tombstone_on(conn, path, ref_name).await? else {
            return Ok(vec![]);
        };
        let hash = ObjectHash::from_hex_for_kind(get_hash_kind(), &row.last_commit_hash)
            .map_err(|e| MegaError::Other(format!("tombstone parent hash: {e}")))?;
        Ok(vec![hash])
    }

    /// Main refs under `path/` with a component boundary (`path LIKE '{p}/%'`).
    /// Uses `escape_like` so `%`/`_`/`\` in path cannot broaden the match.
    pub async fn list_descendant_main_refs(
        &self,
        path: &str,
    ) -> Result<Vec<mega_refs::Model>, MegaError> {
        self.list_descendant_main_refs_on(self.get_connection(), path)
            .await
    }

    pub async fn list_descendant_main_refs_in_txn(
        &self,
        path: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Vec<mega_refs::Model>, MegaError> {
        self.list_descendant_main_refs_on(txn, path).await
    }

    /// Stage 2 candidate set (trunk-push.md 2.2): same query as
    /// [`Self::list_descendant_main_refs_in_txn`], sorted by path depth.
    pub async fn descendant_main_refs(
        &self,
        p: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Vec<mega_refs::Model>, MegaError> {
        let mut refs = self.list_descendant_main_refs_on(txn, p).await?;
        refs.sort_by_key(|r| path_slash_depth(&r.path));
        Ok(refs)
    }

    async fn list_descendant_main_refs_on<C: ConnectionTrait>(
        &self,
        conn: &C,
        path: &str,
    ) -> Result<Vec<mega_refs::Model>, MegaError> {
        let normalized = if path.is_empty() { "/" } else { path };
        // `LIKE '/%'` matches `/` itself because `%` may be empty — always
        // exclude the query path from "descendants".
        let pattern = if normalized == "/" {
            "/%".to_owned()
        } else {
            format!("{}/%", escape_like(normalized.trim_end_matches('/')))
        };
        let result = mega_refs::Entity::find()
            .filter(mega_refs::Column::Path.like(LikeExpr::new(pattern).escape('\\')))
            .filter(mega_refs::Column::Path.ne(normalized.to_owned()))
            .filter(mega_refs::Column::RefName.eq(MEGA_BRANCH_NAME.to_owned()))
            .filter(mega_refs::Column::IsCl.eq(false))
            .all(conn)
            .await?;
        Ok(result)
    }

    /// Advance already-materialized `main` descendants of `path` inside `txn`
    /// (trunk-push.md 2.3–2.4 / ADR-TP-19). `new_tree_hash` is the tree at
    /// `path` after the B3 apply. `old_tree_hash` enables Merkle prune when
    /// the pushed path existed before the write.
    pub async fn advance_descendant_refs(
        &self,
        path: &str,
        new_tree_hash: &str,
        old_tree_hash: Option<&str>,
        txn: &DatabaseTransaction,
    ) -> Result<(), MegaError> {
        self.advance_descendant_refs_with(
            path,
            new_tree_hash,
            old_tree_hash,
            txn,
            get_hash_kind(),
            DescendantCommitStyle::Legacy,
        )
        .await
        .map(|_| ())
    }

    /// Advance descendants with an explicit object kind and continuation-commit
    /// constructor.
    ///
    /// `kind` is the configured repository object algorithm. Every dependent
    /// hash parse and the synthesized continuation commit derive their OID from
    /// it, so the landed objects never depend on the thread-local [`HashKind`].
    ///
    /// Returns a [`DescendantAdvanceReport`] carrying explicit provenance for
    /// every native `main` descendant deleted by the `DescendantResolve::Delete`
    /// branch in this transaction (`OX-184`).
    pub async fn advance_descendant_refs_with(
        &self,
        path: &str,
        new_tree_hash: &str,
        old_tree_hash: Option<&str>,
        txn: &DatabaseTransaction,
        kind: HashKind,
        style: DescendantCommitStyle,
    ) -> Result<DescendantAdvanceReport, MegaError> {
        let normalized = if path.is_empty() { "/" } else { path };
        let candidates = self.descendant_main_refs(normalized, txn).await?;
        if candidates.is_empty() {
            return Ok(DescendantAdvanceReport::default());
        }

        let mut cache: HashMap<String, Arc<Tree>> = HashMap::new();
        let mut unchanged: HashSet<String> = HashSet::new();
        let mut updates: Vec<RefUpdateData> = Vec::new();
        let mut commits: Vec<Commit> = Vec::new();
        let mut deleted: Vec<DeletedDescendantProvenance> = Vec::new();

        for row in candidates {
            if unchanged.iter().any(|p| path_is_under(&row.path, p)) {
                continue;
            }
            let Some(relative) = descendant_relative(normalized, &row.path) else {
                continue;
            };
            match self
                .resolve_descendant_tree(
                    new_tree_hash,
                    old_tree_hash,
                    relative,
                    &mut cache,
                    txn,
                    kind,
                )
                .await?
            {
                DescendantResolve::Unchanged => {
                    unchanged.insert(row.path.clone());
                }
                DescendantResolve::Changed(new_hash) => {
                    if new_hash == row.ref_tree_hash {
                        unchanged.insert(row.path.clone());
                        continue;
                    }
                    let parent = ObjectHash::from_hex_for_kind(kind, &row.ref_commit_hash)
                        .map_err(|e| {
                            MegaError::Other(format!("descendant {} parent hash: {e}", row.path))
                        })?;
                    let tree = ObjectHash::from_hex_for_kind(kind, &new_hash).map_err(|e| {
                        MegaError::Other(format!("descendant {} tree hash: {e}", row.path))
                    })?;
                    let commit = match &style {
                        DescendantCommitStyle::Legacy => Commit::from_tree_id_with_kind(
                            kind,
                            tree,
                            vec![parent],
                            &format_commit_msg("trunk descendant continuation", None),
                        )
                        .map_err(|e| {
                            MegaError::Other(format!(
                                "descendant {} legacy synthesis: {e}",
                                row.path
                            ))
                        })?,
                        DescendantCommitStyle::Trunk { plan, sign } => {
                            let prev = self
                                .get_commit_by_hash(&row.ref_commit_hash)
                                .await?
                                .map(|model| {
                                    crate::jupiter::utils::converter::commit_from_mega_model_with_kind(
                                        model, kind,
                                    )
                                })
                                .transpose()?
                                .map(|c| c.committer);
                            let committer = crate::ceres::pack::trunk_provenance::committer_at_land(
                                &plan.committer_name,
                                &plan.committer_email,
                                prev.as_ref(),
                                plan.land_ts,
                            );
                            let unsigned =
                                crate::ceres::pack::trunk_provenance::synthesize_with_kind(
                                    kind,
                                    plan.author.clone(),
                                    committer,
                                    tree,
                                    vec![parent],
                                    &plan.layer_message(&row.path),
                                )?;
                            sign(&unsigned)?
                        }
                    };
                    updates.push(RefUpdateData {
                        path: row.path.clone(),
                        ref_name: MEGA_BRANCH_NAME.to_owned(),
                        commit_id: commit.id.to_string(),
                        tree_hash: new_hash,
                    });
                    commits.push(commit);
                }
                DescendantResolve::Delete => {
                    if self
                        .tombstone_and_delete_main_ref_in_txn(&row.path, txn)
                        .await?
                    {
                        deleted.push(DeletedDescendantProvenance {
                            path: row.path.clone(),
                            old_oid: row.ref_commit_hash.clone(),
                        });
                    }
                }
            }
        }

        if !commits.is_empty() {
            self.save_mega_commits(commits, Some(txn)).await?;
        }
        if !updates.is_empty() {
            self.batch_update_by_path_in_txn(txn, updates).await?;
        }
        Ok(DescendantAdvanceReport { deleted })
    }

    async fn resolve_descendant_tree(
        &self,
        new_tree_hash: &str,
        old_tree_hash: Option<&str>,
        relative: &str,
        cache: &mut HashMap<String, Arc<Tree>>,
        txn: &DatabaseTransaction,
        kind: HashKind,
    ) -> Result<DescendantResolve, MegaError> {
        let mut new_hash = new_tree_hash.to_owned();
        let mut old_hash = old_tree_hash.map(str::to_owned);
        for component in relative.split('/').filter(|c| !c.is_empty()) {
            let Some(new_tree) = self
                .load_tree_cached_with_kind(&new_hash, cache, txn, kind)
                .await?
            else {
                return Ok(DescendantResolve::Delete);
            };
            let Some(item) = new_tree.tree_items.iter().find(|x| x.name == component) else {
                return Ok(DescendantResolve::Delete);
            };
            if item.mode != TreeItemMode::Tree {
                return Ok(DescendantResolve::Delete);
            }
            let next_new = item.id.to_string();
            if let Some(old) = old_hash.as_deref()
                && let Some(old_tree) = self
                    .load_tree_cached_with_kind(old, cache, txn, kind)
                    .await?
                && let Some(old_item) = old_tree.tree_items.iter().find(|x| x.name == component)
                && old_item.mode == TreeItemMode::Tree
                && old_item.id.to_string() == next_new
            {
                return Ok(DescendantResolve::Unchanged);
            }
            old_hash = match old_hash.as_deref() {
                Some(old) => match self
                    .load_tree_cached_with_kind(old, cache, txn, kind)
                    .await?
                {
                    Some(old_tree) => old_tree
                        .tree_items
                        .iter()
                        .find(|x| x.name == component && x.mode == TreeItemMode::Tree)
                        .map(|x| x.id.to_string()),
                    None => None,
                },
                None => None,
            };
            new_hash = next_new;
        }
        Ok(DescendantResolve::Changed(new_hash))
    }

    async fn load_tree_cached(
        &self,
        hash: &str,
        cache: &mut HashMap<String, Arc<Tree>>,
        txn: &DatabaseTransaction,
    ) -> Result<Option<Arc<Tree>>, MegaError> {
        self.load_tree_cached_with_kind(hash, cache, txn, get_hash_kind())
            .await
    }

    /// Kind-aware tree load used by the typed descendant walk so the walked
    /// tree identities never depend on the thread-local `HashKind`.
    async fn load_tree_cached_with_kind(
        &self,
        hash: &str,
        cache: &mut HashMap<String, Arc<Tree>>,
        txn: &DatabaseTransaction,
        kind: HashKind,
    ) -> Result<Option<Arc<Tree>>, MegaError> {
        if let Some(tree) = cache.get(hash) {
            return Ok(Some(tree.clone()));
        }
        let Some(model) = self.get_tree_by_hash_in_txn(hash, txn).await? else {
            return Ok(None);
        };
        let tree = Arc::new(
            crate::jupiter::utils::converter::tree_from_mega_model_with_kind(model, kind)?,
        );
        cache.insert(hash.to_owned(), tree.clone());
        Ok(Some(tree))
    }

    /// Strict non-root ancestors of `path` (excludes `path` itself and `/`).
    pub fn strict_non_root_ancestor_paths(path: &str) -> Vec<String> {
        use std::path::Path;
        Path::new(path)
            .ancestors()
            .skip(1)
            .filter_map(|a| {
                let s = a.to_str()?;
                if s.is_empty() || s == "/" {
                    None
                } else {
                    Some(s.to_owned())
                }
            })
            .collect()
    }

    pub async fn attach_materialization_precheck(&self, path: &str) -> Result<(), MegaError> {
        self.attach_materialization_precheck_on(self.get_connection(), path)
            .await
    }

    pub async fn attach_materialization_precheck_in_txn(
        &self,
        path: &str,
        txn: &DatabaseTransaction,
    ) -> Result<(), MegaError> {
        self.attach_materialization_precheck_on(txn, path).await
    }

    async fn attach_materialization_precheck_on<C: ConnectionTrait>(
        &self,
        conn: &C,
        path: &str,
    ) -> Result<(), MegaError> {
        use crate::common::utils::canonicalize_mono_ref_path;
        let normalized = canonicalize_mono_ref_path(path)?;
        if normalized != "/" {
            let target = mega_refs::Entity::find()
                .filter(mega_refs::Column::Path.eq(normalized.clone()))
                .filter(mega_refs::Column::RefName.eq(MEGA_BRANCH_NAME.to_owned()))
                .one(conn)
                .await?;
            if target.is_some() {
                return Err(MegaError::Other(format!(
                    "attach refused: path '{normalized}' already has a materialized main ref (I3)"
                )));
            }
            for ancestor in Self::strict_non_root_ancestor_paths(&normalized) {
                let row = mega_refs::Entity::find()
                    .filter(mega_refs::Column::Path.eq(ancestor.clone()))
                    .filter(mega_refs::Column::RefName.eq(MEGA_BRANCH_NAME.to_owned()))
                    .one(conn)
                    .await?;
                if row.is_some() {
                    return Err(MegaError::Other(format!(
                        "attach refused: ancestor '{ancestor}' already has a materialized main ref (I3)"
                    )));
                }
            }
        }
        let descendants = self.list_descendant_main_refs_on(conn, &normalized).await?;
        if let Some(d) = descendants.first() {
            return Err(MegaError::Other(format!(
                "attach refused: descendant '{}' already has a materialized main ref (I3)",
                d.path
            )));
        }
        Ok(())
    }

    pub async fn get_ref_by_commit(
        &self,
        path: &str,
        commit: &str,
    ) -> Result<Option<mega_refs::Model>, MegaError> {
        let result = mega_refs::Entity::find()
            .filter(mega_refs::Column::Path.eq(path))
            .filter(mega_refs::Column::RefCommitHash.eq(commit))
            .one(self.get_connection())
            .await?;
        Ok(result)
    }

    pub async fn get_ref_by_name(
        &self,
        ref_name: &str,
    ) -> Result<Option<mega_refs::Model>, MegaError> {
        let res = mega_refs::Entity::find()
            .filter(mega_refs::Column::RefName.eq(ref_name))
            .one(self.get_connection())
            .await?;
        Ok(res)
    }

    pub async fn get_ref_by_name_in_txn(
        &self,
        ref_name: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Option<mega_refs::Model>, MegaError> {
        Ok(mega_refs::Entity::find()
            .filter(mega_refs::Column::RefName.eq(ref_name))
            .one(txn)
            .await?)
    }

    pub async fn update_ref(
        &self,
        refs: mega_refs::Model,
        txn: Option<&DatabaseTransaction>,
    ) -> Result<(), MegaError> {
        let mut ref_data: mega_refs::ActiveModel = refs.into();
        ref_data.reset(mega_refs::Column::RefCommitHash);
        ref_data.reset(mega_refs::Column::RefTreeHash);
        ref_data.reset(mega_refs::Column::UpdatedAt);
        let conn = self.build_connection_with_txn(txn);
        ref_data.update(&conn).await?;
        Ok(())
    }

    /// Create or update a CL ref (refs/cl/{cl_link}).
    ///
    /// This method creates a new CL ref if it doesn't exist, or updates an existing
    /// one with new commit and tree hashes. CL refs are marked with `is_cl_ref = true`.
    ///
    /// # Arguments
    /// * `path` - The repository path for the ref
    /// * `ref_name` - The full ref name (e.g., "refs/cl/ABC12345")
    /// * `commit_id` - The commit hash to point to
    /// * `tree_hash` - The tree hash associated with the commit
    ///
    /// # Returns
    /// Returns `Ok(())` on success, or an error if the database operation fails.
    pub async fn save_or_update_cl_ref(
        &self,
        path: &str,
        ref_name: &str,
        commit_id: &str,
        tree_hash: &str,
    ) -> Result<(), MegaError> {
        // Delegate to transaction version using default connection
        self.save_or_update_cl_ref_in_txn(
            self.get_connection(),
            path,
            ref_name,
            commit_id,
            tree_hash,
        )
        .await
    }

    /// Create or update a CL ref within a database transaction.
    ///
    /// This is the transaction-safe version of [`save_or_update_cl_ref`](Self::save_or_update_cl_ref)
    /// for use in atomic operations. It performs the same logic but accepts a connection parameter
    /// to participate in an existing transaction.
    ///
    /// # Arguments
    /// * `conn` - Database connection or transaction to use
    /// * `path` - The repository path for the ref
    /// * `ref_name` - The full ref name (e.g., "refs/cl/ABC12345")
    /// * `commit_id` - The commit hash to point to
    /// * `tree_hash` - The tree hash associated with the commit
    ///
    /// # Returns
    /// Returns `Ok(())` on success, or an error if the database operation fails.
    pub async fn save_or_update_cl_ref_in_txn<C>(
        &self,
        conn: &C,
        path: &str,
        ref_name: &str,
        commit_id: &str,
        tree_hash: &str,
    ) -> Result<(), MegaError>
    where
        C: ConnectionTrait,
    {
        let existing = mega_refs::Entity::find()
            .filter(mega_refs::Column::RefName.eq(ref_name))
            .one(conn)
            .await?;

        if let Some(existing_ref) = existing {
            // Update existing CL ref
            let mut active = existing_ref.into_active_model();
            active.ref_commit_hash = Set(commit_id.to_owned());
            active.ref_tree_hash = Set(tree_hash.to_owned());
            active.updated_at = Set(chrono::Utc::now().naive_utc());
            active.update(conn).await?;
        } else {
            // Create new CL ref
            let new_ref = mega_refs::Model::new(
                path,
                ref_name.to_owned(),
                commit_id.to_owned(),
                tree_hash.to_owned(),
                true, // is_cl_ref
            );
            mega_refs::Entity::insert(new_ref.into_active_model())
                .exec(conn)
                .await?;
        }
        Ok(())
    }

    pub async fn batch_update_by_path_concurrent(
        &self,
        updates: Vec<RefUpdateData>,
    ) -> Result<(), MegaError> {
        let conn = self.get_connection();
        let mut condition = Condition::any();
        for update in &updates {
            condition = condition.add(
                Condition::all()
                    .add(mega_refs::Column::Path.eq(update.path.clone()))
                    .add(mega_refs::Column::RefName.eq(update.ref_name.clone())),
            );
        }

        let existing_refs: Vec<mega_refs::Model> = mega_refs::Entity::find()
            .filter(condition)
            .all(conn)
            .await?;

        let ref_map: HashMap<(String, String), mega_refs::Model> = existing_refs
            .into_iter()
            .map(|r| ((r.path.clone(), r.ref_name.clone()), r))
            .collect();

        let mut futures = FuturesUnordered::new();

        for update in updates {
            if let Some(ref_data) = ref_map.get(&(update.path.clone(), update.ref_name.clone())) {
                let conn = conn.clone();
                let mut active: mega_refs::ActiveModel = ref_data.clone().into();

                futures.push(async move {
                    active.ref_commit_hash = Set(update.commit_id);
                    active.ref_tree_hash = Set(update.tree_hash);
                    active.updated_at = Set(chrono::Utc::now().naive_utc());
                    active.update(&conn).await?;
                    Ok::<(), MegaError>(())
                });
            }
        }

        while let Some(res) = futures.next().await {
            res?;
        }

        Ok(())
    }

    /// Sequential ref updates inside an existing transaction.
    ///
    /// Unlike [`Self::batch_update_by_path_concurrent`], this variant:
    /// - accepts `&DatabaseTransaction` (usable inside B3);
    /// - updates rows one-by-one (concurrency is meaningless in one txn);
    /// - returns [`MegaError::NotFound`] when a `(path, ref_name)` row is missing
    ///   instead of silently skipping it.
    pub async fn batch_update_by_path_in_txn(
        &self,
        txn: &DatabaseTransaction,
        updates: Vec<RefUpdateData>,
    ) -> Result<(), MegaError> {
        if updates.is_empty() {
            return Ok(());
        }

        let mut condition = Condition::any();
        for update in &updates {
            condition = condition.add(
                Condition::all()
                    .add(mega_refs::Column::Path.eq(update.path.clone()))
                    .add(mega_refs::Column::RefName.eq(update.ref_name.clone())),
            );
        }

        let existing_refs: Vec<mega_refs::Model> =
            mega_refs::Entity::find().filter(condition).all(txn).await?;

        let ref_map: HashMap<(String, String), mega_refs::Model> = existing_refs
            .into_iter()
            .map(|r| ((r.path.clone(), r.ref_name.clone()), r))
            .collect();

        for update in updates {
            let key = (update.path.clone(), update.ref_name.clone());
            let Some(ref_data) = ref_map.get(&key) else {
                return Err(MegaError::NotFound(format!(
                    "mega_refs row missing for path='{}' ref_name='{}'",
                    update.path, update.ref_name
                )));
            };
            let mut active: mega_refs::ActiveModel = ref_data.clone().into();
            active.ref_commit_hash = Set(update.commit_id);
            active.ref_tree_hash = Set(update.tree_hash);
            active.updated_at = Set(chrono::Utc::now().naive_utc());
            active.update(txn).await?;
        }

        Ok(())
    }

    /// Insert or update a single `(path, ref_name)` row inside `txn`.
    ///
    /// Creation uses `is_cl = false` (main-line / path refs). CL refs continue
    /// to use [`Self::save_or_update_cl_ref_in_txn`].
    ///
    /// Implemented as a single `INSERT … ON CONFLICT (path, ref_name) DO UPDATE`
    /// so concurrent first-creators do not race into a unique-index abort.
    /// On conflict, `id` and `is_cl` are preserved; only tip hashes and
    /// `updated_at` change.
    pub async fn upsert_ref_by_path_in_txn(
        &self,
        txn: &DatabaseTransaction,
        update: RefUpdateData,
    ) -> Result<(), MegaError> {
        let new_ref = mega_refs::Model::new(
            update.path,
            update.ref_name,
            update.commit_id,
            update.tree_hash,
            false,
        );
        mega_refs::Entity::insert(new_ref.into_active_model())
            .on_conflict(
                OnConflict::columns([mega_refs::Column::Path, mega_refs::Column::RefName])
                    .update_columns([
                        mega_refs::Column::RefCommitHash,
                        mega_refs::Column::RefTreeHash,
                        mega_refs::Column::UpdatedAt,
                    ])
                    .to_owned(),
            )
            .exec(txn)
            .await?;
        Ok(())
    }

    /// Sequential upsert of many refs inside one transaction (no silent skips).
    pub async fn batch_upsert_by_path_in_txn(
        &self,
        txn: &DatabaseTransaction,
        updates: Vec<RefUpdateData>,
    ) -> Result<(), MegaError> {
        for update in updates {
            self.upsert_ref_by_path_in_txn(txn, update).await?;
        }
        Ok(())
    }

    pub async fn update_blob_filepath(
        &self,
        blob_id: &str,
        file_path: &str,
    ) -> Result<(), MegaError> {
        self.update_blob_filepaths(vec![(blob_id.to_string(), file_path.to_string())])
            .await
    }

    /// Batch-assign `file_path` on `mega_blob`. Duplicate `blob_id`s keep the
    /// last path. Missing ids are skipped. Empty input is a no-op.
    pub async fn update_blob_filepaths(
        &self,
        pairs: Vec<(String, String)>,
    ) -> Result<(), MegaError> {
        if pairs.is_empty() {
            return Ok(());
        }

        let collapsed = last_wins_mega_filepaths(pairs);
        for chunk in collapsed.chunks(<BaseStorage as StorageConnector>::BATCH_CHUNK_SIZE) {
            let blob_ids: Vec<String> = chunk.iter().map(|(id, _)| id.clone()).collect();
            let mut case = CaseStatement::new();
            for (blob_id, file_path) in chunk {
                case = case.case(
                    Expr::col(mega_blob::Column::BlobId).eq(blob_id.clone()),
                    file_path.clone(),
                );
            }
            case = case.finally(Expr::col(mega_blob::Column::FilePath));

            mega_blob::Entity::update_many()
                .col_expr(mega_blob::Column::FilePath, case.into())
                .filter(mega_blob::Column::BlobId.is_in(blob_ids))
                .exec(self.get_connection())
                .await?;
        }
        Ok(())
    }

    pub async fn update_pack_id(&self, temp_pack_id: &str, pack_id: &str) -> Result<(), MegaError> {
        let conn = self.get_connection();

        let txn: DatabaseTransaction = conn.begin().await?;

        let tables = [
            (
                "mega_blob",
                mega_blob::Entity::update_many()
                    .col_expr(mega_blob::Column::PackId, Expr::value(pack_id))
                    .filter(mega_blob::Column::PackId.eq(temp_pack_id))
                    .exec(&txn)
                    .await?,
            ),
            (
                "mega_tree",
                mega_tree::Entity::update_many()
                    .col_expr(mega_tree::Column::PackId, Expr::value(pack_id))
                    .filter(mega_tree::Column::PackId.eq(temp_pack_id))
                    .exec(&txn)
                    .await?,
            ),
            (
                "mega_tag",
                mega_tag::Entity::update_many()
                    .col_expr(mega_tag::Column::PackId, Expr::value(pack_id))
                    .filter(mega_tag::Column::PackId.eq(temp_pack_id))
                    .exec(&txn)
                    .await?,
            ),
            (
                "mega_commit",
                mega_commit::Entity::update_many()
                    .col_expr(mega_commit::Column::PackId, Expr::value(pack_id))
                    .filter(mega_commit::Column::PackId.eq(temp_pack_id))
                    .exec(&txn)
                    .await?,
            ),
        ];

        for (name, res) in tables {
            if res.rows_affected > 0 {
                tracing::info!("mega object Updated {} rows in {}", res.rows_affected, name);
            }
        }

        txn.commit().await?;
        Ok(())
    }

    /// Process commit author bindings
    pub async fn process_commit_bindings(
        &self,
        commits: &[(String, String)],
        authenticated_username: Option<&str>,
    ) -> Result<(), MegaError> {
        let commit_binding_storage = self.commit_binding_storage();

        for (commit_sha, _author_email) in commits {
            // Try to find user by authenticated username first
            let matched_username = if let Some(username) = authenticated_username {
                // Local users table removed: accept authenticated username directly
                Some(username.to_string())
            } else {
                // No authenticated username, commit will be anonymous
                tracing::info!(
                    "No authenticated username available for commit {}",
                    commit_sha
                );
                None
            };

            let is_anonymous = matched_username.is_none();

            // Save or update binding
            if let Err(e) = commit_binding_storage
                .upsert_binding(commit_sha, matched_username.clone(), is_anonymous)
                .await
            {
                tracing::error!("Failed to save commit binding for {}: {}", commit_sha, e);
                // Continue processing other commits even if one fails
            } else {
                tracing::info!(
                    "Processed binding for commit {} (anonymous: {}, username: {})",
                    commit_sha,
                    is_anonymous,
                    matched_username.unwrap_or_else(|| "anonymous".to_string())
                );
            }
        }
        Ok(())
    }

    /// Attach import-repo snapshot to monorepo root inside an existing transaction.
    ///
    /// Root `mega_refs` is updated with a compare-and-swap on `(ref_commit_hash, ref_tree_hash)`:
    /// if another writer advanced the root first, the update affects zero rows and this returns
    /// [`MegaError::StaleMonorepoRootRef`] so the caller can roll back and retry.
    pub async fn attach_to_monorepo_parent_in_txn(
        &self,
        txn: &DatabaseTransaction,
        root_ref_id: i64,
        expected_ref_commit_hash: &str,
        expected_ref_tree_hash: &str,
        commit: Commit,
        trees: Vec<Tree>,
    ) -> Result<(), MegaError> {
        let new_commit_id = commit.id.to_string();
        let new_tree_id = commit.tree_id.to_string();
        self.save_mega_trees(trees, commit.id, Some(txn)).await?;
        self.save_mega_commits(vec![commit], Some(txn)).await?;

        let now = chrono::Utc::now().naive_utc();
        let update_result = mega_refs::Entity::update_many()
            .col_expr(mega_refs::Column::RefCommitHash, Expr::value(new_commit_id))
            .col_expr(mega_refs::Column::RefTreeHash, Expr::value(new_tree_id))
            .col_expr(mega_refs::Column::UpdatedAt, Expr::value(now))
            .filter(mega_refs::Column::Id.eq(root_ref_id))
            .filter(mega_refs::Column::RefCommitHash.eq(expected_ref_commit_hash))
            .filter(mega_refs::Column::RefTreeHash.eq(expected_ref_tree_hash))
            .exec(txn)
            .await?;

        if update_result.rows_affected == 0 {
            return Err(MegaError::StaleMonorepoRootRef);
        }

        Ok(())
    }

    /// Dual-condition CAS on the root `main` ref (path=`/`).
    ///
    /// Used by MonoWriteQueue B3 as the tripwire root write (including net-zero
    /// same-value updates). Returns `Ok(true)` when exactly one row was updated,
    /// `Ok(false)` on a CAS miss (bypass / concurrent writer).
    pub async fn cas_update_root_main_ref_in_txn(
        &self,
        txn: &DatabaseTransaction,
        expected_commit_hash: Option<&str>,
        expected_tree_hash: Option<&str>,
        new_commit_hash: &str,
        new_tree_hash: &str,
    ) -> Result<bool, MegaError> {
        let now = chrono::Utc::now().naive_utc();
        // NULL-safe expected match via IS NOT DISTINCT FROM semantics:
        // missing root is represented by expected_* = None.
        let rows = txn
            .execute_raw(sea_orm::Statement::from_sql_and_values(
                sea_orm::DatabaseBackend::Postgres,
                r#"
                UPDATE mega_refs
                   SET ref_commit_hash = $1,
                       ref_tree_hash = $2,
                       updated_at = $3
                 WHERE path = '/'
                   AND ref_name = $4
                   AND is_cl = false
                   AND ref_commit_hash IS NOT DISTINCT FROM $5
                   AND ref_tree_hash IS NOT DISTINCT FROM $6
                "#,
                [
                    sea_orm::Value::from(new_commit_hash.to_owned()),
                    sea_orm::Value::from(new_tree_hash.to_owned()),
                    sea_orm::Value::from(now),
                    sea_orm::Value::from(MEGA_BRANCH_NAME.to_owned()),
                    sea_orm::Value::from(expected_commit_hash.map(str::to_owned)),
                    sea_orm::Value::from(expected_tree_hash.map(str::to_owned)),
                ],
            ))
            .await?;
        Ok(rows.rows_affected() == 1)
    }

    pub async fn mega_head_hash_with_txn(
        &self,
        mega_refs: mega_refs::Model,
        commit: Commit,
    ) -> Result<(), MegaError> {
        let txn = self.connection.begin().await?;
        self.save_refs(mega_refs, Some(&txn)).await?;
        self.save_mega_commits(vec![commit], Some(&txn)).await?;
        txn.commit().await?;
        Ok(())
    }

    /// Save trees batch in a transaction with idempotency support.
    ///
    /// Uses `ON CONFLICT DO NOTHING` on `TreeId` to ensure idempotency.
    /// This allows safe retries: already-inserted trees are silently skipped.
    ///
    /// # Arguments
    /// * `conn` - Database connection or transaction (supports `ConnectionTrait`)
    /// * `tree_models` - Vector of tree active models to insert
    ///
    /// # Returns
    /// Returns `Ok(())` on success. If tree_models is empty, returns immediately without database operation.
    pub async fn save_trees_batch<C>(
        &self,
        conn: &C,
        tree_models: Vec<mega_tree::ActiveModel>,
    ) -> Result<(), MegaError>
    where
        C: ConnectionTrait,
    {
        if tree_models.is_empty() {
            return Ok(());
        }

        match mega_tree::Entity::insert_many(tree_models)
            .on_conflict(
                OnConflict::column(mega_tree::Column::TreeId)
                    .do_nothing()
                    .to_owned(),
            )
            .exec(conn)
            .await
        {
            Ok(_) => Ok(()),
            Err(DbErr::RecordNotInserted) => {
                // All trees already exist (idempotent operation).
                // Expected behavior when complete_upload is retried (idempotent).
                tracing::debug!("All trees already exist, skipping insert (idempotent operation)");
                Ok(())
            }
            Err(e) => {
                // Real database errors (constraint violations, connection issues, etc.)
                // should be propagated, not ignored
                tracing::error!("Database error during tree batch insert: {:?}", e);
                Err(MegaError::Db(e))
            }
        }
    }

    /// Save a commit in a transaction with idempotency support.
    ///
    /// Uses `ON CONFLICT DO NOTHING` on `CommitId` to ensure idempotency.
    /// This allows safe retries: already-inserted commits are silently skipped.
    ///
    /// # Arguments
    /// * `conn` - Database connection or transaction (supports `ConnectionTrait`)
    /// * `commit_model` - Commit active model to insert
    ///
    /// # Returns
    /// Returns `Ok(())` on success
    pub async fn save_commit_in_txn<C>(
        &self,
        conn: &C,
        commit_model: mega_commit::ActiveModel,
    ) -> Result<(), MegaError>
    where
        C: ConnectionTrait,
    {
        match mega_commit::Entity::insert(commit_model)
            .on_conflict(
                OnConflict::column(mega_commit::Column::CommitId)
                    .do_nothing()
                    .to_owned(),
            )
            .exec(conn)
            .await
        {
            Ok(_) => Ok(()),
            Err(DbErr::RecordNotInserted) => {
                // Commit already exists (idempotent operation).
                // Expected behavior when complete_upload is retried (idempotent).
                tracing::debug!("Commit already exists, skipping insert (idempotent operation)");
                Ok(())
            }
            Err(e) => {
                // Real database errors (constraint violations, connection issues, etc.)
                // should be propagated, not ignored
                tracing::error!("Database error during commit insert: {:?}", e);
                Err(MegaError::Db(e))
            }
        }
    }

    /// Get and update a CL within a transaction.
    ///
    /// # Arguments
    /// * `conn` - Database connection or transaction (supports `ConnectionTrait`)
    /// * `cl_link` - CL link (session_id for buck uploads)
    /// * `from_hash` - Base commit hash
    /// * `to_hash` - Target commit hash
    /// * `commit_message` - Commit message (used as CL title)
    ///
    /// # Returns
    /// Returns the updated CL model on success
    pub async fn get_and_update_cl_in_txn<C>(
        &self,
        conn: &C,
        cl_link: &str,
        from_hash: &str,
        to_hash: &str,
        commit_message: &str,
    ) -> Result<mega_cl::Model, MegaError>
    where
        C: ConnectionTrait,
    {
        let cl = mega_cl::Entity::find()
            .filter(mega_cl::Column::Link.eq(cl_link))
            .one(conn)
            .await?
            .ok_or_else(|| MegaError::Other(format!("CL not found: {}", cl_link)))?;

        let now = chrono::Utc::now().naive_utc();
        let rows = conn
            .execute_raw(sea_orm::Statement::from_sql_and_values(
                sea_orm::DatabaseBackend::Postgres,
                r#"
                UPDATE mega_cl
                   SET from_hash = $1,
                       to_hash = $2,
                       status = 'open'::merge_status_enum,
                       title = $3,
                       updated_at = $4,
                       revision = revision + 1
                 WHERE link = $5
                   AND revision = $6
                   AND status <> 'merged'::merge_status_enum
                "#,
                [
                    sea_orm::Value::from(from_hash.to_owned()),
                    sea_orm::Value::from(to_hash.to_owned()),
                    sea_orm::Value::from(commit_message.to_owned()),
                    sea_orm::Value::from(now),
                    sea_orm::Value::from(cl_link.to_owned()),
                    sea_orm::Value::from(cl.revision),
                ],
            ))
            .await?;
        if rows.rows_affected() != 1 {
            return Err(MegaError::Other(
                "CL revision CAS missed (concurrent merge or rebase)".into(),
            ));
        }

        mega_cl::Entity::find()
            .filter(mega_cl::Column::Link.eq(cl_link))
            .one(conn)
            .await?
            .ok_or_else(|| MegaError::Other(format!("CL not found after CAS: {cl_link}")))
    }

    pub async fn save_mega_commits(
        &self,
        commits: Vec<Commit>,
        txn: Option<&DatabaseTransaction>,
    ) -> Result<(), MegaError> {
        let save_models: Vec<mega_commit::ActiveModel> = commits
            .into_iter()
            .map(|c| c.into_mega_model(EntryMeta::default()))
            .map(|m| m.into_active_model())
            .collect();
        self.batch_save_model_with_txn(save_models, txn).await?;
        Ok(())
    }

    pub async fn save_mega_trees(
        &self,
        trees: Vec<Tree>,
        commit_id: ObjectHash,
        txn: Option<&DatabaseTransaction>,
    ) -> Result<(), MegaError> {
        let save_models: Vec<mega_tree::ActiveModel> = trees
            .into_iter()
            .map(|t| t.into_mega_model(EntryMeta::default()))
            .map(|mut m| {
                m.commit_id = commit_id.to_string();
                m.into_active_model()
            })
            .collect();
        let on_conflict = OnConflict::columns(vec![mega_tree::Column::TreeId])
            .do_nothing()
            .to_owned();
        self.batch_save_model_with_conflict_and_txn(save_models, on_conflict, txn)
            .await?;
        Ok(())
    }

    pub async fn get_commit_by_hash(
        &self,
        hash: &str,
    ) -> Result<Option<mega_commit::Model>, MegaError> {
        Ok(mega_commit::Entity::find()
            .filter(mega_commit::Column::CommitId.eq(hash))
            .one(self.get_connection())
            .await?)
    }

    pub async fn get_commit_by_hash_in_txn(
        &self,
        hash: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Option<mega_commit::Model>, MegaError> {
        Ok(mega_commit::Entity::find()
            .filter(mega_commit::Column::CommitId.eq(hash))
            .one(txn)
            .await?)
    }

    /// One-query existence check across commit/tree/blob/tag.
    pub async fn object_exists(&self, hash: &str) -> Result<bool, MegaError> {
        let conn = self.get_connection();
        let backend = conn.get_database_backend();
        let (sql, values): (&str, Vec<sea_orm::Value>) = match backend {
            sea_orm::DatabaseBackend::Postgres => (
                "SELECT 1 FROM (
                    SELECT 1 FROM mega_commit WHERE commit_id = $1
                    UNION ALL SELECT 1 FROM mega_tree WHERE tree_id = $1
                    UNION ALL SELECT 1 FROM mega_blob WHERE blob_id = $1
                    UNION ALL SELECT 1 FROM mega_tag WHERE tag_id = $1
                ) AS objects LIMIT 1",
                vec![hash.into()],
            ),
            _ => (
                "SELECT 1 FROM (
                    SELECT 1 FROM mega_commit WHERE commit_id = ?
                    UNION ALL SELECT 1 FROM mega_tree WHERE tree_id = ?
                    UNION ALL SELECT 1 FROM mega_blob WHERE blob_id = ?
                    UNION ALL SELECT 1 FROM mega_tag WHERE tag_id = ?
                ) AS objects LIMIT 1",
                vec![hash.into(), hash.into(), hash.into(), hash.into()],
            ),
        };
        let row = conn
            .query_one_raw(sea_orm::Statement::from_sql_and_values(
                backend, sql, values,
            ))
            .await?;
        Ok(row.is_some())
    }

    pub async fn get_commits_by_hashes(
        &self,
        hashes: &Vec<String>,
    ) -> Result<Vec<mega_commit::Model>, MegaError> {
        Ok(mega_commit::Entity::find()
            .filter(mega_commit::Column::CommitId.is_in(hashes))
            .all(self.get_connection())
            .await
            .unwrap())
    }

    /// Reads every stored commit in the requested set without converting a
    /// database failure into a panic. Missing ids are deliberately omitted so
    /// callers can distinguish them from a failed query.
    pub async fn get_commits_by_hashes_fallible<C: ConnectionTrait>(
        &self,
        conn: &C,
        hashes: &[String],
    ) -> Result<Vec<mega_commit::Model>, MegaError> {
        let hashes = deduplicated_ids(hashes);
        let mut commits = Vec::new();
        for chunk in hashes.chunks(<BaseStorage as StorageConnector>::BATCH_CHUNK_SIZE) {
            commits.extend(
                mega_commit::Entity::find()
                    .filter(mega_commit::Column::CommitId.is_in(chunk))
                    .all(conn)
                    .await?,
            );
        }
        Ok(commits)
    }

    pub async fn get_tree_by_hash(
        &self,
        hash: &str,
    ) -> Result<Option<mega_tree::Model>, MegaError> {
        self.get_tree_by_hash_on(self.get_connection(), hash).await
    }

    pub async fn get_tree_by_hash_in_txn(
        &self,
        hash: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Option<mega_tree::Model>, MegaError> {
        self.get_tree_by_hash_on(txn, hash).await
    }

    async fn get_tree_by_hash_on<C: ConnectionTrait>(
        &self,
        conn: &C,
        hash: &str,
    ) -> Result<Option<mega_tree::Model>, MegaError> {
        Ok(mega_tree::Entity::find()
            .filter(mega_tree::Column::TreeId.eq(hash))
            .one(conn)
            .await?)
    }

    /// Walk `path` from `root_tree_hash`. `None` if a component is missing or
    /// is not a tree. `path == "/"` returns the root tree hash.
    pub async fn resolve_path_tree_hash_in_txn(
        &self,
        root_tree_hash: &str,
        path: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Option<String>, MegaError> {
        if path.is_empty() || path == "/" {
            return Ok(Some(root_tree_hash.to_owned()));
        }
        let Some(model) = self.get_tree_by_hash_in_txn(root_tree_hash, txn).await? else {
            return Ok(None);
        };
        let mut tree = Tree::from_mega_model(model);
        for component in path.split('/').filter(|c| !c.is_empty()) {
            let Some(item) = tree.tree_items.iter().find(|x| x.name == component) else {
                return Ok(None);
            };
            if item.mode != TreeItemMode::Tree {
                return Ok(None);
            }
            let Some(next) = self
                .get_tree_by_hash_in_txn(&item.id.to_string(), txn)
                .await?
            else {
                return Ok(None);
            };
            tree = Tree::from_mega_model(next);
        }
        Ok(Some(tree.id.to_string()))
    }

    /// Resolve a receive-pack creation path using the repository object algorithm.
    pub(crate) async fn resolve_path_tree_hash_in_txn_with_kind(
        &self,
        root_tree_hash: &str,
        path: &str,
        txn: &DatabaseTransaction,
        kind: HashKind,
    ) -> Result<Option<String>, MegaError> {
        ObjectHash::from_hex_for_kind(kind, root_tree_hash)
            .map_err(|_| MegaError::Other("invalid native root tree identity".into()))?;
        if path.is_empty() || path == "/" {
            return Ok(Some(root_tree_hash.to_owned()));
        }
        let Some(model) = self.get_tree_by_hash_in_txn(root_tree_hash, txn).await? else {
            return Ok(None);
        };
        let mut tree = tree_from_mega_model_with_kind(model, kind)?;
        for component in path.split('/').filter(|c| !c.is_empty()) {
            let Some(item) = tree.tree_items.iter().find(|x| x.name == component) else {
                return Ok(None);
            };
            if item.mode != TreeItemMode::Tree {
                return Ok(None);
            }
            let Some(next) = self
                .get_tree_by_hash_in_txn(&item.id.to_string(), txn)
                .await?
            else {
                return Ok(None);
            };
            tree = tree_from_mega_model_with_kind(next, kind)?;
        }
        Ok(Some(tree.id.to_string()))
    }

    /// Resolve requested directories by depth, retaining only the next frontier.
    /// Missing rows and parsed non-tree entries are ineligible; parse failures abort.
    pub(crate) async fn existing_path_trees_in_txn(
        &self,
        root_tree_hash: &str,
        paths: &[String],
        txn: &DatabaseTransaction,
    ) -> Result<HashSet<String>, MegaError> {
        let components: Vec<Vec<&str>> = paths
            .iter()
            .map(|path| path.split('/').filter(|part| !part.is_empty()).collect())
            .collect();
        let mut existing = HashSet::new();
        let mut frontier: HashMap<String, Vec<(usize, usize)>> = HashMap::new();
        for (index, path) in paths.iter().enumerate() {
            if path.is_empty() || path == "/" {
                existing.insert(path.clone());
            } else {
                frontier
                    .entry(root_tree_hash.to_owned())
                    .or_default()
                    .push((index, 0));
            }
        }
        let hash_kind = get_hash_kind();
        while !frontier.is_empty() {
            let mut hashes: Vec<String> = frontier.keys().cloned().collect();
            hashes.sort_unstable();
            let mut next: HashMap<String, Vec<(usize, usize)>> = HashMap::new();
            for chunk in hashes.chunks(<BaseStorage as StorageConnector>::BATCH_CHUNK_SIZE) {
                // Chunk before calling the helper: it collects every requested model.
                let models = self.get_trees_by_hashes_fallible(txn, chunk).await?;
                for model in models {
                    let Some(requests) = frontier.remove(&model.tree_id) else {
                        continue;
                    };
                    let id = ObjectHash::from_hex_for_kind(hash_kind, &model.tree_id).map_err(
                        |error| MegaError::Other(format!("invalid native tree hash: {error}")),
                    )?;
                    let tree = Tree::from_bytes(&model.sub_trees, id).map_err(|error| {
                        MegaError::Other(format!("invalid native tree data: {error}"))
                    })?;
                    for (index, depth) in requests {
                        let Some(component) = components[index].get(depth) else {
                            // The final directory's model was fetched and parsed too.
                            existing.insert(paths[index].clone());
                            continue;
                        };
                        if let Some(item) =
                            tree.tree_items.iter().find(|item| item.name == *component)
                            && item.mode == TreeItemMode::Tree
                        {
                            next.entry(item.id.to_string())
                                .or_default()
                                .push((index, depth + 1));
                        }
                    }
                }
            }
            // Missing models leave requests here, and are discarded as ineligible.
            frontier = next;
        }
        Ok(existing)
    }

    pub async fn get_trees_by_hashes(
        &self,
        hashes: Vec<String>,
    ) -> Result<Vec<mega_tree::Model>, MegaError> {
        Ok(mega_tree::Entity::find()
            .filter(mega_tree::Column::TreeId.is_in(hashes))
            .distinct()
            .all(self.get_connection())
            .await
            .unwrap())
    }

    /// Reads every stored tree in the requested set without converting a
    /// database failure into a panic. Missing ids are deliberately omitted so
    /// callers can distinguish them from a failed query.
    pub async fn get_trees_by_hashes_fallible<C: ConnectionTrait>(
        &self,
        conn: &C,
        hashes: &[String],
    ) -> Result<Vec<mega_tree::Model>, MegaError> {
        let hashes = deduplicated_ids(hashes);
        let mut trees = Vec::new();
        for chunk in hashes.chunks(<BaseStorage as StorageConnector>::BATCH_CHUNK_SIZE) {
            trees.extend(
                mega_tree::Entity::find()
                    .filter(mega_tree::Column::TreeId.is_in(chunk))
                    .all(conn)
                    .await?,
            );
        }
        Ok(trees)
    }

    pub async fn get_mega_blobs_by_hashes(
        &self,
        hashes: Vec<String>,
    ) -> Result<Vec<mega_blob::Model>, MegaError> {
        Ok(mega_blob::Entity::find()
            .filter(mega_blob::Column::BlobId.is_in(hashes))
            .all(self.get_connection())
            .await
            .unwrap())
    }

    /// MST/2 verified blob records (spec 08 §2, T03): keyed by git oid.
    pub async fn get_verified_blobs(
        &self,
        oids: Vec<String>,
    ) -> Result<HashMap<String, mst2_verified_object::Model>, MegaError> {
        if oids.is_empty() {
            return Ok(HashMap::new());
        }
        let connection = self.get_connection();
        let rows = if connection.get_database_backend() == sea_orm::DbBackend::Postgres {
            use sea_orm::{DbBackend, FromQueryResult, Statement};
            let scope = connection.query_one_raw(Statement::from_string(DbBackend::Postgres,
                "SELECT n.nspname AS schema FROM pg_catalog.pg_namespace n JOIN pg_catalog.pg_class c ON c.relnamespace=n.oid AND c.relname='mst2_verified_object' AND c.relkind='r' WHERE n.nspname=pg_catalog.current_schema() AND n.nspname NOT LIKE 'pg_temp_%'"))
                .await?.ok_or_else(|| MegaError::Other("actual verified blob relation is missing".into()))?;
            let schema: String = scope.try_get("", "schema")?;
            let relation = format!("\"{}\".mst2_verified_object", schema.replace('"', "\"\""));
            let oids = serde_json::to_string(&oids)
                .map_err(|error| MegaError::Other(error.to_string()))?;
            let sql = format!(
                "SELECT v.id,v.storage_domain,CASE WHEN pg_catalog.octet_length(v.git_oid) IN (40,64) THEN v.git_oid ELSE NULL END AS git_oid,v.object_kind,CASE WHEN pg_catalog.octet_length(v.raw_sha256)=32 THEN v.raw_sha256 ELSE NULL END AS raw_sha256,CASE WHEN v.size BETWEEN 0 AND {MST2_MAX_FILE_SIZE} THEN v.size ELSE NULL END AS size,CASE WHEN v.verification_version IN (1,{MST2_VERIFICATION_VERSION}) THEN v.verification_version ELSE NULL END AS verification_version,CASE WHEN v.state='VERIFIED' THEN v.state ELSE NULL END AS state,v.created_at FROM {relation} v WHERE v.storage_domain='git' AND v.object_kind='blob' AND v.git_oid IN (SELECT value FROM pg_catalog.jsonb_array_elements_text($1::jsonb))"
            );
            connection
                .query_all_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    sql,
                    [oids.into()],
                ))
                .await?
                .iter()
                .map(|row| {
                    mst2_verified_object::Model::from_query_result(row, "").map_err(|_| {
                        MegaError::ObjStorageInconsistent(
                            "invalid bounded MST/2 verified blob record".into(),
                        )
                    })
                })
                .collect::<Result<Vec<_>, _>>()?
        } else {
            mst2_verified_object::Entity::find()
                .filter(mst2_verified_object::Column::StorageDomain.eq("git"))
                .filter(mst2_verified_object::Column::ObjectKind.eq("blob"))
                .filter(mst2_verified_object::Column::GitOid.is_in(oids))
                .all(connection)
                .await?
        };
        for row in &rows {
            if row.state != "VERIFIED"
                || ![1, MST2_VERIFICATION_VERSION].contains(&row.verification_version)
                || !(0..=MST2_MAX_FILE_SIZE).contains(&row.size)
                || row.raw_sha256.len() != 32
            {
                return Err(MegaError::ObjStorageInconsistent(
                    "invalid MST/2 verified blob record".to_string(),
                ));
            }
        }
        // Generation 1 may have stripped header-like file bytes. Reverify
        // valid legacy rows from object storage before trusting their facts.
        Ok(rows
            .into_iter()
            .filter(|m| m.verification_version == MST2_VERIFICATION_VERSION)
            .map(|m| (m.git_oid.clone(), m))
            .collect())
    }

    /// Write-through verification: rows are only written after the content
    /// was fetched and hashed. Conflicts (concurrent verification of the same
    /// oid) keep current facts. Only valid generation-1 facts may be upgraded.
    pub async fn insert_verified_blobs(
        &self,
        rows: Vec<mst2_verified_object::ActiveModel>,
    ) -> Result<(), MegaError> {
        if rows.is_empty() {
            return Ok(());
        }
        for row in &rows {
            if row.state.try_as_ref().map(String::as_str) != Some("VERIFIED")
                || row.verification_version.try_as_ref() != Some(&MST2_VERIFICATION_VERSION)
                || !row
                    .size
                    .try_as_ref()
                    .is_some_and(|size| (0..=MST2_MAX_FILE_SIZE).contains(size))
                || !row
                    .raw_sha256
                    .try_as_ref()
                    .is_some_and(|digest| digest.len() == 32)
            {
                return Err(MegaError::ObjStorageInconsistent(
                    "invalid MST/2 verified blob write".to_string(),
                ));
            }
        }
        match mst2_verified_object::Entity::insert_many(rows)
            .on_conflict(
                OnConflict::columns([
                    mst2_verified_object::Column::StorageDomain,
                    mst2_verified_object::Column::GitOid,
                    mst2_verified_object::Column::ObjectKind,
                ])
                .update_columns([
                    mst2_verified_object::Column::RawSha256,
                    mst2_verified_object::Column::Size,
                    mst2_verified_object::Column::VerificationVersion,
                    mst2_verified_object::Column::CreatedAt,
                ])
                .action_and_where(
                    Expr::col((
                        mst2_verified_object::Entity,
                        mst2_verified_object::Column::VerificationVersion,
                    ))
                    .eq(1),
                )
                .action_and_where(
                    Expr::col((
                        mst2_verified_object::Entity,
                        mst2_verified_object::Column::State,
                    ))
                    .eq("VERIFIED"),
                )
                .action_and_where(
                    Expr::col((
                        mst2_verified_object::Entity,
                        mst2_verified_object::Column::Size,
                    ))
                    .between(0, MST2_MAX_FILE_SIZE),
                )
                .action_and_where(Expr::cust(
                    "length(\"mst2_verified_object\".\"raw_sha256\") = 32",
                ))
                .to_owned(),
            )
            .exec(self.get_connection())
            .await
        {
            // A skipped conditional conflict returns RecordNotInserted;
            // current-generation facts retain first-write-wins semantics.
            Ok(_) | Err(DbErr::RecordNotInserted) => Ok(()),
            Err(e) => Err(e.into()),
        }
    }

    /// Canonical publication namespace for a repository path: a leading
    /// slash, no trailing slash, root is `/`. Publication identities are
    /// keyed on this so `/p/` and `/p` never count as two namespaces.
    pub fn normalize_namespace(&self, path: &str) -> String {
        let trimmed = path.trim_matches('/');
        if trimmed.is_empty() {
            "/".to_string()
        } else {
            format!("/{trimmed}")
        }
    }

    /// Latest publication sequence for a namespace (0 when none yet).
    /// Reads committed state only; used by the snapshot resolve surface to
    /// report a durable `publication_sequence` instead of the provisional
    /// in-memory counter.
    pub async fn publication_sequence(&self, namespace: &str) -> Result<i64, MegaError> {
        let row = sea_orm::Statement::from_sql_and_values(
            self.get_connection().get_database_backend(),
            r#"SELECT COALESCE(MAX("sequence"), 0) FROM mst2_publication WHERE "namespace" = $1"#,
            [namespace.into()],
        );
        let result = self
            .get_connection()
            .query_one_raw(row)
            .await?
            .ok_or_else(|| MegaError::Other("publication sequence query returned no row".into()))?;
        Ok(result.try_get_by_index::<i64>(0)?)
    }

    pub async fn get_tag_by_name(&self, name: &str) -> Result<Option<mega_tag::Model>, MegaError> {
        let res = mega_tag::Entity::find()
            .filter(mega_tag::Column::TagName.eq(name.to_string()))
            .one(self.get_connection())
            .await?;
        Ok(res)
    }

    pub async fn get_tag_by_path_and_name(
        &self,
        path: &str,
        name: &str,
    ) -> Result<Option<mega_tag::Model>, MegaError> {
        let res = mega_tag::Entity::find()
            .filter(mega_tag::Column::Path.eq(path))
            .filter(mega_tag::Column::TagName.eq(name.to_string()))
            .one(self.get_connection())
            .await?;
        Ok(res)
    }

    pub async fn get_tag_by_path_and_name_in_txn(
        &self,
        path: &str,
        name: &str,
        txn: &DatabaseTransaction,
    ) -> Result<Option<mega_tag::Model>, MegaError> {
        let res = mega_tag::Entity::find()
            .filter(mega_tag::Column::Path.eq(path))
            .filter(mega_tag::Column::TagName.eq(name.to_string()))
            .one(txn)
            .await?;
        Ok(res)
    }

    pub async fn insert_tag(&self, tag: mega_tag::Model) -> Result<mega_tag::Model, MegaError> {
        let am: mega_tag::ActiveModel = tag.clone().into();
        mega_tag::Entity::insert(am)
            .exec(self.get_connection())
            .await?;
        let model = mega_tag::Entity::find()
            .filter(mega_tag::Column::TagId.eq(tag.tag_id.clone()))
            .one(self.get_connection())
            .await?;
        match model {
            Some(m) => Ok(m),
            None => Err(MegaError::Other("Failed to load inserted tag".to_string())),
        }
    }

    pub async fn insert_tag_in_txn(
        &self,
        tag: mega_tag::Model,
        txn: &DatabaseTransaction,
    ) -> Result<mega_tag::Model, MegaError> {
        let am: mega_tag::ActiveModel = tag.clone().into();
        mega_tag::Entity::insert(am).exec(txn).await?;
        let model = mega_tag::Entity::find()
            .filter(mega_tag::Column::TagId.eq(tag.tag_id.clone()))
            .one(txn)
            .await?;
        match model {
            Some(m) => Ok(m),
            None => Err(MegaError::Other("Failed to load inserted tag".to_string())),
        }
    }

    pub async fn delete_tag_by_name(&self, name: &str) -> Result<(), MegaError> {
        mega_tag::Entity::delete_many()
            .filter(mega_tag::Column::TagName.eq(name.to_string()))
            .exec(self.get_connection())
            .await?;
        Ok(())
    }

    pub async fn delete_tag_by_path_and_name(
        &self,
        path: &str,
        name: &str,
    ) -> Result<(), MegaError> {
        mega_tag::Entity::delete_many()
            .filter(mega_tag::Column::Path.eq(path))
            .filter(mega_tag::Column::TagName.eq(name.to_string()))
            .exec(self.get_connection())
            .await?;
        Ok(())
    }

    /// Paginated annotated tags stored in mega_tag table, filtered by `path`.
    pub async fn get_tags_by_page(
        &self,
        page: Pagination,
        path: &str,
    ) -> Result<(Vec<mega_tag::Model>, u64), MegaError> {
        let paginator = mega_tag::Entity::find()
            .filter(mega_tag::Column::Path.eq(path))
            .order_by_asc(mega_tag::Column::TagName)
            .paginate(self.get_connection(), page.per_page);
        let num_items = paginator.num_items().await?;
        Ok(paginator
            .fetch_page(page.page.saturating_sub(1))
            .await
            .map(|m| (m, num_items))?)
    }
}

fn last_wins_mega_filepaths(pairs: Vec<(String, String)>) -> Vec<(String, String)> {
    let mut map = HashMap::with_capacity(pairs.len());
    for (blob_id, file_path) in pairs {
        map.insert(blob_id, file_path);
    }
    map.into_iter().collect()
}

fn deduplicated_ids(ids: &[String]) -> Vec<String> {
    let mut unique = HashSet::with_capacity(ids.len());
    ids.iter()
        .filter(|id| unique.insert((*id).clone()))
        .cloned()
        .collect()
}

#[cfg(test)]
mod tests {
    use std::{
        str::FromStr,
        sync::{
            Arc,
            atomic::{AtomicUsize, Ordering},
        },
    };

    use sea_orm::{ActiveModelTrait, ConnectionTrait, TransactionTrait};

    use super::*;
    use crate::{
        common::utils::{MEGA_BRANCH_NAME, escape_like},
        jupiter::{
            migration::apply_migrations,
            storage::init::database_connection,
            tests::{test_db_config, test_db_connection, test_storage},
        },
    };

    async fn hp29_storage() -> (tempfile::TempDir, sea_orm::DatabaseConnection, MonoStorage) {
        let temp = tempfile::tempdir().unwrap();
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let storage = MonoStorage {
            base: BaseStorage::new(Arc::new(db.clone())),
        };
        (temp, db, storage)
    }

    async fn hp29_insert_commit_and_tree(
        db: &sea_orm::DatabaseConnection,
        commit_id: &str,
        tree_id: &str,
    ) {
        let now = chrono::Utc::now().naive_utc();
        mega_commit::ActiveModel {
            id: Set(1),
            commit_id: Set(commit_id.to_owned()),
            tree: Set(tree_id.to_owned()),
            parents_id: Set(serde_json::json!([])),
            author: Set(None),
            committer: Set(None),
            content: Set(None),
            created_at: Set(now),
            pack_id: Set(String::new()),
            pack_offset: Set(0),
        }
        .insert(db)
        .await
        .unwrap();
        mega_tree::ActiveModel {
            id: Set(1),
            tree_id: Set(tree_id.to_owned()),
            sub_trees: Set(Vec::new()),
            size: Set(0),
            created_at: Set(now),
            pack_id: Set(String::new()),
            pack_offset: Set(0),
            commit_id: Set(commit_id.to_owned()),
        }
        .insert(db)
        .await
        .unwrap();
    }

    fn hp29_ids(count: usize) -> Vec<String> {
        (0..count).map(|index| format!("{index:040x}")).collect()
    }

    #[tokio::test]
    async fn fallible_batch_reads_rows_then_query_error() {
        let (_temp, db, mono) = hp29_storage().await;
        let commit_id = "a".repeat(40);
        let tree_id = "b".repeat(40);
        hp29_insert_commit_and_tree(&db, &commit_id, &tree_id).await;

        let mut commit_ids = hp29_ids(2500);
        commit_ids.extend([commit_id.clone(), commit_id.clone(), "missing".to_owned()]);
        let mut tree_ids = hp29_ids(2500);
        tree_ids.extend([tree_id.clone(), tree_id.clone(), "missing".to_owned()]);
        let commits = mono
            .get_commits_by_hashes_fallible(&db, &commit_ids)
            .await
            .unwrap();
        assert_eq!(commits.len(), 1);
        assert_eq!(
            commits
                .iter()
                .map(|row| row.commit_id.clone())
                .collect::<HashSet<_>>(),
            HashSet::from([commit_id.clone()])
        );
        let trees = mono
            .get_trees_by_hashes_fallible(&db, &tree_ids)
            .await
            .unwrap();
        assert_eq!(trees.len(), 1);
        assert_eq!(
            trees
                .iter()
                .map(|row| row.tree_id.clone())
                .collect::<HashSet<_>>(),
            HashSet::from([tree_id.clone()])
        );

        let txn = db.begin().await.unwrap();
        assert_eq!(
            mono.get_commits_by_hashes_fallible(&txn, &commit_ids)
                .await
                .unwrap()
                .len(),
            1
        );
        assert_eq!(
            mono.get_trees_by_hashes_fallible(&txn, &tree_ids)
                .await
                .unwrap()
                .len(),
            1
        );
        txn.rollback().await.unwrap();

        db.execute_unprepared("ALTER TABLE mega_commit RENAME COLUMN tree TO hp29_gone")
            .await
            .unwrap();
        db.execute_unprepared("ALTER TABLE mega_tree RENAME COLUMN sub_trees TO hp29_gone")
            .await
            .unwrap();
        assert!(
            mono.get_commits_by_hashes_fallible(&db, std::slice::from_ref(&commit_id))
                .await
                .is_err()
        );
        assert!(
            mono.get_commits_by_hashes_fallible(&db, &commit_ids)
                .await
                .is_err()
        );
        assert!(
            mono.get_trees_by_hashes_fallible(&db, std::slice::from_ref(&tree_id))
                .await
                .is_err()
        );
        assert!(
            mono.get_trees_by_hashes_fallible(&db, &tree_ids)
                .await
                .is_err()
        );
    }

    #[tokio::test]
    async fn fallible_batch_reads_chunk_statement_count() {
        let temp = tempfile::tempdir().unwrap();
        let (config, _schema) = test_db_config(temp.path()).await;
        let counter = Arc::new(AtomicUsize::new(0));
        let callback_counter = counter.clone();
        let mut db = database_connection(&config).await.unwrap();
        db.set_metric_callback(move |_| {
            callback_counter.fetch_add(1, Ordering::Relaxed);
        });
        let mono = MonoStorage {
            base: BaseStorage::new(Arc::new(db.clone())),
        };

        for count in [0, 1, 1000, 1001, 2500] {
            let ids = hp29_ids(count);
            let expected = count.div_ceil(<BaseStorage as StorageConnector>::BATCH_CHUNK_SIZE);
            counter.store(0, Ordering::Relaxed);
            mono.get_commits_by_hashes_fallible(&db, &ids)
                .await
                .unwrap();
            assert_eq!(counter.load(Ordering::Relaxed), expected);
            counter.store(0, Ordering::Relaxed);
            mono.get_trees_by_hashes_fallible(&db, &ids).await.unwrap();
            assert_eq!(counter.load(Ordering::Relaxed), expected);
        }

        let mut ids = hp29_ids(1000);
        ids.push(ids[0].clone());
        counter.store(0, Ordering::Relaxed);
        mono.get_commits_by_hashes_fallible(&db, &ids)
            .await
            .unwrap();
        assert_eq!(counter.load(Ordering::Relaxed), 1);
        counter.store(0, Ordering::Relaxed);
        mono.get_trees_by_hashes_fallible(&db, &ids).await.unwrap();
        assert_eq!(counter.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn escape_like_covers_percent_underscore_backslash() {
        assert_eq!(escape_like("%"), r"\%");
        assert_eq!(escape_like("_"), r"\_");
        assert_eq!(escape_like(r"\"), r"\\");
        assert_eq!(escape_like(r"a%b_c\d"), r"a\%b\_c\\d");
    }

    async fn seed_root_ref(mono: &MonoStorage) -> mega_refs::Model {
        let model = mega_refs::Model::new(
            "/",
            MEGA_BRANCH_NAME.to_owned(),
            "a".repeat(40),
            "b".repeat(40),
            false,
        );
        mono.save_refs(model.clone(), None).await.unwrap();
        model
    }

    #[tokio::test]
    async fn batch_update_by_path_in_txn_updates_and_rolls_back() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let root = seed_root_ref(&mono).await;
        let original_commit = root.ref_commit_hash.clone();
        let original_tree = root.ref_tree_hash.clone();

        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        mono.batch_update_by_path_in_txn(
            &txn,
            vec![RefUpdateData {
                path: "/".into(),
                ref_name: MEGA_BRANCH_NAME.into(),
                commit_id: "c".repeat(40),
                tree_hash: "d".repeat(40),
            }],
        )
        .await
        .unwrap();

        // Uncommitted: outside the txn the old values remain visible.
        let outside = mono.get_main_ref("/").await.unwrap().unwrap();
        assert_eq!(outside.ref_commit_hash, original_commit);
        assert_eq!(outside.ref_tree_hash, original_tree);

        txn.rollback().await.unwrap();
        let after = mono.get_main_ref("/").await.unwrap().unwrap();
        assert_eq!(after.ref_commit_hash, original_commit);
        assert_eq!(after.ref_tree_hash, original_tree);
    }

    #[tokio::test]
    async fn batch_update_by_path_in_txn_errors_on_missing_row() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();

        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        let err = mono
            .batch_update_by_path_in_txn(
                &txn,
                vec![RefUpdateData {
                    path: "/does-not-exist".into(),
                    ref_name: MEGA_BRANCH_NAME.into(),
                    commit_id: "a".repeat(40),
                    tree_hash: "b".repeat(40),
                }],
            )
            .await
            .expect_err("missing row must not be skipped");
        assert!(
            matches!(err, MegaError::NotFound(_)),
            "expected NotFound, got {err:?}"
        );
        txn.rollback().await.unwrap();
    }

    #[tokio::test]
    async fn upsert_ref_by_path_in_txn_creates_and_updates() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();

        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        mono.upsert_ref_by_path_in_txn(
            &txn,
            RefUpdateData {
                path: "/new/path".into(),
                ref_name: MEGA_BRANCH_NAME.into(),
                commit_id: "c".repeat(40),
                tree_hash: "d".repeat(40),
            },
        )
        .await
        .unwrap();
        txn.commit().await.unwrap();

        let created = mono.get_main_ref("/new/path").await.unwrap().unwrap();
        assert_eq!(created.ref_commit_hash, "c".repeat(40));
        assert!(!created.is_cl);

        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        mono.upsert_ref_by_path_in_txn(
            &txn,
            RefUpdateData {
                path: "/new/path".into(),
                ref_name: MEGA_BRANCH_NAME.into(),
                commit_id: "e".repeat(40),
                tree_hash: "f".repeat(40),
            },
        )
        .await
        .unwrap();
        txn.commit().await.unwrap();

        let updated = mono.get_main_ref("/new/path").await.unwrap().unwrap();
        assert_eq!(updated.ref_commit_hash, "e".repeat(40));
        assert_eq!(updated.ref_tree_hash, "f".repeat(40));
    }

    #[tokio::test]
    async fn batch_update_matches_concurrent_for_existing_rows() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();

        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        mono.upsert_ref_by_path_in_txn(
            &txn,
            RefUpdateData {
                path: "/p".into(),
                ref_name: MEGA_BRANCH_NAME.into(),
                commit_id: "1".repeat(40),
                tree_hash: "2".repeat(40),
            },
        )
        .await
        .unwrap();
        txn.commit().await.unwrap();

        let updates = vec![RefUpdateData {
            path: "/p".into(),
            ref_name: MEGA_BRANCH_NAME.into(),
            commit_id: "3".repeat(40),
            tree_hash: "4".repeat(40),
        }];

        mono.batch_update_by_path_concurrent(updates.clone())
            .await
            .unwrap();
        let after_concurrent = mono.get_main_ref("/p").await.unwrap().unwrap();

        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        mono.upsert_ref_by_path_in_txn(
            &txn,
            RefUpdateData {
                path: "/p".into(),
                ref_name: MEGA_BRANCH_NAME.into(),
                commit_id: "1".repeat(40),
                tree_hash: "2".repeat(40),
            },
        )
        .await
        .unwrap();
        mono.batch_update_by_path_in_txn(&txn, updates)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        let after_txn = mono.get_main_ref("/p").await.unwrap().unwrap();

        assert_eq!(after_concurrent.ref_commit_hash, after_txn.ref_commit_hash);
        assert_eq!(after_concurrent.ref_tree_hash, after_txn.ref_tree_hash);
    }

    #[tokio::test]
    async fn cas_update_root_main_ref_net_zero_and_miss() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let root = seed_root_ref(&mono).await;

        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        let ok = mono
            .cas_update_root_main_ref_in_txn(
                &txn,
                Some(&root.ref_commit_hash),
                Some(&root.ref_tree_hash),
                &root.ref_commit_hash,
                &root.ref_tree_hash,
            )
            .await
            .unwrap();
        assert!(ok, "net-zero same-value CAS must write exactly once");
        let miss = mono
            .cas_update_root_main_ref_in_txn(
                &txn,
                Some(&"9".repeat(40)),
                Some(&root.ref_tree_hash),
                &"e".repeat(40),
                &"f".repeat(40),
            )
            .await
            .unwrap();
        assert!(!miss, "CAS miss must return false without a second write");
        txn.commit().await.unwrap();

        let after = mono.get_main_ref("/").await.unwrap().unwrap();
        assert_eq!(after.ref_commit_hash, root.ref_commit_hash);
        assert_eq!(after.ref_tree_hash, root.ref_tree_hash);
    }

    #[tokio::test]
    async fn upsert_ref_by_path_in_txn_survives_concurrent_creates() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();

        let left = mono.clone();
        let right = mono.clone();
        let (res_a, res_b) = tokio::join!(
            async {
                let conn = left.get_connection();
                let txn = conn.begin().await.unwrap();
                left.upsert_ref_by_path_in_txn(
                    &txn,
                    RefUpdateData {
                        path: "/race".into(),
                        ref_name: MEGA_BRANCH_NAME.into(),
                        commit_id: "a".repeat(40),
                        tree_hash: "b".repeat(40),
                    },
                )
                .await?;
                txn.commit().await.map_err(MegaError::from)?;
                Ok::<(), MegaError>(())
            },
            async {
                let conn = right.get_connection();
                let txn = conn.begin().await.unwrap();
                right
                    .upsert_ref_by_path_in_txn(
                        &txn,
                        RefUpdateData {
                            path: "/race".into(),
                            ref_name: MEGA_BRANCH_NAME.into(),
                            commit_id: "c".repeat(40),
                            tree_hash: "d".repeat(40),
                        },
                    )
                    .await?;
                txn.commit().await.map_err(MegaError::from)?;
                Ok::<(), MegaError>(())
            },
        );

        res_a.expect("left upsert must succeed");
        res_b.expect("right upsert must succeed");
        let row = mono.get_main_ref("/race").await.unwrap().unwrap();
        // One of the two tip pairs wins; either is fine as long as a single row remains.
        assert!(
            (row.ref_commit_hash == "a".repeat(40) && row.ref_tree_hash == "b".repeat(40))
                || (row.ref_commit_hash == "c".repeat(40) && row.ref_tree_hash == "d".repeat(40))
        );
        assert!(!row.is_cl);
    }

    #[tokio::test]
    async fn remove_none_cl_refs_in_txn_uses_component_boundary_and_escapes_like() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        for path in ["/", "/a", "/a/b", "/ab", "/a%x"] {
            mono.save_refs(
                mega_refs::Model::new(
                    path,
                    MEGA_BRANCH_NAME.to_owned(),
                    "a".repeat(40),
                    "b".repeat(40),
                    false,
                ),
                None,
            )
            .await
            .unwrap();
        }
        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        mono.remove_none_cl_refs_in_txn("/a", &txn).await.unwrap();
        txn.commit().await.unwrap();

        assert!(mono.get_main_ref("/a").await.unwrap().is_some());
        assert!(
            mono.get_main_ref("/a/b").await.unwrap().is_none(),
            "descendant /a/b must be removed"
        );
        assert!(
            mono.get_main_ref("/ab").await.unwrap().is_some(),
            "sibling-prefix /ab must remain"
        );
        assert!(
            mono.get_main_ref("/a%x").await.unwrap().is_some(),
            "unrelated path with LIKE metacharacter must remain"
        );
    }

    #[tokio::test]
    async fn tp09_tombstone_table_exists_after_migration() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        assert!(
            mono.get_tombstone("/never", MEGA_BRANCH_NAME)
                .await
                .unwrap()
                .is_none()
        );
        mono.upsert_tombstone(
            "/project/foo",
            MEGA_BRANCH_NAME,
            &"a".repeat(40),
            &"b".repeat(40),
        )
        .await
        .unwrap();
        let row = mono
            .get_tombstone("/project/foo", MEGA_BRANCH_NAME)
            .await
            .unwrap()
            .expect("tombstone");
        assert_eq!(row.last_commit_hash, "a".repeat(40));
        assert_eq!(mono.backfill_tombstones_fail_closed(), 0);
        let n = mono
            .backfill_tombstones_best_effort(&[(
                "/project/bar".into(),
                MEGA_BRANCH_NAME.into(),
                "c".repeat(40),
                "d".repeat(40),
            )])
            .await
            .unwrap();
        assert_eq!(n, 1);
    }

    #[tokio::test]
    async fn tp09_tombstone_prefix_query_uses_escape_like() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        for path in [
            "/project/my_lib/child",
            "/project/myXlib/child",
            "/project/my%lib/child",
        ] {
            mono.upsert_tombstone(path, MEGA_BRANCH_NAME, &"a".repeat(40), &"b".repeat(40))
                .await
                .unwrap();
        }
        let under = mono
            .list_tombstones_under_prefix("/project/my_lib")
            .await
            .unwrap();
        let paths: Vec<_> = under.iter().map(|t| t.path.as_str()).collect();
        assert_eq!(paths, vec!["/project/my_lib/child"]);
        assert!(
            !paths.contains(&"/project/myXlib/child"),
            "unescaped _ must not match myXlib/child"
        );
        assert!(
            !paths.contains(&"/project/my%lib/child"),
            "unescaped % must not match my%lib/child"
        );
    }

    #[tokio::test]
    async fn tp09_tombstone_and_delete_main_ref_is_atomic() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        mono.save_refs(
            mega_refs::Model::new(
                "/stale",
                MEGA_BRANCH_NAME.to_owned(),
                "s".repeat(40),
                "t".repeat(40),
                false,
            ),
            None,
        )
        .await
        .unwrap();
        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        assert!(
            mono.tombstone_and_delete_main_ref_in_txn("/stale", &txn)
                .await
                .unwrap()
        );
        txn.rollback().await.unwrap();
        assert!(mono.get_main_ref("/stale").await.unwrap().is_some());
        assert!(
            mono.get_tombstone("/stale", MEGA_BRANCH_NAME)
                .await
                .unwrap()
                .is_none()
        );

        let txn = conn.begin().await.unwrap();
        mono.tombstone_and_delete_main_ref_in_txn("/stale", &txn)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        assert!(mono.get_main_ref("/stale").await.unwrap().is_none());
        let tomb = mono
            .get_tombstone("/stale", MEGA_BRANCH_NAME)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(tomb.last_commit_hash, "s".repeat(40));
    }

    fn blob_item(name: &str, hex: &str) -> git_internal::internal::object::tree::TreeItem {
        git_internal::internal::object::tree::TreeItem::new(
            TreeItemMode::Blob,
            ObjectHash::from_str(hex).unwrap(),
            name.to_string(),
        )
    }

    async fn insert_mega_blob(mono: &MonoStorage, blob_id: &str, file_path: &str) {
        use crate::common::utils::generate_id;
        mega_blob::ActiveModel {
            id: Set(generate_id()),
            blob_id: Set(blob_id.to_owned()),
            name: Set("f".into()),
            size: Set(0),
            created_at: Set(chrono::Utc::now().naive_utc()),
            pack_id: Set(String::new()),
            file_path: Set(file_path.to_owned()),
            pack_offset: Set(0),
            is_delta_in_pack: Set(false),
            commit_id: Set(String::new()),
        }
        .insert(mono.get_connection())
        .await
        .unwrap();
    }

    async fn mega_filepath_of(mono: &MonoStorage, blob_id: &str) -> Option<String> {
        mega_blob::Entity::find()
            .filter(mega_blob::Column::BlobId.eq(blob_id))
            .one(mono.get_connection())
            .await
            .unwrap()
            .map(|m| m.file_path)
    }

    #[tokio::test]
    async fn update_blob_filepaths_empty_is_noop() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        storage
            .mono_storage()
            .update_blob_filepaths(vec![])
            .await
            .unwrap();
    }

    #[tokio::test]
    async fn update_blob_filepaths_sets_multiple_paths() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        insert_mega_blob(&mono, "aaa", "").await;
        insert_mega_blob(&mono, "bbb", "").await;
        mono.update_blob_filepaths(vec![
            ("aaa".into(), "Cargo.toml".into()),
            ("bbb".into(), "src/lib.rs".into()),
        ])
        .await
        .unwrap();
        assert_eq!(
            mega_filepath_of(&mono, "aaa").await.as_deref(),
            Some("Cargo.toml")
        );
        assert_eq!(
            mega_filepath_of(&mono, "bbb").await.as_deref(),
            Some("src/lib.rs")
        );
    }

    #[tokio::test]
    async fn update_blob_filepaths_duplicate_keeps_last_path() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        insert_mega_blob(&mono, "dup", "old").await;
        mono.update_blob_filepaths(vec![
            ("dup".into(), "first.rs".into()),
            ("dup".into(), "last.rs".into()),
        ])
        .await
        .unwrap();
        assert_eq!(
            mega_filepath_of(&mono, "dup").await.as_deref(),
            Some("last.rs")
        );
    }

    #[tokio::test]
    async fn update_blob_filepaths_ignores_missing_id() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        storage
            .mono_storage()
            .update_blob_filepaths(vec![("missing".into(), "nope.rs".into())])
            .await
            .unwrap();
        assert!(
            mega_filepath_of(&storage.mono_storage(), "missing")
                .await
                .is_none()
        );
    }

    #[tokio::test]
    async fn tp13_blob_paths_unique_and_queue_cas() {
        use crate::jupiter::storage::blob_path_index::BlobPathIndexMode;

        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let blob = "b".repeat(40);
        let path = "/a/foo.txt";

        assert!(
            mono.upsert_blob_path(&blob, path, BlobPathIndexMode::Queue { push_id: 6 })
                .await
                .unwrap()
        );
        assert!(
            !mono
                .upsert_blob_path(&blob, path, BlobPathIndexMode::Queue { push_id: 5 })
                .await
                .unwrap(),
            "older queue id must not overwrite"
        );
        let rows = mono.list_blob_paths().await.unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].indexed_push_id, Some(6));

        assert!(
            !mono
                .upsert_blob_path(&blob, path, BlobPathIndexMode::Review)
                .await
                .unwrap(),
            "review must not punch through a queue watermark"
        );
        let rows = mono.list_blob_paths().await.unwrap();
        assert_eq!(rows[0].indexed_push_id, Some(6));
    }

    #[tokio::test]
    async fn tp13_review_only_writes_null_watermark() {
        use crate::jupiter::storage::blob_path_index::BlobPathIndexMode;

        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let blob = "c".repeat(40);
        let path = "/r/file.txt";
        assert!(
            mono.upsert_blob_path(&blob, path, BlobPathIndexMode::Review)
                .await
                .unwrap()
        );
        let rows = mono.list_blob_paths().await.unwrap();
        assert_eq!(rows.len(), 1);
        assert!(rows[0].indexed_push_id.is_none());
        assert!(
            mono.upsert_blob_path(&blob, path, BlobPathIndexMode::Queue { push_id: 3 })
                .await
                .unwrap()
        );
        assert_eq!(
            mono.list_blob_paths().await.unwrap()[0].indexed_push_id,
            Some(3)
        );
    }

    #[tokio::test]
    async fn tp13_nested_watermark_and_multipath_delete() {
        use crate::jupiter::storage::blob_path_index::{BlobPathAppearance, BlobPathIndexMode};

        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let shared = "d".repeat(40);

        mono.apply_blob_path_index(
            &[BlobPathAppearance {
                blob_id: shared.clone(),
                path: "/a/b/x.txt".into(),
            }],
            "/a/b",
            BlobPathIndexMode::Queue { push_id: 6 },
        )
        .await
        .unwrap();

        // Same blob also appears at `/a` — two appearance pairs must coexist.
        mono.apply_blob_path_index(
            &[
                BlobPathAppearance {
                    blob_id: shared.clone(),
                    path: "/a/x.txt".into(),
                },
                BlobPathAppearance {
                    blob_id: shared.clone(),
                    path: "/a/b/x.txt".into(),
                },
            ],
            "/a",
            BlobPathIndexMode::Queue { push_id: 5 },
        )
        .await
        .unwrap();

        let rows = mono.list_blob_paths().await.unwrap();
        assert_eq!(
            rows.iter().filter(|r| r.blob_id == shared).count(),
            2,
            "same blob at /a and /a/b must keep two appearance rows"
        );
        let nested = rows
            .iter()
            .find(|r| r.path == "/a/b/x.txt")
            .expect("nested");
        let parent = rows.iter().find(|r| r.path == "/a/x.txt").expect("parent");
        assert_eq!(nested.indexed_push_id, Some(6));
        assert_eq!(parent.indexed_push_id, Some(5));

        mono.apply_blob_path_index(&[], "/a/b", BlobPathIndexMode::Queue { push_id: 7 })
            .await
            .unwrap();
        let rows = mono.list_blob_paths().await.unwrap();
        assert!(
            rows.iter()
                .any(|r| r.blob_id == shared && r.path == "/a/x.txt"),
            "delete /a/b must not drop the /a appearance of the same blob"
        );
        assert!(
            !rows.iter().any(|r| r.path == "/a/b/x.txt"),
            "deleted subtree appearance gone"
        );
    }

    #[tokio::test]
    async fn tp13_stale_reinsert_then_compensate_converges() {
        use crate::jupiter::storage::blob_path_index::{BlobPathAppearance, BlobPathIndexMode};

        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let live = "1".repeat(40);
        let stale = "2".repeat(40);
        let live_tree = Tree::from_tree_items(vec![blob_item("live.txt", &live)]).unwrap();
        let commit = ObjectHash::from_str("a".repeat(40).as_str()).unwrap();
        mono.save_mega_trees(vec![live_tree.clone()], commit, None)
            .await
            .unwrap();
        seed_root_ref_tree(&mono, &commit.to_string(), &live_tree.id.to_string()).await;

        insert_mega_blob(&mono, &live, "").await;
        mono.apply_blob_path_index(
            &[BlobPathAppearance {
                blob_id: live.clone(),
                path: "/live.txt".into(),
            }],
            "/",
            BlobPathIndexMode::Queue { push_id: 10 },
        )
        .await
        .unwrap();
        // Lagging task re-inserts a deleted appearance (known limitation).
        assert!(
            mono.upsert_blob_path(&stale, "/gone.txt", BlobPathIndexMode::Queue { push_id: 1 })
                .await
                .unwrap()
        );
        assert_eq!(mono.list_blob_paths().await.unwrap().len(), 2);

        let stats = mono.compensate_blob_paths().await.unwrap();
        assert!(stats.deleted >= 1);
        let rows = mono.list_blob_paths().await.unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].path, "/live.txt");
        assert_eq!(
            mono.latest_blob_display_path(&live).await.unwrap().unwrap(),
            "/live.txt"
        );
    }

    async fn seed_root_ref_tree(mono: &MonoStorage, commit: &str, tree: &str) {
        let model = mega_refs::Model::new(
            "/",
            MEGA_BRANCH_NAME.to_owned(),
            commit.to_owned(),
            tree.to_owned(),
            false,
        );
        mono.save_refs(model, None).await.unwrap();
    }

    #[tokio::test]
    async fn tp13_later_same_path_done_skips_older_task() {
        use sea_orm::IntoActiveModel;

        use crate::{
            callisto::sea_orm_active_enums::PushQueueKindEnum,
            jupiter::storage::{
                blob_path_index::BlobPathIndexMode,
                push_queue_storage::{EnqueueOutcome, EnqueueParams},
            },
        };

        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let pq = storage.push_queue_storage();
        let blob = "3".repeat(40);
        let tree = Tree::from_tree_items(vec![blob_item("f.txt", &blob)]).unwrap();
        let commit = ObjectHash::from_str("b".repeat(40).as_str()).unwrap();
        mono.save_mega_trees(vec![tree.clone()], commit, None)
            .await
            .unwrap();
        let model = mega_refs::Model::new(
            "/p",
            MEGA_BRANCH_NAME.to_owned(),
            commit.to_string(),
            tree.id.to_string(),
            false,
        );
        mono.save_refs(model, None).await.unwrap();

        let EnqueueOutcome::Inserted { id: older } = pq
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "old",
                path: "/p",
                old_id: &"0".repeat(40),
                new_id: &"1".repeat(40),
                requester: None,
                payload: serde_json::json!({}),
            })
            .await
            .unwrap()
        else {
            panic!("older");
        };
        // One active push per path: terminalize the older row so the later
        // same-path enqueue can insert.
        let older_row = crate::callisto::push_queue::Entity::find_by_id(older)
            .one(mono.get_connection())
            .await
            .unwrap()
            .unwrap();
        let mut older_am = older_row.into_active_model();
        older_am.status = Set(crate::callisto::sea_orm_active_enums::PushQueueStatusEnum::Failed);
        older_am.update(mono.get_connection()).await.unwrap();

        let EnqueueOutcome::Inserted { id: newer } = pq
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "new",
                path: "/p",
                old_id: &"1".repeat(40),
                new_id: &"2".repeat(40),
                requester: None,
                payload: serde_json::json!({}),
            })
            .await
            .unwrap()
        else {
            panic!("newer");
        };
        let row = crate::callisto::push_queue::Entity::find_by_id(newer)
            .one(mono.get_connection())
            .await
            .unwrap()
            .unwrap();
        let mut am = row.into_active_model();
        am.status = Set(crate::callisto::sea_orm_active_enums::PushQueueStatusEnum::Done);
        am.update(mono.get_connection()).await.unwrap();

        let stats = mono
            .index_tree_blob_paths(
                &tree.id.to_string(),
                "/p",
                BlobPathIndexMode::Queue { push_id: older },
            )
            .await
            .unwrap();
        assert!(stats.skipped);
        assert!(mono.list_blob_paths().await.unwrap().is_empty());

        let stats = mono
            .index_tree_blob_paths(
                &tree.id.to_string(),
                "/p",
                BlobPathIndexMode::Queue { push_id: newer },
            )
            .await
            .unwrap();
        assert!(!stats.skipped);
        let rows = mono.list_blob_paths().await.unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].path, "/p/f.txt");
        assert_eq!(rows[0].indexed_push_id, Some(newer));
    }

    fn tree_item_tree(name: &str, tree: &Tree) -> git_internal::internal::object::tree::TreeItem {
        git_internal::internal::object::tree::TreeItem::new(
            TreeItemMode::Tree,
            tree.id,
            name.to_string(),
        )
    }

    async fn save_main_ref(
        mono: &MonoStorage,
        path: &str,
        commit: &Commit,
        tree: &Tree,
        is_cl: bool,
    ) {
        mono.save_refs(
            mega_refs::Model::new(
                path,
                MEGA_BRANCH_NAME.to_owned(),
                commit.id.to_string(),
                tree.id.to_string(),
                is_cl,
            ),
            None,
        )
        .await
        .unwrap();
    }

    #[tokio::test]
    async fn descendant_main_refs_component_boundary_escape_and_self_exclude() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        for path in [
            "/",
            "/project",
            "/project/foo",
            "/project/foobar",
            "/project/my_lib",
            "/project/myXlib",
        ] {
            mono.save_refs(
                mega_refs::Model::new(
                    path,
                    MEGA_BRANCH_NAME.to_owned(),
                    "a".repeat(40),
                    "b".repeat(40),
                    false,
                ),
                None,
            )
            .await
            .unwrap();
        }
        mono.save_refs(
            mega_refs::Model::new(
                "/project/foo",
                "refs/tags/v1".to_owned(),
                "c".repeat(40),
                "d".repeat(40),
                false,
            ),
            None,
        )
        .await
        .unwrap();
        mono.save_refs(
            mega_refs::Model::new(
                "/project/foo/cl",
                MEGA_BRANCH_NAME.to_owned(),
                "e".repeat(40),
                "f".repeat(40),
                true,
            ),
            None,
        )
        .await
        .unwrap();

        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        let under_project = mono.descendant_main_refs("/project", &txn).await.unwrap();
        let paths: Vec<_> = under_project.iter().map(|r| r.path.as_str()).collect();
        assert!(paths.contains(&"/project/foo"));
        assert!(paths.contains(&"/project/foobar"));
        assert!(paths.contains(&"/project/my_lib"));
        assert!(paths.contains(&"/project/myXlib"));
        assert!(!paths.contains(&"/project"));
        assert!(!paths.contains(&"/"));

        let under_foo = mono
            .descendant_main_refs("/project/foo", &txn)
            .await
            .unwrap();
        assert!(
            under_foo.is_empty(),
            "is_cl descendant and tags must be excluded: {under_foo:?}"
        );

        let under_lib = mono
            .descendant_main_refs("/project/my_lib", &txn)
            .await
            .unwrap();
        assert!(
            under_lib.is_empty(),
            "LIKE '_' must not match /project/myXlib"
        );

        let under_root = mono.descendant_main_refs("/", &txn).await.unwrap();
        assert!(!under_root.iter().any(|r| r.path == "/"));
        txn.commit().await.unwrap();
    }

    #[tokio::test]
    async fn advance_descendant_refs_four_outcomes_prune_and_isolation() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();

        let leaf_eq = Tree::from_tree_items(vec![blob_item(
            "same.txt",
            "1111111111111111111111111111111111111111",
        )])
        .unwrap();
        let leaf_old = Tree::from_tree_items(vec![blob_item(
            "old.txt",
            "2222222222222222222222222222222222222222",
        )])
        .unwrap();
        let leaf_new = Tree::from_tree_items(vec![blob_item(
            "new.txt",
            "3333333333333333333333333333333333333333",
        )])
        .unwrap();
        let gone = Tree::from_tree_items(vec![blob_item(
            "gone.txt",
            "4444444444444444444444444444444444444444",
        )])
        .unwrap();
        let file_was_dir = Tree::from_tree_items(vec![blob_item(
            "wasdir.txt",
            "5555555555555555555555555555555555555555",
        )])
        .unwrap();
        let deep = Tree::from_tree_items(vec![blob_item(
            "deep.txt",
            "6666666666666666666666666666666666666666",
        )])
        .unwrap();
        let mid = Tree::from_tree_items(vec![tree_item_tree("c", &deep)]).unwrap();

        let old_p = Tree::from_tree_items(vec![
            tree_item_tree("eq", &leaf_eq),
            tree_item_tree("chg", &leaf_old),
            tree_item_tree("gone", &gone),
            tree_item_tree("file", &file_was_dir),
            tree_item_tree("mid", &mid),
        ])
        .unwrap();
        let new_p = Tree::from_tree_items(vec![
            tree_item_tree("eq", &leaf_eq),
            tree_item_tree("chg", &leaf_new),
            blob_item("file", "7777777777777777777777777777777777777777"),
            tree_item_tree("mid", &mid),
            blob_item("extra.txt", "8888888888888888888888888888888888888888"),
        ])
        .unwrap();

        let dummy = ObjectHash::from_str(&"9".repeat(40)).unwrap();
        mono.save_mega_trees(
            vec![
                leaf_eq.clone(),
                leaf_old.clone(),
                leaf_new.clone(),
                gone.clone(),
                file_was_dir.clone(),
                deep.clone(),
                mid.clone(),
                old_p.clone(),
                new_p.clone(),
            ],
            dummy,
            None,
        )
        .await
        .unwrap();

        let c_eq = Commit::from_tree_id(leaf_eq.id, vec![], "eq");
        let c_chg = Commit::from_tree_id(leaf_old.id, vec![], "chg");
        let c_gone = Commit::from_tree_id(gone.id, vec![], "gone");
        let c_file = Commit::from_tree_id(file_was_dir.id, vec![], "file");
        let c_mid = Commit::from_tree_id(mid.id, vec![], "mid");
        let c_deep = Commit::from_tree_id(deep.id, vec![], "deep");
        let c_p = Commit::from_tree_id(old_p.id, vec![], "p");
        let c_sib = Commit::from_tree_id(leaf_eq.id, vec![], "sib");
        mono.save_mega_commits(
            vec![
                c_eq.clone(),
                c_chg.clone(),
                c_gone.clone(),
                c_file.clone(),
                c_mid.clone(),
                c_deep.clone(),
                c_p.clone(),
                c_sib.clone(),
            ],
            None,
        )
        .await
        .unwrap();

        save_main_ref(&mono, "/project", &c_p, &old_p, false).await;
        save_main_ref(&mono, "/project/eq", &c_eq, &leaf_eq, false).await;
        save_main_ref(&mono, "/project/chg", &c_chg, &leaf_old, false).await;
        save_main_ref(&mono, "/project/gone", &c_gone, &gone, false).await;
        save_main_ref(&mono, "/project/file", &c_file, &file_was_dir, false).await;
        save_main_ref(&mono, "/project/mid", &c_mid, &mid, false).await;
        save_main_ref(&mono, "/project/mid/c", &c_deep, &deep, false).await;
        save_main_ref(&mono, "/projectX", &c_sib, &leaf_eq, false).await;
        mono.save_refs(
            mega_refs::Model::new(
                "/project/chg",
                "refs/tags/keep".to_owned(),
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".into(),
                "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb".into(),
                false,
            ),
            None,
        )
        .await
        .unwrap();
        save_main_ref(&mono, "/project/cl-only", &c_eq, &leaf_eq, true).await;

        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        mono.advance_descendant_refs(
            "/project",
            &new_p.id.to_string(),
            Some(&old_p.id.to_string()),
            &txn,
        )
        .await
        .unwrap();
        txn.commit().await.unwrap();

        let eq = mono.get_main_ref("/project/eq").await.unwrap().unwrap();
        assert_eq!(eq.ref_commit_hash, c_eq.id.to_string(), "unchanged skip");
        assert_eq!(eq.ref_tree_hash, leaf_eq.id.to_string());

        let chg = mono.get_main_ref("/project/chg").await.unwrap().unwrap();
        assert_eq!(chg.ref_tree_hash, leaf_new.id.to_string());
        assert_ne!(chg.ref_commit_hash, c_chg.id.to_string());
        let cont = mono
            .get_commit_by_hash(&chg.ref_commit_hash)
            .await
            .unwrap()
            .unwrap();
        let parents: Vec<String> = serde_json::from_value(cont.parents_id).unwrap();
        assert_eq!(parents, vec![c_chg.id.to_string()]);

        assert!(mono.get_main_ref("/project/gone").await.unwrap().is_none());
        let tomb = mono
            .get_tombstone("/project/gone", MEGA_BRANCH_NAME)
            .await
            .unwrap()
            .expect("tombstone for deleted dir");
        assert_eq!(tomb.last_commit_hash, c_gone.id.to_string());

        assert!(
            mono.get_main_ref("/project/file").await.unwrap().is_none(),
            "directory replaced by blob must delete, not write blob hash"
        );
        assert!(
            mono.get_tombstone("/project/file", MEGA_BRANCH_NAME)
                .await
                .unwrap()
                .is_some()
        );

        let mid_row = mono.get_main_ref("/project/mid").await.unwrap().unwrap();
        assert_eq!(mid_row.ref_commit_hash, c_mid.id.to_string(), "prune skip");
        let deep_row = mono.get_main_ref("/project/mid/c").await.unwrap().unwrap();
        assert_eq!(
            deep_row.ref_commit_hash,
            c_deep.id.to_string(),
            "deeper candidate skipped after same-layer prune"
        );

        let sib = mono.get_main_ref("/projectX").await.unwrap().unwrap();
        assert_eq!(sib.ref_commit_hash, c_sib.id.to_string());

        let tag = mono
            .get_ref_by_name("refs/tags/keep")
            .await
            .unwrap()
            .unwrap();
        assert_eq!(tag.ref_commit_hash, "a".repeat(40));

        let cl = mono.get_main_ref("/project/cl-only");
        // is_cl rows are not main refs via get_main_ref (RefName=main AND we saved is_cl)
        // get_main_ref does not filter is_cl — it will find the is_cl row if RefName is main.
        let cl_row = cl.await.unwrap();
        assert!(cl_row.is_some(), "is_cl descendant must be untouched");
        assert_eq!(cl_row.unwrap().ref_commit_hash, c_eq.id.to_string());
    }

    #[tokio::test]
    async fn native_push_hash_advance_descendants_uses_configured_kind() {
        use git_internal::hash::{HashKind, get_hash_kind, set_hash_kind_for_test};

        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let child = Tree::from_tree_items(vec![blob_item(
            "x.txt",
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        )])
        .unwrap();
        let child_new = Tree::from_tree_items(vec![
            blob_item("x.txt", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
            blob_item("y.txt", "cccccccccccccccccccccccccccccccccccccccc"),
        ])
        .unwrap();
        let old_root = Tree::from_tree_items(vec![tree_item_tree("child", &child)]).unwrap();
        let new_root = Tree::from_tree_items(vec![
            tree_item_tree("child", &child_new),
            blob_item("root.txt", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"),
        ])
        .unwrap();
        let dummy = ObjectHash::from_str(&"1".repeat(40)).unwrap();
        mono.save_mega_trees(
            vec![
                child.clone(),
                child_new.clone(),
                old_root.clone(),
                new_root.clone(),
            ],
            dummy,
            None,
        )
        .await
        .unwrap();
        let c_child = Commit::from_tree_id(child.id, vec![], "child");
        let c_root = Commit::from_tree_id(old_root.id, vec![], "root");
        mono.save_mega_commits(vec![c_child.clone(), c_root.clone()], None)
            .await
            .unwrap();
        save_main_ref(&mono, "/", &c_root, &old_root, false).await;
        save_main_ref(&mono, "/child", &c_child, &child, false).await;

        // The repository is configured for SHA-1 while the thread-local kind is
        // the opposing algorithm: the continuation commit must still be a SHA-1
        // object that parses under the configured kind.
        let _tls = set_hash_kind_for_test(HashKind::Sha256);
        assert_eq!(get_hash_kind(), HashKind::Sha256);

        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        mono.advance_descendant_refs_with(
            "/",
            &new_root.id.to_string(),
            Some(&old_root.id.to_string()),
            &txn,
            HashKind::Sha1,
            DescendantCommitStyle::Legacy,
        )
        .await
        .unwrap();
        txn.commit().await.unwrap();

        let advanced = mono.get_main_ref("/child").await.unwrap().unwrap();
        assert_ne!(advanced.ref_commit_hash, c_child.id.to_string());
        assert_eq!(
            advanced.ref_commit_hash.len(),
            40,
            "FIX16_DESCENDANT_WIDTH: continuation commit must keep the configured kind"
        );
        assert_eq!(
            ObjectHash::from_hex_for_kind(HashKind::Sha1, &advanced.ref_commit_hash)
                .expect("FIX16_DESCENDANT_KIND")
                .kind(),
            HashKind::Sha1
        );
        assert_eq!(advanced.ref_tree_hash, child_new.id.to_string());
        let landed = mono
            .get_commit_by_hash(&advanced.ref_commit_hash)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(landed.tree, child_new.id.to_string());
        assert_eq!(
            landed.parents_id,
            serde_json::json!([c_child.id.to_string()]),
            "FIX16_AC5: continuation commit keeps the original trunk/descendant edge"
        );
        assert!(
            landed
                .author
                .as_deref()
                .is_some_and(|author| author.contains("mega")),
            "FIX16_AC3: continuation author follows the existing tip rule"
        );
        assert_eq!(
            get_hash_kind(),
            HashKind::Sha256,
            "FIX16 descendant advance must not mutate the thread-local kind"
        );
    }

    #[tokio::test]
    async fn advance_descendant_refs_root_does_not_self_parent() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let child = Tree::from_tree_items(vec![blob_item(
            "x.txt",
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        )])
        .unwrap();
        let old_root = Tree::from_tree_items(vec![tree_item_tree("child", &child)]).unwrap();
        let new_root = Tree::from_tree_items(vec![
            tree_item_tree("child", &child),
            blob_item("root.txt", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"),
        ])
        .unwrap();
        let dummy = ObjectHash::from_str(&"1".repeat(40)).unwrap();
        mono.save_mega_trees(
            vec![child.clone(), old_root.clone(), new_root.clone()],
            dummy,
            None,
        )
        .await
        .unwrap();
        let c_child = Commit::from_tree_id(child.id, vec![], "child");
        let c_root = Commit::from_tree_id(old_root.id, vec![], "root");
        mono.save_mega_commits(vec![c_child.clone(), c_root.clone()], None)
            .await
            .unwrap();
        save_main_ref(&mono, "/", &c_root, &old_root, false).await;
        save_main_ref(&mono, "/child", &c_child, &child, false).await;

        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        mono.advance_descendant_refs(
            "/",
            &new_root.id.to_string(),
            Some(&old_root.id.to_string()),
            &txn,
        )
        .await
        .unwrap();
        txn.commit().await.unwrap();

        let root = mono.get_main_ref("/").await.unwrap().unwrap();
        assert_eq!(
            root.ref_commit_hash,
            c_root.id.to_string(),
            "root must not continue itself"
        );
        let child_row = mono.get_main_ref("/child").await.unwrap().unwrap();
        assert_eq!(child_row.ref_commit_hash, c_child.id.to_string());
    }

    #[tokio::test]
    async fn mst2_publication_records_atomically_with_its_transaction() {
        use crate::callisto::{mst2_publication, mst2_publication_outbox};
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();

        // Rollback ⇒ nothing visible: the receipt commits only with the
        // ref CAS in the same transaction (spec 09 §1).
        let txn = mono.get_connection().begin().await.unwrap();
        mono.record_test_publication_in_txn(&txn, "op-roll", "/", "", "aaa", "trunk_push")
            .await
            .unwrap();
        txn.rollback().await.unwrap();
        assert_eq!(mono.publication_sequence("/").await.unwrap(), 0);
        assert!(
            mst2_publication::Entity::find()
                .filter(mst2_publication::Column::OperationId.eq("op-roll"))
                .one(mono.get_connection())
                .await
                .unwrap()
                .is_none(),
            "rolled-back publication must leave no receipt"
        );

        // Committed publications advance a single monotonic sequence and
        // append exactly one outbox row each.
        for (op, old, new) in [("op-1", "", "a1"), ("op-2", "a1", "a2")] {
            let txn = mono.get_connection().begin().await.unwrap();
            let seq = mono
                .record_test_publication_in_txn(&txn, op, "/", old, new, "trunk_push")
                .await
                .unwrap();
            txn.commit().await.unwrap();
            assert_eq!(seq, if op == "op-1" { 1 } else { 2 });
        }
        assert_eq!(mono.publication_sequence("/").await.unwrap(), 2);
        assert_eq!(
            mst2_publication_outbox::Entity::find()
                .count(mono.get_connection())
                .await
                .unwrap(),
            2
        );

        // Replay of a committed operation returns the original sequence and
        // adds nothing (PUB-11) — the push retry path depends on this.
        let txn = mono.get_connection().begin().await.unwrap();
        let again = mono
            .record_test_publication_in_txn(&txn, "op-1", "/", "", "a1", "trunk_push")
            .await
            .unwrap();
        txn.commit().await.unwrap();
        assert_eq!(again, 1, "replay must not re-advance the sequence");
        assert_eq!(mono.publication_sequence("/").await.unwrap(), 2);
        assert_eq!(
            mst2_publication_outbox::Entity::find()
                .count(mono.get_connection())
                .await
                .unwrap(),
            2
        );

        // Distinct namespaces keep independent sequences.
        let txn = mono.get_connection().begin().await.unwrap();
        let other = mono
            .record_test_publication_in_txn(&txn, "op-child", "/child", "", "c1", "trunk_push")
            .await
            .unwrap();
        txn.commit().await.unwrap();
        assert_eq!(other, 1);
        assert_eq!(mono.publication_sequence("/").await.unwrap(), 2);
    }

    #[tokio::test]
    async fn mst2_publication_cross_namespace_conflict_is_refused() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        // The same push operation id under a different namespace is not a
        // replay: refuse rather than silently double-bind the id (the
        // reviewer's P3.1 — a silent no-op left /b's counter at 0 forever).
        let txn = mono.get_connection().begin().await.unwrap();
        mono.record_test_publication_in_txn(&txn, "shared-op", "/", "", "a1", "trunk_push")
            .await
            .unwrap();
        txn.commit().await.unwrap();
        let txn = mono.get_connection().begin().await.unwrap();
        let err = mono
            .record_test_publication_in_txn(&txn, "shared-op", "/b", "", "a1", "trunk_push")
            .await;
        assert!(err.is_err(), "cross-namespace reuse must be refused");
        drop(txn); // the failed transaction rolls back on drop
        // /b never got a receipt: the error rolled the transaction back.
        assert_eq!(mono.publication_sequence("/b").await.unwrap(), 0);
    }

    #[tokio::test]
    async fn mst2_publication_concurrent_writers_get_distinct_sequences() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();

        // Two independent transactions bump the same namespace counter; the
        // row lock serializes them and each gets a distinct sequence.
        let mut handles = Vec::new();
        for i in 0..2 {
            let base = storage.clone();
            handles.push(tokio::spawn(async move {
                let m = base.mono_storage();
                let txn = m.get_connection().begin().await.unwrap();
                let seq = m
                    .record_test_publication_in_txn(
                        &txn,
                        &format!("op-c{i}"),
                        "/",
                        "",
                        &format!("n{i}"),
                        "trunk_push",
                    )
                    .await
                    .unwrap();
                txn.commit().await.unwrap();
                seq
            }));
        }
        let mut seqs = Vec::new();
        for h in handles {
            seqs.push(h.await.unwrap());
        }
        seqs.sort_unstable();
        assert_eq!(
            seqs,
            vec![1, 2],
            "concurrent writers must not share a sequence"
        );
        assert_eq!(mono.publication_sequence("/").await.unwrap(), 2);
    }

    #[tokio::test]
    async fn mst2_verified_blob_roundtrip_and_idempotent_insert() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let oid = "a".repeat(40);
        let digest = vec![7u8; 32];

        mono.insert_verified_blobs(vec![mst2_verified_object::ActiveModel {
            id: sea_orm::ActiveValue::NotSet,
            storage_domain: Set("git".to_string()),
            git_oid: Set(oid.clone()),
            object_kind: Set("blob".to_string()),
            raw_sha256: Set(digest.clone()),
            size: Set(4_294_967_296), // > i32::MAX: the size64 gap this table closes
            verification_version: Set(MST2_VERIFICATION_VERSION),
            state: Set("VERIFIED".to_string()),
            created_at: Set(chrono::Utc::now().fixed_offset()),
        }])
        .await
        .unwrap();

        let map = mono
            .get_verified_blobs(vec![oid.clone(), "b".repeat(40)])
            .await
            .unwrap();
        let row = map.get(&oid).expect("verified row present");
        assert_eq!(row.raw_sha256, digest);
        assert_eq!(row.size, 4_294_967_296);
        assert_eq!(row.state, "VERIFIED");
        assert_eq!(map.len(), 1, "unknown oids are not invented");

        // Idempotent re-insert (same natural key) must not duplicate rows.
        mono.insert_verified_blobs(vec![mst2_verified_object::ActiveModel {
            id: sea_orm::ActiveValue::NotSet,
            storage_domain: Set("git".to_string()),
            git_oid: Set(oid.clone()),
            object_kind: Set("blob".to_string()),
            raw_sha256: Set(vec![9u8; 32]),
            size: Set(1),
            verification_version: Set(MST2_VERIFICATION_VERSION),
            state: Set("VERIFIED".to_string()),
            created_at: Set(chrono::Utc::now().fixed_offset()),
        }])
        .await
        .unwrap();
        let map2 = mono.get_verified_blobs(vec![oid]).await.unwrap();
        assert_eq!(map2.len(), 1);
        assert_eq!(
            map2.values().next().unwrap().raw_sha256,
            digest,
            "first-write-wins: the original verified fact is kept"
        );
    }

    #[tokio::test]
    async fn mst2_verified_blob_insert_real_error_is_not_swallowed() {
        // A skipped conditional conflict is idempotent success; a genuine
        // database error must still surface, never be masked as Ok.
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        // Force a genuine DB-side error (not the duplicate sentinel):
        // drop the ON CONFLICT target column so the statement itself fails.
        use sea_orm::ConnectionTrait;
        mono.get_connection()
            .execute_unprepared("ALTER TABLE mst2_verified_object DROP COLUMN object_kind")
            .await
            .unwrap();
        let res = mono
            .insert_verified_blobs(vec![mst2_verified_object::ActiveModel {
                id: sea_orm::ActiveValue::NotSet,
                storage_domain: Set("git".to_string()),
                git_oid: Set("c".repeat(40)),
                object_kind: Set("blob".to_string()),
                raw_sha256: Set(vec![2u8; 32]),
                size: Set(2),
                verification_version: Set(MST2_VERIFICATION_VERSION),
                state: Set("VERIFIED".to_string()),
                created_at: Set(chrono::Utc::now().fixed_offset()),
            }])
            .await;
        assert!(
            res.is_err(),
            "a real DB error must propagate, not be swallowed by the ON CONFLICT sentinel match"
        );
    }

    #[tokio::test]
    async fn mst2_verified_blob_invalid_records_reject_the_entire_lookup() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let valid_oid = "f".repeat(40);
        let row = |oid: String, state: &str, version, size, digest: Vec<u8>| {
            mst2_verified_object::ActiveModel {
                id: sea_orm::ActiveValue::NotSet,
                storage_domain: Set("git".to_string()),
                git_oid: Set(oid),
                object_kind: Set("blob".to_string()),
                raw_sha256: Set(digest),
                size: Set(size),
                verification_version: Set(version),
                state: Set(state.to_string()),
                created_at: Set(chrono::Utc::now().fixed_offset()),
            }
        };
        mono.insert_verified_blobs(vec![row(
            valid_oid.clone(),
            "VERIFIED",
            MST2_VERIFICATION_VERSION,
            0,
            vec![7; 32],
        )])
        .await
        .unwrap();
        for (index, (state, version, size, digest_len)) in [
            ("PENDING", 1, 1, 32),
            ("VERIFIED", 0, 1, 32),
            ("VERIFIED", 3, 1, 32),
            ("VERIFIED", 1, -1, 32),
            ("VERIFIED", 1, 8_796_093_022_209, 32),
            ("VERIFIED", 1, 1, 31),
            ("VERIFIED", 1, 1, 33),
            ("VERIFIED", MST2_VERIFICATION_VERSION, -1, 32),
            ("VERIFIED", MST2_VERIFICATION_VERSION, 8_796_093_022_209, 32),
            ("VERIFIED", MST2_VERIFICATION_VERSION, 1, 31),
            ("VERIFIED", MST2_VERIFICATION_VERSION, 1, 33),
        ]
        .into_iter()
        .enumerate()
        {
            let bad_oid = format!("{index:040x}");
            mst2_verified_object::Entity::insert(row(
                bad_oid.clone(),
                state,
                version,
                size,
                vec![8; digest_len],
            ))
            .exec(mono.get_connection())
            .await
            .unwrap();
            assert!(matches!(
                mono.get_verified_blobs(vec![valid_oid.clone(), bad_oid])
                    .await,
                Err(MegaError::ObjStorageInconsistent(_))
            ));
            assert_eq!(
                mono.get_verified_blobs(vec![valid_oid.clone()])
                    .await
                    .unwrap()
                    .len(),
                1
            );
        }
    }

    #[tokio::test]
    async fn mst2_verified_blob_accepts_the_eight_tib_boundary() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let oid = "e".repeat(40);
        mono.insert_verified_blobs(vec![mst2_verified_object::ActiveModel {
            id: sea_orm::ActiveValue::NotSet,
            storage_domain: Set("git".to_string()),
            git_oid: Set(oid.clone()),
            object_kind: Set("blob".to_string()),
            raw_sha256: Set(vec![9; 32]),
            size: Set(8_796_093_022_208),
            verification_version: Set(MST2_VERIFICATION_VERSION),
            state: Set("VERIFIED".to_string()),
            created_at: Set(chrono::Utc::now().fixed_offset()),
        }])
        .await
        .unwrap();
        let rows = mono.get_verified_blobs(vec![oid.clone()]).await.unwrap();
        assert_eq!(rows[&oid].size, 8_796_093_022_208);
    }

    #[tokio::test]
    async fn mst2_verified_blob_upgrade_only_replaces_valid_legacy_facts() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        for (index, (version, state, size, digest_len)) in [
            (1, "VERIFIED", 3, 32),
            (1, "PENDING", 3, 32),
            (1, "VERIFIED", -1, 32),
            (1, "VERIFIED", MST2_MAX_FILE_SIZE + 1, 32),
            (1, "VERIFIED", 3, 31),
            (MST2_VERIFICATION_VERSION, "VERIFIED", 3, 32),
            (3, "VERIFIED", 3, 32),
        ]
        .into_iter()
        .enumerate()
        {
            let oid = format!("{index:040x}");
            let legacy = mst2_verified_object::ActiveModel {
                id: sea_orm::ActiveValue::NotSet,
                storage_domain: Set("git".to_string()),
                git_oid: Set(oid.clone()),
                object_kind: Set("blob".to_string()),
                raw_sha256: Set(vec![7; digest_len]),
                size: Set(size),
                verification_version: Set(version),
                state: Set(state.to_string()),
                created_at: Set(chrono::Utc::now().fixed_offset()),
            };
            let old = mst2_verified_object::Entity::insert(legacy)
                .exec_with_returning(mono.get_connection())
                .await
                .unwrap();
            if index == 0 {
                assert!(
                    mono.get_verified_blobs(vec![oid.clone()])
                        .await
                        .unwrap()
                        .is_empty()
                );
            }
            mono.insert_verified_blobs(vec![mst2_verified_object::ActiveModel {
                id: sea_orm::ActiveValue::NotSet,
                storage_domain: Set("git".to_string()),
                git_oid: Set(oid),
                object_kind: Set("blob".to_string()),
                raw_sha256: Set(vec![9; 32]),
                size: Set(10),
                verification_version: Set(MST2_VERIFICATION_VERSION),
                state: Set("VERIFIED".to_string()),
                created_at: Set(chrono::Utc::now().fixed_offset()),
            }])
            .await
            .unwrap();
            let saved = mst2_verified_object::Entity::find_by_id(old.id)
                .one(mono.get_connection())
                .await
                .unwrap()
                .unwrap();
            if index == 0 {
                assert_eq!(saved.verification_version, MST2_VERIFICATION_VERSION);
                assert_eq!(saved.size, 10);
                assert_eq!(saved.raw_sha256, vec![9; 32]);
            } else {
                assert_eq!(
                    saved, old,
                    "invalid, unknown and current rows are never replaced"
                );
            }
        }
    }

    #[tokio::test]
    async fn b3_descendant_delete_reports_provenance() {
        use sea_orm::{ConnectionTrait, DbBackend, Statement};

        let temp = tempfile::TempDir::new().unwrap();
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();

        let leaf_same = Tree::from_tree_items(vec![blob_item(
            "same.txt",
            "1111111111111111111111111111111111111111",
        )])
        .unwrap();
        let leaf_chg_old = Tree::from_tree_items(vec![blob_item(
            "chg.txt",
            "2222222222222222222222222222222222222222",
        )])
        .unwrap();
        let leaf_chg_new = Tree::from_tree_items(vec![blob_item(
            "chg.txt",
            "3333333333333333333333333333333333333333",
        )])
        .unwrap();
        let leaf_drop = Tree::from_tree_items(vec![blob_item(
            "drop.txt",
            "4444444444444444444444444444444444444444",
        )])
        .unwrap();
        let leaf_fail_drop = Tree::from_tree_items(vec![blob_item(
            "fail.txt",
            "5555555555555555555555555555555555555555",
        )])
        .unwrap();
        let leaf_veto_drop = Tree::from_tree_items(vec![blob_item(
            "veto.txt",
            "6666666666666666666666666666666666666666",
        )])
        .unwrap();

        let old_p = Tree::from_tree_items(vec![
            tree_item_tree("chg", &leaf_chg_old),
            tree_item_tree("drop", &leaf_drop),
            tree_item_tree("fail_drop", &leaf_fail_drop),
            tree_item_tree("same", &leaf_same),
            tree_item_tree("veto_drop", &leaf_veto_drop),
        ])
        .unwrap();
        let new_p_step1 = Tree::from_tree_items(vec![
            tree_item_tree("chg", &leaf_chg_new),
            tree_item_tree("fail_drop", &leaf_fail_drop),
            tree_item_tree("same", &leaf_same),
            tree_item_tree("veto_drop", &leaf_veto_drop),
        ])
        .unwrap();
        let new_p_step2 = Tree::from_tree_items(vec![
            tree_item_tree("chg", &leaf_chg_new),
            tree_item_tree("same", &leaf_same),
            tree_item_tree("veto_drop", &leaf_veto_drop),
        ])
        .unwrap();
        let new_p_step3 = Tree::from_tree_items(vec![
            tree_item_tree("chg", &leaf_chg_new),
            tree_item_tree("same", &leaf_same),
        ])
        .unwrap();

        let c_p = Commit::from_tree_id(old_p.id, vec![], "p");
        let c_same = Commit::from_tree_id(leaf_same.id, vec![], "same");
        let c_chg = Commit::from_tree_id(leaf_chg_old.id, vec![], "chg");
        let c_drop = Commit::from_tree_id(leaf_drop.id, vec![], "drop");
        let c_fail = Commit::from_tree_id(leaf_fail_drop.id, vec![], "fail");
        let c_veto = Commit::from_tree_id(leaf_veto_drop.id, vec![], "veto");
        let c_cl = Commit::from_tree_id(leaf_drop.id, vec![], "cl_only");

        mono.save_mega_trees(
            vec![
                leaf_same.clone(),
                leaf_chg_old.clone(),
                leaf_chg_new.clone(),
                leaf_drop.clone(),
                leaf_fail_drop.clone(),
                leaf_veto_drop.clone(),
                old_p.clone(),
                new_p_step1.clone(),
                new_p_step2.clone(),
                new_p_step3.clone(),
            ],
            c_p.id,
            None,
        )
        .await
        .unwrap();
        mono.save_mega_commits(
            vec![
                c_p.clone(),
                c_same.clone(),
                c_chg.clone(),
                c_drop.clone(),
                c_fail.clone(),
                c_veto.clone(),
                c_cl.clone(),
            ],
            None,
        )
        .await
        .unwrap();

        save_main_ref(&mono, "/org/app", &c_p, &old_p, false).await;
        save_main_ref(&mono, "/org/app/same", &c_same, &leaf_same, false).await;
        save_main_ref(&mono, "/org/app/chg", &c_chg, &leaf_chg_old, false).await;
        save_main_ref(&mono, "/org/app/drop", &c_drop, &leaf_drop, false).await;
        save_main_ref(&mono, "/org/app/fail_drop", &c_fail, &leaf_fail_drop, false).await;
        save_main_ref(&mono, "/org/app/veto_drop", &c_veto, &leaf_veto_drop, false).await;
        // Non-native CL ref under `/org/app` must never be treated as a native candidate.
        save_main_ref(&mono, "/org/app/cl_only", &c_cl, &leaf_drop, true).await;

        // Step 1: Successful Delete produces exact provenance with pre-delete native main old_oid;
        // P, Changed, Unchanged, and is_cl=true paths are excluded.
        let conn = mono.get_connection();
        let txn = conn.begin().await.unwrap();
        let report = mono
            .advance_descendant_refs_with(
                "/org/app",
                &new_p_step1.id.to_string(),
                Some(&old_p.id.to_string()),
                &txn,
                HashKind::Sha1,
                DescendantCommitStyle::Legacy,
            )
            .await
            .unwrap();
        txn.commit().await.unwrap();

        assert_eq!(
            report.deleted,
            vec![DeletedDescendantProvenance {
                path: "/org/app/drop".to_owned(),
                old_oid: c_drop.id.to_string(),
            }],
            "only the deleted native descendant may appear in provenance report"
        );
        assert!(mono.get_main_ref("/org/app/drop").await.unwrap().is_none());
        let tomb = mono
            .get_tombstone("/org/app/drop", MEGA_BRANCH_NAME)
            .await
            .unwrap()
            .expect("tombstone persisted");
        assert_eq!(tomb.last_commit_hash, c_drop.id.to_string());

        // Step 2: Tombstone/delete SQL failure returns Err and produces no report.
        for sql in [
            r#"
            CREATE OR REPLACE FUNCTION ox184_fail_tombstone() RETURNS trigger AS $$
            BEGIN
                IF NEW.path = '/org/app/fail_drop' THEN
                    RAISE EXCEPTION 'ox184 injected tombstone failure';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
            "#,
            r#"
            CREATE TRIGGER trg_ox184_fail_tombstone
                BEFORE INSERT OR UPDATE ON mega_ref_tombstones
                FOR EACH ROW EXECUTE FUNCTION ox184_fail_tombstone()
            "#,
        ] {
            conn.execute_raw(Statement::from_string(DbBackend::Postgres, sql.to_owned()))
                .await
                .unwrap();
        }

        let txn_fail = conn.begin().await.unwrap();
        let err = mono
            .advance_descendant_refs_with(
                "/org/app",
                &new_p_step2.id.to_string(),
                Some(&new_p_step1.id.to_string()),
                &txn_fail,
                HashKind::Sha1,
                DescendantCommitStyle::Legacy,
            )
            .await
            .expect_err("tombstone failure must abort and produce no report");
        assert!(
            err.to_string().contains("ox184 injected tombstone failure"),
            "unexpected error: {err}"
        );
        txn_fail.rollback().await.unwrap();
        assert!(
            mono.get_main_ref("/org/app/fail_drop")
                .await
                .unwrap()
                .is_some(),
            "failed delete transaction must leave ref intact"
        );

        // Step 3: Even if delete silently affects 0 rows (`Ok(false)`), no provenance is recorded.
        for sql in [
            "DROP TRIGGER trg_ox184_fail_tombstone ON mega_ref_tombstones",
            r#"
            CREATE OR REPLACE FUNCTION ox184_veto_delete() RETURNS trigger AS $$
            BEGIN
                IF OLD.path = '/org/app/veto_drop' THEN
                    RETURN NULL;
                END IF;
                RETURN OLD;
            END;
            $$ LANGUAGE plpgsql
            "#,
            r#"
            CREATE TRIGGER trg_ox184_veto_delete
                BEFORE DELETE ON mega_refs
                FOR EACH ROW EXECUTE FUNCTION ox184_veto_delete()
            "#,
        ] {
            conn.execute_raw(Statement::from_string(DbBackend::Postgres, sql.to_owned()))
                .await
                .unwrap();
        }

        let txn_veto = conn.begin().await.unwrap();
        let veto_report = mono
            .advance_descendant_refs_with(
                "/org/app",
                &new_p_step3.id.to_string(),
                Some(&new_p_step2.id.to_string()),
                &txn_veto,
                HashKind::Sha1,
                DescendantCommitStyle::Legacy,
            )
            .await
            .unwrap();
        txn_veto.rollback().await.unwrap();
        assert!(
            !veto_report
                .deleted
                .iter()
                .any(|d| d.path == "/org/app/veto_drop"),
            "0-row delete must not emit provenance: {veto_report:?}"
        );
    }
}
