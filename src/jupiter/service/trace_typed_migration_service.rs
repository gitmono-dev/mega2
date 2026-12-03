//! `traces storage prepare-indexes`, `begin`, `abort`, and `import`.
//!
//! Keyset indexes use C collation and are built outside a schema migration.
//! Begin captures W0 inside one transaction that moves `legacy` to `importing`.
//! Abort returns `importing` or `ready` to `legacy` and drops this round's evidence.
//! Import copies visible historical objects onto typed rows. Process startup does
//! not call it. Verify pages every visible member and compares it with the typed
//! row. It does not change storage state. The ready gate is the only
//! `importing` to `ready` transition. Record-recovery writes the ready
//! generation's watermarks and the operator receipt; it does not activate.
//!
//! The indexes are built on a pool connection acquired for this command. They
//! are not created inside a schema migration transaction. `CREATE INDEX
//! CONCURRENTLY` leaves an INVALID index behind when it fails; the next run
//! drops only that own INVALID index and builds it again. Any other index is
//! left in place. Legacy `trace_object` and `trace_ref_update` rows are not
//! rewritten.
//!
//! `before_import_page` is the import capacity gate. The six limits come from
//! the caller. The gate does not invent defaults and does not read the
//! admission singleton.

use std::{collections::HashMap, time::Instant};

use sea_orm::{
    ActiveModelTrait, ConnectionTrait, DatabaseConnection, DbBackend, Set, Statement,
    TransactionTrait, sqlx,
};
use sea_orm::sqlx::Row;

use crate::{
    common::errors::MegaError,
    jupiter::{
        service::trace_object_service::{RawReadControl, TraceObjectService, verify_raw_object},
        storage::{
            object_storage::MegaObjectStorageWrapper,
            trace_storage_state_storage::{
                self, JournalWatermarkRow, VisibleWatermarkRow, WatermarkDigest, WatermarkMatch,
                PRODUCTION_TYPED_WRITE_MODE, TypedWriteMode, maintenance_comment,
                maintenance_id_from_comment, validate_maintenance_id,
            },
            trace_typed_storage::{
                HistoricalVerifyError, ImportCapacityLimits, ImportPageDecision, ImportPageGuard,
                ImportPageStop, TYPED_WRITE_BATCH_MAX_BYTES, TYPED_WRITE_BATCH_MAX_OBJECTS,
                instance_write_permits, verify_historical_member,
            },
        },
    },
};

/// `trace_object` keyset. Column order is ADR-TRB-03 `(stream_id, hash_kind, oid)`.
pub const VISIBLE_KEYSET_INDEX: &str = "trace_object_visible_keyset";
/// `trace_ref_update` keyset. Column order is ADR-TRB-03 `(stream_id, ref_sequence)`.
pub const JOURNAL_KEYSET_INDEX: &str = "trace_ref_update_journal_keyset";

/// Session `lock_timeout` applied on the maintenance connection before DDL.
pub const KEYSET_LOCK_TIMEOUT_SECONDS: i64 = 30;
/// Session `statement_timeout` applied on the maintenance connection before DDL.
pub const KEYSET_STATEMENT_TIMEOUT_SECONDS: i64 = 1800;

const VISIBLE_KEYSET_COLUMNS: &str =
    "stream_id COLLATE \"C\", hash_kind COLLATE \"C\", oid COLLATE \"C\"";
const JOURNAL_KEYSET_COLUMNS: &str = "stream_id COLLATE \"C\", ref_sequence";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct KeysetPrepareReport {
    pub backend_pid: i32,
    pub lock_timeout_seconds: i64,
    pub statement_timeout_seconds: i64,
    pub visible_valid: bool,
    pub journal_valid: bool,
}

struct KeysetSpec {
    name: &'static str,
    table: &'static str,
    columns: &'static str,
}

const KEYSETS: [KeysetSpec; 2] = [
    KeysetSpec {
        name: VISIBLE_KEYSET_INDEX,
        table: "trace_object",
        columns: VISIBLE_KEYSET_COLUMNS,
    },
    KeysetSpec {
        name: JOURNAL_KEYSET_INDEX,
        table: "trace_ref_update",
        columns: JOURNAL_KEYSET_COLUMNS,
    },
];

struct ExistingIndex {
    valid: bool,
    indexdef: String,
    table_name: String,
}

/// Stop or allow the next import page. A stop leaves the committed cursor unchanged.
/// `page_bytes` is not compared with the WAL increment limit.
/// A missing object-store free-space reading does not stop the page.
pub async fn before_import_page(
    guard: &mut ImportPageGuard,
    db: &DatabaseConnection,
    limits: &ImportCapacityLimits,
    page_bytes: i64,
    object_store_free_bytes: Option<i64>,
) -> Result<ImportPageDecision, MegaError> {
    guard
        .before_page(db, limits, page_bytes, object_store_free_bytes)
        .await
}

/// Build both keyset indexes on a connection that is not the caller's transaction.
pub async fn prepare_keyset_indexes(
    db: &DatabaseConnection,
) -> Result<KeysetPrepareReport, MegaError> {
    let pool = db.get_postgres_connection_pool().clone();
    let mut connection = pool
        .acquire()
        .await
        .map_err(|error| db_err("acquire keyset connection", error))?;
    connection.close_on_drop();
    let backend_pid: i32 = sqlx::query_scalar("SELECT pg_catalog.pg_backend_pid()")
        .fetch_one(&mut *connection)
        .await
        .map_err(|error| db_err("read keyset backend", error))?;
    let mut guard = TerminateOnDrop {
        pool: pool.clone(),
        pid: Some(backend_pid),
    };
    set_timeout(&mut connection, "lock_timeout", KEYSET_LOCK_TIMEOUT_SECONDS).await?;
    set_timeout(
        &mut connection,
        "statement_timeout",
        KEYSET_STATEMENT_TIMEOUT_SECONDS,
    )
    .await?;
    let lock_timeout_seconds = read_timeout_seconds(&mut connection, "lock_timeout").await?;
    let statement_timeout_seconds =
        read_timeout_seconds(&mut connection, "statement_timeout").await?;
    if !(1..=KEYSET_LOCK_TIMEOUT_SECONDS).contains(&lock_timeout_seconds) {
        return Err(MegaError::Other(format!(
            "lock_timeout {lock_timeout_seconds}s is outside 1..={KEYSET_LOCK_TIMEOUT_SECONDS}"
        )));
    }
    if !(1..=KEYSET_STATEMENT_TIMEOUT_SECONDS).contains(&statement_timeout_seconds) {
        return Err(MegaError::Other(format!(
            "statement_timeout {statement_timeout_seconds}s is outside 1..={KEYSET_STATEMENT_TIMEOUT_SECONDS}"
        )));
    }
    let schema: String = sqlx::query_scalar("SELECT pg_catalog.quote_ident(current_schema())")
        .fetch_one(&mut *connection)
        .await
        .map_err(|error| db_err("resolve keyset schema", error))?;
    for spec in &KEYSETS {
        ensure_keyset(&mut connection, &schema, spec).await?;
    }
    let visible_valid = keyset_is_valid(&mut connection, &KEYSETS[0]).await?;
    let journal_valid = keyset_is_valid(&mut connection, &KEYSETS[1]).await?;
    if !visible_valid || !journal_valid {
        return Err(MegaError::Other(
            "keyset index is missing or not indisvalid after prepare".to_owned(),
        ));
    }
    guard.disarm();
    drop(connection);
    Ok(KeysetPrepareReport {
        backend_pid,
        lock_timeout_seconds,
        statement_timeout_seconds,
        visible_valid,
        journal_valid,
    })
}

fn definition_matches(indexdef: &str, columns: &str) -> bool {
    let normalized = indexdef.replace("pg_catalog.\"C\"", "\"C\"");
    normalized.contains(&format!("({columns})"))
        && normalized.contains("USING btree")
        && !normalized.contains(" WHERE ")
}

async fn set_timeout(
    connection: &mut sqlx::PgConnection,
    name: &str,
    seconds: i64,
) -> Result<(), MegaError> {
    sqlx::query("SELECT pg_catalog.set_config($1, $2, false)")
        .bind(name)
        .bind(format!("{seconds}s"))
        .execute(&mut *connection)
        .await
        .map_err(|error| db_err("set keyset timeout", error))?;
    Ok(())
}

async fn read_timeout_seconds(
    connection: &mut sqlx::PgConnection,
    name: &str,
) -> Result<i64, MegaError> {
    sqlx::query_scalar(
        "SELECT EXTRACT(EPOCH FROM pg_catalog.current_setting($1)::interval)::bigint",
    )
    .bind(name)
    .fetch_one(&mut *connection)
    .await
    .map_err(|error| db_err("read keyset timeout", error))
}

async fn lookup_index(
    connection: &mut sqlx::PgConnection,
    name: &str,
) -> Result<Option<ExistingIndex>, MegaError> {
    let row: Option<(bool, String, String)> = sqlx::query_as(
        "SELECT ix.indisvalid, pg_catalog.pg_get_indexdef(i.oid), c.relname::text
         FROM pg_catalog.pg_class i
         JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
         JOIN pg_catalog.pg_index ix ON ix.indexrelid = i.oid
         JOIN pg_catalog.pg_class c ON c.oid = ix.indrelid
         WHERE n.nspname = pg_catalog.current_schema()
           AND i.relname = $1",
    )
    .bind(name)
    .fetch_optional(&mut *connection)
    .await
    .map_err(|error| db_err("read keyset catalog", error))?;
    Ok(row.map(|(valid, indexdef, table_name)| ExistingIndex {
        valid,
        indexdef,
        table_name,
    }))
}

async fn ensure_keyset(
    connection: &mut sqlx::PgConnection,
    schema: &str,
    spec: &KeysetSpec,
) -> Result<(), MegaError> {
    if let Some(existing) = lookup_index(connection, spec.name).await? {
        if existing.table_name != spec.table {
            return Err(MegaError::Other(format!(
                "keyset index {} is on {}, not {}",
                spec.name, existing.table_name, spec.table
            )));
        }
        if existing.valid {
            if !definition_matches(&existing.indexdef, spec.columns) {
                return Err(MegaError::Other(format!(
                    "keyset index {} is valid with a different definition",
                    spec.name
                )));
            }
            return Ok(());
        }
        // DROP and CREATE cannot share a transaction. Each runs on this
        // autocommit connection, and only the INVALID index of this name.
        sqlx::query(sqlx::AssertSqlSafe(format!(
            "DROP INDEX CONCURRENTLY IF EXISTS {schema}.{}",
            spec.name
        )))
        .execute(&mut *connection)
        .await
        .map_err(|error| db_err("drop own invalid keyset index", error))?;
    }
    sqlx::query(sqlx::AssertSqlSafe(format!(
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS {} ON {schema}.{} ({})",
        spec.name, spec.table, spec.columns
    )))
    .execute(&mut *connection)
    .await
    .map_err(|error| db_err("create keyset index", error))?;
    Ok(())
}

async fn keyset_is_valid(
    connection: &mut sqlx::PgConnection,
    spec: &KeysetSpec,
) -> Result<bool, MegaError> {
    let Some(existing) = lookup_index(connection, spec.name).await? else {
        return Ok(false);
    };
    Ok(existing.valid
        && existing.table_name == spec.table
        && definition_matches(&existing.indexdef, spec.columns))
}

fn db_err(context: &str, error: impl std::fmt::Display) -> MegaError {
    MegaError::Other(format!("{context}: {error}"))
}

/// Share-row-exclusive order for begin and, later, abort. No native root or target lock.
pub(crate) const BEGIN_LOCK_TABLES: [&str; 9] = [
    "trace_stream",
    "trace_checkpoint",
    "trace_object",
    "trace_ref_update",
    "trace_session",
    "trace_resource",
    "trace_code_link",
    "trace_fragment",
    "trace_fragment_membership",
];

const MAINTENANCE_PAGE_ROWS: i64 = 128;

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct BeginReport {
    pub maintenance_id: String,
    pub state: &'static str,
    pub journal_watermark: [u8; 32],
    pub journal_count: i64,
    pub visible_watermark: [u8; 32],
    pub visible_count: i64,
}

struct StreamSeen {
    tip: Option<String>,
    saw_journal: bool,
    last_tip: String,
}

/// Capture W0 and move `legacy` to `importing` in one transaction.
///
/// The caller must already be outside a transaction. A refusal rolls back and
/// leaves the storage state unchanged. This entry does not consult
/// `PRODUCTION_BEGIN_ENABLED`; the CLI gate does.
pub(crate) async fn begin_typed_maintenance(
    db: &DatabaseConnection,
    maintenance_id: &str,
) -> Result<BeginReport, MegaError> {
    validate_maintenance_id(maintenance_id)?;
    let comment = maintenance_comment(maintenance_id)?;
    let pool = db.get_postgres_connection_pool().clone();
    let mut connection = pool
        .acquire()
        .await
        .map_err(|error| db_err("acquire begin connection", error))?;
    connection.close_on_drop();
    let isolation: String =
        sqlx::query_scalar("SELECT pg_catalog.current_setting('default_transaction_isolation')")
            .fetch_one(&mut *connection)
            .await
            .map_err(|error| db_err("read default isolation", error))?;
    if isolation != "read committed" {
        return Err(begin_err(
            "default_transaction_isolation is not read committed",
        ));
    }
    simple_sql(&mut connection, "BEGIN").await?;
    match begin_in_transaction(&mut connection, maintenance_id, &comment).await {
        Ok(report) => {
            if let Err(error) = simple_sql(&mut connection, "COMMIT").await {
                let _ = simple_sql(&mut connection, "ROLLBACK").await;
                return Err(error);
            }
            Ok(report)
        }
        Err(error) => {
            let _ = simple_sql(&mut connection, "ROLLBACK").await;
            Err(error)
        }
    }
}

async fn begin_in_transaction(
    connection: &mut sqlx::PgConnection,
    maintenance_id: &str,
    comment: &str,
) -> Result<BeginReport, MegaError> {
    let session = open_maintenance_locks(connection).await?;
    if session.state != "legacy" {
        return Err(begin_err("storage state is not legacy"));
    }
    if !keyset_is_valid(connection, &KEYSETS[0]).await?
        || !keyset_is_valid(connection, &KEYSETS[1]).await?
    {
        return Err(begin_err("keyset index is missing or not indisvalid"));
    }
    let mut streams = load_streams(connection).await?;
    let journals = load_journals(connection, &mut streams).await?;
    check_stream_tips(&streams)?;
    let visible = load_visible(connection).await?;
    let journal = trace_storage_state_storage::encode_journal_watermark(&journals)?;
    let visible = trace_storage_state_storage::encode_visible_watermark(&visible)?;
    store_importing(connection, &journal, &visible).await?;
    simple_sql(
        connection,
        &format!(
            "COMMENT ON TABLE {schema}.trace_storage_state IS '{comment}'",
            schema = session.schema
        ),
    )
    .await?;
    let stored: Option<String> = sqlx::query_scalar(
        "SELECT pg_catalog.obj_description(to_regclass('trace_storage_state'), 'pg_class')",
    )
    .fetch_one(&mut *connection)
    .await
    .map_err(|error| db_err("read maintenance id", error))?;
    if stored.as_deref() != Some(comment) {
        return Err(begin_err("maintenance id was not stored"));
    }
    Ok(BeginReport {
        maintenance_id: maintenance_id.to_owned(),
        state: "importing",
        journal_watermark: journal.digest,
        journal_count: journal.count,
        visible_watermark: visible.digest,
        visible_count: visible.count,
    })
}

struct MaintenanceSession {
    schema: String,
    state: String,
}

/// Timeouts, then the begin/abort share-row-exclusive order, then the state row.
async fn open_maintenance_locks(
    connection: &mut sqlx::PgConnection,
) -> Result<MaintenanceSession, MegaError> {
    set_local_timeout(connection, "lock_timeout", KEYSET_LOCK_TIMEOUT_SECONDS).await?;
    set_local_timeout(
        connection,
        "statement_timeout",
        KEYSET_STATEMENT_TIMEOUT_SECONDS,
    )
    .await?;
    let lock_timeout_seconds = read_timeout_seconds(connection, "lock_timeout").await?;
    let statement_timeout_seconds = read_timeout_seconds(connection, "statement_timeout").await?;
    if !(1..=KEYSET_LOCK_TIMEOUT_SECONDS).contains(&lock_timeout_seconds) {
        return Err(maintenance_err(
            "lock_timeout is outside the maintenance bound",
        ));
    }
    if !(1..=KEYSET_STATEMENT_TIMEOUT_SECONDS).contains(&statement_timeout_seconds) {
        return Err(maintenance_err(
            "statement_timeout is outside the maintenance bound",
        ));
    }
    let transaction_isolation: String =
        sqlx::query_scalar("SELECT pg_catalog.current_setting('transaction_isolation')")
            .fetch_one(&mut *connection)
            .await
            .map_err(|error| db_err("read transaction isolation", error))?;
    if transaction_isolation != "read committed" {
        return Err(maintenance_err(
            "transaction isolation is not read committed",
        ));
    }
    let schema: String = sqlx::query_scalar("SELECT pg_catalog.quote_ident(current_schema())")
        .fetch_one(&mut *connection)
        .await
        .map_err(|error| db_err("resolve maintenance schema", error))?;
    lock_maintenance_tables(connection, &schema).await?;
    let state: Option<String> =
        sqlx::query_scalar("SELECT state FROM trace_storage_state WHERE singleton FOR UPDATE")
            .fetch_optional(&mut *connection)
            .await
            .map_err(|error| db_err("lock storage state", error))?;
    let Some(state) = state else {
        return Err(maintenance_err("storage state row is missing"));
    };
    Ok(MaintenanceSession { schema, state })
}

async fn lock_maintenance_tables(
    connection: &mut sqlx::PgConnection,
    schema: &str,
) -> Result<(), MegaError> {
    for table in BEGIN_LOCK_TABLES {
        simple_sql(
            connection,
            &format!("LOCK TABLE {schema}.{table} IN SHARE ROW EXCLUSIVE MODE"),
        )
        .await?;
    }
    Ok(())
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct AbortReport {
    pub state: &'static str,
}

/// Return `importing` or `ready` to `legacy` and drop this round's W0, cursors,
/// and recovery row. Typed rows and legacy objects stay.
pub(crate) async fn abort_typed_maintenance(
    db: &DatabaseConnection,
) -> Result<AbortReport, MegaError> {
    let pool = db.get_postgres_connection_pool().clone();
    let mut connection = pool
        .acquire()
        .await
        .map_err(|error| db_err("acquire abort connection", error))?;
    connection.close_on_drop();
    let isolation: String =
        sqlx::query_scalar("SELECT pg_catalog.current_setting('default_transaction_isolation')")
            .fetch_one(&mut *connection)
            .await
            .map_err(|error| db_err("read default isolation", error))?;
    if isolation != "read committed" {
        return Err(abort_err(
            "default_transaction_isolation is not read committed",
        ));
    }
    simple_sql(&mut connection, "BEGIN").await?;
    match abort_in_transaction(&mut connection).await {
        Ok(report) => {
            if let Err(error) = simple_sql(&mut connection, "COMMIT").await {
                let _ = simple_sql(&mut connection, "ROLLBACK").await;
                return Err(error);
            }
            Ok(report)
        }
        Err(error) => {
            let _ = simple_sql(&mut connection, "ROLLBACK").await;
            Err(error)
        }
    }
}

async fn abort_in_transaction(
    connection: &mut sqlx::PgConnection,
) -> Result<AbortReport, MegaError> {
    let session = open_maintenance_locks(connection).await?;
    if session.state != "importing" && session.state != "ready" {
        return Err(abort_err("storage state cannot abort"));
    }
    let comment: Option<String> = sqlx::query_scalar(
        "SELECT pg_catalog.obj_description(to_regclass('trace_storage_state'), 'pg_class')",
    )
    .fetch_one(&mut *connection)
    .await
    .map_err(|error| db_err("read maintenance id", error))?;
    let maintenance_id = maintenance_id_from_comment(comment.as_deref()).map(str::to_owned);
    loop {
        let deleted = sqlx::query(
            "WITH doomed AS (
                 SELECT stream_id, hash_kind, oid
                 FROM trace_typed_import_cursor
                 ORDER BY stream_id COLLATE \"C\", hash_kind COLLATE \"C\", oid COLLATE \"C\"
                 LIMIT $1
             )
             DELETE FROM trace_typed_import_cursor AS cursor
             USING doomed
             WHERE cursor.stream_id = doomed.stream_id
               AND cursor.hash_kind = doomed.hash_kind
               AND cursor.oid = doomed.oid",
        )
        .bind(MAINTENANCE_PAGE_ROWS)
        .execute(&mut *connection)
        .await
        .map_err(|error| db_err("drop import cursors", error))?;
        if deleted.rows_affected() == 0 {
            break;
        }
    }
    if let Some(maintenance_id) = maintenance_id {
        sqlx::query("DELETE FROM trace_typed_recovery WHERE maintenance_id = $1")
            .bind(maintenance_id)
            .execute(&mut *connection)
            .await
            .map_err(|error| db_err("drop recovery record", error))?;
    }
    let updated = sqlx::query(
        "UPDATE trace_storage_state
         SET state = 'legacy',
             journal_watermark = NULL,
             journal_count = NULL,
             visible_watermark = NULL,
             visible_count = NULL
         WHERE singleton AND state IN ('importing', 'ready')",
    )
    .execute(&mut *connection)
    .await
    .map_err(|error| db_err("clear watermark", error))?;
    if updated.rows_affected() != 1 {
        return Err(abort_err("storage state cannot abort"));
    }
    simple_sql(
        connection,
        &format!(
            "COMMENT ON TABLE {schema}.trace_storage_state IS NULL",
            schema = session.schema
        ),
    )
    .await?;
    Ok(AbortReport { state: "legacy" })
}

async fn set_local_timeout(
    connection: &mut sqlx::PgConnection,
    name: &str,
    seconds: i64,
) -> Result<(), MegaError> {
    sqlx::query("SELECT pg_catalog.set_config($1, $2, true)")
        .bind(name)
        .bind(format!("{seconds}s"))
        .execute(&mut *connection)
        .await
        .map_err(|error| db_err("set begin timeout", error))?;
    Ok(())
}

async fn simple_sql(connection: &mut sqlx::PgConnection, sql: &str) -> Result<(), MegaError> {
    // Utility statements (BEGIN, LOCK, COMMENT) are not prepared.
    sqlx::raw_sql(sqlx::AssertSqlSafe(sql.to_owned()))
        .execute(&mut *connection)
        .await
        .map_err(|error| db_err("maintenance statement", error))?;
    Ok(())
}

async fn load_streams(
    connection: &mut sqlx::PgConnection,
) -> Result<HashMap<String, StreamSeen>, MegaError> {
    let mut streams = HashMap::new();
    let mut after = String::new();
    loop {
        let page: Vec<(String, Option<String>)> = sqlx::query_as(
            "SELECT id, tip_oid
             FROM trace_stream
             WHERE id COLLATE \"C\" > $1 COLLATE \"C\"
             ORDER BY id COLLATE \"C\"
             LIMIT $2",
        )
        .bind(&after)
        .bind(MAINTENANCE_PAGE_ROWS)
        .fetch_all(&mut *connection)
        .await
        .map_err(|error| db_err("read trace streams", error))?;
        if page.is_empty() {
            break;
        }
        let last_id = page[page.len() - 1].0.clone();
        let full = page.len() == usize::try_from(MAINTENANCE_PAGE_ROWS).unwrap_or(usize::MAX);
        for (id, tip) in page {
            streams.insert(
                id,
                StreamSeen {
                    tip,
                    saw_journal: false,
                    last_tip: String::new(),
                },
            );
        }
        if !full {
            break;
        }
        after = last_id;
    }
    Ok(streams)
}

async fn load_journals(
    connection: &mut sqlx::PgConnection,
    streams: &mut HashMap<String, StreamSeen>,
) -> Result<Vec<JournalWatermarkRow>, MegaError> {
    let mut journals = Vec::new();
    let mut after_stream = String::new();
    let mut after_sequence = 0_i64;
    let mut current_stream: Option<String> = None;
    let mut expected_sequence = 1_i64;
    loop {
        let page: Vec<(String, Option<String>, i64, String)> = sqlx::query_as(
            "SELECT j.stream_id, s.hash_kind, j.ref_sequence, j.new_tip
             FROM trace_ref_update AS j
             LEFT JOIN trace_stream AS s ON s.id = j.stream_id
             WHERE (j.stream_id COLLATE \"C\", j.ref_sequence) > ($1 COLLATE \"C\", $2)
             ORDER BY j.stream_id COLLATE \"C\", j.ref_sequence
             LIMIT $3",
        )
        .bind(&after_stream)
        .bind(after_sequence)
        .bind(MAINTENANCE_PAGE_ROWS)
        .fetch_all(&mut *connection)
        .await
        .map_err(|error| db_err("read trace journal", error))?;
        if page.is_empty() {
            break;
        }
        let last = page.len() - 1;
        let next_stream = page[last].0.clone();
        let next_sequence = page[last].2;
        let full = page.len() == usize::try_from(MAINTENANCE_PAGE_ROWS).unwrap_or(usize::MAX);
        for (stream_id, hash_kind, sequence, new_tip) in page {
            let Some(hash_kind) = hash_kind else {
                return Err(begin_err("journal stream is missing"));
            };
            if current_stream.as_deref() != Some(stream_id.as_str()) {
                current_stream = Some(stream_id.clone());
                expected_sequence = 1;
            }
            if sequence != expected_sequence {
                return Err(begin_err("journal sequence is not contiguous"));
            }
            expected_sequence = expected_sequence
                .checked_add(1)
                .ok_or_else(|| begin_err("journal sequence is not contiguous"))?;
            let seen = streams
                .get_mut(&stream_id)
                .ok_or_else(|| begin_err("journal stream is missing"))?;
            seen.saw_journal = true;
            seen.last_tip.clone_from(&new_tip);
            journals.push(JournalWatermarkRow {
                stream_id,
                hash_kind,
                ref_sequence: u64::try_from(sequence)
                    .map_err(|_| begin_err("journal sequence is not contiguous"))?,
                new_tip,
            });
        }
        if !full {
            break;
        }
        after_stream = next_stream;
        after_sequence = next_sequence;
    }
    Ok(journals)
}

fn check_stream_tips(streams: &HashMap<String, StreamSeen>) -> Result<(), MegaError> {
    for stream in streams.values() {
        let tip_empty = stream.tip.as_deref().unwrap_or("").is_empty();
        if !stream.saw_journal {
            if !tip_empty {
                return Err(begin_err("empty stream has a tip"));
            }
            continue;
        }
        if stream.tip.as_deref() != Some(stream.last_tip.as_str()) {
            return Err(begin_err("journal tip does not match the stream tip"));
        }
    }
    Ok(())
}

async fn load_visible(
    connection: &mut sqlx::PgConnection,
) -> Result<Vec<VisibleWatermarkRow>, MegaError> {
    let mut visible = Vec::new();
    let mut after_stream = String::new();
    let mut after_kind = String::new();
    let mut after_oid = String::new();
    loop {
        let page: Vec<(String, String, String)> = sqlx::query_as(
            "SELECT stream_id, hash_kind, oid
             FROM trace_object
             WHERE visible
               AND (stream_id COLLATE \"C\", hash_kind COLLATE \"C\", oid COLLATE \"C\")
                   > ($1 COLLATE \"C\", $2 COLLATE \"C\", $3 COLLATE \"C\")
             ORDER BY stream_id COLLATE \"C\", hash_kind COLLATE \"C\", oid COLLATE \"C\"
             LIMIT $4",
        )
        .bind(&after_stream)
        .bind(&after_kind)
        .bind(&after_oid)
        .bind(MAINTENANCE_PAGE_ROWS)
        .fetch_all(&mut *connection)
        .await
        .map_err(|error| db_err("read visible objects", error))?;
        if page.is_empty() {
            break;
        }
        let last = page.len() - 1;
        let next_stream = page[last].0.clone();
        let next_kind = page[last].1.clone();
        let next_oid = page[last].2.clone();
        let full = page.len() == usize::try_from(MAINTENANCE_PAGE_ROWS).unwrap_or(usize::MAX);
        for (stream_id, hash_kind, oid) in page {
            visible.push(VisibleWatermarkRow {
                stream_id,
                hash_kind,
                oid,
            });
        }
        if !full {
            break;
        }
        after_stream = next_stream;
        after_kind = next_kind;
        after_oid = next_oid;
    }
    Ok(visible)
}

async fn store_importing(
    connection: &mut sqlx::PgConnection,
    journal: &WatermarkDigest,
    visible: &WatermarkDigest,
) -> Result<(), MegaError> {
    let updated = sqlx::query(
        "UPDATE trace_storage_state
         SET state = 'importing',
             journal_watermark = $1,
             journal_count = $2,
             visible_watermark = $3,
             visible_count = $4
         WHERE singleton AND state = 'legacy'",
    )
    .bind(journal.digest.as_slice())
    .bind(journal.count)
    .bind(visible.digest.as_slice())
    .bind(visible.count)
    .execute(&mut *connection)
    .await
    .map_err(|error| db_err("store importing watermark", error))?;
    if updated.rows_affected() != 1 {
        return Err(begin_err("storage state is not legacy"));
    }
    Ok(())
}

fn begin_err(message: &str) -> MegaError {
    MegaError::Other(format!("traces storage begin: {message}"))
}

fn abort_err(message: &str) -> MegaError {
    MegaError::Other(format!("traces storage abort: {message}"))
}

fn maintenance_err(message: &str) -> MegaError {
    MegaError::Other(format!("traces storage maintenance: {message}"))
}

fn import_err(message: impl std::fmt::Display) -> MegaError {
    MegaError::Other(format!("traces storage import: {message}"))
}

fn verify_err(message: impl std::fmt::Display) -> MegaError {
    MegaError::Other(format!("traces storage verify: {message}"))
}

fn ready_err(message: impl std::fmt::Display) -> MegaError {
    MegaError::Other(format!("traces storage ready: {message}"))
}

fn recovery_err(message: impl std::fmt::Display) -> MegaError {
    MegaError::Other(format!("traces storage record-recovery: {message}"))
}

/// One success row written for the current ready generation.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecoveryRecord {
    pub maintenance_id: String,
    pub db_backup_digest: [u8; 32],
    pub object_backup_digest: [u8; 32],
    pub recovery_result: &'static str,
    pub journal_watermark: [u8; 32],
    pub journal_count: i64,
    pub visible_watermark: [u8; 32],
    pub visible_count: i64,
}

pub(crate) struct RecoveryInput<'a> {
    pub maintenance_id: &'a str,
    pub evidence: &'a [u8],
    pub source_digest: &'a [u8; 32],
    pub db_backup_digest: &'a [u8; 32],
    pub object_backup_digest: &'a [u8; 32],
}

/// Record the operator receipt for the ready generation.
///
/// The evidence bytes must hash to `source_digest` and must state a continuous
/// archive or point-in-time recovery, an RPO, and one restore drill. The row
/// copies this generation's watermarks. Storage state stays where it was.
pub(crate) async fn record_typed_recovery(
    db: &DatabaseConnection,
    input: RecoveryInput<'_>,
) -> Result<RecoveryRecord, MegaError> {
    validate_maintenance_id(input.maintenance_id)?;
    if input.evidence.len() > trace_storage_state_storage::RECOVERY_EVIDENCE_MAX_BYTES {
        return Err(recovery_err("evidence is larger than the receipt bound"));
    }
    if trace_storage_state_storage::evidence_digest(input.evidence) != *input.source_digest {
        return Err(recovery_err(
            "evidence digest does not match the source digest",
        ));
    }
    match trace_storage_state_storage::recovery_receipt(input.evidence) {
        trace_storage_state_storage::RecoveryReceipt::Ok => {}
        trace_storage_state_storage::RecoveryReceipt::NotUtf8 => {
            return Err(recovery_err("evidence is not utf-8"));
        }
        trace_storage_state_storage::RecoveryReceipt::MissingArchive => {
            return Err(recovery_err(
                "evidence lacks a continuous archive or point-in-time recovery",
            ));
        }
        trace_storage_state_storage::RecoveryReceipt::MissingRpo => {
            return Err(recovery_err("evidence lacks an rpo"));
        }
        trace_storage_state_storage::RecoveryReceipt::MissingDrill => {
            return Err(recovery_err("evidence lacks a restore drill"));
        }
    }
    let pool = db.get_postgres_connection_pool().clone();
    let mut connection = pool
        .acquire()
        .await
        .map_err(|error| db_err("acquire recovery connection", error))?;
    connection.close_on_drop();
    let isolation: String =
        sqlx::query_scalar("SELECT pg_catalog.current_setting('default_transaction_isolation')")
            .fetch_one(&mut *connection)
            .await
            .map_err(|error| db_err("read default isolation", error))?;
    if isolation != "read committed" {
        return Err(recovery_err(
            "default_transaction_isolation is not read committed",
        ));
    }
    simple_sql(&mut connection, "BEGIN").await?;
    match recovery_in_transaction(&mut connection, &input).await {
        Ok(record) => {
            if let Err(error) = simple_sql(&mut connection, "COMMIT").await {
                let _ = simple_sql(&mut connection, "ROLLBACK").await;
                return Err(error);
            }
            Ok(record)
        }
        Err(error) => {
            let _ = simple_sql(&mut connection, "ROLLBACK").await;
            Err(error)
        }
    }
}

async fn recovery_in_transaction(
    connection: &mut sqlx::PgConnection,
    input: &RecoveryInput<'_>,
) -> Result<RecoveryRecord, MegaError> {
    let session = open_maintenance_locks(connection).await?;
    if session.state != "ready" {
        return Err(recovery_err("storage state is not ready"));
    }
    let comment: Option<String> = sqlx::query_scalar(
        "SELECT pg_catalog.obj_description(to_regclass('trace_storage_state'), 'pg_class')",
    )
    .fetch_one(&mut *connection)
    .await
    .map_err(|error| db_err("read maintenance id", error))?;
    let stored_id = maintenance_id_from_comment(comment.as_deref())
        .ok_or_else(|| recovery_err("maintenance id does not match this generation"))?;
    if stored_id != input.maintenance_id {
        return Err(recovery_err(
            "maintenance id does not match this generation",
        ));
    }
    let stored = read_stored_on(connection, false).await?;
    let journal = digest_column(stored.journal, "journal watermark")?;
    let visible = digest_column(stored.visible, "visible watermark")?;
    let journal_count = stored
        .journal_count
        .ok_or_else(|| recovery_err("journal watermark is missing"))?;
    let visible_count = stored
        .visible_count
        .ok_or_else(|| recovery_err("visible watermark is missing"))?;
    if !trace_storage_state_storage::watermark_pair_ok(&journal, journal_count)
        || !trace_storage_state_storage::watermark_pair_ok(&visible, visible_count)
    {
        return Err(recovery_err("maintenance watermark is missing"));
    }
    let inserted = sqlx::query(
        "INSERT INTO trace_typed_recovery (
            maintenance_id, db_backup_digest, object_backup_digest, recovery_result,
            journal_watermark, journal_count, visible_watermark, visible_count
         ) VALUES ($1, $2, $3, 'success', $4, $5, $6, $7)",
    )
    .bind(input.maintenance_id)
    .bind(input.db_backup_digest.as_slice())
    .bind(input.object_backup_digest.as_slice())
    .bind(journal.as_slice())
    .bind(journal_count)
    .bind(visible.as_slice())
    .bind(visible_count)
    .execute(&mut *connection)
    .await
    .map_err(recovery_write_err)?;
    if inserted.rows_affected() != 1 {
        return Err(recovery_err("recovery record was not written"));
    }
    Ok(RecoveryRecord {
        maintenance_id: input.maintenance_id.to_owned(),
        db_backup_digest: *input.db_backup_digest,
        object_backup_digest: *input.object_backup_digest,
        recovery_result: "success",
        journal_watermark: journal,
        journal_count,
        visible_watermark: visible,
        visible_count,
    })
}

fn digest_column(bytes: Option<Vec<u8>>, name: &str) -> Result<[u8; 32], MegaError> {
    let Some(bytes) = bytes else {
        return Err(recovery_err(format!("{name} is missing")));
    };
    bytes
        .try_into()
        .map_err(|_| recovery_err(format!("{name} is missing")))
}

fn recovery_write_err(error: sqlx::Error) -> MegaError {
    if error
        .as_database_error()
        .and_then(|db| db.code())
        .as_deref()
        == Some("23505")
    {
        return recovery_err("maintenance id is already recorded");
    }
    recovery_err("recovery record was not written")
}

fn verify_from_import(error: MegaError) -> MegaError {
    let text = error.to_string();
    let detail = text
        .split("traces storage import: ")
        .nth(1)
        .unwrap_or("watermark check failed");
    verify_err(detail)
}

/// Why this import stopped. The committed cursor does not move on a stop.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ImportStop {
    Capacity(ImportPageStop),
    Corrupt,
    Tag,
    MissingObject,
}

/// Objects whose typed rows and cursor rows committed in this invocation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ImportReport {
    pub committed_objects: u64,
    pub stop: Option<ImportStop>,
}

/// Normalized visible set after every member matched its typed row.
///
/// `read_only` records that the caller asked not to move storage. This
/// function does not change storage state in either mode.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VerifyReport {
    pub visible_watermark: [u8; 32],
    pub visible_count: i64,
    pub read_only: bool,
}

struct ImportReadControl {
    deadline: Instant,
}

impl RawReadControl for ImportReadControl {
    fn check(&self) -> Result<(), MegaError> {
        if Instant::now() >= self.deadline {
            Err(MegaError::Traces(
                crate::common::errors::TracesError::QueryTimeout,
            ))
        } else {
            Ok(())
        }
    }

    async fn checkpoint(&self) -> Result<(), MegaError> {
        self.check()
    }

    async fn run<T: Send>(
        &self,
        future: impl std::future::Future<Output = Result<T, MegaError>> + Send,
    ) -> Result<T, MegaError> {
        self.check()?;
        future.await
    }
}

struct PageObject {
    stream_id: String,
    hash_kind: String,
    oid: String,
    object_type: String,
    raw: Vec<u8>,
}

enum BuiltPage {
    Ready(Vec<PageObject>),
    Stop(ImportStop),
}

enum PageOutcome {
    Committed(u64),
    Stop(ImportStop),
}

const NEXT_VISIBLE_SQL: &str = "SELECT stream_id, hash_kind, oid \
     FROM trace_object \
     WHERE visible = true \
       AND NOT EXISTS ( \
           SELECT 1 FROM trace_typed_import_cursor AS cursor \
           WHERE cursor.stream_id COLLATE \"C\" = trace_object.stream_id COLLATE \"C\" \
             AND cursor.hash_kind COLLATE \"C\" = trace_object.hash_kind COLLATE \"C\" \
             AND cursor.oid COLLATE \"C\" = trace_object.oid COLLATE \"C\") \
     ORDER BY stream_id COLLATE \"C\", hash_kind COLLATE \"C\", oid COLLATE \"C\" \
     LIMIT $1";

const VERIFY_VISIBLE_FIRST_SQL: &str = "SELECT stream_id, hash_kind, oid \
     FROM trace_object \
     WHERE visible = true \
     ORDER BY stream_id COLLATE \"C\", hash_kind COLLATE \"C\", oid COLLATE \"C\" \
     LIMIT $1";

const VERIFY_VISIBLE_AFTER_SQL: &str = "SELECT stream_id, hash_kind, oid \
     FROM trace_object \
     WHERE visible = true \
       AND ( \
            stream_id COLLATE \"C\" > $2 \
            OR (stream_id COLLATE \"C\" = $2 AND hash_kind COLLATE \"C\" > $3) \
            OR ( \
                 stream_id COLLATE \"C\" = $2 \
                 AND hash_kind COLLATE \"C\" = $3 \
                 AND oid COLLATE \"C\" > $4 \
            ) \
       ) \
     ORDER BY stream_id COLLATE \"C\", hash_kind COLLATE \"C\", oid COLLATE \"C\" \
     LIMIT $1";

/// Import visible historical objects from the committed cursor.
///
/// Each page takes one TRB-16 import permit and drops it when the page
/// finishes, fails, or is cancelled. Typed rows and the cursor rows for that
/// page commit in one transaction. Membership and `visible` are not updated.
/// A capacity stop, a corrupt object, a tag, a missing old key, or a W0 change
/// leaves the committed cursor where it was.
pub(crate) async fn import_visible_history(
    db: &DatabaseConnection,
    store: &MegaObjectStorageWrapper,
    limits: &ImportCapacityLimits,
    deadline: Instant,
) -> Result<ImportReport, MegaError> {
    let service = TraceObjectService::new(store.clone());
    let mut guard = ImportPageGuard::new();
    let mut committed_objects = 0_u64;
    loop {
        require_current_watermark(db, &["importing"]).await?;
        let keys = next_visible_keys(db).await?;
        if keys.is_empty() {
            return Ok(ImportReport {
                committed_objects,
                stop: None,
            });
        }
        let outcome = instance_write_permits()
            .with_import_permit(deadline, || {
                import_one_page(db, &service, &mut guard, limits, &keys, deadline)
            })
            .await?;
        match outcome {
            PageOutcome::Committed(count) => committed_objects += count,
            PageOutcome::Stop(stop) => {
                return Ok(ImportReport {
                    committed_objects,
                    stop: Some(stop),
                });
            }
        }
    }
}

async fn import_one_page(
    db: &DatabaseConnection,
    service: &TraceObjectService,
    guard: &mut ImportPageGuard,
    limits: &ImportCapacityLimits,
    keys: &[(String, String, String)],
    deadline: Instant,
) -> Result<PageOutcome, MegaError> {
    let built = build_page(service, keys, deadline).await?;
    let page = match built {
        BuiltPage::Stop(stop) => return Ok(PageOutcome::Stop(stop)),
        BuiltPage::Ready(page) => page,
    };
    let page_bytes = i64::try_from(page.iter().map(|object| object.raw.len()).sum::<usize>())
        .map_err(|_| import_err("page is larger than i64"))?;
    let decision = before_import_page(guard, db, limits, page_bytes, None).await?;
    if let ImportPageDecision::Stop(stop) = decision {
        return Ok(PageOutcome::Stop(ImportStop::Capacity(stop)));
    }
    commit_page(db, service, &page, deadline).await?;
    Ok(PageOutcome::Committed(
        u64::try_from(page.len()).unwrap_or(u64::MAX),
    ))
}

async fn build_page(
    service: &TraceObjectService,
    keys: &[(String, String, String)],
    deadline: Instant,
) -> Result<BuiltPage, MegaError> {
    let control = ImportReadControl { deadline };
    let mut page = Vec::new();
    let mut page_bytes = 0_u64;
    for (stream_id, hash_kind, oid) in keys {
        control.check()?;
        let raw = service.get_raw(stream_id, hash_kind, oid).await?;
        let Some(raw) = raw else {
            if page_is_full(page.len(), page_bytes, 0) {
                break;
            }
            return Ok(BuiltPage::Stop(ImportStop::MissingObject));
        };
        let next_len = u64::try_from(raw.len()).unwrap_or(u64::MAX);
        if page_is_full(page.len(), page_bytes, next_len) {
            break;
        }
        let verified = match verify_raw_object(hash_kind, oid, raw, &control).await {
            Ok(verified) => verified,
            Err(MegaError::Traces(crate::common::errors::TracesError::ObjectIntegrity)) => {
                return Ok(BuiltPage::Stop(ImportStop::Corrupt));
            }
            Err(error) => return Err(error),
        };
        if verified.object_type().as_str() == "tag" {
            return Ok(BuiltPage::Stop(ImportStop::Tag));
        }
        let object_type = verified.object_type().as_str().to_owned();
        let raw = verified.into_bytes();
        let raw_len = u64::try_from(raw.len()).unwrap_or(u64::MAX);
        page_bytes = page_bytes.saturating_add(raw_len);
        page.push(PageObject {
            stream_id: stream_id.clone(),
            hash_kind: hash_kind.clone(),
            oid: oid.clone(),
            object_type,
            raw,
        });
        if raw_len > TYPED_WRITE_BATCH_MAX_BYTES {
            break;
        }
    }
    if page.is_empty() {
        return Err(import_err("import page is empty"));
    }
    Ok(BuiltPage::Ready(page))
}

fn page_is_full(page_len: usize, page_bytes: u64, next_len: u64) -> bool {
    if page_len == 0 {
        return false;
    }
    if next_len > TYPED_WRITE_BATCH_MAX_BYTES {
        return true;
    }
    page_len == TYPED_WRITE_BATCH_MAX_OBJECTS
        || page_bytes.saturating_add(next_len) > TYPED_WRITE_BATCH_MAX_BYTES
}

async fn commit_page(
    db: &DatabaseConnection,
    service: &TraceObjectService,
    page: &[PageObject],
    deadline: Instant,
) -> Result<(), MegaError> {
    let (journal, visible) = require_current_watermark(db, &["importing"]).await?;
    let txn = db.begin().await.map_err(MegaError::Db)?;
    let committed = async {
        let stored = read_stored_watermark(&txn, true).await?;
        if !watermark_matches(&stored, &journal, &visible, &["importing"]) {
            return Err(import_err("watermark changed; run begin again"));
        }
        for object in page {
            service
                .write_typed_object(
                    &txn,
                    &object.stream_id,
                    &object.hash_kind,
                    &object.object_type,
                    &object.raw,
                    deadline,
                )
                .await?;
            crate::callisto::trace_typed_import_cursor::ActiveModel {
                stream_id: Set(object.stream_id.clone()),
                hash_kind: Set(object.hash_kind.clone()),
                oid: Set(object.oid.clone()),
            }
            .insert(&txn)
            .await
            .map_err(MegaError::Db)?;
        }
        Ok(())
    }
    .await;
    match committed {
        Ok(()) => txn.commit().await.map_err(MegaError::Db),
        Err(error) => {
            let _ = txn.rollback().await;
            Err(error)
        }
    }
}

async fn next_visible_keys(
    db: &DatabaseConnection,
) -> Result<Vec<(String, String, String)>, MegaError> {
    let limit = i64::try_from(TYPED_WRITE_BATCH_MAX_OBJECTS).unwrap_or(i64::MAX);
    let rows = db
        .query_all_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            NEXT_VISIBLE_SQL,
            [sea_orm::Value::from(limit)],
        ))
        .await
        .map_err(MegaError::Db)?;
    rows.into_iter()
        .map(|row| {
            Ok((
                row.try_get("", "stream_id").map_err(MegaError::Db)?,
                row.try_get("", "hash_kind").map_err(MegaError::Db)?,
                row.try_get("", "oid").map_err(MegaError::Db)?,
            ))
        })
        .collect()
}

/// Page every visible member and compare it with the typed row.
///
/// An empty inventory is accepted only when the stored visible count is zero.
/// This function does not write storage state. `read_only` on `ready` repeats
/// the comparison. A non-read-only call on `ready` or `active` is rejected.
/// `ready_typed_history` is what moves `importing` to `ready`.
pub(crate) async fn verify_visible_history(
    db: &DatabaseConnection,
    store: &MegaObjectStorageWrapper,
    read_only: bool,
    deadline: Instant,
) -> Result<VerifyReport, MegaError> {
    let service = TraceObjectService::new(store.clone());
    let control = ImportReadControl { deadline };
    let peeked = read_stored_watermark(db, false)
        .await
        .map_err(verify_from_import)?;
    if !read_only && matches!(peeked.state.as_str(), "ready" | "active") {
        return Err(verify_err(
            "non-read-only verify rejects this storage state",
        ));
    }
    let allowed: &[&str] = if read_only {
        &["importing", "ready"]
    } else {
        &["importing"]
    };
    let (_journal, visible) = require_current_watermark(db, allowed)
        .await
        .map_err(verify_from_import)?;
    let mut after: Option<(String, String, String)> = None;
    let mut checked = 0_i64;
    loop {
        control.check()?;
        let page = next_verify_page(db, after.as_ref()).await?;
        if page.is_empty() {
            break;
        }
        for (stream_id, hash_kind, oid) in &page {
            control.check()?;
            check_visible_member(&service, &control, db, stream_id, hash_kind, oid).await?;
            checked = checked
                .checked_add(1)
                .ok_or_else(|| verify_err("visible count overflow"))?;
        }
        after = page.last().cloned();
        if page.len() < TYPED_WRITE_BATCH_MAX_OBJECTS {
            break;
        }
    }
    let (_journal_end, visible_end) = require_current_watermark(db, allowed)
        .await
        .map_err(verify_from_import)?;
    if visible_end.digest != visible.digest || visible_end.count != visible.count {
        return Err(verify_err("watermark changed; run begin again"));
    }
    if checked == 0 {
        if visible.count != 0
            || !trace_storage_state_storage::watermark_pair_ok(&visible.digest, visible.count)
        {
            return Err(verify_err("empty inventory requires a zero source count"));
        }
    } else if checked != visible.count {
        return Err(verify_err("verified count does not match the source count"));
    }
    Ok(VerifyReport {
        visible_watermark: visible.digest,
        visible_count: visible.count,
        read_only,
    })
}

/// Normalized W0 after the locked recheck moves `importing` to `ready`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ReadyReport {
    pub state: &'static str,
    pub journal_watermark: [u8; 32],
    pub journal_count: i64,
    pub visible_watermark: [u8; 32],
    pub visible_count: i64,
}

/// Compare history, then under the maintenance locks require W0 and the
/// verify result before one transaction moves `importing` to `ready`.
///
/// The historical pages run before the locks. A mismatch rolls back and
/// leaves the stored state at `importing`.
pub(crate) async fn ready_typed_history(
    db: &DatabaseConnection,
    store: &MegaObjectStorageWrapper,
    deadline: Instant,
) -> Result<ReadyReport, MegaError> {
    let verified = verify_visible_history(db, store, false, deadline).await?;
    commit_ready(db, &verified).await
}

pub(crate) async fn commit_ready(
    db: &DatabaseConnection,
    verified: &VerifyReport,
) -> Result<ReadyReport, MegaError> {
    if verified.read_only {
        return Err(ready_err("verify report is read-only"));
    }
    let pool = db.get_postgres_connection_pool().clone();
    let mut connection = pool
        .acquire()
        .await
        .map_err(|error| db_err("acquire ready connection", error))?;
    connection.close_on_drop();
    let isolation: String =
        sqlx::query_scalar("SELECT pg_catalog.current_setting('default_transaction_isolation')")
            .fetch_one(&mut *connection)
            .await
            .map_err(|error| db_err("read default isolation", error))?;
    if isolation != "read committed" {
        return Err(ready_err(
            "default_transaction_isolation is not read committed",
        ));
    }
    simple_sql(&mut connection, "BEGIN").await?;
    match ready_in_transaction(&mut connection, verified).await {
        Ok(report) => {
            if let Err(error) = simple_sql(&mut connection, "COMMIT").await {
                let _ = simple_sql(&mut connection, "ROLLBACK").await;
                return Err(error);
            }
            Ok(report)
        }
        Err(error) => {
            let _ = simple_sql(&mut connection, "ROLLBACK").await;
            Err(error)
        }
    }
}

async fn ready_in_transaction(
    connection: &mut sqlx::PgConnection,
    verified: &VerifyReport,
) -> Result<ReadyReport, MegaError> {
    let session = open_maintenance_locks(connection).await?;
    if session.state != "importing" {
        return Err(ready_err("only importing storage can enter ready"));
    }
    let mut streams = load_streams(connection).await?;
    let journals = load_journals(connection, &mut streams).await?;
    check_stream_tips(&streams)?;
    let visible_rows = load_visible(connection).await?;
    let journal = trace_storage_state_storage::encode_journal_watermark(&journals)?;
    let visible = trace_storage_state_storage::encode_visible_watermark(&visible_rows)?;
    let stored = read_stored_on(connection, false).await?;
    match trace_storage_state_storage::match_stored_watermark(
        stored.journal.as_deref(),
        stored.journal_count,
        &journal,
    ) {
        WatermarkMatch::Match => {}
        WatermarkMatch::Digest => {
            return Err(ready_err("journal watermark does not match W0"));
        }
        WatermarkMatch::Count => return Err(ready_err("journal count does not match W0")),
    }
    match trace_storage_state_storage::match_stored_watermark(
        stored.visible.as_deref(),
        stored.visible_count,
        &visible,
    ) {
        WatermarkMatch::Match => {}
        WatermarkMatch::Digest => {
            return Err(ready_err("visible watermark does not match W0"));
        }
        WatermarkMatch::Count => return Err(ready_err("visible count does not match W0")),
    }
    match trace_storage_state_storage::match_stored_watermark(
        Some(verified.visible_watermark.as_slice()),
        Some(verified.visible_count),
        &visible,
    ) {
        WatermarkMatch::Match => {}
        WatermarkMatch::Digest => {
            return Err(ready_err(
                "visible watermark does not match the verify result",
            ));
        }
        WatermarkMatch::Count => {
            return Err(ready_err("visible count does not match the verify result"));
        }
    }
    let updated = sqlx::query(
        "UPDATE trace_storage_state
         SET state = 'ready'
         WHERE singleton AND state = 'importing'",
    )
    .execute(&mut *connection)
    .await
    .map_err(|error| db_err("store ready state", error))?;
    if updated.rows_affected() != 1 {
        return Err(ready_err("only importing storage can enter ready"));
    }
    Ok(ReadyReport {
        state: "ready",
        journal_watermark: journal.digest,
        journal_count: journal.count,
        visible_watermark: visible.digest,
        visible_count: visible.count,
    })
}

/// Active read-only verification result. Orphans are grouped by stream.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ActiveVerifyReport {
    pub visible_watermark: [u8; 32],
    pub visible_count: i64,
    pub orphan_groups: Vec<(String, i64)>,
}

/// Verify every visible member from the active model: commit and tree bytes
/// come from the typed row, and a blob body comes from this stream's object
/// key with its witness size and object id checked. New commit and tree rows
/// do not need an old key. `expected` is the sealed visible digest recorded
/// for the recovery replica.
/// Current storage state text. A read-only probe used by the verify command.
pub(crate) async fn current_storage_state(db: &DatabaseConnection) -> Result<String, MegaError> {
    Ok(read_stored_watermark(db, false).await?.state)
}

pub(crate) async fn verify_active_visible(
    db: &DatabaseConnection,
    store: &MegaObjectStorageWrapper,
    expected: Option<(&[u8; 32], i64)>,
    read_only: bool,
    deadline: Instant,
) -> Result<ActiveVerifyReport, MegaError> {
    if !read_only {
        return Err(active_verify_err(
            "non-read-only verify is not allowed on active storage",
        ));
    }
    let state = read_stored_watermark(db, false).await?;
    if state.state != "active" {
        return Err(active_verify_err("active verify requires active storage"));
    }
    let service = TraceObjectService::new(store.clone());
    let control = ImportReadControl { deadline };
    let mut after: Option<(String, String, String)> = None;
    let mut visible_rows = Vec::new();
    loop {
        control.check()?;
        let page = next_verify_page(db, after.as_ref()).await?;
        if page.is_empty() {
            break;
        }
        for (stream_id, hash_kind, oid) in &page {
            control.check()?;
            verify_active_member(&service, &control, db, stream_id, hash_kind, oid).await?;
            visible_rows.push(VisibleWatermarkRow {
                stream_id: stream_id.clone(),
                hash_kind: hash_kind.clone(),
                oid: oid.clone(),
            });
        }
        after = page.last().cloned();
        if page.len() < TYPED_WRITE_BATCH_MAX_OBJECTS {
            break;
        }
    }
    let visible = trace_storage_state_storage::encode_visible_watermark(&visible_rows)?;
    if let Some((digest, count)) = expected
        && (digest != &visible.digest || count != visible.count)
    {
        return Err(active_verify_err(
            "recovery replica sealed visible digest does not match the backup",
        ));
    }
    let orphan_groups = orphan_blob_groups(db).await?;
    Ok(ActiveVerifyReport {
        visible_watermark: visible.digest,
        visible_count: visible.count,
        orphan_groups,
    })
}

async fn verify_active_member(
    service: &TraceObjectService,
    control: &ImportReadControl,
    db: &DatabaseConnection,
    stream_id: &str,
    hash_kind: &str,
    oid: &str,
) -> Result<(), MegaError> {
    use crate::jupiter::storage::trace_typed_storage::read_git_object;
    let Some(row) = read_git_object(db, stream_id, hash_kind, oid)
        .await
        .map_err(MegaError::Db)?
    else {
        return Err(active_verify_err("visible member has no typed row"));
    };
    match row.object_type.as_str() {
        "commit" | "tree" => {
            let Some(raw) = row.raw_bytes.as_deref() else {
                return Err(active_verify_err("commit or tree typed raw is missing"));
            };
            if i64::try_from(raw.len()).ok() != Some(row.size_bytes) {
                return Err(active_verify_err("typed raw size does not match"));
            }
            let actual = crate::jupiter::storage::trace_object_storage::git_object_oid(
                hash_kind,
                &row.object_type,
                raw,
            )?;
            if actual != oid {
                return Err(active_verify_err("typed raw does not reproduce the oid"));
            }
        }
        "blob" => {
            if row.raw_bytes.is_some() {
                return Err(active_verify_err("blob witness stores raw bytes"));
            }
            let Some(body) = service.get_raw(stream_id, hash_kind, oid).await? else {
                return Err(active_verify_err("blob body is missing"));
            };
            if i64::try_from(body.len()).ok() != Some(row.size_bytes) {
                return Err(active_verify_err("blob witness size does not match"));
            }
            let actual = crate::jupiter::storage::trace_object_storage::git_object_oid(
                hash_kind, "blob", &body,
            )?;
            if actual != oid {
                return Err(active_verify_err(
                    "blob oid does not match the body type and size",
                ));
            }
        }
        _ => return Err(active_verify_err("typed object type is not allowed")),
    }
    control.check()?;
    Ok(())
}

async fn orphan_blob_groups(db: &DatabaseConnection) -> Result<Vec<(String, i64)>, MegaError> {
    let rows = db
        .query_all_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT g.stream_id, count(*)::bigint AS n \
             FROM trace_git_object g \
             WHERE g.object_type = 'blob' \
               AND NOT EXISTS ( \
                   SELECT 1 FROM trace_object o \
                   WHERE o.stream_id COLLATE \"C\" = g.stream_id COLLATE \"C\" \
                     AND o.oid COLLATE \"C\" = g.oid COLLATE \"C\" \
                     AND o.hash_kind COLLATE \"C\" = g.hash_kind COLLATE \"C\" \
                     AND o.visible = true) \
             GROUP BY g.stream_id \
             ORDER BY g.stream_id COLLATE \"C\""
                .to_owned(),
        ))
        .await
        .map_err(MegaError::Db)?;
    rows.into_iter()
        .map(|row| {
            Ok((
                row.try_get("", "stream_id").map_err(MegaError::Db)?,
                row.try_get("", "n").map_err(MegaError::Db)?,
            ))
        })
        .collect()
}

fn active_verify_err(message: &str) -> MegaError {
    MegaError::Other(format!("traces storage active verify: {message}"))
}

/// Normalized W0 after the locked recheck moves `ready` to `active`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ActivateReport {
    pub state: &'static str,
    pub journal_watermark: [u8; 32],
    pub journal_count: i64,
    pub visible_watermark: [u8; 32],
    pub visible_count: i64,
}

/// Production activation. It refuses before opening a connection while the
/// production write mode is still `LegacyOnly`.
pub(crate) async fn activate_typed_history(
    db: &DatabaseConnection,
) -> Result<ActivateReport, MegaError> {
    if PRODUCTION_TYPED_WRITE_MODE == TypedWriteMode::LegacyOnly {
        return Err(activate_err(
            "production typed write mode is legacy-only",
        ));
    }
    commit_activation(db).await
}

/// The same transaction the production entry runs, without the mode gate.
/// Only the test seam calls this.
pub(crate) async fn commit_activation(
    db: &DatabaseConnection,
) -> Result<ActivateReport, MegaError> {
    let pool = db.get_postgres_connection_pool().clone();
    let mut connection = pool
        .acquire()
        .await
        .map_err(|error| db_err("acquire activate connection", error))?;
    connection.close_on_drop();
    let isolation: String =
        sqlx::query_scalar("SELECT pg_catalog.current_setting('default_transaction_isolation')")
            .fetch_one(&mut *connection)
            .await
            .map_err(|error| db_err("read default isolation", error))?;
    if isolation != "read committed" {
        return Err(activate_err(
            "default_transaction_isolation is not read committed",
        ));
    }
    simple_sql(&mut connection, "BEGIN").await?;
    match activate_in_transaction(&mut connection).await {
        Ok(report) => {
            if let Err(error) = simple_sql(&mut connection, "COMMIT").await {
                let _ = simple_sql(&mut connection, "ROLLBACK").await;
                return Err(error);
            }
            Ok(report)
        }
        Err(error) => {
            let _ = simple_sql(&mut connection, "ROLLBACK").await;
            Err(error)
        }
    }
}

async fn activate_in_transaction(
    connection: &mut sqlx::PgConnection,
) -> Result<ActivateReport, MegaError> {
    let session = open_maintenance_locks(connection).await?;
    if session.state != "ready" {
        return Err(activate_err("only ready storage can be activated"));
    }
    // Activation requires the admission row and both fresh volume samples.
    let admission = sqlx::query(
        "SELECT archive_gate, archive_delay_seconds, reserved_byte_limit,
                data_free_bytes, wal_free_bytes, data_probe_id, wal_probe_id,
                probe_fresh_seconds, instance_limit, wal_coefficient,
                external_wal_bytes, data_coefficient, external_data_bytes
         FROM trace_typed_admission WHERE singleton",
    )
    .fetch_optional(&mut *connection)
    .await
    .map_err(|error| db_err("read activation admission", error))?
    .ok_or_else(|| activate_err("admission row is missing"))?;
    let gate: Option<String> = admission
        .try_get("archive_gate")
        .map_err(|_| activate_err("archive gate is missing"))?;
    let delay: Option<i32> = admission
        .try_get("archive_delay_seconds")
        .map_err(|_| activate_err("archive delay is missing"))?;
    if gate.as_deref() == Some("open") && delay.is_none() {
        return Err(activate_err("open archive gate requires a delay"));
    }
    let data_margin: Option<i64> = admission
        .try_get("data_free_bytes")
        .map_err(|_| activate_err("data margin is missing"))?;
    let wal_margin: Option<i64> = admission
        .try_get("wal_free_bytes")
        .map_err(|_| activate_err("wal margin is missing"))?;
    if data_margin.is_none() || wal_margin.is_none() {
        return Err(activate_err("volume margin is missing"));
    }
    let missing = sqlx::query(
        "SELECT (data_probe_id IS NULL) AS data_probe,
                (wal_probe_id IS NULL) AS wal_probe,
                (probe_fresh_seconds IS NULL) AS freshness,
                (reserved_byte_limit IS NULL) AS reserved_limit,
                (instance_limit IS NULL) AS instance_limit,
                (wal_coefficient IS NULL) AS wal_coefficient,
                (external_wal_bytes IS NULL) AS external_wal,
                (data_coefficient IS NULL) AS data_coefficient,
                (external_data_bytes IS NULL) AS external_data
         FROM trace_typed_admission WHERE singleton",
    )
    .fetch_one(&mut *connection)
    .await
    .map_err(|error| db_err("read activation assumption", error))?;
    for (column, label) in [
        ("data_probe", "data probe"),
        ("wal_probe", "wal probe"),
        ("freshness", "probe freshness"),
        ("reserved_limit", "reserved byte limit"),
        ("instance_limit", "instance limit"),
        ("wal_coefficient", "wal coefficient"),
        ("external_wal", "external wal bytes"),
        ("data_coefficient", "data coefficient"),
        ("external_data", "external data bytes"),
    ] {
        let is_missing: bool = missing
            .try_get(column)
            .map_err(|_| activate_err("read activation assumption"))?;
        if is_missing {
            return Err(activate_err(format!("{label} is missing")));
        }
    }
    for probe in [data_margin_probe(&admission)?, wal_margin_probe(&admission)?] {
        let sample = sqlx::query(
            "SELECT free_bytes, used_bytes, sampled_at, volume_id FROM mega2_volume_sample($1)",
        )
        .bind(&probe)
        .fetch_optional(&mut *connection)
        .await
        .map_err(|_| activate_err("volume sample failed"))?
        .ok_or_else(|| activate_err("volume sample failed"))?;
        let volume_id: String = sample
            .try_get("volume_id")
            .map_err(|_| activate_err("volume sample failed"))?;
        if volume_id != probe {
            return Err(activate_err("volume sample identity mismatch"));
        }
        let sampled_at: chrono::DateTime<chrono::FixedOffset> = sample
            .try_get("sampled_at")
            .map_err(|_| activate_err("volume sample failed"))?;
        let fresh: i32 = admission
            .try_get("probe_fresh_seconds")
            .map_err(|_| activate_err("probe freshness is missing"))?;
        let age: i64 = sqlx::query_scalar(
            "SELECT floor(extract(epoch FROM (clock_timestamp() - $1::timestamptz)))::bigint",
        )
        .bind(sampled_at)
        .fetch_one(&mut *connection)
        .await
        .map_err(|_| activate_err("volume sample failed"))?;
        if age > i64::from(fresh) {
            return Err(activate_err("volume sample is stale"));
        }
    }
    let mut streams = load_streams(connection).await?;
    let journals = load_journals(connection, &mut streams).await?;
    check_stream_tips(&streams)?;
    let visible_rows = load_visible(connection).await?;
    let journal = trace_storage_state_storage::encode_journal_watermark(&journals)?;
    let visible = trace_storage_state_storage::encode_visible_watermark(&visible_rows)?;
    let stored = read_stored_on(connection, false).await?;
    match trace_storage_state_storage::match_stored_watermark(
        stored.journal.as_deref(),
        stored.journal_count,
        &journal,
    ) {
        WatermarkMatch::Match => {}
        WatermarkMatch::Digest => {
            return Err(activate_err("journal watermark does not match W0"));
        }
        WatermarkMatch::Count => return Err(activate_err("journal count does not match W0")),
    }
    match trace_storage_state_storage::match_stored_watermark(
        stored.visible.as_deref(),
        stored.visible_count,
        &visible,
    ) {
        WatermarkMatch::Match => {}
        WatermarkMatch::Digest => {
            return Err(activate_err("visible watermark does not match W0"));
        }
        WatermarkMatch::Count => return Err(activate_err("visible count does not match W0")),
    }
    // An empty list is legal only with the empty digest and a zero source count.
    activation_empty_lists_ok(&journal, &visible)?;
    let comment: Option<String> = sqlx::query_scalar(
        "SELECT pg_catalog.obj_description(to_regclass('trace_storage_state'), 'pg_class')",
    )
    .fetch_one(&mut *connection)
    .await
    .map_err(|error| db_err("read maintenance id", error))?;
    let maintenance_id = maintenance_id_from_comment(comment.as_deref())
        .ok_or_else(|| activate_err("missing current W0 success recovery record"))?;
    let recovered: Option<(i64, i64)> = sqlx::query_as(
        "SELECT journal_count, visible_count FROM trace_typed_recovery \
         WHERE maintenance_id = $1 AND recovery_result = 'success' \
           AND journal_watermark = $2 AND journal_count = $3 \
           AND visible_watermark = $4 AND visible_count = $5",
    )
    .bind(maintenance_id)
    .bind(journal.digest.as_slice())
    .bind(journal.count)
    .bind(visible.digest.as_slice())
    .bind(visible.count)
    .fetch_optional(&mut *connection)
    .await
    .map_err(|error| db_err("read recovery record", error))?;
    if recovered.is_none() {
        return Err(activate_err("missing current W0 success recovery record"));
    }
    let updated = sqlx::query(
        "UPDATE trace_storage_state
         SET state = 'active'
         WHERE singleton AND state = 'ready'
           AND journal_watermark = $1 AND journal_count = $2",
    )
    .bind(journal.digest.as_slice())
    .bind(journal.count)
    .execute(&mut *connection)
    .await
    .map_err(|error| db_err("store active state", error))?;
    if updated.rows_affected() != 1 {
        return Err(activate_err("only ready storage can be activated"));
    }
    Ok(ActivateReport {
        state: "active",
        journal_watermark: journal.digest,
        journal_count: journal.count,
        visible_watermark: visible.digest,
        visible_count: visible.count,
    })
}

/// An empty list must keep the canonical empty digest and a zero source count.
pub(crate) fn activation_empty_lists_ok(
    journal: &WatermarkDigest,
    visible: &WatermarkDigest,
) -> Result<(), MegaError> {
    let empty = trace_storage_state_storage::empty_watermark_digest();
    if journal.count == 0
        && (journal.digest != empty || visible.count != 0 || visible.digest != empty)
    {
        return Err(activate_err(
            "empty journal requires a zero source count and empty digests",
        ));
    }
    if visible.count == 0 && visible.digest != empty {
        return Err(activate_err("empty visible list has a non-empty digest"));
    }
    Ok(())
}

fn data_margin_probe(
    row: &sqlx::postgres::PgRow,
) -> Result<String, MegaError> {
    row.try_get("data_probe_id")
        .map_err(|_| activate_err("data probe is missing"))
}

fn wal_margin_probe(row: &sqlx::postgres::PgRow) -> Result<String, MegaError> {
    row.try_get("wal_probe_id")
        .map_err(|_| activate_err("wal probe is missing"))
}

fn activate_err(message: impl std::fmt::Display) -> MegaError {
    MegaError::Other(format!("traces storage activate: {message}"))
}

async fn check_visible_member(
    service: &TraceObjectService,
    control: &ImportReadControl,
    db: &DatabaseConnection,
    stream_id: &str,
    hash_kind: &str,
    oid: &str,
) -> Result<(), MegaError> {
    let raw = service.get_raw(stream_id, hash_kind, oid).await?;
    let Some(raw) = raw else {
        return Err(verify_err("object identity failed"));
    };
    let verified = match verify_raw_object(hash_kind, oid, raw, control).await {
        Ok(verified) => verified,
        Err(MegaError::Traces(crate::common::errors::TracesError::ObjectIntegrity)) => {
            return Err(verify_err("object identity failed"));
        }
        Err(error) => return Err(error),
    };
    let object_type = verified.object_type().as_str().to_owned();
    if object_type == "tag" {
        return Err(verify_err("object identity failed"));
    }
    let historical = verified.into_bytes();
    match verify_historical_member(db, stream_id, hash_kind, oid, &object_type, &historical).await {
        Ok(()) => Ok(()),
        Err(HistoricalVerifyError::Db(error)) => Err(MegaError::Db(error)),
        Err(HistoricalVerifyError::MissingTypedRow) => {
            Err(verify_err("visible member has no typed row"))
        }
        Err(HistoricalVerifyError::TypeMismatch) => {
            Err(verify_err("typed object type does not match"))
        }
        Err(HistoricalVerifyError::CommitTreeBytes) => Err(verify_err(
            "typed commit/tree bytes differ from the old object key",
        )),
        Err(HistoricalVerifyError::BlobSize) => {
            Err(verify_err("blob witness size differs from the object body"))
        }
        Err(HistoricalVerifyError::BlobOid) => {
            Err(verify_err("blob oid does not match the body type and size"))
        }
        Err(HistoricalVerifyError::BlobRawStored) => {
            Err(verify_err("blob witness stores raw bytes"))
        }
    }
}

async fn next_verify_page(
    db: &DatabaseConnection,
    after: Option<&(String, String, String)>,
) -> Result<Vec<(String, String, String)>, MegaError> {
    let limit = i64::try_from(TYPED_WRITE_BATCH_MAX_OBJECTS).unwrap_or(i64::MAX);
    let (sql, values): (&str, Vec<sea_orm::Value>) =
        if let Some((stream_id, hash_kind, oid)) = after {
            (
                VERIFY_VISIBLE_AFTER_SQL,
                vec![
                    sea_orm::Value::from(limit),
                    sea_orm::Value::from(stream_id.clone()),
                    sea_orm::Value::from(hash_kind.clone()),
                    sea_orm::Value::from(oid.clone()),
                ],
            )
        } else {
            (VERIFY_VISIBLE_FIRST_SQL, vec![sea_orm::Value::from(limit)])
        };
    let rows = db
        .query_all_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            sql,
            values,
        ))
        .await
        .map_err(MegaError::Db)?;
    rows.into_iter()
        .map(|row| {
            Ok((
                row.try_get("", "stream_id").map_err(MegaError::Db)?,
                row.try_get("", "hash_kind").map_err(MegaError::Db)?,
                row.try_get("", "oid").map_err(MegaError::Db)?,
            ))
        })
        .collect()
}

struct StoredWatermark {
    state: String,
    journal: Option<Vec<u8>>,
    journal_count: Option<i64>,
    visible: Option<Vec<u8>>,
    visible_count: Option<i64>,
}

type WatermarkBytes = Option<Vec<u8>>;
type WatermarkCount = Option<i64>;

async fn require_current_watermark(
    db: &DatabaseConnection,
    allowed_states: &[&str],
) -> Result<(WatermarkDigest, WatermarkDigest), MegaError> {
    let pool = db.get_postgres_connection_pool().clone();
    let mut connection = pool
        .acquire()
        .await
        .map_err(|error| db_err("acquire import connection", error))?;
    connection.close_on_drop();
    let mut streams = load_streams(&mut connection).await?;
    let journals = load_journals(&mut connection, &mut streams).await?;
    check_stream_tips(&streams)?;
    let visible_rows = load_visible(&mut connection).await?;
    let journal = trace_storage_state_storage::encode_journal_watermark(&journals)?;
    let visible = trace_storage_state_storage::encode_visible_watermark(&visible_rows)?;
    let stored = read_stored_on(&mut connection, false).await?;
    if !allowed_states.iter().any(|state| stored.state == *state) {
        return Err(import_err("storage state is not importing"));
    }
    if !watermark_matches(&stored, &journal, &visible, allowed_states) {
        return Err(import_err("watermark changed; run begin again"));
    }
    Ok((journal, visible))
}

fn watermark_matches(
    stored: &StoredWatermark,
    journal: &WatermarkDigest,
    visible: &WatermarkDigest,
    allowed_states: &[&str],
) -> bool {
    allowed_states.iter().any(|state| stored.state == *state)
        && stored.journal.as_deref() == Some(journal.digest.as_slice())
        && stored.journal_count == Some(journal.count)
        && stored.visible.as_deref() == Some(visible.digest.as_slice())
        && stored.visible_count == Some(visible.count)
}

async fn read_stored_watermark<C>(db: &C, lock: bool) -> Result<StoredWatermark, MegaError>
where
    C: sea_orm::ConnectionTrait,
{
    let sql = if lock {
        "SELECT state, journal_watermark, journal_count, visible_watermark, visible_count \
         FROM trace_storage_state WHERE singleton FOR UPDATE"
    } else {
        "SELECT state, journal_watermark, journal_count, visible_watermark, visible_count \
         FROM trace_storage_state WHERE singleton"
    };
    let row = db
        .query_one_raw(Statement::from_string(DbBackend::Postgres, sql.to_owned()))
        .await
        .map_err(MegaError::Db)?
        .ok_or_else(|| import_err("storage state row is missing"))?;
    Ok(StoredWatermark {
        state: row.try_get("", "state").map_err(MegaError::Db)?,
        journal: row
            .try_get("", "journal_watermark")
            .map_err(MegaError::Db)?,
        journal_count: row.try_get("", "journal_count").map_err(MegaError::Db)?,
        visible: row
            .try_get("", "visible_watermark")
            .map_err(MegaError::Db)?,
        visible_count: row.try_get("", "visible_count").map_err(MegaError::Db)?,
    })
}

async fn read_stored_on(
    connection: &mut sqlx::PgConnection,
    lock: bool,
) -> Result<StoredWatermark, MegaError> {
    let sql = if lock {
        "SELECT state, journal_watermark, journal_count, visible_watermark, visible_count \
         FROM trace_storage_state WHERE singleton FOR UPDATE"
    } else {
        "SELECT state, journal_watermark, journal_count, visible_watermark, visible_count \
         FROM trace_storage_state WHERE singleton"
    };
    let row: Option<(
        String,
        WatermarkBytes,
        WatermarkCount,
        WatermarkBytes,
        WatermarkCount,
    )> = sqlx::query_as(sql)
        .fetch_optional(&mut *connection)
        .await
        .map_err(|error| db_err("read storage watermark", error))?;
    let Some((state, journal, journal_count, visible, visible_count)) = row else {
        return Err(import_err("storage state row is missing"));
    };
    Ok(StoredWatermark {
        state,
        journal,
        journal_count,
        visible,
        visible_count,
    })
}

struct TerminateOnDrop {
    pool: sqlx::PgPool,
    pid: Option<i32>,
}

impl TerminateOnDrop {
    fn disarm(&mut self) {
        self.pid = None;
    }
}

impl Drop for TerminateOnDrop {
    fn drop(&mut self) {
        let Some(pid) = self.pid.take() else {
            return;
        };
        let pool = self.pool.clone();
        if let Ok(handle) = tokio::runtime::Handle::try_current() {
            handle.spawn(async move {
                if let Err(error) = sqlx::query("SELECT pg_catalog.pg_terminate_backend($1)")
                    .bind(pid)
                    .execute(&pool)
                    .await
                {
                    tracing::warn!(error = %error, pid, "terminate keyset backend failed");
                }
            });
        }
    }
}

#[cfg(test)]
mod tests {
    use std::path::Path;

    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement, TransactionTrait, sqlx};
    use sha2::{Digest, Sha256};

    use super::*;
    use crate::jupiter::{
        migration::apply_migrations,
        storage::trace_storage_state_storage::{
            JournalWatermarkRow, VisibleWatermarkRow, empty_watermark_digest,
            encode_journal_watermark, encode_visible_watermark, watermark_pair_ok,
        },
        tests::test_db_connection,
    };

    async fn scalar_i64(db: &DatabaseConnection, sql: &str) -> i64 {
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                sql.to_owned(),
            ))
            .await
            .expect("scalar")
            .expect("scalar row");
        row.try_get("", "v").expect("v")
    }

    async fn text(db: &DatabaseConnection, sql: &str) -> String {
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                sql.to_owned(),
            ))
            .await
            .expect("text")
            .expect("text row");
        row.try_get("", "v").expect("v")
    }

    fn index_oid_sql(name: &str) -> String {
        format!(
            "SELECT i.oid::bigint AS v
             FROM pg_catalog.pg_class i
             JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
             WHERE n.nspname = current_schema() AND i.relname = '{name}'"
        )
    }

    fn index_valid_sql(name: &str) -> String {
        format!(
            "SELECT ix.indisvalid AS v
             FROM pg_catalog.pg_class i
             JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
             JOIN pg_catalog.pg_index ix ON ix.indexrelid = i.oid
             WHERE n.nspname = current_schema() AND i.relname = '{name}'"
        )
    }

    fn indexdef_sql(name: &str) -> String {
        format!(
            "SELECT pg_catalog.pg_get_indexdef(i.oid) AS v
             FROM pg_catalog.pg_class i
             JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
             WHERE n.nspname = current_schema() AND i.relname = '{name}'"
        )
    }

    #[tokio::test]
    async fn trace_typed_keyset_indexes() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");

        let objects_before =
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_object").await;
        let journal_before =
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_ref_update").await;
        assert_eq!(
            text(&db, "SELECT state AS v FROM trace_storage_state").await,
            "legacy"
        );

        let txn = db.begin().await.expect("caller transaction");
        let caller_pid: i32 = {
            let row = txn
                .query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT pg_catalog.pg_backend_pid() AS v".to_owned(),
                ))
                .await
                .expect("caller pid")
                .expect("caller pid row");
            row.try_get("", "v").expect("pid")
        };

        let report = prepare_keyset_indexes(&db).await.expect("prepare indexes");
        assert_ne!(
            report.backend_pid, caller_pid,
            "prepare uses a different backend than the caller's open transaction"
        );
        assert!(report.visible_valid && report.journal_valid);
        assert!(
            (1..=KEYSET_LOCK_TIMEOUT_SECONDS).contains(&report.lock_timeout_seconds),
            "lock_timeout {}",
            report.lock_timeout_seconds
        );
        assert!(
            (1..=KEYSET_STATEMENT_TIMEOUT_SECONDS).contains(&report.statement_timeout_seconds),
            "statement_timeout {}",
            report.statement_timeout_seconds
        );
        txn.query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT 1 AS v".to_owned(),
        ))
        .await
        .expect("caller transaction still open");

        for (name, columns) in [
            (VISIBLE_KEYSET_INDEX, VISIBLE_KEYSET_COLUMNS),
            (JOURNAL_KEYSET_INDEX, JOURNAL_KEYSET_COLUMNS),
        ] {
            let indexdef = text(&db, &indexdef_sql(name)).await;
            assert!(
                definition_matches(&indexdef, columns),
                "{name} definition {indexdef}"
            );
            assert!(
                scalar_bool_valid(&db, name).await,
                "{name} must be indisvalid"
            );
        }

        let docs = std::fs::read_to_string(
            Path::new(env!("CARGO_MANIFEST_DIR")).join("docs/refactoring/traces.md"),
        )
        .expect("traces.md");
        assert!(docs.contains(VISIBLE_KEYSET_INDEX));
        assert!(docs.contains(JOURNAL_KEYSET_INDEX));
        let migration_dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("src/jupiter/migration");
        for entry in std::fs::read_dir(&migration_dir).expect("migration dir") {
            let path = entry.expect("migration entry").path();
            if path.extension().and_then(|ext| ext.to_str()) != Some("rs") {
                continue;
            }
            let source = std::fs::read_to_string(&path).expect("migration source");
            assert!(
                !source.contains(VISIBLE_KEYSET_INDEX) && !source.contains(JOURNAL_KEYSET_INDEX),
                "{} must not create the keyset indexes",
                path.display()
            );
        }

        let visible_oid = scalar_i64(&db, &index_oid_sql(VISIBLE_KEYSET_INDEX)).await;
        let journal_oid = scalar_i64(&db, &index_oid_sql(JOURNAL_KEYSET_INDEX)).await;
        db.execute_unprepared("CREATE INDEX trace_object_not_ours ON trace_object (created_at)")
            .await
            .expect("foreign index");
        let foreign_oid = scalar_i64(&db, &index_oid_sql("trace_object_not_ours")).await;
        db.execute_unprepared(
            "UPDATE pg_catalog.pg_index AS ix
             SET indisvalid = false
             WHERE ix.indexrelid IN (
                 SELECT i.oid
                 FROM pg_catalog.pg_class i
                 JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
                 WHERE n.nspname = current_schema()
                   AND i.relname IN (
                       'trace_object_visible_keyset',
                       'trace_ref_update_journal_keyset',
                       'trace_object_not_ours'
                   )
             )",
        )
        .await
        .expect("mark invalid");
        assert!(!scalar_bool_valid(&db, VISIBLE_KEYSET_INDEX).await);
        assert!(!scalar_bool_valid(&db, JOURNAL_KEYSET_INDEX).await);
        assert!(!scalar_bool_valid(&db, "trace_object_not_ours").await);

        let rebuilt = prepare_keyset_indexes(&db)
            .await
            .expect("rebuild invalid indexes");
        assert!(rebuilt.visible_valid && rebuilt.journal_valid);
        assert!((1..=KEYSET_LOCK_TIMEOUT_SECONDS).contains(&rebuilt.lock_timeout_seconds));
        assert!(
            (1..=KEYSET_STATEMENT_TIMEOUT_SECONDS).contains(&rebuilt.statement_timeout_seconds)
        );
        assert_ne!(
            scalar_i64(&db, &index_oid_sql(VISIBLE_KEYSET_INDEX)).await,
            visible_oid,
            "own invalid visible index is dropped and rebuilt"
        );
        assert_ne!(
            scalar_i64(&db, &index_oid_sql(JOURNAL_KEYSET_INDEX)).await,
            journal_oid,
            "own invalid journal index is dropped and rebuilt"
        );
        assert_eq!(
            scalar_i64(&db, &index_oid_sql("trace_object_not_ours")).await,
            foreign_oid,
            "a different INVALID index is not dropped"
        );
        assert!(!scalar_bool_valid(&db, "trace_object_not_ours").await);
        assert!(scalar_bool_valid(&db, VISIBLE_KEYSET_INDEX).await);
        assert!(scalar_bool_valid(&db, JOURNAL_KEYSET_INDEX).await);

        let kept_visible = scalar_i64(&db, &index_oid_sql(VISIBLE_KEYSET_INDEX)).await;
        let kept_journal = scalar_i64(&db, &index_oid_sql(JOURNAL_KEYSET_INDEX)).await;
        prepare_keyset_indexes(&db)
            .await
            .expect("already valid indexes stay");
        assert_eq!(
            scalar_i64(&db, &index_oid_sql(VISIBLE_KEYSET_INDEX)).await,
            kept_visible
        );
        assert_eq!(
            scalar_i64(&db, &index_oid_sql(JOURNAL_KEYSET_INDEX)).await,
            kept_journal
        );

        txn.rollback().await.expect("rollback caller");
        assert!(scalar_bool_valid(&db, VISIBLE_KEYSET_INDEX).await);
        assert!(scalar_bool_valid(&db, JOURNAL_KEYSET_INDEX).await);
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_object").await,
            objects_before
        );
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_ref_update").await,
            journal_before
        );
        assert_eq!(
            text(&db, "SELECT state AS v FROM trace_storage_state").await,
            "legacy"
        );
        db.execute_unprepared("SELECT 1 FROM trace_object")
            .await
            .expect("legacy trace_object stays readable");
        db.execute_unprepared("SELECT 1 FROM trace_ref_update")
            .await
            .expect("legacy trace_ref_update stays readable");
    }

    async fn scalar_bool_valid(db: &DatabaseConnection, name: &str) -> bool {
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                index_valid_sql(name),
            ))
            .await
            .expect("valid")
            .expect("valid row");
        row.try_get("", "v").expect("v")
    }

    fn sha1_oid(byte: u8) -> String {
        format!("{byte:02x}").repeat(20)
    }

    fn uid() -> String {
        uuid::Uuid::new_v4().to_string()
    }

    async fn exec(db: &DatabaseConnection, sql: &str) {
        db.execute_unprepared(sql).await.expect("statement");
    }

    async fn state_text(db: &DatabaseConnection) -> String {
        text(db, "SELECT state AS v FROM trace_storage_state").await
    }

    async fn comment_text(db: &DatabaseConnection) -> String {
        text(
            db,
            "SELECT coalesce(pg_catalog.obj_description(to_regclass('trace_storage_state'), 'pg_class'), '') AS v",
        )
        .await
    }

    async fn assert_legacy_clean(db: &DatabaseConnection) {
        assert_eq!(state_text(db).await, "legacy");
        assert_eq!(
            scalar_i64(
                db,
                "SELECT coalesce(journal_count, -1)::bigint AS v FROM trace_storage_state",
            )
            .await,
            -1
        );
        assert_eq!(
            scalar_i64(
                db,
                "SELECT coalesce(visible_count, -1)::bigint AS v FROM trace_storage_state",
            )
            .await,
            -1
        );
        assert_eq!(
            scalar_i64(
                db,
                "SELECT coalesce(octet_length(journal_watermark), 0)::bigint AS v FROM trace_storage_state",
            )
            .await,
            0
        );
        assert_eq!(
            scalar_i64(
                db,
                "SELECT coalesce(octet_length(visible_watermark), 0)::bigint AS v FROM trace_storage_state",
            )
            .await,
            0
        );
        assert_eq!(comment_text(db).await, "");
    }

    async fn refuse(db: &DatabaseConnection, maintenance_id: &str, marker: &str) {
        let error = begin_typed_maintenance(db, maintenance_id)
            .await
            .expect_err("begin stays closed");
        let rendered = error.to_string();
        assert!(rendered.contains(marker), "expected {marker} in {rendered}");
        assert!(!rendered.contains("postgres://"), "{rendered}");
    }

    async fn insert_stream(db: &DatabaseConnection, stream_id: &str, tip: Option<&str>) {
        let principal = uid();
        let target = uid();
        let epoch = uid();
        exec(
            db,
            &format!("INSERT INTO trace_principal (id) VALUES ('{principal}')"),
        )
        .await;
        exec(
            db,
            &format!(
                "INSERT INTO trace_target (id, target_kind, project_path, active)
                 VALUES ('{target}', 'native', '/team/{target}', true)"
            ),
        )
        .await;
        let tip_sql = tip
            .map(|value| format!("'{value}'"))
            .unwrap_or_else(|| "NULL".to_owned());
        exec(
            db,
            &format!(
                "INSERT INTO trace_stream (
                    id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, tip_oid
                 ) VALUES (
                    '{stream_id}', '{principal}', '{target}', 'source', '{epoch}', 'sha1', {tip_sql}
                 )"
            ),
        )
        .await;
    }

    async fn insert_orphan_journal(db: &DatabaseConnection, stream_id: &str, new_tip: &str) {
        let pool = db.get_postgres_connection_pool().clone();
        let mut connection = pool.acquire().await.expect("orphan connection");
        sqlx::raw_sql("SET session_replication_role = replica")
            .execute(&mut *connection)
            .await
            .expect("replica role");
        let sql = format!(
            "INSERT INTO trace_ref_update (
                id, stream_id, ref_sequence, idempotency_key, new_tip, state, attempt_count
             ) VALUES ('{}', '{stream_id}', 1, '{}', '{new_tip}', 'pending', 0)",
            uid(),
            uid()
        );
        let inserted = sqlx::raw_sql(sqlx::AssertSqlSafe(sql))
            .execute(&mut *connection)
            .await;
        sqlx::raw_sql("SET session_replication_role = origin")
            .execute(&mut *connection)
            .await
            .expect("origin role");
        inserted.expect("orphan journal");
    }

    async fn insert_journal(
        db: &DatabaseConnection,
        stream_id: &str,
        sequence: i64,
        new_tip: &str,
    ) {
        exec(
            db,
            &format!(
                "INSERT INTO trace_ref_update (
                    id, stream_id, ref_sequence, idempotency_key, new_tip, state, attempt_count
                 ) VALUES ('{}', '{stream_id}', {sequence}, '{}', '{new_tip}', 'pending', 0)",
                uid(),
                uid()
            ),
        )
        .await;
    }

    async fn clear_trace_rows(db: &DatabaseConnection) {
        exec(db, "DELETE FROM trace_object").await;
        exec(db, "DELETE FROM trace_ref_update").await;
        exec(db, "DELETE FROM trace_stream").await;
        exec(db, "DELETE FROM trace_target").await;
        exec(db, "DELETE FROM trace_principal").await;
    }

    async fn journal_snapshot(db: &DatabaseConnection) -> String {
        text(
            db,
            "SELECT coalesce(string_agg(
                stream_id || ':' || ref_sequence::text || ':' || new_tip,
                ',' ORDER BY stream_id COLLATE \"C\", ref_sequence
             ), '') AS v FROM trace_ref_update",
        )
        .await
    }

    async fn reread_journal(db: &DatabaseConnection) -> Vec<JournalWatermarkRow> {
        let rows = db
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT j.stream_id AS stream_id, s.hash_kind AS hash_kind,
                        j.ref_sequence AS ref_sequence, j.new_tip AS new_tip
                 FROM trace_ref_update AS j
                 JOIN trace_stream AS s ON s.id = j.stream_id
                 ORDER BY j.stream_id COLLATE \"C\", j.ref_sequence"
                    .to_owned(),
            ))
            .await
            .expect("reread journal");
        rows.into_iter()
            .map(|row| {
                let sequence: i64 = row.try_get("", "ref_sequence").expect("sequence");
                JournalWatermarkRow {
                    stream_id: row.try_get("", "stream_id").expect("stream"),
                    hash_kind: row.try_get("", "hash_kind").expect("kind"),
                    ref_sequence: u64::try_from(sequence).expect("sequence"),
                    new_tip: row.try_get("", "new_tip").expect("tip"),
                }
            })
            .collect()
    }

    async fn reread_visible(db: &DatabaseConnection) -> Vec<VisibleWatermarkRow> {
        let rows = db
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT stream_id, hash_kind, oid
                 FROM trace_object
                 WHERE visible
                 ORDER BY stream_id COLLATE \"C\", hash_kind COLLATE \"C\", oid COLLATE \"C\""
                    .to_owned(),
            ))
            .await
            .expect("reread visible");
        rows.into_iter()
            .map(|row| VisibleWatermarkRow {
                stream_id: row.try_get("", "stream_id").expect("stream"),
                hash_kind: row.try_get("", "hash_kind").expect("kind"),
                oid: row.try_get("", "oid").expect("oid"),
            })
            .collect()
    }

    #[test]
    fn trace_typed_watermark_encoding() {
        let empty = encode_journal_watermark(&[]).expect("empty journal");
        assert_eq!(empty.count, 0);
        assert_eq!(empty.digest, empty_watermark_digest());
        assert_eq!(
            hex::encode(empty.digest),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        let empty_visible = encode_visible_watermark(&[]).expect("empty visible");
        assert_eq!(empty_visible.digest, empty.digest);
        assert!(watermark_pair_ok(&empty.digest, 0));
        assert!(!watermark_pair_ok(&empty.digest, 1));

        let stream_a = "stream-a";
        let stream_b = "stream-b";
        let tip_a = "ab".repeat(20);
        let tip_b = "cd".repeat(32);
        let journal_a = JournalWatermarkRow {
            stream_id: stream_a.to_owned(),
            hash_kind: "sha1".to_owned(),
            ref_sequence: 258,
            new_tip: tip_a.clone(),
        };
        let journal_b = JournalWatermarkRow {
            stream_id: stream_b.to_owned(),
            hash_kind: "sha256".to_owned(),
            ref_sequence: 1,
            new_tip: tip_b.clone(),
        };
        let encoded = encode_journal_watermark(&[journal_b.clone(), journal_a.clone()])
            .expect("journal watermark");
        assert_eq!(
            encoded.digest,
            encode_journal_watermark(&[journal_a.clone(), journal_b.clone()])
                .expect("sorted journal")
                .digest
        );
        let mut raw = Vec::new();
        raw.extend_from_slice(b"TRW1\0");
        raw.push(u8::try_from(stream_a.len()).expect("len"));
        raw.extend_from_slice(stream_a.as_bytes());
        raw.extend_from_slice(&258_u64.to_be_bytes());
        raw.push(u8::try_from(tip_a.len()).expect("len"));
        raw.extend_from_slice(tip_a.as_bytes());
        raw.extend_from_slice(b"TRW1\0");
        raw.push(u8::try_from(stream_b.len()).expect("len"));
        raw.extend_from_slice(stream_b.as_bytes());
        raw.extend_from_slice(&1_u64.to_be_bytes());
        raw.push(u8::try_from(tip_b.len()).expect("len"));
        raw.extend_from_slice(tip_b.as_bytes());
        let expected = Sha256::digest(&raw);
        assert_eq!(encoded.digest.as_slice(), expected.as_slice());
        assert_eq!(encoded.count, 2);
        assert!(watermark_pair_ok(&encoded.digest, 2));
        assert!(!watermark_pair_ok(&encoded.digest, 0));

        let visible_sha = VisibleWatermarkRow {
            stream_id: stream_b.to_owned(),
            hash_kind: "sha256".to_owned(),
            oid: tip_b.clone(),
        };
        let visible_blake = VisibleWatermarkRow {
            stream_id: stream_a.to_owned(),
            hash_kind: "blake3".to_owned(),
            oid: "ef".repeat(32),
        };
        let visible = encode_visible_watermark(&[visible_sha.clone(), visible_blake.clone()])
            .expect("visible watermark");
        let mut visible_raw = Vec::new();
        for row in [&visible_blake, &visible_sha] {
            visible_raw.extend_from_slice(b"TRV1\0");
            visible_raw.push(u8::try_from(row.stream_id.len()).expect("len"));
            visible_raw.extend_from_slice(row.stream_id.as_bytes());
            visible_raw.push(u8::try_from(row.hash_kind.len()).expect("len"));
            visible_raw.extend_from_slice(row.hash_kind.as_bytes());
            visible_raw.push(u8::try_from(row.oid.len()).expect("len"));
            visible_raw.extend_from_slice(row.oid.as_bytes());
        }
        assert_eq!(
            visible.digest.as_slice(),
            Sha256::digest(&visible_raw).as_slice()
        );
        assert_eq!(visible.count, 2);
        assert_ne!(visible.digest, encoded.digest);

        assert!(
            encode_journal_watermark(&[JournalWatermarkRow {
                stream_id: stream_a.to_owned(),
                hash_kind: "sha1".to_owned(),
                ref_sequence: 1,
                new_tip: "AB".repeat(20),
            }])
            .is_err()
        );
        assert!(
            encode_visible_watermark(&[VisibleWatermarkRow {
                stream_id: "x".repeat(256),
                hash_kind: "sha1".to_owned(),
                oid: tip_a,
            }])
            .is_err()
        );
        assert!(
            encode_journal_watermark(&[JournalWatermarkRow {
                stream_id: stream_a.to_owned(),
                hash_kind: "sha-1".to_owned(),
                ref_sequence: 1,
                new_tip: "ab".repeat(20),
            }])
            .is_err()
        );
    }

    #[tokio::test]
    async fn trace_typed_begin_watermark() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        assert_legacy_clean(&db).await;

        for bad in ["", "maint 19", "a/b", &"m".repeat(129)] {
            refuse(&db, bad, "maintenance id is invalid").await;
            assert_legacy_clean(&db).await;
        }
        refuse(&db, "maint-19", "not indisvalid").await;
        assert_legacy_clean(&db).await;

        prepare_keyset_indexes(&db).await.expect("prepare indexes");
        exec(
            &db,
            "UPDATE pg_catalog.pg_index AS ix
             SET indisvalid = false
             WHERE ix.indexrelid IN (
                 SELECT i.oid
                 FROM pg_catalog.pg_class i
                 JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
                 WHERE n.nspname = current_schema()
                   AND i.relname IN (
                       'trace_object_visible_keyset',
                       'trace_ref_update_journal_keyset'
                   )
             )",
        )
        .await;
        refuse(&db, "maint-19", "not indisvalid").await;
        assert_legacy_clean(&db).await;
        prepare_keyset_indexes(&db).await.expect("rebuild indexes");

        let tipped = uid();
        let early_tip = sha1_oid(0x11);
        insert_stream(&db, &tipped, Some(&early_tip)).await;
        refuse(&db, "maint-19", "empty stream has a tip").await;
        assert_legacy_clean(&db).await;
        clear_trace_rows(&db).await;

        let gapped = uid();
        insert_stream(&db, &gapped, Some(&early_tip)).await;
        insert_journal(&db, &gapped, 1, &early_tip).await;
        insert_journal(&db, &gapped, 3, &early_tip).await;
        refuse(&db, "maint-19", "not contiguous").await;
        assert_legacy_clean(&db).await;
        clear_trace_rows(&db).await;

        let mismatched = uid();
        insert_stream(&db, &mismatched, Some(&early_tip)).await;
        insert_journal(&db, &mismatched, 1, &sha1_oid(0x22)).await;
        refuse(&db, "maint-19", "does not match").await;
        assert_legacy_clean(&db).await;
        clear_trace_rows(&db).await;

        let orphan = uid();
        insert_orphan_journal(&db, &orphan, &early_tip).await;
        refuse(&db, "maint-19", "journal stream is missing").await;
        assert_legacy_clean(&db).await;
        clear_trace_rows(&db).await;

        let empty_report = begin_typed_maintenance(&db, "empty-1")
            .await
            .expect("empty begin");
        assert_eq!(empty_report.state, "importing");
        assert_eq!(empty_report.journal_count, 0);
        assert_eq!(empty_report.visible_count, 0);
        assert_eq!(empty_report.journal_watermark, empty_watermark_digest());
        assert_eq!(empty_report.visible_watermark, empty_watermark_digest());
        assert_eq!(state_text(&db).await, "importing");
        assert_eq!(
            text(
                &db,
                "SELECT encode(journal_watermark, 'hex') AS v FROM trace_storage_state",
            )
            .await,
            hex::encode(empty_watermark_digest())
        );
        assert_eq!(comment_text(&db).await, "mega2-maintenance-id=empty-1");
        assert!(reread_journal(&db).await.is_empty());

        exec(
            &db,
            "UPDATE trace_storage_state
             SET state = 'legacy',
                 journal_watermark = NULL,
                 journal_count = NULL,
                 visible_watermark = NULL,
                 visible_count = NULL
             WHERE singleton",
        )
        .await;

        let quiet = uid();
        let active = uid();
        let tip = sha1_oid(0x33);
        let hidden = sha1_oid(0x44);
        insert_stream(&db, &quiet, None).await;
        insert_stream(&db, &active, Some(&tip)).await;
        let mut journal_sql = String::from(
            "INSERT INTO trace_ref_update (
                id, stream_id, ref_sequence, idempotency_key, new_tip, state, attempt_count
             ) VALUES ",
        );
        for sequence in 1..=129 {
            if sequence > 1 {
                journal_sql.push(',');
            }
            journal_sql.push_str(&format!(
                "('{}', '{active}', {sequence}, '{}', '{tip}', 'pending', 0)",
                uid(),
                uid()
            ));
        }
        exec(&db, &journal_sql).await;
        exec(
            &db,
            &format!(
                "INSERT INTO trace_object (id, stream_id, hash_kind, oid, visible)
                 VALUES ('{}', '{active}', 'sha1', '{tip}', true),
                        ('{}', '{active}', 'sha1', '{hidden}', false)",
                uid(),
                uid()
            ),
        )
        .await;
        let before_journal = journal_snapshot(&db).await;
        let report = begin_typed_maintenance(&db, "maint-19")
            .await
            .expect("begin");
        assert_eq!(report.maintenance_id, "maint-19");
        assert_eq!(report.state, "importing");
        assert_eq!(report.journal_count, 129);
        assert_eq!(report.visible_count, 1);
        assert_eq!(journal_snapshot(&db).await, before_journal);
        assert_eq!(state_text(&db).await, "importing");
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT journal_count::bigint AS v FROM trace_storage_state",
            )
            .await,
            129
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT visible_count::bigint AS v FROM trace_storage_state",
            )
            .await,
            1
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT octet_length(journal_watermark)::bigint AS v FROM trace_storage_state",
            )
            .await,
            32
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT octet_length(visible_watermark)::bigint AS v FROM trace_storage_state",
            )
            .await,
            32
        );
        let stored_journal = text(
            &db,
            "SELECT encode(journal_watermark, 'hex') AS v FROM trace_storage_state",
        )
        .await;
        let stored_visible = text(
            &db,
            "SELECT encode(visible_watermark, 'hex') AS v FROM trace_storage_state",
        )
        .await;
        let recomputed = encode_journal_watermark(&reread_journal(&db).await).expect("recompute");
        let recomputed_visible =
            encode_visible_watermark(&reread_visible(&db).await).expect("recompute visible");
        assert_eq!(hex::encode(recomputed.digest), stored_journal);
        assert_eq!(hex::encode(report.journal_watermark), stored_journal);
        assert_eq!(recomputed.count, 129);
        assert_eq!(hex::encode(recomputed_visible.digest), stored_visible);
        assert_eq!(recomputed_visible.count, 1);
        assert_eq!(comment_text(&db).await, "mega2-maintenance-id=maint-19");

        refuse(&db, "maint-20", "not legacy").await;
        assert_eq!(state_text(&db).await, "importing");
        assert_eq!(
            text(
                &db,
                "SELECT encode(journal_watermark, 'hex') AS v FROM trace_storage_state",
            )
            .await,
            stored_journal
        );
        assert_eq!(comment_text(&db).await, "mega2-maintenance-id=maint-19");

        exec(
            &db,
            "UPDATE trace_storage_state SET state = 'ready' WHERE singleton",
        )
        .await;
        refuse(&db, "maint-21", "not legacy").await;
        assert_eq!(state_text(&db).await, "ready");
        assert_eq!(
            text(
                &db,
                "SELECT encode(journal_watermark, 'hex') AS v FROM trace_storage_state",
            )
            .await,
            stored_journal
        );

        exec(
            &db,
            "UPDATE trace_storage_state SET state = 'active' WHERE singleton",
        )
        .await;
        refuse(&db, "maint-22", "not legacy").await;
        assert_eq!(state_text(&db).await, "active");
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT journal_count::bigint AS v FROM trace_storage_state",
            )
            .await,
            129
        );
        assert_eq!(
            text(
                &db,
                "SELECT encode(journal_watermark, 'hex') AS v FROM trace_storage_state",
            )
            .await,
            stored_journal
        );
        assert_eq!(
            text(
                &db,
                "SELECT encode(visible_watermark, 'hex') AS v FROM trace_storage_state",
            )
            .await,
            stored_visible
        );
        assert_eq!(comment_text(&db).await, "mega2-maintenance-id=maint-19");
    }

    async fn refuse_abort(db: &DatabaseConnection) {
        let error = abort_typed_maintenance(db)
            .await
            .expect_err("abort stays closed");
        let rendered = error.to_string();
        assert!(rendered.contains("cannot abort"), "{rendered}");
        assert!(!rendered.contains("postgres://"), "{rendered}");
    }

    async fn insert_recovery(db: &DatabaseConnection, maintenance_id: &str) {
        exec(
            db,
            &format!(
                "INSERT INTO trace_typed_recovery (
                    maintenance_id, db_backup_digest, object_backup_digest, recovery_result,
                    journal_watermark, journal_count, visible_watermark, visible_count
                 ) VALUES (
                    '{maintenance_id}',
                    decode(repeat('ab', 32), 'hex'),
                    decode(repeat('cd', 32), 'hex'),
                    'success',
                    decode(repeat('ab', 32), 'hex'),
                    1,
                    decode(repeat('cd', 32), 'hex'),
                    1
                 )"
            ),
        )
        .await;
    }

    #[tokio::test]
    async fn trace_typed_abort_recovery() {
        assert_eq!(
            BEGIN_LOCK_TABLES,
            [
                "trace_stream",
                "trace_checkpoint",
                "trace_object",
                "trace_ref_update",
                "trace_session",
                "trace_resource",
                "trace_code_link",
                "trace_fragment",
                "trace_fragment_membership",
            ]
        );
        let source = std::fs::read_to_string(
            Path::new(env!("CARGO_MANIFEST_DIR"))
                .join("src/jupiter/service/trace_typed_migration_service.rs"),
        )
        .expect("migration service source");
        // Split the needles so this assertion's own text is not counted.
        let lock_needle = ["LOCK", "TABLE"].join(" ");
        let call_needle = format!("{}(connection).await?;", "open_maintenance_locks");
        assert_eq!(source.matches(&lock_needle).count(), 1);
        assert_eq!(source.matches(&call_needle).count(), 5);

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        prepare_keyset_indexes(&db).await.expect("indexes");
        refuse_abort(&db).await;
        assert_eq!(state_text(&db).await, "legacy");

        let stream = uid();
        let tip = sha1_oid(0x51);
        insert_stream(&db, &stream, Some(&tip)).await;
        insert_journal(&db, &stream, 1, &tip).await;
        exec(
            &db,
            &format!(
                "INSERT INTO trace_object (id, stream_id, hash_kind, oid, visible)
                 VALUES ('{}', '{stream}', 'sha1', '{tip}', true)",
                uid()
            ),
        )
        .await;
        begin_typed_maintenance(&db, "maint-19")
            .await
            .expect("begin");
        exec(
            &db,
            &format!(
                "INSERT INTO trace_git_object (
                    stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes
                 ) VALUES ('{stream}', 'sha1', '{tip}', 'commit', 4, decode('61626364', 'hex'))"
            ),
        )
        .await;
        let mut cursors = String::from(
            "INSERT INTO trace_typed_import_cursor (stream_id, hash_kind, oid) VALUES ",
        );
        for index in 0..129 {
            if index > 0 {
                cursors.push(',');
            }
            cursors.push_str(&format!("('{stream}', 'sha1', '{index:040x}')"));
        }
        exec(&db, &cursors).await;
        insert_recovery(&db, "maint-19").await;
        insert_recovery(&db, "other-round").await;
        let objects = scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_object").await;
        let journals = scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_ref_update").await;
        let typed = scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await;
        let typed_raw = text(
            &db,
            "SELECT encode(raw_bytes, 'hex') AS v FROM trace_git_object",
        )
        .await;

        let aborted = abort_typed_maintenance(&db).await.expect("abort importing");
        assert_eq!(aborted.state, "legacy");
        assert_legacy_clean(&db).await;
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor",
            )
            .await,
            0
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_recovery WHERE maintenance_id = 'maint-19'",
            )
            .await,
            0
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_recovery WHERE maintenance_id = 'other-round'",
            )
            .await,
            1
        );
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_object").await,
            objects
        );
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_ref_update").await,
            journals
        );
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            typed
        );
        assert_eq!(
            text(
                &db,
                "SELECT encode(raw_bytes, 'hex') AS v FROM trace_git_object",
            )
            .await,
            typed_raw
        );

        begin_typed_maintenance(&db, "maint-ready")
            .await
            .expect("begin for ready");
        exec(
            &db,
            "UPDATE trace_storage_state SET state = 'ready' WHERE singleton",
        )
        .await;
        exec(
            &db,
            &format!(
                "INSERT INTO trace_typed_import_cursor (stream_id, hash_kind, oid)
                 VALUES ('{stream}', 'sha1', '{}')",
                sha1_oid(0x61)
            ),
        )
        .await;
        insert_recovery(&db, "maint-ready").await;
        abort_typed_maintenance(&db).await.expect("abort ready");
        assert_legacy_clean(&db).await;
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor",
            )
            .await,
            0
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_recovery WHERE maintenance_id = 'maint-ready'",
            )
            .await,
            0
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_recovery WHERE maintenance_id = 'other-round'",
            )
            .await,
            1
        );
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            typed
        );
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_object").await,
            objects
        );

        begin_typed_maintenance(&db, "maint-active")
            .await
            .expect("begin for active");
        let watermark = text(
            &db,
            "SELECT encode(journal_watermark, 'hex') AS v FROM trace_storage_state",
        )
        .await;
        exec(
            &db,
            "UPDATE trace_storage_state SET state = 'active' WHERE singleton",
        )
        .await;
        exec(
            &db,
            &format!(
                "INSERT INTO trace_typed_import_cursor (stream_id, hash_kind, oid)
                 VALUES ('{stream}', 'sha1', '{}')",
                sha1_oid(0x62)
            ),
        )
        .await;
        refuse_abort(&db).await;
        assert_eq!(state_text(&db).await, "active");
        assert_eq!(
            text(
                &db,
                "SELECT encode(journal_watermark, 'hex') AS v FROM trace_storage_state",
            )
            .await,
            watermark
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor",
            )
            .await,
            1
        );
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            typed
        );
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_object").await,
            objects
        );
    }

    fn limits_from(
        values: [&str; 6],
    ) -> crate::jupiter::storage::trace_typed_storage::ImportCapacityLimits {
        let flags = [
            "--wal-increment-limit",
            "--archive-delay-limit",
            "--data-probe-id",
            "--data-free-floor",
            "--sample-max-age",
            "--orphan-threshold",
        ];
        let mut args = vec!["storage".to_owned(), "import".to_owned()];
        for (flag, value) in flags.iter().zip(values) {
            args.push((*flag).to_owned());
            args.push(value.to_owned());
        }
        let matches = crate::commands::traces::storage_cli()
            .try_get_matches_from(args)
            .expect("import arguments");
        let import = matches.subcommand_matches("import").expect("import");
        crate::commands::traces::import_limits(import).expect("limits")
    }

    async fn put_member(
        db: &DatabaseConnection,
        store: &crate::jupiter::storage::object_storage::MegaObjectStorageWrapper,
        stream: &str,
        object_type: &str,
        payload: &[u8],
        visible: bool,
    ) -> String {
        let oid = crate::jupiter::storage::trace_object_storage::git_object_oid(
            "sha1",
            object_type,
            payload,
        )
        .expect("oid");
        crate::jupiter::storage::trace_object_storage::put_raw(
            store, stream, "sha1", &oid, payload,
        )
        .await
        .expect("put raw");
        exec(
            db,
            &format!(
                "INSERT INTO trace_object (id, stream_id, hash_kind, oid, visible)
                 VALUES ('{}', '{stream}', 'sha1', '{oid}', {visible})",
                uid()
            ),
        )
        .await;
        oid
    }

    async fn membership_rows(db: &DatabaseConnection) -> Vec<String> {
        let rows = db
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT stream_id || ' ' || hash_kind || ' ' || oid || ' ' || visible::text AS v \
                 FROM trace_object \
                 ORDER BY stream_id COLLATE \"C\", hash_kind COLLATE \"C\", oid COLLATE \"C\""
                    .to_owned(),
            ))
            .await
            .expect("membership");
        rows.into_iter()
            .map(|row| row.try_get("", "v").expect("membership row"))
            .collect()
    }

    fn fresh_sample(probe: &str, free_bytes: i64) -> String {
        format!(
            "DELETE FROM mega2_volume_reading WHERE probe_id = '{probe}'; \
             INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id) \
             VALUES ('{probe}', {free_bytes}, 1, clock_timestamp(), '{probe}')"
        )
    }

    #[tokio::test]
    async fn trace_typed_import_resume() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        prepare_keyset_indexes(&db).await.expect("indexes");
        let stream = uid();
        insert_stream(&db, &stream, None).await;
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        let commit_payload = b"commit-body\n";
        let tree_payload = b"tree-body";
        let commit_oid = put_member(&db, &store, &stream, "commit", commit_payload, true).await;
        let tree_oid = put_member(&db, &store, &stream, "tree", tree_payload, true).await;
        for index in 0..127 {
            let payload = format!("blob-{index:04}");
            put_member(&db, &store, &stream, "blob", payload.as_bytes(), true).await;
        }
        let hidden = put_member(&db, &store, &stream, "blob", b"hidden-body", false).await;
        let membership = membership_rows(&db).await;
        begin_typed_maintenance(&db, "maint-import")
            .await
            .expect("begin");
        exec(&db, &fresh_sample("probe-resume", 1000)).await;
        let open = |wal| crate::jupiter::storage::trace_typed_storage::ImportCapacityLimits {
            wal_increment_limit: wal,
            archive_delay_limit: i64::MAX,
            data_probe_id: "probe-resume".to_owned(),
            data_free_floor: 0,
            sample_max_age_seconds: i64::MAX,
            orphan_threshold: i64::MAX,
        };
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(120);
        let first = import_visible_history(&db, &store, &open(0), deadline)
            .await
            .expect("first import");
        assert_eq!(first.committed_objects, 128, "{first:?}");
        match first.stop {
            Some(ImportStop::Capacity(
                crate::jupiter::storage::trace_typed_storage::ImportPageStop::WalIncrement {
                    limit,
                    increment,
                },
            )) => {
                assert_eq!(limit, 0);
                assert!(increment > 0, "increment {increment}");
            }
            other => panic!("expected wal stop, got {other:?}"),
        }
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            128
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor"
            )
            .await,
            128
        );
        assert_eq!(membership_rows(&db).await, membership);
        let resumed = import_visible_history(&db, &store, &open(0), deadline)
            .await
            .expect("resume");
        assert_eq!(resumed.stop, None, "{resumed:?}");
        assert_eq!(resumed.committed_objects, 1);
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            129
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor"
            )
            .await,
            129
        );
        let repeated = import_visible_history(&db, &store, &open(0), deadline)
            .await
            .expect("repeat");
        assert_eq!(repeated.committed_objects, 0);
        assert_eq!(repeated.stop, None);
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            129
        );
        assert_eq!(
            text(
                &db,
                &format!(
                    "SELECT object_type AS v FROM trace_git_object WHERE oid = '{commit_oid}'"
                ),
            )
            .await,
            "commit"
        );
        assert_eq!(
            text(
                &db,
                &format!("SELECT object_type AS v FROM trace_git_object WHERE oid = '{tree_oid}'"),
            )
            .await,
            "tree"
        );
        assert_eq!(
            scalar_i64(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM trace_git_object WHERE oid = '{hidden}'"
                ),
            )
            .await,
            0
        );
        assert_eq!(membership_rows(&db).await, membership);
        let typed_before = 129;
        let cursor_before = 129;
        exec(
            &db,
            "UPDATE trace_storage_state SET visible_count = visible_count + 1 WHERE singleton",
        )
        .await;
        let changed = import_visible_history(&db, &store, &open(i64::MAX), deadline)
            .await
            .expect_err("watermark changed");
        let rendered = changed.to_string();
        assert!(rendered.contains("run begin again"), "{rendered}");
        assert!(!rendered.contains("postgres://"), "{rendered}");
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            typed_before
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor"
            )
            .await,
            cursor_before
        );
        assert_eq!(membership_rows(&db).await, membership);
        abort_typed_maintenance(&db).await.expect("abort");
        begin_typed_maintenance(&db, "maint-import-again")
            .await
            .expect("begin again");
        let again = import_visible_history(&db, &store, &open(i64::MAX), deadline)
            .await
            .expect("import after begin");
        assert_eq!(again.stop, None, "{again:?}");
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            129
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor"
            )
            .await,
            129
        );
        assert_eq!(membership_rows(&db).await, membership);
    }

    #[tokio::test]
    async fn trace_typed_import_args() {
        let flags = [
            "--wal-increment-limit",
            "--archive-delay-limit",
            "--data-probe-id",
            "--data-free-floor",
            "--sample-max-age",
            "--orphan-threshold",
        ];
        let values = ["9", "8", "probe-args", "11", "30", "4"];
        for skip in 0..flags.len() {
            let mut args = vec!["storage".to_owned(), "import".to_owned()];
            for (index, flag) in flags.iter().enumerate() {
                if index == skip {
                    continue;
                }
                args.push((*flag).to_owned());
                args.push(values[index].to_owned());
            }
            let error = crate::commands::traces::storage_cli()
                .try_get_matches_from(&args)
                .expect_err("missing flag");
            let rendered = error.to_string();
            assert!(rendered.contains(flags[skip]), "{rendered}");
            assert!(!rendered.contains("postgres://"), "{rendered}");
        }
        let parsed = limits_from(["9", "8", "probe-args", "11", "30", "4"]);
        assert_eq!(parsed.wal_increment_limit, 9);
        assert_eq!(parsed.archive_delay_limit, 8);
        assert_eq!(parsed.data_probe_id, "probe-args");
        assert_eq!(parsed.data_free_floor, 11);
        assert_eq!(parsed.sample_max_age_seconds, 30);
        assert_eq!(parsed.orphan_threshold, 4);

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        prepare_keyset_indexes(&db).await.expect("indexes");
        let stream = uid();
        insert_stream(&db, &stream, None).await;
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        put_member(&db, &store, &stream, "blob", b"historical", true).await;
        let membership = membership_rows(&db).await;
        begin_typed_maintenance(&db, "maint-args")
            .await
            .expect("begin");
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(60);

        let missing = import_visible_history(
            &db,
            &store,
            &limits_from(["100", "100", "other-probe", "0", "100", "100"]),
            deadline,
        )
        .await
        .expect("missing probe");
        assert_eq!(missing.committed_objects, 0);
        assert_eq!(
            missing.stop,
            Some(ImportStop::Capacity(
                crate::jupiter::storage::trace_typed_storage::ImportPageStop::ProbeFailed
            ))
        );

        exec(&db, &fresh_sample("probe-args", 10)).await;
        let low = import_visible_history(
            &db,
            &store,
            &limits_from(["100", "100", "probe-args", "11", "3600", "100"]),
            deadline,
        )
        .await
        .expect("low floor");
        assert_eq!(
            low.stop,
            Some(ImportStop::Capacity(
                crate::jupiter::storage::trace_typed_storage::ImportPageStop::VolumeFree {
                    free_bytes: 10,
                    floor: 11,
                }
            ))
        );

        exec(
            &db,
            "DELETE FROM mega2_volume_reading WHERE probe_id = 'probe-args'; \
             INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id) \
             VALUES ('probe-args', 1000, 1, clock_timestamp() - interval '1 hour', 'probe-args')",
        )
        .await;
        let stale = import_visible_history(
            &db,
            &store,
            &limits_from(["100", "100", "probe-args", "0", "0", "100"]),
            deadline,
        )
        .await
        .expect("stale sample");
        assert_eq!(
            stale.stop,
            Some(ImportStop::Capacity(
                crate::jupiter::storage::trace_typed_storage::ImportPageStop::ProbeFailed
            ))
        );

        exec(&db, &fresh_sample("probe-args", 1000)).await;
        let delayed = import_visible_history(
            &db,
            &store,
            &limits_from(["100", "-1", "probe-args", "0", "3600", "100"]),
            deadline,
        )
        .await
        .expect("archive delay");
        match delayed.stop {
            Some(ImportStop::Capacity(
                crate::jupiter::storage::trace_typed_storage::ImportPageStop::ArchiveDelay {
                    limit,
                    delay_seconds,
                },
            )) => {
                assert_eq!(limit, -1);
                assert!(delay_seconds > limit, "{delay_seconds}");
            }
            other => panic!("expected archive delay, got {other:?}"),
        }

        let wal = import_visible_history(
            &db,
            &store,
            &limits_from(["-1", "100000", "probe-args", "0", "3600", "100"]),
            deadline,
        )
        .await
        .expect("wal limit");
        assert_eq!(
            wal.stop,
            Some(ImportStop::Capacity(
                crate::jupiter::storage::trace_typed_storage::ImportPageStop::WalIncrement {
                    increment: 0,
                    limit: -1,
                }
            ))
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor"
            )
            .await,
            0
        );

        exec(
            &db,
            &format!(
                "INSERT INTO trace_git_object (stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes)
                 VALUES ('{stream}', 'sha1', '{:040x}', 'blob', 1, NULL),
                        ('{stream}', 'sha1', '{:040x}', 'commit', 1, decode('61', 'hex'))",
                1, 2
            ),
        )
        .await;
        let orphans = import_visible_history(
            &db,
            &store,
            &limits_from(["100", "100000", "probe-args", "0", "3600", "0"]),
            deadline,
        )
        .await
        .expect("orphans");
        assert_eq!(
            orphans.stop,
            Some(ImportStop::Capacity(
                crate::jupiter::storage::trace_typed_storage::ImportPageStop::OrphanRows {
                    counted: 1,
                    threshold: 0,
                }
            ))
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor"
            )
            .await,
            0
        );
        assert_eq!(membership_rows(&db).await, membership);

        let imported = import_visible_history(
            &db,
            &store,
            &limits_from(["100", "100000", "probe-args", "0", "3600", "5"]),
            deadline,
        )
        .await
        .expect("import");
        assert_eq!(imported.stop, None, "{imported:?}");
        assert_eq!(imported.committed_objects, 1);
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            3
        );
        assert_eq!(membership_rows(&db).await, membership);
        let rendered = format!("{imported:?}");
        assert!(!rendered.contains("postgres://"), "{rendered}");
    }

    async fn storage_state(db: &DatabaseConnection) -> String {
        text(db, "SELECT state AS v FROM trace_storage_state").await
    }

    async fn back_to_legacy(db: &DatabaseConnection) {
        exec(
            db,
            "UPDATE trace_storage_state \
             SET state = 'legacy', \
                 journal_watermark = NULL, \
                 journal_count = NULL, \
                 visible_watermark = NULL, \
                 visible_count = NULL \
             WHERE singleton",
        )
        .await;
    }

    fn open_verify_limits() -> crate::jupiter::storage::trace_typed_storage::ImportCapacityLimits {
        crate::jupiter::storage::trace_typed_storage::ImportCapacityLimits {
            wal_increment_limit: i64::MAX,
            archive_delay_limit: i64::MAX,
            data_probe_id: "probe-verify".to_owned(),
            data_free_floor: 0,
            sample_max_age_seconds: i64::MAX,
            orphan_threshold: i64::MAX,
        }
    }

    #[tokio::test]
    async fn trace_typed_verify_history() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        prepare_keyset_indexes(&db).await.expect("indexes");
        let stream = uid();
        insert_stream(&db, &stream, None).await;
        begin_typed_maintenance(&db, "maint-verify-empty")
            .await
            .expect("empty begin");
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(120);
        let empty = verify_visible_history(
            &db,
            &crate::jupiter::storage::object_storage::mock_object_storage(),
            false,
            deadline,
        )
        .await
        .expect("empty verify");
        assert_eq!(empty.visible_count, 0);
        assert_eq!(
            empty.visible_watermark,
            trace_storage_state_storage::empty_watermark_digest()
        );
        assert!(!empty.read_only);
        assert_eq!(storage_state(&db).await, "importing");
        let empty_ro = verify_visible_history(
            &db,
            &crate::jupiter::storage::object_storage::mock_object_storage(),
            true,
            deadline,
        )
        .await
        .expect("empty read-only");
        assert!(empty_ro.read_only);
        assert_eq!(empty_ro.visible_count, 0);
        assert_eq!(storage_state(&db).await, "importing");

        back_to_legacy(&db).await;
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        let commit_payload = b"commit-body\n";
        let tree_payload = b"tree-body";
        let blob_payload = b"blob-body";
        let commit_oid = put_member(&db, &store, &stream, "commit", commit_payload, true).await;
        let tree_oid = put_member(&db, &store, &stream, "tree", tree_payload, true).await;
        let blob_oid = put_member(&db, &store, &stream, "blob", blob_payload, true).await;
        let hidden = put_member(&db, &store, &stream, "blob", b"hidden-body", false).await;
        let membership = membership_rows(&db).await;
        let begun = begin_typed_maintenance(&db, "maint-verify")
            .await
            .expect("begin");
        assert_eq!(begun.visible_count, 3);
        exec(&db, &fresh_sample("probe-verify", 1000)).await;
        let imported = import_visible_history(&db, &store, &open_verify_limits(), deadline)
            .await
            .expect("import");
        assert_eq!(imported.stop, None, "{imported:?}");
        assert_eq!(imported.committed_objects, 3);
        let verified = verify_visible_history(&db, &store, false, deadline)
            .await
            .expect("verify");
        assert_eq!(verified.visible_count, 3);
        assert_eq!(verified.visible_watermark, begun.visible_watermark);
        assert!(!verified.read_only);
        assert_eq!(storage_state(&db).await, "importing");
        assert_eq!(membership_rows(&db).await, membership);
        let commit_raw = raw_column(&db, &commit_oid).await;
        let tree_raw = raw_column(&db, &tree_oid).await;
        assert_eq!(commit_raw.as_deref(), Some(commit_payload.as_slice()));
        assert_eq!(tree_raw.as_deref(), Some(tree_payload.as_slice()));
        assert_eq!(
            scalar_i64(
                &db,
                &format!(
                    "SELECT size_bytes::bigint AS v FROM trace_git_object WHERE oid = '{blob_oid}'"
                ),
            )
            .await,
            blob_payload.len() as i64
        );
        assert_eq!(
            scalar_i64(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM trace_git_object WHERE oid = '{hidden}'"
                ),
            )
            .await,
            0
        );
        let readonly = verify_visible_history(&db, &store, true, deadline)
            .await
            .expect("read-only");
        assert!(readonly.read_only);
        assert_eq!(readonly.visible_watermark, begun.visible_watermark);
        assert_eq!(storage_state(&db).await, "importing");

        back_to_legacy(&db).await;
        let bad_commit = b"good-commit";
        let bad_commit_oid = put_member(&db, &store, &stream, "commit", bad_commit, true).await;
        let wrong_raw = b"xxxx";
        exec(
            &db,
            &format!(
                "INSERT INTO trace_git_object (stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes) \
                 VALUES ('{stream}', 'sha1', '{bad_commit_oid}', 'commit', {}, decode('78787878', 'hex'))",
                wrong_raw.len()
            ),
        )
        .await;
        begin_typed_maintenance(&db, "maint-verify-bytes")
            .await
            .expect("begin bytes");
        let bytes_err = verify_visible_history(&db, &store, false, deadline)
            .await
            .expect_err("byte mismatch");
        let bytes_text = bytes_err.to_string();
        assert!(
            bytes_text.contains("typed commit/tree bytes differ"),
            "{bytes_text}"
        );
        assert!(!bytes_text.contains("postgres://"), "{bytes_text}");
        assert_eq!(storage_state(&db).await, "importing");
        let bytes_ro = verify_visible_history(&db, &store, true, deadline)
            .await
            .expect_err("read-only byte mismatch");
        assert!(
            bytes_ro
                .to_string()
                .contains("typed commit/tree bytes differ")
        );
        assert_eq!(storage_state(&db).await, "importing");

        let size_db = fresh_verify_db().await;
        let size_stream = uid();
        insert_stream(&size_db, &size_stream, None).await;
        let size_store = crate::jupiter::storage::object_storage::mock_object_storage();
        let size_body = b"abcd";
        let size_oid =
            put_member(&size_db, &size_store, &size_stream, "blob", size_body, true).await;
        exec(
            &size_db,
            &format!(
                "INSERT INTO trace_git_object (stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes) \
                 VALUES ('{size_stream}', 'sha1', '{size_oid}', 'blob', 9, NULL)"
            ),
        )
        .await;
        begin_typed_maintenance(&size_db, "maint-verify-size")
            .await
            .expect("begin size");
        let size_err = verify_visible_history(&size_db, &size_store, false, deadline)
            .await
            .expect_err("size mismatch");
        let size_text = size_err.to_string();
        assert!(
            size_text.contains("blob witness size differs"),
            "{size_text}"
        );
        assert_eq!(storage_state(&size_db).await, "importing");

        let missing_db = fresh_verify_db().await;
        let missing_stream = uid();
        insert_stream(&missing_db, &missing_stream, None).await;
        let missing_store = crate::jupiter::storage::object_storage::mock_object_storage();
        put_member(
            &missing_db,
            &missing_store,
            &missing_stream,
            "blob",
            b"absent-typed",
            true,
        )
        .await;
        begin_typed_maintenance(&missing_db, "maint-verify-missing")
            .await
            .expect("begin missing");
        let missing_err = verify_visible_history(&missing_db, &missing_store, false, deadline)
            .await
            .expect_err("missing typed row");
        let missing_text = missing_err.to_string();
        assert!(
            missing_text.contains("visible member has no typed row"),
            "{missing_text}"
        );
        assert!(!missing_text.contains("postgres://"), "{missing_text}");
        assert_eq!(storage_state(&missing_db).await, "importing");
    }

    #[tokio::test]
    async fn trace_typed_ready_gate() {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(120);
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        let legacy = fresh_verify_db().await;
        let legacy_err = ready_typed_history(&legacy, &store, deadline)
            .await
            .expect_err("legacy ready");
        let legacy_text = legacy_err.to_string();
        assert!(
            legacy_text.contains("storage state is not importing"),
            "{legacy_text}"
        );
        assert!(!legacy_text.contains("postgres://"), "{legacy_text}");
        assert_eq!(storage_state(&legacy).await, "legacy");

        let db = fresh_verify_db().await;
        begin_typed_maintenance(&db, "maint-ready-empty")
            .await
            .expect("empty begin");
        let begun = begin_report(&db).await;
        let digest_err = commit_ready(
            &db,
            &VerifyReport {
                visible_watermark: [0u8; 32],
                visible_count: begun.visible_count,
                read_only: false,
            },
        )
        .await
        .expect_err("visible digest");
        let digest_text = digest_err.to_string();
        assert!(
            digest_text.contains("visible watermark does not match the verify result"),
            "{digest_text}"
        );
        assert_eq!(storage_state(&db).await, "importing");
        let count_err = commit_ready(
            &db,
            &VerifyReport {
                visible_watermark: begun.visible_watermark,
                visible_count: begun.visible_count + 1,
                read_only: false,
            },
        )
        .await
        .expect_err("visible count");
        assert!(
            count_err
                .to_string()
                .contains("visible count does not match the verify result"),
            "{count_err}"
        );
        assert_eq!(storage_state(&db).await, "importing");
        exec(
            &db,
            "UPDATE trace_storage_state \
             SET journal_watermark = decode('0000000000000000000000000000000000000000000000000000000000000000', 'hex') \
             WHERE singleton",
        )
        .await;
        let journal_err = commit_ready(&db, &matching_report(&begun))
            .await
            .expect_err("journal watermark");
        assert!(
            journal_err
                .to_string()
                .contains("journal watermark does not match W0"),
            "{journal_err}"
        );
        assert_eq!(storage_state(&db).await, "importing");
        exec(
            &db,
            &format!(
                "UPDATE trace_storage_state \
                 SET journal_watermark = decode('{}', 'hex'), journal_count = journal_count + 1 \
                 WHERE singleton",
                hex32(&begun.journal_watermark)
            ),
        )
        .await;
        let journal_count_err = commit_ready(&db, &matching_report(&begun))
            .await
            .expect_err("journal count");
        assert!(
            journal_count_err
                .to_string()
                .contains("journal count does not match W0"),
            "{journal_count_err}"
        );
        assert_eq!(storage_state(&db).await, "importing");
        exec(
            &db,
            &format!(
                "UPDATE trace_storage_state SET journal_count = {} WHERE singleton",
                begun.journal_count
            ),
        )
        .await;
        let readonly_err = commit_ready(
            &db,
            &VerifyReport {
                visible_watermark: begun.visible_watermark,
                visible_count: begun.visible_count,
                read_only: true,
            },
        )
        .await
        .expect_err("read-only report");
        assert!(
            readonly_err
                .to_string()
                .contains("verify report is read-only"),
            "{readonly_err}"
        );
        assert_eq!(storage_state(&db).await, "importing");
        let ready = ready_typed_history(&db, &store, deadline)
            .await
            .expect("empty ready");
        assert_eq!(ready.state, "ready");
        assert_eq!(ready.journal_watermark, begun.journal_watermark);
        assert_eq!(ready.journal_count, begun.journal_count);
        assert_eq!(ready.visible_watermark, begun.visible_watermark);
        assert_eq!(ready.visible_count, 0);
        assert_eq!(
            ready.visible_watermark,
            trace_storage_state_storage::empty_watermark_digest()
        );
        assert_eq!(storage_state(&db).await, "ready");
        let rejected = verify_visible_history(&db, &store, false, deadline)
            .await
            .expect_err("ready verify");
        let rejected_text = rejected.to_string();
        assert!(
            rejected_text.contains("non-read-only verify rejects this storage state"),
            "{rejected_text}"
        );
        assert!(!rejected_text.contains("postgres://"), "{rejected_text}");
        assert_eq!(storage_state(&db).await, "ready");
        let again = verify_visible_history(&db, &store, true, deadline)
            .await
            .expect("ready read-only");
        assert!(again.read_only);
        assert_eq!(again.visible_count, 0);
        assert_eq!(storage_state(&db).await, "ready");
        let second = ready_typed_history(&db, &store, deadline)
            .await
            .expect_err("second ready");
        assert!(
            second
                .to_string()
                .contains("non-read-only verify rejects this storage state"),
            "{second}"
        );
        assert_eq!(storage_state(&db).await, "ready");

        let active = fresh_verify_db().await;
        begin_typed_maintenance(&active, "maint-ready-active")
            .await
            .expect("active begin");
        exec(
            &active,
            "UPDATE trace_storage_state SET state = 'active' WHERE singleton",
        )
        .await;
        let active_err = ready_typed_history(&active, &store, deadline)
            .await
            .expect_err("active ready");
        assert!(
            active_err
                .to_string()
                .contains("non-read-only verify rejects this storage state"),
            "{active_err}"
        );
        assert_eq!(storage_state(&active).await, "active");

        back_to_legacy(&db).await;
        let stream = uid();
        insert_stream(&db, &stream, None).await;
        let payload = b"ready-blob";
        let oid = put_member(&db, &store, &stream, "blob", payload, true).await;
        let hidden = put_member(&db, &store, &stream, "blob", b"hidden-ready", false).await;
        let membership = membership_rows(&db).await;
        let imported_begin = begin_typed_maintenance(&db, "maint-ready-member")
            .await
            .expect("member begin");
        assert_eq!(imported_begin.visible_count, 1);
        exec(&db, &fresh_sample("probe-verify", 1000)).await;
        let imported = import_visible_history(&db, &store, &open_verify_limits(), deadline)
            .await
            .expect("import");
        assert_eq!(imported.stop, None, "{imported:?}");
        assert_eq!(imported.committed_objects, 1);
        let compared = verify_visible_history(&db, &store, true, deadline)
            .await
            .expect("compare");
        assert_eq!(storage_state(&db).await, "importing");
        let moved = ready_typed_history(&db, &store, deadline)
            .await
            .expect("member ready");
        assert_eq!(moved.state, "ready");
        assert_eq!(moved.journal_watermark, imported_begin.journal_watermark);
        assert_eq!(moved.journal_count, imported_begin.journal_count);
        assert_eq!(moved.visible_watermark, compared.visible_watermark);
        assert_eq!(moved.visible_count, compared.visible_count);
        assert_eq!(moved.visible_count, 1);
        assert_eq!(storage_state(&db).await, "ready");
        assert_eq!(membership_rows(&db).await, membership);
        assert_eq!(
            scalar_i64(
                &db,
                &format!(
                    "SELECT size_bytes::bigint AS v FROM trace_git_object WHERE oid = '{oid}'"
                ),
            )
            .await,
            payload.len() as i64
        );
        assert_eq!(
            scalar_i64(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM trace_git_object WHERE oid = '{hidden}'"
                ),
            )
            .await,
            0
        );
        let stayed = verify_visible_history(&db, &store, false, deadline)
            .await
            .expect_err("member ready verify");
        assert!(
            stayed
                .to_string()
                .contains("non-read-only verify rejects this storage state")
        );
        assert_eq!(storage_state(&db).await, "ready");
    }

    #[tokio::test]
    async fn trace_typed_record_recovery() {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(120);
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        let receipt = b"continuous-archive: wal-shipping\nrpo: 5m\nrestore-drill: 2026-12-02\n";
        let source = trace_storage_state_storage::evidence_digest(receipt);
        let db_digest = [0x11u8; 32];
        let object_digest = [0x22u8; 32];
        assert_ne!(db_digest, object_digest);
        assert_eq!(
            trace_storage_state_storage::recovery_receipt(
                b"point-in-time-recovery: base-backup\nrpo: 5m\nrestore-drill: 2026-12-02\n"
            ),
            trace_storage_state_storage::RecoveryReceipt::Ok,
        );
        assert_eq!(
            trace_storage_state_storage::recovery_receipt(
                b"continuous-archive: \nrpo: 5m\nrestore-drill: 2026-12-02\n"
            ),
            trace_storage_state_storage::RecoveryReceipt::MissingArchive,
        );

        let legacy = fresh_verify_db().await;
        let legacy_err = record_typed_recovery(
            &legacy,
            recovery_input("maint-legacy", receipt, &source, &db_digest, &object_digest),
        )
        .await
        .expect_err("legacy recovery");
        let legacy_text = legacy_err.to_string();
        assert!(
            legacy_text.contains("storage state is not ready"),
            "{legacy_text}"
        );
        assert!(!legacy_text.contains("postgres://"), "{legacy_text}");
        assert_eq!(storage_state(&legacy).await, "legacy");
        assert_eq!(recovery_count(&legacy).await, 0);

        let importing = fresh_verify_db().await;
        begin_typed_maintenance(&importing, "maint-importing")
            .await
            .expect("importing begin");
        let importing_err = record_typed_recovery(
            &importing,
            recovery_input(
                "maint-importing",
                receipt,
                &source,
                &db_digest,
                &object_digest,
            ),
        )
        .await
        .expect_err("importing recovery");
        assert!(
            importing_err
                .to_string()
                .contains("storage state is not ready"),
            "{importing_err}"
        );
        assert_eq!(storage_state(&importing).await, "importing");
        assert_eq!(recovery_count(&importing).await, 0);

        let active = fresh_verify_db().await;
        begin_typed_maintenance(&active, "maint-active")
            .await
            .expect("active begin");
        exec(
            &active,
            "UPDATE trace_storage_state SET state = 'active' WHERE singleton",
        )
        .await;
        let active_err = record_typed_recovery(
            &active,
            recovery_input("maint-active", receipt, &source, &db_digest, &object_digest),
        )
        .await
        .expect_err("active recovery");
        assert!(
            active_err
                .to_string()
                .contains("storage state is not ready"),
            "{active_err}"
        );
        assert_eq!(storage_state(&active).await, "active");
        assert_eq!(recovery_count(&active).await, 0);

        let db = fresh_verify_db().await;
        let begun = begin_typed_maintenance(&db, "maint-recovery")
            .await
            .expect("ready begin");
        let ready = ready_typed_history(&db, &store, deadline)
            .await
            .expect("ready");
        assert_eq!(ready.state, "ready");
        assert_eq!(ready.journal_watermark, begun.journal_watermark);
        assert_eq!(ready.visible_watermark, begun.visible_watermark);
        assert_eq!(storage_state(&db).await, "ready");

        let mut wrong = source;
        wrong[0] ^= 0xff;
        let digest_err = record_typed_recovery(
            &db,
            recovery_input(
                "maint-recovery",
                receipt,
                &wrong,
                &db_digest,
                &object_digest,
            ),
        )
        .await
        .expect_err("digest");
        let digest_text = digest_err.to_string();
        assert!(
            digest_text.contains("evidence digest does not match the source digest"),
            "{digest_text}"
        );
        assert!(!digest_text.contains("postgres://"), "{digest_text}");
        assert_eq!(storage_state(&db).await, "ready");
        assert_eq!(recovery_count(&db).await, 0);

        let bare = b"note: none\n";
        let bare_digest = trace_storage_state_storage::evidence_digest(bare);
        let bare_err = record_typed_recovery(
            &db,
            recovery_input(
                "maint-recovery",
                bare,
                &bare_digest,
                &db_digest,
                &object_digest,
            ),
        )
        .await
        .expect_err("receipt");
        assert!(
            bare_err
                .to_string()
                .contains("evidence lacks a continuous archive or point-in-time recovery"),
            "{bare_err}"
        );
        assert_eq!(storage_state(&db).await, "ready");
        assert_eq!(recovery_count(&db).await, 0);

        let other_err = record_typed_recovery(
            &db,
            recovery_input("maint-other", receipt, &source, &db_digest, &object_digest),
        )
        .await
        .expect_err("other maintenance");
        assert!(
            other_err
                .to_string()
                .contains("maintenance id does not match this generation"),
            "{other_err}"
        );
        assert_eq!(storage_state(&db).await, "ready");
        assert_eq!(recovery_count(&db).await, 0);

        let recorded = record_typed_recovery(
            &db,
            recovery_input(
                "maint-recovery",
                receipt,
                &source,
                &db_digest,
                &object_digest,
            ),
        )
        .await
        .expect("record");
        assert_eq!(recorded.maintenance_id, "maint-recovery");
        assert_eq!(recorded.db_backup_digest, db_digest);
        assert_eq!(recorded.object_backup_digest, object_digest);
        assert_eq!(recorded.recovery_result, "success");
        assert_eq!(recorded.journal_watermark, begun.journal_watermark);
        assert_eq!(recorded.journal_count, begun.journal_count);
        assert_eq!(recorded.visible_watermark, begun.visible_watermark);
        assert_eq!(recorded.visible_count, begun.visible_count);
        assert_eq!(recorded.visible_count, ready.visible_count);
        assert_eq!(recorded.journal_count, ready.journal_count);
        let row = recovery_row(&db).await;
        assert_eq!(row.maintenance_id, recorded.maintenance_id);
        assert_eq!(row.db_backup_digest.as_slice(), recorded.db_backup_digest);
        assert_eq!(
            row.object_backup_digest.as_slice(),
            recorded.object_backup_digest
        );
        assert_eq!(row.recovery_result, "success");
        assert_eq!(row.journal_watermark.as_slice(), recorded.journal_watermark);
        assert_eq!(row.journal_count, recorded.journal_count);
        assert_eq!(row.visible_watermark.as_slice(), recorded.visible_watermark);
        assert_eq!(row.visible_count, recorded.visible_count);
        assert!(row.created);
        assert_eq!(storage_state(&db).await, "ready");
        assert_eq!(recovery_count(&db).await, 1);

        let duplicate = record_typed_recovery(
            &db,
            recovery_input(
                "maint-recovery",
                receipt,
                &source,
                &db_digest,
                &object_digest,
            ),
        )
        .await
        .expect_err("duplicate");
        let duplicate_text = duplicate.to_string();
        assert!(
            duplicate_text.contains("maintenance id is already recorded"),
            "{duplicate_text}"
        );
        assert!(!duplicate_text.contains("postgres://"), "{duplicate_text}");
        assert_eq!(storage_state(&db).await, "ready");
        assert_eq!(recovery_count(&db).await, 1);
        let again = recovery_row(&db).await;
        assert_eq!(again.maintenance_id, row.maintenance_id);
        assert_eq!(again.db_backup_digest, row.db_backup_digest);
        assert_eq!(again.object_backup_digest, row.object_backup_digest);
        assert_eq!(again.recovery_result, row.recovery_result);
        assert_eq!(again.journal_watermark, row.journal_watermark);
        assert_eq!(again.journal_count, row.journal_count);
        assert_eq!(again.visible_watermark, row.visible_watermark);
        assert_eq!(again.visible_count, row.visible_count);
        let rendered = format!("{recorded:?} {duplicate_text}");
        assert!(!rendered.contains("postgres://"), "{rendered}");
    }

    fn recovery_input<'a>(
        maintenance_id: &'a str,
        evidence: &'a [u8],
        source_digest: &'a [u8; 32],
        db_backup_digest: &'a [u8; 32],
        object_backup_digest: &'a [u8; 32],
    ) -> RecoveryInput<'a> {
        RecoveryInput {
            maintenance_id,
            evidence,
            source_digest,
            db_backup_digest,
            object_backup_digest,
        }
    }

    async fn recovery_count(db: &DatabaseConnection) -> i64 {
        scalar_i64(db, "SELECT count(*)::bigint AS v FROM trace_typed_recovery").await
    }

    async fn recovery_row(db: &DatabaseConnection) -> StoredRecovery {
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT maintenance_id, db_backup_digest, object_backup_digest, recovery_result, \
                 journal_watermark, journal_count, visible_watermark, visible_count, \
                 (created_at IS NOT NULL) AS created \
                 FROM trace_typed_recovery"
                    .to_owned(),
            ))
            .await
            .expect("recovery")
            .expect("recovery row");
        StoredRecovery {
            maintenance_id: row.try_get("", "maintenance_id").expect("id"),
            db_backup_digest: row.try_get("", "db_backup_digest").expect("db"),
            object_backup_digest: row.try_get("", "object_backup_digest").expect("object"),
            recovery_result: row.try_get("", "recovery_result").expect("result"),
            journal_watermark: row.try_get("", "journal_watermark").expect("journal"),
            journal_count: row.try_get("", "journal_count").expect("journal count"),
            visible_watermark: row.try_get("", "visible_watermark").expect("visible"),
            visible_count: row.try_get("", "visible_count").expect("visible count"),
            created: row.try_get("", "created").expect("created"),
        }
    }

    struct StoredRecovery {
        maintenance_id: String,
        db_backup_digest: Vec<u8>,
        object_backup_digest: Vec<u8>,
        recovery_result: String,
        journal_watermark: Vec<u8>,
        journal_count: i64,
        visible_watermark: Vec<u8>,
        visible_count: i64,
        created: bool,
    }

    #[tokio::test]
    async fn trace_typed_activation_service() {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(120);
        let store = crate::jupiter::storage::object_storage::mock_object_storage();

        let db = fresh_verify_db().await;
        let legacy = commit_activation(&db)
            .await
            .expect_err("legacy activate");
        assert!(legacy.to_string().contains("only ready"), "{legacy}");
        assert_eq!(storage_state(&db).await, "legacy");

        begin_typed_maintenance(&db, "maint-activate")
            .await
            .expect("begin");
        let importing = commit_activation(&db)
            .await
            .expect_err("importing activate");
        assert!(importing.to_string().contains("only ready"), "{importing}");
        assert_eq!(storage_state(&db).await, "importing");

        ready_typed_history(&db, &store, deadline)
            .await
            .expect("empty ready");
        assert_eq!(storage_state(&db).await, "ready");
        seed_activation_admission(&db).await;
        let missing = commit_activation(&db)
            .await
            .expect_err("missing recovery");
        assert!(
            missing
                .to_string()
                .contains("missing current W0 success recovery record"),
            "{missing}"
        );
        assert_eq!(storage_state(&db).await, "ready");

        let begun = begin_report(&db).await;
        exec(
            &db,
            "UPDATE trace_storage_state \
             SET journal_watermark = decode('0000000000000000000000000000000000000000000000000000000000000000', 'hex') \
             WHERE singleton",
        )
        .await;
        let digest_err = commit_activation(&db)
            .await
            .expect_err("journal digest");
        assert!(
            digest_err
                .to_string()
                .contains("journal watermark does not match W0"),
            "{digest_err}"
        );
        exec(
            &db,
            &format!(
                "UPDATE trace_storage_state \
                 SET journal_watermark = decode('{}', 'hex'), journal_count = journal_count + 1 \
                 WHERE singleton",
                hex32(&begun.journal_watermark)
            ),
        )
        .await;
        let count_err = commit_activation(&db)
            .await
            .expect_err("journal count");
        assert!(
            count_err
                .to_string()
                .contains("journal count does not match W0"),
            "{count_err}"
        );
        exec(
            &db,
            &format!(
                "UPDATE trace_storage_state SET journal_count = {} WHERE singleton",
                begun.journal_count
            ),
        )
        .await;
        assert_eq!(storage_state(&db).await, "ready");

        let empty = trace_storage_state_storage::empty_watermark_digest();
        assert!(
            activation_empty_lists_ok(
                &WatermarkDigest {
                    digest: [1u8; 32],
                    count: 0
                },
                &WatermarkDigest {
                    digest: empty,
                    count: 0
                }
            )
            .is_err()
        );
        assert!(
            activation_empty_lists_ok(
                &WatermarkDigest {
                    digest: empty,
                    count: 0
                },
                &WatermarkDigest {
                    digest: empty,
                    count: 1
                }
            )
            .is_err()
        );

        assert_eq!(storage_state(&db).await, "ready");

        let evidence = b"continuous-archive: on\nrpo: 5m\nrestore-drill: 2026-12-03\n";
        let source_digest = trace_storage_state_storage::evidence_digest(evidence);
        record_typed_recovery(
            &db,
            RecoveryInput {
                maintenance_id: "maint-activate",
                evidence,
                source_digest: &source_digest,
                db_backup_digest: &[0x11u8; 32],
                object_backup_digest: &[0x22u8; 32],
            },
        )
        .await
        .expect("record recovery");
        let activated = commit_activation(&db).await.expect("activate");
        assert_eq!(activated.state, "active");
        assert_eq!(storage_state(&db).await, "active");
        assert_eq!(activated.journal_count, begun.journal_count);
        assert_eq!(activated.visible_count, begun.visible_count);

        let rejected = verify_visible_history(&db, &store, false, deadline)
            .await
            .expect_err("active non-read-only verify");
        assert!(
            rejected
                .to_string()
                .contains("non-read-only verify rejects"),
            "{rejected}"
        );
        assert_eq!(storage_state(&db).await, "active");
    }

    async fn mark_visible(
        db: &DatabaseConnection,
        stream_id: &str,
        oid: &str,
        hash_kind: &str,
    ) {
        let txn = db.begin().await.expect("visible txn");
        txn.execute_unprepared("SELECT pg_catalog.set_config('mega2.typed_write', 'typed-v2', true)")
            .await
            .expect("typed mark");
        txn.execute_unprepared(&format!(
            "INSERT INTO trace_object (id, stream_id, hash_kind, oid, visible) \
             VALUES ('{}', '{stream_id}', '{hash_kind}', '{oid}', true)",
            uid()
        ))
        .await
        .expect("visible membership");
        txn.commit().await.expect("visible commit");
    }

    async fn insert_git_object_replica(
        db: &DatabaseConnection,
        stream_id: &str,
        oid: &str,
        object_type: &str,
        size_bytes: i64,
        raw: &[u8],
    ) {
        let pool = db.get_postgres_connection_pool().clone();
        let mut connection = pool.acquire().await.expect("replica connection");
        sqlx::raw_sql("SET session_replication_role = replica")
            .execute(&mut *connection)
            .await
            .expect("replica role");
        let sql = format!(
            "INSERT INTO trace_git_object (stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes) \
             VALUES ('{stream_id}', 'sha1', '{oid}', '{object_type}', {size_bytes}, decode('{}', 'hex'))",
            raw.iter().map(|byte| format!("{byte:02x}")).collect::<String>()
        );
        let inserted = sqlx::raw_sql(sqlx::AssertSqlSafe(sql))
            .execute(&mut *connection)
            .await;
        sqlx::raw_sql("SET session_replication_role = origin")
            .execute(&mut *connection)
            .await
            .expect("origin role");
        inserted.expect("replica typed row");
    }

    async fn insert_stream_active(db: &DatabaseConnection, stream_id: &str) {
        let principal = uid();
        let target = uid();
        let epoch = uid();
        let txn = db.begin().await.expect("stream txn");
        txn.execute_unprepared("SELECT pg_catalog.set_config('mega2.typed_write', 'typed-v2', true)")
            .await
            .expect("typed mark");
        for sql in [
            format!("INSERT INTO trace_principal (id) VALUES ('{principal}')"),
            format!(
                "INSERT INTO trace_target (id, target_kind, project_path, active)
                 VALUES ('{target}', 'native', '/team/{target}', true)"
            ),
            format!(
                "INSERT INTO trace_stream (
                    id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, tip_oid
                 ) VALUES ('{stream_id}', '{principal}', '{target}', 'source', '{epoch}', 'sha1', NULL)"
            ),
        ] {
            txn.execute_unprepared(&sql).await.expect("active stream seed");
        }
        txn.commit().await.expect("stream commit");
    }

    async fn seed_activation_admission(db: &DatabaseConnection) {
        exec(
            db,
            "INSERT INTO trace_typed_admission (
                singleton, reserved_byte_limit, archive_gate, archive_delay_seconds,
                data_free_bytes, wal_free_bytes, data_probe_id, wal_probe_id,
                probe_fresh_seconds, instance_limit, wal_coefficient, external_wal_bytes,
                data_coefficient, external_data_bytes,
                data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes
             ) VALUES (true, 1000, 'closed', NULL, 0, 0, 'act-data', 'act-wal', 3600,
                1, 1, 0, 1, 0, 0, 0, 0, 0)
             ON CONFLICT (singleton) DO UPDATE SET
                data_probe_id = EXCLUDED.data_probe_id,
                wal_probe_id = EXCLUDED.wal_probe_id,
                probe_fresh_seconds = EXCLUDED.probe_fresh_seconds",
        )
        .await;
        exec(
            db,
            "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
             VALUES ('act-data', 10000000000, 1, clock_timestamp(), 'act-data'),
                    ('act-wal', 10000000000, 1, clock_timestamp(), 'act-wal')
             ON CONFLICT (probe_id, sampled_at) DO NOTHING",
        )
        .await;
    }

    async fn active_empty() -> DatabaseConnection {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(120);
        let db = fresh_verify_db().await;
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        begin_typed_maintenance(&db, "maint-active-verify")
            .await
            .expect("begin");
        ready_typed_history(&db, &store, deadline)
            .await
            .expect("ready");
        let evidence = b"continuous-archive: on\nrpo: 5m\nrestore-drill: 2026-12-03\n";
        let source_digest = trace_storage_state_storage::evidence_digest(evidence);
        record_typed_recovery(
            &db,
            RecoveryInput {
                maintenance_id: "maint-active-verify",
                evidence,
                source_digest: &source_digest,
                db_backup_digest: &[0x11u8; 32],
                object_backup_digest: &[0x22u8; 32],
            },
        )
        .await
        .expect("recovery");
        seed_activation_admission(&db).await;
        commit_activation(&db).await.expect("activate");
        db
    }

    async fn ready_for_activation() -> DatabaseConnection {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(120);
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        let db = fresh_verify_db().await;
        begin_typed_maintenance(&db, "maint-activate-sample")
            .await
            .expect("begin");
        ready_typed_history(&db, &store, deadline)
            .await
            .expect("ready");
        seed_activation_admission(&db).await;
        let evidence = b"continuous-archive: on\nrpo: 5m\nrestore-drill: 2026-12-03\n";
        let source_digest = trace_storage_state_storage::evidence_digest(evidence);
        record_typed_recovery(
            &db,
            RecoveryInput {
                maintenance_id: "maint-activate-sample",
                evidence,
                source_digest: &source_digest,
                db_backup_digest: &[0x11u8; 32],
                object_backup_digest: &[0x22u8; 32],
            },
        )
        .await
        .expect("recovery");
        db
    }

    #[tokio::test]
    async fn trace_typed_activate_sample() {
        let db = ready_for_activation().await;
        // Each missing column rejects and leaves the state ready.
        for column in [
            "data_free_bytes",
            "wal_free_bytes",
            "data_probe_id",
            "wal_probe_id",
            "probe_fresh_seconds",
            "reserved_byte_limit",
            "instance_limit",
            "wal_coefficient",
            "external_wal_bytes",
            "data_coefficient",
            "external_data_bytes",
            "data_fixed_bytes",
            "data_per_object_bytes",
            "wal_fixed_bytes",
            "wal_per_object_bytes",
        ] {
            exec(
                &db,
                &format!("UPDATE trace_typed_admission SET {column} = NULL WHERE singleton"),
            )
            .await;
            assert!(
                commit_activation(&db).await.is_err(),
                "missing {column} must refuse"
            );
            assert_eq!(storage_state(&db).await, "ready");
            exec(
                &db,
                &format!("UPDATE trace_typed_admission SET {column} = 1 WHERE singleton"),
            )
            .await;
        }
        // Restore the non-numeric columns after the loop set them to 1.
        exec(
            &db,
            "UPDATE trace_typed_admission SET
                data_probe_id = 'act-data', wal_probe_id = 'act-wal',
                probe_fresh_seconds = 3600, archive_gate = 'closed',
                archive_delay_seconds = NULL, data_free_bytes = 0, wal_free_bytes = 0
             WHERE singleton",
        )
        .await;
        assert_eq!(storage_state(&db).await, "ready");

        // An open gate with no delay refuses; a closed gate accepts it.
        exec(
            &db,
            "UPDATE trace_typed_admission SET archive_gate = 'open', archive_delay_seconds = NULL WHERE singleton",
        )
        .await;
        assert!(commit_activation(&db).await.is_err());
        assert_eq!(storage_state(&db).await, "ready");
        exec(
            &db,
            "UPDATE trace_typed_admission SET archive_gate = 'closed', archive_delay_seconds = NULL WHERE singleton",
        )
        .await;

        // A missing sample refuses.
        exec(&db, "DELETE FROM mega2_volume_reading WHERE probe_id = 'act-wal'").await;
        assert!(commit_activation(&db).await.is_err());
        assert_eq!(storage_state(&db).await, "ready");
        exec(
            &db,
            "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
             VALUES ('act-wal', 10000000000, 1, clock_timestamp(), 'act-wal')",
        )
        .await;

        // A mismatched volume id and a stale sample refuse.
        exec(
            &db,
            "UPDATE mega2_volume_reading SET volume_id = 'other' WHERE probe_id = 'act-data'",
        )
        .await;
        assert!(commit_activation(&db).await.is_err());
        exec(
            &db,
            "UPDATE mega2_volume_reading SET volume_id = 'act-data' WHERE probe_id = 'act-data'",
        )
        .await;
        exec(
            &db,
            "UPDATE mega2_volume_reading SET sampled_at = clock_timestamp() - interval '2 hours'
             WHERE probe_id = 'act-wal'",
        )
        .await;
        assert!(commit_activation(&db).await.is_err());
        assert_eq!(storage_state(&db).await, "ready");
        exec(
            &db,
            "UPDATE mega2_volume_reading SET sampled_at = clock_timestamp() WHERE probe_id = 'act-wal'",
        )
        .await;

        // All checks pass and activation commits.
        let activated = commit_activation(&db).await.expect("activate");
        assert_eq!(activated.state, "active");
        assert_eq!(storage_state(&db).await, "active");
    }

    #[tokio::test]
    async fn trace_typed_active_verify() {
        use crate::jupiter::storage::trace_typed_storage::{insert_git_object, read_git_object};
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(120);
        let store = crate::jupiter::storage::object_storage::mock_object_storage();

        // Empty active storage verifies with the canonical empty digest.
        let db = active_empty().await;
        let empty = verify_active_visible(&db, &store, None, true, deadline)
            .await
            .expect("empty active verify");
        assert_eq!(
            empty.visible_watermark,
            trace_storage_state_storage::empty_watermark_digest()
        );
        assert_eq!(empty.visible_count, 0);
        assert!(empty.orphan_groups.is_empty());

        // New commit and tree rows have no old object key and verify from raw.
        let stream = uid();
        insert_stream_active(&db, &stream).await;
        let commit_raw = b"new commit payload\n";
        let commit_oid = crate::jupiter::storage::trace_object_storage::git_object_oid(
            "sha1", "commit", commit_raw,
        )
        .expect("commit oid");
        insert_git_object(
            &db,
            &stream,
            "sha1",
            &commit_oid,
            "commit",
            i64::try_from(commit_raw.len()).unwrap(),
            Some(commit_raw.to_vec()),
        )
        .await
        .expect("commit row");
        mark_visible(&db, &stream, &commit_oid, "sha1").await;
        let tree_raw = b"";
        let tree_oid = crate::jupiter::storage::trace_object_storage::git_object_oid(
            "sha1", "tree", tree_raw,
        )
        .expect("tree oid");
        insert_git_object(&db, &stream, "sha1", &tree_oid, "tree", 0, Some(Vec::new()))
            .await
            .expect("tree row");
        mark_visible(&db, &stream, &tree_oid, "sha1").await;
        let blob_body = b"active blob body";
        let blob_oid = crate::jupiter::storage::trace_object_storage::git_object_oid(
            "sha1", "blob", blob_body,
        )
        .expect("blob oid");
        crate::jupiter::storage::trace_object_storage::put_raw(
            &store, &stream, "sha1", &blob_oid, blob_body,
        )
        .await
        .expect("blob body");
        insert_git_object(
            &db,
            &stream,
            "sha1",
            &blob_oid,
            "blob",
            i64::try_from(blob_body.len()).unwrap(),
            None,
        )
        .await
        .expect("blob row");
        mark_visible(&db, &stream, &blob_oid, "sha1").await;
        let verified = verify_active_visible(&db, &store, None, true, deadline)
            .await
            .expect("mixed active verify");
        assert_eq!(verified.visible_count, 3);
        assert_eq!(
            read_git_object(&db, &stream, "sha1", &commit_oid)
                .await
                .expect("typed read")
                .expect("commit typed row")
                .raw_bytes
                .as_deref(),
            Some(commit_raw.as_slice())
        );

        // A recovery replica digest must equal the sealed visible digest.
        let wrong = [0u8; 32];
        let mismatch = verify_active_visible(&db, &store, Some((&wrong, 3)), true, deadline)
            .await
            .expect_err("replica digest");
        assert!(
            mismatch
                .to_string()
                .contains("recovery replica sealed visible digest"),
            "{mismatch}"
        );

        // A typed raw whose size or oid does not match is refused.
        let db = active_empty().await;
        let stream_size = uid();
        insert_stream_active(&db, &stream_size).await;
        let size_oid = crate::jupiter::storage::trace_object_storage::git_object_oid(
            "sha1", "commit", b"size",
        )
        .expect("size oid");
        exec(
            &db,
            "ALTER TABLE trace_git_object DROP CONSTRAINT trace_git_object_raw",
        )
        .await;
        insert_git_object_replica(&db, &stream_size, &size_oid, "commit", 5, b"diff").await;
        mark_visible(&db, &stream_size, &size_oid, "sha1").await;
        let size_err = verify_active_visible(&db, &store, None, true, deadline)
            .await
            .expect_err("typed raw size");
        assert!(
            size_err.to_string().contains("typed raw size does not match"),
            "{size_err}"
        );

        let db = active_empty().await;
        let stream_oid = uid();
        insert_stream_active(&db, &stream_oid).await;
        let declared = sha1_oid(0x77);
        insert_git_object(
            &db,
            &stream_oid,
            "sha1",
            &declared,
            "commit",
            i64::try_from(b"wrong".len()).unwrap(),
            Some(b"wrong".to_vec()),
        )
        .await
        .expect("wrong oid row");
        mark_visible(&db, &stream_oid, &declared, "sha1").await;
        let oid_err = verify_active_visible(&db, &store, None, true, deadline)
            .await
            .expect_err("typed raw oid");
        assert!(
            oid_err
                .to_string()
                .contains("typed raw does not reproduce the oid"),
            "{oid_err}"
        );

        // A blob witness size, a blob oid, and a missing blob body are refused.
        let db = active_empty().await;
        let stream_blob = uid();
        insert_stream_active(&db, &stream_blob).await;
        let body = b"witness body";
        let body_oid = crate::jupiter::storage::trace_object_storage::git_object_oid(
            "sha1", "blob", body,
        )
        .expect("witness oid");
        crate::jupiter::storage::trace_object_storage::put_raw(
            &store,
            &stream_blob,
            "sha1",
            &body_oid,
            body,
        )
        .await
        .expect("witness body");
        insert_git_object(
            &db,
            &stream_blob,
            "sha1",
            &body_oid,
            "blob",
            999,
            None,
        )
        .await
        .expect("witness row");
        mark_visible(&db, &stream_blob, &body_oid, "sha1").await;
        let witness_err = verify_active_visible(&db, &store, None, true, deadline)
            .await
            .expect_err("witness size");
        assert!(
            witness_err
                .to_string()
                .contains("blob witness size"),
            "{witness_err}"
        );

        let db = active_empty().await;
        let stream_w = uid();
        insert_stream_active(&db, &stream_w).await;
        let declared = sha1_oid(0x88);
        let other = b"other body";
        crate::jupiter::storage::trace_object_storage::put_raw(
            &store, &stream_w, "sha1", &declared, other,
        )
        .await
        .expect("other body");
        insert_git_object(
            &db,
            &stream_w,
            "sha1",
            &declared,
            "blob",
            i64::try_from(other.len()).unwrap(),
            None,
        )
        .await
        .expect("blob witness oid row");
        mark_visible(&db, &stream_w, &declared, "sha1").await;
        let blob_oid_err = verify_active_visible(&db, &store, None, true, deadline)
            .await
            .expect_err("blob oid");
        assert!(
            blob_oid_err
                .to_string()
                .contains("blob oid does not match"),
            "{blob_oid_err}"
        );

        let db = active_empty().await;
        let stream_missing = uid();
        insert_stream_active(&db, &stream_missing).await;
        let missing = sha1_oid(0x99);
        insert_git_object(
            &db,
            &stream_missing,
            "sha1",
            &missing,
            "blob",
            3,
            None,
        )
        .await
        .expect("missing blob row");
        mark_visible(&db, &stream_missing, &missing, "sha1").await;
        let missing_err = verify_active_visible(&db, &store, None, true, deadline)
            .await
            .expect_err("missing blob body");
        assert!(
            missing_err.to_string().contains("blob body is missing"),
            "{missing_err}"
        );

        // A typed blob with no visible membership is reported as an orphan group.
        let db = active_empty().await;
        let stream_orphan = uid();
        insert_stream_active(&db, &stream_orphan).await;
        let orphan_oid = sha1_oid(0xaa);
        insert_git_object(
            &db,
            &stream_orphan,
            "sha1",
            &orphan_oid,
            "blob",
            1,
            None,
        )
        .await
        .expect("orphan row");
        let report = verify_active_visible(&db, &store, None, true, deadline)
            .await
            .expect("orphan verify");
        assert!(
            report
                .orphan_groups
                .iter()
                .any(|(stream, count)| stream == &stream_orphan && *count == 1),
            "{:?}",
            report.orphan_groups
        );
    }

    async fn begin_report(db: &DatabaseConnection) -> BeginReport {
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT journal_watermark, journal_count, visible_watermark, visible_count \
                 FROM trace_storage_state"
                    .to_owned(),
            ))
            .await
            .expect("watermark")
            .expect("watermark row");
        let journal: Vec<u8> = row.try_get("", "journal_watermark").expect("journal");
        let visible: Vec<u8> = row.try_get("", "visible_watermark").expect("visible");
        BeginReport {
            maintenance_id: String::new(),
            state: "importing",
            journal_watermark: journal.try_into().expect("journal width"),
            journal_count: row.try_get("", "journal_count").expect("journal count"),
            visible_watermark: visible.try_into().expect("visible width"),
            visible_count: row.try_get("", "visible_count").expect("visible count"),
        }
    }

    fn matching_report(begun: &BeginReport) -> VerifyReport {
        VerifyReport {
            visible_watermark: begun.visible_watermark,
            visible_count: begun.visible_count,
            read_only: false,
        }
    }

    fn hex32(bytes: &[u8; 32]) -> String {
        bytes.iter().map(|byte| format!("{byte:02x}")).collect()
    }

    async fn fresh_verify_db() -> DatabaseConnection {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        prepare_keyset_indexes(&db).await.expect("indexes");
        drop(temp);
        db
    }

    async fn raw_column(db: &DatabaseConnection, oid: &str) -> Option<Vec<u8>> {
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("SELECT raw_bytes FROM trace_git_object WHERE oid = '{oid}'"),
            ))
            .await
            .expect("raw")
            .expect("raw row");
        row.try_get("", "raw_bytes").expect("raw_bytes")
    }
}
