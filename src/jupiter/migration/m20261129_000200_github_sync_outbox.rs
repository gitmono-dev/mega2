//! Forward-only migration creating the transactional GitHub outbound sync
//! outbox table `github_sync_outbox` (`plan-20260920` / `OX-67`,
//! `github-sync.md` Q1).

use sea_orm_migration::prelude::*;

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        let conn = manager.get_connection();
        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS github_sync_outbox (
                row_id BIGSERIAL PRIMARY KEY,
                queue_id BIGINT NOT NULL,
                binding_id TEXT NOT NULL,
                payload BYTEA NOT NULL,
                completed_at TIMESTAMPTZ NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT uq_github_sync_outbox_queue_binding UNIQUE (queue_id, binding_id)
            )",
        )
        .await?;
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        // Forward-only migration: never drop sync outbox rows or touch push_queue.
        Ok(())
    }
}
