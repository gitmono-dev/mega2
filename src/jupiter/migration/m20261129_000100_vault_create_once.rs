//! Forward-only migration creating the SQL create-once fence table
//! `vault_create_once` (`plan-20260920` / `OX-64`, `github-sync.md` Q8).

use sea_orm_migration::prelude::*;

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        let conn = manager.get_connection();
        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS vault_create_once (
                logical_name TEXT PRIMARY KEY,
                created_at TIMESTAMPTZ NOT NULL
            )",
        )
        .await?;
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        // Forward-only migration: never drop vault create-once fences or alter vault rows.
        Ok(())
    }
}
