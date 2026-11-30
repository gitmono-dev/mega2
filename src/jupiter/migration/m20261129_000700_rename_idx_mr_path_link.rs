//! MRCL-02: rename the pre-existing `mega_cl` composite unique index from
//! `idx_mr_path_link` to `idx_mega_cl_path_link` in place (ADR-MRCL-02).
//!
//! Invariants:
//! - Non-PostgreSQL backends return an error.
//! - Transaction-local `lock_timeout = '3s'` (via
//!   `pg_catalog.set_config('lock_timeout', '3s', true)`, equivalent to
//!   `SET LOCAL lock_timeout = '3s'`) executes at the start of the migration
//!   transaction before entering `SAVEPOINT`, so the timeout persists for the
//!   entire migration transaction.
//! - Anchors `mega_cl` via `pg_catalog.to_regclass('mega_cl')` rather than
//!   relying solely on `current_schema()`.
//! - Verifies the exact catalog identity `(indrelid = mega_cl, relkind = 'i',
//!   indisunique = true, indisprimary = false, indpred IS NULL,
//!   indexprs IS NULL, indnkeyatts = 2, indnatts = 2, key_columns = [path, link])`
//!   and records the original index OID **before** acquiring the table lock.
//! - Acquires `SHARE UPDATE EXCLUSIVE` on `mega_cl`, re-verifies strictly by
//!   that original OID, runs schema-qualified `ALTER INDEX ... RENAME TO ...`,
//!   and verifies in the same schema that the target name points to that exact
//!   original OID — all inside a single `SAVEPOINT`.
//! - Never `DROP`s or `CREATE`s the index. On `55P03`, `42501`, `42P07`, or
//!   `42P01` inside the savepoint, or on OID/identity mismatch, rolls back the
//!   savepoint, emits a PostgreSQL `NOTICE`, and returns `Ok(())`.
//! - `42704` is NOT treated as source-missing; any other error fails `up`.
//! - Production recovery is forward-only; `down` exists for tests and dev
//!   `refresh` and reverses the rename under the exact same identity checks.

use sea_orm::{DbBackend, Statement, Value};
use sea_orm_migration::prelude::*;

pub const MIGRATION_NAME: &str = "m20261129_000700_rename_idx_mr_path_link";
pub const OLD_INDEX_NAME: &str = "idx_mr_path_link";
pub const NEW_INDEX_NAME: &str = "idx_mega_cl_path_link";

const SAVEPOINT_NAME: &str = "mrcl02_rename_idx";
const NOTICE_SAVEPOINT_NAME: &str = "mrcl02_notice";
const DEFAULT_LOCK_TIMEOUT: &str = "3s";
const EXPECTED_KEY_COLUMNS: [&str; 2] = ["path", "link"];

const INDEX_IDENTITY_SELECT: &str = "\
SELECT c.oid::bigint AS index_oid, \
       c.relnamespace::bigint AS schema_oid, \
       c.relname::text AS relname, \
       c.relkind::text AS relkind, \
       i.indrelid::bigint AS indrelid, \
       i.indisunique, \
       i.indisprimary, \
       (i.indpred IS NULL) AS is_not_partial, \
       (i.indexprs IS NULL) AS is_not_expr, \
       i.indnkeyatts::int4 AS indnkeyatts, \
       i.indnatts::int4 AS indnatts, \
       pg_catalog.array_to_json(ARRAY( \
           SELECT a.attname::text \
           FROM pg_catalog.unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) \
           JOIN pg_catalog.pg_attribute a \
             ON a.attrelid = i.indrelid \
            AND a.attnum = k.attnum \
           WHERE k.ord <= i.indnkeyatts \
           ORDER BY k.ord \
       ))::text AS key_columns_json \
FROM pg_catalog.pg_class c \
JOIN pg_catalog.pg_index i ON i.indexrelid = c.oid ";

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        ensure_postgres_backend(manager.get_database_backend())?;
        let conn = manager.get_connection();
        let outcome = rename_mega_cl_index_inner(
            conn,
            OLD_INDEX_NAME,
            NEW_INDEX_NAME,
            DEFAULT_LOCK_TIMEOUT,
            #[cfg(test)]
            &mut TestHooks::default(),
        )
        .await?;
        tracing::debug!(migration = MIGRATION_NAME, ?outcome, "up finished");
        Ok(())
    }

    async fn down(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        ensure_postgres_backend(manager.get_database_backend())?;
        let conn = manager.get_connection();
        let outcome = rename_mega_cl_index_inner(
            conn,
            NEW_INDEX_NAME,
            OLD_INDEX_NAME,
            DEFAULT_LOCK_TIMEOUT,
            #[cfg(test)]
            &mut TestHooks::default(),
        )
        .await?;
        tracing::debug!(migration = MIGRATION_NAME, ?outcome, "down finished");
        Ok(())
    }
}

fn ensure_postgres_backend(backend: DbBackend) -> Result<(), DbErr> {
    if backend != DbBackend::Postgres {
        return Err(DbErr::Migration(format!(
            "{MIGRATION_NAME} requires PostgreSQL, got {backend:?}"
        )));
    }
    Ok(())
}

fn pg_sqlstate(err: &DbErr) -> Option<String> {
    let runtime = match err {
        DbErr::Exec(runtime) | DbErr::Query(runtime) => runtime,
        _ => return None,
    };
    let sea_orm::RuntimeErr::SqlxError(sqlx_error) = runtime else {
        return None;
    };
    sqlx_error
        .as_database_error()
        .and_then(|db_err| db_err.code())
        .map(|code| code.into_owned())
}

/// SQLSTATEs handled inside the `SAVEPOINT` per ADR-MRCL-02:
/// - `55P03`: lock_not_available (`lock_timeout`)
/// - `42501`: insufficient_privilege (non-owner / missing lock privilege)
/// - `42P07`: duplicate_table / target relation name already exists
/// - `42P01`: undefined_table / source relation vanished
///
/// Explicitly does NOT include `42704` (`undefined_object`).
fn is_skippable_savepoint_sqlstate(code: &str) -> bool {
    matches!(code, "55P03" | "42501" | "42P07" | "42P01")
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum SavepointStage {
    LockTable,
    AlterIndex,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum RenameOutcome {
    Renamed {
        oid: i64,
    },
    AlreadyRenamed {
        oid: i64,
    },
    SkippedTableMissing,
    SkippedTargetOccupied,
    SkippedSourceMissing,
    SkippedIdentityMismatch,
    SkippedOidChangedAfterLock,
    SkippedPostRenameOidMismatch,
    SkippedSavepointSqlstate {
        stage: SavepointStage,
        sqlstate: String,
    },
}

#[derive(Debug)]
struct TableAnchor {
    table_oid: i64,
    schema_oid: i64,
    quoted_schema: String,
    quoted_table: String,
}

#[derive(Debug, Clone)]
struct IndexIdentity {
    oid: i64,
    schema_oid: i64,
    relname: String,
    relkind: String,
    indrelid: i64,
    indisunique: bool,
    indisprimary: bool,
    is_not_partial: bool,
    is_not_expr: bool,
    indnkeyatts: i32,
    indnatts: i32,
    key_columns: Vec<String>,
}

impl IndexIdentity {
    fn matches_expected(&self, table_oid: i64, schema_oid: i64, expected_name: &str) -> bool {
        self.schema_oid == schema_oid
            && self.relname == expected_name
            && self.relkind == "i"
            && self.indrelid == table_oid
            && self.indisunique
            && !self.indisprimary
            && self.is_not_partial
            && self.is_not_expr
            && self.indnkeyatts == 2
            && self.indnatts == 2
            && self.key_columns.len() == EXPECTED_KEY_COLUMNS.len()
            && self
                .key_columns
                .iter()
                .zip(EXPECTED_KEY_COLUMNS.iter())
                .all(|(actual, expected)| actual == expected)
    }
}

#[cfg(test)]
type HookFn = Box<
    dyn FnMut() -> std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>> + Send + 'static,
>;

#[cfg(test)]
#[derive(Default)]
struct TestHooks {
    after_reverify_before_alter: Option<HookFn>,
    after_alter_before_post_check: Option<HookFn>,
}

/// Emit a diagnostic warning to application logs and best-effort PostgreSQL
/// `NOTICE`. The `DO` block runs inside its own recoverable savepoint so that
/// environments where the migration role lacks `USAGE` on `plpgsql` can never
/// poison the outer migration transaction (GC-MRCL-02).
async fn emit_notice(conn: &SchemaManagerConnection<'_>, message: &str) {
    tracing::warn!(migration = MIGRATION_NAME, "{message}");
    if let Err(err) = conn
        .execute_unprepared(&format!("SAVEPOINT {NOTICE_SAVEPOINT_NAME}"))
        .await
    {
        tracing::warn!(
            migration = MIGRATION_NAME,
            error = %err,
            "failed to create savepoint for PostgreSQL NOTICE"
        );
        return;
    }
    let escaped = message.replace('\'', "''");
    let sql = format!("DO $$ BEGIN RAISE NOTICE '%', '{escaped}'; END $$;");
    match conn.execute_unprepared(&sql).await {
        Ok(_) => {
            if let Err(err) = conn
                .execute_unprepared(&format!("RELEASE SAVEPOINT {NOTICE_SAVEPOINT_NAME}"))
                .await
            {
                tracing::warn!(
                    migration = MIGRATION_NAME,
                    error = %err,
                    "failed to release PostgreSQL NOTICE savepoint"
                );
            }
        }
        Err(err) => {
            tracing::warn!(
                migration = MIGRATION_NAME,
                error = %err,
                "failed to emit PostgreSQL NOTICE; rolling back notice savepoint"
            );
            let _ = conn
                .execute_unprepared(&format!("ROLLBACK TO SAVEPOINT {NOTICE_SAVEPOINT_NAME}"))
                .await;
            let _ = conn
                .execute_unprepared(&format!("RELEASE SAVEPOINT {NOTICE_SAVEPOINT_NAME}"))
                .await;
        }
    }
}

async fn resolve_mega_cl_anchor(
    conn: &SchemaManagerConnection<'_>,
) -> Result<Option<TableAnchor>, DbErr> {
    let row = conn
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT c.oid::bigint AS table_oid, \
                    n.oid::bigint AS schema_oid, \
                    pg_catalog.quote_ident(n.nspname) AS quoted_schema, \
                    pg_catalog.quote_ident(c.relname) AS quoted_table \
             FROM pg_catalog.pg_class c \
             JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace \
             WHERE c.oid = pg_catalog.to_regclass('mega_cl') \
               AND c.relkind IN ('r', 'p')",
        ))
        .await?;

    let Some(row) = row else {
        return Ok(None);
    };

    Ok(Some(TableAnchor {
        table_oid: row.try_get("", "table_oid")?,
        schema_oid: row.try_get("", "schema_oid")?,
        quoted_schema: row.try_get("", "quoted_schema")?,
        quoted_table: row.try_get("", "quoted_table")?,
    }))
}

async fn relation_exists_in_schema(
    conn: &SchemaManagerConnection<'_>,
    schema_oid: i64,
    relname: &str,
) -> Result<Option<i64>, DbErr> {
    let row = conn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT c.oid::bigint AS rel_oid \
             FROM pg_catalog.pg_class c \
             WHERE c.relnamespace = ($1::bigint)::oid \
               AND c.relname = $2",
            vec![
                Value::BigInt(Some(schema_oid)),
                Value::String(Some(relname.to_owned())),
            ],
        ))
        .await?;

    row.map(|r| r.try_get("", "rel_oid")).transpose()
}

fn parse_index_identity(row: &sea_orm::QueryResult) -> Result<IndexIdentity, DbErr> {
    let key_columns_json: String = row.try_get("", "key_columns_json")?;
    let key_columns: Vec<String> = serde_json::from_str(&key_columns_json).map_err(|err| {
        DbErr::Migration(format!(
            "{MIGRATION_NAME}: failed to decode key_columns_json: {err}"
        ))
    })?;

    Ok(IndexIdentity {
        oid: row.try_get("", "index_oid")?,
        schema_oid: row.try_get("", "schema_oid")?,
        relname: row.try_get("", "relname")?,
        relkind: row.try_get("", "relkind")?,
        indrelid: row.try_get("", "indrelid")?,
        indisunique: row.try_get("", "indisunique")?,
        indisprimary: row.try_get("", "indisprimary")?,
        is_not_partial: row.try_get("", "is_not_partial")?,
        is_not_expr: row.try_get("", "is_not_expr")?,
        indnkeyatts: row.try_get("", "indnkeyatts")?,
        indnatts: row.try_get("", "indnatts")?,
        key_columns,
    })
}

async fn load_index_by_name_in_schema(
    conn: &SchemaManagerConnection<'_>,
    schema_oid: i64,
    relname: &str,
) -> Result<Option<IndexIdentity>, DbErr> {
    let sql = format!(
        "{INDEX_IDENTITY_SELECT}WHERE c.relnamespace = ($1::bigint)::oid AND c.relname = $2"
    );
    let row = conn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            sql,
            vec![
                Value::BigInt(Some(schema_oid)),
                Value::String(Some(relname.to_owned())),
            ],
        ))
        .await?;

    row.as_ref().map(parse_index_identity).transpose()
}

async fn load_index_by_oid(
    conn: &SchemaManagerConnection<'_>,
    index_oid: i64,
) -> Result<Option<IndexIdentity>, DbErr> {
    let sql = format!("{INDEX_IDENTITY_SELECT}WHERE c.oid = ($1::bigint)::oid");
    let row = conn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            sql,
            vec![Value::BigInt(Some(index_oid))],
        ))
        .await?;

    row.as_ref().map(parse_index_identity).transpose()
}

async fn quote_identifier(
    conn: &SchemaManagerConnection<'_>,
    ident: &str,
) -> Result<String, DbErr> {
    let row = conn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT pg_catalog.quote_ident($1) AS quoted",
            vec![Value::String(Some(ident.to_owned()))],
        ))
        .await?
        .ok_or_else(|| {
            DbErr::Migration(format!("{MIGRATION_NAME}: quote_ident returned no row"))
        })?;
    row.try_get("", "quoted")
}

async fn rollback_and_release_savepoint(conn: &SchemaManagerConnection<'_>) -> Result<(), DbErr> {
    conn.execute_unprepared(&format!("ROLLBACK TO SAVEPOINT {SAVEPOINT_NAME}"))
        .await?;
    conn.execute_unprepared(&format!("RELEASE SAVEPOINT {SAVEPOINT_NAME}"))
        .await?;
    Ok(())
}

async fn rename_mega_cl_index_inner(
    conn: &SchemaManagerConnection<'_>,
    from_name: &str,
    to_name: &str,
    lock_timeout: &str,
    #[cfg(test)] hooks: &mut TestHooks,
) -> Result<RenameOutcome, DbErr> {
    // 1. Set lock_timeout at transaction scope BEFORE entering SAVEPOINT so
    //    it remains active for the rest of the migration transaction even if
    //    the savepoint is rolled back (ADR-MRCL-02).
    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "SELECT pg_catalog.set_config('lock_timeout', $1, true)",
        vec![Value::String(Some(lock_timeout.to_owned()))],
    ))
    .await?;

    // 2. Anchor `mega_cl` via to_regclass('mega_cl'), not current_schema().
    let Some(anchor) = resolve_mega_cl_anchor(conn).await? else {
        emit_notice(
            conn,
            &format!(
                "{MIGRATION_NAME}: table mega_cl not visible via to_regclass; skipping index rename"
            ),
        )
        .await;
        return Ok(RenameOutcome::SkippedTableMissing);
    };

    // 3. Check whether target name already exists in mega_cl's schema.
    if relation_exists_in_schema(conn, anchor.schema_oid, to_name)
        .await?
        .is_some()
    {
        if let Some(target_idx) =
            load_index_by_name_in_schema(conn, anchor.schema_oid, to_name).await?
            && target_idx.matches_expected(anchor.table_oid, anchor.schema_oid, to_name)
        {
            emit_notice(
                conn,
                &format!(
                    "{MIGRATION_NAME}: index {to_name} (oid={}) already matches expected mega_cl unique (path, link) definition; skipping",
                    target_idx.oid
                ),
            )
            .await;
            return Ok(RenameOutcome::AlreadyRenamed {
                oid: target_idx.oid,
            });
        }

        emit_notice(
            conn,
            &format!(
                "{MIGRATION_NAME}: target relation {to_name} already exists in mega_cl schema with non-matching definition; skipping rename"
            ),
        )
        .await;
        return Ok(RenameOutcome::SkippedTargetOccupied);
    }

    // 4. Initial catalog inspection of source index BEFORE lock; record
    //    `original_oid` once and never replace it with another OID.
    let Some(source_idx) = load_index_by_name_in_schema(conn, anchor.schema_oid, from_name).await?
    else {
        emit_notice(
            conn,
            &format!(
                "{MIGRATION_NAME}: source index {from_name} not found in mega_cl schema; skipping rename"
            ),
        )
        .await;
        return Ok(RenameOutcome::SkippedSourceMissing);
    };

    if !source_idx.matches_expected(anchor.table_oid, anchor.schema_oid, from_name) {
        emit_notice(
            conn,
            &format!(
                "{MIGRATION_NAME}: source index {from_name} (oid={}) does not match expected mega_cl unique (path, link) identity; skipping rename",
                source_idx.oid
            ),
        )
        .await;
        return Ok(RenameOutcome::SkippedIdentityMismatch);
    }

    let original_oid = source_idx.oid;
    let quoted_from = quote_identifier(conn, from_name).await?;
    let quoted_to = quote_identifier(conn, to_name).await?;

    // 5. Single SAVEPOINT wrapping LOCK TABLE, OID re-verification, ALTER INDEX,
    //    and post-rename OID verification (ADR-MRCL-02).
    conn.execute_unprepared(&format!("SAVEPOINT {SAVEPOINT_NAME}"))
        .await?;

    let lock_sql = format!(
        "LOCK TABLE {}.{} IN SHARE UPDATE EXCLUSIVE MODE",
        anchor.quoted_schema, anchor.quoted_table
    );
    if let Err(err) = conn.execute_unprepared(&lock_sql).await {
        if let Some(code) = pg_sqlstate(&err)
            && is_skippable_savepoint_sqlstate(&code)
        {
            rollback_and_release_savepoint(conn).await?;
            emit_notice(
                conn,
                &format!(
                    "{MIGRATION_NAME}: skipped rename because LOCK TABLE mega_cl returned SQLSTATE {code}"
                ),
            )
            .await;
            return Ok(RenameOutcome::SkippedSavepointSqlstate {
                stage: SavepointStage::LockTable,
                sqlstate: code,
            });
        }
        return Err(err);
    }

    // 6. Re-verify strictly by `original_oid` after acquiring the lock. Never
    //    switch to a different OID that appeared under `from_name` during wait.
    let reverified = load_index_by_oid(conn, original_oid).await?;
    let still_valid = reverified
        .as_ref()
        .is_some_and(|idx| idx.matches_expected(anchor.table_oid, anchor.schema_oid, from_name));
    if !still_valid {
        rollback_and_release_savepoint(conn).await?;
        emit_notice(
            conn,
            &format!(
                "{MIGRATION_NAME}: original index oid={original_oid} changed or disappeared while waiting for lock; skipping rename"
            ),
        )
        .await;
        return Ok(RenameOutcome::SkippedOidChangedAfterLock);
    }

    #[cfg(test)]
    if let Some(hook) = hooks.after_reverify_before_alter.as_mut() {
        hook().await;
    }

    // 7. Execute schema-qualified ALTER INDEX inside the same savepoint.
    let alter_sql = format!(
        "ALTER INDEX {}.{} RENAME TO {}",
        anchor.quoted_schema, quoted_from, quoted_to
    );
    if let Err(err) = conn.execute_unprepared(&alter_sql).await {
        if let Some(code) = pg_sqlstate(&err)
            && is_skippable_savepoint_sqlstate(&code)
        {
            rollback_and_release_savepoint(conn).await?;
            emit_notice(
                conn,
                &format!(
                    "{MIGRATION_NAME}: skipped rename because ALTER INDEX {from_name} returned SQLSTATE {code}"
                ),
            )
            .await;
            return Ok(RenameOutcome::SkippedSavepointSqlstate {
                stage: SavepointStage::AlterIndex,
                sqlstate: code,
            });
        }
        return Err(err);
    }

    #[cfg(test)]
    if let Some(hook) = hooks.after_alter_before_post_check.as_mut() {
        hook().await;
    }

    // 8. Before releasing the savepoint, verify in mega_cl's schema that
    //    `to_name` now resolves to `original_oid` (still on `mega_cl`).
    //    Table lock cannot prevent another session from swapping `from_name`
    //    to another relation's OID between step 6 and step 7; if that happened,
    //    ROLLBACK TO SAVEPOINT undoes the rename cleanly.
    let post_idx = load_index_by_name_in_schema(conn, anchor.schema_oid, to_name).await?;
    let post_matches = post_idx.as_ref().is_some_and(|idx| {
        idx.oid == original_oid
            && idx.matches_expected(anchor.table_oid, anchor.schema_oid, to_name)
    });
    if !post_matches {
        let actual_oid = post_idx.map(|i| i.oid);
        rollback_and_release_savepoint(conn).await?;
        emit_notice(
            conn,
            &format!(
                "{MIGRATION_NAME}: post-rename verification failed (expected oid={original_oid} for {to_name}, observed {actual_oid:?}); rolled back savepoint"
            ),
        )
        .await;
        return Ok(RenameOutcome::SkippedPostRenameOidMismatch);
    }

    conn.execute_unprepared(&format!("RELEASE SAVEPOINT {SAVEPOINT_NAME}"))
        .await?;
    Ok(RenameOutcome::Renamed { oid: original_oid })
}

#[cfg(test)]
mod tests {
    use std::{
        sync::{
            Arc,
            atomic::{AtomicBool, Ordering},
        },
        time::Duration,
    };

    use sea_orm::{
        ConnectOptions, ConnectionTrait, Database, DatabaseConnection, DbBackend, Statement,
        TransactionTrait, Value,
    };
    use sea_orm_migration::{MigrationTrait, MigratorTrait, SchemaManager};
    use tokio::sync::oneshot;

    use super::*;

    async fn connect_url(db_url: &str) -> DatabaseConnection {
        let mut opt = ConnectOptions::new(db_url.to_owned());
        opt.max_connections(4)
            .min_connections(1)
            .acquire_timeout(Duration::from_secs(30))
            .connect_timeout(Duration::from_secs(30))
            .sqlx_logging(false);
        Database::connect(opt)
            .await
            .expect("connect to isolated test database")
    }

    /// Provision an isolated test database migrated to the exact state
    /// strictly prior to `m20261129_000700_rename_idx_mr_path_link`.
    async fn setup_prior_schema_db() -> (
        tempfile::TempDir,
        crate::config::DbConfig,
        crate::jupiter::tests::TestSchemaGuard,
        DatabaseConnection,
    ) {
        let root = tempfile::tempdir().unwrap();
        let (db_config, guard) = crate::jupiter::tests::test_blank_db_config(root.path()).await;
        let db = connect_url(&db_config.db_url).await;

        let all_migrations = crate::jupiter::migration::Migrator::migrations();
        let prior_count = all_migrations
            .iter()
            .position(|m| m.name() == MIGRATION_NAME)
            .expect("MRCL-02 migration must be registered");

        crate::jupiter::migration::Migrator::up(&db, Some(prior_count as u32))
            .await
            .expect("apply all prior migrations");

        (root, db_config, guard, db)
    }

    /// Lookup an index's catalog tuple by name in the schema of `to_regclass('mega_cl')`.
    async fn fetch_index_in_mega_cl_schema(
        db: &DatabaseConnection,
        relname: &str,
    ) -> Option<IndexIdentity> {
        let txn = db.begin().await.unwrap();
        let manager = SchemaManager::new(&txn);
        let anchor = resolve_mega_cl_anchor(manager.get_connection())
            .await
            .unwrap()
            .expect("mega_cl anchor");
        let idx =
            load_index_by_name_in_schema(manager.get_connection(), anchor.schema_oid, relname)
                .await
                .unwrap();
        txn.commit().await.unwrap();
        idx
    }

    async fn fetch_index_by_oid_conn(db: &DatabaseConnection, oid: i64) -> Option<IndexIdentity> {
        let txn = db.begin().await.unwrap();
        let manager = SchemaManager::new(&txn);
        let idx = load_index_by_oid(manager.get_connection(), oid)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        idx
    }

    async fn fetch_mega_cl_schema_name(db: &DatabaseConnection) -> String {
        let row = db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT n.nspname::text AS schema_name \
                 FROM pg_catalog.pg_class c \
                 JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace \
                 WHERE c.oid = pg_catalog.to_regclass('mega_cl')",
            ))
            .await
            .unwrap()
            .expect("mega_cl schema");
        row.try_get("", "schema_name").unwrap()
    }

    /// Drops a cluster-wide test PostgreSQL role even if the test panics (ER-13).
    struct RoleCleanupGuard {
        db_url: String,
        role_name: String,
        schema_name: String,
        cleaned: AtomicBool,
    }

    impl RoleCleanupGuard {
        fn new(db_url: String, role_name: String, schema_name: String) -> Self {
            Self {
                db_url,
                role_name,
                schema_name,
                cleaned: AtomicBool::new(false),
            }
        }

        async fn cleanup_now(&self) {
            if self.cleaned.swap(true, Ordering::SeqCst) {
                return;
            }
            drop_test_role_async(&self.db_url, &self.schema_name, &self.role_name).await;
        }
    }

    impl Drop for RoleCleanupGuard {
        fn drop(&mut self) {
            if self.cleaned.swap(true, Ordering::SeqCst) {
                return;
            }
            let db_url = self.db_url.clone();
            let schema_name = self.schema_name.clone();
            let role_name = self.role_name.clone();
            let _ = std::thread::Builder::new()
                .name(format!("drop-role-{role_name}"))
                .spawn(move || {
                    if let Ok(rt) = tokio::runtime::Builder::new_current_thread()
                        .enable_all()
                        .build()
                    {
                        rt.block_on(drop_test_role_async(&db_url, &schema_name, &role_name));
                    }
                })
                .and_then(|h| h.join().map_err(|_| std::io::Error::other("join failed")));
        }
    }

    async fn drop_test_role_async(db_url: &str, schema_name: &str, role_name: &str) {
        if let Ok(conn) = Database::connect(db_url.to_owned()).await {
            let _ = conn
                .execute_unprepared(&format!(
                    r#"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA "{schema_name}" FROM "{role_name}""#
                ))
                .await;
            let _ = conn
                .execute_unprepared(&format!(
                    r#"REVOKE ALL PRIVILEGES ON SCHEMA "{schema_name}" FROM "{role_name}""#
                ))
                .await;
            let _ = conn
                .execute_unprepared(&format!(r#"DROP OWNED BY "{role_name}""#))
                .await;
            let _ = conn
                .execute_unprepared(&format!(r#"DROP ROLE IF EXISTS "{role_name}""#))
                .await;
            let _ = conn.close().await;
        }
    }

    #[test]
    fn non_postgres_backend_returns_error_and_42704_not_skippable() {
        assert!(ensure_postgres_backend(DbBackend::Postgres).is_ok());
        assert!(ensure_postgres_backend(DbBackend::Sqlite).is_err());
        assert!(ensure_postgres_backend(DbBackend::MySql).is_err());

        for code in ["55P03", "42501", "42P07", "42P01"] {
            assert!(
                is_skippable_savepoint_sqlstate(code),
                "{code} must be handled inside savepoint"
            );
        }
        // ADR-MRCL-02: 42704 is NOT treated as source-missing; other errors fail `up`.
        for fatal in ["42704", "40P01", "42601", "23505", "57014"] {
            assert!(
                !is_skippable_savepoint_sqlstate(fatal),
                "{fatal} must NOT be swallowed by savepoint"
            );
        }
    }

    #[tokio::test]
    async fn rename_preserves_oid_catalog_tuple_and_down_reverses_cleanly() {
        let (_root, _cfg, _guard, db) = setup_prior_schema_db().await;

        // Registration slot check: MRCL-02 is ordered immediately after BRH-11
        // (position-stable for future migrations; current tail equality for
        // AC-1/AC-2 is verified centrally in `mod.rs::import_repo_alias_rows_canonicalized`).
        let migrations = crate::jupiter::migration::Migrator::migrations();
        let brh11_pos = migrations
            .iter()
            .position(|m| m.name() == "m20261128_000100_drop_bot_tables")
            .expect("m20261128_000100_drop_bot_tables must be registered");
        let mrcl02_pos = migrations
            .iter()
            .position(|m| m.name() == MIGRATION_NAME)
            .expect("MRCL-02 migration must be registered");
        assert_eq!(
            mrcl02_pos,
            brh11_pos + 1,
            "{MIGRATION_NAME} must remain registered immediately after m20261128_000100_drop_bot_tables"
        );

        let before = fetch_index_in_mega_cl_schema(&db, OLD_INDEX_NAME)
            .await
            .expect("pre-upgrade idx_mr_path_link must exist");
        assert!(before.indisunique);
        assert_eq!(before.key_columns, vec!["path", "link"]);

        // Apply MRCL-02 via Migrator::up (exact production migration path).
        crate::jupiter::migration::Migrator::up(&db, Some(1))
            .await
            .expect("Migrator::up for MRCL-02");

        // AC-3 & AC-4: OID preserved and exact catalog tuple matches.
        assert!(
            fetch_index_in_mega_cl_schema(&db, OLD_INDEX_NAME)
                .await
                .is_none(),
            "old index name must be gone after rename"
        );
        let after = fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
            .await
            .expect("new index name idx_mega_cl_path_link must exist");
        assert_eq!(after.oid, before.oid, "index OID must not change on rename");
        assert_eq!(after.relname, NEW_INDEX_NAME);
        assert_eq!(after.indrelid, before.indrelid);
        assert!(after.indisunique);
        assert!(!after.indisprimary);
        assert!(after.is_not_partial);
        assert!(after.is_not_expr);
        assert_eq!(after.indnkeyatts, 2);
        assert_eq!(after.indnatts, 2);
        assert_eq!(after.key_columns, vec!["path", "link"]);

        // Test-only `down` reverses the rename while preserving the same OID.
        crate::jupiter::migration::Migrator::down(&db, Some(1))
            .await
            .expect("Migrator::down for MRCL-02");
        let reverted = fetch_index_in_mega_cl_schema(&db, OLD_INDEX_NAME)
            .await
            .expect("down must restore idx_mr_path_link");
        assert_eq!(reverted.oid, before.oid, "down must preserve OID");
        assert!(
            fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
                .await
                .is_none()
        );

        // Re-applying `up` succeeds cleanly and preserves the same OID.
        crate::jupiter::migration::Migrator::up(&db, Some(1))
            .await
            .expect("second Migrator::up after down");
        let reapplied = fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
            .await
            .expect("idx_mega_cl_path_link after re-apply");
        assert_eq!(reapplied.oid, before.oid);

        db.close().await.unwrap();
    }

    #[tokio::test]
    async fn pg_locks_and_concurrent_dml_coexist_during_rename() {
        let (_root, cfg, _guard, db) = setup_prior_schema_db().await;
        let schema_name = fetch_mega_cl_schema_name(&db).await;

        // Seed a row in mega_cl so concurrent SELECT/UPDATE/DELETE exercise live rows.
        db.execute_unprepared(
            "INSERT INTO mega_cl (id, link, title, status, path, from_hash, to_hash, created_at, updated_at, username, base_branch, revision) \
             VALUES (9001, 'MRCL02L1', 'seed cl', 'open', '/mrcl02/a', '1111111111111111111111111111111111111111', '2222222222222222222222222222222222222222', now(), now(), 'alice', 'main', 1)",
        )
        .await
        .unwrap();

        let before = fetch_index_in_mega_cl_schema(&db, OLD_INDEX_NAME)
            .await
            .expect("idx_mr_path_link");

        let db_b_url = cfg.db_url.clone();
        let schema_for_hook = schema_name.clone();
        let observed_dml_ok = Arc::new(AtomicBool::new(false));
        let observed_dml_ok_hook = Arc::clone(&observed_dml_ok);

        let txn = db.begin().await.unwrap();
        let pid_row = txn
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT pg_backend_pid() AS pid",
            ))
            .await
            .unwrap()
            .unwrap();
        let session_a_pid: i32 = pid_row.try_get("", "pid").unwrap();

        let mut hooks = TestHooks {
            after_alter_before_post_check: Some(Box::new(move || {
                let db_b_url = db_b_url.clone();
                let schema_for_hook = schema_for_hook.clone();
                let observed_dml_ok_hook = Arc::clone(&observed_dml_ok_hook);
                Box::pin(async move {
                    let db_b = connect_url(&db_b_url).await;

                    // Inspect Session A's exact pg_locks on mega_cl & idx_mega_cl_path_link.
                    let lock_rows = db_b
                        .query_all_raw(Statement::from_sql_and_values(
                            DbBackend::Postgres,
                            "SELECT c.relname::text AS relname, c.relkind::text AS relkind, l.mode::text AS mode, l.granted \
                             FROM pg_catalog.pg_locks l \
                             JOIN pg_catalog.pg_class c ON c.oid = l.relation \
                             JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace \
                             WHERE l.pid = $1 AND n.nspname = $2 \
                             ORDER BY c.relkind, c.relname, l.mode",
                            vec![
                                Value::Int(Some(session_a_pid)),
                                Value::String(Some(schema_for_hook.clone())),
                            ],
                        ))
                        .await
                        .unwrap();

                    let mut lock_summary = Vec::new();
                    for row in lock_rows {
                        let relname: String = row.try_get("", "relname").unwrap();
                        let mode: String = row.try_get("", "mode").unwrap();
                        let granted: bool = row.try_get("", "granted").unwrap();
                        assert!(granted, "Session A lock on {relname} must be granted");
                        assert_eq!(
                            mode, "ShareUpdateExclusiveLock",
                            "rename lock on {relname} must not escalate above ShareUpdateExclusiveLock"
                        );
                        lock_summary.push((relname, mode));
                    }
                    assert!(
                        lock_summary
                            .iter()
                            .any(|(r, m)| r == "mega_cl" && m == "ShareUpdateExclusiveLock"),
                        "expected ShareUpdateExclusiveLock on mega_cl, got {lock_summary:?}"
                    );
                    assert!(
                        lock_summary
                            .iter()
                            .any(|(r, m)| r == OLD_INDEX_NAME && m == "ShareUpdateExclusiveLock"),
                        "expected ShareUpdateExclusiveLock on {OLD_INDEX_NAME} (pre-commit name visible to Session B), got {lock_summary:?}"
                    );

                    // Prove ordinary SELECT / INSERT / UPDATE / DELETE succeed concurrently
                    // while Session A's uncommitted rename transaction holds its locks.
                    let dml_txn = db_b.begin().await.unwrap();
                    dml_txn
                        .execute_unprepared("SET LOCAL lock_timeout = '500ms'")
                        .await
                        .unwrap();
                    let count_row = dml_txn
                        .query_one_raw(Statement::from_string(
                            DbBackend::Postgres,
                            "SELECT count(*)::bigint AS cnt FROM mega_cl",
                        ))
                        .await
                        .unwrap()
                        .unwrap();
                    assert_eq!(count_row.try_get::<i64>("", "cnt").unwrap(), 1);

                    dml_txn
                        .execute_unprepared(
                            "INSERT INTO mega_cl (id, link, title, status, path, from_hash, to_hash, created_at, updated_at, username, base_branch, revision) \
                             VALUES (9002, 'MRCL02L2', 'concurrent insert', 'open', '/mrcl02/b', '1111111111111111111111111111111111111111', '2222222222222222222222222222222222222222', now(), now(), 'bob', 'main', 1)",
                        )
                        .await
                        .expect("concurrent INSERT must not block on rename lock");
                    dml_txn
                        .execute_unprepared("UPDATE mega_cl SET title = 'updated' WHERE id = 9001")
                        .await
                        .expect("concurrent UPDATE must not block on rename lock");
                    dml_txn
                        .execute_unprepared("DELETE FROM mega_cl WHERE id = 9002")
                        .await
                        .expect("concurrent DELETE must not block on rename lock");
                    dml_txn.commit().await.unwrap();
                    db_b.close().await.unwrap();

                    observed_dml_ok_hook.store(true, Ordering::SeqCst);
                })
            })),
            ..TestHooks::default()
        };

        let manager = SchemaManager::new(&txn);
        let outcome = rename_mega_cl_index_inner(
            manager.get_connection(),
            OLD_INDEX_NAME,
            NEW_INDEX_NAME,
            DEFAULT_LOCK_TIMEOUT,
            &mut hooks,
        )
        .await
        .expect("rename inside txn");
        assert_eq!(outcome, RenameOutcome::Renamed { oid: before.oid });
        txn.commit().await.unwrap();

        assert!(
            observed_dml_ok.load(Ordering::SeqCst),
            "pg_locks and concurrent DML probe must have executed"
        );
        let after = fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
            .await
            .expect("renamed index");
        assert_eq!(after.oid, before.oid);

        db.close().await.unwrap();
    }

    #[tokio::test]
    async fn second_up_is_idempotent_when_already_renamed() {
        let (_root, _cfg, _guard, db) = setup_prior_schema_db().await;
        let before = fetch_index_in_mega_cl_schema(&db, OLD_INDEX_NAME)
            .await
            .expect("idx_mr_path_link");

        crate::jupiter::migration::Migrator::up(&db, Some(1))
            .await
            .expect("first up");

        // Second `up` call directly inside a transaction must succeed as idempotent no-op.
        let txn = db.begin().await.unwrap();
        let manager = SchemaManager::new(&txn);
        let outcome = rename_mega_cl_index_inner(
            manager.get_connection(),
            OLD_INDEX_NAME,
            NEW_INDEX_NAME,
            DEFAULT_LOCK_TIMEOUT,
            &mut TestHooks::default(),
        )
        .await
        .expect("second up must succeed");
        assert_eq!(outcome, RenameOutcome::AlreadyRenamed { oid: before.oid });

        // Verify transaction-local `lock_timeout = '3s'` (set_config is_local=true) persisted.
        let lt_row = txn
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SHOW lock_timeout",
            ))
            .await
            .unwrap()
            .unwrap();
        let lock_timeout: String = lt_row.try_get("", "lock_timeout").unwrap();
        assert_eq!(lock_timeout, "3s");
        txn.commit().await.unwrap();

        let after = fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
            .await
            .expect("idx_mega_cl_path_link");
        assert_eq!(after.oid, before.oid);
        assert_eq!(after.key_columns, vec!["path", "link"]);

        db.close().await.unwrap();
    }

    #[tokio::test]
    async fn catalog_identity_mismatch_and_non_current_schema_search_path() {
        // Case A: wrong key column order `(link, path)` -> skip & return Ok, preserve index.
        {
            let (_root, _cfg, _guard, db) = setup_prior_schema_db().await;
            db.execute_unprepared("DROP INDEX idx_mr_path_link")
                .await
                .unwrap();
            db.execute_unprepared("CREATE UNIQUE INDEX idx_mr_path_link ON mega_cl (link, path)")
                .await
                .unwrap();
            let wrong_order = fetch_index_in_mega_cl_schema(&db, OLD_INDEX_NAME)
                .await
                .expect("wrong-order index");

            let txn = db.begin().await.unwrap();
            let manager = SchemaManager::new(&txn);
            let outcome = rename_mega_cl_index_inner(
                manager.get_connection(),
                OLD_INDEX_NAME,
                NEW_INDEX_NAME,
                DEFAULT_LOCK_TIMEOUT,
                &mut TestHooks::default(),
            )
            .await
            .expect("wrong column order must return Ok");
            assert_eq!(outcome, RenameOutcome::SkippedIdentityMismatch);
            txn.commit().await.unwrap();

            assert!(
                fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
                    .await
                    .is_none()
            );
            let still_there = fetch_index_in_mega_cl_schema(&db, OLD_INDEX_NAME)
                .await
                .expect("mismatched index must not be dropped");
            assert_eq!(still_there.oid, wrong_order.oid);
            db.close().await.unwrap();
        }

        // Case B: non-unique index on `(path, link)` -> skip & return Ok.
        {
            let (_root, _cfg, _guard, db) = setup_prior_schema_db().await;
            db.execute_unprepared("DROP INDEX idx_mr_path_link")
                .await
                .unwrap();
            db.execute_unprepared("CREATE INDEX idx_mr_path_link ON mega_cl (path, link)")
                .await
                .unwrap();

            let txn = db.begin().await.unwrap();
            let manager = SchemaManager::new(&txn);
            let outcome = rename_mega_cl_index_inner(
                manager.get_connection(),
                OLD_INDEX_NAME,
                NEW_INDEX_NAME,
                DEFAULT_LOCK_TIMEOUT,
                &mut TestHooks::default(),
            )
            .await
            .expect("non-unique index must return Ok");
            assert_eq!(outcome, RenameOutcome::SkippedIdentityMismatch);
            txn.commit().await.unwrap();

            assert!(
                fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
                    .await
                    .is_none()
            );
            assert!(
                fetch_index_in_mega_cl_schema(&db, OLD_INDEX_NAME)
                    .await
                    .is_some()
            );
            db.close().await.unwrap();
        }

        // Case C: `idx_mr_path_link` belongs to a different table -> skip & return Ok.
        {
            let (_root, _cfg, _guard, db) = setup_prior_schema_db().await;
            db.execute_unprepared("DROP INDEX idx_mr_path_link")
                .await
                .unwrap();
            db.execute_unprepared("CREATE TABLE other_mr_tbl (path text, link text)")
                .await
                .unwrap();
            db.execute_unprepared(
                "CREATE UNIQUE INDEX idx_mr_path_link ON other_mr_tbl (path, link)",
            )
            .await
            .unwrap();

            let txn = db.begin().await.unwrap();
            let manager = SchemaManager::new(&txn);
            let outcome = rename_mega_cl_index_inner(
                manager.get_connection(),
                OLD_INDEX_NAME,
                NEW_INDEX_NAME,
                DEFAULT_LOCK_TIMEOUT,
                &mut TestHooks::default(),
            )
            .await
            .expect("index on different table must return Ok");
            assert_eq!(outcome, RenameOutcome::SkippedIdentityMismatch);
            txn.commit().await.unwrap();

            assert!(
                fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
                    .await
                    .is_none()
            );
            db.close().await.unwrap();
        }

        // Case D: `down` on non-matching `idx_mega_cl_path_link` returns Ok and keeps index.
        {
            let (_root, _cfg, _guard, db) = setup_prior_schema_db().await;
            db.execute_unprepared("DROP INDEX idx_mr_path_link")
                .await
                .unwrap();
            db.execute_unprepared("CREATE INDEX idx_mega_cl_path_link ON mega_cl (link, path)")
                .await
                .unwrap();
            let bad_target = fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
                .await
                .expect("non-matching target index");

            let txn = db.begin().await.unwrap();
            let manager = SchemaManager::new(&txn);
            Migration
                .down(&manager)
                .await
                .expect("down on non-matching index must return Ok");
            txn.commit().await.unwrap();

            let still_there = fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
                .await
                .expect("down must not drop non-matching index");
            assert_eq!(still_there.oid, bad_target.oid);
            db.close().await.unwrap();
        }

        // Case E: `mega_cl` lives in a secondary schema on `search_path` (NOT current_schema()).
        {
            let (_root, _cfg, _guard, db) = setup_prior_schema_db().await;
            let mega_cl_schema = fetch_mega_cl_schema_name(&db).await;
            let before = fetch_index_in_mega_cl_schema(&db, OLD_INDEX_NAME)
                .await
                .expect("idx_mr_path_link");

            db.execute_unprepared("CREATE SCHEMA mrcl02_front_empty")
                .await
                .unwrap();
            let txn = db.begin().await.unwrap();
            txn.execute_unprepared(&format!(
                r#"SET LOCAL search_path TO mrcl02_front_empty, "{mega_cl_schema}""#
            ))
            .await
            .unwrap();
            // Confirm current_schema() is NOT mega_cl's schema.
            let cs_row = txn
                .query_one_raw(Statement::from_string(
                    DbBackend::Postgres,
                    "SELECT current_schema()::text AS cs",
                ))
                .await
                .unwrap()
                .unwrap();
            assert_eq!(
                cs_row.try_get::<String>("", "cs").unwrap(),
                "mrcl02_front_empty"
            );

            let manager = SchemaManager::new(&txn);
            let outcome = rename_mega_cl_index_inner(
                manager.get_connection(),
                OLD_INDEX_NAME,
                NEW_INDEX_NAME,
                DEFAULT_LOCK_TIMEOUT,
                &mut TestHooks::default(),
            )
            .await
            .expect("rename must anchor via to_regclass even when mega_cl != current_schema()");
            assert_eq!(outcome, RenameOutcome::Renamed { oid: before.oid });
            txn.commit().await.unwrap();

            let after = fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
                .await
                .expect("renamed in secondary schema");
            assert_eq!(after.oid, before.oid);
            db.close().await.unwrap();
        }
    }

    #[tokio::test]
    async fn lock_timeout_55p03_on_lock_table_rolls_back_savepoint_and_returns_ok() {
        let (_root, cfg, _guard, db_a) = setup_prior_schema_db().await;
        let db_b = connect_url(&cfg.db_url).await;

        let before = fetch_index_in_mega_cl_schema(&db_a, OLD_INDEX_NAME)
            .await
            .expect("idx_mr_path_link");

        // Session B holds a conflicting lock on mega_cl past the 3s lock_timeout.
        let blocker_txn = db_b.begin().await.unwrap();
        blocker_txn
            .execute_unprepared("LOCK TABLE mega_cl IN ACCESS EXCLUSIVE MODE")
            .await
            .unwrap();

        let txn_a = db_a.begin().await.unwrap();
        let manager = SchemaManager::new(&txn_a);
        let mut hooks = TestHooks {
            // Proves 55P03 occurred on LOCK TABLE, before reaching ALTER INDEX.
            after_reverify_before_alter: Some(Box::new(|| {
                Box::pin(async {
                    panic!("must fail with 55P03 on LOCK TABLE, not proceed to ALTER INDEX");
                })
            })),
            ..TestHooks::default()
        };

        let outcome = rename_mega_cl_index_inner(
            manager.get_connection(),
            OLD_INDEX_NAME,
            NEW_INDEX_NAME,
            DEFAULT_LOCK_TIMEOUT,
            &mut hooks,
        )
        .await
        .expect("55P03 on LOCK TABLE must rollback savepoint and return Ok");

        assert_eq!(
            outcome,
            RenameOutcome::SkippedSavepointSqlstate {
                stage: SavepointStage::LockTable,
                sqlstate: "55P03".to_owned(),
            }
        );

        // Outer migration transaction must remain healthy (not aborted) and commit cleanly.
        let alive = txn_a
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT 1 AS ok",
            ))
            .await
            .expect("transaction must remain healthy after savepoint rollback")
            .unwrap();
        assert_eq!(alive.try_get::<i32>("", "ok").unwrap(), 1);
        txn_a.commit().await.unwrap();

        blocker_txn.rollback().await.unwrap();
        db_b.close().await.unwrap();

        // Index remains untouched with original name and OID.
        let still_old = fetch_index_in_mega_cl_schema(&db_a, OLD_INDEX_NAME)
            .await
            .expect("idx_mr_path_link must remain after lock timeout");
        assert_eq!(still_old.oid, before.oid);
        assert!(
            fetch_index_in_mega_cl_schema(&db_a, NEW_INDEX_NAME)
                .await
                .is_none()
        );

        db_a.close().await.unwrap();
    }

    #[tokio::test]
    async fn non_owner_permission_denied_42501_on_lock_table_rolls_back_and_cleans_role() {
        let (_root, cfg, _guard, db) = setup_prior_schema_db().await;
        let schema_name = fetch_mega_cl_schema_name(&db).await;
        let before = fetch_index_in_mega_cl_schema(&db, OLD_INDEX_NAME)
            .await
            .expect("idx_mr_path_link");

        let role_name = format!(
            "mrcl02_ro_{}_{}",
            std::process::id(),
            uuid::Uuid::new_v4().simple()
        );
        let role_guard =
            RoleCleanupGuard::new(cfg.db_url.clone(), role_name.clone(), schema_name.clone());

        // Revoke PL/pgSQL USAGE from PUBLIC in this isolated test DB so that
        // `emit_notice`'s `DO $$ RAISE NOTICE ... $$` fails with 42501 under
        // the non-owner role; proves the notice savepoint isolates that error
        // and never aborts the outer migration transaction (Codex R1 P1).
        db.execute_unprepared("REVOKE USAGE ON LANGUAGE plpgsql FROM PUBLIC")
            .await
            .unwrap();

        // Create a non-owner role with USAGE on schema + SELECT-only on mega_cl
        // (lacks UPDATE/DELETE/TRUNCATE/MAINTAIN, so LOCK TABLE ... IN SHARE UPDATE
        // EXCLUSIVE MODE fails with SQLSTATE 42501 right on LOCK).
        db.execute_unprepared(&format!(r#"CREATE ROLE "{role_name}" NOLOGIN NOSUPERUSER"#))
            .await
            .unwrap();
        db.execute_unprepared(&format!(
            r#"GRANT USAGE ON SCHEMA "{schema_name}" TO "{role_name}""#
        ))
        .await
        .unwrap();
        db.execute_unprepared(&format!(
            r#"GRANT SELECT ON TABLE "{schema_name}".mega_cl TO "{role_name}""#
        ))
        .await
        .unwrap();

        let txn = db.begin().await.unwrap();
        txn.execute_unprepared(&format!(r#"SET LOCAL ROLE "{role_name}""#))
            .await
            .unwrap();

        // Confirm PL/pgSQL USAGE is genuinely denied for `role_name` so the
        // `emit_notice` savepoint isolation test below cannot go vacuous.
        txn.execute_unprepared("SAVEPOINT probe_plpgsql")
            .await
            .unwrap();
        let probe_err = txn
            .execute_unprepared("DO $$ BEGIN NULL; END $$;")
            .await
            .expect_err("plpgsql DO block must fail with 42501 for role without USAGE");
        assert_eq!(pg_sqlstate(&probe_err).as_deref(), Some("42501"));
        txn.execute_unprepared("ROLLBACK TO SAVEPOINT probe_plpgsql")
            .await
            .unwrap();
        txn.execute_unprepared("RELEASE SAVEPOINT probe_plpgsql")
            .await
            .unwrap();

        let manager = SchemaManager::new(&txn);
        let mut hooks = TestHooks {
            // Proves 42501 occurred on LOCK TABLE, not only on ALTER INDEX.
            after_reverify_before_alter: Some(Box::new(|| {
                Box::pin(async {
                    panic!("must fail with 42501 on LOCK TABLE, not proceed to ALTER INDEX");
                })
            })),
            ..TestHooks::default()
        };

        let outcome = rename_mega_cl_index_inner(
            manager.get_connection(),
            OLD_INDEX_NAME,
            NEW_INDEX_NAME,
            DEFAULT_LOCK_TIMEOUT,
            &mut hooks,
        )
        .await
        .expect("non-owner 42501 on LOCK TABLE must return Ok even without plpgsql USAGE");

        assert_eq!(
            outcome,
            RenameOutcome::SkippedSavepointSqlstate {
                stage: SavepointStage::LockTable,
                sqlstate: "42501".to_owned(),
            }
        );

        // Outer migration transaction remains usable and commits cleanly even
        // though `emit_notice` could not execute PL/pgSQL under `role_name`.
        let alive = txn
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT 1 AS ok",
            ))
            .await
            .expect("txn healthy after 42501 and failed PL/pgSQL notice savepoint rollback")
            .unwrap();
        assert_eq!(alive.try_get::<i32>("", "ok").unwrap(), 1);
        txn.commit().await.unwrap();

        // Also cover the realistic DML non-owner case: grant UPDATE on mega_cl
        // so LOCK TABLE ... IN SHARE UPDATE EXCLUSIVE MODE succeeds, while
        // ALTER INDEX fails with 42501 (must be owner of index).
        db.execute_unprepared(&format!(
            r#"GRANT UPDATE ON TABLE "{schema_name}".mega_cl TO "{role_name}""#
        ))
        .await
        .unwrap();
        let txn_alter = db.begin().await.unwrap();
        txn_alter
            .execute_unprepared(&format!(r#"SET LOCAL ROLE "{role_name}""#))
            .await
            .unwrap();
        let manager_alter = SchemaManager::new(&txn_alter);
        let alter_outcome = rename_mega_cl_index_inner(
            manager_alter.get_connection(),
            OLD_INDEX_NAME,
            NEW_INDEX_NAME,
            DEFAULT_LOCK_TIMEOUT,
            &mut TestHooks::default(),
        )
        .await
        .expect("non-owner DML role 42501 on ALTER INDEX must return Ok");
        assert_eq!(
            alter_outcome,
            RenameOutcome::SkippedSavepointSqlstate {
                stage: SavepointStage::AlterIndex,
                sqlstate: "42501".to_owned(),
            }
        );
        let alive_alter = txn_alter
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT 1 AS ok",
            ))
            .await
            .expect("txn healthy after ALTER INDEX 42501 rollback")
            .unwrap();
        assert_eq!(alive_alter.try_get::<i32>("", "ok").unwrap(), 1);
        txn_alter.commit().await.unwrap();

        // Index untouched.
        let still_old = fetch_index_in_mega_cl_schema(&db, OLD_INDEX_NAME)
            .await
            .expect("idx_mr_path_link must remain after 42501");
        assert_eq!(still_old.oid, before.oid);
        assert!(
            fetch_index_in_mega_cl_schema(&db, NEW_INDEX_NAME)
                .await
                .is_none()
        );

        // Explicit ER-13 role cleanup + assertion that no cluster role leaks.
        role_guard.cleanup_now().await;
        let leftover = db
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT count(*)::bigint AS cnt FROM pg_catalog.pg_roles WHERE rolname = $1",
                vec![Value::String(Some(role_name))],
            ))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(
            leftover.try_get::<i64>("", "cnt").unwrap(),
            0,
            "temporary test role must be dropped cleanly"
        );

        db.close().await.unwrap();
    }

    #[tokio::test]
    async fn source_missing_42p01_on_alter_rolls_back_savepoint_and_returns_ok() {
        let (_root, cfg, _guard, db_a) = setup_prior_schema_db().await;
        let schema_name = fetch_mega_cl_schema_name(&db_a).await;
        let before = fetch_index_in_mega_cl_schema(&db_a, OLD_INDEX_NAME)
            .await
            .expect("idx_mr_path_link");

        let db_b_url = cfg.db_url.clone();
        let schema_for_hook = schema_name.clone();
        let txn_a = db_a.begin().await.unwrap();
        let manager = SchemaManager::new(&txn_a);

        // Right after Session A holds SHARE UPDATE EXCLUSIVE on mega_cl and
        // re-verifies original_oid, Session B renames idx_mr_path_link away
        // (ALTER INDEX RENAME only takes ShareUpdateExclusiveLock on the index,
        // so it commits without blocking on mega_cl's table lock).
        let mut hooks = TestHooks {
            after_reverify_before_alter: Some(Box::new(move || {
                let db_b_url = db_b_url.clone();
                let schema_for_hook = schema_for_hook.clone();
                Box::pin(async move {
                    let db_b = connect_url(&db_b_url).await;
                    db_b.execute_unprepared(&format!(
                        r#"ALTER INDEX "{schema_for_hook}"."{OLD_INDEX_NAME}" RENAME TO idx_mr_path_link_vanished"#
                    ))
                    .await
                    .expect("Session B renames source index away");
                    db_b.close().await.unwrap();
                })
            })),
            ..TestHooks::default()
        };

        let outcome = rename_mega_cl_index_inner(
            manager.get_connection(),
            OLD_INDEX_NAME,
            NEW_INDEX_NAME,
            DEFAULT_LOCK_TIMEOUT,
            &mut hooks,
        )
        .await
        .expect("42P01 on ALTER INDEX must rollback savepoint and return Ok");

        assert_eq!(
            outcome,
            RenameOutcome::SkippedSavepointSqlstate {
                stage: SavepointStage::AlterIndex,
                sqlstate: "42P01".to_owned(),
            }
        );
        txn_a.commit().await.unwrap();

        let moved = fetch_index_by_oid_conn(&db_a, before.oid)
            .await
            .expect("original OID still exists under vanished name");
        assert_eq!(moved.relname, "idx_mr_path_link_vanished");
        assert!(
            fetch_index_in_mega_cl_schema(&db_a, NEW_INDEX_NAME)
                .await
                .is_none()
        );

        db_a.close().await.unwrap();
    }

    #[tokio::test]
    async fn target_name_occupied_42p07_on_alter_rolls_back_savepoint_and_returns_ok() {
        let (_root, cfg, _guard, db_a) = setup_prior_schema_db().await;
        let schema_name = fetch_mega_cl_schema_name(&db_a).await;
        let before = fetch_index_in_mega_cl_schema(&db_a, OLD_INDEX_NAME)
            .await
            .expect("idx_mr_path_link");

        let db_b_url = cfg.db_url.clone();
        let schema_for_hook = schema_name.clone();
        let txn_a = db_a.begin().await.unwrap();
        let manager = SchemaManager::new(&txn_a);

        // Right before Session A runs ALTER INDEX, Session B occupies the
        // target name in mega_cl's schema, forcing PostgreSQL SQLSTATE 42P07.
        let mut hooks = TestHooks {
            after_reverify_before_alter: Some(Box::new(move || {
                let db_b_url = db_b_url.clone();
                let schema_for_hook = schema_for_hook.clone();
                Box::pin(async move {
                    let db_b = connect_url(&db_b_url).await;
                    db_b.execute_unprepared(&format!(
                        r#"CREATE TABLE "{schema_for_hook}"."{NEW_INDEX_NAME}" (id int)"#
                    ))
                    .await
                    .expect("Session B creates conflicting target relation");
                    db_b.close().await.unwrap();
                })
            })),
            ..TestHooks::default()
        };

        let outcome = rename_mega_cl_index_inner(
            manager.get_connection(),
            OLD_INDEX_NAME,
            NEW_INDEX_NAME,
            DEFAULT_LOCK_TIMEOUT,
            &mut hooks,
        )
        .await
        .expect("42P07 on ALTER INDEX must rollback savepoint and return Ok");

        assert_eq!(
            outcome,
            RenameOutcome::SkippedSavepointSqlstate {
                stage: SavepointStage::AlterIndex,
                sqlstate: "42P07".to_owned(),
            }
        );
        txn_a.commit().await.unwrap();

        let still_old = fetch_index_in_mega_cl_schema(&db_a, OLD_INDEX_NAME)
            .await
            .expect("source index must remain intact after 42P07");
        assert_eq!(still_old.oid, before.oid);

        db_a.close().await.unwrap();
    }

    #[tokio::test]
    async fn same_name_oid_swap_during_lock_wait_does_not_rename_replacement() {
        let (_root, cfg, _guard, db_a) = setup_prior_schema_db().await;
        let db_b = connect_url(&cfg.db_url).await;

        let original = fetch_index_in_mega_cl_schema(&db_a, OLD_INDEX_NAME)
            .await
            .expect("original idx_mr_path_link");
        let schema_name = fetch_mega_cl_schema_name(&db_a).await;

        // Session B takes ACCESS EXCLUSIVE on mega_cl so Session A will block
        // on LOCK TABLE after recording `original.oid`.
        let blocker_txn = db_b.begin().await.unwrap();
        blocker_txn
            .execute_unprepared("LOCK TABLE mega_cl IN ACCESS EXCLUSIVE MODE")
            .await
            .unwrap();

        let (pid_tx, pid_rx) = oneshot::channel::<i32>();
        let db_a_url = cfg.db_url.clone();

        let task_a = tokio::spawn(async move {
            let conn_a = connect_url(&db_a_url).await;
            let txn_a = conn_a.begin().await.unwrap();
            let pid_row = txn_a
                .query_one_raw(Statement::from_string(
                    DbBackend::Postgres,
                    "SELECT pg_backend_pid() AS pid",
                ))
                .await
                .unwrap()
                .unwrap();
            let pid: i32 = pid_row.try_get("", "pid").unwrap();
            let _ = pid_tx.send(pid);

            let manager = SchemaManager::new(&txn_a);
            // Use a generous lock_timeout here so heavy CI load never flakes
            // this swap test into 55P03 before Session B finishes swapping.
            let outcome = rename_mega_cl_index_inner(
                manager.get_connection(),
                OLD_INDEX_NAME,
                NEW_INDEX_NAME,
                "30s",
                &mut TestHooks::default(),
            )
            .await
            .expect("OID swap during lock wait must return Ok");
            txn_a.commit().await.unwrap();
            conn_a.close().await.unwrap();
            outcome
        });

        let session_a_pid = pid_rx.await.expect("receive Session A backend pid");

        // Wait until Session A specifically is blocked on mega_cl's lock inside SAVEPOINT.
        let mut waiting_observed = false;
        for _ in 0..200 {
            let row = blocker_txn
                .query_one_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    "SELECT count(*)::bigint AS waiters \
                     FROM pg_catalog.pg_locks l \
                     JOIN pg_catalog.pg_class c ON c.oid = l.relation \
                     JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace \
                     WHERE n.nspname = $1 \
                       AND l.pid = $2 \
                       AND c.relname = 'mega_cl' \
                       AND l.mode = 'ShareUpdateExclusiveLock' \
                       AND l.granted = false",
                    vec![
                        Value::String(Some(schema_name.clone())),
                        Value::Int(Some(session_a_pid)),
                    ],
                ))
                .await
                .unwrap()
                .unwrap();
            if row.try_get::<i64>("", "waiters").unwrap() >= 1 {
                waiting_observed = true;
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert!(
            waiting_observed,
            "Session A (pid={session_a_pid}) must be observed waiting on LOCK TABLE mega_cl before swap"
        );

        // While Session A is waiting for the lock, Session B replaces
        // idx_mr_path_link with a brand-new OID under the exact same name!
        blocker_txn
            .execute_unprepared(&format!(r#"DROP INDEX "{schema_name}"."{OLD_INDEX_NAME}""#))
            .await
            .unwrap();
        blocker_txn
            .execute_unprepared(&format!(
                r#"CREATE UNIQUE INDEX "{OLD_INDEX_NAME}" ON "{schema_name}".mega_cl (path, link)"#
            ))
            .await
            .unwrap();
        blocker_txn.commit().await.unwrap();
        db_b.close().await.unwrap();

        let outcome = task_a.await.expect("Session A task");
        assert_eq!(outcome, RenameOutcome::SkippedOidChangedAfterLock);

        // Replacement OID must NOT have been renamed to idx_mega_cl_path_link.
        assert!(
            fetch_index_in_mega_cl_schema(&db_a, NEW_INDEX_NAME)
                .await
                .is_none(),
            "replacement OID must not be renamed to idx_mega_cl_path_link"
        );
        let replacement = fetch_index_in_mega_cl_schema(&db_a, OLD_INDEX_NAME)
            .await
            .expect("replacement index must retain idx_mr_path_link");
        assert_ne!(
            replacement.oid, original.oid,
            "replacement index must have a distinct OID"
        );

        db_a.close().await.unwrap();
    }

    #[tokio::test]
    async fn same_name_oid_swap_after_reverify_before_alter_rolls_back_and_does_not_rename_replacement()
     {
        let (_root, cfg, _guard, db_a) = setup_prior_schema_db().await;
        let schema_name = fetch_mega_cl_schema_name(&db_a).await;
        let original = fetch_index_in_mega_cl_schema(&db_a, OLD_INDEX_NAME)
            .await
            .expect("original idx_mr_path_link");

        // Second table in the same schema so Session B can create a same-named
        // replacement index while Session A holds SHARE UPDATE EXCLUSIVE on mega_cl.
        db_a.execute_unprepared(&format!(
            r#"CREATE TABLE "{schema_name}".other_cl (path text not null, link text not null)"#
        ))
        .await
        .unwrap();

        let db_b_url = cfg.db_url.clone();
        let schema_for_hook = schema_name.clone();
        let replacement_oid = Arc::new(std::sync::atomic::AtomicI64::new(0));
        let replacement_oid_hook = Arc::clone(&replacement_oid);

        let txn_a = db_a.begin().await.unwrap();
        let manager = SchemaManager::new(&txn_a);

        // After Session A holds SHARE UPDATE EXCLUSIVE on mega_cl and re-verifies
        // `original.oid`, right before Session A executes ALTER INDEX:
        // Session B renames `original.oid` away and creates a replacement index
        // with the exact same name `idx_mr_path_link` on `other_cl`.
        let mut hooks = TestHooks {
            after_reverify_before_alter: Some(Box::new(move || {
                let db_b_url = db_b_url.clone();
                let schema_for_hook = schema_for_hook.clone();
                let replacement_oid_hook = Arc::clone(&replacement_oid_hook);
                Box::pin(async move {
                    let db_b = connect_url(&db_b_url).await;
                    db_b.execute_unprepared(&format!(
                        r#"ALTER INDEX "{schema_for_hook}"."{OLD_INDEX_NAME}" RENAME TO idx_mr_path_link_moved"#
                    ))
                    .await
                    .expect("Session B moves original index");
                    db_b.execute_unprepared(&format!(
                        r#"CREATE UNIQUE INDEX "{OLD_INDEX_NAME}" ON "{schema_for_hook}".other_cl (path, link)"#
                    ))
                    .await
                    .expect("Session B creates replacement same-named index on other_cl");

                    let rep = fetch_index_in_mega_cl_schema(&db_b, OLD_INDEX_NAME)
                        .await
                        .expect("replacement index");
                    replacement_oid_hook.store(rep.oid, Ordering::SeqCst);
                    db_b.close().await.unwrap();
                })
            })),
            ..TestHooks::default()
        };

        let outcome = rename_mega_cl_index_inner(
            manager.get_connection(),
            OLD_INDEX_NAME,
            NEW_INDEX_NAME,
            DEFAULT_LOCK_TIMEOUT,
            &mut hooks,
        )
        .await
        .expect("post-rename OID mismatch must rollback savepoint and return Ok");

        assert_eq!(outcome, RenameOutcome::SkippedPostRenameOidMismatch);
        txn_a.commit().await.unwrap();

        let rep_oid = replacement_oid.load(Ordering::SeqCst);
        assert_ne!(rep_oid, 0);
        assert_ne!(rep_oid, original.oid);

        // Savepoint rollback must have undone the rename of `rep_oid`!
        assert!(
            fetch_index_in_mega_cl_schema(&db_a, NEW_INDEX_NAME)
                .await
                .is_none(),
            "idx_mega_cl_path_link must not exist after savepoint rollback"
        );
        let rep_after = fetch_index_by_oid_conn(&db_a, rep_oid)
            .await
            .expect("replacement OID still exists");
        assert_eq!(
            rep_after.relname, OLD_INDEX_NAME,
            "replacement OID must NOT be renamed to idx_mega_cl_path_link"
        );
        let orig_after = fetch_index_by_oid_conn(&db_a, original.oid)
            .await
            .expect("original OID still exists under moved name");
        assert_eq!(orig_after.relname, "idx_mr_path_link_moved");

        db_a.close().await.unwrap();
    }
}
