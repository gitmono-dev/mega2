//! Forward-only migration creating the per-binding GitHub outbound sync cursor
//! base table `github_sync_cursor` (`plan-20260920` / `OX-70`,
//! `github-sync.md` Q2–Q5).

use sea_orm_migration::prelude::*;

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        let conn = manager.get_connection();
        // Fail closed if a non-table catalog object occupies `github_sync_cursor`.
        let conflict = conn
            .query_one_raw(sea_orm::Statement::from_string(
                sea_orm::DbBackend::Postgres,
                "SELECT c.relkind::text AS relkind
                 FROM pg_class c
                 JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = current_schema()
                   AND c.relname = 'github_sync_cursor'
                   AND c.relkind NOT IN ('r', 'p')"
                    .to_owned(),
            ))
            .await?;
        if let Some(row) = conflict {
            let kind: String = row.try_get("", "relkind")?;
            return Err(DbErr::Custom(format!(
                "github_sync_cursor catalog name conflict with non-table relkind '{kind}'"
            )));
        }

        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS github_sync_cursor (
                binding_id TEXT PRIMARY KEY,
                path TEXT NOT NULL,
                remote TEXT NOT NULL,
                last_pushed TEXT NULL,
                generation BIGINT NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'idle',
                park_reason TEXT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )",
        )
        .await?;
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        // Forward-only migration: never drop sync cursor state.
        Ok(())
    }
}
