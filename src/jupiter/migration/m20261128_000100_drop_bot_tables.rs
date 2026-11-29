//! BRH-11: forward-only, single-transaction drop of the four bot tables
//! (`bot_installations`, `bot_tokens`, `bot_keys`, `bots`) and the four
//! bot-only PostgreSQL enum types (`bot_status_enum`, `permission_scope_enum`,
//! `installation_target_type_enum`, `installation_bot_status_enum`) scoped to
//! `current_schema()`.
//!
//! Shared audit enum types (`actor_type_enum`, `target_type_enum`,
//! `audit_action_enum`) and `audit_logs` are preserved intact. `down` is a
//! no-op (forward-only).

use sea_orm::{ConnectionTrait, DbBackend, Statement, sea_query::extension::postgres::Type};
use sea_orm_migration::prelude::*;

const BOT_TABLES_DROP_ORDER: [&str; 4] = ["bot_installations", "bot_tokens", "bot_keys", "bots"];

const BOT_ONLY_ENUM_TYPES: [&str; 4] = [
    "bot_status_enum",
    "permission_scope_enum",
    "installation_target_type_enum",
    "installation_bot_status_enum",
];

#[derive(DeriveMigrationName)]
pub struct Migration;

async fn active_schema(manager: &SchemaManager<'_>) -> Result<String, DbErr> {
    let row = manager
        .get_connection()
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT current_schema() AS schema_name",
        ))
        .await?
        .ok_or_else(|| DbErr::Custom("current_schema() returned no row".to_owned()))?;
    let schema: Option<String> = row.try_get("", "schema_name")?;
    let schema = schema
        .filter(|s| !s.is_empty())
        .ok_or_else(|| DbErr::Custom("current_schema() returned NULL or empty".to_owned()))?;
    Ok(schema)
}

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    fn use_transaction(&self) -> Option<bool> {
        Some(true)
    }

    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        let schema = active_schema(manager).await?;

        for table in BOT_TABLES_DROP_ORDER {
            manager
                .drop_table(
                    Table::drop()
                        .table((Alias::new(schema.as_str()), Alias::new(table)))
                        .if_exists()
                        .to_owned(),
                )
                .await?;
        }

        for ty in BOT_ONLY_ENUM_TYPES {
            manager
                .drop_type(
                    Type::drop()
                        .name((Alias::new(schema.as_str()), Alias::new(ty)))
                        .if_exists()
                        .to_owned(),
                )
                .await?;
        }

        Ok(())
    }

    async fn down(&self, _: &SchemaManager) -> Result<(), DbErr> {
        Ok(())
    }
}
