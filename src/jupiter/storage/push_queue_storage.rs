use std::ops::Deref;

use sea_orm::{
    ColumnTrait, ConnectionTrait, DatabaseTransaction, DbBackend, EntityTrait, PaginatorTrait,
    QueryFilter, QueryOrder, QuerySelect, Statement, TransactionTrait, Value,
};
use serde_json::Value as JsonValue;

use crate::{
    callisto::{
        authz_notify_outbox, push_queue, queue_control,
        sea_orm_active_enums::{PushQueueKindEnum, PushQueueStatusEnum},
    },
    common::{errors::MegaError, utils::MEGA_BRANCH_NAME},
    jupiter::storage::base_storage::{BaseStorage, StorageConnector},
};

/// MonoWriteQueue B3 serialization lock (trunk-push ADR-TP-03).
/// Distinct from monorepo initialization advisory lock keys.
pub const MONO_WRITE_LOCK_KEY1: i32 = 1297043024;
pub const MONO_WRITE_LOCK_KEY2: i32 = 1229867349;
pub const MONO_WRITE_LOCK_SQL: &str = "SELECT pg_advisory_xact_lock(1297043024, 1229867349)";
pub const MONO_WRITE_TRY_LOCK_SQL: &str =
    "SELECT pg_try_advisory_xact_lock(1297043024, 1229867349) AS locked";

/// Production uses fixed key2. Unit tests isolate per `current_schema()` so
/// parallel schemas on one Postgres do not contend for the same advisory lock.
fn mono_write_lock_sql() -> String {
    #[cfg(test)]
    {
        format!(
            "SELECT pg_advisory_xact_lock({}, hashtext(current_schema()))",
            MONO_WRITE_LOCK_KEY1
        )
    }
    #[cfg(not(test))]
    {
        MONO_WRITE_LOCK_SQL.to_owned()
    }
}

fn mono_write_try_lock_sql() -> String {
    #[cfg(test)]
    {
        format!(
            "SELECT pg_try_advisory_xact_lock({}, hashtext(current_schema())) AS locked",
            MONO_WRITE_LOCK_KEY1
        )
    }
    #[cfg(not(test))]
    {
        MONO_WRITE_TRY_LOCK_SQL.to_owned()
    }
}

/// Result of the B1 conditional INSERT (or its zero-row classification).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EnqueueOutcome {
    /// New row inserted; caller proceeds to B2 with this id.
    Inserted { id: i64 },
    /// Three-state hit on Queued/Running — adopt the existing row.
    Adopted { id: i64 },
    /// Three-state hit on Done — replay the persisted landing tip.
    Replay {
        id: i64,
        landed_commit_id: Option<String>,
    },
    /// Admission refused (pause / hard-stop / capacity / path conflict).
    Rejected { reason: EnqueueRejectReason },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EnqueueRejectReason {
    Paused,
    HardStopped,
    CapacityExceeded {
        max_depth: i32,
    },
    /// Same path already has a different push `operation_id` in Queued/Running.
    ActivePushPathConflict,
}

/// Outcome of a B2.5 claim attempt.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ClaimOutcome {
    /// Row is now Running with `expected_*` baselines persisted.
    Claimed,
    /// Hard-stop is set; caller stays in B2 (row remains Queued).
    HardStopped,
    /// Predicate missed (not min Queued, another Running, etc.) — back to B2.
    Missed,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MonoWriteLockHolder {
    pub pid: i64,
    pub query_start: Option<chrono::DateTime<chrono::FixedOffset>>,
    pub query: String,
}

#[derive(Clone)]
pub struct PushQueueStorage {
    base: BaseStorage,
    native_publication_enabled: bool,
}

impl Deref for PushQueueStorage {
    type Target = BaseStorage;
    fn deref(&self) -> &Self::Target {
        &self.base
    }
}

#[derive(Debug, Clone)]
pub struct EnqueueParams<'a> {
    pub kind: PushQueueKindEnum,
    pub operation_id: &'a str,
    pub path: &'a str,
    pub old_id: &'a str,
    pub new_id: &'a str,
    pub requester: Option<&'a str>,
    pub payload: JsonValue,
}

impl EnqueueParams<'_> {
    pub(super) fn replay_candidate(
        &self,
        mut stored: push_queue::Model,
    ) -> Result<push_queue::Model, MegaError> {
        use crate::jupiter::service::push_queue_service::AttachPayload;

        if self.kind == PushQueueKindEnum::Attach {
            let stored_is_detach =
                stored.payload.get("op").and_then(JsonValue::as_str) == Some("detach");
            let incoming_is_detach =
                self.payload.get("op").and_then(JsonValue::as_str) == Some("detach");
            if incoming_is_detach && !stored_is_detach {
                // Pre-FU-16 / poisoned empty-attach rows carrying a detach
                // operation_id must still replay to `detach_import_repo` so it
                // can detect a live repository and re-enqueue under a salted id.
                let is_empty_poison = stored.status == PushQueueStatusEnum::Done
                    && stored
                        .payload
                        .get("commands")
                        .and_then(JsonValue::as_array)
                        .is_some_and(Vec::is_empty)
                    && stored.payload.get("repo_id") == self.payload.get("repo_id")
                    && stored.payload.get("repo_path") == self.payload.get("repo_path");
                if is_empty_poison {
                    return Ok(stored);
                }
                return Err(MegaError::Other(
                    "MST2_PUBLICATION_CONFLICT: operation request changed".into(),
                ));
            }
            if !stored_is_detach {
                let same_intent = (stored.payload == self.payload && stored.new_id == self.new_id)
                    || AttachPayload::replay_intent(self.payload.clone(), self.new_id)
                        .zip(AttachPayload::replay_intent(
                            stored.payload.clone(),
                            &stored.new_id,
                        ))
                        .is_some_and(|(incoming, accepted)| incoming == accepted);
                if !same_intent || self.requester != stored.requester.as_deref() {
                    return Err(MegaError::Other(
                        "MST2_PUBLICATION_CONFLICT: operation request changed".into(),
                    ));
                }
                // The original order, chosen default and first live tip are all
                // covered by v1. Validate the receipt against that exact row.
                return Ok(stored);
            }
            if !incoming_is_detach {
                return Err(MegaError::Other(
                    "MST2_PUBLICATION_CONFLICT: operation request changed".into(),
                ));
            }
        }
        stored.old_id = self.old_id.to_owned();
        stored.new_id = self.new_id.to_owned();
        stored.requester = self.requester.map(str::to_owned);
        stored.payload = self.payload.clone();
        Ok(stored)
    }
}

impl PushQueueStorage {
    async fn validate_replay_in_txn(
        &self,
        txn: &DatabaseTransaction,
        params: &EnqueueParams<'_>,
        stored: push_queue::Model,
    ) -> Result<(), MegaError> {
        let candidate = params.replay_candidate(stored)?;
        crate::jupiter::storage::mono_storage::MonoStorage {
            base: self.base.clone(),
        }
        .validate_queue_publication_replay_with_epoch_in_txn(
            txn,
            &candidate,
            self.base.mst2_writer_epoch(),
        )
        .await
        .map_err(|error| MegaError::Other(error.to_string()))
    }

    pub fn new(base: BaseStorage) -> Self {
        Self {
            base,
            native_publication_enabled: false,
        }
    }

    pub(crate) fn with_native_publication(mut self, enabled: bool) -> Self {
        self.native_publication_enabled = enabled;
        self
    }

    /// B1: lock `queue_control`, conditional INSERT, classify on zero rows.
    pub async fn enqueue_atomic(
        &self,
        params: EnqueueParams<'_>,
    ) -> Result<EnqueueOutcome, MegaError> {
        let EnqueueParams {
            ref kind,
            operation_id,
            path,
            old_id,
            new_id,
            requester,
            ref payload,
        } = params;
        let conn = self.get_connection();
        let txn = conn.begin().await?;

        // ① Admission lock first — id order = commit order = FIFO (I6).
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT id FROM queue_control WHERE id = 1 FOR UPDATE".to_owned(),
        ))
        .await?;

        let kind_db = kind_to_db(kind);
        // Bind order: $1=kind $2=operation_id $3=path $4=old $5=new $6=requester $7=payload
        // Terminal retry (Failed / Cancelled without successor) copies payload from
        // the latest predecessor (trunk-push §1.11); otherwise use caller $7.
        let insert = Statement::from_sql_and_values(
            DbBackend::Postgres,
            r#"
            WITH ctrl AS (
                SELECT paused, hard_stopped, max_depth
                FROM queue_control WHERE id = 1 FOR UPDATE
            ),
            pred AS (
                SELECT payload
                  FROM push_queue
                 WHERE kind = $1::push_queue_kind_enum
                   AND path = $3
                   AND operation_id = $2
                   AND (
                        status = 'Failed'::push_queue_status_enum
                        OR (
                            status = 'Cancelled'::push_queue_status_enum
                            AND superseded_by IS NULL
                        )
                   )
                 ORDER BY id DESC
                 LIMIT 1
            )
            INSERT INTO push_queue (
                kind, operation_id, path, old_id, new_id,
                requester, payload, status, heartbeat_at
            )
            SELECT
                $1::push_queue_kind_enum,
                $2,
                $3,
                $4,
                $5,
                $6,
                COALESCE((SELECT payload FROM pred), $7::jsonb),
                'Queued'::push_queue_status_enum,
                now()
            WHERE (SELECT NOT paused FROM ctrl)
              AND (SELECT NOT hard_stopped FROM ctrl)
              AND (
                    SELECT count(*)::int FROM push_queue
                    WHERE status IN (
                        'Queued'::push_queue_status_enum,
                        'Running'::push_queue_status_enum
                    )
                  ) < (SELECT max_depth FROM ctrl)
              AND NOT EXISTS (
                    SELECT 1 FROM push_queue
                     WHERE kind = $1::push_queue_kind_enum
                       AND path = $3
                       AND operation_id = $2
                       AND status IN (
                            'Queued'::push_queue_status_enum,
                            'Running'::push_queue_status_enum,
                            'Done'::push_queue_status_enum
                       )
                  )
            RETURNING id
            "#,
            [
                Value::from(kind_db),
                Value::from(operation_id.to_owned()),
                Value::from(path.to_owned()),
                Value::from(old_id.to_owned()),
                Value::from(new_id.to_owned()),
                Value::from(requester.map(str::to_owned)),
                Value::from(payload.to_string()),
            ],
        );

        let insert_result = txn.query_one_raw(insert).await;
        match insert_result {
            Ok(Some(row)) => {
                let id: i64 = row.try_get("", "id")?;
                txn.commit().await?;
                return Ok(EnqueueOutcome::Inserted { id });
            }
            Ok(None) => {}
            Err(err) if is_unique_violation(&err.to_string()) => {
                let msg = err.to_string();
                txn.rollback().await?;
                if msg.contains("push_queue_active_push_path") {
                    return Ok(EnqueueOutcome::Rejected {
                        reason: EnqueueRejectReason::ActivePushPathConflict,
                    });
                }
                // operation_states race: winner already committed — classify by read.
                let replay_txn = self.get_connection().begin().await?;
                if let Some(existing) = push_queue::Entity::find()
                    .filter(push_queue::Column::Kind.eq(kind.clone()))
                    .filter(push_queue::Column::Path.eq(path))
                    .filter(push_queue::Column::OperationId.eq(operation_id))
                    .filter(push_queue::Column::Status.is_in([
                        PushQueueStatusEnum::Queued,
                        PushQueueStatusEnum::Running,
                        PushQueueStatusEnum::Done,
                    ]))
                    .one(&replay_txn)
                    .await?
                {
                    self.validate_replay_in_txn(&replay_txn, &params, existing.clone())
                        .await?;
                    replay_txn.commit().await?;
                    return match existing.status {
                        PushQueueStatusEnum::Done => Ok(EnqueueOutcome::Replay {
                            id: existing.id,
                            landed_commit_id: existing.landed_commit_id,
                        }),
                        PushQueueStatusEnum::Queued | PushQueueStatusEnum::Running => {
                            Ok(EnqueueOutcome::Adopted { id: existing.id })
                        }
                        _ => unreachable!("filter restricts status"),
                    };
                }
                replay_txn.rollback().await?;
                return Err(MegaError::Other(format!(
                    "unique conflict without classifiable row: {msg}"
                )));
            }
            Err(e) => return Err(e.into()),
        }

        // Zero rows — classify inside the same locked txn. If an active
        // predecessor raced to Failed/Cancelled between INSERT and classify
        // (terminal updates do not take the admission lock), retry the
        // conditional INSERT once so the terminal-retry payload copy path runs.
        for attempt in 0..2 {
            match self
                .classify_zero_row(&txn, kind.clone(), operation_id, path)
                .await?
            {
                Some(outcome) => {
                    match &outcome {
                        EnqueueOutcome::Adopted { id } | EnqueueOutcome::Replay { id, .. } => {
                            let stored = push_queue::Entity::find_by_id(*id)
                                .one(&txn)
                                .await?
                                .ok_or_else(|| {
                                    MegaError::Other("queue replay row missing".into())
                                })?;
                            self.validate_replay_in_txn(&txn, &params, stored).await?;
                            txn.commit().await?;
                        }
                        EnqueueOutcome::Rejected { .. } => {
                            txn.rollback().await?;
                        }
                        EnqueueOutcome::Inserted { .. } => unreachable!("zero-row path"),
                    }
                    return Ok(outcome);
                }
                None if attempt == 0 => {
                    let retry = Statement::from_sql_and_values(
                        DbBackend::Postgres,
                        r#"
                        WITH ctrl AS (
                            SELECT paused, hard_stopped, max_depth
                            FROM queue_control WHERE id = 1 FOR UPDATE
                        ),
                        pred AS (
                            SELECT payload
                              FROM push_queue
                             WHERE kind = $1::push_queue_kind_enum
                               AND path = $3
                               AND operation_id = $2
                               AND (
                                    status = 'Failed'::push_queue_status_enum
                                    OR (
                                        status = 'Cancelled'::push_queue_status_enum
                                        AND superseded_by IS NULL
                                    )
                               )
                             ORDER BY id DESC
                             LIMIT 1
                        )
                        INSERT INTO push_queue (
                            kind, operation_id, path, old_id, new_id,
                            requester, payload, status, heartbeat_at
                        )
                        SELECT
                            $1::push_queue_kind_enum,
                            $2,
                            $3,
                            $4,
                            $5,
                            $6,
                            COALESCE((SELECT payload FROM pred), $7::jsonb),
                            'Queued'::push_queue_status_enum,
                            now()
                        WHERE (SELECT NOT paused FROM ctrl)
                          AND (SELECT NOT hard_stopped FROM ctrl)
                          AND (
                                SELECT count(*)::int FROM push_queue
                                WHERE status IN (
                                    'Queued'::push_queue_status_enum,
                                    'Running'::push_queue_status_enum
                                )
                              ) < (SELECT max_depth FROM ctrl)
                          AND NOT EXISTS (
                                SELECT 1 FROM push_queue
                                 WHERE kind = $1::push_queue_kind_enum
                                   AND path = $3
                                   AND operation_id = $2
                                   AND status IN (
                                        'Queued'::push_queue_status_enum,
                                        'Running'::push_queue_status_enum,
                                        'Done'::push_queue_status_enum
                                   )
                              )
                        RETURNING id
                        "#,
                        [
                            Value::from(kind_to_db(kind)),
                            Value::from(operation_id.to_owned()),
                            Value::from(path.to_owned()),
                            Value::from(old_id.to_owned()),
                            Value::from(new_id.to_owned()),
                            Value::from(requester.map(str::to_owned)),
                            Value::from(payload.to_string()),
                        ],
                    );
                    match txn.query_one_raw(retry).await? {
                        Some(row) => {
                            let id: i64 = row.try_get("", "id")?;
                            txn.commit().await?;
                            return Ok(EnqueueOutcome::Inserted { id });
                        }
                        None => continue,
                    }
                }
                None => {
                    txn.rollback().await?;
                    return Err(MegaError::Other(
                        "B1 INSERT returned 0 rows without a classifiable cause".into(),
                    ));
                }
            }
        }
        unreachable!("B1 retry loop exhausted");
    }

    /// Classify a zero-row conditional INSERT. Returns `None` when the only
    /// explanation is an active→terminal race — caller should retry INSERT.
    async fn classify_zero_row(
        &self,
        txn: &DatabaseTransaction,
        kind: PushQueueKindEnum,
        operation_id: &str,
        path: &str,
    ) -> Result<Option<EnqueueOutcome>, MegaError> {
        // Done replay is available even under pause / hard-stop / capacity.
        if let Some(existing) = push_queue::Entity::find()
            .filter(push_queue::Column::Kind.eq(kind.clone()))
            .filter(push_queue::Column::Path.eq(path))
            .filter(push_queue::Column::OperationId.eq(operation_id))
            .filter(push_queue::Column::Status.is_in([
                PushQueueStatusEnum::Queued,
                PushQueueStatusEnum::Running,
                PushQueueStatusEnum::Done,
            ]))
            .one(txn)
            .await?
        {
            return match existing.status {
                PushQueueStatusEnum::Done => Ok(Some(EnqueueOutcome::Replay {
                    id: existing.id,
                    landed_commit_id: existing.landed_commit_id,
                })),
                PushQueueStatusEnum::Queued | PushQueueStatusEnum::Running => {
                    Ok(Some(EnqueueOutcome::Adopted { id: existing.id }))
                }
                _ => unreachable!("filter restricts status"),
            };
        }

        let ctrl = queue_control::Entity::find_by_id(1)
            .one(txn)
            .await?
            .ok_or_else(|| MegaError::Other("queue_control row missing".into()))?;

        if ctrl.hard_stopped {
            return Ok(Some(EnqueueOutcome::Rejected {
                reason: EnqueueRejectReason::HardStopped,
            }));
        }
        if ctrl.paused {
            return Ok(Some(EnqueueOutcome::Rejected {
                reason: EnqueueRejectReason::Paused,
            }));
        }

        let active = push_queue::Entity::find()
            .filter(
                push_queue::Column::Status
                    .is_in([PushQueueStatusEnum::Queued, PushQueueStatusEnum::Running]),
            )
            .count(txn)
            .await?;
        if active as i32 >= ctrl.max_depth {
            return Ok(Some(EnqueueOutcome::Rejected {
                reason: EnqueueRejectReason::CapacityExceeded {
                    max_depth: ctrl.max_depth,
                },
            }));
        }

        if kind == PushQueueKindEnum::Push {
            let conflict = push_queue::Entity::find()
                .filter(push_queue::Column::Kind.eq(PushQueueKindEnum::Push))
                .filter(push_queue::Column::Path.eq(path))
                .filter(
                    push_queue::Column::Status
                        .is_in([PushQueueStatusEnum::Queued, PushQueueStatusEnum::Running]),
                )
                .one(txn)
                .await?;
            if conflict.is_some() {
                return Ok(Some(EnqueueOutcome::Rejected {
                    reason: EnqueueRejectReason::ActivePushPathConflict,
                }));
            }
        }

        // No adopt/replay/reject cause — likely active→terminal race.
        Ok(None)
    }

    /// Refresh heartbeat for a B2 waiter (does not change status).
    pub async fn touch_heartbeat(&self, id: i64) -> Result<(), MegaError> {
        let conn = self.get_connection();
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE push_queue SET heartbeat_at = now(), updated_at = now() WHERE id = $1",
            [Value::from(id)],
        ))
        .await?;
        Ok(())
    }

    pub async fn get_by_id(&self, id: i64) -> Result<Option<push_queue::Model>, MegaError> {
        Ok(push_queue::Entity::find_by_id(id)
            .one(self.get_connection())
            .await?)
    }

    pub async fn get_control(&self) -> Result<queue_control::Model, MegaError> {
        queue_control::Entity::find_by_id(1)
            .one(self.get_connection())
            .await?
            .ok_or_else(|| MegaError::Other("queue_control row missing".into()))
    }

    pub async fn set_last_policy(&self, policy: &str) -> Result<(), MegaError> {
        let stmt = Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE queue_control SET last_policy = $1, updated_at = now() WHERE id = 1",
            [policy.into()],
        );
        let res = self.get_connection().execute_raw(stmt).await?;
        if res.rows_affected() != 1 {
            return Err(MegaError::Other(
                "queue_control last_policy update affected 0 rows".into(),
            ));
        }
        Ok(())
    }

    pub async fn count_non_terminal(&self) -> Result<u64, MegaError> {
        Ok(push_queue::Entity::find()
            .filter(
                push_queue::Column::Status
                    .is_in([PushQueueStatusEnum::Queued, PushQueueStatusEnum::Running]),
            )
            .count(self.get_connection())
            .await?)
    }

    /// TP-15 / 4.1 ③⑥: hold `queue_control FOR UPDATE` so B1 enqueue cannot
    /// insert a non-terminal row between the empty-queue check and the
    /// `last_policy` / watermark update.
    pub async fn switch_last_policy_if_queue_empty(
        &self,
        new_policy: &str,
    ) -> Result<Option<(String, String)>, MegaError> {
        let conn = self.get_connection();
        let txn = conn.begin().await?;
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT id FROM queue_control WHERE id = 1 FOR UPDATE".to_owned(),
        ))
        .await?;
        let ctrl = queue_control::Entity::find_by_id(1)
            .one(&txn)
            .await?
            .ok_or_else(|| MegaError::Other("queue_control row missing".into()))?;
        if ctrl.last_policy == new_policy {
            txn.commit().await?;
            return Ok(None);
        }
        let n = push_queue::Entity::find()
            .filter(
                push_queue::Column::Status
                    .is_in([PushQueueStatusEnum::Queued, PushQueueStatusEnum::Running]),
            )
            .count(&txn)
            .await?;
        if n > 0 {
            txn.rollback().await?;
            return Err(MegaError::Other(format!(
                "push_policy changing from {:?} to {new_policy} with {n} non-terminal push_queue row(s); drain or cancel them first",
                ctrl.last_policy
            )));
        }
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            "UPDATE blob_paths SET indexed_push_id = NULL".to_owned(),
        ))
        .await?;
        txn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE queue_control SET last_policy = $1, updated_at = now() WHERE id = 1",
            [Value::from(new_policy)],
        ))
        .await?;
        let from = ctrl.last_policy.clone();
        txn.commit().await?;
        Ok(Some((from, new_policy.to_owned())))
    }

    /// Active (Queued + Running) rows in FIFO id order.
    pub async fn list_active(&self) -> Result<Vec<push_queue::Model>, MegaError> {
        Ok(push_queue::Entity::find()
            .filter(
                push_queue::Column::Status
                    .is_in([PushQueueStatusEnum::Queued, PushQueueStatusEnum::Running]),
            )
            .order_by_asc(push_queue::Column::Id)
            .all(self.get_connection())
            .await?)
    }

    /// Merge rows shown on the legacy merge-queue list (active + failed/cancelled).
    pub async fn list_merge_items_for_legacy_ui(
        &self,
    ) -> Result<Vec<push_queue::Model>, MegaError> {
        Ok(push_queue::Entity::find()
            .filter(push_queue::Column::Kind.eq(PushQueueKindEnum::Merge))
            .filter(push_queue::Column::Status.is_in([
                PushQueueStatusEnum::Queued,
                PushQueueStatusEnum::Running,
                PushQueueStatusEnum::Failed,
                PushQueueStatusEnum::Cancelled,
            ]))
            .order_by_asc(push_queue::Column::Id)
            .all(self.get_connection())
            .await?)
    }

    pub async fn count_by_kind_and_status(
        &self,
        kind: PushQueueKindEnum,
        status: PushQueueStatusEnum,
    ) -> Result<u64, MegaError> {
        Ok(push_queue::Entity::find()
            .filter(push_queue::Column::Kind.eq(kind))
            .filter(push_queue::Column::Status.eq(status))
            .count(self.get_connection())
            .await?)
    }

    pub async fn list_by_kind_and_operation(
        &self,
        kind: PushQueueKindEnum,
        operation_id: &str,
    ) -> Result<Vec<push_queue::Model>, MegaError> {
        Ok(push_queue::Entity::find()
            .filter(push_queue::Column::Kind.eq(kind))
            .filter(push_queue::Column::OperationId.eq(operation_id))
            .order_by_desc(push_queue::Column::Id)
            .all(self.get_connection())
            .await?)
    }

    /// Freeze an active Merge row (Queued or Running) for UN-25.
    /// Leaves `requester` unchanged. Returns whether a row was updated.
    pub async fn freeze_merge_for_authz(
        &self,
        cl_link: &str,
        message: &str,
    ) -> Result<bool, MegaError> {
        let result = self
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                UPDATE push_queue
                   SET status = 'Failed'::push_queue_status_enum,
                       failure_type = 'SystemError'::push_queue_failure_enum,
                       error_message = $2,
                       finished_at = now(),
                       pending_action = NULL,
                       updated_at = now()
                 WHERE kind = 'merge'::push_queue_kind_enum
                   AND operation_id = $1
                   AND status IN (
                         'Queued'::push_queue_status_enum,
                         'Running'::push_queue_status_enum
                       )
                "#,
                [
                    Value::from(cl_link.to_owned()),
                    Value::from(message.to_owned()),
                ],
            ))
            .await?;
        Ok(result.rows_affected() > 0)
    }

    pub async fn list_recent_finished(
        &self,
        limit: u64,
    ) -> Result<Vec<push_queue::Model>, MegaError> {
        Ok(push_queue::Entity::find()
            .filter(push_queue::Column::FinishedAt.is_not_null())
            .order_by_desc(push_queue::Column::FinishedAt)
            .limit(limit)
            .all(self.get_connection())
            .await?)
    }

    pub async fn count_by_status(&self, status: PushQueueStatusEnum) -> Result<u64, MegaError> {
        Ok(push_queue::Entity::find()
            .filter(push_queue::Column::Status.eq(status))
            .count(self.get_connection())
            .await?)
    }

    /// Cancel only if still `Queued`. Returns true when this caller won the race.
    pub async fn cancel_if_queued(&self, id: i64) -> Result<bool, MegaError> {
        let result = self
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                UPDATE push_queue
                   SET status = 'Cancelled'::push_queue_status_enum,
                       failure_type = 'SystemError'::push_queue_failure_enum,
                       error_message = 'cancelled by operator',
                       finished_at = now(),
                       pending_action = NULL,
                       updated_at = now()
                 WHERE id = $1
                   AND status = 'Queued'::push_queue_status_enum
                "#,
                [Value::from(id)],
            ))
            .await?;
        Ok(result.rows_affected() == 1)
    }

    /// B2.5: claim under `queue_control FOR UPDATE`, then snapshot root
    /// **after** the claim UPDATE succeeds (same txn, plain SELECT) and persist
    /// that snapshot as `expected_*`.
    pub async fn claim_for_execution(&self, id: i64) -> Result<ClaimOutcome, MegaError> {
        let conn = self.get_connection();
        let txn = conn.begin().await?;

        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT id FROM queue_control WHERE id = 1 FOR UPDATE".to_owned(),
        ))
        .await?;

        let ctrl = queue_control::Entity::find_by_id(1)
            .one(&txn)
            .await?
            .ok_or_else(|| MegaError::Other("queue_control row missing".into()))?;

        if ctrl.hard_stopped {
            txn.rollback().await?;
            return Ok(ClaimOutcome::HardStopped);
        }

        // One statement snapshot supplies both the successful claim and its
        // root/publication token. Updating the same queue row twice in a
        // data-modifying CTE is deliberately avoided.
        let sql = format!(
            r#"
            WITH {native_ctes}, claimed AS (
              UPDATE push_queue q
                 SET status = 'Running'::push_queue_status_enum,
                     started_at = now(), heartbeat_at = now(), updated_at = now(),
                     expected_commit_hash = observation.root_commit,
                     expected_tree_hash = observation.root_tree,
                     expected_native_sequence = observation.sequence,
                     expected_native_epoch = observation.writer_epoch,
                     expected_native_certificate = observation.certificate_receipt_id
                FROM native_observation observation
               WHERE q.id = $2 AND q.status = 'Queued'::push_queue_status_enum
                 AND (SELECT NOT hard_stopped FROM queue_control WHERE id = 1)
                 AND NOT EXISTS (SELECT 1 FROM push_queue WHERE status = 'Running'::push_queue_status_enum)
                 AND q.id = (SELECT min(id) FROM push_queue WHERE status = 'Queued'::push_queue_status_enum)
              RETURNING q.id
            )
            SELECT observation.* FROM native_observation observation
              CROSS JOIN claimed
        "#,
            native_ctes = super::native_publication_storage::NATIVE_OBSERVATION_CTES
                .replace("h.namespace = '/'", "h.namespace = '/' AND $3")
        );
        let observations = txn
            .query_all_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                sql,
                [
                    MEGA_BRANCH_NAME.into(),
                    id.into(),
                    self.native_publication_enabled.into(),
                ],
            ))
            .await?;
        if observations.is_empty() {
            txn.rollback().await?;
            return Ok(ClaimOutcome::Missed);
        }
        if observations.len() != 1 {
            return Err(MegaError::Other(
                "ambiguous native claim observation".into(),
            ));
        }
        if self.native_publication_enabled {
            let observation =
                super::native_publication_storage::decode_native_observation(&observations[0])
                    .map_err(|error| MegaError::Other(error.to_string()))?;
            if observation.head.is_none() {
                return Err(MegaError::Other(
                    "native publication is not initialized".into(),
                ));
            }
        }

        txn.commit().await?;
        Ok(ClaimOutcome::Claimed)
    }

    pub async fn set_control_flags(
        &self,
        paused: Option<bool>,
        hard_stopped: Option<bool>,
        max_depth: Option<i32>,
    ) -> Result<(), MegaError> {
        let conn = self.get_connection();
        let txn = conn.begin().await?;
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT id FROM queue_control WHERE id = 1 FOR UPDATE".to_owned(),
        ))
        .await?;
        if let Some(paused) = paused {
            txn.execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "UPDATE queue_control SET paused = $1, updated_at = now() WHERE id = 1",
                [Value::from(paused)],
            ))
            .await?;
        }
        if let Some(hard_stopped) = hard_stopped {
            txn.execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "UPDATE queue_control SET hard_stopped = $1, updated_at = now() WHERE id = 1",
                [Value::from(hard_stopped)],
            ))
            .await?;
        }
        if let Some(max_depth) = max_depth {
            txn.execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "UPDATE queue_control SET max_depth = $1, updated_at = now() WHERE id = 1",
                [Value::from(max_depth)],
            ))
            .await?;
        }
        txn.commit().await?;
        Ok(())
    }

    /// Acquire MonoWriteQueue B3 advisory lock inside an open transaction.
    pub async fn acquire_mono_write_lock(txn: &DatabaseTransaction) -> Result<(), MegaError> {
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            mono_write_lock_sql(),
        ))
        .await?;
        Ok(())
    }

    /// Non-blocking try-lock of `MONO_WRITE_LOCK` (reaper). `true` = acquired.
    pub async fn try_mono_write_lock(txn: &DatabaseTransaction) -> Result<bool, MegaError> {
        let row = txn
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                mono_write_try_lock_sql(),
            ))
            .await?
            .ok_or_else(|| MegaError::Other("pg_try_advisory_xact_lock returned no row".into()))?;
        Ok(row.try_get("", "locked")?)
    }

    pub async fn list_running_in_txn(
        txn: &DatabaseTransaction,
    ) -> Result<Vec<push_queue::Model>, MegaError> {
        Ok(push_queue::Entity::find()
            .filter(push_queue::Column::Status.eq(PushQueueStatusEnum::Running))
            .order_by_asc(push_queue::Column::Id)
            .all(txn)
            .await?)
    }

    /// Cancel `Queued` rows whose heartbeat is older than `cutoff`.
    /// Frozen while `hard_stopped` (caller must skip).
    pub async fn cancel_stale_queued_in_txn(
        txn: &DatabaseTransaction,
        cutoff: chrono::DateTime<chrono::FixedOffset>,
    ) -> Result<u64, MegaError> {
        let result = txn
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                UPDATE push_queue
                   SET status = 'Cancelled'::push_queue_status_enum,
                       failure_type = 'SystemError'::push_queue_failure_enum,
                       error_message = 'heartbeat timeout',
                       finished_at = now(),
                       pending_action = NULL,
                       updated_at = now()
                 WHERE status = 'Queued'::push_queue_status_enum
                   AND heartbeat_at < $1
                "#,
                [Value::from(cutoff)],
            ))
            .await?;
        Ok(result.rows_affected())
    }

    pub async fn reset_running_to_queued_in_txn(
        txn: &DatabaseTransaction,
        id: i64,
    ) -> Result<bool, MegaError> {
        let result = txn
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                UPDATE push_queue
                   SET status = 'Queued'::push_queue_status_enum,
                       started_at = NULL,
                       expected_commit_hash = NULL,
                       expected_tree_hash = NULL,
                       expected_native_sequence = NULL,
                       expected_native_epoch = NULL,
                       expected_native_certificate = NULL,
                       heartbeat_at = now(),
                       updated_at = now()
                 WHERE id = $1
                   AND status = 'Running'::push_queue_status_enum
                "#,
                [Value::from(id)],
            ))
            .await?;
        Ok(result.rows_affected() == 1)
    }

    /// Sessions currently holding `MONO_WRITE_LOCK` (watchdog / runbook).
    pub async fn list_mono_write_lock_holders(
        txn: &DatabaseTransaction,
    ) -> Result<Vec<MonoWriteLockHolder>, MegaError> {
        #[cfg(test)]
        let rows = txn
            .query_all_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                SELECT a.pid::bigint AS pid,
                       a.query_start,
                       COALESCE(a.query, '') AS query
                  FROM pg_locks l
                  JOIN pg_stat_activity a ON a.pid = l.pid
                 WHERE l.locktype = 'advisory'
                   AND l.classid = $1
                   AND l.objid = hashtext(current_schema())
                   AND l.granted
                "#,
                [Value::from(i64::from(MONO_WRITE_LOCK_KEY1))],
            ))
            .await?;
        #[cfg(not(test))]
        let rows = txn
            .query_all_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                SELECT a.pid::bigint AS pid,
                       a.query_start,
                       COALESCE(a.query, '') AS query
                  FROM pg_locks l
                  JOIN pg_stat_activity a ON a.pid = l.pid
                 WHERE l.locktype = 'advisory'
                   AND l.classid = $1
                   AND l.objid = $2
                   AND l.granted
                "#,
                [
                    Value::from(i64::from(MONO_WRITE_LOCK_KEY1)),
                    Value::from(i64::from(MONO_WRITE_LOCK_KEY2)),
                ],
            ))
            .await?;
        let mut out = Vec::with_capacity(rows.len());
        for row in rows {
            out.push(MonoWriteLockHolder {
                pid: row.try_get("", "pid")?,
                query_start: row.try_get("", "query_start").ok(),
                query: row.try_get("", "query").unwrap_or_default(),
            });
        }
        Ok(out)
    }

    /// Whether `queue_control.hard_stopped` is set (plain SELECT, no lock).
    pub async fn is_hard_stopped_in_txn(txn: &DatabaseTransaction) -> Result<bool, MegaError> {
        let ctrl = queue_control::Entity::find_by_id(1)
            .one(txn)
            .await?
            .ok_or_else(|| MegaError::Other("queue_control row missing".into()))?;
        Ok(ctrl.hard_stopped)
    }

    /// Reset a Running row back to Queued (hard-stop abandon; independent txn).
    pub async fn reset_running_to_queued(&self, id: i64) -> Result<bool, MegaError> {
        let conn = self.get_connection();
        let result = conn
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                UPDATE push_queue
                   SET status = 'Queued'::push_queue_status_enum,
                       started_at = NULL,
                       expected_commit_hash = NULL,
                       expected_tree_hash = NULL,
                       expected_native_sequence = NULL,
                       expected_native_epoch = NULL,
                       expected_native_certificate = NULL,
                       pending_action = NULL,
                       heartbeat_at = now(),
                       updated_at = now()
                 WHERE id = $1
                   AND status = 'Running'::push_queue_status_enum
                "#,
                [Value::from(id)],
            ))
            .await?;
        Ok(result.rows_affected() == 1)
    }

    /// Persist `requeue_conflict` intent (B4 phase 1; independent short txn).
    pub async fn persist_requeue_conflict_intent(&self, id: i64) -> Result<bool, MegaError> {
        let conn = self.get_connection();
        let result = conn
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                UPDATE push_queue
                   SET pending_action = 'requeue_conflict'::push_queue_pending_enum,
                       updated_at = now()
                 WHERE id = $1
                   AND status = 'Running'::push_queue_status_enum
                "#,
                [Value::from(id)],
            ))
            .await?;
        Ok(result.rows_affected() == 1)
    }

    /// Mark Done when still Running (returns whether the row was updated).
    pub async fn mark_done_if_running_in_txn(
        txn: &DatabaseTransaction,
        id: i64,
        landed_commit_id: &str,
    ) -> Result<bool, MegaError> {
        let result = txn
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                UPDATE push_queue
                   SET status = 'Done'::push_queue_status_enum,
                       landed_commit_id = $2,
                       finished_at = now(),
                       pending_action = NULL,
                       updated_at = now()
                 WHERE id = $1
                   AND status = 'Running'::push_queue_status_enum
                "#,
                [Value::from(id), Value::from(landed_commit_id.to_owned())],
            ))
            .await?;
        Ok(result.rows_affected() == 1)
    }

    /// Mark Failed when still Running (returns whether the row was updated).
    pub async fn mark_failed_if_running_in_txn(
        txn: &DatabaseTransaction,
        id: i64,
        failure: &str,
        message: &str,
    ) -> Result<bool, MegaError> {
        let result = txn
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                UPDATE push_queue
                   SET status = 'Failed'::push_queue_status_enum,
                       failure_type = $2::push_queue_failure_enum,
                       error_message = $3,
                       finished_at = now(),
                       pending_action = NULL,
                       updated_at = now()
                 WHERE id = $1
                   AND status = 'Running'::push_queue_status_enum
                "#,
                [
                    Value::from(id),
                    Value::from(failure.to_owned()),
                    Value::from(message.to_owned()),
                ],
            ))
            .await?;
        Ok(result.rows_affected() == 1)
    }

    /// Set hard_stopped inside an open transaction.
    pub async fn set_hard_stopped_in_txn(
        txn: &DatabaseTransaction,
        hard_stopped: bool,
    ) -> Result<(), MegaError> {
        txn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE queue_control SET hard_stopped = $1, updated_at = now() WHERE id = 1",
            [Value::from(hard_stopped)],
        ))
        .await?;
        Ok(())
    }

    pub async fn notify_mono_write_queue(txn: &DatabaseTransaction) -> Result<(), MegaError> {
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            "NOTIFY mono_write_queue".to_owned(),
        ))
        .await?;
        Ok(())
    }

    /// Establish a SAVEPOINT for B3 kind / B4 business writes (trunk-push B3/B4).
    /// `name` must be a fixed identifier (letters/digits/underscore only).
    pub async fn savepoint(txn: &DatabaseTransaction, name: &'static str) -> Result<(), MegaError> {
        debug_assert!(
            name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_'),
            "savepoint name must be a static SQL identifier"
        );
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            format!("SAVEPOINT {name}"),
        ))
        .await?;
        Ok(())
    }

    /// Roll business writes back to a SAVEPOINT; keeps the outer txn + advisory lock.
    pub async fn rollback_to_savepoint(
        txn: &DatabaseTransaction,
        name: &'static str,
    ) -> Result<(), MegaError> {
        debug_assert!(
            name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_'),
            "savepoint name must be a static SQL identifier"
        );
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            format!("ROLLBACK TO SAVEPOINT {name}"),
        ))
        .await?;
        Ok(())
    }

    /// Complete conflict requeue under admission lock (B4 phase 2).
    /// Returns the successor id.
    pub async fn complete_conflict_requeue_in_txn(
        txn: &DatabaseTransaction,
        old: &push_queue::Model,
    ) -> Result<i64, MegaError> {
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT id FROM queue_control WHERE id = 1 FOR UPDATE".to_owned(),
        ))
        .await?;

        let cancelled = txn
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                UPDATE push_queue
                   SET status = 'Cancelled'::push_queue_status_enum,
                       failure_type = 'Conflict'::push_queue_failure_enum,
                       finished_at = now(),
                       pending_action = NULL,
                       updated_at = now()
                 WHERE id = $1
                   AND status = 'Running'::push_queue_status_enum
                   AND pending_action = 'requeue_conflict'::push_queue_pending_enum
                   AND superseded_by IS NULL
                "#,
                [Value::from(old.id)],
            ))
            .await?;
        if cancelled.rows_affected() == 0 {
            if let Some(existing) = push_queue::Entity::find_by_id(old.id).one(txn).await?
                && let Some(successor_id) = existing.superseded_by
            {
                return Ok(successor_id);
            }
            return Err(MegaError::Other(
                "conflict requeue: old row not Running with requeue_conflict intent and superseded_by IS NULL".into(),
            ));
        }

        let successor = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                INSERT INTO push_queue (
                    kind, operation_id, path, old_id, new_id,
                    requester, payload, status, heartbeat_at
                ) VALUES (
                    $1::push_queue_kind_enum, $2, $3, $4, $5, $6, $7::jsonb,
                    'Queued'::push_queue_status_enum, now()
                )
                RETURNING id
                "#,
                [
                    Value::from(kind_to_db(&old.kind)),
                    Value::from(old.operation_id.clone()),
                    Value::from(old.path.clone()),
                    Value::from(old.old_id.clone()),
                    Value::from(old.new_id.clone()),
                    Value::from(old.requester.clone()),
                    Value::from(old.payload.to_string()),
                ],
            ))
            .await?
            .ok_or_else(|| MegaError::Other("conflict requeue INSERT returned no id".into()))?;
        let successor_id: i64 = successor.try_get("", "id")?;

        txn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE push_queue SET superseded_by = $2, updated_at = now() WHERE id = $1",
            [Value::from(old.id), Value::from(successor_id)],
        ))
        .await?;

        Ok(successor_id)
    }

    /// Test helper: force a row into Done with a landed tip (for replay tests).
    #[cfg(test)]
    pub async fn mark_done_for_test(
        &self,
        id: i64,
        landed_commit_id: &str,
    ) -> Result<(), MegaError> {
        let conn = self.get_connection();
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            r#"
            UPDATE push_queue
               SET status = 'Done'::push_queue_status_enum,
                   landed_commit_id = $2,
                   finished_at = now(),
                   updated_at = now()
             WHERE id = $1
            "#,
            [Value::from(id), Value::from(landed_commit_id.to_owned())],
        ))
        .await?;
        Ok(())
    }

    /// Test helper: force a row into Failed (for terminal-retry payload tests).
    #[cfg(test)]
    pub async fn mark_failed_for_test(&self, id: i64) -> Result<(), MegaError> {
        let conn = self.get_connection();
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            r#"
            UPDATE push_queue
               SET status = 'Failed'::push_queue_status_enum,
                   failure_type = 'Conflict'::push_queue_failure_enum,
                   error_message = 'test failure',
                   finished_at = now(),
                   updated_at = now()
             WHERE id = $1
            "#,
            [Value::from(id)],
        ))
        .await?;
        Ok(())
    }

    /// Test helper: mark Cancelled with an optional conflict-requeue successor.
    #[cfg(test)]
    pub async fn mark_cancelled_with_successor_for_test(
        &self,
        id: i64,
        successor: Option<i64>,
    ) -> Result<(), MegaError> {
        let conn = self.get_connection();
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            r#"
            UPDATE push_queue
               SET status = 'Cancelled'::push_queue_status_enum,
                   failure_type = 'Conflict'::push_queue_failure_enum,
                   superseded_by = $2,
                   finished_at = now(),
                   updated_at = now()
             WHERE id = $1
            "#,
            [Value::from(id), Value::from(successor)],
        ))
        .await?;
        Ok(())
    }

    /// TP-22: persist an authz notify outbox row (B3 same-txn or queue-external).
    pub async fn insert_authz_outbox<C: ConnectionTrait>(
        conn: &C,
        version: Option<i64>,
        dirty: bool,
    ) -> Result<(), MegaError> {
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO authz_notify_outbox (version, dirty) VALUES ($1, $2)",
            [version.into(), dirty.into()],
        ))
        .await?;
        Ok(())
    }

    /// TP-22: `UPDATE queue_control SET published_version = $v WHERE published_version < $v`.
    pub async fn cas_published_version<C: ConnectionTrait>(
        conn: &C,
        version: i64,
    ) -> Result<bool, MegaError> {
        let result = conn
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "UPDATE queue_control SET published_version = $1, updated_at = now() \
                 WHERE id = 1 AND published_version < $1",
                [Value::from(version)],
            ))
            .await?;
        Ok(result.rows_affected() == 1)
    }

    /// TP-22: DB-authoritative snapshot publish watermark.
    pub async fn load_published_version<C: ConnectionTrait>(conn: &C) -> Result<i64, MegaError> {
        let ctrl = queue_control::Entity::find_by_id(1)
            .one(conn)
            .await?
            .ok_or_else(|| MegaError::Other("queue_control row missing".into()))?;
        Ok(ctrl.published_version)
    }

    /// TP-22: unreplayed outbox rows in insert order.
    pub async fn pending_authz_outbox<C: ConnectionTrait>(
        conn: &C,
    ) -> Result<Vec<authz_notify_outbox::Model>, MegaError> {
        Ok(authz_notify_outbox::Entity::find()
            .filter(authz_notify_outbox::Column::ReplayedAt.is_null())
            .order_by_asc(authz_notify_outbox::Column::Id)
            .all(conn)
            .await?)
    }

    /// TP-22: mark an outbox row replayed (idempotent on already-replayed).
    pub async fn mark_authz_outbox_replayed<C: ConnectionTrait>(
        conn: &C,
        id: i64,
    ) -> Result<(), MegaError> {
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE authz_notify_outbox SET replayed_at = now() \
             WHERE id = $1 AND replayed_at IS NULL",
            [Value::from(id)],
        ))
        .await?;
        Ok(())
    }
}

fn kind_to_db(kind: &PushQueueKindEnum) -> &'static str {
    match kind {
        PushQueueKindEnum::Push => "push",
        PushQueueKindEnum::Merge => "merge",
        PushQueueKindEnum::Attach => "attach",
    }
}

fn is_unique_violation(msg: &str) -> bool {
    msg.contains("push_queue_active_push_path")
        || msg.contains("push_queue_operation_states")
        || msg.contains("duplicate key")
        || msg.contains("23505")
}

#[cfg(test)]
mod tests {
    use sea_orm::{ActiveModelTrait, ConnectionTrait};
    use serde_json::json;

    use super::*;
    use crate::{
        callisto::mega_refs,
        jupiter::{
            migration::apply_migrations, storage::base_storage::StorageConnector,
            tests::test_db_connection,
        },
    };

    async fn storage() -> (tempfile::TempDir, PushQueueStorage) {
        let temp = tempfile::TempDir::new().unwrap();
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let base = BaseStorage::new(std::sync::Arc::new(db));
        (temp, PushQueueStorage::new(base))
    }

    fn push_payload() -> JsonValue {
        json!({"commits": [], "fork_base": null, "n": 0})
    }

    #[tokio::test]
    async fn b1_inserts_and_replays_done() {
        let (_t, st) = storage().await;
        let tip = "b".repeat(40);
        let first = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "aaa→bbb",
                path: "/project/x",
                old_id: &"a".repeat(40),
                new_id: &tip,
                requester: Some("alice"),
                payload: push_payload(),
            })
            .await
            .unwrap();
        let EnqueueOutcome::Inserted { id } = first else {
            panic!("expected insert, got {first:?}");
        };

        st.mark_done_for_test(id, &tip).await.unwrap();

        let replay = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "aaa→bbb",
                path: "/project/x",
                old_id: &"a".repeat(40),
                new_id: &tip,
                requester: Some("alice"),
                payload: push_payload(),
            })
            .await
            .unwrap();
        match replay {
            EnqueueOutcome::Replay {
                id: rid,
                landed_commit_id,
            } => {
                assert_eq!(rid, id);
                assert_eq!(landed_commit_id.as_deref(), Some(tip.as_str()));
            }
            other => panic!("expected replay, got {other:?}"),
        }
    }

    #[tokio::test]
    async fn b1_adopts_active_row() {
        let (_t, st) = storage().await;
        let first = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "old→new",
                path: "/project/y",
                old_id: &"1".repeat(40),
                new_id: &"2".repeat(40),
                requester: None,
                payload: push_payload(),
            })
            .await
            .unwrap();
        let EnqueueOutcome::Inserted { id } = first else {
            panic!("expected insert");
        };

        let second = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "old→new",
                path: "/project/y",
                old_id: &"1".repeat(40),
                new_id: &"2".repeat(40),
                requester: None,
                payload: push_payload(),
            })
            .await
            .unwrap();
        assert_eq!(second, EnqueueOutcome::Adopted { id });
    }

    #[tokio::test]
    async fn b1_rejects_when_paused_or_hard_stopped_or_full() {
        let (_t, st) = storage().await;
        st.set_control_flags(Some(true), None, None).await.unwrap();
        let paused = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CLINK1",
                path: "/project/z",
                old_id: &"0".repeat(40),
                new_id: &"1".repeat(40),
                requester: None,
                payload: json!({}),
            })
            .await
            .unwrap();
        assert!(matches!(
            paused,
            EnqueueOutcome::Rejected {
                reason: EnqueueRejectReason::Paused
            }
        ));

        st.set_control_flags(Some(false), Some(true), None)
            .await
            .unwrap();
        let hard = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CLINK2",
                path: "/project/z",
                old_id: &"0".repeat(40),
                new_id: &"1".repeat(40),
                requester: None,
                payload: json!({}),
            })
            .await
            .unwrap();
        assert!(matches!(
            hard,
            EnqueueOutcome::Rejected {
                reason: EnqueueRejectReason::HardStopped
            }
        ));

        st.set_control_flags(Some(false), Some(false), Some(1))
            .await
            .unwrap();
        let _ = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CLINK3",
                path: "/a",
                old_id: &"0".repeat(40),
                new_id: &"1".repeat(40),
                requester: None,
                payload: json!({}),
            })
            .await
            .unwrap();
        let full = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CLINK4",
                path: "/b",
                old_id: &"0".repeat(40),
                new_id: &"1".repeat(40),
                requester: None,
                payload: json!({}),
            })
            .await
            .unwrap();
        assert!(matches!(
            full,
            EnqueueOutcome::Rejected {
                reason: EnqueueRejectReason::CapacityExceeded { .. }
            }
        ));
    }

    #[tokio::test]
    async fn b1_rejects_second_push_on_same_path_different_fingerprint() {
        let (_t, st) = storage().await;
        let _ = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "a→b",
                path: "/project/same",
                old_id: &"a".repeat(40),
                new_id: &"b".repeat(40),
                requester: None,
                payload: push_payload(),
            })
            .await
            .unwrap();
        let conflict = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "c→d",
                path: "/project/same",
                old_id: &"c".repeat(40),
                new_id: &"d".repeat(40),
                requester: None,
                payload: push_payload(),
            })
            .await
            .unwrap();
        assert!(matches!(
            conflict,
            EnqueueOutcome::Rejected {
                reason: EnqueueRejectReason::ActivePushPathConflict
            }
        ));
    }

    #[tokio::test]
    async fn b25_claim_is_exclusive_under_dual_claimers() {
        let (_t, st) = storage().await;
        let old = "0".repeat(40);
        let new = "1".repeat(40);
        let EnqueueOutcome::Inserted { id: id_a } = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CL-CLAIM-A",
                path: "/project/claim-a",
                old_id: &old,
                new_id: &new,
                requester: None,
                payload: json!({}),
            })
            .await
            .unwrap()
        else {
            panic!("insert a");
        };
        let EnqueueOutcome::Inserted { id: id_b } = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CL-CLAIM-B",
                path: "/project/claim-b",
                old_id: &old,
                new_id: &new,
                requester: None,
                payload: json!({}),
            })
            .await
            .unwrap()
        else {
            panic!("insert b");
        };
        assert!(id_a < id_b);

        // Two claimers on their *own* Queued rows concurrently — exercises
        // NOT EXISTS(Running) + min(id) under queue_control serialization.
        let left = st.clone();
        let right = st.clone();
        let (a, b) = tokio::join!(
            left.claim_for_execution(id_a),
            right.claim_for_execution(id_b),
        );
        let outcomes = [a.unwrap(), b.unwrap()];
        let claimed = outcomes
            .iter()
            .filter(|o| matches!(o, ClaimOutcome::Claimed))
            .count();
        let missed = outcomes
            .iter()
            .filter(|o| matches!(o, ClaimOutcome::Missed))
            .count();
        assert_eq!(claimed, 1);
        assert_eq!(missed, 1);

        let row_a = st.get_by_id(id_a).await.unwrap().unwrap();
        let row_b = st.get_by_id(id_b).await.unwrap().unwrap();
        let running = [&row_a, &row_b]
            .iter()
            .filter(|r| r.status == PushQueueStatusEnum::Running)
            .count();
        assert_eq!(running, 1);
        assert_eq!(row_a.status, PushQueueStatusEnum::Running);
        assert_eq!(row_b.status, PushQueueStatusEnum::Queued);
        // No root ref yet → NULL sentinel baselines.
        assert!(row_a.expected_commit_hash.is_none());
        assert!(row_a.expected_tree_hash.is_none());
    }

    #[tokio::test]
    async fn done_replay_works_while_paused() {
        let (_t, st) = storage().await;
        let tip = "e".repeat(40);
        let EnqueueOutcome::Inserted { id } = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "p→e",
                path: "/project/replay",
                old_id: &"p".repeat(40),
                new_id: &tip,
                requester: None,
                payload: push_payload(),
            })
            .await
            .unwrap()
        else {
            panic!("insert");
        };
        st.mark_done_for_test(id, &tip).await.unwrap();
        st.set_control_flags(Some(true), None, None).await.unwrap();
        let replay = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "p→e",
                path: "/project/replay",
                old_id: &"p".repeat(40),
                new_id: &tip,
                requester: None,
                payload: push_payload(),
            })
            .await
            .unwrap();
        assert!(matches!(replay, EnqueueOutcome::Replay { .. }));
    }

    #[tokio::test]
    async fn b1_fifo_id_order_matches_commit_order_under_lock() {
        let (_t, st) = storage().await;
        let old = "0".repeat(40);
        let new = "1".repeat(40);

        // Hold the admission lock on a side connection while a concurrent
        // enqueue waits — then insert the earlier row and only then commit.
        // Without FOR UPDATE, the waiter could commit a larger id first and
        // B2.5 would treat it as head; with the lock, id order = commit order
        // and B2.5 refuses the later id while the earlier Queued row exists.
        let holder = st.get_connection().begin().await.unwrap();
        holder
            .execute_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT id FROM queue_control WHERE id = 1 FOR UPDATE".to_owned(),
            ))
            .await
            .unwrap();

        let waiter = st.clone();
        let old_w = old.clone();
        let new_w = new.clone();
        let enqueue_later = tokio::spawn(async move {
            waiter
                .enqueue_atomic(EnqueueParams {
                    kind: PushQueueKindEnum::Merge,
                    operation_id: "CL-FIFO-LATER",
                    path: "/fifo/later",
                    old_id: &old_w,
                    new_id: &new_w,
                    requester: None,
                    payload: json!({}),
                })
                .await
        });
        // Give the waiter time to block on FOR UPDATE.
        tokio::time::sleep(std::time::Duration::from_millis(80)).await;

        let early = holder
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                INSERT INTO push_queue (
                    kind, operation_id, path, old_id, new_id,
                    requester, payload, status, heartbeat_at
                ) VALUES (
                    'merge'::push_queue_kind_enum, 'CL-FIFO-EARLY', '/fifo/early',
                    $1, $2, NULL, '{}'::jsonb,
                    'Queued'::push_queue_status_enum, now()
                )
                RETURNING id
                "#,
                [Value::from(old.clone()), Value::from(new.clone())],
            ))
            .await
            .unwrap()
            .expect("early insert");
        let early_id: i64 = early.try_get("", "id").unwrap();
        holder.commit().await.unwrap();

        let later = enqueue_later.await.unwrap().unwrap();
        let EnqueueOutcome::Inserted { id: later_id } = later else {
            panic!("expected later insert, got {later:?}");
        };
        assert!(
            early_id < later_id,
            "admission lock must force earlier commit → smaller id"
        );

        // B2.5 must not treat the later id as head while early is still Queued.
        assert_eq!(
            st.claim_for_execution(later_id).await.unwrap(),
            ClaimOutcome::Missed
        );
        assert_eq!(
            st.claim_for_execution(early_id).await.unwrap(),
            ClaimOutcome::Claimed
        );
    }

    #[tokio::test]
    async fn b25_expected_baselines_come_from_root_inside_claim_txn() {
        use chrono::Utc;
        use sea_orm::Set;

        let (_t, st) = storage().await;
        let commit = "c".repeat(40);
        let tree = "t".repeat(40);
        mega_refs::ActiveModel {
            id: Set(1),
            path: Set("/".into()),
            ref_name: Set(MEGA_BRANCH_NAME.into()),
            ref_commit_hash: Set(commit.clone()),
            ref_tree_hash: Set(tree.clone()),
            is_cl: Set(false),
            created_at: Set(Utc::now().naive_utc()),
            updated_at: Set(Utc::now().naive_utc()),
        }
        .insert(st.get_connection())
        .await
        .unwrap();

        let EnqueueOutcome::Inserted { id } = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CL-BASELINE",
                path: "/baseline",
                old_id: &"0".repeat(40),
                new_id: &"1".repeat(40),
                requester: None,
                payload: json!({}),
            })
            .await
            .unwrap()
        else {
            panic!("insert");
        };
        assert_eq!(
            st.claim_for_execution(id).await.unwrap(),
            ClaimOutcome::Claimed
        );
        let row = st.get_by_id(id).await.unwrap().unwrap();
        assert_eq!(row.expected_commit_hash.as_deref(), Some(commit.as_str()));
        assert_eq!(row.expected_tree_hash.as_deref(), Some(tree.as_str()));
    }

    #[tokio::test]
    async fn b25_baseline_sees_root_after_predecessor_finishes() {
        use chrono::Utc;
        use sea_orm::Set;

        let (_t, st) = storage().await;
        let r0_commit = "0".repeat(40);
        let r0_tree = "a".repeat(40);
        mega_refs::ActiveModel {
            id: Set(1),
            path: Set("/".into()),
            ref_name: Set(MEGA_BRANCH_NAME.into()),
            ref_commit_hash: Set(r0_commit.clone()),
            ref_tree_hash: Set(r0_tree.clone()),
            is_cl: Set(false),
            created_at: Set(Utc::now().naive_utc()),
            updated_at: Set(Utc::now().naive_utc()),
        }
        .insert(st.get_connection())
        .await
        .unwrap();

        let old = "1".repeat(40);
        let new = "2".repeat(40);
        let EnqueueOutcome::Inserted { id: first } = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CL-PRED",
                path: "/pred",
                old_id: &old,
                new_id: &new,
                requester: None,
                payload: json!({}),
            })
            .await
            .unwrap()
        else {
            panic!("first");
        };
        let EnqueueOutcome::Inserted { id: second } = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CL-NEXT",
                path: "/next",
                old_id: &old,
                new_id: &new,
                requester: None,
                payload: json!({}),
            })
            .await
            .unwrap()
        else {
            panic!("second");
        };

        assert_eq!(
            st.claim_for_execution(first).await.unwrap(),
            ClaimOutcome::Claimed
        );
        let head = st.get_by_id(first).await.unwrap().unwrap();
        assert_eq!(
            head.expected_commit_hash.as_deref(),
            Some(r0_commit.as_str())
        );

        // Predecessor finishes and advances the root (legitimate B3).
        let r1_commit = "9".repeat(40);
        let r1_tree = "b".repeat(40);
        st.get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                r#"
                UPDATE mega_refs
                   SET ref_commit_hash = $1, ref_tree_hash = $2, updated_at = now()
                 WHERE path = '/' AND ref_name = $3
                "#,
                [
                    Value::from(r1_commit.clone()),
                    Value::from(r1_tree.clone()),
                    Value::from(MEGA_BRANCH_NAME.to_owned()),
                ],
            ))
            .await
            .unwrap();
        st.mark_done_for_test(first, &r1_commit).await.unwrap();

        assert_eq!(
            st.claim_for_execution(second).await.unwrap(),
            ClaimOutcome::Claimed
        );
        let next = st.get_by_id(second).await.unwrap().unwrap();
        // Must capture the post-predecessor root, not the pre-claim stale tip.
        assert_eq!(
            next.expected_commit_hash.as_deref(),
            Some(r1_commit.as_str())
        );
        assert_eq!(next.expected_tree_hash.as_deref(), Some(r1_tree.as_str()));
    }

    #[tokio::test]
    async fn b1_different_push_baselines_to_same_tip_are_distinct_ops() {
        let (_t, st) = storage().await;
        let tip = "c".repeat(40);
        let first = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "a→c",
                path: "/project/base",
                old_id: &"a".repeat(40),
                new_id: &tip,
                requester: None,
                payload: push_payload(),
            })
            .await
            .unwrap();
        assert!(matches!(first, EnqueueOutcome::Inserted { .. }));
        // Same path, different fingerprint → path conflict (ADR-TP-10), not adopt.
        let second = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Push,
                operation_id: "b→c",
                path: "/project/base",
                old_id: &"b".repeat(40),
                new_id: &tip,
                requester: None,
                payload: push_payload(),
            })
            .await
            .unwrap();
        assert!(matches!(
            second,
            EnqueueOutcome::Rejected {
                reason: EnqueueRejectReason::ActivePushPathConflict
            }
        ));
    }

    #[tokio::test]
    async fn b25_hard_stopped_refuses_claim() {
        let (_t, st) = storage().await;
        let EnqueueOutcome::Inserted { id } = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CL-HS",
                path: "/hs",
                old_id: &"0".repeat(40),
                new_id: &"1".repeat(40),
                requester: None,
                payload: json!({}),
            })
            .await
            .unwrap()
        else {
            panic!("insert");
        };
        st.set_control_flags(None, Some(true), None).await.unwrap();
        let outcome = st.claim_for_execution(id).await.unwrap();
        assert_eq!(outcome, ClaimOutcome::HardStopped);
        let row = st.get_by_id(id).await.unwrap().unwrap();
        assert_eq!(row.status, PushQueueStatusEnum::Queued);
    }

    #[tokio::test]
    async fn b1_terminal_retry_copies_persisted_payload() {
        let (_t, st) = storage().await;
        let original = json!({"cl_link": "CL-ORIG", "n": 1});
        let EnqueueOutcome::Inserted { id: old_id } = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CL-RETRY",
                path: "/retry",
                old_id: &"0".repeat(40),
                new_id: &"1".repeat(40),
                requester: None,
                payload: original.clone(),
            })
            .await
            .unwrap()
        else {
            panic!("insert");
        };
        st.mark_failed_for_test(old_id).await.unwrap();

        let EnqueueOutcome::Inserted { id: new_id } = st
            .enqueue_atomic(EnqueueParams {
                kind: PushQueueKindEnum::Merge,
                operation_id: "CL-RETRY",
                path: "/retry",
                old_id: &"0".repeat(40),
                new_id: &"1".repeat(40),
                requester: None,
                // Caller supplies a divergent payload (e.g. crash recovery
                // without the original descriptor) — B1 must copy the old one.
                payload: json!({"cl_link": "CL-WRONG", "n": 99}),
            })
            .await
            .unwrap()
        else {
            panic!("retry insert");
        };
        assert_ne!(old_id, new_id);
        let row = st.get_by_id(new_id).await.unwrap().unwrap();
        assert_eq!(row.payload, original);
    }
}
