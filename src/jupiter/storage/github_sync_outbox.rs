//! Transactional persistence for `github_sync_outbox` (`plan-20260920` `OX-11`).
//!
//! Inserts [`ValidatedOutboxRow`] inside a caller-supplied B3 transaction. On
//! `(queue_id, binding_id)` collision, compares the full frozen payload
//! (path, remote, config_identity, old_oid, new_oid, kind): equal retries return
//! the existing row idempotently, while any field mismatch fails closed with
//! [`OutboxStorageError::IdentityConflict`] without altering the existing row.

use std::ops::Deref;

use chrono::{DateTime, FixedOffset};
use sea_orm::{ConnectionTrait, DbBackend, DbErr, Statement, Value};

use crate::{
    callisto::github_sync_outbox::{self, OutboxRowCandidate, ValidatedOutboxRow},
    common::errors::MegaError,
    jupiter::storage::base_storage::BaseStorage,
};

#[derive(Debug, thiserror::Error)]
pub enum OutboxStorageError {
    #[error(
        "github_sync_outbox conflict for (queue_id={queue_id}, binding_id='{binding_id}'): \
         existing row {existing_row_id} has different frozen identity/payload"
    )]
    IdentityConflict {
        queue_id: i64,
        binding_id: String,
        existing_row_id: i64,
    },
    #[error("github_sync_outbox database error: {0}")]
    Db(#[from] DbErr),
    #[error("github_sync_outbox error: {0}")]
    Other(String),
}

impl From<OutboxStorageError> for MegaError {
    fn from(err: OutboxStorageError) -> Self {
        match err {
            OutboxStorageError::Db(db) => MegaError::Db(db),
            other => MegaError::Other(other.to_string()),
        }
    }
}

/// Outcome of inserting a validated outbox row inside a B3 transaction (`OX-11`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum OutboxInsertOutcome {
    /// A brand-new row was inserted and assigned a fresh `row_id`.
    Inserted(github_sync_outbox::Model),
    /// An existing row with the exact same `(queue_id, binding_id)` and
    /// byte-identical frozen payload was returned without inserting a duplicate.
    Deduplicated(github_sync_outbox::Model),
}

impl OutboxInsertOutcome {
    pub fn model(&self) -> &github_sync_outbox::Model {
        match self {
            Self::Inserted(m) | Self::Deduplicated(m) => m,
        }
    }
}

#[derive(Clone)]
pub struct GithubSyncOutboxStorage {
    pub base: BaseStorage,
}

impl Deref for GithubSyncOutboxStorage {
    type Target = BaseStorage;

    fn deref(&self) -> &Self::Target {
        &self.base
    }
}

fn model_from_query_result(
    row: &sea_orm::QueryResult,
) -> Result<github_sync_outbox::Model, OutboxStorageError> {
    let row_id: i64 = row.try_get("", "row_id")?;
    let queue_id: i64 = row.try_get("", "queue_id")?;
    let binding_id: String = row.try_get("", "binding_id")?;
    let payload: Vec<u8> = row.try_get("", "payload")?;
    let completed_at: Option<DateTime<FixedOffset>> = row.try_get("", "completed_at")?;
    let created_at: DateTime<FixedOffset> = row.try_get("", "created_at")?;
    let lease_owner: Option<String> = row.try_get("", "lease_owner")?;
    let lease_expires_at: Option<DateTime<FixedOffset>> = row.try_get("", "lease_expires_at")?;
    Ok(github_sync_outbox::Model {
        row_id,
        queue_id,
        binding_id,
        payload,
        completed_at,
        created_at,
        lease_owner,
        lease_expires_at,
    })
}

impl GithubSyncOutboxStorage {
    /// Insert a [`ValidatedOutboxRow`] inside the caller's existing B3
    /// transaction (`OX-11`).
    ///
    /// - Fresh `(queue_id, binding_id)` inserts a row and returns
    ///   [`OutboxInsertOutcome::Inserted`].
    /// - Retries with the exact same `(queue_id, binding_id)` **and** full
    ///   frozen payload return [`OutboxInsertOutcome::Deduplicated`] with the
    ///   existing row and create no second row.
    /// - Collisions whose frozen payload differs in any field return
    ///   [`OutboxStorageError::IdentityConflict`] without modifying the
    ///   existing row.
    pub async fn insert_in_txn<C: ConnectionTrait>(
        conn: &C,
        queue_id: i64,
        row: &ValidatedOutboxRow,
    ) -> Result<OutboxInsertOutcome, OutboxStorageError> {
        let binding_id = row.binding_id().to_string();
        let payload = row.payload_bytes().to_vec();

        // Attempt atomic insert without poisoning an enclosing transaction on
        // unique-key collision; every collision MUST be verified by full
        // frozen payload comparison below (never silent DO NOTHING success).
        let inserted = conn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO github_sync_outbox (queue_id, binding_id, payload)
                 VALUES ($1, $2, $3)
                 ON CONFLICT (queue_id, binding_id) DO NOTHING
                 RETURNING row_id, queue_id, binding_id, payload, completed_at, created_at, lease_owner, lease_expires_at",
                [
                    Value::from(queue_id),
                    Value::from(binding_id.clone()),
                    Value::from(payload.clone()),
                ],
            ))
            .await?;

        if let Some(qr) = inserted {
            let model = model_from_query_result(&qr)?;
            return Ok(OutboxInsertOutcome::Inserted(model));
        }

        let existing_qr = conn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT row_id, queue_id, binding_id, payload, completed_at, created_at, lease_owner, lease_expires_at
                 FROM github_sync_outbox
                 WHERE queue_id = $1 AND binding_id = $2",
                [Value::from(queue_id), Value::from(binding_id.clone())],
            ))
            .await?
            .ok_or_else(|| {
                OutboxStorageError::Other(format!(
                    "github_sync_outbox conflict for (queue_id={queue_id}, binding_id='{binding_id}') \
                     but existing row could not be read"
                ))
            })?;

        let existing = model_from_query_result(&existing_qr)?;
        let existing_candidate = OutboxRowCandidate::from_model(&existing)
            .map_err(|e| OutboxStorageError::Other(e.to_string()))?;

        if existing.payload == payload && existing_candidate == *row.candidate() {
            Ok(OutboxInsertOutcome::Deduplicated(existing))
        } else {
            Err(OutboxStorageError::IdentityConflict {
                queue_id,
                binding_id,
                existing_row_id: existing.row_id,
            })
        }
    }
}

#[cfg(test)]
mod tests {
    use git_internal::hash::HashKind;
    use sea_orm::{ConnectionTrait, DbBackend, Statement, TransactionTrait};

    use super::*;
    use crate::{
        callisto::github_sync_outbox::{
            BindingIdentitySnapshot, OutboxEventKind, OutboxRowCandidate,
        },
        config::{GithubSyncBinding, GithubSyncConfig},
        jupiter::{storage::base_storage::StorageConnector, tests::test_storage},
    };

    fn sample_validated_row(
        path: &str,
        remote: &str,
        ssh_host: &str,
        old_oid: &str,
        new_oid: &str,
        kind: OutboxEventKind,
    ) -> ValidatedOutboxRow {
        let binding = GithubSyncBinding {
            id: "bind-alpha".to_string(),
            path: path.to_string(),
            remote: remote.to_string(),
        };
        let cfg = GithubSyncConfig {
            enabled: true,
            ssh_host: ssh_host.to_string(),
            ssh_user: "git".to_string(),
            ssh_host_key:
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
                    .to_string(),
            ssh_key_ref: "vault://github_sync/deploy-key".to_string(),
            bindings: vec![binding.clone()],
            ..GithubSyncConfig::default()
        };
        let snap = BindingIdentitySnapshot::capture(&cfg, &binding);
        OutboxRowCandidate::new(snap, old_oid, new_oid, kind)
            .validate(HashKind::Sha1)
            .expect("valid test outbox row")
    }

    async fn count_outbox_rows<C: ConnectionTrait>(conn: &C) -> i64 {
        let qr = conn
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT count(*) AS cnt FROM github_sync_outbox",
            ))
            .await
            .expect("count query")
            .expect("count row");
        qr.try_get::<i64>("", "cnt").expect("cnt")
    }

    #[tokio::test]
    async fn transactional_insert_and_idempotency() {
        let tmp = tempfile::TempDir::new().expect("tempdir");
        let storage = test_storage(tmp.path()).await;
        let mono = storage.mono_storage();
        let conn = mono.get_connection();

        let row = sample_validated_row(
            "/projects/alpha",
            "org/alpha",
            "ssh.github.com:443",
            &"0".repeat(40),
            &"1".repeat(40),
            OutboxEventKind::Upsert,
        );

        // AC-6: rollback of caller's transaction rolls back the outbox insert.
        let rolled_back_txn = conn.begin().await.expect("begin rollback txn");
        let rb_res = GithubSyncOutboxStorage::insert_in_txn(&rolled_back_txn, 501, &row)
            .await
            .expect("insert before rollback");
        assert!(matches!(rb_res, OutboxInsertOutcome::Inserted(_)));
        assert_eq!(count_outbox_rows(&rolled_back_txn).await, 1);
        rolled_back_txn.rollback().await.expect("rollback txn");
        assert_eq!(
            count_outbox_rows(conn).await,
            0,
            "rolled-back transaction must leave zero outbox rows"
        );

        // AC-1 + AC-2 + AC-3: commit insert, then retry with identical frozen payload returns existing row without creating a second row.
        let txn = conn.begin().await.expect("begin commit txn");
        let first = GithubSyncOutboxStorage::insert_in_txn(&txn, 502, &row)
            .await
            .expect("first insert");
        let first_model = match first {
            OutboxInsertOutcome::Inserted(m) => m,
            other => panic!("expected Inserted, got {other:?}"),
        };

        // Retry inside the same transaction.
        let second = GithubSyncOutboxStorage::insert_in_txn(&txn, 502, &row)
            .await
            .expect("equal retry inside txn");
        assert_eq!(
            second,
            OutboxInsertOutcome::Deduplicated(first_model.clone())
        );
        txn.commit().await.expect("commit txn");

        // Retry in a fresh transaction after commit.
        let retry_txn = conn.begin().await.expect("begin retry txn");
        let third = GithubSyncOutboxStorage::insert_in_txn(&retry_txn, 502, &row)
            .await
            .expect("equal retry after commit");
        assert_eq!(third, OutboxInsertOutcome::Deduplicated(first_model));
        retry_txn.commit().await.expect("commit retry txn");

        assert_eq!(
            count_outbox_rows(conn).await,
            1,
            "idempotent retries must never produce a second row"
        );
    }

    #[tokio::test]
    async fn duplicate_identity_mismatch_rejected() {
        let tmp = tempfile::TempDir::new().expect("tempdir");
        let storage = test_storage(tmp.path()).await;
        let mono = storage.mono_storage();
        let conn = mono.get_connection();

        let old_a = "a".repeat(40);
        let new_b = "b".repeat(40);
        let base = sample_validated_row(
            "/projects/alpha",
            "org/alpha",
            "ssh.github.com:443",
            &old_a,
            &new_b,
            OutboxEventKind::Upsert,
        );

        let txn = conn.begin().await.expect("begin seed txn");
        let seeded = GithubSyncOutboxStorage::insert_in_txn(&txn, 777, &base)
            .await
            .expect("seed base row")
            .model()
            .clone();
        txn.commit().await.expect("commit seed txn");

        // Mutate each field one by one: path, remote, config_identity (via ssh_host), old_oid, new_oid, kind.
        let mismatched_cases = vec![
            (
                "path",
                sample_validated_row(
                    "/projects/alpha-v2",
                    "org/alpha",
                    "ssh.github.com:443",
                    &old_a,
                    &new_b,
                    OutboxEventKind::Upsert,
                ),
            ),
            (
                "remote",
                sample_validated_row(
                    "/projects/alpha",
                    "org/alpha-v2",
                    "ssh.github.com:443",
                    &old_a,
                    &new_b,
                    OutboxEventKind::Upsert,
                ),
            ),
            (
                "config_identity",
                sample_validated_row(
                    "/projects/alpha",
                    "org/alpha",
                    "github.com:22",
                    &old_a,
                    &new_b,
                    OutboxEventKind::Upsert,
                ),
            ),
            (
                "old_oid",
                sample_validated_row(
                    "/projects/alpha",
                    "org/alpha",
                    "ssh.github.com:443",
                    &"c".repeat(40),
                    &new_b,
                    OutboxEventKind::Upsert,
                ),
            ),
            (
                "new_oid",
                sample_validated_row(
                    "/projects/alpha",
                    "org/alpha",
                    "ssh.github.com:443",
                    &old_a,
                    &"d".repeat(40),
                    OutboxEventKind::Upsert,
                ),
            ),
            (
                "kind",
                sample_validated_row(
                    "/projects/alpha",
                    "org/alpha",
                    "ssh.github.com:443",
                    &old_a,
                    &new_b,
                    OutboxEventKind::Advance,
                ),
            ),
        ];

        for (field, mutated) in mismatched_cases {
            let err = GithubSyncOutboxStorage::insert_in_txn(conn, 777, &mutated)
                .await
                .expect_err(&format!("mutating {field} must fail with IdentityConflict"));
            assert!(
                matches!(
                    err,
                    OutboxStorageError::IdentityConflict {
                        queue_id: 777,
                        ref binding_id,
                        existing_row_id,
                    } if binding_id == "bind-alpha" && existing_row_id == seeded.row_id
                ),
                "unexpected error for {field}: {err:?}"
            );

            // AC-5: existing row remains byte-for-byte unchanged and row count stays 1.
            assert_eq!(count_outbox_rows(conn).await, 1);
            let current = GithubSyncOutboxStorage::insert_in_txn(conn, 777, &base)
                .await
                .expect("base row still matches after conflict");
            assert_eq!(current, OutboxInsertOutcome::Deduplicated(seeded.clone()));
        }
    }
}
