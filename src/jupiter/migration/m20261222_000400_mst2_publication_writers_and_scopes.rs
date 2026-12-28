//! #14/#15: Forward-roll qualified serving revision for expanded publication
//! writers and real writer-epoch fencing, and add persistent composed-scope
//! publication state (`mst2_composed_publication`).

use sea_orm_migration::prelude::*;

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        super::qualified_native_runtime_upgrade::upgrade_publication_writers(manager).await?;
        let conn = manager.get_connection();
        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS mst2_composed_publication (
                composed_id text PRIMARY KEY,
                scope text NOT NULL,
                composition_json jsonb NOT NULL,
                sequence bigint NOT NULL DEFAULT 0,
                epoch bigint NOT NULL DEFAULT 1,
                updated_at timestamptz NOT NULL DEFAULT now()
            );
            CREATE INDEX IF NOT EXISTS idx_mst2_composed_publication_scope
                ON mst2_composed_publication (scope);
            CREATE TABLE IF NOT EXISTS mst2_composed_lease (
                lease_id text PRIMARY KEY,
                snapshot_id text NOT NULL,
                composed_id text NOT NULL REFERENCES mst2_composed_publication(composed_id),
                canonical_descriptor bytea NOT NULL,
                instance_id text NOT NULL,
                commit_oid text NOT NULL,
                root_tree_oid text NOT NULL,
                authorization_epoch text NOT NULL,
                expires_at_unix bigint NOT NULL,
                state text NOT NULL DEFAULT 'ACTIVE'
            );
            CREATE INDEX IF NOT EXISTS idx_mst2_composed_lease_snapshot
                ON mst2_composed_lease (snapshot_id, state);",
        )
        .await?;
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        Err(DbErr::Custom(
            "publication writers and composed-scope migration is irreversible".to_owned(),
        ))
    }

    fn use_transaction(&self) -> Option<bool> {
        Some(true)
    }
}
