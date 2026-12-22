//! Issues #16/#17: durable GC step log, mark-audit latch and locator compaction.
//!
//! `mst2_retention_node` and `mst2_retention_gc_op` stay byte-for-byte
//! unchanged: the qualified family fingerprints their catalog rows, so new
//! state lives in new tables without foreign keys into them.
//!
//! * `mst2_retention_gc_log` records every count/state transition of a GC
//!   operation once. Its unique `(operation_id, step, subject_id)` key is what
//!   makes a replayed removal unable to decrement a child twice.
//! * `mst2_retention_audit` keeps each mark-audit result, and
//!   `mst2_retention_reclaim_halt` is the durable latch a failed audit sets.
//!   While it exists no GC claim or removal commits, across restarts.
//! * `mst2_locator_compaction` is the spec 10 §4 compaction journal. MTP2
//!   locators may now carry a generation above one, bumped by compaction.

use sea_orm_migration::prelude::*;

#[derive(DeriveMigrationName)]
pub struct Migration;

const UP: &str = r#"
CREATE TABLE mst2_retention_gc_log (
  id bigserial PRIMARY KEY,
  operation_id text NOT NULL CHECK (octet_length(operation_id) BETWEEN 1 AND 255),
  step text NOT NULL CHECK (step IN ('mark','edge_remove','ref_decrement','node_remove','rebuild')),
  node_id text NOT NULL CHECK (octet_length(node_id) BETWEEN 1 AND 255),
  subject_id text NOT NULL DEFAULT '',
  delta bigint NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (operation_id, step, subject_id)
);
CREATE INDEX idx_mst2_retention_gc_log_node ON mst2_retention_gc_log(node_id, step);
CREATE FUNCTION mst2_retention_gc_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'MST/2 retention GC log is append-only';
END $$;
CREATE TRIGGER mst2_retention_gc_log_append_only BEFORE UPDATE OR DELETE ON mst2_retention_gc_log
  FOR EACH ROW EXECUTE FUNCTION mst2_retention_gc_log_append_only();

CREATE TABLE mst2_retention_audit (
  run_id bigserial PRIMARY KEY,
  started_at timestamptz NOT NULL,
  finished_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  outcome text NOT NULL CHECK (outcome IN ('CLEAN','MISMATCH')),
  live_nodes bigint NOT NULL CHECK (live_nodes >= 0),
  reachable_nodes bigint NOT NULL CHECK (reachable_nodes >= 0),
  mismatch_count bigint NOT NULL CHECK (mismatch_count >= 0),
  report jsonb NOT NULL,
  CHECK ((outcome = 'CLEAN') = (mismatch_count = 0))
);
CREATE TABLE mst2_retention_reclaim_halt (
  singleton smallint PRIMARY KEY CHECK (singleton = 1),
  audit_run_id bigint NOT NULL REFERENCES mst2_retention_audit(run_id),
  reason text NOT NULL,
  halted_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE mst2_locator_compaction (
  compaction_id uuid PRIMARY KEY,
  storage_domain text NOT NULL CHECK (storage_domain = 'mtp2'),
  identity bytea NOT NULL CHECK (octet_length(identity) = 32),
  length bigint NOT NULL CHECK (length > 0),
  old_kind text NOT NULL CHECK (old_kind IN ('METADATA_PAGE','SEGMENT')),
  old_key text NOT NULL,
  old_offset bigint CHECK (old_offset >= 0),
  old_generation bigint NOT NULL CHECK (old_generation > 0),
  new_kind text NOT NULL CHECK (new_kind IN ('METADATA_PAGE','SEGMENT')),
  new_key text NOT NULL,
  new_offset bigint CHECK (new_offset >= 0),
  state text NOT NULL CHECK (state IN ('WRITTEN','VERIFIED','BUMPED','DRAINED','DELETED','ABORTED')),
  bumped_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  CHECK (new_key <> old_key),
  CHECK ((state IN ('BUMPED','DRAINED','DELETED')) = (bumped_at IS NOT NULL)),
  CHECK ((old_kind = 'SEGMENT') = (old_offset IS NOT NULL)),
  CHECK ((new_kind = 'SEGMENT') = (new_offset IS NOT NULL))
);
CREATE UNIQUE INDEX idx_mst2_locator_compaction_open ON mst2_locator_compaction(storage_domain, identity)
  WHERE state IN ('WRITTEN','VERIFIED','BUMPED','DRAINED');
CREATE INDEX idx_mst2_locator_compaction_old_key ON mst2_locator_compaction(old_key)
  WHERE state IN ('WRITTEN','VERIFIED','BUMPED','DRAINED');
CREATE INDEX idx_mst2_locator_compaction_new_key ON mst2_locator_compaction(new_key)
  WHERE state IN ('WRITTEN','VERIFIED');

DO $$
DECLARE placement text;
BEGIN
  SELECT conname INTO placement FROM pg_catalog.pg_constraint
    WHERE conrelid = 'mst2_storage_locator'::regclass AND contype = 'c'
      AND pg_catalog.pg_get_constraintdef(oid) LIKE '%raw_source%'
      AND pg_catalog.pg_get_constraintdef(oid) LIKE '%generation = 1%';
  IF placement IS NULL THEN
    RAISE EXCEPTION 'mst2_storage_locator placement check is missing';
  END IF;
  EXECUTE pg_catalog.format('ALTER TABLE mst2_storage_locator DROP CONSTRAINT %I', placement);
END $$;
ALTER TABLE mst2_storage_locator ADD CONSTRAINT mst2_storage_locator_placement CHECK (
  (storage_domain = 'git' AND kind = 'RAW_OBJECT' AND raw_source IS NOT NULL
     AND raw_source = identity AND byte_offset IS NULL)
  OR (storage_domain = 'mtp2' AND raw_source IS NULL AND length <= 16384 AND backend_id = 'postgres'
     AND ((kind = 'METADATA_PAGE' AND byte_offset IS NULL)
       OR (kind = 'SEGMENT' AND byte_offset IS NOT NULL AND byte_offset <= 1048576)))
);
"#;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        manager.get_connection().execute_unprepared(UP).await?;
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        // Forward-only: GC evidence, the audit latch and compaction journals
        // protect data that a rollback would make unrecoverable.
        Err(DbErr::Custom(
            "retention GC log and locator compaction migration is irreversible".to_owned(),
        ))
    }

    fn use_transaction(&self) -> Option<bool> {
        Some(true)
    }
}
