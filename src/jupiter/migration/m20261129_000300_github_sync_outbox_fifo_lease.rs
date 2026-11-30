//! Forward-only additive migration appending the FIFO index `(binding_id, row_id)`
//! and nullable consumer lease columns (`lease_owner`, `lease_expires_at`) to
//! `github_sync_outbox` (`plan-20260920` / `OX-179`).

use sea_orm::{DbBackend, Statement};
use sea_orm_migration::prelude::*;

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        let conn = manager.get_connection();

        conn.execute_unprepared(
            "ALTER TABLE github_sync_outbox
                ADD COLUMN IF NOT EXISTS lease_owner TEXT NULL,
                ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ NULL",
        )
        .await?;

        conn.execute_unprepared(
            "CREATE INDEX IF NOT EXISTS idx_github_sync_outbox_binding_fifo
                ON github_sync_outbox (binding_id, row_id)",
        )
        .await?;

        // Fail closed if a non-index catalog object occupies the FIFO index name
        // (PostgreSQL `CREATE INDEX IF NOT EXISTS` otherwise skips with a NOTICE).
        let is_valid_index = conn
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT EXISTS (
                    SELECT 1
                    FROM pg_class idx
                    JOIN pg_namespace ns ON ns.oid = idx.relnamespace
                    JOIN pg_index i ON i.indexrelid = idx.oid
                    JOIN pg_class tbl ON tbl.oid = i.indrelid
                    WHERE ns.nspname = current_schema()
                      AND idx.relname = 'idx_github_sync_outbox_binding_fifo'
                      AND idx.relkind = 'i'
                      AND tbl.relname = 'github_sync_outbox'
                ) AS ok",
            ))
            .await?
            .and_then(|row| row.try_get::<bool>("", "ok").ok())
            .unwrap_or(false);

        if !is_valid_index {
            return Err(DbErr::Custom(
                "catalog collision: idx_github_sync_outbox_binding_fifo is not a valid index on github_sync_outbox".to_string(),
            ));
        }

        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        // Forward-only migration: never drop outbox lease columns or existing rows.
        Ok(())
    }
}
