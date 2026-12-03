//! TRB-38: harden `trace_typed_activation_fence`.
//! The isolation guard runs before any storage-state read and rejects every
//! fenced DML that is not READ COMMITTED, including legacy. `up` does not
//! read `default_transaction_isolation`. Forward-only; `down` is a no-op.

use sea_orm_migration::prelude::*;

pub const MIGRATION_NAME: &str = "m20261202_000500_trace_typed_fence_hardening";

const FENCE_FUNCTION: &str = "\
CREATE OR REPLACE FUNCTION trace_typed_activation_fence()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
DECLARE
  storage_state text;
  mark text;
BEGIN
  IF pg_catalog.current_setting('transaction_isolation') IS DISTINCT FROM 'read committed' THEN
    RAISE EXCEPTION 'typed activation fence rejected % write on %', TG_OP, TG_TABLE_NAME
      USING ERRCODE = 'MX501';
  END IF;
  EXECUTE pg_catalog.format(
    'SELECT state FROM %I.trace_storage_state WHERE singleton',
    TG_TABLE_SCHEMA) INTO storage_state;
  IF storage_state IS NULL THEN
    RAISE EXCEPTION 'typed activation fence rejected % write on %', TG_OP, TG_TABLE_NAME
      USING ERRCODE = 'MX501';
  END IF;
  IF storage_state = 'legacy' THEN
    RETURN NULL;
  END IF;
  IF storage_state IN ('importing', 'ready') THEN
    RAISE EXCEPTION 'typed activation fence rejected % write on %', TG_OP, TG_TABLE_NAME
      USING ERRCODE = 'MX501';
  END IF;
  IF storage_state = 'active' THEN
    mark := pg_catalog.current_setting('mega2.typed_write', true);
    IF mark IS DISTINCT FROM 'typed-v2' THEN
      RAISE EXCEPTION 'typed activation fence rejected unmarked % write on %', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'MX501';
    END IF;
    RETURN NULL;
  END IF;
  RAISE EXCEPTION 'typed activation fence rejected % write on %', TG_OP, TG_TABLE_NAME
    USING ERRCODE = 'MX501';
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
                   AND c.relname = 'trace_typed_fence_hardening'",
            ))
            .await?;
        if let Some(row) = conflict {
            let kind: String = row.try_get("", "relkind")?;
            return Err(DbErr::Custom(format!(
                "trace_typed_fence_hardening catalog name conflict with relkind '{kind}'"
            )));
        }
        conn.execute_unprepared(FENCE_FUNCTION).await?;
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        Ok(())
    }
}
