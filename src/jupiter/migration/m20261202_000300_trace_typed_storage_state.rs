//! TRB-11: persistent storage state, import cursor, and recovery record.
//! The singleton starts at `legacy`. This migration does not switch readers
//! or writers. Forward-only; `down` is a no-op.

use sea_orm_migration::prelude::*;

pub const MIGRATION_NAME: &str = "m20261202_000300_trace_typed_storage_state";

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        let conn = manager.get_connection();
        for table in [
            "trace_storage_state",
            "trace_typed_import_cursor",
            "trace_typed_recovery",
        ] {
            let conflict = conn
                .query_one_raw(sea_orm::Statement::from_sql_and_values(
                    sea_orm::DbBackend::Postgres,
                    "SELECT c.relkind::text AS relkind
                     FROM pg_class c
                     JOIN pg_namespace n ON n.oid = c.relnamespace
                     WHERE n.nspname = current_schema()
                       AND c.relname = $1
                       AND c.relkind NOT IN ('r', 'p')",
                    [table.into()],
                ))
                .await?;
            if let Some(row) = conflict {
                let kind: String = row.try_get("", "relkind")?;
                return Err(DbErr::Custom(format!(
                    "{table} catalog name conflict with non-table relkind '{kind}'"
                )));
            }
        }

        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS trace_storage_state (
                singleton boolean PRIMARY KEY,
                state text NOT NULL DEFAULT 'legacy',
                journal_watermark bytea NULL,
                journal_count bigint NULL,
                visible_watermark bytea NULL,
                visible_count bigint NULL,
                CONSTRAINT trace_storage_state_one CHECK (singleton),
                CONSTRAINT trace_storage_state_value CHECK (
                    state IN ('legacy', 'importing', 'ready', 'active')
                ),
                CONSTRAINT trace_storage_state_journal_watermark CHECK (
                    journal_watermark IS NULL OR octet_length(journal_watermark) = 32
                ),
                CONSTRAINT trace_storage_state_visible_watermark CHECK (
                    visible_watermark IS NULL OR octet_length(visible_watermark) = 32
                ),
                CONSTRAINT trace_storage_state_journal_count CHECK (
                    journal_count IS NULL OR journal_count >= 0
                ),
                CONSTRAINT trace_storage_state_visible_count CHECK (
                    visible_count IS NULL OR visible_count >= 0
                )
            )",
        )
        .await?;
        conn.execute_unprepared(
            "INSERT INTO trace_storage_state (singleton, state)
             VALUES (true, 'legacy')
             ON CONFLICT (singleton) DO NOTHING",
        )
        .await?;
        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS trace_typed_import_cursor (
                stream_id text COLLATE \"C\" NOT NULL,
                hash_kind text COLLATE \"C\" NOT NULL,
                oid text COLLATE \"C\" NOT NULL,
                CONSTRAINT trace_typed_import_cursor_position
                    PRIMARY KEY (stream_id, hash_kind, oid)
            )",
        )
        .await?;
        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS trace_typed_recovery (
                maintenance_id text PRIMARY KEY,
                db_backup_digest bytea NOT NULL,
                object_backup_digest bytea NOT NULL,
                recovery_result text NOT NULL,
                journal_watermark bytea NOT NULL,
                journal_count bigint NOT NULL,
                visible_watermark bytea NOT NULL,
                visible_count bigint NOT NULL,
                created_at timestamptz NOT NULL DEFAULT now(),
                CONSTRAINT trace_typed_recovery_result CHECK (
                    recovery_result IN ('success', 'failed')
                ),
                CONSTRAINT trace_typed_recovery_journal_watermark CHECK (
                    octet_length(journal_watermark) = 32
                ),
                CONSTRAINT trace_typed_recovery_visible_watermark CHECK (
                    octet_length(visible_watermark) = 32
                ),
                CONSTRAINT trace_typed_recovery_journal_count CHECK (journal_count >= 0),
                CONSTRAINT trace_typed_recovery_visible_count CHECK (visible_count >= 0),
                CONSTRAINT trace_typed_recovery_maintenance_present CHECK (
                    length(maintenance_id) > 0
                )
            )",
        )
        .await?;
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        Ok(())
    }
}
