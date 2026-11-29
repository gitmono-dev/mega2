//! Durable cursor and pre-send in-flight intent storage for outbound GitHub
//! sync (`plan-20260920` `OX-71`, `OX-189`, `OX-14`, `OX-36`;
//! `docs/refactoring/github-sync.md` Q2–Q5).

use std::ops::Deref;

use chrono::{DateTime, FixedOffset};
use sea_orm::{ConnectionTrait, DbBackend, DbErr, QueryResult, Statement, TransactionTrait, Value};
use serde::{Deserialize, Serialize};

use crate::{
    callisto::github_sync_cursor,
    common::errors::MegaError,
    jupiter::storage::base_storage::{BaseStorage, StorageConnector},
};

/// Exact Q5 4-tuple idempotency key for an outbound sync attempt (`OX-71`):
/// `(binding_id, remote, local_oid, remote_old)`.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct SyncIntentKey {
    pub binding_id: String,
    pub remote: String,
    pub local_oid: String,
    pub remote_old: String,
}

/// Request to durably record an in-flight push intent prior to any SSH send I/O
/// (`OX-71`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PrepareIntentRequest {
    pub key: SyncIntentKey,
    pub path: String,
    pub config_identity: Option<String>,
    pub outbox_row_id: Option<i64>,
}

/// Durable Q5 intent identity record persisted in `github_sync_intent`
/// (`OX-153`, `OX-71`, `OX-14`). Survives `in_flight` clearing and subsequent
/// `last_pushed` advances so original `remote_old` remains readable.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SyncIntentRecord {
    pub intent_id: i64,
    pub outbox_row_id: Option<i64>,
    pub key: SyncIntentKey,
    pub config_identity: Option<String>,
    pub status: String,
    pub created_at: DateTime<FixedOffset>,
    pub completed_at: Option<DateTime<FixedOffset>>,
}

/// Committed pre-send intent handle returned strictly *after* the prepare
/// transaction commits (`OX-71` AC-5).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PreparedInFlightIntent {
    pub cursor: github_sync_cursor::Model,
    pub intent: SyncIntentRecord,
    pub idempotent_replay: bool,
}

#[derive(Debug, thiserror::Error)]
pub enum CursorStorageError {
    #[error(
        "binding '{binding_id}' already has a different active in-flight intent \
         (active remote='{active_remote}', new_oid='{active_new_oid}', \
         remote_old='{active_remote_old}')"
    )]
    InFlightConflict {
        binding_id: String,
        active_remote: String,
        active_new_oid: String,
        active_remote_old: String,
    },
    #[error("cursor precondition mismatch for binding '{binding_id}': {reason}")]
    PreconditionMismatch { binding_id: String, reason: String },
    #[error("cursor permit transaction scope mismatch")]
    TransactionScopeMismatch,
    #[error("github_sync_cursor database error: {0}")]
    Db(#[from] DbErr),
    #[error("github_sync_cursor error: {0}")]
    Other(String),
}

impl From<CursorStorageError> for MegaError {
    fn from(err: CursorStorageError) -> Self {
        match err {
            CursorStorageError::Db(db) => MegaError::Db(db),
            other => MegaError::Other(other.to_string()),
        }
    }
}

#[derive(Clone)]
pub struct GithubSyncCursorStorage {
    pub base: BaseStorage,
}

impl Deref for GithubSyncCursorStorage {
    type Target = BaseStorage;

    fn deref(&self) -> &Self::Target {
        &self.base
    }
}

fn cursor_from_row(row: &QueryResult) -> Result<github_sync_cursor::Model, CursorStorageError> {
    Ok(github_sync_cursor::Model {
        binding_id: row.try_get("", "binding_id")?,
        path: row.try_get("", "path")?,
        remote: row.try_get("", "remote")?,
        last_pushed: row.try_get("", "last_pushed")?,
        generation: row.try_get("", "generation")?,
        state: row.try_get("", "state")?,
        park_reason: row.try_get("", "park_reason")?,
        config_identity: row.try_get("", "config_identity")?,
        in_flight_new_oid: row.try_get("", "in_flight_new_oid")?,
        in_flight_remote_old: row.try_get("", "in_flight_remote_old")?,
        in_flight_outbox_row_id: row.try_get("", "in_flight_outbox_row_id")?,
        updated_at: row.try_get("", "updated_at")?,
    })
}

fn intent_from_row(row: &QueryResult) -> Result<SyncIntentRecord, CursorStorageError> {
    Ok(SyncIntentRecord {
        intent_id: row.try_get("", "intent_id")?,
        outbox_row_id: row.try_get("", "outbox_row_id")?,
        key: SyncIntentKey {
            binding_id: row.try_get("", "binding_id")?,
            remote: row.try_get("", "remote")?,
            local_oid: row.try_get("", "local_oid")?,
            remote_old: row.try_get("", "remote_old")?,
        },
        config_identity: row.try_get("", "config_identity")?,
        status: row.try_get("", "status")?,
        created_at: row.try_get("", "created_at")?,
        completed_at: row.try_get("", "completed_at")?,
    })
}

const CURSOR_COLUMNS: &str = "\
    binding_id, path, remote, last_pushed, generation, state, park_reason, \
    config_identity, in_flight_new_oid, in_flight_remote_old, in_flight_outbox_row_id, updated_at";

const INTENT_COLUMNS: &str = "\
    intent_id, outbox_row_id, binding_id, remote, local_oid, remote_old, \
    config_identity, status, created_at, completed_at";

impl GithubSyncCursorStorage {
    pub fn new(base: BaseStorage) -> Self {
        Self { base }
    }

    async fn upsert_intent_record_in_txn<C: ConnectionTrait>(
        conn: &C,
        req: &PrepareIntentRequest,
    ) -> Result<SyncIntentRecord, CursorStorageError> {
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO github_sync_intent \
                 (outbox_row_id, binding_id, remote, local_oid, remote_old, config_identity, status) \
             VALUES ($1, $2, $3, $4, $5, $6, 'in_flight') \
             ON CONFLICT (binding_id, remote, local_oid, remote_old) DO NOTHING",
            [
                Value::BigInt(req.outbox_row_id),
                req.key.binding_id.clone().into(),
                req.key.remote.clone().into(),
                req.key.local_oid.clone().into(),
                req.key.remote_old.clone().into(),
                Value::String(req.config_identity.clone()),
            ],
        ))
        .await?;

        let row = conn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "SELECT {INTENT_COLUMNS} FROM github_sync_intent \
                     WHERE binding_id = $1 AND remote = $2 AND local_oid = $3 AND remote_old = $4"
                ),
                [
                    req.key.binding_id.clone().into(),
                    req.key.remote.clone().into(),
                    req.key.local_oid.clone().into(),
                    req.key.remote_old.clone().into(),
                ],
            ))
            .await?
            .ok_or_else(|| {
                CursorStorageError::Other(format!(
                    "github_sync_intent missing after upsert for binding '{}'",
                    req.key.binding_id
                ))
            })?;
        intent_from_row(&row)
    }

    /// Durably persist and commit an in-flight push intent before any SSH send
    /// I/O (`OX-71`, Q4/Q5).
    ///
    /// - Compares the exact 4-tuple `(binding_id, remote, local_oid, remote_old)`.
    /// - Replaying the same 4-tuple while active is idempotent.
    /// - Attempting to prepare a different 4-tuple while an active `in_flight`
    ///   exists fails closed with [`CursorStorageError::InFlightConflict`] and
    ///   leaves the existing in-flight cursor untouched.
    /// - Commits the transaction before returning so callers never send from
    ///   uncommitted memory state.
    pub async fn prepare_in_flight_intent(
        &self,
        req: &PrepareIntentRequest,
    ) -> Result<PreparedInFlightIntent, CursorStorageError> {
        let conn = self.get_connection();
        let txn = conn.begin().await?;

        // Ensure a cursor row exists for `binding_id` without clobbering any
        // existing row, then lock it exclusively for the prepare check.
        txn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO github_sync_cursor (binding_id, path, remote, config_identity) \
             VALUES ($1, $2, $3, $4) \
             ON CONFLICT (binding_id) DO NOTHING",
            [
                req.key.binding_id.clone().into(),
                req.path.clone().into(),
                req.key.remote.clone().into(),
                Value::String(req.config_identity.clone()),
            ],
        ))
        .await?;

        let locked_row = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "SELECT {CURSOR_COLUMNS} FROM github_sync_cursor \
                     WHERE binding_id = $1 FOR UPDATE"
                ),
                [req.key.binding_id.clone().into()],
            ))
            .await?
            .ok_or_else(|| {
                CursorStorageError::Other(format!(
                    "github_sync_cursor row disappeared for binding '{}'",
                    req.key.binding_id
                ))
            })?;
        let cursor = cursor_from_row(&locked_row)?;

        if cursor.in_flight_new_oid.is_some() || cursor.in_flight_remote_old.is_some() {
            let same_four_tuple = cursor.binding_id == req.key.binding_id
                && cursor.remote == req.key.remote
                && cursor.in_flight_new_oid.as_deref() == Some(req.key.local_oid.as_str())
                && cursor.in_flight_remote_old.as_deref() == Some(req.key.remote_old.as_str());
            if same_four_tuple {
                let intent = Self::upsert_intent_record_in_txn(&txn, req).await?;
                txn.commit().await?;
                return Ok(PreparedInFlightIntent {
                    cursor,
                    intent,
                    idempotent_replay: true,
                });
            }
            txn.rollback().await?;
            return Err(CursorStorageError::InFlightConflict {
                binding_id: cursor.binding_id,
                active_remote: cursor.remote,
                active_new_oid: cursor.in_flight_new_oid.unwrap_or_default(),
                active_remote_old: cursor.in_flight_remote_old.unwrap_or_default(),
            });
        }

        let updated_row = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET in_flight_new_oid = $2, \
                         in_flight_remote_old = $3, \
                         in_flight_outbox_row_id = $4, \
                         config_identity = COALESCE($5, config_identity), \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [
                    req.key.binding_id.clone().into(),
                    req.key.local_oid.clone().into(),
                    req.key.remote_old.clone().into(),
                    Value::BigInt(req.outbox_row_id),
                    Value::String(req.config_identity.clone()),
                ],
            ))
            .await?
            .ok_or_else(|| {
                CursorStorageError::Other(format!(
                    "github_sync_cursor update affected 0 rows for binding '{}'",
                    req.key.binding_id
                ))
            })?;
        let updated_cursor = cursor_from_row(&updated_row)?;
        let intent = Self::upsert_intent_record_in_txn(&txn, req).await?;

        // AC-5: Commit durably BEFORE returning so callers never send from
        // uncommitted in-memory state.
        txn.commit().await?;
        Ok(PreparedInFlightIntent {
            cursor: updated_cursor,
            intent,
            idempotent_replay: false,
        })
    }

    pub async fn get_cursor(
        &self,
        binding_id: &str,
    ) -> Result<Option<github_sync_cursor::Model>, CursorStorageError> {
        let row = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!("SELECT {CURSOR_COLUMNS} FROM github_sync_cursor WHERE binding_id = $1"),
                [binding_id.into()],
            ))
            .await?;
        row.as_ref().map(cursor_from_row).transpose()
    }

    pub async fn get_intent_by_id(
        &self,
        intent_id: i64,
    ) -> Result<Option<SyncIntentRecord>, CursorStorageError> {
        let row = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!("SELECT {INTENT_COLUMNS} FROM github_sync_intent WHERE intent_id = $1"),
                [intent_id.into()],
            ))
            .await?;
        row.as_ref().map(intent_from_row).transpose()
    }

    pub async fn get_intent_by_key(
        &self,
        key: &SyncIntentKey,
    ) -> Result<Option<SyncIntentRecord>, CursorStorageError> {
        let row = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "SELECT {INTENT_COLUMNS} FROM github_sync_intent \
                     WHERE binding_id = $1 AND remote = $2 AND local_oid = $3 AND remote_old = $4"
                ),
                [
                    key.binding_id.clone().into(),
                    key.remote.clone().into(),
                    key.local_oid.clone().into(),
                    key.remote_old.clone().into(),
                ],
            ))
            .await?;
        row.as_ref().map(intent_from_row).transpose()
    }

    pub async fn get_intent_for_outbox_row(
        &self,
        outbox_row_id: i64,
    ) -> Result<Option<SyncIntentRecord>, CursorStorageError> {
        let row = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "SELECT {INTENT_COLUMNS} FROM github_sync_intent \
                     WHERE outbox_row_id = $1 ORDER BY intent_id ASC LIMIT 1"
                ),
                [outbox_row_id.into()],
            ))
            .await?;
        row.as_ref().map(intent_from_row).transpose()
    }
}

#[cfg(test)]
mod tests {
    use sea_orm::{ConnectionTrait, DbBackend, Statement};

    use super::*;
    use crate::jupiter::tests::test_storage;

    fn sample_req(
        binding_id: &str,
        remote: &str,
        local_oid: &str,
        remote_old: &str,
        outbox_row_id: Option<i64>,
    ) -> PrepareIntentRequest {
        PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: binding_id.to_owned(),
                remote: remote.to_owned(),
                local_oid: local_oid.to_owned(),
                remote_old: remote_old.to_owned(),
            },
            path: format!("/org/{binding_id}"),
            config_identity: Some("cfg-digest-1".to_owned()),
            outbox_row_id,
        }
    }

    #[tokio::test]
    async fn prepare_intent_before_send_is_idempotent() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

        let oid_old = "0".repeat(40);
        let oid_new = "1".repeat(40);
        let req1 = sample_req(
            "bind-1",
            "git@github.com:org/a.git",
            &oid_new,
            &oid_old,
            Some(10),
        );

        // AC-5: Prepare durably commits before returning (readable via independent query).
        let first = cursor_storage
            .prepare_in_flight_intent(&req1)
            .await
            .expect("initial prepare succeeds");
        assert!(!first.idempotent_replay);
        let persisted = cursor_storage
            .get_cursor("bind-1")
            .await
            .unwrap()
            .expect("cursor committed on disk before send");
        assert_eq!(
            persisted.in_flight_new_oid.as_deref(),
            Some(oid_new.as_str())
        );
        assert_eq!(
            persisted.in_flight_remote_old.as_deref(),
            Some(oid_old.as_str())
        );
        assert_eq!(persisted.config_identity.as_deref(), Some("cfg-digest-1"));

        // AC-6: Exact same 4-tuple `(binding_id, remote, local_oid, remote_old)` is idempotent.
        let replay = cursor_storage
            .prepare_in_flight_intent(&req1)
            .await
            .expect("idempotent replay succeeds");
        assert!(replay.idempotent_replay);
        assert_eq!(replay.intent.intent_id, first.intent.intent_id);

        // AC-2 & AC-7: Different `remote` must NOT overwrite active in_flight.
        let diff_remote = sample_req(
            "bind-1",
            "git@github.com:org/other.git",
            &oid_new,
            &oid_old,
            Some(11),
        );
        assert!(matches!(
            cursor_storage.prepare_in_flight_intent(&diff_remote).await,
            Err(CursorStorageError::InFlightConflict { .. })
        ));

        // AC-3 & AC-7: Different `local_oid` must NOT overwrite active in_flight.
        let diff_local = sample_req(
            "bind-1",
            "git@github.com:org/a.git",
            &"2".repeat(40),
            &oid_old,
            Some(12),
        );
        assert!(matches!(
            cursor_storage.prepare_in_flight_intent(&diff_local).await,
            Err(CursorStorageError::InFlightConflict { .. })
        ));

        // AC-4 & AC-7: Different `remote_old` must NOT overwrite active in_flight.
        let diff_old = sample_req(
            "bind-1",
            "git@github.com:org/a.git",
            &oid_new,
            &"3".repeat(40),
            Some(13),
        );
        assert!(matches!(
            cursor_storage.prepare_in_flight_intent(&diff_old).await,
            Err(CursorStorageError::InFlightConflict { .. })
        ));

        // Active in_flight on `bind-1` remains strictly untouched after all rejected attempts.
        let still_active = cursor_storage
            .get_cursor("bind-1")
            .await
            .unwrap()
            .expect("bind-1 still present");
        assert_eq!(still_active.remote, "git@github.com:org/a.git");
        assert_eq!(
            still_active.in_flight_new_oid.as_deref(),
            Some(oid_new.as_str())
        );
        assert_eq!(
            still_active.in_flight_remote_old.as_deref(),
            Some(oid_old.as_str())
        );

        // AC-1: Different `binding_id` prepares independently without interfering with `bind-1`.
        let other_binding = sample_req(
            "bind-2",
            "git@github.com:org/a.git",
            &oid_new,
            &oid_old,
            Some(14),
        );
        let second = cursor_storage
            .prepare_in_flight_intent(&other_binding)
            .await
            .expect("different binding_id succeeds independently");
        assert!(!second.idempotent_replay);
        assert_ne!(second.intent.intent_id, first.intent.intent_id);
        assert_eq!(
            cursor_storage
                .get_cursor("bind-1")
                .await
                .unwrap()
                .unwrap()
                .in_flight_new_oid
                .as_deref(),
            Some(oid_new.as_str())
        );
    }

    #[tokio::test]
    async fn prepare_intent_completed_remote_old_preserved() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

        let zero_oid = "0".repeat(40);
        let oid_1 = "a".repeat(40);
        let oid_2 = "b".repeat(40);

        // Push 1 (first-create): remote_old = zeros, local_oid = oid_1.
        let req1 = sample_req(
            "bind-keep",
            "git@github.com:org/keep.git",
            &oid_1,
            &zero_oid,
            Some(101),
        );
        let prep1 = cursor_storage
            .prepare_in_flight_intent(&req1)
            .await
            .expect("prepare push 1");

        // Simulate subsequent cursor completion & later `last_pushed` advances clearing in_flight.
        cursor_storage
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "UPDATE github_sync_cursor \
                 SET last_pushed = $2, \
                     in_flight_new_oid = NULL, \
                     in_flight_remote_old = NULL, \
                     in_flight_outbox_row_id = NULL, \
                     generation = generation + 1 \
                 WHERE binding_id = $1",
                ["bind-keep".into(), oid_1.clone().into()],
            ))
            .await
            .unwrap();
        cursor_storage
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "UPDATE github_sync_intent \
                 SET status = 'completed', completed_at = now() \
                 WHERE intent_id = $1",
                [prep1.intent.intent_id.into()],
            ))
            .await
            .unwrap();

        // Push 2 advances `last_pushed` further to `oid_2` with `remote_old = oid_1`.
        let req2 = sample_req(
            "bind-keep",
            "git@github.com:org/keep.git",
            &oid_2,
            &oid_1,
            Some(102),
        );
        let _prep2 = cursor_storage
            .prepare_in_flight_intent(&req2)
            .await
            .expect("prepare push 2");
        cursor_storage
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "UPDATE github_sync_cursor \
                 SET last_pushed = $2, \
                     in_flight_new_oid = NULL, \
                     in_flight_remote_old = NULL, \
                     in_flight_outbox_row_id = NULL, \
                     generation = generation + 1 \
                 WHERE binding_id = $1",
                ["bind-keep".into(), oid_2.clone().into()],
            ))
            .await
            .unwrap();

        let cursor_now = cursor_storage
            .get_cursor("bind-keep")
            .await
            .unwrap()
            .expect("cursor present");
        assert_eq!(cursor_now.last_pushed.as_deref(), Some(oid_2.as_str()));
        assert_eq!(cursor_now.in_flight_remote_old, None);

        // AC-8: Original `remote_old` (all-zero) of completed intent 1 is STILL readable!
        let by_id = cursor_storage
            .get_intent_by_id(prep1.intent.intent_id)
            .await
            .unwrap()
            .expect("intent 1 preserved");
        assert_eq!(by_id.key.remote_old, zero_oid);
        assert_eq!(by_id.key.local_oid, oid_1);
        assert_eq!(by_id.status, "completed");

        let by_outbox = cursor_storage
            .get_intent_for_outbox_row(101)
            .await
            .unwrap()
            .expect("intent 1 lookup by outbox_row_id");
        assert_eq!(by_outbox.key.remote_old, zero_oid);

        let by_key = cursor_storage
            .get_intent_by_key(&req1.key)
            .await
            .unwrap()
            .expect("intent 1 lookup by 4-tuple");
        assert_eq!(by_key.key.remote_old, zero_oid);
    }
}
