//! TRB-13: typed-v2 transaction mark and the activation fence.
//! Legacy leaves unmarked DML alone. importing and ready reject fenced DML.
//! active rejects DML unless this transaction set `mega2.typed_write` to
//! `typed-v2`. The trigger does not touch object-storage bytes.
//! Forward-only; `down` is a no-op.

use sea_orm_migration::prelude::*;

pub const MIGRATION_NAME: &str = "m20261202_000400_trace_typed_activation";

const FENCED_TABLES: [&str; 9] = [
    "trace_stream",
    "trace_object",
    "trace_ref_update",
    "trace_checkpoint",
    "trace_session",
    "trace_resource",
    "trace_code_link",
    "trace_fragment",
    "trace_fragment_membership",
];

const FENCE_FUNCTION: &str = "\
CREATE OR REPLACE FUNCTION trace_typed_activation_fence()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  storage_state text;
  mark text;
BEGIN
  EXECUTE pg_catalog.format(
    'SELECT state FROM %I.trace_storage_state WHERE singleton',
    TG_TABLE_SCHEMA) INTO storage_state;
  IF storage_state IS NULL THEN
    RAISE EXCEPTION 'typed activation fence rejected % write on %', TG_OP, TG_TABLE_NAME;
  END IF;
  IF storage_state = 'legacy' THEN
    RETURN NULL;
  END IF;
  IF storage_state IN ('importing', 'ready') THEN
    RAISE EXCEPTION 'typed activation fence rejected % write on %', TG_OP, TG_TABLE_NAME;
  END IF;
  IF storage_state = 'active' THEN
    mark := pg_catalog.current_setting('mega2.typed_write', true);
    IF mark IS DISTINCT FROM 'typed-v2' THEN
      RAISE EXCEPTION 'typed activation fence rejected unmarked % write on %', TG_OP, TG_TABLE_NAME;
    END IF;
    RETURN NULL;
  END IF;
  RAISE EXCEPTION 'typed activation fence rejected % write on %', TG_OP, TG_TABLE_NAME;
END;
$$";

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
                   AND c.relname = 'trace_typed_activation_fence'",
            ))
            .await?;
        if let Some(row) = conflict {
            let kind: String = row.try_get("", "relkind")?;
            return Err(DbErr::Custom(format!(
                "trace_typed_activation_fence catalog name conflict with relkind '{kind}'"
            )));
        }
        conn.execute_unprepared(FENCE_FUNCTION).await?;
        for table in FENCED_TABLES {
            let trigger = format!("trace_typed_activation_fence_{table}");
            conn.execute_unprepared(&format!(
                "DROP TRIGGER IF EXISTS {trigger} ON {table};
                 CREATE TRIGGER {trigger}
                 BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE
                 ON {table}
                 FOR EACH STATEMENT
                 EXECUTE FUNCTION trace_typed_activation_fence()"
            ))
            .await?;
        }
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        Ok(())
    }
}
