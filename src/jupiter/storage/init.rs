use std::time::Duration;

use sea_orm::{ConnectOptions, Database, DatabaseConnection};
use tokio_util::sync::CancellationToken;
use tracing::log;
use url::Url;

use crate::{
    common::errors::MegaError,
    config::{DbConfig, validate::validate_database_config},
    jupiter::migration::{Migrator, apply_migrations, ensure_queue_control_seed},
};

#[cfg(test)]
tokio::task_local! {
    static GENERIC_HISTORY_BOOTSTRAP: ();
}

#[cfg(test)]
pub(crate) async fn with_generic_history_bootstrap<F: std::future::Future>(future: F) -> F::Output {
    GENERIC_HISTORY_BOOTSTRAP.scope((), future).await
}

#[cfg(test)]
pub(crate) fn generic_history_bootstrap_active() -> bool {
    GENERIC_HISTORY_BOOTSTRAP.try_with(|_| ()).is_ok()
}

/// Create a PostgreSQL database connection.
///
/// With auto_migrate disabled, verifies the schema without changing it.
/// Otherwise, applies any pending database migrations and
/// re-asserts the singleton rows that migrations seed but nothing else
/// recreates — `queue_control`, whose absence would silently disable the
/// admission serialization of the write queue (trunk-push.md 1.4).
pub async fn database_connection(db_config: &DbConfig) -> Result<DatabaseConnection, MegaError> {
    database_connection_with_shutdown(db_config, &CancellationToken::new()).await
}

pub(crate) async fn database_connection_with_shutdown(
    db_config: &DbConfig,
    shutdown: &CancellationToken,
) -> Result<DatabaseConnection, MegaError> {
    database_connection_with_history(db_config, shutdown)
        .await
        .map(|(db, _)| db)
}

pub(crate) async fn database_connection_with_history(
    db_config: &DbConfig,
    shutdown: &CancellationToken,
) -> Result<(DatabaseConnection, bool), MegaError> {
    // Schema setup precedes database-specific Redis admission. Opening a
    // database never selects a worker or authorizes ID generation.

    let conn = crate::context::startup_stage(shutdown, postgres_connection(db_config)).await?;
    if !db_config.auto_migrate {
        crate::context::startup_stage(shutdown, verify_runtime_schema(&conn)).await?;
        return Ok((conn, false));
    }
    let mut fresh = false;
    Migrator::with_startup_lock(db_config, shutdown, async {
        // Only the lock winner can observe an empty schema. Even a partially
        // initialized migration table is evidence of a prior startup.
        fresh = sea_orm::sqlx::query_scalar(
            "SELECT current_schema() IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM pg_catalog.pg_class
                WHERE relnamespace = (SELECT oid FROM pg_catalog.pg_namespace WHERE nspname = current_schema())
                  AND relkind IN ('r', 'p', 'f', 'm', 'v', 'S')
            )",
        )
        .fetch_one(conn.get_postgres_connection_pool())
        .await
        .map_err(|_| MegaError::Other("cannot verify pre-migration catalog".into()))?;
        apply_migrations(&conn, false).await?;
        ensure_queue_control_seed(&conn).await?;
        #[cfg(test)]
        if generic_history_bootstrap_active() {
            // The database was cloned from the migration-only template.
            return Ok(());
        }
        super::qualified_metadata_family::provision_or_verify_rooted_qualified_family(&conn)
            .await?;
        Ok(())
    })
    .await?;
    Ok((conn, fresh))
}

async fn verify_runtime_schema(conn: &DatabaseConnection) -> Result<(), MegaError> {
    use sea_orm::{
        AccessMode, ConnectionTrait, DbBackend, IsolationLevel, Statement, TransactionTrait,
    };
    use sea_orm_migration::MigratorTrait;

    let txn = conn
        .begin_with_config(
            Some(IsolationLevel::ReadCommitted),
            Some(AccessMode::ReadOnly),
        )
        .await?;
    if !Migrator::get_pending_migrations_read_only(&txn)
        .await?
        .is_empty()
    {
        return Err(MegaError::Other(
            "database migrations pending or migration history inaccessible with auto_migrate disabled".into(),
        ));
    }
    if txn
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT 1 FROM queue_control WHERE id = 1",
        ))
        .await?
        .is_none()
    {
        return Err(MegaError::Other(
            "queue_control seed missing with auto_migrate disabled".into(),
        ));
    }
    super::qualified_metadata_family::verify_rooted_qualified_family(&txn).await?;
    txn.commit().await?;
    Ok(())
}

/// Connect for reading only: no migrations, and the server refuses writes.
///
/// [`database_connection`] applies pending migrations on the way in, which is a
/// schema change performed by whatever process happened to connect first. An
/// audit command must not be that process — a report that begins by migrating
/// the database it is about to describe has already changed the answer.
///
/// Read-only is enforced by the *server*, not by this code being careful:
/// `default_transaction_read_only=on` is set for the session, so any write
/// reaching Postgres through this connection is rejected there. That covers the
/// paths nobody remembered to audit, which are the ones worth covering.
pub async fn read_only_database_connection(
    db_config: &DbConfig,
) -> Result<DatabaseConnection, MegaError> {
    validate_database_config(db_config)?;

    let db_url = read_only_db_url(&db_config.db_url)?;
    log::info!("Connecting to PostgreSQL read-only");

    let mut read_only_config = db_config.clone();
    read_only_config.db_url = db_url;
    let opt = setup_option(&read_only_config);
    Database::connect(opt).await.map_err(|e| e.into())
}

/// The connection URL with the read-only session option added.
///
/// Any `options` the URL already carries are kept (all of them, if it repeats
/// the parameter): the test harness isolates
/// each database behind a `search_path` set exactly this way, and dropping it
/// would silently point the connection at a different schema. The read-only
/// option is appended rather than merged in place because libpq applies `-c`
/// settings left to right, so appending last means a URL that tried to turn
/// read-only *off* cannot win.
pub fn read_only_db_url(db_url: &str) -> Result<String, MegaError> {
    const READ_ONLY_OPTION: &str = "-cdefault_transaction_read_only=on";

    let mut url = Url::parse(db_url)
        .map_err(|e| MegaError::Other(format!("database url is not a valid URL: {e}")))?;

    // Every `options` occurrence is kept, not just the last one: libpq reads the
    // whole string as one space-separated list, so overwriting on a repeat would
    // drop settings the caller asked for.
    let mut existing: Vec<String> = Vec::new();
    let mut others: Vec<(String, String)> = Vec::new();
    for (key, value) in url.query_pairs() {
        if key == "options" {
            existing.push(value.into_owned());
        } else {
            others.push((key.into_owned(), value.into_owned()));
        }
    }
    existing.push(READ_ONLY_OPTION.to_string());
    let options = existing.join(" ");

    url.set_query(None);
    {
        let mut query = url.query_pairs_mut();
        for (key, value) in &others {
            query.append_pair(key, value);
        }
        query.append_pair("options", &options);
    }

    Ok(url.to_string())
}

/// Connect for writing without migrating or seeding: for a caller that has
/// already confirmed the schema is current and must not change it
/// (`mega2 import-repo remove`, plan-20260923 FU-21).
pub(crate) async fn postgres_connection(
    db_config: &DbConfig,
) -> Result<DatabaseConnection, MegaError> {
    validate_database_config(db_config)?;

    log::info!("Connecting to PostgreSQL");

    let opt = setup_option(db_config);
    Database::connect(opt).await.map_err(|e| e.into())
}

fn setup_option(db_config: &DbConfig) -> ConnectOptions {
    let mut opt = ConnectOptions::new(db_config.db_url.clone());
    opt.max_connections(db_config.max_connection)
        .min_connections(db_config.min_connection)
        .acquire_timeout(Duration::from_secs(db_config.acquire_timeout))
        .connect_timeout(Duration::from_secs(db_config.connect_timeout))
        // 60 s on purpose (FIX-05 / FIX-OX-26): these are not properties under
        // test. A short idle/lifetime would evict a connection mid-test under a
        // loaded `cargo test --all`, silently dropping session-scoped `pg_temp`
        // shadow tables and surfacing as spurious `42P01`/relation-not-exists
        // (a different test in each run). Generous bounds keep the session
        // alive long enough for the test while still recycling eventually.
        .idle_timeout(Duration::from_secs(60))
        .max_lifetime(Duration::from_secs(60))
        .sqlx_logging(db_config.sqlx_logging)
        .sqlx_logging_level(log::LevelFilter::Debug);
    opt
}

#[cfg(test)]
pub mod tests {
    use super::*;

    #[tokio::test]
    async fn only_one_migrating_service_observes_a_fresh_catalog() {
        let dir = tempfile::tempdir().unwrap();
        let (mut config, _schema) = crate::jupiter::tests::test_blank_db_config(dir.path()).await;
        let shutdown = CancellationToken::new();
        let (a, b) = tokio::join!(
            database_connection_with_history(&config, &shutdown),
            database_connection_with_history(&config, &shutdown)
        );
        let (a, first) = a.unwrap();
        let (b, second) = b.unwrap();
        assert_ne!(first, second);
        a.close().await.unwrap();
        b.close().await.unwrap();
        for auto in [true, false] {
            config.auto_migrate = auto;
            let (conn, fresh) = database_connection_with_history(&config, &shutdown)
                .await
                .unwrap();
            assert!(!fresh);
            conn.close().await.unwrap();
        }
    }

    #[tokio::test]
    async fn k8s_readiness_auto_migrate_false_read_only() {
        use std::sync::{Arc, Mutex};

        use sea_orm::ConnectionTrait;
        let dir = tempfile::tempdir().unwrap();
        let (mut config, _schema) = crate::jupiter::tests::test_db_config(dir.path()).await;
        config.auto_migrate = false;
        let mut db = database_connection(&config).await.unwrap();
        let statements = Arc::new(Mutex::new(Vec::new()));
        let capture = statements.clone();
        db.set_metric_callback(move |info| {
            capture
                .lock()
                .unwrap()
                .push(info.statement.sql.to_ascii_uppercase());
        });
        verify_runtime_schema(&db).await.unwrap();
        {
            let sql = statements.lock().unwrap();
            for name in [
                "SEAQL_MIGRATIONS",
                "QUEUE_CONTROL",
                "MST2_METADATA_NAMESPACE",
                "MST2_METADATA_FAMILY_IDENTITY",
            ] {
                assert!(
                    sql.iter().any(|query| query.contains(name)),
                    "missing {name} query"
                );
            }
            for query in sql.iter() {
                assert!(!query.contains("CREATE"), "{query}");
                assert!(!query.starts_with("INSERT"), "{query}");
            }
        }
        db.execute_unprepared("DELETE FROM queue_control WHERE id = 1")
            .await
            .unwrap();
        assert!(
            database_connection(&config)
                .await
                .unwrap_err()
                .to_string()
                .contains("queue_control seed missing")
        );
        config.auto_migrate = true;
        let repaired = database_connection(&config).await.unwrap();
        verify_runtime_schema(&repaired).await.unwrap();
        repaired.close().await.unwrap();
        db.close().await.unwrap();
    }

    #[tokio::test]
    async fn k8s_readiness_migration_lock_cancels_on_shutdown() {
        use sea_orm::sqlx::{self, Connection, PgConnection};

        use crate::context::{AppContext, bootstrap_monorepo};

        let dir = tempfile::tempdir().unwrap();
        let (db, _schema) = crate::jupiter::tests::test_blank_db_config(dir.path()).await;
        let mut holder = PgConnection::connect(&db.db_url).await.unwrap();
        sqlx::query("SELECT pg_advisory_lock(1297043025, 1229867350 # hashtext(current_schema()))")
            .execute(&mut holder)
            .await
            .unwrap();
        let mut config = crate::config::testing::isolated_config(dir.path());
        config.database = db.clone();
        let token = CancellationToken::new();
        let startup = AppContext::new_with_shutdown(config.clone(), token.clone());
        tokio::pin!(startup);
        const WAITERS: &str =
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
            AND pg_backend_pid() = ANY(pg_blocking_pids(pid))";
        tokio::select! {
            _ = &mut startup => panic!("startup finished before reaching migration lock"),
            _ = tokio::time::sleep(Duration::from_secs(10)) => panic!("service failed to reach migration lock"),
            _ = async {
                while sqlx::query_scalar::<_, i64>(WAITERS).fetch_one(&mut holder).await.unwrap() != 1 {
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
            } => {}
        }
        token.cancel();
        let result = tokio::time::timeout(Duration::from_secs(2), startup)
            .await
            .expect("cancellation wakes the waiter");
        assert!(matches!(result, Err(e) if e.to_string().contains("startup cancelled")));
        tokio::time::timeout(Duration::from_secs(3), async {
            while sqlx::query_scalar::<_, i64>(WAITERS)
                .fetch_one(&mut holder)
                .await
                .unwrap()
                != 0
            {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .expect("no abandoned lock waiter");

        config.database.acquire_timeout = 1;
        let error = tokio::time::timeout(Duration::from_secs(10), bootstrap_monorepo(config))
            .await
            .expect("one-shot bounded wait")
            .unwrap_err();
        assert!(error.to_string().contains("migration lock wait timed out"));
        let unchanged: bool = sqlx::query_scalar("SELECT to_regclass('seaql_migrations') IS NULL")
            .fetch_one(&mut holder)
            .await
            .unwrap();
        assert!(unchanged);
        holder.close().await.unwrap();
        database_connection(&db)
            .await
            .unwrap()
            .close()
            .await
            .unwrap();
    }

    #[tokio::test]
    async fn k8s_readiness_migration_lock_schema_isolation() {
        use sea_orm::{
            ConnectionTrait,
            sqlx::{self, Connection, PgConnection},
        };
        use sea_orm_migration::MigratorTrait;

        let dir = tempfile::tempdir().unwrap();
        let (config, _schema) = crate::jupiter::tests::test_blank_db_config(dir.path()).await;
        let observer = postgres_connection(&config).await.unwrap();
        // Record the caller of each applied migration without changing its SQL.
        Migrator::install(&observer).await.unwrap();
        observer.execute_unprepared(
            "ALTER TABLE seaql_migrations ADD COLUMN caller text NOT NULL DEFAULT current_setting('application_name')"
        ).await.unwrap();

        let mut holder = PgConnection::connect(&config.db_url).await.unwrap();
        sqlx::query("SELECT pg_advisory_lock(1297043025, 1229867350 # hashtext(current_schema()))")
            .execute(&mut holder)
            .await
            .unwrap();
        let mut impatient = config.clone();
        impatient.acquire_timeout = 1;
        let err = tokio::time::timeout(Duration::from_secs(10), database_connection(&impatient))
            .await
            .expect("server-side lock timeout")
            .unwrap_err();
        assert!(err.to_string().contains("migration lock wait timed out"));

        let mut other = config.clone();
        let mut url = Url::parse(&other.db_url).unwrap();
        url.query_pairs_mut()
            .clear()
            .append_pair("options", "-csearch_path=public");
        other.db_url = url.to_string();
        other.acquire_timeout = 1;
        Migrator::with_startup_lock(&other, &CancellationToken::new(), async { Ok(()) })
            .await
            .expect("distinct schema key");

        let starts = ["cold_a", "cold_b"].map(|name| {
            let mut caller = config.clone();
            let mut url = Url::parse(&caller.db_url).unwrap();
            url.query_pairs_mut().append_pair("application_name", name);
            caller.db_url = url.to_string();
            tokio::spawn(async move { database_connection(&caller).await })
        });
        tokio::time::timeout(Duration::from_secs(20), async {
            loop {
                let waiting: i64 = sqlx::query_scalar(
                    "SELECT count(DISTINCT application_name) FROM pg_stat_activity
                     WHERE datname = current_database() AND application_name IN ('cold_a','cold_b')
                       AND pg_backend_pid() = ANY(pg_blocking_pids(pid))",
                )
                .fetch_one(&mut holder)
                .await
                .unwrap();
                if waiting == 2 {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .expect("both starters waiting on this backend");
        let count: i64 = sqlx::query_scalar("SELECT count(*) FROM seaql_migrations")
            .fetch_one(&mut holder)
            .await
            .unwrap();
        assert_eq!(count, 0);
        holder.close().await.unwrap();
        for start in starts {
            start.await.unwrap().unwrap().close().await.unwrap();
        }
        let (rows, callers, known): (i64, i64, bool) = sqlx::query_as(
            "SELECT count(*), count(DISTINCT caller), bool_and(caller IN ('cold_a','cold_b')) FROM seaql_migrations"
        ).fetch_one(observer.get_postgres_connection_pool()).await.unwrap();
        assert_eq!(rows as usize, Migrator::migrations().len());
        assert_eq!(callers, 1);
        assert!(known);
        observer.close().await.unwrap();
    }

    #[test]
    pub fn accepts_only_postgres_database_config() {
        let mut config = DbConfig {
            db_type: "postgres".to_owned(),
            db_url: "postgres://mono:mono@localhost:5432/mono_test".to_owned(),
            ..Default::default()
        };
        validate_database_config(&config).expect("postgres config should be accepted");

        config.db_url = "postgresql://mono:mono@localhost:5432/mono_test".to_owned();
        validate_database_config(&config).expect("postgresql config should be accepted");

        config.db_type = "mysql".to_owned();
        config.db_url = "mysql://mono:mono@localhost:3306/mono_test".to_owned();
        assert!(validate_database_config(&config).is_err());
    }

    #[tokio::test]
    async fn optional_gin_startup_succeeds_without_extension() {
        let (db, _guard) = crate::jupiter::tests::test_database_without_extensions()
            .await
            .expect("template0 database");
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .expect("ordinary migrations succeed without pg_trgm");
        let state = crate::jupiter::storage::trace_search_index_storage::validate_catalog(&db)
            .await
            .expect("catalog probe");
        assert!(matches!(
            state,
            crate::jupiter::storage::trace_search_index_storage::CatalogValidation::Unavailable(_)
        ));
    }

    #[tokio::test]
    async fn optional_gin_startup_succeeds_with_wrong_namespace() {
        use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};

        use crate::jupiter::storage::trace_search_index_storage::{
            CatalogFailure, CatalogValidation, validate_catalog,
        };

        let (db, _guard) = crate::jupiter::tests::test_database_without_extensions()
            .await
            .expect("template0 database");
        for sql in [
            "CREATE SCHEMA wrong_trgm",
            "CREATE EXTENSION pg_trgm WITH SCHEMA wrong_trgm VERSION '1.6'",
        ] {
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                sql.to_owned(),
            ))
            .await
            .expect("wrong-namespace fixture");
        }
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .expect("ordinary migrations succeed with a wrong extension namespace");
        assert_eq!(
            validate_catalog(&db).await.expect("catalog probe"),
            CatalogValidation::Unavailable(CatalogFailure::WrongNamespace)
        );
    }

    #[tokio::test]
    async fn optional_gin_startup_migrations_never_create_gin() {
        use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};

        use crate::jupiter::storage::trace_search_index_storage::{
            CatalogFailure, CatalogValidation, validate_catalog,
        };

        // With the trusted extension present, ordinary migrations still leave
        // the GIN index absent: startup never issues index DDL, so a role that
        // cannot create indexes is not a startup precondition.
        let directory = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(directory.path()).await;
        for sql in [
            "CREATE SCHEMA IF NOT EXISTS mega2_extensions AUTHORIZATION mega2_traces_ext_owner",
            "CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA mega2_extensions VERSION '1.6'",
        ] {
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                sql.to_owned(),
            ))
            .await
            .expect("trusted extension in this disposable database");
        }
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .expect("ordinary migrations");
        assert_eq!(
            validate_catalog(&db).await.expect("catalog probe"),
            CatalogValidation::Unavailable(CatalogFailure::Missing),
            "migrations must not build the trace GIN index"
        );
    }

    #[tokio::test]
    async fn database_connection_returns_error_for_invalid_config() {
        let config = DbConfig {
            db_type: "mysql".to_owned(),
            db_url: "mysql://localhost:3306/mono_test".to_owned(),
            ..Default::default()
        };

        let err = database_connection(&config)
            .await
            .expect_err("invalid database config should fail before connecting");

        assert!(err.to_string().contains("database.db_type"));
    }
}
