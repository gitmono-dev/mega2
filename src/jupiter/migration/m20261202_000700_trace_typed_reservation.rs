//! TRB-55: reservation rows for an in-flight typed publish.
//! The primary key is `(stream_id, idempotency_key, oid)`. There is no foreign
//! key to `trace_stream`, because the first publish can arrive before that row.
//! `up` does not insert a reservation. Forward-only; `down` is a no-op.

use sea_orm_migration::prelude::*;

pub const MIGRATION_NAME: &str = "m20261202_000700_trace_typed_reservation";

const RESERVATION_TABLE: &str = "trace_typed_reservation";

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        let conn = manager.get_connection();
        let conflict = conn
            .query_one_raw(sea_orm::Statement::from_sql_and_values(
                sea_orm::DbBackend::Postgres,
                "SELECT c.relkind::text AS relkind
                 FROM pg_class c
                 JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = current_schema()
                   AND c.relname = $1
                   AND c.relkind NOT IN ('r', 'p')",
                [RESERVATION_TABLE.into()],
            ))
            .await?;
        if let Some(row) = conflict {
            let kind: String = row.try_get("", "relkind")?;
            return Err(DbErr::Custom(format!(
                "{RESERVATION_TABLE} catalog name conflict with non-table relkind '{kind}'"
            )));
        }

        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS trace_typed_reservation (
                stream_id text COLLATE \"C\" NOT NULL,
                idempotency_key text COLLATE \"C\" NOT NULL,
                oid text COLLATE \"C\" NOT NULL,
                expires_at timestamptz NOT NULL,
                reservation_id text NOT NULL,
                counted_bytes bigint NOT NULL,
                PRIMARY KEY (stream_id, idempotency_key, oid),
                CONSTRAINT trace_typed_reservation_stream CHECK (length(stream_id) > 0),
                CONSTRAINT trace_typed_reservation_key CHECK (length(idempotency_key) > 0),
                CONSTRAINT trace_typed_reservation_oid CHECK (length(oid) > 0),
                CONSTRAINT trace_typed_reservation_id CHECK (length(reservation_id) > 0),
                CONSTRAINT trace_typed_reservation_bytes CHECK (counted_bytes >= 0)
            )",
        )
        .await?;
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        Ok(())
    }
}
