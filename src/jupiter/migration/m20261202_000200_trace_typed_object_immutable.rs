//! TRB-22: `trace_git_object` rows are immutable. UPDATE, DELETE, and TRUNCATE
//! are rejected. INSERT stays open so an identical reinsert is a key conflict,
//! not this trigger. Forward-only; `down` is a no-op.

use sea_orm_migration::prelude::*;

pub const MIGRATION_NAME: &str = "m20261202_000200_trace_typed_object_immutable";
pub const TRIGGER_NAME: &str = "trace_git_object_immutable";
pub const TRUNCATE_TRIGGER_NAME: &str = "trace_git_object_no_truncate";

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
                   AND c.relname IN (
                       'trace_git_object_immutable',
                       'trace_git_object_no_truncate'
                   )"
                .to_owned(),
            ))
            .await?;
        if let Some(row) = conflict {
            let kind: String = row.try_get("", "relkind")?;
            return Err(DbErr::Custom(format!(
                "trace_git_object immutable trigger name conflict with relkind '{kind}'"
            )));
        }

        conn.execute_unprepared(
            "CREATE OR REPLACE FUNCTION trace_git_object_reject_mutation()
             RETURNS trigger
             LANGUAGE plpgsql
             AS $$
             BEGIN
               RAISE EXCEPTION 'trace_git_object is immutable';
             END;
             $$",
        )
        .await?;
        conn.execute_unprepared(
            "DROP TRIGGER IF EXISTS trace_git_object_immutable ON trace_git_object",
        )
        .await?;
        conn.execute_unprepared(
            "CREATE TRIGGER trace_git_object_immutable
             BEFORE UPDATE OR DELETE ON trace_git_object
             FOR EACH ROW
             EXECUTE FUNCTION trace_git_object_reject_mutation()",
        )
        .await?;
        conn.execute_unprepared(
            "DROP TRIGGER IF EXISTS trace_git_object_no_truncate ON trace_git_object",
        )
        .await?;
        conn.execute_unprepared(
            "CREATE TRIGGER trace_git_object_no_truncate
             BEFORE TRUNCATE ON trace_git_object
             FOR EACH STATEMENT
             EXECUTE FUNCTION trace_git_object_reject_mutation()",
        )
        .await?;
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        Ok(())
    }
}
