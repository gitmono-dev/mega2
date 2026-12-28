//! Derived snapshots. Each generation has a monotonic journal prefix.
//! The caller owns the transaction and locks the stream's projection head.

use std::collections::HashMap;

use sea_orm::{ConnectionTrait, DbBackend, Statement};
use uuid::Uuid;

use crate::{
    ceres::traces::parser::{CaptureSchema, CheckpointParse, InvalidCheckpoint},
    common::errors::{MegaError, TracesError},
};

#[derive(Clone, Copy)]
pub(crate) struct Generation {
    pub number: i64,
    pub seq: i64,
}

pub(crate) async fn lock_generation(
    txn: &impl ConnectionTrait,
    stream: &str,
    seq: i64,
) -> Result<Generation, MegaError> {
    txn.execute_raw(Statement::from_sql_and_values(DbBackend::Postgres,
        "INSERT INTO trace_snapshot_head(stream_id,generation) VALUES ($1,1) ON CONFLICT DO NOTHING",
        [stream.into()])).await?;
    let head = txn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT generation,indexed_seq FROM trace_snapshot_head WHERE stream_id=$1 FOR UPDATE",
            [stream.into()],
        ))
        .await?
        .ok_or(TracesError::ObjectIntegrity)?;
    let indexed: i64 = head.try_get("", "indexed_seq")?;
    if indexed + 1 != seq && indexed != seq {
        return Err(TracesError::ObjectIntegrity.into());
    }
    Ok(Generation {
        number: head.try_get("", "generation")?,
        seq,
    })
}

pub(crate) async fn known(
    txn: &impl ConnectionTrait,
    stream: &str,
    generation: i64,
) -> Result<HashMap<String, String>, MegaError> {
    let rows = txn
        .query_all_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT c.checkpoint_key,c.original_tree FROM trace_snapshot a
         JOIN trace_checkpoint c ON c.id=a.checkpoint_id AND c.stream_id=a.stream_id
         WHERE a.stream_id=$1 AND a.generation=$2",
            [stream.into(), generation.into()],
        ))
        .await?;
    let mut result = HashMap::with_capacity(rows.len());
    for row in rows {
        result.insert(
            row.try_get("", "checkpoint_key")?,
            row.try_get("", "original_tree")?,
        );
    }
    Ok(result)
}

pub(crate) async fn write_snapshot(
    txn: &impl ConnectionTrait,
    stream: &str,
    generation: Generation,
    checkpoint_id: &str,
    resource: Option<&str>,
    checkpoint: &CheckpointParse,
    schema: &CaptureSchema,
) -> Result<(), MegaError> {
    let (agent, time, redacted, status) = match schema {
        CaptureSchema::Supported {
            agent_kind,
            created_at,
            redacted,
            ..
        } => (
            agent_kind.as_str(),
            Some(*created_at),
            *redacted,
            if *redacted { "complete" } else { "unredacted" },
        ),
        CaptureSchema::Unsupported => ("", None, false, "unsupported"),
        CaptureSchema::Invalid { .. } => ("", None, false, "invalid"),
    };
    let (source, code, descriptor, status) = match checkpoint {
        CheckpointParse::Parsed(parsed)
            if matches!(schema, CaptureSchema::Supported { .. }) && parsed.transcript.is_some() =>
        {
            (
                parsed.session_key.as_deref(),
                parsed.source_code_oid.as_deref(),
                parsed.transcript.as_ref().filter(|_| redacted),
                status,
            )
        }
        CheckpointParse::Invalid {
            reason: InvalidCheckpoint::OverBudget,
            ..
        } => (None, None, None, "over_budget"),
        CheckpointParse::Invalid { .. } => (None, None, None, "invalid"),
        _ => (
            None,
            None,
            None,
            if status == "complete" {
                "invalid"
            } else {
                status
            },
        ),
    };
    let key = source.map_or_else(
        || format!("fallback:{checkpoint_id}"),
        |s| format!("libra:{s}"),
    );
    let id = Uuid::new_v4().to_string();
    txn.execute_raw(Statement::from_sql_and_values(DbBackend::Postgres,
        "INSERT INTO trace_snapshot_session(stream_id,session_key,session_id) VALUES($1,$2,$3) ON CONFLICT(stream_id,session_key) DO NOTHING",
        [stream.into(),key.clone().into(),id.into()])).await?;
    let partial = matches!(checkpoint, CheckpointParse::Parsed(parsed) if parsed.capture_partial);
    let digest = descriptor.map(|d| d.digest.as_str());
    let len = descriptor.and_then(|d| d.parts.last().map(|p| p.end));
    let result=txn.execute_raw(Statement::from_sql_and_values(DbBackend::Postgres,
        "INSERT INTO trace_snapshot(stream_id,generation,checkpoint_id,first_seq,session_id,agent_kind,capture_time,code_oid,redacted,resource_id,content_digest,byte_len,status,capture_partial)
         SELECT stream_id,$2,$3,$4,session_id,$5,$6,$7,$8,$9,$10,$11,$12,$14 FROM trace_snapshot_session
         WHERE stream_id=$1 AND session_key=$13 ON CONFLICT DO NOTHING",
        [stream.into(),generation.number.into(),checkpoint_id.into(),generation.seq.into(),agent.into(),time.into(),code.into(),redacted.into(),resource.into(),digest.into(),len.into(),status.into(),key.into(),partial.into()])).await?;
    if result.rows_affected() == 0 {
        return Ok(());
    }
    if let Some(descriptor) = descriptor {
        for (ordinal, part) in descriptor.parts.iter().enumerate() {
            txn.execute_raw(Statement::from_sql_and_values(DbBackend::Postgres,
                "INSERT INTO trace_snapshot_part(stream_id,generation,checkpoint_id,ordinal,oid,byte_start,byte_end) VALUES($1,$2,$3,$4,$5,$6,$7)",
                [stream.into(),generation.number.into(),checkpoint_id.into(),(ordinal as i32).into(),part.oid.clone().into(),part.start.into(),part.end.into()])).await?;
        }
    }
    Ok(())
}

// MTS-05: replay is deliberately independent of the search index version.
pub(crate) mod replay {
    use sea_orm::{
        ColumnTrait, ConnectionTrait, DatabaseConnection, DbBackend, EntityTrait, QueryFilter,
        QueryOrder, QuerySelect, Statement, TransactionTrait,
    };

    use crate::{
        callisto::{trace_ref_update, trace_stream},
        common::errors::{MegaError, TracesError},
        jupiter::{
            service::trace_object_service::TraceObjectService,
            storage::{
                trace_projection_storage::TraceProjectionStore,
                trace_storage_state_storage::TypedWriteMode,
                trace_typed_storage::mark_typed_v2_transaction,
            },
        },
    };

    /// Only streams whose old index is ahead of the snapshot projection, or
    /// whose previously started repair was interrupted, need background work.
    pub(crate) async fn candidates(db: &DatabaseConnection) -> Result<Vec<String>, MegaError> {
        db.query_all_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT s.id FROM trace_stream s LEFT JOIN trace_snapshot_head h ON s.id=h.stream_id
             WHERE h.replay_generation IS NOT NULL OR EXISTS (
                SELECT 1 FROM trace_ref_update j WHERE j.stream_id=s.id
                AND j.ref_sequence=COALESCE(h.indexed_seq,0)+1 AND j.state='indexed'
             ) ORDER BY s.id",
        ))
        .await?
        .into_iter()
        .map(|r| Ok(r.try_get("", "id")?))
        .collect()
    }

    #[derive(Clone, Copy, PartialEq, Eq)]
    pub(crate) enum Request {
        Background,
        Start,
        // Explicit operator action. Never inferred from a failed comparison.
        Restart,
        // Another worker may have published the candidate between CLI steps.
        Continue,
    }

    /// Advance one committed sequence. Dropping the future before commit rolls
    /// back both the shadow rows and their cursor. A stale background scan must
    /// not start a second repair after another worker has completed the first.
    pub(crate) async fn step(
        db: &DatabaseConnection,
        objects: &TraceObjectService,
        mode: TypedWriteMode,
        id: &str,
        request: Request,
    ) -> Result<bool, MegaError> {
        let txn = db.begin().await?;
        let state: String = txn
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT state FROM trace_storage_state WHERE singleton FOR SHARE",
            ))
            .await?
            .ok_or(TracesError::StorageStateConflict)?
            .try_get("", "state")?;
        match state.as_str() {
            "importing" | "ready" if request == Request::Background => return Ok(false),
            "legacy" => {}
            "active" if mode == TypedWriteMode::TypedV2 => {}
            _ => return Err(TracesError::StorageStateConflict.into()),
        }
        if mode == TypedWriteMode::TypedV2 {
            mark_typed_v2_transaction(&txn).await?;
        }
        let sql =
            |query: &str| Statement::from_sql_and_values(DbBackend::Postgres, query, [id.into()]);
        if request != Request::Background
            && trace_stream::Entity::find_by_id(id.to_owned())
                .one(&txn)
                .await?
                .is_none()
        {
            return Err(TracesError::UnknownScope.into());
        }
        txn.execute_raw(sql("INSERT INTO trace_snapshot_head(stream_id,generation)
            VALUES ($1,1) ON CONFLICT (stream_id) DO NOTHING"))
            .await?;
        let head = txn
            .query_one_raw(sql(
                "SELECT generation,indexed_seq,replay_generation,replay_seq
            FROM trace_snapshot_head WHERE stream_id=$1 FOR UPDATE",
            ))
            .await?
            .ok_or(TracesError::UnknownScope)?;
        let live: i64 = head.try_get("", "generation")?;
        let indexed: i64 = head.try_get("", "indexed_seq")?;
        let candidate: Option<i64> = head.try_get("", "replay_generation")?;
        if request == Request::Continue && candidate.is_none() {
            return Ok(false);
        }
        let mut cursor: i64 = head.try_get("", "replay_seq")?;
        let generation =
            candidate.unwrap_or(live.checked_add(1).ok_or(TracesError::ObjectIntegrity)?);
        let witness = generation
            .checked_add(1)
            .ok_or(TracesError::ObjectIntegrity)?;
        let bound = |query: &str| {
            Statement::from_sql_and_values(
                DbBackend::Postgres,
                query,
                [id.into(), generation.into(), witness.into()],
            )
        };
        // Only the two unpublished generations may be discarded. The head
        // lock excludes concurrent append, restart and cutover. If the first
        // journal row fails to project, rollback also restores the old cursor.
        if generation != live.checked_add(1).ok_or(TracesError::ObjectIntegrity)? {
            return Err(TracesError::ObjectIntegrity.into());
        }
        if request == Request::Restart {
            if candidate.is_none() {
                return Err(MegaError::Other(
                    "no pending snapshot replay to restart".into(),
                ));
            }
            for table in ["trace_snapshot_part", "trace_snapshot"] {
                txn.execute_raw(bound(&format!(
                    "DELETE FROM {table} WHERE stream_id=$1 AND generation IN ($2,$3)"
                )))
                .await?;
            }
            cursor = 0;
        } else if candidate.is_none()
            && (cursor != 0 || txn.query_one_raw(bound(
                "SELECT 1 FROM trace_snapshot WHERE stream_id=$1 AND generation IN ($2,$3) LIMIT 1"
            )).await?.is_some())
        {
            // Never inherit orphan rows when opening a new generation.
            return Err(TracesError::ObjectIntegrity.into());
        }
        let next = cursor.checked_add(1).ok_or(TracesError::ObjectIntegrity)?;
        let journal =
            || trace_ref_update::Entity::find().filter(trace_ref_update::Column::StreamId.eq(id));
        if candidate.is_none()
            && request == Request::Background
            && journal()
                .filter(trace_ref_update::Column::RefSequence.gt(indexed))
                .filter(trace_ref_update::Column::State.eq("indexed"))
                .one(&txn)
                .await?
                .is_none()
        {
            return Ok(false);
        }
        let row = journal()
            .filter(trace_ref_update::Column::RefSequence.eq(next))
            .filter(trace_ref_update::Column::State.eq("indexed"))
            .one(&txn)
            .await?;
        if let Some(row) = row {
            let stream = trace_stream::Entity::find_by_id(id.to_owned())
                .one(&txn)
                .await?
                .ok_or(TracesError::UnknownScope)?;
            let store = TraceProjectionStore::with_mode(db, objects, mode);
            // The previous generation may predate snapshots entirely. Keep
            // an independent replay from raw Git until the final comparison.
            for target in [generation, witness] {
                store
                    .project_generation(&txn, &stream, &row, target)
                    .await?;
            }
            txn.execute_raw(Statement::from_sql_and_values(DbBackend::Postgres,
                "UPDATE trace_snapshot_head SET replay_generation=$2,replay_seq=$3 WHERE stream_id=$1",
                [id.into(),generation.into(),next.into()])).await?;
            txn.commit().await?;
            return Ok(true);
        }

        if cursor == 0 || candidate.is_none() {
            return Err(MegaError::Other(
                "snapshot rebuild requires an indexed journal prefix".into(),
            ));
        }

        // Lock the published tip only during cutover. New pending pushes may
        // follow the indexed prefix and are consumed by normal indexing.
        let stream = trace_stream::Entity::find_by_id(id.to_owned())
            .lock_exclusive()
            .one(&txn)
            .await?
            .ok_or(TracesError::UnknownScope)?;
        let last = journal()
            .order_by_desc(trace_ref_update::Column::RefSequence)
            .one(&txn)
            .await?;
        let last = last.ok_or(TracesError::ObjectIntegrity)?;
        if stream.tip_oid.as_deref() != Some(last.new_tip.as_str())
            || cursor < indexed
            || cursor > last.ref_sequence
        {
            return Err(TracesError::ObjectIntegrity.into());
        }
        let valid: bool = txn.query_one_raw(Statement::from_sql_and_values(DbBackend::Postgres,
            "SELECT count(*)=$3 AND bool_and(ref_sequence=seq AND old_tip IS NOT DISTINCT FROM prior
                  AND (state='indexed')=(ref_sequence <= $2)) AS valid FROM (
              SELECT ref_sequence, state, old_tip, lag(new_tip) OVER w AS prior, row_number() OVER w AS seq
              FROM trace_ref_update WHERE stream_id=$1 WINDOW w AS (ORDER BY ref_sequence)
            ) journal", [id.into(),cursor.into(),last.ref_sequence.into()])).await?.ok_or(TracesError::ObjectIntegrity)?.try_get("", "valid")?;
        if !valid {
            return Err(TracesError::ObjectIntegrity.into());
        }
        // Compare both directions, including first_seq, role digests, code
        // links and every repeated part's ordinal/range. Never delete live rows.
        for table in ["trace_snapshot_part", "trace_snapshot"] {
            let mismatch = txn.query_one_raw(bound(&format!(
                "WITH a AS (SELECT to_jsonb(t)-'generation' AS item FROM {table} t WHERE stream_id=$1 AND generation=$2),
                      b AS (SELECT to_jsonb(t)-'generation' AS item FROM {table} t WHERE stream_id=$1 AND generation=$3)
                 (SELECT * FROM a EXCEPT ALL SELECT * FROM b)
                 UNION ALL (SELECT * FROM b EXCEPT ALL SELECT * FROM a) LIMIT 1"
            ))).await?;
            if mismatch.is_some() {
                return Err(TracesError::ObjectIntegrity.into());
            }
            txn.execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!("DELETE FROM {table} WHERE stream_id=$1 AND generation=$2"),
                [id.into(), witness.into()],
            ))
            .await?;
        }
        txn.execute_raw(sql(
            "UPDATE trace_snapshot_head SET generation=replay_generation,
            indexed_seq=replay_seq,replay_generation=NULL,replay_seq=0 WHERE stream_id=$1",
        ))
        .await?;
        txn.commit().await?;
        Ok(false)
    }
}
