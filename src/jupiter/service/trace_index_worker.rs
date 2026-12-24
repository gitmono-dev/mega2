//! Background indexer for the durable trace ref journal.
//!
//! The worker reads only `trace_ref_update`. It does not watch the Git
//! transport, and it does not move `trace_stream.tip_oid`.

use std::time::Duration;

use sea_orm::DatabaseConnection;
use tokio_util::sync::CancellationToken;

use crate::{
    common::errors::MegaError,
    jupiter::{
        service::trace_object_service::TraceObjectService,
        storage::{
            object_storage::MegaObjectStorageWrapper,
            trace_projection_storage::{
                TraceIndexRebuildResult, TraceIndexRebuildSnapshot, TraceProjectionStore,
            },
            trace_snapshot_storage::replay,
            trace_storage_state_storage::TypedWriteMode,
            trace_typed_storage::{ReservationReconcile, reconcile_expired_reservations},
        },
    },
};

/// How often a running service looks for a new journal row.
pub const INDEX_INTERVAL: Duration = Duration::from_millis(200);
/// Expired-reservation reconcile runs less often than the index cycle.
pub const RECONCILE_INTERVAL: Duration = Duration::from_secs(60);

/// Process-wide indexer started with the service.
#[derive(Clone)]
pub struct TraceIndexWorker {
    db: DatabaseConnection,
    objects: TraceObjectService,
    write_mode: TypedWriteMode,
}

impl TraceIndexWorker {
    /// Test constructor. Service startup and `traces rebuild-index` use [`Self::production`].
    pub fn new(db: DatabaseConnection, objects: TraceObjectService) -> Self {
        Self {
            db,
            objects,
            write_mode: TypedWriteMode::LegacyOnly,
        }
    }

    /// One DB-aware reader plus the production typed-write mode.
    pub fn production(
        db: DatabaseConnection,
        store: MegaObjectStorageWrapper,
        write_mode: TypedWriteMode,
    ) -> Self {
        let objects = TraceObjectService::with_db(db.clone(), store);
        Self {
            db,
            objects,
            write_mode,
        }
    }

    pub(crate) fn write_mode(&self) -> TypedWriteMode {
        self.write_mode
    }

    pub(crate) fn objects(&self) -> &TraceObjectService {
        &self.objects
    }

    pub fn spawn_background(self, shutdown: CancellationToken) {
        tokio::spawn(async move {
            let mut tick = tokio::time::interval(INDEX_INTERVAL);
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
            let mut last_reconcile = None;
            loop {
                tokio::select! {
                    _ = shutdown.cancelled() => break,
                    _ = tick.tick() => {
                        if shutdown.is_cancelled() {
                            break;
                        }
                        let result = tokio::select! {
                            _ = shutdown.cancelled() => break,
                            result = self.index_once() => result,
                        };
                        if let Err(error) = result {
                            tracing::error!(error = %error, "trace index worker cycle failed");
                        }
                        if let Err(error) = self.maybe_reconcile(&mut last_reconcile).await {
                            tracing::error!(error = %error, "trace reservation reconcile failed");
                        }
                    }
                }
            }
        });
    }

    /// Reconcile expired reservations from the existing index worker. A
    /// missing singleton or a cycle with no expired row returns before any
    /// lock. An error is logged and never stops indexing.
    pub async fn reconcile_once(&self) -> Result<Option<ReservationReconcile>, MegaError> {
        reconcile_for_worker(&self.db).await
    }

    /// Run the reconcile only when the interval has elapsed.
    pub async fn maybe_reconcile(
        &self,
        last: &mut Option<std::time::Instant>,
    ) -> Result<Option<ReservationReconcile>, MegaError> {
        if last.is_some_and(|at| at.elapsed() < RECONCILE_INTERVAL) {
            return Ok(None);
        }
        let result = self.reconcile_once().await;
        *last = Some(std::time::Instant::now());
        result
    }

    pub async fn index_once(&self) -> Result<usize, MegaError> {
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        let state = self
            .db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT state AS v FROM trace_storage_state".to_owned(),
            ))
            .await?
            .ok_or_else(|| MegaError::Other("traces storage state row is missing".to_owned()))?
            .try_get::<String>("", "v")?;
        match state.as_str() {
            "importing" | "ready" => return Ok(0),
            "active" if self.write_mode == TypedWriteMode::LegacyOnly => {
                return Err(MegaError::Traces(
                    crate::common::errors::TracesError::StorageStateConflict,
                ));
            }
            _ => {}
        }
        for stream in replay::candidates(&self.db).await? {
            if let Err(error) = self.replay_snapshot_step(&stream, false).await {
                // A bad stream remains on its old generation. Continue serving
                // other streams, including new publications, on this cycle.
                tracing::error!(error = %error, "trace snapshot replay deferred");
            }
        }
        TraceProjectionStore::with_mode(&self.db, &self.objects, self.write_mode)
            .index_available()
            .await
    }

    /// Request a fresh projection with `start=true` on the first step.
    /// A true result means that a cursor was committed and the background
    /// worker will continue this stream, including after process restart.
    pub async fn replay_snapshot_step(
        &self,
        stream_id: &str,
        start: bool,
    ) -> Result<bool, MegaError> {
        let request = if start {
            replay::Request::Start
        } else {
            replay::Request::Background
        };
        self.advance_snapshot(stream_id, request).await
    }

    async fn advance_snapshot(
        &self,
        stream_id: &str,
        request: replay::Request,
    ) -> Result<bool, MegaError> {
        replay::step(&self.db, &self.objects, self.write_mode, stream_id, request)
            .await
            .map_err(MegaError::map_storage_state_conflict)
    }

    /// Explicit repair of a stream whose journal may already be fully indexed.
    /// Resume by default. Only an operator may discard a failed shadow build.
    #[cfg(test)]
    pub async fn repair_snapshots(&self, stream_id: &str, restart: bool) -> Result<(), MegaError> {
        let mut request = if restart {
            replay::Request::Restart
        } else {
            replay::Request::Start
        };
        while self.advance_snapshot(stream_id, request).await? {
            request = replay::Request::Continue;
        }
        Ok(())
    }

    /// Rebuild fragment rows for one stream at `index_version` from raw objects.
    ///
    /// Already indexed journal rows are reread in `ref_sequence` order. A failure
    /// stops the replay, so a later sequence is not indexed ahead of an earlier
    /// one. Raw objects are not written.
    pub async fn rebuild_index_version(
        &self,
        stream_id: &str,
        index_version: i64,
    ) -> Result<TraceIndexRebuildResult, MegaError> {
        let snapshot = self.rebuild_snapshot(stream_id).await?;
        self.rebuild_index_snapshot(snapshot, index_version, |_| {})
            .await
    }

    pub async fn rebuild_snapshot(
        &self,
        stream_id: &str,
    ) -> Result<TraceIndexRebuildSnapshot, MegaError> {
        TraceProjectionStore::new(&self.db, &self.objects)
            .rebuild_snapshot(stream_id)
            .await
    }

    pub async fn rebuild_index_snapshot<F>(
        &self,
        snapshot: TraceIndexRebuildSnapshot,
        index_version: i64,
        progress: F,
    ) -> Result<TraceIndexRebuildResult, MegaError>
    where
        F: FnMut(i64),
    {
        TraceProjectionStore::new(&self.db, &self.objects)
            .rebuild_indexed(snapshot, index_version, progress)
            .await
    }
}

/// Reconcile for the worker without taking a lock on an empty or clean cycle.
pub(crate) async fn reconcile_for_worker(
    db: &DatabaseConnection,
) -> Result<Option<ReservationReconcile>, MegaError> {
    use sea_orm::{ConnectionTrait, DbBackend, Statement};
    let singleton = db
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT reserved_bytes FROM trace_typed_admission WHERE singleton".to_owned(),
        ))
        .await?;
    if singleton.is_none() {
        return Ok(None);
    }
    let expired = db
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT 1 AS v FROM trace_typed_reservation
             WHERE expires_at <= clock_timestamp() LIMIT 1"
                .to_owned(),
        ))
        .await?;
    if expired.is_none() {
        return Ok(None);
    }
    reconcile_expired_reservations(db).await.map(Some)
}

/// Move one failed journal row back to pending so the next cycle replays it.
pub(crate) async fn recover_failed_index(
    db: &DatabaseConnection,
    stream_id: &str,
    ref_sequence: i64,
) -> Result<bool, MegaError> {
    use sea_orm::{ConnectionTrait, DbBackend, Statement};
    let updated = db
        .execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE trace_ref_update SET state = 'pending', claim_until = NULL
             WHERE stream_id = $1 AND ref_sequence = $2 AND state = 'failed'",
            [
                sea_orm::Value::from(stream_id.to_owned()),
                sea_orm::Value::from(ref_sequence),
            ],
        ))
        .await?;
    Ok(updated.rows_affected() == 1)
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;

    use chrono::Utc;
    use git_internal::hash::HashKind;
    use sea_orm::{ActiveModelTrait, ColumnTrait, EntityTrait, QueryFilter, Set};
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

    /// A stream whose single supported checkpoint journal row is already indexed.
    struct IndexedStream {
        _directory: tempfile::TempDir,
        _store_dir: tempfile::TempDir,
        db: sea_orm::DatabaseConnection,
        objects: TraceObjectService,
        fixture: Fixture,
        root: String,
        stream_id: String,
        commit: String,
    }

    #[tokio::test]
    async fn trace_typed_worker_reconcile() {
        use sea_orm::ConnectionTrait;

        let directory = tempfile::tempdir().unwrap();
        let db = test_db_connection(directory.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        let worker = TraceIndexWorker::new(db.clone(), TraceObjectService::new(store));
        assert!(worker.reconcile_once().await.unwrap().is_none());

        db.execute_unprepared(
            "INSERT INTO trace_typed_admission (singleton, reserved_bytes) VALUES (true, 10)",
        )
        .await
        .expect("singleton");
        assert!(worker.reconcile_once().await.unwrap().is_none());
        db.execute_unprepared(
            "INSERT INTO trace_typed_reservation (
                stream_id, idempotency_key, oid, expires_at, reservation_id, counted_bytes
             ) VALUES ('s', 'k', 'o', clock_timestamp() - interval '1 second', 'r', 10)",
        )
        .await
        .expect("expired reservation");
        let report = worker.reconcile_once().await.unwrap().expect("reconciled");
        assert_eq!(report.deleted_rows, 1);
        assert_eq!(report.reserved_total, 0);
        assert!(worker.reconcile_once().await.unwrap().is_none());
        // The interval prevents another reconcile, and a reconcile error does
        // not stop indexing.
        let mut last = Some(std::time::Instant::now());
        assert!(worker.maybe_reconcile(&mut last).await.unwrap().is_none());
        db.execute_unprepared("DELETE FROM trace_typed_admission")
            .await
            .expect("remove singleton");
        assert!(worker.index_once().await.is_ok());
        assert!(worker.reconcile_once().await.unwrap().is_none());
        // A publish command never calls the reconcile.
        let publish = std::fs::read_to_string(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
                .join("src/jupiter/service/trace_publish_service.rs"),
        )
        .expect("publish source");
        let publish_prod = publish.split("#[cfg(test)]").next().unwrap();
        assert!(!publish_prod.contains("reconcile_expired_reservations"));
    }

    #[tokio::test]
    async fn trace_typed_failed_recovery() {
        use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};

        let directory = tempfile::tempdir().unwrap();
        let db = test_db_connection(directory.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let principal = uuid::Uuid::new_v4().to_string();
        let target = uuid::Uuid::new_v4().to_string();
        let stream = uuid::Uuid::new_v4().to_string();
        db.execute_unprepared(&format!(
            "INSERT INTO trace_principal (id) VALUES ('{principal}')"
        ))
        .await
        .expect("principal");
        db.execute_unprepared(&format!(
            "INSERT INTO trace_target (id, target_kind, project_path, active)
             VALUES ('{target}', 'native', '/t/{target}', true)"
        ))
        .await
        .expect("target");
        db.execute_unprepared(&format!(
            "INSERT INTO trace_stream (id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, tip_oid)
             VALUES ('{stream}', '{principal}', '{target}', 's', '{}', 'sha1', NULL)",
            uuid::Uuid::new_v4()
        ))
        .await
        .expect("stream");
        db.execute_unprepared(&format!(
            "INSERT INTO trace_ref_update (id, stream_id, ref_sequence, idempotency_key, new_tip, state, attempt_count)
             VALUES ('{}', '{stream}', 1, '{}', '{}', 'failed', 1)",
            uuid::Uuid::new_v4(),
            uuid::Uuid::new_v4(),
            "a".repeat(40)
        ))
        .await
        .expect("failed journal");
        assert!(recover_failed_index(&db, &stream, 1).await.unwrap());
        assert!(!recover_failed_index(&db, &stream, 1).await.unwrap());
        let state: String = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT state AS v FROM trace_ref_update".to_owned(),
            ))
            .await
            .expect("state")
            .expect("state row")
            .try_get("", "v")
            .expect("state");
        assert_eq!(state, "pending");
    }

    async fn indexed_stream() -> IndexedStream {
        let directory = tempfile::tempdir().unwrap();
        let db = test_db_connection(directory.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let (store_dir, store) = local_store().await;
        let objects = TraceObjectService::new(store);
        let mut fixture = Fixture::new(HashKind::Sha1);
        let metadata = br#"{"schema_version":2,"checkpoint_id":"abcd","agent_kind":"claude_code","created_at":1700000000}"#;
        let events = b"{}\n";
        let transcript = b"hello-transcript";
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
                "transcript": {"path": "transcript/t.jsonl", "oid": transcript_oid, "byte_len": transcript.len(), "redaction": "redacted"},
                "redaction_report": {"path": "redaction_report.json", "oid": report_oid, "byte_len": report.len()},
                "content_hash": {"path": "content_hash.txt", "oid": hash_oid, "byte_len": hash_file.len()}
            }
        });
        let manifest_oid = fixture.object("blob", &serde_json::to_vec(&manifest).unwrap());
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
        let now = Utc::now().fixed_offset();
        let principal = trace_principal::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            created_at: Set(now),
        }
        .insert(&db)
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
        .insert(&db)
        .await
        .unwrap();
        let stream_id = trace_stream::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal.id),
            target_id: Set(target_id),
            source_repo_id: Set("rebuild-source".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set("sha1".to_owned()),
            tip_oid: Set(Some(commit.clone())),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap()
        .id;
        for (oid, _kind, bytes) in &fixture.objects {
            objects
                .put_raw(&stream_id, "sha1", oid, bytes)
                .await
                .unwrap();
            trace_object::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                stream_id: Set(stream_id.clone()),
                hash_kind: Set("sha1".to_owned()),
                oid: Set(oid.clone()),
                visible: Set(true),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(&db)
            .await
            .unwrap();
        }
        trace_ref_update::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            stream_id: Set(stream_id.clone()),
            ref_sequence: Set(1),
            idempotency_key: Set(Uuid::new_v4().to_string()),
            old_tip: Set(None),
            new_tip: Set(commit.clone()),
            state: Set("pending".to_owned()),
            claim_until: Set(None),
            attempt_count: Set(0),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap();
        let worker = TraceIndexWorker::new(db.clone(), objects.clone());
        assert_eq!(worker.index_once().await.unwrap(), 1);
        IndexedStream {
            _directory: directory,
            _store_dir: store_dir,
            db,
            objects,
            fixture,
            root,
            stream_id,
            commit,
        }
    }

    #[tokio::test]
    async fn traces_snapshot_rebuild_bootstraps_an_existing_journal() {
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        let fixture = indexed_stream().await;
        let id = &fixture.stream_id;
        let db = &fixture.db;
        // Recreate the state immediately after upgrading an already-indexed
        // archive. No snapshots, head or session mapping exist yet.
        for table in [
            "trace_snapshot_part",
            "trace_snapshot",
            "trace_snapshot_head",
            "trace_snapshot_session",
        ] {
            db.execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!("DELETE FROM {table} WHERE stream_id=$1"),
                [id.clone().into()],
            ))
            .await
            .unwrap();
        }
        let worker = TraceIndexWorker::new(db.clone(), fixture.objects.clone());
        assert_eq!(replay::candidates(db).await.unwrap(), vec![id.clone()]);
        // One transaction projects the prefix, the next verifies and publishes it.
        for _ in 0..2 {
            assert_eq!(worker.index_once().await.unwrap(), 0);
        }
        assert!(replay::candidates(db).await.unwrap().is_empty());
        let row = db.query_one_raw(Statement::from_sql_and_values(DbBackend::Postgres,
            "SELECT count(*) AS n FROM trace_snapshot_head h JOIN trace_snapshot s USING(stream_id,generation)
             WHERE h.stream_id=$1 AND indexed_seq=1 AND generation=2 AND first_seq=1",
            [id.clone().into()])).await.unwrap().unwrap();
        assert_eq!(row.try_get::<i64>("", "n").unwrap(), 1);
    }

    #[tokio::test]
    async fn traces_snapshot_rebuild_rejects_invisible_root_without_switching() {
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        let fixture = indexed_stream().await;
        let db = &fixture.db;
        let id = &fixture.stream_id;
        let worker = TraceIndexWorker::new(db.clone(), fixture.objects.clone());
        for action in [
            "UPDATE trace_object SET visible=false",
            "DELETE FROM trace_object",
        ] {
            let changed = db
                .execute_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    format!("{action} WHERE stream_id=$1 AND oid=$2"),
                    [id.clone().into(), fixture.root.clone().into()],
                ))
                .await
                .unwrap();
            assert_eq!(changed.rows_affected(), 1);
            assert!(matches!(
                worker.repair_snapshots(id, false).await,
                Err(MegaError::Traces(
                    crate::common::errors::TracesError::ObjectIntegrity
                ))
            ));
            let row = db.query_one_raw(Statement::from_sql_and_values(DbBackend::Postgres,
                "SELECT count(*) AS n FROM trace_snapshot_head h JOIN trace_snapshot s USING(stream_id,generation)
                 WHERE h.stream_id=$1 AND indexed_seq=1 AND generation=1 AND replay_generation IS NULL AND status='complete'",
                [id.clone().into()])).await.unwrap().unwrap();
            assert_eq!(row.try_get::<i64>("", "n").unwrap(), 1);
        }
    }

    #[tokio::test]
    async fn traces_snapshot_rebuild_resumes_and_rejects_drift() {
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        let fixture = indexed_stream().await;
        let db = &fixture.db;
        let id = &fixture.stream_id;
        let worker = TraceIndexWorker::new(db.clone(), fixture.objects.clone());
        assert!(worker.replay_snapshot_step(id, true).await.unwrap());
        let head = || async {
            let row = db.query_one_raw(Statement::from_sql_and_values(DbBackend::Postgres,
                "SELECT generation,indexed_seq,replay_seq FROM trace_snapshot_head WHERE stream_id=$1",
                [id.clone().into()])).await.unwrap().unwrap();
            (
                row.try_get::<i64>("", "generation").unwrap(),
                row.try_get::<i64>("", "indexed_seq").unwrap(),
                row.try_get::<i64>("", "replay_seq").unwrap(),
            )
        };
        assert_eq!(head().await, (1, 1, 1));
        // Hold the cutover lock so cancellation necessarily happens before
        // publication, then verify neither the live pointer nor cursor moved.
        use sea_orm::TransactionTrait;
        let held = db.begin().await.unwrap();
        held.query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT generation FROM trace_snapshot_head WHERE stream_id=$1 FOR UPDATE",
            [id.clone().into()],
        ))
        .await
        .unwrap()
        .unwrap();
        assert!(
            tokio::time::timeout(
                Duration::from_millis(100),
                worker.replay_snapshot_step(id, false)
            )
            .await
            .is_err()
        );
        held.rollback().await.unwrap();
        assert_eq!(head().await, (1, 1, 1));
        for state in ["importing", "ready"] {
            db.execute_unprepared(&format!(
                "UPDATE trace_storage_state SET state='{state}' WHERE singleton"
            ))
            .await
            .unwrap();
            assert!(!worker.replay_snapshot_step(id, false).await.unwrap());
            assert!(worker.repair_snapshots(id, true).await.is_err());
            assert_eq!(head().await, (1, 1, 1));
        }
        db.execute_unprepared("UPDATE trace_storage_state SET state='legacy' WHERE singleton")
            .await
            .unwrap();
        // Simulate a process stop after the sequence transaction committed.
        drop(worker);
        let resumed = TraceIndexWorker::new(db.clone(), fixture.objects.clone());
        resumed.index_once().await.unwrap();
        assert_eq!(head().await, (2, 1, 0));
        assert!(resumed.replay_snapshot_step(id, true).await.unwrap());
        let changed = db
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "UPDATE trace_snapshot SET code_oid='drift' WHERE generation=3 AND stream_id=$1",
                [id.clone().into()],
            ))
            .await
            .unwrap();
        assert_eq!(changed.rows_affected(), 1);
        assert!(resumed.replay_snapshot_step(id, false).await.is_err());
        assert_eq!(head().await, (2, 1, 1));
        // Ordinary retries must not hide the mismatch. An explicit restart
        // discards only generations 3 and 4 and revalidates from raw objects.
        assert!(resumed.repair_snapshots(id, false).await.is_err());
        assert_eq!(head().await, (2, 1, 1));
        resumed.repair_snapshots(id, true).await.unwrap();
        assert_eq!(head().await, (3, 1, 0));
        assert!(resumed.repair_snapshots(id, true).await.is_err());
        assert_eq!(head().await, (3, 1, 0));
        let parts = |generation: i64| async move {
            db.query_one_raw(Statement::from_sql_and_values(DbBackend::Postgres,
                "SELECT s.session_id,s.checkpoint_id,s.resource_id,s.content_digest,p.oid,p.byte_end
                 FROM trace_snapshot s JOIN trace_snapshot_part p USING (stream_id,generation,checkpoint_id)
                 WHERE s.stream_id=$1 AND s.generation=$2 AND s.code_oid IS NULL AND p.ordinal=0",
                [id.clone().into(),generation.into()])).await.unwrap().map(|row| (
                    row.try_get::<String>("","session_id").unwrap(),
                    row.try_get::<String>("","checkpoint_id").unwrap(),
                    row.try_get::<String>("","resource_id").unwrap(),
                    row.try_get::<String>("","content_digest").unwrap(),
                    row.try_get::<String>("","oid").unwrap(),
                    row.try_get::<i64>("","byte_end").unwrap(),
                ))
        };
        let original = parts(2).await.unwrap();
        assert_eq!(parts(3).await.unwrap(), original);
        assert!(parts(4).await.is_none());
        // A lost part does not change the indexed watermark. Explicit repair
        // must still rebuild it, even though the background scan is idle.
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "DELETE FROM trace_snapshot_part WHERE stream_id=$1 AND generation=3",
            [id.clone().into()],
        ))
        .await
        .unwrap();
        assert!(replay::candidates(db).await.unwrap().is_empty());
        assert!(parts(3).await.is_none());
        resumed.repair_snapshots(id, false).await.unwrap();
        assert_eq!(head().await, (4, 1, 0));
        assert_eq!(parts(4).await.unwrap(), original);
        assert_eq!(parts(2).await.unwrap(), original);
        // A changed digest and a missing row must each block cutover even
        // when the replay sequence has caught up with the published head.
        for (candidate, fault) in [
            (
                5_i64,
                "UPDATE trace_snapshot SET content_digest=repeat('0',64)
                     WHERE stream_id=$1 AND generation=$2 AND content_digest<>repeat('0',64)",
            ),
            (
                6_i64,
                "DELETE FROM trace_snapshot_part
                     WHERE stream_id=$1 AND generation=$2 AND ordinal=0",
            ),
        ] {
            assert!(resumed.replay_snapshot_step(id, true).await.unwrap());
            assert_eq!(parts(candidate).await.unwrap(), original);
            let changed = db
                .execute_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    fault,
                    [id.clone().into(), candidate.into()],
                ))
                .await
                .unwrap();
            assert_eq!(changed.rows_affected(), 1);
            assert!(resumed.replay_snapshot_step(id, false).await.is_err());
            assert_eq!(head().await, (candidate - 1, 1, 1));
            assert_eq!(parts(candidate - 1).await.unwrap(), original);
            resumed.repair_snapshots(id, true).await.unwrap();
            assert_eq!(head().await, (candidate, 1, 0));
            assert_eq!(parts(candidate).await.unwrap(), original);
        }
        for (oid, _, bytes) in &fixture.fixture.objects {
            assert_eq!(
                fixture
                    .objects
                    .get_raw(id, "sha1", oid)
                    .await
                    .unwrap()
                    .as_ref(),
                Some(bytes)
            );
        }
    }

    #[tokio::test]
    async fn fragment_index_version_rebuild_keeps_raw_bytes() {
        let IndexedStream {
            _directory,
            _store_dir,
            db,
            objects,
            fixture,
            root: _,
            stream_id,
            commit,
        } = indexed_stream().await;
        let worker = TraceIndexWorker::new(db.clone(), objects.clone());
        let mut before = BTreeMap::new();
        for (oid, _kind, bytes) in &fixture.objects {
            let stored = objects.get_raw(&stream_id, "sha1", oid).await.unwrap();
            assert_eq!(stored.as_deref(), Some(bytes.as_slice()));
            before.insert(oid.clone(), stored);
        }
        worker.rebuild_index_version(&stream_id, 2).await.unwrap();
        for (oid, bytes) in &before {
            let stored = objects.get_raw(&stream_id, "sha1", oid).await.unwrap();
            assert_eq!(&stored, bytes, "rebuild must not rewrite raw object {oid}");
        }
        let version_rows = |version: i64| {
            let db = db.clone();
            let stream_id = stream_id.clone();
            async move {
                trace_fragment::Entity::find()
                    .filter(trace_fragment::Column::StreamId.eq(stream_id))
                    .filter(trace_fragment::Column::IndexVersion.eq(version))
                    .all(&db)
                    .await
                    .unwrap()
                    .len()
            }
        };
        assert!(version_rows(1).await >= 1);
        assert_eq!(version_rows(1).await, version_rows(2).await);
        let tip = trace_stream::Entity::find_by_id(stream_id)
            .one(&db)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(tip.tip_oid.as_deref(), Some(commit.as_str()));
    }

    #[tokio::test]
    async fn gin_independent_watermark_does_not_mark_search_ready() {
        use crate::jupiter::{
            service::trace_search_index_service::{IndexState, TraceSearchIndexService},
            storage::trace_search_index_storage::CatalogFailure,
        };

        let IndexedStream {
            _directory,
            _store_dir,
            db,
            stream_id,
            ..
        } = indexed_stream().await;
        // The journal watermark has caught up and fragments exist.
        let pending = trace_ref_update::Entity::find()
            .filter(trace_ref_update::Column::StreamId.eq(stream_id.clone()))
            .all(&db)
            .await
            .unwrap();
        assert!(!pending.is_empty());
        assert!(pending.iter().all(|row| row.state == "indexed"));
        let fragments = trace_fragment::Entity::find()
            .filter(trace_fragment::Column::StreamId.eq(stream_id))
            .all(&db)
            .await
            .unwrap();
        assert!(!fragments.is_empty());
        // This cloned test database has no pg_trgm, so search stays unavailable.
        let service = TraceSearchIndexService::new(db);
        assert_eq!(
            service.ensure_once().await.unwrap(),
            IndexState::Unavailable(CatalogFailure::ExtensionMissing)
        );
        assert_ne!(service.state(), IndexState::Ready);
    }
}
