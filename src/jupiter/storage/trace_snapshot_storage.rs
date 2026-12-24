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
