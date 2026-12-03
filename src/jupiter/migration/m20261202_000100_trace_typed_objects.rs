//! TRB-01: typed git object rows. Commit and tree payloads stay in PostgreSQL.
//! Blob bodies stay out of this table (`raw_bytes` is NULL). Forward-only;
//! `down` is a no-op and this migration does not backfill or touch publish.

use sea_orm_migration::prelude::*;

pub const MIGRATION_NAME: &str = "m20261202_000100_trace_typed_objects";

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        let conn = manager.get_connection();
        let conflict = conn
            .query_one_raw(sea_orm::Statement::from_string(
                sea_orm::DbBackend::Postgres,
                "SELECT c.relkind::text AS relkind
                 FROM pg_class c
                 JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = current_schema()
                   AND c.relname = 'trace_git_object'
                   AND c.relkind NOT IN ('r', 'p')"
                    .to_owned(),
            ))
            .await?;
        if let Some(row) = conflict {
            let kind: String = row.try_get("", "relkind")?;
            return Err(DbErr::Custom(format!(
                "trace_git_object catalog name conflict with non-table relkind '{kind}'"
            )));
        }

        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS trace_git_object (
                stream_id text COLLATE \"C\" NOT NULL,
                hash_kind text COLLATE \"C\" NOT NULL,
                oid text COLLATE \"C\" NOT NULL,
                object_type text NOT NULL,
                size_bytes bigint NOT NULL,
                raw_bytes bytea NULL,
                CONSTRAINT trace_git_object_identity PRIMARY KEY (stream_id, hash_kind, oid),
                CONSTRAINT trace_git_object_stream_present CHECK (length(stream_id) > 0),
                CONSTRAINT trace_git_object_hash_kind CHECK (
                    hash_kind IN ('sha1', 'sha256', 'blake3')
                ),
                CONSTRAINT trace_git_object_oid_hex CHECK (oid ~ '^[0-9a-f]+$'),
                CONSTRAINT trace_git_object_oid_len CHECK (
                    (hash_kind = 'sha1' AND char_length(oid) = 40)
                    OR (hash_kind = 'sha256' AND char_length(oid) = 64)
                    OR (hash_kind = 'blake3' AND char_length(oid) = 64)
                ),
                CONSTRAINT trace_git_object_type CHECK (
                    object_type IN ('commit', 'tree', 'blob')
                ),
                CONSTRAINT trace_git_object_size_nonneg CHECK (size_bytes >= 0),
                CONSTRAINT trace_git_object_raw CHECK (
                    (
                        object_type IN ('commit', 'tree')
                        AND raw_bytes IS NOT NULL
                        AND octet_length(raw_bytes) = size_bytes
                    )
                    OR (object_type = 'blob' AND raw_bytes IS NULL)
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
