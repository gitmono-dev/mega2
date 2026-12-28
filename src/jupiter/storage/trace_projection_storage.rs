//! Durable projection rows for one indexed trace journal entry.
//!
//! The publication tip stays on `trace_stream.tip_oid`. This module never
//! writes that column. The indexed tip is the journal row that reached
//! `indexed`.

use std::time::Duration;

use chrono::Utc;
use sea_orm::{
    ActiveModelTrait, ColumnTrait, Condition, ConnectionTrait, DatabaseBackend, DatabaseConnection,
    EntityTrait, QueryFilter, QueryOrder, Set, Statement, TransactionTrait,
};
use uuid::Uuid;

use super::trace_snapshot_storage::{self as snapshots, Generation};
use crate::{
    callisto::{
        trace_checkpoint, trace_code_link, trace_ref_update, trace_resource, trace_session,
        trace_stream,
    },
    ceres::traces::parser::{CaptureSchema, CheckpointParse},
    common::errors::{MegaError, TracesError},
    jupiter::{
        service::{
            trace_object_service::{RawObjectType, TraceObjectService},
            trace_projection_service::{
                CommitCheckpoints, ProjectionCache, ProjectionControl, TraceProjectionService,
            },
        },
        storage::trace_storage_state_storage::STORAGE_STATE_ACTIVE,
    },
};

struct CheckpointWrite<'a> {
    cache: Option<&'a ProjectionCache>,
    stream_id: &'a str,
    hash_kind: &'a str,
    generation: Option<Generation>,
    index_version: i64,
}

#[derive(Debug)]
pub struct TraceIndexRebuildSnapshot {
    pub stream_id: String,
    pub accepted_seq: i64,
    pub indexed_seq: i64,
    accepted_tip: Option<String>,
    rows: Vec<trace_ref_update::Model>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TraceIndexRebuildResult {
    pub accepted_seq: i64,
    pub indexed_seq: i64,
    pub rebuilt_seq: i64,
}

/// One pass over the durable ref journal.
pub struct TraceProjectionStore<'a> {
    db: &'a DatabaseConnection,
    objects: &'a TraceObjectService,
    write_mode: crate::jupiter::storage::trace_storage_state_storage::TypedWriteMode,
}

impl<'a> TraceProjectionStore<'a> {
    pub fn new(db: &'a DatabaseConnection, objects: &'a TraceObjectService) -> Self {
        Self {
            db,
            objects,
            write_mode:
                crate::jupiter::storage::trace_storage_state_storage::TypedWriteMode::LegacyOnly,
        }
    }

    pub fn with_mode(
        db: &'a DatabaseConnection,
        objects: &'a TraceObjectService,
        write_mode: crate::jupiter::storage::trace_storage_state_storage::TypedWriteMode,
    ) -> Self {
        Self {
            db,
            objects,
            write_mode,
        }
    }

    /// Index every currently claimable journal row.
    ///
    /// A row is claimable only when every lower `ref_sequence` for that stream
    /// is already `indexed`. The accepted tip is not moved.
    pub async fn index_available(&self) -> Result<usize, MegaError> {
        self.index_available_inner()
            .await
            .map_err(MegaError::map_storage_state_conflict)
    }

    async fn index_available_inner(&self) -> Result<usize, MegaError> {
        let now = Utc::now().fixed_offset();
        let rows = trace_ref_update::Entity::find()
            .filter(
                Condition::any()
                    .add(trace_ref_update::Column::State.eq("pending"))
                    .add(
                        Condition::all()
                            .add(trace_ref_update::Column::State.eq("claimed"))
                            .add(trace_ref_update::Column::ClaimUntil.lt(now)),
                    ),
            )
            .order_by_asc(trace_ref_update::Column::StreamId)
            .order_by_asc(trace_ref_update::Column::RefSequence)
            .all(self.db)
            .await?;
        // Rows are ordered by stream. A long projection can outlive its
        // claim and fail first on every tick. Skip its suffix, but give every
        // other stream a turn before reporting the original error.
        let mut indexed = 0;
        let mut first_error = None;
        let mut blocked = None;
        for row in rows {
            if blocked.as_ref() == Some(&row.stream_id) {
                continue;
            }
            match self.index_row(&row).await {
                Ok(true) => indexed += 1,
                Ok(false) => blocked = Some(row.stream_id),
                Err(error) => {
                    blocked = Some(row.stream_id);
                    first_error.get_or_insert(error);
                }
            }
        }
        first_error.map_or(Ok(indexed), Err)
    }

    async fn index_row(&self, row: &trace_ref_update::Model) -> Result<bool, MegaError> {
        if !self.prefix_is_indexed(row).await? || !self.claim(row).await? {
            return Ok(false);
        }
        self.project_claimed(row).await?;
        Ok(true)
    }

    async fn prefix_is_indexed(&self, row: &trace_ref_update::Model) -> Result<bool, MegaError> {
        if row.ref_sequence <= 1 {
            return Ok(true);
        }
        // Old servers may have indexed the journal without building snapshots.
        // Leave this stream to replay until both prefixes agree.
        Ok(self.db.query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT 1 FROM trace_ref_update j JOIN trace_snapshot_head h ON j.stream_id=h.stream_id
             WHERE j.stream_id=$1 AND j.ref_sequence=$2 AND j.state='indexed' AND h.indexed_seq >= $2",
            [row.stream_id.clone().into(),(row.ref_sequence-1).into()]
        )).await?.is_some())
    }

    async fn claim(&self, row: &trace_ref_update::Model) -> Result<bool, MegaError> {
        let backend = self.db.get_database_backend();
        let statement = Statement::from_sql_and_values(
            backend,
            "UPDATE trace_ref_update
             SET state = 'claimed',
                 claim_until = now() + interval '30 seconds',
                 attempt_count = attempt_count + 1
             WHERE id IN (SELECT id FROM trace_ref_update
                 WHERE id = $1 AND attempt_count=$2
                 AND (state = 'pending' OR (state = 'claimed' AND claim_until < now()))
                 FOR UPDATE SKIP LOCKED)",
            [row.id.clone().into(), row.attempt_count.into()],
        );
        let result = if self.write_mode
            == crate::jupiter::storage::trace_storage_state_storage::TypedWriteMode::TypedV2
        {
            let txn = self.db.begin().await?;
            crate::jupiter::storage::trace_typed_storage::mark_typed_v2_transaction(&txn).await?;
            let result = txn.execute_raw(statement).await?;
            txn.commit().await?;
            result
        } else {
            self.db.execute_raw(statement).await?
        };
        Ok(result.rows_affected() == 1)
    }

    async fn project_claimed(&self, row: &trace_ref_update::Model) -> Result<(), MegaError> {
        let stream = trace_stream::Entity::find_by_id(row.stream_id.clone())
            .one(self.db)
            .await?
            .ok_or_else(|| MegaError::Other("trace journal names a missing stream".into()))?;
        let txn = self.db.begin().await?;
        let kept = match self.project_on(&txn, &stream, row).await {
            Ok(kept) => kept,
            Err(error) => {
                txn.rollback().await?;
                return Err(error);
            }
        };
        if !kept {
            txn.rollback().await?;
            return Ok(());
        }
        txn.commit().await?;
        // Concurrent publication may legitimately advance the accepted tip.
        // This transaction writes only projections and the claimed journal row.
        Ok(())
    }

    /// Read and write this journal row on one transaction. The indexed update
    /// is reached only after the projection reader returns.
    async fn project_on<C>(
        &self,
        txn: &C,
        stream: &trace_stream::Model,
        row: &trace_ref_update::Model,
    ) -> Result<bool, MegaError>
    where
        C: ConnectionTrait,
    {
        self.mark_typed(txn).await?;
        // A claim can expire between claim and start. Fence by attempt and
        // hold the journal row while projecting so expired-lease scans skip
        // an active worker. A crashed writer releases this lock automatically.
        let attempt = row
            .attempt_count
            .checked_add(1)
            .ok_or(TracesError::ObjectIntegrity)?;
        let owner = txn
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT id FROM trace_ref_update
             WHERE id=$1 AND state='claimed' AND attempt_count=$2 FOR NO KEY UPDATE",
                [row.id.clone().into(), attempt.into()],
            ))
            .await?;
        if owner.is_none() {
            return Ok(false);
        }
        let generation = snapshots::lock_generation(txn, &stream.id, row.ref_sequence).await?;
        self.project_generation(txn, stream, row, generation.number)
            .await?;
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE trace_snapshot_head SET indexed_seq=$2 WHERE stream_id=$1 AND generation=$3",
            [
                stream.id.clone().into(),
                row.ref_sequence.into(),
                generation.number.into(),
            ],
        ))
        .await?;
        let updated = txn
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "UPDATE trace_ref_update
                 SET state = 'indexed', claim_until = NULL
                 WHERE id = $1 AND state = 'claimed'",
                [row.id.clone().into()],
            ))
            .await?;
        Ok(updated.rows_affected() == 1)
    }

    async fn mark_typed(&self, txn: &impl ConnectionTrait) -> Result<(), MegaError> {
        if self.write_mode
            == crate::jupiter::storage::trace_storage_state_storage::TypedWriteMode::TypedV2
        {
            crate::jupiter::storage::trace_typed_storage::mark_typed_v2_transaction(txn).await?;
        }
        Ok(())
    }

    /// The caller holds the head lock and commits cursor movement atomically.
    pub(crate) async fn project_generation(
        &self,
        txn: &impl ConnectionTrait,
        stream: &trace_stream::Model,
        row: &trace_ref_update::Model,
        generation: i64,
    ) -> Result<(), MegaError> {
        // Preserve the typed/legacy source selection for the entire cache lifetime.
        let state: String = txn
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT state FROM trace_storage_state WHERE singleton FOR SHARE",
            ))
            .await?
            .ok_or(TracesError::StorageStateConflict)?
            .try_get("", "state")?;
        use crate::jupiter::storage::trace_storage_state_storage::{
            STORAGE_STATE_LEGACY, TypedWriteMode,
        };
        match state.as_str() {
            STORAGE_STATE_LEGACY => {}
            STORAGE_STATE_ACTIVE if self.write_mode == TypedWriteMode::TypedV2 => {}
            _ => return Err(TracesError::StorageStateConflict.into()),
        }
        let cache = ProjectionCache::default();
        let known = snapshots::known(txn, &stream.id, generation).await?;
        let projected = TraceProjectionService::for_transaction(self.objects.clone(), &cache)
            .new_checkpoints(
                txn,
                &stream.id,
                &row.new_tip,
                row.old_tip.as_deref(),
                &known,
                &ProjectionControl::new(Duration::from_secs(120)),
            )
            .await?;
        tokio::time::timeout(
            Duration::from_secs(120),
            self.write_projected(
                txn,
                stream,
                &projected,
                crate::ceres::traces::fragments::FRAGMENT_INDEX_VERSION,
                Some(Generation {
                    number: generation,
                    seq: row.ref_sequence,
                }),
                Some(&cache),
            ),
        )
        .await
        .map_err(|_| TracesError::QueryTimeout)?
    }

    /// Capture the accepted and contiguous indexed watermarks with one
    /// repeatable-read snapshot.
    pub async fn rebuild_snapshot(
        &self,
        stream_id: &str,
    ) -> Result<TraceIndexRebuildSnapshot, MegaError> {
        self.rebuild_snapshot_inner(stream_id)
            .await
            .map_err(MegaError::map_storage_state_conflict)
    }

    async fn rebuild_snapshot_inner(
        &self,
        stream_id: &str,
    ) -> Result<TraceIndexRebuildSnapshot, MegaError> {
        let txn = self.db.begin().await?;
        txn.execute_unprepared("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            .await?;
        let stream = trace_stream::Entity::find_by_id(stream_id.to_owned())
            .one(&txn)
            .await?
            .ok_or_else(|| MegaError::Other("trace stream does not exist".into()))?;
        let rows = trace_ref_update::Entity::find()
            .filter(trace_ref_update::Column::StreamId.eq(stream_id))
            .order_by_asc(trace_ref_update::Column::RefSequence)
            .all(&txn)
            .await?;
        let accepted_seq = rows.last().map_or(0, |row| row.ref_sequence);
        let mut indexed_seq = 0;
        let mut indexed_rows = Vec::new();
        for row in rows {
            if row.ref_sequence != indexed_seq + 1 || row.state != "indexed" {
                break;
            }
            indexed_seq = row.ref_sequence;
            indexed_rows.push(row);
        }
        txn.commit().await?;
        Ok(TraceIndexRebuildSnapshot {
            stream_id: stream_id.to_owned(),
            accepted_seq,
            indexed_seq,
            accepted_tip: stream.tip_oid,
            rows: indexed_rows,
        })
    }

    /// Replay the fixed indexed prefix into a new fragment version.
    ///
    /// Each journal row commits atomically. Replaying a completed row is
    /// idempotent, so a later invocation can resume after an interruption.
    pub async fn rebuild_indexed<F>(
        &self,
        snapshot: TraceIndexRebuildSnapshot,
        index_version: i64,
        progress: F,
    ) -> Result<TraceIndexRebuildResult, MegaError>
    where
        F: FnMut(i64),
    {
        self.rebuild_indexed_inner(snapshot, index_version, progress)
            .await
            .map_err(MegaError::map_storage_state_conflict)
    }

    async fn rebuild_indexed_inner<F>(
        &self,
        snapshot: TraceIndexRebuildSnapshot,
        index_version: i64,
        mut progress: F,
    ) -> Result<TraceIndexRebuildResult, MegaError>
    where
        F: FnMut(i64),
    {
        if index_version < 1 {
            return Err(MegaError::Other(
                "trace fragment index version must be positive".into(),
            ));
        }
        let stream_id = snapshot.stream_id.as_str();
        let mut rebuilt_seq = 0;
        for row in snapshot.rows {
            let stream = trace_stream::Entity::find_by_id(row.stream_id.clone())
                .one(self.db)
                .await?
                .ok_or_else(|| MegaError::Other("trace journal names a missing stream".into()))?;
            if stream.tip_oid != snapshot.accepted_tip {
                return Err(MegaError::Other(
                    "accepted trace tip changed during index rebuild".into(),
                ));
            }
            let txn = self.db.begin().await?;
            self.mark_typed(&txn).await?;
            let projected = match TraceProjectionService::new(self.objects.clone())
                .checkpoints_at_commit(
                    &txn,
                    &stream.id,
                    &row.new_tip,
                    &ProjectionControl::new(Duration::from_secs(30)),
                )
                .await
            {
                Ok(projected) => projected,
                Err(error) => {
                    txn.rollback().await?;
                    return Err(error);
                }
            };
            if let Err(error) = self
                .write_projected(&txn, &stream, &projected, index_version, None, None)
                .await
            {
                txn.rollback().await?;
                return Err(error);
            }
            txn.commit().await?;
            let after = trace_stream::Entity::find_by_id(stream.id)
                .one(self.db)
                .await?
                .ok_or_else(|| {
                    MegaError::Other("trace stream disappeared during version rebuild".into())
                })?;
            if after.tip_oid != snapshot.accepted_tip {
                return Err(MegaError::Other(
                    "trace index rebuild changed the accepted tip".into(),
                ));
            }
            rebuilt_seq = row.ref_sequence;
            progress(rebuilt_seq);
        }
        let after = trace_stream::Entity::find_by_id(stream_id.to_owned())
            .one(self.db)
            .await?
            .ok_or_else(|| {
                MegaError::Other("trace stream disappeared during version rebuild".into())
            })?;
        if after.tip_oid != snapshot.accepted_tip {
            return Err(MegaError::Other(
                "accepted trace tip changed during index rebuild".into(),
            ));
        }
        Ok(TraceIndexRebuildResult {
            accepted_seq: snapshot.accepted_seq,
            indexed_seq: snapshot.indexed_seq,
            rebuilt_seq,
        })
    }

    async fn write_projected<C>(
        &self,
        txn: &C,
        stream: &trace_stream::Model,
        projected: &CommitCheckpoints,
        index_version: i64,
        generation: Option<Generation>,
        cache: Option<&ProjectionCache>,
    ) -> Result<(), MegaError>
    where
        C: ConnectionTrait,
    {
        let write = CheckpointWrite {
            cache,
            stream_id: &stream.id,
            hash_kind: &stream.hash_kind,
            generation,
            index_version,
        };
        for (index, (checkpoint, schema)) in projected
            .checkpoints
            .iter()
            .zip(&projected.schemas)
            .enumerate()
        {
            let operation = self.write_checkpoint(txn, checkpoint, schema, &write);
            if cache.is_some() {
                // The journal row lock, not a lease extension on a second
                // connection, fences this attempt through the last batch.
                tokio::time::timeout(Duration::from_secs(30), operation)
                    .await
                    .map_err(|_| TracesError::QueryTimeout)??;
                tracing::trace!(
                    completed = index + 1,
                    total = projected.checkpoints.len(),
                    "trace snapshot checkpoint projected"
                );
            } else {
                operation.await?;
            }
        }
        Ok(())
    }

    async fn write_checkpoint(
        &self,
        txn: &impl ConnectionTrait,
        checkpoint: &CheckpointParse,
        schema: &CaptureSchema,
        write: &CheckpointWrite<'_>,
    ) -> Result<(), MegaError> {
        let stream_id = write.stream_id;

        let (key, tree) = match checkpoint {
            CheckpointParse::Parsed(parsed) => (
                parsed.location.checkpoint_id.clone(),
                parsed.location.tree_oid.clone(),
            ),
            CheckpointParse::Invalid { key, tree_oid, .. } => (key.clone(), tree_oid.clone()),
        };
        let existing = trace_checkpoint::Entity::find()
            .filter(trace_checkpoint::Column::StreamId.eq(stream_id))
            .filter(trace_checkpoint::Column::CheckpointKey.eq(key.clone()))
            .one(txn)
            .await?;
        let checkpoint_id = if let Some(existing) = existing {
            if existing.original_tree != tree {
                return Err(TracesError::ObjectIntegrity.into());
            }
            existing.id
        } else {
            let id = Uuid::new_v4().to_string();
            trace_checkpoint::ActiveModel {
                id: Set(id.clone()),
                stream_id: Set(stream_id.to_owned()),
                checkpoint_key: Set(key.clone()),
                original_tree: Set(tree),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(txn)
            .await?;
            id
        };
        let mut resource = None;
        match schema {
            CaptureSchema::Supported { redacted, .. } => {
                self.ensure_session(txn, stream_id, &key).await?;
                let id = self.ensure_resource(txn, stream_id, &checkpoint_id).await?;
                let source = match checkpoint {
                    CheckpointParse::Parsed(p) => p.source_code_oid.as_deref(),
                    _ => None,
                };
                self.ensure_code_link(txn, stream_id, &checkpoint_id, source)
                    .await?;
                if *redacted
                    && let CheckpointParse::Parsed(parsed) = checkpoint
                    && let Some(descriptor) = parsed.transcript.as_ref()
                {
                    self.store_transcript(txn, write, &checkpoint_id, &id, descriptor)
                        .await?;
                }
                resource = Some(id);
            }
            CaptureSchema::Unsupported | CaptureSchema::Invalid { .. } => {
                self.ensure_session(txn, stream_id, &format!("unsupported:{key}"))
                    .await?;
            }
        }
        if let Some(generation) = write.generation {
            snapshots::write_snapshot(
                txn,
                stream_id,
                generation,
                &checkpoint_id,
                resource.as_deref(),
                checkpoint,
                schema,
            )
            .await?;
        }
        Ok(())
    }

    async fn ensure_session(
        &self,
        txn: &impl ConnectionTrait,
        stream_id: &str,
        session_key: &str,
    ) -> Result<(), MegaError> {
        let existing = trace_session::Entity::find()
            .filter(trace_session::Column::StreamId.eq(stream_id))
            .filter(trace_session::Column::SessionKey.eq(session_key))
            .one(txn)
            .await?;
        if existing.is_none() {
            trace_session::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                stream_id: Set(stream_id.to_owned()),
                session_key: Set(session_key.to_owned()),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(txn)
            .await?;
        }
        Ok(())
    }

    async fn ensure_resource(
        &self,
        txn: &impl ConnectionTrait,
        stream_id: &str,
        checkpoint_id: &str,
    ) -> Result<String, MegaError> {
        let existing = trace_resource::Entity::find()
            .filter(trace_resource::Column::CheckpointId.eq(checkpoint_id))
            .filter(trace_resource::Column::Ordinal.eq(0))
            .one(txn)
            .await?;
        if let Some(existing) = existing {
            return Ok(existing.id);
        }
        let id = Uuid::new_v4().to_string();
        trace_resource::ActiveModel {
            id: Set(id.clone()),
            stream_id: Set(stream_id.to_owned()),
            checkpoint_id: Set(checkpoint_id.to_owned()),
            ordinal: Set(0),
            byte_start: Set(0),
            byte_end: Set(0),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(txn)
        .await?;
        Ok(id)
    }

    async fn store_transcript(
        &self,
        txn: &impl ConnectionTrait,
        write: &CheckpointWrite<'_>,
        checkpoint: &str,
        resource: &str,
        descriptor: &crate::ceres::traces::manifest::VerifiedTranscript,
    ) -> Result<(), MegaError> {
        use crate::{
            ceres::traces::fragments::{FragmentStream, MAX_FRAGMENT_BYTES},
            jupiter::storage::trace_fragment_storage::{FRAGMENT_BATCH, store_fragments},
        };
        let mut stream = FragmentStream::default();
        let mut batch = Vec::with_capacity(FRAGMENT_BATCH + 1);
        for part in &descriptor.parts {
            let bytes = if let Some(cache) = write.cache
                && let Some(bytes) = cache.get(&part.oid, RawObjectType::Blob)?
            {
                bytes
            } else {
                self.read_transcript_part(txn, write.stream_id, write.hash_kind, &part.oid)
                    .await?
                    .ok_or(TracesError::ObjectIntegrity)?
            };
            if bytes.len() as i64 != part.end - part.start {
                return Err(TracesError::ObjectIntegrity.into());
            }
            for chunk in bytes.chunks(MAX_FRAGMENT_BYTES) {
                batch.extend(stream.feed(chunk).ok_or(TracesError::ObjectIntegrity)?);
                if batch.len() < FRAGMENT_BATCH {
                    continue;
                }
                store_fragments(
                    txn,
                    write.stream_id,
                    checkpoint,
                    resource,
                    write.index_version,
                    &batch,
                )
                .await?;
                batch.clear();
            }
        }
        batch.extend(stream.finish().ok_or(TracesError::ObjectIntegrity)?);
        store_fragments(
            txn,
            write.stream_id,
            checkpoint,
            resource,
            write.index_version,
            &batch,
        )
        .await
    }

    /// One manifest or transcript part. Non-members and unparseable ids degrade
    /// to `None`. A visible member on `active` that fails integrity does not.
    async fn read_transcript_part<C>(
        &self,
        db: &C,
        stream_id: &str,
        hash_kind: &str,
        oid: &str,
    ) -> Result<Option<Vec<u8>>, MegaError>
    where
        C: ConnectionTrait,
    {
        if !reference_oid(hash_kind, oid) || !visible_member(db, stream_id, hash_kind, oid).await? {
            return Ok(None);
        }
        let control = ProjectionControl::new(Duration::from_secs(30));
        match self
            .objects
            .read_fetch_member(db, stream_id, hash_kind, oid, &control)
            .await
        {
            Ok(object) => Ok(Some(object.into_bytes())),
            Err(MegaError::Traces(TracesError::ObjectIntegrity)) => {
                if storage_is_active(db).await? {
                    Err(MegaError::Traces(TracesError::ObjectIntegrity))
                } else {
                    Ok(None)
                }
            }
            Err(error) => Err(error),
        }
    }

    async fn ensure_code_link(
        &self,
        txn: &impl ConnectionTrait,
        stream_id: &str,
        checkpoint_id: &str,
        code_commit: Option<&str>,
    ) -> Result<(), MegaError> {
        let existing = trace_code_link::Entity::find()
            .filter(trace_code_link::Column::CheckpointId.eq(checkpoint_id))
            .one(txn)
            .await?;
        if existing.is_some() {
            return Ok(());
        }
        let (code_oid, link_state) =
            match code_commit.map(str::trim).filter(|value| !value.is_empty()) {
                Some(oid) => (Some(oid.to_owned()), "resolved"),
                None => (None, "unresolved"),
            };
        trace_code_link::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            stream_id: Set(stream_id.to_owned()),
            checkpoint_id: Set(checkpoint_id.to_owned()),
            code_oid: Set(code_oid),
            link_state: Set(link_state.to_owned()),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(txn)
        .await?;
        Ok(())
    }
}

fn reference_oid(hash_kind: &str, oid: &str) -> bool {
    let width = match hash_kind {
        "sha1" => 40,
        "sha256" => 64,
        _ => return false,
    };
    oid.len() == width && oid.bytes().all(|byte| byte.is_ascii_hexdigit())
}

async fn visible_member<C>(
    db: &C,
    stream_id: &str,
    hash_kind: &str,
    oid: &str,
) -> Result<bool, MegaError>
where
    C: ConnectionTrait,
{
    let row = db
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT visible FROM trace_object \
             WHERE stream_id COLLATE \"C\" = $1 COLLATE \"C\" \
               AND hash_kind COLLATE \"C\" = $2 COLLATE \"C\" \
               AND oid COLLATE \"C\" = $3 COLLATE \"C\"",
            [stream_id.into(), hash_kind.into(), oid.into()],
        ))
        .await
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
    let Some(row) = row else {
        return Ok(false);
    };
    row.try_get("", "visible")
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))
}

async fn storage_is_active<C>(db: &C) -> Result<bool, MegaError>
where
    C: ConnectionTrait,
{
    let row = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT state AS v FROM trace_storage_state".to_owned(),
        ))
        .await
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?
        .ok_or(MegaError::Traces(TracesError::ObjectIntegrity))?;
    let state: String = row
        .try_get("", "v")
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
    Ok(state == STORAGE_STATE_ACTIVE)
}

#[cfg(test)]
mod tests {
    use chrono::Utc;
    use git_internal::hash::HashKind;
    use sea_orm::{ActiveModelTrait, ColumnTrait, EntityTrait, QueryFilter, Set, TransactionTrait};
    use sha2::{Digest, Sha256};
    use uuid::Uuid;

    use super::*;
    use crate::{
        callisto::{
            trace_fragment, trace_object, trace_principal, trace_ref_update, trace_stream,
            trace_target,
        },
        ceres::traces::publication::tests::{Fixture, local_store},
        jupiter::{
            migration::apply_migrations, service::trace_object_service::TraceObjectService,
            tests::test_db_connection,
        },
    };

    struct Published {
        _directory: tempfile::TempDir,
        _store_dir: tempfile::TempDir,
        db: sea_orm::DatabaseConnection,
        objects: TraceObjectService,
        stream_id: String,
        commit: String,
        transcript_oid: String,
        manifest_oid: String,
    }

    async fn publish(transcript: &[u8], manifest_oid_text: Option<&str>) -> Published {
        let directory = tempfile::tempdir().unwrap();
        let db = test_db_connection(directory.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let (store_dir, store) = local_store().await;
        let objects = TraceObjectService::new(store);
        let mut fixture = Fixture::new(HashKind::Sha1);
        let metadata = br#"{"schema_version":2,"checkpoint_id":"abcd","agent_kind":"claude_code","created_at":1700000000}"#;
        let events = b"{}\n";
        let report = b"{}";
        let mut covered = Sha256::new();
        covered.update(metadata);
        covered.update(events);
        covered.update(transcript);
        covered.update(report);
        let hash_file = format!("sha256:{}", hex::encode(covered.finalize()));
        let metadata_oid = fixture.object("blob", metadata);
        let events_oid = fixture.object("blob", events);
        let transcript_oid = fixture.object("blob", transcript);
        let report_oid = fixture.object("blob", report);
        let hash_oid = fixture.object("blob", hash_file.as_bytes());
        let declared_transcript = manifest_oid_text.unwrap_or(transcript_oid.as_str());
        let manifest = serde_json::json!({
            "schema_version": 1,
            "checkpoint_id": "abcd",
            "content_hash": {
                "algorithm": "sha256",
                "path": "content_hash.txt",
                "coverage": ["metadata", "lifecycle_events", "transcript", "redaction_report"]
            },
            "entries": {
                "metadata": {"path": "metadata.json", "oid": metadata_oid, "byte_len": metadata.len()},
                "lifecycle_events": {"path": "events/lifecycle.jsonl", "oid": events_oid, "byte_len": events.len(), "schema_version": 2},
                "transcript": {"redaction": "redacted", "path": "transcript/t.jsonl", "oid": declared_transcript, "byte_len": transcript.len()},
                "redaction_report": {"path": "redaction_report.json", "oid": report_oid, "byte_len": report.len()},
                "content_hash": {"path": "content_hash.txt", "oid": hash_oid, "byte_len": hash_file.len()}
            }
        });
        let manifest_bytes = serde_json::to_vec(&manifest).unwrap();
        let manifest_oid = fixture.object("blob", &manifest_bytes);
        let events_tree = fixture.tree(&[("100644", b"lifecycle.jsonl", &events_oid)]);
        let transcript_tree = fixture.tree(&[("100644", b"t.jsonl", &transcript_oid)]);
        let leaf = fixture.tree(&[
            ("100644", b"content_hash.txt", &hash_oid),
            ("40000", b"events", &events_tree),
            ("100644", b"manifest.json", &manifest_oid),
            ("100644", b"metadata.json", &metadata_oid),
            ("100644", b"redaction_report.json", &report_oid),
            ("40000", b"transcript", &transcript_tree),
        ]);
        let prefix = fixture.tree(&[("40000", b"cd", &leaf)]);
        let checkpoints = fixture.tree(&[("40000", b"ab", &prefix)]);
        let root = fixture.tree(&[("40000", b"checkpoint", &checkpoints)]);
        let commit = fixture.commit(&root, None);
        let stream_id = insert_stream(&db, &commit).await;
        for (oid, _kind, bytes) in &fixture.objects {
            objects
                .put_raw(&stream_id, "sha1", oid, bytes)
                .await
                .unwrap();
            insert_visible(&db, &stream_id, oid).await;
        }
        insert_journal(&db, &stream_id, 1, &commit).await;
        Published {
            _directory: directory,
            _store_dir: store_dir,
            db,
            objects,
            stream_id,
            commit,
            transcript_oid,
            manifest_oid,
        }
    }

    async fn insert_stream(db: &sea_orm::DatabaseConnection, commit: &str) -> String {
        insert_named_stream(db, commit, Uuid::new_v4()).await
    }

    async fn insert_named_stream(
        db: &sea_orm::DatabaseConnection,
        commit: &str,
        id: Uuid,
    ) -> String {
        let now = Utc::now().fixed_offset();
        let principal = trace_principal::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .unwrap();
        let target_id = Uuid::new_v4().to_string();
        trace_target::ActiveModel {
            id: Set(target_id.clone()),
            target_kind: Set("native".to_owned()),
            project_path: Set(format!("/project/{target_id}")),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .unwrap();
        trace_stream::ActiveModel {
            id: Set(id.to_string()),
            principal_id: Set(principal.id),
            target_id: Set(target_id),
            source_repo_id: Set("trb12-source".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set("sha1".to_owned()),
            tip_oid: Set(Some(commit.to_owned())),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .unwrap()
        .id
    }

    async fn insert_visible(db: &sea_orm::DatabaseConnection, stream_id: &str, oid: &str) {
        trace_object::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            stream_id: Set(stream_id.to_owned()),
            hash_kind: Set("sha1".to_owned()),
            oid: Set(oid.to_owned()),
            visible: Set(true),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(db)
        .await
        .unwrap();
    }

    async fn insert_journal(
        db: &sea_orm::DatabaseConnection,
        stream_id: &str,
        sequence: i64,
        commit: &str,
    ) {
        trace_ref_update::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            stream_id: Set(stream_id.to_owned()),
            ref_sequence: Set(sequence),
            idempotency_key: Set(Uuid::new_v4().to_string()),
            old_tip: Set(None),
            new_tip: Set(commit.to_owned()),
            state: Set("pending".to_owned()),
            claim_until: Set(None),
            attempt_count: Set(0),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(db)
        .await
        .unwrap();
    }

    fn store<'a>(
        db: &'a sea_orm::DatabaseConnection,
        objects: &'a TraceObjectService,
    ) -> TraceProjectionStore<'a> {
        TraceProjectionStore::new(db, objects)
    }

    async fn bodies(
        db: &sea_orm::DatabaseConnection,
        stream_id: &str,
        version: i64,
    ) -> Vec<String> {
        trace_fragment::Entity::find()
            .filter(trace_fragment::Column::StreamId.eq(stream_id))
            .filter(trace_fragment::Column::IndexVersion.eq(version))
            .all(db)
            .await
            .unwrap()
            .into_iter()
            .map(|row| row.body)
            .collect()
    }

    async fn journal_state(
        db: &sea_orm::DatabaseConnection,
        stream_id: &str,
        sequence: i64,
    ) -> String {
        trace_ref_update::Entity::find()
            .filter(trace_ref_update::Column::StreamId.eq(stream_id))
            .filter(trace_ref_update::Column::RefSequence.eq(sequence))
            .one(db)
            .await
            .unwrap()
            .unwrap()
            .state
    }

    async fn sql(db: &sea_orm::DatabaseConnection, statement: &str) {
        db.execute_unprepared(statement).await.unwrap();
    }

    fn is_integrity(error: &MegaError) -> bool {
        matches!(error, MegaError::Traces(TracesError::ObjectIntegrity))
    }

    #[tokio::test]
    async fn traces_snapshot_failed_first_stream_does_not_starve_later_streams() {
        let good = publish(b"healthy", None).await;
        let db = &good.db;
        let missing = "abababababababababababababababababababab";
        let bad = insert_named_stream(db, missing, Uuid::nil()).await;
        assert!(bad < good.stream_id);
        insert_visible(db, &bad, missing).await;
        insert_journal(db, &bad, 1, missing).await;
        insert_journal(db, &bad, 2, &good.commit).await;
        // Reproduce a timed-out lease without sleeping for the claim period.
        db.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE trace_ref_update SET state='claimed',claim_until=now()-interval '1 second',
             attempt_count=1 WHERE stream_id=$1 AND ref_sequence=1",
            [bad.clone().into()],
        ))
        .await
        .unwrap();
        let error = store(db, &good.objects)
            .index_available()
            .await
            .unwrap_err();
        assert!(is_integrity(&error));
        assert_eq!(journal_state(db, &bad, 1).await, "claimed");
        assert_eq!(journal_state(db, &bad, 2).await, "pending");
        assert_eq!(journal_state(db, &good.stream_id, 1).await, "indexed");
    }

    #[tokio::test]
    async fn trace_typed_transcript_membership() {
        let transcript = b"hello-transcript";
        let published = publish(transcript, None).await;
        let projection = store(&published.db, &published.objects);
        assert_eq!(projection.index_available().await.unwrap(), 1);
        assert_eq!(
            journal_state(&published.db, &published.stream_id, 1).await,
            "indexed"
        );
        let live = bodies(&published.db, &published.stream_id, 1).await;
        assert!(live.iter().any(|body| body.contains("hello-transcript")));

        let snapshot = projection
            .rebuild_snapshot(&published.stream_id)
            .await
            .unwrap();
        projection
            .rebuild_indexed(snapshot, 2, |_| {})
            .await
            .unwrap();
        assert_eq!(bodies(&published.db, &published.stream_id, 2).await, live);

        sql(
            &published.db,
            &format!(
                "UPDATE trace_object SET visible = false WHERE stream_id = '{}' AND oid = '{}'",
                published.stream_id, published.transcript_oid
            ),
        )
        .await;
        sql(
            &published.db,
            &format!(
                "DELETE FROM trace_fragment_membership WHERE stream_id = '{}'",
                published.stream_id
            ),
        )
        .await;
        sql(
            &published.db,
            &format!(
                "DELETE FROM trace_fragment WHERE stream_id = '{}'",
                published.stream_id
            ),
        )
        .await;
        sql(
            &published.db,
            &format!(
                "UPDATE trace_ref_update SET state = 'pending', claim_until = NULL WHERE stream_id = '{}' AND ref_sequence = 1",
                published.stream_id
            ),
        )
        .await;
        assert_eq!(projection.index_available().await.unwrap(), 1);
        assert_eq!(
            journal_state(&published.db, &published.stream_id, 1).await,
            "indexed"
        );
        assert!(
            bodies(&published.db, &published.stream_id, 1)
                .await
                .iter()
                .all(|body| !body.contains("hello-transcript"))
        );
        assert_eq!(
            published
                .objects
                .get_raw(&published.stream_id, "sha1", &published.transcript_oid)
                .await
                .unwrap()
                .as_deref(),
            Some(transcript.as_slice())
        );

        let planted = publish(b"TRB12-PLANTED-SECRET", Some("not-an-oid")).await;
        let planted_store = store(&planted.db, &planted.objects);
        assert_eq!(planted_store.index_available().await.unwrap(), 1);
        assert_eq!(
            journal_state(&planted.db, &planted.stream_id, 1).await,
            "indexed"
        );
        assert!(
            bodies(&planted.db, &planted.stream_id, 1)
                .await
                .iter()
                .all(|body| !body.contains("TRB12-PLANTED-SECRET"))
        );
        let direct = planted_store
            .read_transcript_part(&planted.db, &planted.stream_id, "sha1", "not-an-oid")
            .await
            .unwrap();
        assert!(direct.is_none());

        let missing = "abababababababababababababababababababab";
        insert_visible(&published.db, &published.stream_id, missing).await;
        insert_journal(&published.db, &published.stream_id, 2, missing).await;
        let failed = projection.index_available().await.unwrap_err();
        assert!(is_integrity(&failed));
        let head = published
            .db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT indexed_seq FROM trace_snapshot_head WHERE stream_id=$1",
                [published.stream_id.clone().into()],
            ))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(head.try_get::<i64>("", "indexed_seq").unwrap(), 1);
        let failed_state = journal_state(&published.db, &published.stream_id, 2).await;
        assert_ne!(failed_state, "indexed");
        assert_ne!(failed_state, "failed");
        assert_eq!(
            journal_state(&published.db, &published.stream_id, 1).await,
            "indexed"
        );

        let txn = published.db.begin().await.unwrap();
        let txn_stream = insert_stream(&published.db, &published.commit).await;
        let txn_manifest = published.manifest_oid.clone();
        trace_object::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            stream_id: Set(txn_stream.clone()),
            hash_kind: Set("sha1".to_owned()),
            oid: Set(published.manifest_oid.clone()),
            visible: Set(true),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(&txn)
        .await
        .unwrap();
        trace_object::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            stream_id: Set(txn_stream.clone()),
            hash_kind: Set("sha1".to_owned()),
            oid: Set(published.transcript_oid.clone()),
            visible: Set(true),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(&txn)
        .await
        .unwrap();
        // The manifest and part already live under the original stream key.
        // Copy them onto this stream's key so the reader can load the bytes
        // once this transaction's membership is visible.
        let manifest_bytes = published
            .objects
            .get_raw(&published.stream_id, "sha1", &published.manifest_oid)
            .await
            .unwrap()
            .unwrap();
        let part_bytes = published
            .objects
            .get_raw(&published.stream_id, "sha1", &published.transcript_oid)
            .await
            .unwrap()
            .unwrap();
        published
            .objects
            .put_raw(&txn_stream, "sha1", &txn_manifest, &manifest_bytes)
            .await
            .unwrap();
        published
            .objects
            .put_raw(&txn_stream, "sha1", &published.transcript_oid, &part_bytes)
            .await
            .unwrap();
        for (oid, expected) in [
            (&published.manifest_oid, &manifest_bytes),
            (&published.transcript_oid, &part_bytes),
        ] {
            let seen = projection
                .read_transcript_part(&txn, &txn_stream, "sha1", oid)
                .await
                .unwrap();
            assert_eq!(seen.as_ref(), Some(expected));
            let outside = projection
                .read_transcript_part(&published.db, &txn_stream, "sha1", oid)
                .await
                .unwrap();
            assert!(outside.is_none());
        }
        txn.rollback().await.unwrap();

        // Reset the first journal row and add one visible member with no
        // object behind it. Both writes must precede activation: the active
        // fence rejects unmarked DML.
        let row = trace_ref_update::Entity::find()
            .filter(trace_ref_update::Column::StreamId.eq(published.stream_id.clone()))
            .filter(trace_ref_update::Column::RefSequence.eq(1_i64))
            .one(&published.db)
            .await
            .unwrap()
            .unwrap();
        sql(
            &published.db,
            &format!(
                "UPDATE trace_ref_update SET state = 'pending', claim_until = NULL WHERE id = '{}'",
                row.id
            ),
        )
        .await;
        sql(
            &published.db,
            "UPDATE trace_storage_state SET state = 'active' WHERE singleton",
        )
        .await;

        // Active read is fail-closed for a visible member whose typed row or
        // bytes are missing. The journal row is not marked indexed.
        let active_error = projection.index_available().await.unwrap_err();
        assert!(matches!(
            active_error,
            MegaError::Traces(TracesError::StorageStateConflict)
        ));
        let active_state = journal_state(&published.db, &published.stream_id, 2).await;
        assert_ne!(active_state, "indexed");
        assert_ne!(active_state, "failed");
        assert_ne!(
            journal_state(&published.db, &published.stream_id, 1).await,
            "indexed"
        );

        let storage =
            std::fs::read_to_string("src/jupiter/storage/trace_projection_storage.rs").unwrap();
        let storage_prod = storage.split("#[cfg(test)]").next().unwrap();
        assert!(!storage_prod.contains(".get_raw("));
        assert!(storage_prod.contains("read_fetch_member"));
        let service =
            std::fs::read_to_string("src/jupiter/service/trace_projection_service.rs").unwrap();
        let service_prod = service.split("#[cfg(test)]").next().unwrap();
        assert!(!service_prod.contains("read_verified_raw("));
        assert!(service_prod.contains("read_fetch_member"));
        let command = std::fs::read_to_string("src/commands/traces.rs").unwrap();
        assert!(command.contains("TraceIndexWorker::production"));
        assert!(command.contains("rebuild_index_snapshot"));
        assert!(!command.contains(".get_raw("));
        assert!(!command.contains("read_verified_raw("));
    }
}
