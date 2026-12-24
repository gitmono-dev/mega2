//! Rebuildable, per-stream snapshot generations. Never change archived Git bytes.
use sea_orm_migration::prelude::*;

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        let db = manager.get_connection();
        db.execute_unprepared(
            "ALTER TABLE trace_fragment_membership ADD COLUMN byte_start bigint CHECK (byte_start >= 0);
            CREATE TABLE trace_snapshot_head (
                stream_id text PRIMARY KEY REFERENCES trace_stream (id),
                generation bigint NOT NULL CHECK (generation > 0),
                indexed_seq bigint NOT NULL DEFAULT 0 CHECK (indexed_seq >= 0),
                replay_generation bigint,
                replay_seq bigint NOT NULL DEFAULT 0 CHECK (replay_seq >= 0),
                CHECK (replay_generation IS NULL OR replay_generation > generation)
            );
            CREATE TABLE trace_snapshot_session (
                stream_id text NOT NULL REFERENCES trace_stream (id),
                session_key text NOT NULL CHECK (length(session_key) > 0),
                session_id text NOT NULL,
                PRIMARY KEY (stream_id, session_key),
                UNIQUE (stream_id, session_id)
            );
            CREATE TABLE trace_snapshot (
                stream_id text NOT NULL,
                generation bigint NOT NULL CHECK (generation > 0),
                checkpoint_id text NOT NULL,
                first_seq bigint NOT NULL CHECK (first_seq > 0),
                session_id text NOT NULL,
                agent_kind text NOT NULL,
                capture_time bigint,
                code_oid text,
                redacted boolean NOT NULL,
                resource_id text,
                content_digest text,
                byte_len bigint CHECK (byte_len >= 0),
                status text NOT NULL,
                capture_partial boolean NOT NULL DEFAULT false,
                PRIMARY KEY (stream_id, generation, checkpoint_id),
                FOREIGN KEY (stream_id, session_id) REFERENCES trace_snapshot_session (stream_id, session_id),
                FOREIGN KEY (stream_id, checkpoint_id) REFERENCES trace_checkpoint (stream_id, id),
                FOREIGN KEY (checkpoint_id, resource_id) REFERENCES trace_resource (checkpoint_id, id),
                FOREIGN KEY (stream_id, first_seq) REFERENCES trace_ref_update (stream_id, ref_sequence),
                CHECK (status <> 'complete' OR (redacted AND resource_id IS NOT NULL
                    AND byte_len IS NOT NULL AND content_digest IS NOT NULL
                    AND content_digest ~ '^[a-f0-9]{64}$'))
            );
            CREATE INDEX trace_snapshot_members ON trace_snapshot
                (stream_id, generation, session_id, first_seq, checkpoint_id);
            CREATE TABLE trace_snapshot_part (
                stream_id text NOT NULL,
                generation bigint NOT NULL,
                checkpoint_id text NOT NULL,
                ordinal integer NOT NULL CHECK (ordinal BETWEEN 0 AND 998),
                oid text NOT NULL CHECK (oid ~ '^([a-f0-9]{40}|[a-f0-9]{64})$'),
                byte_start bigint NOT NULL CHECK (byte_start >= 0),
                byte_end bigint NOT NULL CHECK (byte_end >= byte_start),
                PRIMARY KEY (stream_id, generation, checkpoint_id, ordinal),
                FOREIGN KEY (stream_id, generation, checkpoint_id)
                    REFERENCES trace_snapshot (stream_id, generation, checkpoint_id)
            );
            CREATE INDEX trace_snapshot_ranges ON trace_snapshot_part
                (stream_id, generation, checkpoint_id, byte_end);",
        ).await?;
        for table in [
            "trace_snapshot_head",
            "trace_snapshot_session",
            "trace_snapshot",
            "trace_snapshot_part",
        ] {
            db.execute_unprepared(&format!(
                "CREATE TRIGGER trace_typed_activation_fence_{table}
                 BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table}
                 FOR EACH STATEMENT EXECUTE FUNCTION trace_typed_activation_fence()"
            ))
            .await?;
        }
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        // Forward only. Old servers ignore the new projections.
        Ok(())
    }
}
