//! Forward-only additive migration extending `github_sync_cursor` with
//! nullable pre-send intent/config-identity columns and adding the durable
//! `github_sync_intent` table (`plan-20260920` / `OX-153`, `github-sync.md`
//! Q4/Q5).

use sea_orm_migration::prelude::*;

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        let conn = manager.get_connection();

        // Fail closed if a non-table catalog object occupies `github_sync_intent`
        // BEFORE mutating `github_sync_cursor`, so retries leave no partial schema.
        let conflict = conn
            .query_one_raw(sea_orm::Statement::from_string(
                sea_orm::DbBackend::Postgres,
                "SELECT c.relkind::text AS relkind
                 FROM pg_class c
                 JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = current_schema()
                   AND c.relname = 'github_sync_intent'
                   AND c.relkind NOT IN ('r', 'p')"
                    .to_owned(),
            ))
            .await?;
        if let Some(row) = conflict {
            let kind: String = row.try_get("", "relkind")?;
            return Err(DbErr::Custom(format!(
                "github_sync_intent catalog name conflict with non-table relkind '{kind}'"
            )));
        }

        conn.execute_unprepared(
            "ALTER TABLE github_sync_cursor
                ADD COLUMN IF NOT EXISTS config_identity TEXT NULL,
                ADD COLUMN IF NOT EXISTS in_flight_new_oid TEXT NULL,
                ADD COLUMN IF NOT EXISTS in_flight_remote_old TEXT NULL,
                ADD COLUMN IF NOT EXISTS in_flight_outbox_row_id BIGINT NULL",
        )
        .await?;

        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS github_sync_intent (
                intent_id BIGSERIAL PRIMARY KEY,
                outbox_row_id BIGINT NULL,
                binding_id TEXT NOT NULL,
                remote TEXT NOT NULL,
                local_oid TEXT NOT NULL,
                remote_old TEXT NOT NULL,
                config_identity TEXT NULL,
                status TEXT NOT NULL DEFAULT 'in_flight',
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                completed_at TIMESTAMPTZ NULL,
                CONSTRAINT uq_github_sync_intent_key
                    UNIQUE (binding_id, remote, local_oid, remote_old)
            )",
        )
        .await?;

        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        // Forward-only migration: never drop intent columns or durable Q5 records.
        Ok(())
    }
}
