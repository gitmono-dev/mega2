//! Transactional persistence for `github_sync_outbox` (`plan-20260920` `OX-11`).
//!
//! Inserts [`ValidatedOutboxRow`] inside a caller-supplied B3 transaction. On
//! `(queue_id, binding_id)` collision, compares the full frozen payload
//! (path, remote, config_identity, old_oid, new_oid, kind): equal retries return
//! the existing row idempotently, while any field mismatch fails closed with
//! [`OutboxStorageError::IdentityConflict`] without altering the existing row.

use std::{ops::Deref, time::Duration};

use chrono::{DateTime, FixedOffset, Utc};
use sea_orm::{
    ConnectionTrait, DatabaseConnection, DbBackend, DbErr, Statement, TransactionTrait, Value,
};
use uuid::Uuid;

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

/// Claimed FIFO outbox row returned *after* the claim transaction has committed
/// (`OX-34`), so callers perform network I/O without holding any SQL row lock.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ClaimedOutboxRow {
    pub model: github_sync_outbox::Model,
    pub event: OutboxRowCandidate,
    pub lease_token: String,
    pub lease_expires_at: DateTime<FixedOffset>,
}

impl ClaimedOutboxRow {
    pub fn row_id(&self) -> i64 {
        self.model.row_id
    }

    pub fn queue_id(&self) -> i64 {
        self.model.queue_id
    }

    pub fn binding_id(&self) -> &str {
        &self.model.binding_id
    }

    pub fn path(&self) -> &str {
        &self.event.identity.path
    }

    pub fn remote(&self) -> &str {
        &self.event.identity.remote
    }

    pub fn config_identity(&self) -> &str {
        &self.event.identity.config_identity
    }
}

/// Result of fenced outbox completion (`OX-186`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OutboxCompleteOutcome {
    /// Current `lease_owner` matched and the row was atomically marked completed.
    Completed,
    /// `lease_owner` did not match (e.g. stale holder after lease expiry takeover)
    /// or the row was already completed; row and current lease left untouched.
    FenceMismatch,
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

    /// Claim the oldest uncompleted outbox row for `binding_id` in strict
    /// `row_id ASC` FIFO order (`OX-34`).
    ///
    /// - Commits its short claim transaction before returning so zero SQL row
    ///   locks are held across subsequent network I/O.
    /// - Never leapfrogs an active (unexpired) leased head row for the same
    ///   `binding_id`.
    /// - Replaces `lease_owner` with a fresh unique token on every successful
    ///   claim (including recovery after lease expiry).
    /// - Preserves the row's frozen `path`, `remote`, and `config_identity`
    ///   directly from `payload`.
    pub async fn claim_next_fifo(
        conn: &DatabaseConnection,
        binding_id: &str,
        lease_ttl: Duration,
    ) -> Result<Option<ClaimedOutboxRow>, OutboxStorageError> {
        let now = Utc::now();
        Self::claim_next_fifo_at(conn, binding_id, now, lease_ttl).await
    }

    /// Deterministic-clock variant of [`Self::claim_next_fifo`] for lease
    /// expiry and recovery testing.
    pub async fn claim_next_fifo_at(
        conn: &DatabaseConnection,
        binding_id: &str,
        now: DateTime<Utc>,
        lease_ttl: Duration,
    ) -> Result<Option<ClaimedOutboxRow>, OutboxStorageError> {
        let chrono_ttl = chrono::Duration::from_std(lease_ttl).map_err(|e| {
            OutboxStorageError::Other(format!("invalid outbox lease_ttl duration: {e}"))
        })?;
        let expires_at: DateTime<FixedOffset> = (now + chrono_ttl).into();
        let now_fixed: DateTime<FixedOffset> = now.into();
        let lease_token = Uuid::new_v4().to_string();

        let txn = conn.begin().await?;
        let claimed_qr = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "WITH head AS (
                    SELECT row_id, lease_owner, lease_expires_at
                    FROM github_sync_outbox
                    WHERE binding_id = $1
                      AND completed_at IS NULL
                    ORDER BY row_id ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE github_sync_outbox o
                   SET lease_owner = $2,
                       lease_expires_at = $3
                  FROM head
                 WHERE o.row_id = head.row_id
                   AND (head.lease_owner IS NULL OR head.lease_expires_at <= $4)
                RETURNING o.row_id, o.queue_id, o.binding_id, o.payload, o.completed_at, o.created_at, o.lease_owner, o.lease_expires_at",
                [
                    Value::from(binding_id.to_string()),
                    Value::from(lease_token.clone()),
                    Value::from(expires_at),
                    Value::from(now_fixed),
                ],
            ))
            .await?;
        // Commit BEFORE decoding/returning so no SQL row lock survives past this point.
        txn.commit().await?;

        let Some(qr) = claimed_qr else {
            return Ok(None);
        };
        let model = model_from_query_result(&qr)?;
        let event = OutboxRowCandidate::from_model(&model)
            .map_err(|e| OutboxStorageError::Other(e.to_string()))?;
        let stored_expires_at = model.lease_expires_at.ok_or_else(|| {
            OutboxStorageError::Other(format!(
                "claimed outbox row {} missing lease_expires_at",
                model.row_id
            ))
        })?;
        Ok(Some(ClaimedOutboxRow {
            model,
            event,
            lease_token,
            lease_expires_at: stored_expires_at,
        }))
    }

    /// Atomically complete an outbox row only if `lease_owner` still matches
    /// `lease_token` and `completed_at IS NULL` (`OX-186`).
    ///
    /// Executes as a single SQL compare-and-set statement on `conn` (allowing
    /// callers such as `OX-14`/`OX-01` to run it inside the same transaction
    /// as the cursor CAS). On mismatch, neither `lease_owner`/`lease_expires_at`
    /// nor `completed_at` is modified.
    pub async fn complete_if_token<C: ConnectionTrait>(
        conn: &C,
        row_id: i64,
        lease_token: &str,
    ) -> Result<OutboxCompleteOutcome, OutboxStorageError> {
        let res = conn
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "UPDATE github_sync_outbox
                    SET completed_at = now()
                  WHERE row_id = $1
                    AND lease_owner = $2
                    AND completed_at IS NULL",
                [Value::from(row_id), Value::from(lease_token.to_string())],
            ))
            .await?;
        if res.rows_affected() == 1 {
            Ok(OutboxCompleteOutcome::Completed)
        } else {
            Ok(OutboxCompleteOutcome::FenceMismatch)
        }
    }

    /// Read-only in-transaction check that `row_id` exists, belongs to
    /// `expected_binding_id`, is uncompleted, and currently holds
    /// `expected_lease_token` (`OX-189`).
    pub async fn verify_active_lease_in_txn(
        txn: &sea_orm::DatabaseTransaction,
        row_id: i64,
        expected_binding_id: &str,
        expected_lease_token: &str,
    ) -> Result<bool, OutboxStorageError> {
        let row = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT binding_id, lease_owner, completed_at \
                 FROM github_sync_outbox \
                 WHERE row_id = $1",
                [row_id.into()],
            ))
            .await?;
        let Some(row) = row else {
            return Ok(false);
        };
        let binding_id: String = row.try_get("", "binding_id")?;
        let lease_owner: Option<String> = row.try_get("", "lease_owner")?;
        let completed_at: Option<DateTime<FixedOffset>> = row.try_get("", "completed_at")?;
        Ok(completed_at.is_none()
            && binding_id == expected_binding_id
            && lease_owner.as_deref() == Some(expected_lease_token))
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

    #[tokio::test]
    async fn fifo_reader_releases_sql_lock() {
        let tmp = tempfile::TempDir::new().expect("tempdir");
        let storage = test_storage(tmp.path()).await;
        let mono = storage.mono_storage();
        let conn = mono.get_connection();

        let r1 = sample_validated_row(
            "/projects/alpha",
            "org/alpha",
            "ssh.github.com:443",
            &"0".repeat(40),
            &"1".repeat(40),
            OutboxEventKind::Upsert,
        );
        let r2 = sample_validated_row(
            "/projects/alpha",
            "org/alpha",
            "ssh.github.com:443",
            &"1".repeat(40),
            &"2".repeat(40),
            OutboxEventKind::Upsert,
        );

        let txn = conn.begin().await.expect("begin seed");
        let m1 = GithubSyncOutboxStorage::insert_in_txn(&txn, 1001, &r1)
            .await
            .expect("insert r1")
            .model()
            .clone();
        let m2 = GithubSyncOutboxStorage::insert_in_txn(&txn, 1002, &r2)
            .await
            .expect("insert r2")
            .model()
            .clone();
        txn.commit().await.expect("commit seed");
        assert!(m2.row_id > m1.row_id);

        // Claim FIFO head for bind-alpha.
        let claimed =
            GithubSyncOutboxStorage::claim_next_fifo(conn, "bind-alpha", Duration::from_secs(60))
                .await
                .expect("claim head")
                .expect("row 1 claimed");
        assert_eq!(claimed.row_id(), m1.row_id);
        assert_eq!(claimed.queue_id(), 1001);

        // Simulate network await while verifying a second connection can lock
        // the claimed row with FOR UPDATE NOWAIT (proves claim txn committed
        // and zero SQL row lock is held across network I/O).
        let network_sim = tokio::spawn(async {
            tokio::time::sleep(Duration::from_millis(25)).await;
        });
        let probe_txn = conn.begin().await.expect("second connection txn");
        let probe_row = probe_txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT row_id, lease_owner FROM github_sync_outbox WHERE row_id = $1 FOR UPDATE NOWAIT",
                [Value::from(m1.row_id)],
            ))
            .await
            .expect("FOR UPDATE NOWAIT must succeed immediately (no row lock held during network await)")
            .expect("row exists");
        assert_eq!(
            probe_row
                .try_get::<Option<String>>("", "lease_owner")
                .unwrap(),
            Some(claimed.lease_token.clone())
        );
        probe_txn.rollback().await.expect("release probe");
        network_sim.await.expect("network sim");

        // While head row 1 is leased and uncompleted, a second claim does NOT leapfrog to row 2.
        let blocked =
            GithubSyncOutboxStorage::claim_next_fifo(conn, "bind-alpha", Duration::from_secs(60))
                .await
                .expect("second claim");
        assert!(
            blocked.is_none(),
            "FIFO reader must not leapfrog an active leased head row"
        );

        // Mark row 1 completed -> FIFO reader now returns row 2 (and never returns completed row 1).
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE github_sync_outbox SET completed_at = now() WHERE row_id = $1",
            [Value::from(m1.row_id)],
        ))
        .await
        .expect("mark row 1 done");

        let next =
            GithubSyncOutboxStorage::claim_next_fifo(conn, "bind-alpha", Duration::from_secs(60))
                .await
                .expect("claim next")
                .expect("row 2 claimed");
        assert_eq!(next.row_id(), m2.row_id);
        assert_eq!(next.queue_id(), 1002);
    }

    #[tokio::test]
    async fn lease_claim_recovery_and_identity() {
        let tmp = tempfile::TempDir::new().expect("tempdir");
        let storage = test_storage(tmp.path()).await;
        let mono = storage.mono_storage();
        let conn = mono.get_connection();

        // Insert two rows with distinct frozen remote & config_identity values on the same binding_id.
        let r1 = sample_validated_row(
            "/projects/alpha",
            "org/alpha-old",
            "ssh.github.com:443",
            &"0".repeat(40),
            &"1".repeat(40),
            OutboxEventKind::Upsert,
        );
        let r2 = sample_validated_row(
            "/projects/alpha",
            "org/alpha-new",
            "github.com:22",
            &"1".repeat(40),
            &"2".repeat(40),
            OutboxEventKind::Upsert,
        );
        assert_ne!(r1.identity().remote, r2.identity().remote);
        assert_ne!(r1.identity().config_identity, r2.identity().config_identity);

        let txn = conn.begin().await.expect("seed txn");
        let m1 = GithubSyncOutboxStorage::insert_in_txn(&txn, 2001, &r1)
            .await
            .expect("insert r1")
            .model()
            .clone();
        let m2 = GithubSyncOutboxStorage::insert_in_txn(&txn, 2002, &r2)
            .await
            .expect("insert r2")
            .model()
            .clone();
        txn.commit().await.expect("commit seed");

        // AC-5: concurrent claimers racing on the same head row yield exactly one winner.
        let t0 = Utc::now();
        let (a, b) = tokio::join!(
            GithubSyncOutboxStorage::claim_next_fifo_at(
                conn,
                "bind-alpha",
                t0,
                Duration::from_secs(30)
            ),
            GithubSyncOutboxStorage::claim_next_fifo_at(
                conn,
                "bind-alpha",
                t0,
                Duration::from_secs(30)
            ),
        );
        let winners: Vec<ClaimedOutboxRow> = [a.expect("claim a"), b.expect("claim b")]
            .into_iter()
            .flatten()
            .collect();
        assert_eq!(
            winners.len(),
            1,
            "concurrent claim must have exactly one winner"
        );
        let first_claim = winners[0].clone();
        assert_eq!(first_claim.row_id(), m1.row_id);
        // AC-3 + AC-4: frozen remote & config_identity preserved from row 1.
        assert_eq!(first_claim.remote(), "org/alpha-old");
        assert_eq!(first_claim.config_identity(), r1.identity().config_identity);

        // AC-6: after lease expiry, uncompleted head row is recoverable with a new token.
        let t_expired = t0 + chrono::Duration::seconds(31);
        let recovered = GithubSyncOutboxStorage::claim_next_fifo_at(
            conn,
            "bind-alpha",
            t_expired,
            Duration::from_secs(30),
        )
        .await
        .expect("recover expired row")
        .expect("row 1 recovered after expiry");
        assert_eq!(recovered.row_id(), m1.row_id);
        assert_ne!(
            recovered.lease_token, first_claim.lease_token,
            "recovery claim must issue a fresh lease token"
        );
        assert_eq!(recovered.remote(), "org/alpha-old");
        assert_eq!(recovered.config_identity(), r1.identity().config_identity);

        // Complete row 1 -> row 2 carries its own distinct frozen remote/config_identity.
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE github_sync_outbox SET completed_at = now() WHERE row_id = $1",
            [Value::from(m1.row_id)],
        ))
        .await
        .expect("complete row 1");

        let second_row = GithubSyncOutboxStorage::claim_next_fifo_at(
            conn,
            "bind-alpha",
            t_expired,
            Duration::from_secs(30),
        )
        .await
        .expect("claim row 2")
        .expect("row 2 claimed");
        assert_eq!(second_row.row_id(), m2.row_id);
        assert_eq!(second_row.remote(), "org/alpha-new");
        assert_eq!(second_row.config_identity(), r2.identity().config_identity);
    }

    #[tokio::test]
    async fn expired_holder_cannot_complete_after_takeover() {
        let tmp = tempfile::TempDir::new().expect("tempdir");
        let storage = test_storage(tmp.path()).await;
        let mono = storage.mono_storage();
        let conn = mono.get_connection();

        let r1 = sample_validated_row(
            "/projects/alpha",
            "org/alpha",
            "ssh.github.com:443",
            &"0".repeat(40),
            &"1".repeat(40),
            OutboxEventKind::Upsert,
        );
        let txn = conn.begin().await.expect("seed txn");
        let seeded = GithubSyncOutboxStorage::insert_in_txn(&txn, 3001, &r1)
            .await
            .expect("insert r1")
            .model()
            .clone();
        txn.commit().await.expect("commit seed");

        // Holder 1 claims the row at t0 with a 30s lease.
        let t0 = Utc::now();
        let holder1 = GithubSyncOutboxStorage::claim_next_fifo_at(
            conn,
            "bind-alpha",
            t0,
            Duration::from_secs(30),
        )
        .await
        .expect("holder1 claim")
        .expect("holder1 got row");
        assert_eq!(holder1.row_id(), seeded.row_id);

        // Lease expires; Holder 2 takes over with a fresh lease_owner token.
        let t1 = t0 + chrono::Duration::seconds(35);
        let holder2 = GithubSyncOutboxStorage::claim_next_fifo_at(
            conn,
            "bind-alpha",
            t1,
            Duration::from_secs(30),
        )
        .await
        .expect("holder2 claim")
        .expect("holder2 took over row");
        assert_eq!(holder2.row_id(), seeded.row_id);
        assert_ne!(
            holder2.lease_token, holder1.lease_token,
            "takeover must replace lease_owner with a new token"
        );

        // AC-3/5/6: Holder 1 (expired stale token) attempts completion in a separate txn -> FenceMismatch;
        // row remains uncompleted and Holder 2's lease_owner/lease_expires_at are untouched.
        let stale_txn = conn.begin().await.expect("stale holder txn");
        let stale_res = GithubSyncOutboxStorage::complete_if_token(
            &stale_txn,
            seeded.row_id,
            &holder1.lease_token,
        )
        .await
        .expect("stale complete call");
        assert_eq!(stale_res, OutboxCompleteOutcome::FenceMismatch);
        stale_txn.commit().await.expect("commit stale txn");

        let inspect = conn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT lease_owner, lease_expires_at, completed_at
                 FROM github_sync_outbox
                 WHERE row_id = $1",
                [Value::from(seeded.row_id)],
            ))
            .await
            .expect("inspect row after stale attempt")
            .expect("row exists");
        assert_eq!(
            inspect
                .try_get::<Option<String>>("", "lease_owner")
                .unwrap(),
            Some(holder2.lease_token.clone()),
            "stale attempt must not clobber holder2 lease_owner"
        );
        assert_eq!(
            inspect
                .try_get::<Option<DateTime<FixedOffset>>>("", "lease_expires_at")
                .unwrap(),
            Some(holder2.lease_expires_at),
            "stale attempt must not clobber holder2 lease_expires_at"
        );
        assert!(
            inspect
                .try_get::<Option<DateTime<FixedOffset>>>("", "completed_at")
                .unwrap()
                .is_none(),
            "stale attempt must not mark row completed"
        );

        // AC-4: Holder 2 completes with its current token inside a transaction.
        let active_txn = conn.begin().await.expect("holder2 txn");
        let ok_res = GithubSyncOutboxStorage::complete_if_token(
            &active_txn,
            seeded.row_id,
            &holder2.lease_token,
        )
        .await
        .expect("holder2 complete call");
        assert_eq!(ok_res, OutboxCompleteOutcome::Completed);
        active_txn.commit().await.expect("commit holder2 txn");

        // Re-completing an already-completed row also returns FenceMismatch.
        let dup_done =
            GithubSyncOutboxStorage::complete_if_token(conn, seeded.row_id, &holder2.lease_token)
                .await
                .expect("duplicate complete");
        assert_eq!(dup_done, OutboxCompleteOutcome::FenceMismatch);

        // AC-7: completed row is never claimed again by OX-34 even after lease expiry.
        let t2 = t1 + chrono::Duration::seconds(120);
        let after_done = GithubSyncOutboxStorage::claim_next_fifo_at(
            conn,
            "bind-alpha",
            t2,
            Duration::from_secs(30),
        )
        .await
        .expect("claim after done");
        assert!(
            after_done.is_none(),
            "completed outbox row must never be reclaimed"
        );
    }
}
