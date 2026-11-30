//! Durable cursor and pre-send in-flight intent storage for outbound GitHub
//! sync (`plan-20260920` `OX-71`, `OX-189`, `OX-14`, `OX-36`;
//! `docs/refactoring/github-sync.md` Q2–Q5).

use std::{marker::PhantomData, ops::Deref};

use chrono::{DateTime, FixedOffset};
use sea_orm::{
    ConnectionTrait, DatabaseTransaction, DbBackend, DbErr, QueryResult, Statement,
    TransactionTrait, Value,
};
use serde::{Deserialize, Serialize};

use crate::{
    callisto::github_sync_cursor,
    common::errors::MegaError,
    jupiter::storage::{
        base_storage::{BaseStorage, StorageConnector},
        github_sync_outbox::{GithubSyncOutboxStorage, OutboxCompleteOutcome},
    },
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

/// Outcome of atomic cursor + outbox + intent completion (`OX-14`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CompletedCursorCas {
    pub cursor: github_sync_cursor::Model,
    pub intent: SyncIntentRecord,
}

/// Pure Q3/Q4/Q5 recovery classification before sending receive-pack (`OX-36`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum CursorRecoveryDecision {
    /// Advertised tip equals `in_flight.new_oid` (crash after GitHub accept):
    /// complete cursor + outbox via `OX-14` CAS without re-sending.
    SelfComplete { new_oid: String },
    /// Advertised tip matches expected `remote_old` (or empty/zeros for first
    /// create): safe to proceed with receive-pack (never a remote delete on
    /// first-create retry).
    ProceedToSend { remote_old: String, is_retry: bool },
    /// Divergence, third remote OID, or `path`/`remote` change: park binding
    /// and do not send receive-pack.
    Park { reason: String },
}

/// Persisted outcome of [`GithubSyncCursorStorage::reconcile_before_send`]
/// (`OX-36`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum CursorReconcileOutcome {
    SelfCompleted(CompletedCursorCas),
    ProceedToSend { remote_old: String, is_retry: bool },
    Parked(github_sync_cursor::Model),
}

pub(crate) fn is_all_zero_oid(oid: &str) -> bool {
    !oid.is_empty() && oid.bytes().all(|b| b == b'0')
}

/// Classify Q3/Q4/Q5 cursor recovery against the currently configured
/// `(current_path, current_remote)` and SSH-advertised `refs/heads/main` tip
/// (`OX-36`).
pub fn classify_cursor_recovery(
    cursor: &github_sync_cursor::Model,
    current_path: &str,
    current_remote: &str,
    advertised_tip: Option<&str>,
) -> CursorRecoveryDecision {
    let adv_normalized = advertised_tip.filter(|tip| !tip.is_empty() && !is_all_zero_oid(tip));

    // AC-3: `path` or `remote` identity change always parks and stays parked.
    if cursor.path != current_path || cursor.remote != current_remote {
        return CursorRecoveryDecision::Park {
            reason: format!(
                "binding identity changed: cursor ({}, {}) != current ({}, {})",
                cursor.path, cursor.remote, current_path, current_remote
            ),
        };
    }

    // Q4/Q5: Active in-flight intent present.
    if let (Some(in_flight_new), Some(in_flight_old)) = (
        cursor.in_flight_new_oid.as_deref(),
        cursor.in_flight_remote_old.as_deref(),
    ) {
        // AC-1: Advertised tip matches in_flight.new_oid -> self-complete without resend.
        if !is_all_zero_oid(in_flight_new) && adv_normalized == Some(in_flight_new) {
            return CursorRecoveryDecision::SelfComplete {
                new_oid: in_flight_new.to_owned(),
            };
        }

        // AC-3: First-create (`remote_old == zeros`) crash before accept retries create,
        // never deletes remote `main`.
        if is_all_zero_oid(in_flight_old) {
            if adv_normalized.is_none() {
                return CursorRecoveryDecision::ProceedToSend {
                    remote_old: in_flight_old.to_owned(),
                    is_retry: true,
                };
            }
            return CursorRecoveryDecision::Park {
                reason: format!(
                    "first-create divergence: advertised {} != in_flight.new_oid {}",
                    adv_normalized.unwrap_or("<empty>"),
                    in_flight_new
                ),
            };
        }

        // Non-zero `remote_old`: if remote is still at `remote_old`, retry idempotently.
        if adv_normalized == Some(in_flight_old) {
            return CursorRecoveryDecision::ProceedToSend {
                remote_old: in_flight_old.to_owned(),
                is_retry: true,
            };
        }

        // AC-2: Third remote OID -> park without sending.
        return CursorRecoveryDecision::Park {
            reason: format!(
                "in-flight divergence: advertised {:?} matches neither remote_old {} nor in_flight.new_oid {}",
                adv_normalized, in_flight_old, in_flight_new
            ),
        };
    }

    // Q3: No active in-flight intent — advertised tip must match `last_pushed`.
    match cursor.last_pushed.as_deref() {
        Some(lp) if !is_all_zero_oid(lp) => {
            if adv_normalized == Some(lp) {
                CursorRecoveryDecision::ProceedToSend {
                    remote_old: lp.to_owned(),
                    is_retry: false,
                }
            } else {
                CursorRecoveryDecision::Park {
                    reason: format!(
                        "remote diverged: advertised {:?} != last_pushed {}",
                        adv_normalized, lp
                    ),
                }
            }
        }
        _ => {
            if adv_normalized.is_none() {
                CursorRecoveryDecision::ProceedToSend {
                    remote_old: advertised_tip.unwrap_or_default().to_owned(),
                    is_retry: false,
                }
            } else {
                CursorRecoveryDecision::Park {
                    reason: format!(
                        "remote non-empty without last_pushed: advertised {:?}",
                        adv_normalized
                    ),
                }
            }
        }
    }
}

/// Caller-supplied preconditions checked read-only inside the completion SQL
/// transaction before issuing a [`CursorCasPermit`] (`OX-189`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CursorCasPrecondition {
    pub expected_last_pushed: Option<String>,
    pub intent_key: SyncIntentKey,
    pub expected_generation: i64,
    pub outbox_row_id: i64,
    pub lease_token: String,
}

/// Transaction-scoped, read-only precondition permit issued by
/// [`GithubSyncCursorStorage::issue_cas_permit_in_txn`] (`OX-189`).
///
/// Bound to `&'txn DatabaseTransaction` at compile time and verified against
/// the issuing transaction's pointer, Postgres backend PID, and virtual
/// transaction ID at runtime so it can never be replayed across transactions
/// or restarts.
#[derive(Debug)]
pub struct CursorCasPermit<'txn> {
    txn_ptr: usize,
    pg_backend_pid: i32,
    pg_virtual_xid: String,
    precondition: CursorCasPrecondition,
    intent_id: i64,
    _marker: PhantomData<&'txn DatabaseTransaction>,
}

impl<'txn> CursorCasPermit<'txn> {
    pub fn precondition(&self) -> &CursorCasPrecondition {
        &self.precondition
    }

    pub fn intent_id(&self) -> i64 {
        self.intent_id
    }

    /// Verify that `txn` is the exact SQL transaction that issued this permit
    /// (`OX-189` AC-6).
    pub async fn verify_txn(&self, txn: &DatabaseTransaction) -> Result<(), CursorStorageError> {
        let ptr = (txn as *const DatabaseTransaction) as usize;
        if ptr != self.txn_ptr {
            return Err(CursorStorageError::TransactionScopeMismatch);
        }
        let (pid, vxid) = current_pg_txn_identity(txn).await?;
        if pid != self.pg_backend_pid || vxid != self.pg_virtual_xid {
            return Err(CursorStorageError::TransactionScopeMismatch);
        }
        Ok(())
    }
}

async fn current_pg_txn_identity(
    txn: &DatabaseTransaction,
) -> Result<(i32, String), CursorStorageError> {
    let row = txn
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT pg_backend_pid() AS pid, virtualtransaction AS vxid \
             FROM pg_locks \
             WHERE pid = pg_backend_pid() \
               AND locktype = 'virtualxid' \
               AND granted \
             LIMIT 1"
                .to_owned(),
        ))
        .await?
        .ok_or_else(|| {
            CursorStorageError::Other("failed to read active Postgres virtualxid".to_owned())
        })?;
    let pid: i32 = row.try_get("", "pid")?;
    let vxid: String = row.try_get("", "vxid")?;
    Ok((pid, vxid))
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

/// Last persisted remote tip observation derived purely from `github_sync_cursor`
/// (`OX-77` AC-2/AC-3). Never implies live SSH freshness.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PersistedRemoteTipObservation {
    pub remote_tip: String,
    pub observed_at: String,
}

impl GithubSyncCursorStorage {
    pub fn new(base: BaseStorage) -> Self {
        Self { base }
    }

    /// Extract the last persisted remote tip observation from a cursor snapshot
    /// without touching SSH (`OX-77` AC-2/AC-3). Returns `None` when no remote
    /// tip has ever been observed for this binding.
    pub fn extract_last_observed_remote_tip(
        cursor: Option<&github_sync_cursor::Model>,
    ) -> Option<PersistedRemoteTipObservation> {
        let cur = cursor?;
        let tip = cur
            .in_flight_remote_old
            .as_deref()
            .or(cur.last_pushed.as_deref())
            .filter(|s| !s.is_empty())?;
        Some(PersistedRemoteTipObservation {
            remote_tip: tip.to_owned(),
            observed_at: cur.updated_at.to_rfc3339(),
        })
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

    /// Read-only in-transaction precondition verification (`OX-189`).
    ///
    /// Verifies inside `txn` without mutating any row:
    /// 1. `cursor.last_pushed == pre.expected_last_pushed`
    /// 2. Active `in_flight` on `github_sync_cursor` AND durable
    ///    `github_sync_intent` match the full 4-tuple `pre.intent_key`
    /// 3. `cursor.generation == pre.expected_generation`
    /// 4. `OX-186` outbox row `pre.outbox_row_id` is uncompleted, belongs to
    ///    `pre.intent_key.binding_id`, and currently holds `pre.lease_token`.
    ///
    /// Issues a [`CursorCasPermit<'txn>`] scoped exclusively to `txn` if and
    /// only if all checks match.
    pub async fn issue_cas_permit_in_txn<'txn>(
        txn: &'txn DatabaseTransaction,
        pre: &CursorCasPrecondition,
    ) -> Result<CursorCasPermit<'txn>, CursorStorageError> {
        let binding_id = &pre.intent_key.binding_id;

        let cursor_row = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!("SELECT {CURSOR_COLUMNS} FROM github_sync_cursor WHERE binding_id = $1"),
                [binding_id.clone().into()],
            ))
            .await?
            .ok_or_else(|| CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.clone(),
                reason: "cursor row not found".to_owned(),
            })?;
        let cursor = cursor_from_row(&cursor_row)?;

        // AC-1: expected last_pushed.
        if cursor.last_pushed != pre.expected_last_pushed {
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.clone(),
                reason: format!(
                    "last_pushed mismatch: expected {:?}, actual {:?}",
                    pre.expected_last_pushed, cursor.last_pushed
                ),
            });
        }

        // AC-2: active in_flight full 4-tuple retry identity.
        let in_flight_matches = cursor.binding_id == pre.intent_key.binding_id
            && cursor.remote == pre.intent_key.remote
            && cursor.in_flight_new_oid.as_deref() == Some(pre.intent_key.local_oid.as_str())
            && cursor.in_flight_remote_old.as_deref() == Some(pre.intent_key.remote_old.as_str());
        if !in_flight_matches {
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.clone(),
                reason: "in_flight retry identity mismatch".to_owned(),
            });
        }

        let intent_row = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT intent_id FROM github_sync_intent \
                 WHERE binding_id = $1 AND remote = $2 AND local_oid = $3 AND remote_old = $4",
                [
                    pre.intent_key.binding_id.clone().into(),
                    pre.intent_key.remote.clone().into(),
                    pre.intent_key.local_oid.clone().into(),
                    pre.intent_key.remote_old.clone().into(),
                ],
            ))
            .await?
            .ok_or_else(|| CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.clone(),
                reason: "matching durable intent row not found".to_owned(),
            })?;
        let intent_id: i64 = intent_row.try_get("", "intent_id")?;

        // AC-3: expected generation.
        if cursor.generation != pre.expected_generation {
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.clone(),
                reason: format!(
                    "generation mismatch: expected {}, actual {}",
                    pre.expected_generation, cursor.generation
                ),
            });
        }

        // AC-4: OX-186 active lease_owner token on the uncompleted outbox row.
        let lease_ok = GithubSyncOutboxStorage::verify_active_lease_in_txn(
            txn,
            pre.outbox_row_id,
            binding_id,
            &pre.lease_token,
        )
        .await
        .map_err(|e| CursorStorageError::Other(e.to_string()))?;
        if !lease_ok {
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.clone(),
                reason: "outbox lease token mismatch or row already completed".to_owned(),
            });
        }

        let (pg_backend_pid, pg_virtual_xid) = current_pg_txn_identity(txn).await?;
        Ok(CursorCasPermit {
            txn_ptr: (txn as *const DatabaseTransaction) as usize,
            pg_backend_pid,
            pg_virtual_xid,
            precondition: pre.clone(),
            intent_id,
            _marker: PhantomData,
        })
    }

    /// Atomically commit a confirmed push inside `txn` by consuming a
    /// same-transaction [`CursorCasPermit<'txn>`] (`OX-14`).
    ///
    /// - Re-verifies `permit.verify_txn(txn)` (AC-1).
    /// - Executes a single-statement cursor SQL CAS updating `last_pushed`,
    ///   clearing `in_flight_*`, resetting state to `idle`, and incrementing
    ///   `generation` (AC-2, AC-3, AC-4).
    /// - Marks the outbox row completed in the same `txn` via `OX-186`
    ///   `complete_if_token` (AC-5).
    /// - Marks the durable `github_sync_intent` record `completed` while
    ///   preserving its original `remote_old` (AC-7).
    ///
    /// On any failure, returns `Err` so the caller rolls back `txn` and leaves
    /// neither cursor nor outbox half-completed (AC-6).
    pub async fn complete_push_with_permit_in_txn<'txn>(
        txn: &'txn DatabaseTransaction,
        permit: CursorCasPermit<'txn>,
    ) -> Result<CompletedCursorCas, CursorStorageError> {
        permit.verify_txn(txn).await?;
        let pre = permit.precondition();
        let binding_id = &pre.intent_key.binding_id;

        let updated_row = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET last_pushed = $4, \
                         in_flight_new_oid = NULL, \
                         in_flight_remote_old = NULL, \
                         in_flight_outbox_row_id = NULL, \
                         state = 'idle', \
                         park_reason = NULL, \
                         generation = generation + 1, \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                       AND last_pushed IS NOT DISTINCT FROM $2 \
                       AND generation = $3 \
                       AND remote = $5 \
                       AND in_flight_new_oid = $4 \
                       AND in_flight_remote_old = $6 \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [
                    binding_id.clone().into(),
                    Value::String(pre.expected_last_pushed.clone()),
                    pre.expected_generation.into(),
                    pre.intent_key.local_oid.clone().into(),
                    pre.intent_key.remote.clone().into(),
                    pre.intent_key.remote_old.clone().into(),
                ],
            ))
            .await?
            .ok_or_else(|| CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.clone(),
                reason: "cursor CAS affected 0 rows (stale generation or concurrent mutation)"
                    .to_owned(),
            })?;
        let updated_cursor = cursor_from_row(&updated_row)?;

        let outbox_outcome =
            GithubSyncOutboxStorage::complete_if_token(txn, pre.outbox_row_id, &pre.lease_token)
                .await
                .map_err(|e| CursorStorageError::Other(e.to_string()))?;
        if outbox_outcome != OutboxCompleteOutcome::Completed {
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.clone(),
                reason: format!(
                    "outbox row {} lease fence mismatch during atomic completion",
                    pre.outbox_row_id
                ),
            });
        }

        let intent_row = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_intent \
                     SET status = 'completed', completed_at = COALESCE(completed_at, now()) \
                     WHERE intent_id = $1 \
                     RETURNING {INTENT_COLUMNS}"
                ),
                [permit.intent_id().into()],
            ))
            .await?
            .ok_or_else(|| CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.clone(),
                reason: format!("durable intent {} missing", permit.intent_id()),
            })?;
        let intent = intent_from_row(&intent_row)?;

        Ok(CompletedCursorCas {
            cursor: updated_cursor,
            intent,
        })
    }

    /// Execute `OX-189` permit issuance and `OX-14` atomic cursor + outbox +
    /// intent completion in a single SQL transaction, rolling back cleanly on
    /// any failure.
    pub async fn complete_push_atomic(
        &self,
        pre: &CursorCasPrecondition,
    ) -> Result<CompletedCursorCas, CursorStorageError> {
        let txn = self.get_connection().begin().await?;
        let result = async {
            let permit = Self::issue_cas_permit_in_txn(&txn, pre).await?;
            Self::complete_push_with_permit_in_txn(&txn, permit).await
        }
        .await;
        match result {
            Ok(completed) => {
                txn.commit().await?;
                Ok(completed)
            }
            Err(err) => {
                let _ = txn.rollback().await;
                Err(err)
            }
        }
    }

    /// Park a binding cursor via generation-fenced SQL CAS (`OX-36`, Q3).
    /// Preserves `last_pushed` and any active `in_flight` fields for operator
    /// inspection/recovery while incrementing `generation`.
    pub async fn park_binding(
        &self,
        binding_id: &str,
        expected_generation: i64,
        reason: &str,
    ) -> Result<github_sync_cursor::Model, CursorStorageError> {
        let row = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET state = 'parked', \
                         park_reason = $3, \
                         generation = generation + 1, \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                       AND generation = $2 \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [binding_id.into(), expected_generation.into(), reason.into()],
            ))
            .await?
            .ok_or_else(|| CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!(
                    "park CAS affected 0 rows for expected generation {expected_generation}"
                ),
            })?;
        cursor_from_row(&row)
    }

    /// Read only the current `generation` for `binding_id` (`OX-26` AC-2
    /// cross-replica cancel generation observation).
    pub async fn current_generation(
        &self,
        binding_id: &str,
    ) -> Result<Option<i64>, CursorStorageError> {
        let row = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT generation FROM github_sync_cursor WHERE binding_id = $1",
                [binding_id.into()],
            ))
            .await?;
        match row {
            Some(r) => Ok(Some(r.try_get("", "generation")?)),
            None => Ok(None),
        }
    }

    /// Operator abort park (`OX-26` AC-2/AC-3, Q7 AC-4/AC-5).
    ///
    /// - When the binding has an active `in_flight` intent (`in_flight_new_oid IS NOT NULL`)
    ///   and is not already `parked`, atomically transitions `state = 'parked'`, sets
    ///   `park_reason`, and increments `generation` while **preserving `last_pushed` and
    ///   `in_flight_*`** so a concurrent remote accept can still Q4 self-complete via `OX-36`.
    /// - When the binding has no cursor row, is already `parked`, or is `idle` with no
    ///   `in_flight`, returns the existing cursor idempotently without modifying it.
    pub async fn operator_abort_park(
        &self,
        binding_id: &str,
        reason: &str,
    ) -> Result<Option<github_sync_cursor::Model>, CursorStorageError> {
        let txn = self.get_connection().begin().await?;
        let locked = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "SELECT {CURSOR_COLUMNS} FROM github_sync_cursor \
                     WHERE binding_id = $1 FOR UPDATE"
                ),
                [binding_id.into()],
            ))
            .await?;
        let Some(row) = locked else {
            txn.commit().await?;
            return Ok(None);
        };
        let cursor = cursor_from_row(&row)?;
        if cursor.state == "parked" || cursor.in_flight_new_oid.is_none() {
            txn.commit().await?;
            return Ok(Some(cursor));
        }

        let updated = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET state = 'parked', \
                         park_reason = $3, \
                         generation = generation + 1, \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                       AND generation = $2 \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [binding_id.into(), cursor.generation.into(), reason.into()],
            ))
            .await?
            .ok_or_else(|| CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!(
                    "operator abort park CAS affected 0 rows for expected generation {}",
                    cursor.generation
                ),
            })?;
        let updated_cursor = cursor_from_row(&updated)?;
        txn.commit().await?;
        Ok(Some(updated_cursor))
    }

    /// Generation-fenced SQL CAS transitioning an active `in_flight` binding
    /// into `parked` with `park_reason = "operator_abort"` (`OX-136` AC-1..AC-8).
    ///
    /// - Rejects bindings that are not actively `in_flight` (`state == 'parked'`
    ///   or `in_flight_* IS NULL`) with [`CursorStorageError::PreconditionMismatch`].
    /// - Compares `expected_generation` in the single SQL `UPDATE … WHERE` predicate;
    ///   stale generation fails with zero cursor mutation (AC-2, AC-7).
    /// - Preserves `last_pushed` and `in_flight_*` intact so a concurrent remote
    ///   accept can still Q4 self-complete via `OX-36` (`self_complete_in_flight`)
    ///   (AC-5, AC-6, AC-8).
    pub async fn operator_abort_in_flight_cas(
        &self,
        binding_id: &str,
        expected_generation: i64,
    ) -> Result<github_sync_cursor::Model, CursorStorageError> {
        let row = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET state = 'parked', \
                         park_reason = 'operator_abort', \
                         generation = generation + 1, \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                       AND generation = $2 \
                       AND state <> 'parked' \
                       AND in_flight_new_oid IS NOT NULL \
                       AND in_flight_remote_old IS NOT NULL \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [binding_id.into(), expected_generation.into()],
            ))
            .await?
            .ok_or_else(|| CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!(
                    "operator abort CAS affected 0 rows for expected generation {expected_generation} \
                     (not in_flight or stale generation)"
                ),
            })?;
        cursor_from_row(&row)
    }

    /// Generation-fenced SQL CAS for operator `cursor_reset` (`OX-137` AC-1..AC-7).
    ///
    /// - Rejects unequal or zero/empty `revalidated_remote_tip` vs `revalidated_local_oid` (AC-3).
    /// - Requires `state = 'parked'` and exact `generation = expected_generation` in
    ///   a single SQL `UPDATE … WHERE` (AC-1, AC-2, AC-7).
    /// - On success, sets `last_pushed = local_oid`, clears all `in_flight_*` columns,
    ///   resets `state = 'idle'` / `park_reason = NULL`, and increments `generation`
    ///   (AC-4, AC-5, AC-6) without sending any receive-pack.
    pub async fn operator_cursor_reset_cas(
        &self,
        binding_id: &str,
        expected_generation: i64,
        revalidated_remote_tip: &str,
        revalidated_local_oid: &str,
    ) -> Result<github_sync_cursor::Model, CursorStorageError> {
        if revalidated_remote_tip.is_empty()
            || revalidated_local_oid.is_empty()
            || is_all_zero_oid(revalidated_local_oid)
            || revalidated_remote_tip != revalidated_local_oid
        {
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!(
                    "cursor_reset requires equal non-zero remote_tip ('{revalidated_remote_tip}') \
                     and local_oid ('{revalidated_local_oid}')"
                ),
            });
        }

        let row = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET last_pushed = $3, \
                         in_flight_new_oid = NULL, \
                         in_flight_remote_old = NULL, \
                         in_flight_outbox_row_id = NULL, \
                         state = 'idle', \
                         park_reason = NULL, \
                         generation = generation + 1, \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                       AND generation = $2 \
                       AND state = 'parked' \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [
                    binding_id.into(),
                    expected_generation.into(),
                    revalidated_local_oid.into(),
                ],
            ))
            .await?
            .ok_or_else(|| CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!(
                    "cursor_reset CAS affected 0 rows for expected parked generation {expected_generation}"
                ),
            })?;
        cursor_from_row(&row)
    }

    /// Single-transaction generation CAS converging a confirmed `OX-106`
    /// `ForceReportOutcome::Success` onto a parked cursor (`OX-102` AC-1).
    ///
    /// Preconditions:
    /// - `new_local_oid` is non-empty and non-zero.
    /// - Target row exists, is currently `state = 'parked'`, and matches
    ///   `expected_generation`.
    ///
    /// On success:
    /// - Advances `last_pushed = new_local_oid`.
    /// - Clears `in_flight_new_oid`, `in_flight_remote_old`, `in_flight_outbox_row_id`.
    /// - Unparks (`state = 'idle'`, `park_reason = NULL`) and increments `generation`.
    /// - Marks any matching durable `github_sync_intent` for
    ///   `(binding_id, remote, new_local_oid, expected_remote_tip)` as `completed`
    ///   while preserving its original `remote_old` (Q5).
    ///
    /// On any precondition mismatch: returns `PreconditionMismatch` with zero mutation.
    pub async fn complete_force_push_cas(
        &self,
        binding_id: &str,
        expected_generation: i64,
        expected_remote_tip: &str,
        new_local_oid: &str,
    ) -> Result<github_sync_cursor::Model, CursorStorageError> {
        if new_local_oid.is_empty() || is_all_zero_oid(new_local_oid) {
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: "force success CAS requires a non-zero new_local_oid".to_owned(),
            });
        }

        let txn = self.get_connection().begin().await?;
        let Some(row) = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET last_pushed = $3, \
                         in_flight_new_oid = NULL, \
                         in_flight_remote_old = NULL, \
                         in_flight_outbox_row_id = NULL, \
                         state = 'idle', \
                         park_reason = NULL, \
                         generation = generation + 1, \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                       AND generation = $2 \
                       AND state = 'parked' \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [
                    binding_id.into(),
                    expected_generation.into(),
                    new_local_oid.into(),
                ],
            ))
            .await?
        else {
            txn.rollback().await?;
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!(
                    "force success CAS affected 0 rows for expected parked generation {expected_generation}"
                ),
            });
        };

        let updated = cursor_from_row(&row)?;
        txn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE github_sync_intent \
             SET status = 'completed', completed_at = COALESCE(completed_at, now()) \
             WHERE binding_id = $1 \
               AND remote = $2 \
               AND local_oid = $3 \
               AND remote_old = $4",
            [
                updated.binding_id.clone().into(),
                updated.remote.clone().into(),
                new_local_oid.into(),
                expected_remote_tip.into(),
            ],
        ))
        .await?;
        txn.commit().await?;
        Ok(updated)
    }

    /// Atomically self-complete an active `in_flight` intent from a Q4 poll
    /// observation without holding a worker outbox lease (`OX-100` AC-1..AC-4).
    ///
    /// Executes a single-transaction identity + generation CAS on
    /// `github_sync_cursor` (`binding_id`, `remote`, `generation`,
    /// `in_flight_new_oid`, `in_flight_remote_old`, `in_flight_outbox_row_id`),
    /// advancing `last_pushed` to `expected_new_oid`, clearing `in_flight_*`,
    /// setting `state = 'idle'`, incrementing `generation`, marking the
    /// matching `github_sync_intent` completed (preserving `remote_old`), and
    /// completing any linked uncompleted outbox row. Zero rows matched rolls
    /// back and returns `PreconditionMismatch` without mutating cursor.
    pub async fn poll_self_complete_cas(
        &self,
        binding_id: &str,
        remote: &str,
        expected_generation: i64,
        expected_new_oid: &str,
        expected_remote_old: &str,
        expected_outbox_row_id: Option<i64>,
    ) -> Result<github_sync_cursor::Model, CursorStorageError> {
        if expected_new_oid.is_empty() || is_all_zero_oid(expected_new_oid) {
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: "poll self-complete CAS requires a non-zero in_flight.new_oid".to_owned(),
            });
        }

        let txn = self.get_connection().begin().await?;
        let Some(row) = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET last_pushed = $4, \
                         in_flight_new_oid = NULL, \
                         in_flight_remote_old = NULL, \
                         in_flight_outbox_row_id = NULL, \
                         state = 'idle', \
                         park_reason = NULL, \
                         generation = generation + 1, \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                       AND remote = $2 \
                       AND generation = $3 \
                       AND in_flight_new_oid = $4 \
                       AND in_flight_remote_old = $5 \
                       AND in_flight_outbox_row_id IS NOT DISTINCT FROM $6 \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [
                    binding_id.into(),
                    remote.into(),
                    expected_generation.into(),
                    expected_new_oid.into(),
                    expected_remote_old.into(),
                    expected_outbox_row_id.into(),
                ],
            ))
            .await?
        else {
            txn.rollback().await?;
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!(
                    "poll self-complete CAS affected 0 rows for expected generation {expected_generation}"
                ),
            });
        };

        let updated = cursor_from_row(&row)?;
        txn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE github_sync_intent \
             SET status = 'completed', completed_at = COALESCE(completed_at, now()) \
             WHERE binding_id = $1 \
               AND remote = $2 \
               AND local_oid = $3 \
               AND remote_old = $4",
            [
                updated.binding_id.clone().into(),
                updated.remote.clone().into(),
                expected_new_oid.into(),
                expected_remote_old.into(),
            ],
        ))
        .await?;

        if let Some(row_id) = expected_outbox_row_id {
            txn.execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "UPDATE github_sync_outbox \
                 SET completed_at = COALESCE(completed_at, now()) \
                 WHERE row_id = $1 \
                   AND binding_id = $2 \
                   AND completed_at IS NULL",
                [row_id.into(), updated.binding_id.clone().into()],
            ))
            .await?;
        }

        txn.commit().await?;
        Ok(updated)
    }

    /// Format the allowlisted `park_reason` carrying the observed third remote
    /// OID (`OX-92` AC-4, `OX-127` AC-2).
    pub fn format_poll_diverged_park_reason(observed_remote_oid: &str) -> String {
        format!("remote_diverged:observed={observed_remote_oid}")
    }

    /// Extract the observed third remote OID from a poll-diverged `park_reason`
    /// (`OX-92` AC-4, `OX-127` AC-2).
    pub fn extract_parked_observed_oid(park_reason: Option<&str>) -> Option<&str> {
        let raw = park_reason?.strip_prefix("remote_diverged:observed=")?;
        if raw.is_empty() { None } else { Some(raw) }
    }

    /// Single-SQL cursor-only generation CAS parking a binding with an active
    /// `in_flight` intent upon observing a third remote OID (`OX-92` AC-2..AC-6).
    ///
    /// Preserves `in_flight_new_oid`, `in_flight_remote_old`,
    /// `in_flight_outbox_row_id`, and `last_pushed`; records the observed third
    /// OID in `park_reason`; increments `generation`. Requires `state <> 'parked'`
    /// so duplicate polls or concurrent updates never trigger a second transition.
    pub async fn poll_park_diverged_with_intent_cas(
        &self,
        binding_id: &str,
        remote: &str,
        expected_generation: i64,
        expected_in_flight_new_oid: &str,
        expected_in_flight_remote_old: &str,
        observed_remote_oid: &str,
    ) -> Result<github_sync_cursor::Model, CursorStorageError> {
        let reason = Self::format_poll_diverged_park_reason(observed_remote_oid);
        let row = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET state = 'parked', \
                         park_reason = $6, \
                         generation = generation + 1, \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                       AND remote = $2 \
                       AND generation = $3 \
                       AND state <> 'parked' \
                       AND in_flight_new_oid = $4 \
                       AND in_flight_remote_old = $5 \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [
                    binding_id.into(),
                    remote.into(),
                    expected_generation.into(),
                    expected_in_flight_new_oid.into(),
                    expected_in_flight_remote_old.into(),
                    reason.into(),
                ],
            ))
            .await?
            .ok_or_else(|| CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!(
                    "poll diverged-with-intent park CAS affected 0 rows for expected generation {expected_generation}"
                ),
            })?;
        cursor_from_row(&row)
    }

    /// Single-SQL cursor-only generation CAS parking a binding WITHOUT any
    /// `in_flight` intent upon observing a third remote OID (`OX-127` AC-1..AC-4).
    ///
    /// - Preserves `last_pushed` and never creates `github_sync_intent` or
    ///   `github_sync_outbox` rows.
    /// - For an existing cursor row, requires `generation = expected_generation`,
    ///   `last_pushed IS NOT DISTINCT FROM expected_last_pushed`, `state <> 'parked'`,
    ///   and `in_flight_new_oid IS NULL AND in_flight_remote_old IS NULL`.
    /// - For a brand-new binding with no cursor row (`expected_generation == 0`
    ///   and `expected_last_pushed.is_none()`), atomically inserts a single
    ///   `parked` row at `generation = 1` with `ON CONFLICT (binding_id) DO NOTHING`.
    pub async fn poll_park_diverged_without_intent_cas(
        &self,
        binding_id: &str,
        path: &str,
        remote: &str,
        expected_generation: i64,
        expected_last_pushed: Option<&str>,
        observed_remote_oid: &str,
    ) -> Result<github_sync_cursor::Model, CursorStorageError> {
        let reason = Self::format_poll_diverged_park_reason(observed_remote_oid);
        let updated = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET state = 'parked', \
                         park_reason = $5, \
                         generation = generation + 1, \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                       AND remote = $2 \
                       AND generation = $3 \
                       AND last_pushed IS NOT DISTINCT FROM $4 \
                       AND state <> 'parked' \
                       AND in_flight_new_oid IS NULL \
                       AND in_flight_remote_old IS NULL \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [
                    binding_id.into(),
                    remote.into(),
                    expected_generation.into(),
                    Value::String(expected_last_pushed.map(str::to_owned)),
                    reason.clone().into(),
                ],
            ))
            .await?;
        if let Some(row) = updated {
            return cursor_from_row(&row);
        }

        if expected_generation == 0 && expected_last_pushed.is_none() {
            let inserted = self
                .get_connection()
                .query_one_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    format!(
                        "INSERT INTO github_sync_cursor \
                             (binding_id, path, remote, last_pushed, generation, state, park_reason) \
                         VALUES ($1, $2, $3, NULL, 1, 'parked', $4) \
                         ON CONFLICT (binding_id) DO NOTHING \
                         RETURNING {CURSOR_COLUMNS}"
                    ),
                    [
                        binding_id.into(),
                        path.into(),
                        remote.into(),
                        reason.into(),
                    ],
                ))
                .await?;
            if let Some(row) = inserted {
                return cursor_from_row(&row);
            }
        }

        Err(CursorStorageError::PreconditionMismatch {
            binding_id: binding_id.to_owned(),
            reason: format!(
                "poll diverged-without-intent park CAS affected 0 rows for expected generation {expected_generation}"
            ),
        })
    }

    /// Single-SQL generation CAS automatically recovering a `parked` binding
    /// WITHOUT any `in_flight` intent back to `idle` when poll observes that
    /// remote `refs/heads/main` has returned to `last_pushed` (`OX-63` AC-1..AC-3).
    ///
    /// Strictly requires `state = 'parked'`, `in_flight_new_oid IS NULL`,
    /// `in_flight_remote_old IS NULL`, `last_pushed = expected_last_pushed`,
    /// and `generation = expected_generation` so it can never form
    /// `idle + in_flight` or overwrite a newer cursor generation.
    pub async fn poll_recover_parked_without_intent_cas(
        &self,
        binding_id: &str,
        remote: &str,
        expected_generation: i64,
        expected_last_pushed: &str,
    ) -> Result<github_sync_cursor::Model, CursorStorageError> {
        let row = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET state = 'idle', \
                         park_reason = NULL, \
                         generation = generation + 1, \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                       AND remote = $2 \
                       AND generation = $3 \
                       AND state = 'parked' \
                       AND last_pushed = $4 \
                       AND in_flight_new_oid IS NULL \
                       AND in_flight_remote_old IS NULL \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [
                    binding_id.into(),
                    remote.into(),
                    expected_generation.into(),
                    expected_last_pushed.into(),
                ],
            ))
            .await?
            .ok_or_else(|| CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!(
                    "poll parked->idle recovery CAS affected 0 rows for expected generation {expected_generation}"
                ),
            })?;
        cursor_from_row(&row)
    }

    /// Single-SQL identity/generation CAS promoting a `parked` binding carrying
    /// a preserved `in_flight` intent back to retryable `state = 'in_flight'`
    /// (`OX-116` AC-1..AC-4).
    ///
    /// Strictly requires `state = 'parked'`, exact `generation`, exact
    /// preserved `(in_flight_new_oid, in_flight_remote_old, in_flight_outbox_row_id)`,
    /// and a matching durable `github_sync_intent` row for the original 4-tuple.
    /// Clears `park_reason`, preserves the exact original `in_flight_*` tuple
    /// without creating any new intent, and increments `generation`.
    pub async fn poll_promote_parked_intent_cas(
        &self,
        binding_id: &str,
        remote: &str,
        expected_generation: i64,
        expected_in_flight_new_oid: &str,
        expected_in_flight_remote_old: &str,
        expected_outbox_row_id: Option<i64>,
    ) -> Result<github_sync_cursor::Model, CursorStorageError> {
        let row = self
            .get_connection()
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE github_sync_cursor \
                     SET state = 'in_flight', \
                         park_reason = NULL, \
                         generation = generation + 1, \
                         updated_at = now() \
                     WHERE binding_id = $1 \
                       AND remote = $2 \
                       AND generation = $3 \
                       AND state = 'parked' \
                       AND in_flight_new_oid = $4 \
                       AND in_flight_remote_old = $5 \
                       AND in_flight_outbox_row_id IS NOT DISTINCT FROM $6 \
                       AND EXISTS ( \
                           SELECT 1 FROM github_sync_intent i \
                           WHERE i.binding_id = $1 \
                             AND i.remote = $2 \
                             AND i.local_oid = $4 \
                             AND i.remote_old = $5 \
                       ) \
                     RETURNING {CURSOR_COLUMNS}"
                ),
                [
                    binding_id.into(),
                    remote.into(),
                    expected_generation.into(),
                    expected_in_flight_new_oid.into(),
                    expected_in_flight_remote_old.into(),
                    expected_outbox_row_id.into(),
                ],
            ))
            .await?
            .ok_or_else(|| CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!(
                    "poll parked-intent retry CAS affected 0 rows for expected generation {expected_generation}"
                ),
            })?;
        cursor_from_row(&row)
    }

    /// Read-only verification that `binding_id` is still `parked` at
    /// `expected_generation` (`OX-45` AC-1/AC-2). Never mutates the cursor row.
    pub async fn verify_parked_generation(
        &self,
        binding_id: &str,
        expected_generation: i64,
    ) -> Result<github_sync_cursor::Model, CursorStorageError> {
        let cursor = self.get_cursor(binding_id).await?.ok_or_else(|| {
            CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: "cursor row not found".to_owned(),
            }
        })?;
        if cursor.state != "parked" {
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!("expected parked binding, found state '{}'", cursor.state),
            });
        }
        if cursor.generation != expected_generation {
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: format!(
                    "generation changed from {expected_generation} to {}",
                    cursor.generation
                ),
            });
        }
        Ok(cursor)
    }

    /// Complete an in-flight push without re-sending receive-pack when GitHub
    /// already advertises `in_flight.new_oid` (`OX-36` AC-1, Q4).
    pub async fn self_complete_in_flight(
        &self,
        pre: &CursorCasPrecondition,
        advertised_tip: &str,
    ) -> Result<CompletedCursorCas, CursorStorageError> {
        if advertised_tip != pre.intent_key.local_oid || is_all_zero_oid(advertised_tip) {
            return Err(CursorStorageError::PreconditionMismatch {
                binding_id: pre.intent_key.binding_id.clone(),
                reason: format!(
                    "cannot self-complete: advertised '{}' != in_flight.new_oid '{}'",
                    advertised_tip, pre.intent_key.local_oid
                ),
            });
        }
        self.complete_push_atomic(pre).await
    }

    /// Reconcile a binding's persisted cursor against current config identity
    /// and SSH-advertised tip prior to sending (`OX-36`).
    pub async fn reconcile_before_send(
        &self,
        binding_id: &str,
        current_path: &str,
        current_remote: &str,
        advertised_tip: Option<&str>,
        cas_pre: Option<&CursorCasPrecondition>,
    ) -> Result<CursorReconcileOutcome, CursorStorageError> {
        let cursor = self.get_cursor(binding_id).await?.ok_or_else(|| {
            CursorStorageError::PreconditionMismatch {
                binding_id: binding_id.to_owned(),
                reason: "cursor row not found".to_owned(),
            }
        })?;

        match classify_cursor_recovery(&cursor, current_path, current_remote, advertised_tip) {
            CursorRecoveryDecision::SelfComplete { new_oid } => {
                let pre = cas_pre.ok_or_else(|| CursorStorageError::PreconditionMismatch {
                    binding_id: binding_id.to_owned(),
                    reason: "self-complete requires active CursorCasPrecondition".to_owned(),
                })?;
                let done = self.self_complete_in_flight(pre, &new_oid).await?;
                Ok(CursorReconcileOutcome::SelfCompleted(done))
            }
            CursorRecoveryDecision::ProceedToSend {
                remote_old,
                is_retry,
            } => Ok(CursorReconcileOutcome::ProceedToSend {
                remote_old,
                is_retry,
            }),
            CursorRecoveryDecision::Park { reason } => {
                let parked = self
                    .park_binding(binding_id, cursor.generation, &reason)
                    .await?;
                Ok(CursorReconcileOutcome::Parked(parked))
            }
        }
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

    async fn seed_claimed_outbox_and_prepared_intent(
        storage: &crate::jupiter::storage::Storage,
        binding_id: &str,
        remote: &str,
        old_oid: &str,
        new_oid: &str,
    ) -> (
        GithubSyncCursorStorage,
        GithubSyncOutboxStorage,
        crate::jupiter::storage::github_sync_outbox::ClaimedOutboxRow,
        PreparedInFlightIntent,
    ) {
        use std::time::Duration;

        use git_internal::hash::HashKind;

        use crate::callisto::github_sync_outbox::{
            BindingIdentitySnapshot, OutboxEventKind, OutboxRowCandidate,
        };

        let base = storage.mono_storage().base.clone();
        let cursor_storage = GithubSyncCursorStorage::new(base.clone());
        let outbox_storage = GithubSyncOutboxStorage { base };

        let identity = BindingIdentitySnapshot::from_frozen(
            binding_id,
            format!("/org/{binding_id}"),
            remote,
            "cfg-digest-1",
        );
        let validated = OutboxRowCandidate::new(
            identity,
            old_oid.to_owned(),
            new_oid.to_owned(),
            OutboxEventKind::Upsert,
        )
        .validate(HashKind::Sha1)
        .expect("validated outbox row");

        let txn = outbox_storage.get_connection().begin().await.unwrap();
        let inserted = GithubSyncOutboxStorage::insert_in_txn(&txn, 100, &validated)
            .await
            .expect("insert outbox");
        txn.commit().await.unwrap();
        let row_id = inserted.model().row_id;

        let claimed = GithubSyncOutboxStorage::claim_next_fifo(
            outbox_storage.get_connection(),
            binding_id,
            Duration::from_secs(60),
        )
        .await
        .unwrap()
        .expect("claimed outbox row");
        assert_eq!(claimed.row_id(), row_id);

        let prepared = cursor_storage
            .prepare_in_flight_intent(&PrepareIntentRequest {
                key: SyncIntentKey {
                    binding_id: binding_id.to_owned(),
                    remote: remote.to_owned(),
                    local_oid: new_oid.to_owned(),
                    remote_old: old_oid.to_owned(),
                },
                path: format!("/org/{binding_id}"),
                config_identity: Some("cfg-digest-1".to_owned()),
                outbox_row_id: Some(row_id),
            })
            .await
            .expect("prepare intent");

        (cursor_storage, outbox_storage, claimed, prepared)
    }

    #[tokio::test]
    async fn cursor_preconditions_and_lease_token() {
        use std::time::Duration;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let old_oid = "0".repeat(40);
        let new_oid = "a".repeat(40);

        let (cursor_storage, outbox_storage, claimed, prepared) =
            seed_claimed_outbox_and_prepared_intent(
                &storage,
                "bind-perm",
                "git@github.com:org/perm.git",
                &old_oid,
                &new_oid,
            )
            .await;

        let valid_pre = CursorCasPrecondition {
            expected_last_pushed: None,
            intent_key: prepared.intent.key.clone(),
            expected_generation: prepared.cursor.generation,
            outbox_row_id: claimed.row_id(),
            lease_token: claimed.lease_token.clone(),
        };

        // Valid precondition issues a permit cleanly.
        {
            let txn = cursor_storage.get_connection().begin().await.unwrap();
            let permit = GithubSyncCursorStorage::issue_cas_permit_in_txn(&txn, &valid_pre)
                .await
                .expect("valid precondition must issue permit");
            assert_eq!(permit.intent_id(), prepared.intent.intent_id);
            txn.rollback().await.unwrap();
        }

        // AC-1: Mismatched expected_last_pushed -> no permit.
        {
            let mut bad = valid_pre.clone();
            bad.expected_last_pushed = Some("f".repeat(40));
            let txn = cursor_storage.get_connection().begin().await.unwrap();
            assert!(matches!(
                GithubSyncCursorStorage::issue_cas_permit_in_txn(&txn, &bad).await,
                Err(CursorStorageError::PreconditionMismatch { .. })
            ));
            txn.rollback().await.unwrap();
        }

        // AC-2: Mismatched intent_key fields (remote / local_oid / remote_old / binding_id) -> no permit.
        for mutate in [
            Box::new(|p: &mut CursorCasPrecondition| {
                p.intent_key.remote = "git@github.com:org/wrong.git".into()
            }) as Box<dyn FnOnce(&mut CursorCasPrecondition)>,
            Box::new(|p: &mut CursorCasPrecondition| p.intent_key.local_oid = "b".repeat(40)),
            Box::new(|p: &mut CursorCasPrecondition| p.intent_key.remote_old = "c".repeat(40)),
            Box::new(|p: &mut CursorCasPrecondition| p.intent_key.binding_id = "bind-other".into()),
        ] {
            let mut bad = valid_pre.clone();
            mutate(&mut bad);
            let txn = cursor_storage.get_connection().begin().await.unwrap();
            assert!(matches!(
                GithubSyncCursorStorage::issue_cas_permit_in_txn(&txn, &bad).await,
                Err(CursorStorageError::PreconditionMismatch { .. })
            ));
            txn.rollback().await.unwrap();
        }

        // AC-3: Mismatched expected_generation -> no permit.
        {
            let mut bad = valid_pre.clone();
            bad.expected_generation += 1;
            let txn = cursor_storage.get_connection().begin().await.unwrap();
            assert!(matches!(
                GithubSyncCursorStorage::issue_cas_permit_in_txn(&txn, &bad).await,
                Err(CursorStorageError::PreconditionMismatch { .. })
            ));
            txn.rollback().await.unwrap();
        }

        // AC-4: Wrong outbox row_id or stale lease_owner token after expiry takeover -> no permit.
        {
            let mut wrong_row = valid_pre.clone();
            wrong_row.outbox_row_id += 999;
            let txn = cursor_storage.get_connection().begin().await.unwrap();
            assert!(matches!(
                GithubSyncCursorStorage::issue_cas_permit_in_txn(&txn, &wrong_row).await,
                Err(CursorStorageError::PreconditionMismatch { .. })
            ));
            txn.rollback().await.unwrap();
        }

        // Expire first lease and let a second holder take over.
        let future = chrono::Utc::now() + chrono::Duration::seconds(120);
        let takeover = GithubSyncOutboxStorage::claim_next_fifo_at(
            outbox_storage.get_connection(),
            "bind-perm",
            future,
            Duration::from_secs(60),
        )
        .await
        .unwrap()
        .expect("second holder takeover");
        assert_ne!(takeover.lease_token, claimed.lease_token);

        // First holder's stale lease token is rejected; second holder's current token succeeds.
        {
            let txn = cursor_storage.get_connection().begin().await.unwrap();
            assert!(matches!(
                GithubSyncCursorStorage::issue_cas_permit_in_txn(&txn, &valid_pre).await,
                Err(CursorStorageError::PreconditionMismatch { .. })
            ));
            let mut new_holder_pre = valid_pre.clone();
            new_holder_pre.lease_token = takeover.lease_token.clone();
            let permit = GithubSyncCursorStorage::issue_cas_permit_in_txn(&txn, &new_holder_pre)
                .await
                .expect("active second holder must receive permit");
            assert_eq!(permit.precondition().lease_token, takeover.lease_token);
            txn.rollback().await.unwrap();
        }
    }

    #[tokio::test]
    async fn cursor_permit_transaction_scope() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let old_oid = "0".repeat(40);
        let new_oid = "d".repeat(40);

        let (cursor_storage, _outbox_storage, claimed, prepared) =
            seed_claimed_outbox_and_prepared_intent(
                &storage,
                "bind-scope",
                "git@github.com:org/scope.git",
                &old_oid,
                &new_oid,
            )
            .await;

        let pre = CursorCasPrecondition {
            expected_last_pushed: None,
            intent_key: prepared.intent.key.clone(),
            expected_generation: prepared.cursor.generation,
            outbox_row_id: claimed.row_id(),
            lease_token: claimed.lease_token.clone(),
        };

        let cursor_before = cursor_storage.get_cursor("bind-scope").await.unwrap();
        let intent_before = cursor_storage
            .get_intent_by_id(prepared.intent.intent_id)
            .await
            .unwrap();

        // AC-7: Run inside an explicit Postgres `READ ONLY` transaction — proves zero writes!
        let txn_a = cursor_storage.get_connection().begin().await.unwrap();
        txn_a
            .execute_raw(Statement::from_string(
                DbBackend::Postgres,
                "SET TRANSACTION READ ONLY".to_owned(),
            ))
            .await
            .unwrap();
        let permit = GithubSyncCursorStorage::issue_cas_permit_in_txn(&txn_a, &pre)
            .await
            .expect("precondition check must be strictly read-only");

        // Same transaction verifies cleanly.
        permit
            .verify_txn(&txn_a)
            .await
            .expect("permit valid inside issuing txn");

        // AC-6: A different concurrent transaction cannot consume `txn_a`'s permit.
        let txn_b = cursor_storage.get_connection().begin().await.unwrap();
        assert!(matches!(
            permit.verify_txn(&txn_b).await,
            Err(CursorStorageError::TransactionScopeMismatch)
        ));
        txn_b.rollback().await.unwrap();

        // Snapshot permit's raw PG identity before ending `txn_a`, then simulate a fresh
        // post-restart transaction and verify stale transaction identity is rejected.
        let stale_pid = permit.pg_backend_pid;
        let stale_vxid = permit.pg_virtual_xid.clone();
        drop(permit);
        txn_a.commit().await.unwrap();

        let txn_after_restart = cursor_storage.get_connection().begin().await.unwrap();
        let forged_stale_permit = CursorCasPermit {
            txn_ptr: (&txn_after_restart as *const DatabaseTransaction) as usize,
            pg_backend_pid: stale_pid,
            pg_virtual_xid: stale_vxid,
            precondition: pre,
            intent_id: prepared.intent.intent_id,
            _marker: PhantomData,
        };
        assert!(matches!(
            forged_stale_permit.verify_txn(&txn_after_restart).await,
            Err(CursorStorageError::TransactionScopeMismatch)
        ));
        txn_after_restart.rollback().await.unwrap();

        // AC-7: Verify cursor and intent rows are completely unchanged.
        assert_eq!(
            cursor_storage.get_cursor("bind-scope").await.unwrap(),
            cursor_before
        );
        assert_eq!(
            cursor_storage
                .get_intent_by_id(prepared.intent.intent_id)
                .await
                .unwrap(),
            intent_before
        );
    }

    #[tokio::test]
    async fn cursor_success_cas_and_stale_generation() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let zero_oid = "0".repeat(40);
        let oid_1 = "e".repeat(40);

        let (cursor_storage, outbox_storage, claimed, prepared) =
            seed_claimed_outbox_and_prepared_intent(
                &storage,
                "bind-cas",
                "git@github.com:org/cas.git",
                &zero_oid,
                &oid_1,
            )
            .await;

        let valid_pre = CursorCasPrecondition {
            expected_last_pushed: None,
            intent_key: prepared.intent.key.clone(),
            expected_generation: prepared.cursor.generation,
            outbox_row_id: claimed.row_id(),
            lease_token: claimed.lease_token.clone(),
        };

        // Stale generation is rejected without mutating cursor or outbox.
        let mut stale_gen = valid_pre.clone();
        stale_gen.expected_generation += 1;
        assert!(matches!(
            cursor_storage.complete_push_atomic(&stale_gen).await,
            Err(CursorStorageError::PreconditionMismatch { .. })
        ));
        assert_eq!(
            cursor_storage
                .get_cursor("bind-cas")
                .await
                .unwrap()
                .unwrap()
                .last_pushed,
            None
        );

        // Valid permit atomically updates last_pushed, clears in_flight, increments generation,
        // completes the outbox row, and preserves original remote_old in completed intent record.
        let completed = cursor_storage
            .complete_push_atomic(&valid_pre)
            .await
            .expect("valid CAS succeeds");
        assert_eq!(
            completed.cursor.last_pushed.as_deref(),
            Some(oid_1.as_str())
        );
        assert_eq!(completed.cursor.in_flight_new_oid, None);
        assert_eq!(completed.cursor.in_flight_remote_old, None);
        assert_eq!(completed.cursor.in_flight_outbox_row_id, None);
        assert_eq!(completed.cursor.generation, prepared.cursor.generation + 1);
        assert_eq!(completed.cursor.state, "idle");
        assert_eq!(completed.intent.status, "completed");
        assert_eq!(completed.intent.key.remote_old, zero_oid);

        // Outbox row is now completed and no longer claimable by OX-34.
        let still_claimable = GithubSyncOutboxStorage::claim_next_fifo(
            outbox_storage.get_connection(),
            "bind-cas",
            std::time::Duration::from_secs(60),
        )
        .await
        .unwrap();
        assert!(still_claimable.is_none());

        // Re-running with now-stale generation fails cleanly.
        assert!(matches!(
            cursor_storage.complete_push_atomic(&valid_pre).await,
            Err(CursorStorageError::PreconditionMismatch { .. })
        ));

        // Durable intent record still exposes original `remote_old` (AC-7).
        let persisted_intent = cursor_storage
            .get_intent_for_outbox_row(claimed.row_id())
            .await
            .unwrap()
            .expect("completed intent preserved");
        assert_eq!(persisted_intent.key.remote_old, zero_oid);
        assert_eq!(persisted_intent.status, "completed");
    }

    #[tokio::test]
    async fn cursor_and_outbox_completion_atomic_rollback() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let zero_oid = "0".repeat(40);
        let oid_1 = "f".repeat(40);

        let (cursor_storage, outbox_storage, claimed, prepared) =
            seed_claimed_outbox_and_prepared_intent(
                &storage,
                "bind-atomic",
                "git@github.com:org/atomic.git",
                &zero_oid,
                &oid_1,
            )
            .await;

        let pre = CursorCasPrecondition {
            expected_last_pushed: None,
            intent_key: prepared.intent.key.clone(),
            expected_generation: prepared.cursor.generation,
            outbox_row_id: claimed.row_id(),
            lease_token: claimed.lease_token.clone(),
        };
        let conn = cursor_storage.get_connection();

        let assert_uncompleted = || async {
            let cur = cursor_storage
                .get_cursor("bind-atomic")
                .await
                .unwrap()
                .expect("cursor row exists");
            assert_eq!(cur.last_pushed, None, "cursor must not be half-committed");
            assert_eq!(cur.in_flight_new_oid.as_deref(), Some(oid_1.as_str()));
            assert_eq!(cur.in_flight_remote_old.as_deref(), Some(zero_oid.as_str()));
            assert_eq!(cur.generation, prepared.cursor.generation);

            let outbox_completed: bool = outbox_storage
                .get_connection()
                .query_one_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    "SELECT completed_at IS NOT NULL AS done FROM github_sync_outbox WHERE row_id = $1",
                    [claimed.row_id().into()],
                ))
                .await
                .unwrap()
                .unwrap()
                .try_get("", "done")
                .unwrap();
            assert!(!outbox_completed, "outbox row must not be half-completed");

            let intent = cursor_storage
                .get_intent_by_id(prepared.intent.intent_id)
                .await
                .unwrap()
                .unwrap();
            assert_eq!(intent.status, "in_flight");
        };

        // Fault 1: Outbox completion fails AFTER cursor CAS ran in the same txn -> BOTH roll back!
        for sql in [
            r#"
            CREATE OR REPLACE FUNCTION ox14_fail_outbox_update() RETURNS trigger AS $$
            BEGIN
                IF NEW.completed_at IS NOT NULL THEN
                    RAISE EXCEPTION 'ox14 injected outbox completion failure';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
            "#,
            r#"
            CREATE TRIGGER trg_ox14_fail_outbox_update
                BEFORE UPDATE ON github_sync_outbox
                FOR EACH ROW EXECUTE FUNCTION ox14_fail_outbox_update()
            "#,
        ] {
            conn.execute_raw(Statement::from_string(DbBackend::Postgres, sql.to_owned()))
                .await
                .unwrap();
        }
        assert!(cursor_storage.complete_push_atomic(&pre).await.is_err());
        assert_uncompleted().await;
        conn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            "DROP TRIGGER trg_ox14_fail_outbox_update ON github_sync_outbox".to_owned(),
        ))
        .await
        .unwrap();

        // Fault 2: Cursor update fails -> BOTH roll back!
        for sql in [
            r#"
            CREATE OR REPLACE FUNCTION ox14_fail_cursor_update() RETURNS trigger AS $$
            BEGIN
                IF NEW.last_pushed IS NOT NULL THEN
                    RAISE EXCEPTION 'ox14 injected cursor update failure';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
            "#,
            r#"
            CREATE TRIGGER trg_ox14_fail_cursor_update
                BEFORE UPDATE ON github_sync_cursor
                FOR EACH ROW EXECUTE FUNCTION ox14_fail_cursor_update()
            "#,
        ] {
            conn.execute_raw(Statement::from_string(DbBackend::Postgres, sql.to_owned()))
                .await
                .unwrap();
        }
        assert!(cursor_storage.complete_push_atomic(&pre).await.is_err());
        assert_uncompleted().await;
        conn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            "DROP TRIGGER trg_ox14_fail_cursor_update ON github_sync_cursor".to_owned(),
        ))
        .await
        .unwrap();

        // Recovery after restart / clearing faults commits both atomically.
        let done = cursor_storage
            .complete_push_atomic(&pre)
            .await
            .expect("atomic completion succeeds after clearing faults");
        assert_eq!(done.cursor.last_pushed.as_deref(), Some(oid_1.as_str()));
        assert_eq!(done.cursor.generation, prepared.cursor.generation + 1);
        assert_eq!(done.cursor.in_flight_new_oid, None);
        assert_eq!(done.intent.status, "completed");
        assert_eq!(done.intent.key.remote_old, zero_oid);
    }

    #[tokio::test]
    async fn first_create_retry_and_remote_change_park() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let zero_oid = "0".repeat(40);
        let oid_1 = "1".repeat(40);
        let oid_third = "9".repeat(40);

        // Scenario 1 (AC-3a + AC-1): First-create (`remote_old = zeros`):
        // - Crash before GitHub accept (advertised empty/zeros) -> retries create (`remote_old = zeros`),
        //   never deletes remote `main`.
        // - Crash after GitHub accept (advertised == `in_flight.new_oid`) -> self-completes CAS
        //   without re-sending receive-pack!
        let (cursor_storage, outbox_storage, claimed1, prep1) =
            seed_claimed_outbox_and_prepared_intent(
                &storage,
                "bind-fc",
                "git@github.com:org/fc.git",
                &zero_oid,
                &oid_1,
            )
            .await;

        let pre1 = CursorCasPrecondition {
            expected_last_pushed: None,
            intent_key: prep1.intent.key.clone(),
            expected_generation: prep1.cursor.generation,
            outbox_row_id: claimed1.row_id(),
            lease_token: claimed1.lease_token.clone(),
        };

        let retry_empty = cursor_storage
            .reconcile_before_send(
                "bind-fc",
                "/org/bind-fc",
                "git@github.com:org/fc.git",
                None,
                Some(&pre1),
            )
            .await
            .expect("first-create retry on empty remote");
        assert_eq!(
            retry_empty,
            CursorReconcileOutcome::ProceedToSend {
                remote_old: zero_oid.clone(),
                is_retry: true,
            },
            "first-create crash before accept must retry create with remote_old=zeros"
        );
        // Same if remote explicitly advertises 40 zeros.
        let retry_zeros = cursor_storage
            .reconcile_before_send(
                "bind-fc",
                "/org/bind-fc",
                "git@github.com:org/fc.git",
                Some(&zero_oid),
                Some(&pre1),
            )
            .await
            .expect("first-create retry on all-zero advertise");
        assert_eq!(
            retry_zeros,
            CursorReconcileOutcome::ProceedToSend {
                remote_old: zero_oid.clone(),
                is_retry: true,
            }
        );

        // Now GitHub already has `in_flight.new_oid` (`oid_1`): self-complete without re-send!
        let self_done = cursor_storage
            .reconcile_before_send(
                "bind-fc",
                "/org/bind-fc",
                "git@github.com:org/fc.git",
                Some(&oid_1),
                Some(&pre1),
            )
            .await
            .expect("self-complete when advertise == in_flight.new_oid");
        let CursorReconcileOutcome::SelfCompleted(done) = self_done else {
            panic!("expected SelfCompleted, got {self_done:?}");
        };
        assert_eq!(done.cursor.last_pushed.as_deref(), Some(oid_1.as_str()));
        assert_eq!(done.cursor.in_flight_new_oid, None);
        assert_eq!(done.cursor.state, "idle");
        assert_eq!(done.intent.key.remote_old, zero_oid);
        assert!(
            GithubSyncOutboxStorage::claim_next_fifo(
                outbox_storage.get_connection(),
                "bind-fc",
                std::time::Duration::from_secs(60),
            )
            .await
            .unwrap()
            .is_none(),
            "self-complete must atomically mark outbox completed"
        );

        // Scenario 2 (AC-2): Third remote OID during active in-flight parks binding and does NOT send.
        let (_cs2, _ob2, claimed2, prep2) = seed_claimed_outbox_and_prepared_intent(
            &storage,
            "bind-div",
            "git@github.com:org/div.git",
            &zero_oid,
            &oid_1,
        )
        .await;
        let pre2 = CursorCasPrecondition {
            expected_last_pushed: None,
            intent_key: prep2.intent.key.clone(),
            expected_generation: prep2.cursor.generation,
            outbox_row_id: claimed2.row_id(),
            lease_token: claimed2.lease_token.clone(),
        };
        let parked_div = cursor_storage
            .reconcile_before_send(
                "bind-div",
                "/org/bind-div",
                "git@github.com:org/div.git",
                Some(&oid_third),
                Some(&pre2),
            )
            .await
            .expect("third remote OID parks binding");
        let CursorReconcileOutcome::Parked(p_div) = parked_div else {
            panic!("expected Parked, got {parked_div:?}");
        };
        assert_eq!(p_div.state, "parked");
        assert!(p_div.park_reason.is_some());
        assert_eq!(p_div.last_pushed, None);
        assert_eq!(p_div.generation, prep2.cursor.generation + 1);

        // Scenario 3 (AC-3b): `remote` change or `path` change parks and STAYS parked even when
        // GitHub advertises `last_pushed`.
        let parked_remote = cursor_storage
            .reconcile_before_send(
                "bind-fc",
                "/org/bind-fc",
                "git@github.com:org/renamed-remote.git",
                Some(&oid_1),
                None,
            )
            .await
            .expect("remote change parks binding");
        let CursorReconcileOutcome::Parked(p_rem) = parked_remote else {
            panic!("expected Parked on remote change, got {parked_remote:?}");
        };
        assert_eq!(p_rem.state, "parked");
        assert!(
            p_rem
                .park_reason
                .as_deref()
                .unwrap_or_default()
                .contains("binding identity changed")
        );

        // Reconciling again with changed remote stays parked (never auto-resumes).
        let still_parked_remote = cursor_storage
            .reconcile_before_send(
                "bind-fc",
                "/org/bind-fc",
                "git@github.com:org/renamed-remote.git",
                Some(&oid_1),
                None,
            )
            .await
            .expect("remote change stays parked");
        assert!(matches!(
            still_parked_remote,
            CursorReconcileOutcome::Parked(_)
        ));

        // Changing `path` also parks and stays parked.
        let still_parked_path = cursor_storage
            .reconcile_before_send(
                "bind-fc",
                "/org/renamed-path",
                "git@github.com:org/fc.git",
                Some(&oid_1),
                None,
            )
            .await
            .expect("path change parks binding");
        assert!(matches!(
            still_parked_path,
            CursorReconcileOutcome::Parked(_)
        ));
    }

    /// `OX-136` VER-1 (AC-1, AC-3..AC-6): generation-fenced CAS transitions
    /// active `in_flight` -> `parked` with `park_reason = "operator_abort"`,
    /// leaving `last_pushed` unchanged and preserving `in_flight_*` intact.
    #[tokio::test]
    async fn operator_abort_parks_and_preserves_inflight() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

        let oid_old = "a".repeat(40);
        let oid_new = "b".repeat(40);
        cursor_storage
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state, config_identity) \
                 VALUES ('bind-ox136-a', '/org/a', 'acme/a', $1, 4, 'idle', 'cfg-a')",
                [oid_old.clone().into()],
            ))
            .await
            .unwrap();

        // AC-1: idle cursor without active `in_flight` is rejected without mutation.
        let idle_err = cursor_storage
            .operator_abort_in_flight_cas("bind-ox136-a", 4)
            .await
            .expect_err("idle cursor must not be aborted by in_flight CAS");
        assert!(matches!(
            idle_err,
            CursorStorageError::PreconditionMismatch { .. }
        ));

        // Prepare active `in_flight` intent (`oid_old -> oid_new`).
        let prep = cursor_storage
            .prepare_in_flight_intent(&PrepareIntentRequest {
                key: SyncIntentKey {
                    binding_id: "bind-ox136-a".to_owned(),
                    remote: "acme/a".to_owned(),
                    local_oid: oid_new.clone(),
                    remote_old: oid_old.clone(),
                },
                path: "/org/a".to_owned(),
                config_identity: Some("cfg-a".to_owned()),
                outbox_row_id: Some(901),
            })
            .await
            .expect("prepare in_flight");
        assert_eq!(prep.cursor.generation, 4);

        // AC-3..AC-6: CAS parks with `operator_abort`, keeps `last_pushed`, keeps `in_flight_*`.
        let parked = cursor_storage
            .operator_abort_in_flight_cas("bind-ox136-a", 4)
            .await
            .expect("operator abort CAS succeeds");
        assert_eq!(parked.state, "parked");
        assert_eq!(parked.park_reason.as_deref(), Some("operator_abort"));
        assert_eq!(parked.generation, 5);
        assert_eq!(parked.last_pushed.as_deref(), Some(oid_old.as_str()));
        assert_eq!(parked.in_flight_new_oid.as_deref(), Some(oid_new.as_str()));
        assert_eq!(
            parked.in_flight_remote_old.as_deref(),
            Some(oid_old.as_str())
        );
        assert_eq!(parked.in_flight_outbox_row_id, Some(901));
    }

    /// `OX-136` VER-2 (AC-2, AC-7): stale generation CAS fails with zero cursor
    /// mutation, and already-parked cursor is also rejected without mutating.
    #[tokio::test]
    async fn operator_abort_stale_generation_no_mutation() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

        let oid_old = "0".repeat(40);
        let oid_new = "c".repeat(40);
        let prep = cursor_storage
            .prepare_in_flight_intent(&PrepareIntentRequest {
                key: SyncIntentKey {
                    binding_id: "bind-ox136-b".to_owned(),
                    remote: "acme/b".to_owned(),
                    local_oid: oid_new.clone(),
                    remote_old: oid_old.clone(),
                },
                path: "/org/b".to_owned(),
                config_identity: Some("cfg-b".to_owned()),
                outbox_row_id: Some(902),
            })
            .await
            .expect("prepare in_flight");
        let before = prep.cursor.clone();

        // Wrong generation (expected 99, actual 0) -> PreconditionMismatch & zero mutation.
        let err = cursor_storage
            .operator_abort_in_flight_cas("bind-ox136-b", before.generation + 99)
            .await
            .expect_err("stale generation must fail");
        assert!(matches!(
            err,
            CursorStorageError::PreconditionMismatch { .. }
        ));
        let after_stale = cursor_storage
            .get_cursor("bind-ox136-b")
            .await
            .unwrap()
            .expect("cursor exists");
        assert_eq!(before, after_stale, "stale CAS must not mutate cursor");

        // Park once at actual generation, then attempt a second CAS at new generation -> rejected.
        let parked = cursor_storage
            .operator_abort_in_flight_cas("bind-ox136-b", before.generation)
            .await
            .expect("first park succeeds");
        let err2 = cursor_storage
            .operator_abort_in_flight_cas("bind-ox136-b", parked.generation)
            .await
            .expect_err("already-parked cursor must not be mutated again");
        assert!(matches!(
            err2,
            CursorStorageError::PreconditionMismatch { .. }
        ));
        let after_second = cursor_storage
            .get_cursor("bind-ox136-b")
            .await
            .unwrap()
            .expect("cursor exists");
        assert_eq!(parked, after_second);
    }

    /// `OX-136` VER-3 (AC-8): after `operator_abort_in_flight_cas` parks the
    /// binding while preserving `in_flight_*`, if remote subsequently advertises
    /// `in_flight.new_oid`, `OX-36` Q4 self-complete still CAS-es cleanly.
    #[tokio::test]
    async fn operator_abort_parked_q4_self_complete() {
        use git_internal::hash::HashKind;

        use crate::{
            callisto::github_sync_outbox::{
                BindingIdentitySnapshot, OutboxEventKind, OutboxRowCandidate,
            },
            config::{GithubSyncBinding, GithubSyncConfig},
            jupiter::storage::github_sync_outbox::GithubSyncOutboxStorage,
        };

        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
        let mono = storage.mono_storage();
        let conn = mono.base.get_connection();

        let oid_old = "0".repeat(40);
        let oid_new = "d".repeat(40);
        let binding = GithubSyncBinding {
            id: "bind-ox136-c".to_owned(),
            path: "/project/c".to_owned(),
            remote: "acme/c".to_owned(),
        };
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            bindings: vec![binding.clone()],
            ..GithubSyncConfig::default()
        };
        let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
        let cand = OutboxRowCandidate::new(
            identity.clone(),
            oid_old.clone(),
            oid_new.clone(),
            OutboxEventKind::Upsert,
        )
        .validate(HashKind::Sha1)
        .unwrap();
        let outbox_row_id = {
            let txn = conn.begin().await.unwrap();
            let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 9136, &cand)
                .await
                .unwrap();
            txn.commit().await.unwrap();
            res.model().row_id
        };
        let claimed = GithubSyncOutboxStorage::claim_next_fifo(
            conn,
            "bind-ox136-c",
            std::time::Duration::from_secs(60),
        )
        .await
        .unwrap()
        .expect("claimed outbox row");

        let prep = cursor_storage
            .prepare_in_flight_intent(&PrepareIntentRequest {
                key: SyncIntentKey {
                    binding_id: "bind-ox136-c".to_owned(),
                    remote: "acme/c".to_owned(),
                    local_oid: oid_new.clone(),
                    remote_old: oid_old.clone(),
                },
                path: "/project/c".to_owned(),
                config_identity: Some(identity.config_identity.clone()),
                outbox_row_id: Some(outbox_row_id),
            })
            .await
            .expect("prepare in_flight");

        // Operator aborts via OX-136 CAS -> parked with preserved `in_flight_*`.
        let parked = cursor_storage
            .operator_abort_in_flight_cas("bind-ox136-c", prep.cursor.generation)
            .await
            .expect("operator abort CAS");
        assert_eq!(parked.state, "parked");
        assert_eq!(parked.park_reason.as_deref(), Some("operator_abort"));
        assert_eq!(parked.generation, 1);
        assert_eq!(parked.in_flight_new_oid.as_deref(), Some(oid_new.as_str()));

        // Remote actually accepted `oid_new` -> OX-36 `self_complete_in_flight` still CAS-es!
        let cas_pre = CursorCasPrecondition {
            expected_last_pushed: parked.last_pushed.clone(),
            intent_key: prep.intent.key.clone(),
            expected_generation: parked.generation,
            outbox_row_id,
            lease_token: claimed.lease_token,
        };
        let completed = cursor_storage
            .self_complete_in_flight(&cas_pre, &oid_new)
            .await
            .expect("OX-36 Q4 self-complete must succeed on operator_abort-parked cursor");
        assert_eq!(completed.cursor.state, "idle");
        assert_eq!(completed.cursor.park_reason, None);
        assert_eq!(
            completed.cursor.last_pushed.as_deref(),
            Some(oid_new.as_str())
        );
        assert_eq!(completed.cursor.in_flight_new_oid, None);
        assert_eq!(completed.cursor.generation, 2);
        assert_eq!(completed.intent.key.remote_old, oid_old);
        assert_eq!(completed.intent.status, "completed");
    }

    /// `OX-137` VER-1 (AC-1..AC-6): `operator_cursor_reset_cas` transitions a
    /// parked binding with matching remote/local OIDs to `idle`, sets
    /// `last_pushed = local_oid`, clears all `in_flight_*`, and increments `generation`.
    #[tokio::test]
    async fn operator_cursor_reset_cas_unparks_without_inflight() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

        let oid_old = "a".repeat(40);
        let oid_converged = "b".repeat(40);
        let prep = cursor_storage
            .prepare_in_flight_intent(&PrepareIntentRequest {
                key: SyncIntentKey {
                    binding_id: "bind-ox137-ok".to_owned(),
                    remote: "acme/ox137".to_owned(),
                    local_oid: oid_converged.clone(),
                    remote_old: oid_old.clone(),
                },
                path: "/project/ox137".to_owned(),
                config_identity: Some("cfg-ox137".to_owned()),
                outbox_row_id: Some(9137),
            })
            .await
            .expect("prepare");
        let parked = cursor_storage
            .operator_abort_in_flight_cas("bind-ox137-ok", prep.cursor.generation)
            .await
            .expect("parked with preserved in_flight");
        assert_eq!(parked.state, "parked");
        assert_eq!(parked.generation, 1);
        assert!(parked.in_flight_new_oid.is_some());

        let reset = cursor_storage
            .operator_cursor_reset_cas(
                "bind-ox137-ok",
                parked.generation,
                &oid_converged,
                &oid_converged,
            )
            .await
            .expect("cursor_reset CAS succeeds");
        assert_eq!(reset.state, "idle");
        assert_eq!(reset.park_reason, None);
        assert_eq!(reset.last_pushed.as_deref(), Some(oid_converged.as_str()));
        assert_eq!(reset.in_flight_new_oid, None);
        assert_eq!(reset.in_flight_remote_old, None);
        assert_eq!(reset.in_flight_outbox_row_id, None);
        assert_eq!(reset.generation, 2);
    }

    /// `OX-137` VER-2 (AC-1, AC-2, AC-3, AC-7): rejects non-parked bindings,
    /// stale generation, and unequal/zero tips with ZERO cursor mutation.
    #[tokio::test]
    async fn operator_cursor_reset_stale_precondition_no_mutation() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

        let oid_a = "1".repeat(40);
        let oid_b = "2".repeat(40);
        let oid_zero = "0".repeat(40);
        cursor_storage
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state) \
                 VALUES ('bind-ox137-neg', '/project/ox137n', 'acme/ox137n', $1, 5, 'idle')",
                [oid_a.clone().into()],
            ))
            .await
            .unwrap();
        let idle_before = cursor_storage
            .get_cursor("bind-ox137-neg")
            .await
            .unwrap()
            .expect("idle cursor");

        // AC-1: idle (non-parked) binding -> PreconditionMismatch, zero mutation.
        let err_idle = cursor_storage
            .operator_cursor_reset_cas("bind-ox137-neg", 5, &oid_b, &oid_b)
            .await
            .expect_err("idle binding must be rejected");
        assert!(matches!(
            err_idle,
            CursorStorageError::PreconditionMismatch { .. }
        ));
        assert_eq!(
            cursor_storage
                .get_cursor("bind-ox137-neg")
                .await
                .unwrap()
                .unwrap(),
            idle_before
        );

        // Park at generation 6.
        let parked = cursor_storage
            .park_binding("bind-ox137-neg", 5, "remote_diverged")
            .await
            .expect("parked");
        assert_eq!(parked.generation, 6);

        // AC-2: stale generation -> PreconditionMismatch, zero mutation.
        let err_stale = cursor_storage
            .operator_cursor_reset_cas("bind-ox137-neg", 5, &oid_b, &oid_b)
            .await
            .expect_err("stale generation must fail");
        assert!(matches!(
            err_stale,
            CursorStorageError::PreconditionMismatch { .. }
        ));

        // AC-3: unequal remote vs local tip -> PreconditionMismatch, zero mutation.
        let err_unequal = cursor_storage
            .operator_cursor_reset_cas("bind-ox137-neg", 6, &oid_a, &oid_b)
            .await
            .expect_err("unequal tips must fail");
        assert!(matches!(
            err_unequal,
            CursorStorageError::PreconditionMismatch { .. }
        ));

        // AC-3: all-zero OID -> PreconditionMismatch, zero mutation.
        let err_zero = cursor_storage
            .operator_cursor_reset_cas("bind-ox137-neg", 6, &oid_zero, &oid_zero)
            .await
            .expect_err("zero oid must fail");
        assert!(matches!(
            err_zero,
            CursorStorageError::PreconditionMismatch { .. }
        ));

        // AC-7: cursor row stayed 100% untouched through all rejected attempts.
        assert_eq!(
            cursor_storage
                .get_cursor("bind-ox137-neg")
                .await
                .unwrap()
                .unwrap(),
            parked
        );
    }
}
