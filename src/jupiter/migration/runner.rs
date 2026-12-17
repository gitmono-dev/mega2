use std::time::Duration;

use sea_orm::{
    ConnectionTrait, DatabaseBackend, DatabaseConnection, Statement,
    sqlx::{self, Connection, PgConnection},
};
use sea_orm_migration::prelude::MigratorTrait;
use tokio::time::timeout;
use tokio_util::sync::CancellationToken;
use tracing::log;

use super::Migrator;
use crate::{common::errors::MegaError, config::DbConfig};

const MEGA2_MIGRATION_LOCK_KEY: (i32, i32) = (1297043025, 1229867350);

const SESSION_IO_TIMEOUT: Duration = Duration::from_secs(2);

async fn acquire_startup_lock(config: &DbConfig) -> Result<(PgConnection, i32), MegaError> {
    // A pool may recycle a session between queries. Only this connection
    // owns the lock, even when migrations use several pool connections.
    let mut session = timeout(
        Duration::from_secs(config.connect_timeout),
        PgConnection::connect(&config.db_url),
    )
    .await
    .map_err(|_| MegaError::Other("migration lock connection timed out".into()))?
    .map_err(|_| MegaError::Other("migration lock connection failed".into()))?;
    let (namespace, key) = MEGA2_MIGRATION_LOCK_KEY;
    #[cfg(test)]
    let key: i32 = sqlx::query_scalar("SELECT $1::int # hashtext(current_schema())")
        .bind(key)
        .fetch_one(&mut session)
        .await
        .map_err(|_| MegaError::Other("migration lock schema unavailable".into()))?;

    // A client that goes away while blocked in pg_advisory_lock cannot
    // send an unlock. Have Postgres notice the closed socket during the wait.
    sqlx::query("SELECT pg_catalog.set_config('lock_timeout', $1, false),
                            pg_catalog.set_config('client_connection_check_interval', '100ms', false)")
            .bind(format!("{}s", config.acquire_timeout))
            .execute(&mut session)
            .await
            .map_err(|_| MegaError::Other("invalid migration lock timeout".into()))?;
    sqlx::query("SELECT pg_catalog.pg_advisory_lock($1, $2)")
        .bind(namespace)
        .bind(key)
        .execute(&mut session)
        .await
        .map_err(|err| {
            let timed_out =
                err.as_database_error().and_then(|db| db.code()).as_deref() == Some("55P03");
            MegaError::Other(
                if timed_out {
                    "migration lock wait timed out"
                } else {
                    "migration lock acquisition failed"
                }
                .into(),
            )
        })?;

    Ok((session, key))
}

async fn release_startup_lock(mut session: PgConnection, key: i32) -> Result<(), MegaError> {
    let unlocked = timeout(
        SESSION_IO_TIMEOUT,
        sqlx::query_scalar::<_, bool>("SELECT pg_catalog.pg_advisory_unlock($1, $2)")
            .bind(MEGA2_MIGRATION_LOCK_KEY.0)
            .bind(key)
            .fetch_one(&mut session),
    )
    .await;
    let closed = timeout(SESSION_IO_TIMEOUT, session.close()).await;
    if !matches!(unlocked, Ok(Ok(true))) {
        return Err(MegaError::Other("migration lock lost".into()));
    }
    if !matches!(closed, Ok(Ok(()))) {
        tracing::warn!("migration lock connection close failed after unlock");
    }
    Ok(())
}

impl Migrator {
    pub(crate) async fn with_startup_lock(
        config: &DbConfig,
        shutdown: &CancellationToken,
        migrate: impl Future<Output = Result<(), MegaError>>,
    ) -> Result<(), MegaError> {
        let (mut session, key) =
            crate::context::startup_stage(shutdown, acquire_startup_lock(config)).await?;
        let result = {
            tokio::pin!(migrate);
            loop {
                tokio::select! {
                    biased;
                    _ = shutdown.cancelled() => break Err(MegaError::Other("service startup cancelled".into())),
                    _ = tokio::time::sleep(Duration::from_millis(100)) => {
                        if !matches!(timeout(SESSION_IO_TIMEOUT, session.ping()).await, Ok(Ok(()))) {
                            break Err(MegaError::Other("migration lock lost".into()));
                        }
                    }
                    result = &mut migrate => break result,
                }
            }
        };
        let release = release_startup_lock(session, key).await;
        if result.is_err() && release.is_err() {
            tracing::warn!("migration lock cleanup failed after startup error");
        }
        result.and(release)
    }
}

/// True when a SeaORM migration error is a Postgres deadlock (`40P01`) or a
/// lock-not-available (`55P03`) that is safe to retry after a short backoff.
/// FIX-OX-26: concurrent test schemas run DDL (qualified-family upgrade and
/// related `ALTER TABLE ... LOCK ... IN ACCESS EXCLUSIVE MODE`) against
/// database-level advisory locks; when two builders interleave table-lock and
/// advisory-lock acquisition in opposite order, Postgres aborts one with
/// `deadlock detected` (40P01) or `lock_not_available` (55P03). Each migration
/// runs in its own transaction, so retrying the whole `Migrator::up` is
/// idempotent and does not weaken any assertion or skip a migration.
pub(crate) fn migration_retryable(e: &sea_orm::DbErr) -> bool {
    let text = format!("{e:?}").to_ascii_lowercase();
    text.contains("40p01")
        || text.contains("deadlock detected")
        || text.contains("55p03")
        || text.contains("lock_not_available")
        || text.contains("lock not available")
}

/// Applies database migrations to the given database connection.
///
/// FIX-OX-26: under the default-parallel test suite multiple schemas bootstrap
/// concurrently. A rare advisory-lock/DDL lock-order inversion makes one
/// migration abort with `40P01`/`55P03`; this retries the whole apply a small
/// bounded number of times (each migration is its own committed transaction) so
/// the suite does not flake while still failing closed on real errors.
async fn apply_migrations_inner(db: &DatabaseConnection, refresh: bool) -> Result<(), MegaError> {
    match refresh {
        true => Migrator::refresh(db).await,
        false => Migrator::up(db, None).await,
    }
    .map_err(|e| {
        log::error!("Failed to apply migrations: {e}");
        MegaError::Db(e)
    })
}

pub async fn apply_migrations(db: &DatabaseConnection, refresh: bool) -> Result<(), MegaError> {
    // A per-test database cloned from the migrated template is already at head
    // and has no user rows. `refresh` would drop that work and replay every
    // migration. Consume the marker so a later refresh in the same test still
    // rebuilds.
    if refresh && consume_cloned_pristine(db).await? {
        return Ok(());
    }
    const ATTEMPTS: u32 = 5;
    for attempt in 0..ATTEMPTS {
        match apply_migrations_inner(db, refresh).await {
            Ok(()) => return Ok(()),
            Err(MegaError::Db(e)) if migration_retryable(&e) && attempt + 1 < ATTEMPTS => {
                log::warn!(
                    "Migration apply hit retryable {e}; retry {}/{} after 250 ms",
                    attempt + 1,
                    ATTEMPTS - 1
                );
                tokio::time::sleep(std::time::Duration::from_millis(250)).await;
            }
            Err(other) => return Err(other),
        }
    }
    unreachable!("bounded retry loop returns or errors inside")
}

async fn consume_cloned_pristine(db: &DatabaseConnection) -> Result<bool, MegaError> {
    // A schema comment is copied with the database. A custom GUC is not.
    let Ok(Some(row)) = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT pg_catalog.obj_description(current_schema()::regnamespace, 'pg_namespace') AS marker",
        ))
        .await
    else {
        return Ok(false);
    };
    let marker: String = match row.try_get("", "marker") {
        Ok(value) => value,
        Err(_) => return Ok(false),
    };
    if marker != "mega2-pristine" {
        return Ok(false);
    }
    db.execute_unprepared(
        "DO $$ BEGIN EXECUTE format('COMMENT ON SCHEMA %I IS %L', current_schema(), 'mega2-used'); END $$;",
    )
        .await
        .map_err(MegaError::Db)?;
    Ok(true)
}

#[cfg(test)]
mod tests {
    use sea_orm::{ActiveModelTrait, ConnectionTrait, DbBackend, EntityTrait, Set, Statement};
    use sea_orm_migration::prelude::{MigrationTrait, MigratorTrait};

    use super::*;
    use crate::{
        callisto::{
            notification_event_types, user_notification_preferences, user_notification_settings,
        },
        jupiter::tests::test_db_connection,
        notification::triggers::{
            EVENT_CL_COMMENT_CREATED, EVENT_CL_MERGED, EVENT_ITEM_REFERENCED,
        },
    };

    #[tokio::test]
    async fn k8s_readiness_advisory_unlock_on_error() {
        let dir = tempfile::tempdir().unwrap();
        let (config, _schema) = crate::jupiter::tests::test_blank_db_config(dir.path()).await;
        let mut observer = PgConnection::connect(&config.db_url).await.unwrap();
        let shutdown = CancellationToken::new();
        const HOLDER_SQL: &str = "SELECT pid FROM pg_locks WHERE locktype = 'advisory'
            AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
            AND classid = 1297043025 AND objid = (1229867350 # hashtext(current_schema()))::oid
            AND objsubid = 2 AND granted";
        let mut holder = 0;
        let error = Migrator::with_startup_lock(&config, &shutdown, async {
            holder = sqlx::query_scalar(HOLDER_SQL)
                .fetch_one(&mut observer)
                .await
                .unwrap();
            Err(MegaError::Other("injected migration failure".into()))
        })
        .await
        .unwrap_err();
        assert!(error.to_string().contains("injected migration failure"));
        assert!(holder > 0);
        tokio::time::timeout(Duration::from_secs(3), async {
            while sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE pid=$1)",
            )
            .bind(holder)
            .fetch_one(&mut observer)
            .await
            .unwrap()
            {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .expect("failed startup closed the dedicated backend");

        let mut calls = 0;
        let result = timeout(
            Duration::from_secs(5),
            Migrator::with_startup_lock(&config, &shutdown, async {
                calls += 1;
                let pid: i32 = sqlx::query_scalar(HOLDER_SQL)
                    .fetch_one(&mut observer)
                    .await
                    .unwrap();
                assert_ne!(holder, pid);
                let terminated: bool = sqlx::query_scalar("SELECT pg_terminate_backend($1)")
                    .bind(pid)
                    .fetch_one(&mut observer)
                    .await
                    .unwrap();
                assert!(terminated);
                std::future::pending::<()>().await;
                Ok(())
            }),
        )
        .await
        .expect("session loss must interrupt pending work");
        assert!(
            result
                .unwrap_err()
                .to_string()
                .contains("migration lock lost")
        );
        assert_eq!(calls, 1);
        assert_eq!(
            sqlx::query_scalar::<_, i32>(HOLDER_SQL)
                .fetch_optional(&mut observer)
                .await
                .unwrap(),
            None
        );
        Migrator::with_startup_lock(&config, &shutdown, async { Ok(()) })
            .await
            .unwrap();
        assert_eq!(
            sqlx::query_scalar::<_, i32>(HOLDER_SQL)
                .fetch_optional(&mut observer)
                .await
                .unwrap(),
            None
        );
        observer.close().await.unwrap();
    }

    #[tokio::test]
    async fn test_apply_migrations() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;
        let result = apply_migrations(&db, false).await;
        assert!(
            result.is_ok(),
            "Failed to apply migrations: {:?}",
            result.err()
        );

        let applied_migrations = Migrator::get_applied_migrations(&db).await.unwrap();
        assert!(!applied_migrations.is_empty(), "No migrations were applied");
    }

    #[tokio::test]
    async fn test_drop_chat_and_notes_schema() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;

        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");

        for table in [
            "message_notifications",
            "messages",
            "channel_membership_updates",
            "channel_memberships",
            "channels",
            "attachments",
            "open_graph_links",
            "non_member_note_views",
            "note_views",
            "notes",
        ] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to be dropped"
            );
        }

        for table in ["reactions", "custom_reactions"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to be dropped"
            );
        }

        {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                "SELECT to_regclass('mega_cl_reviewer')::text AS table_name;".to_owned(),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table 'mega_cl_reviewer' to be dropped"
            );
        }

        {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                "SELECT to_regclass('user_inbox_notifications')::text AS table_name;".to_owned(),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected user_inbox_notifications to be dropped"
            );
        }

        for event_type_code in ["chat.mention.created", "chat.reply.created"] {
            let event_type = notification_event_types::Entity::find_by_id(event_type_code)
                .one(&db)
                .await
                .expect("query notification event type");
            assert!(
                event_type.is_none(),
                "expected '{event_type_code}' event type to be deleted"
            );
        }
    }

    #[tokio::test]
    async fn test_drop_email_jobs_schema() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;

        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");

        for table in ["email_job_attachments", "email_jobs"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to be dropped"
            );
        }

        let stmt = Statement::from_string(
            DbBackend::Postgres,
            "SELECT to_regclass('user_inbox_notifications')::text AS table_name;".to_owned(),
        );
        let row = db
            .query_one_raw(stmt)
            .await
            .expect("query PostgreSQL catalog")
            .expect("PostgreSQL catalog query should return one row");
        let table_name: Option<String> = row
            .try_get("", "table_name")
            .expect("PostgreSQL catalog query should expose table_name");
        assert!(
            table_name.is_none(),
            "expected user_inbox_notifications to be dropped"
        );

        // Forward-only: down must be a no-op (tables stay dropped).
        {
            use sea_orm_migration::SchemaManager;
            let manager = SchemaManager::new(&db);
            crate::jupiter::migration::m20260731_000001_drop_email_jobs::Migration
                .down(&manager)
                .await
                .expect("drop_email_jobs down should be a no-op Ok(())");
        }

        for table in ["email_job_attachments", "email_jobs"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to remain dropped after down no-op"
            );
        }

        let stmt = Statement::from_string(
            DbBackend::Postgres,
            "SELECT to_regclass('user_inbox_notifications')::text AS table_name;".to_owned(),
        );
        let row = db
            .query_one_raw(stmt)
            .await
            .expect("query PostgreSQL catalog")
            .expect("PostgreSQL catalog query should return one row");
        let table_name: Option<String> = row
            .try_get("", "table_name")
            .expect("PostgreSQL catalog query should expose table_name");
        assert!(
            table_name.is_none(),
            "expected user_inbox_notifications to remain dropped after down no-op"
        );
    }

    #[tokio::test]
    async fn test_drop_user_inbox_notifications_schema() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;

        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");

        let stmt = Statement::from_string(
            DbBackend::Postgres,
            "SELECT to_regclass('user_inbox_notifications')::text AS table_name;".to_owned(),
        );
        let row = db
            .query_one_raw(stmt)
            .await
            .expect("query PostgreSQL catalog")
            .expect("PostgreSQL catalog query should return one row");
        let table_name: Option<String> = row
            .try_get("", "table_name")
            .expect("PostgreSQL catalog query should expose table_name");
        assert!(
            table_name.is_none(),
            "expected user_inbox_notifications to be dropped"
        );

        {
            use sea_orm_migration::SchemaManager;
            let manager = SchemaManager::new(&db);
            crate::jupiter::migration::m20260919_000100_drop_user_inbox_notifications::Migration
                .down(&manager)
                .await
                .expect("drop_user_inbox_notifications down should be a no-op Ok(())");
        }

        let stmt = Statement::from_string(
            DbBackend::Postgres,
            "SELECT to_regclass('user_inbox_notifications')::text AS table_name;".to_owned(),
        );
        let row = db
            .query_one_raw(stmt)
            .await
            .expect("query PostgreSQL catalog")
            .expect("PostgreSQL catalog query should return one row");
        let table_name: Option<String> = row
            .try_get("", "table_name")
            .expect("PostgreSQL catalog query should expose table_name");
        assert!(
            table_name.is_none(),
            "expected user_inbox_notifications to remain dropped after down no-op"
        );
    }

    #[tokio::test]
    async fn test_drop_reactions_schema() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;

        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");

        for table in ["reactions", "custom_reactions"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to be dropped"
            );
        }

        {
            use sea_orm_migration::SchemaManager;
            let manager = SchemaManager::new(&db);
            crate::jupiter::migration::m20260919_000300_drop_reactions::Migration
                .down(&manager)
                .await
                .expect("drop_reactions down should be a no-op Ok(())");
        }

        for table in ["reactions", "custom_reactions"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to remain dropped after down no-op"
            );
        }
    }

    #[tokio::test]
    async fn test_drop_mega_cl_reviewer_schema() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;

        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");

        {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                "SELECT to_regclass('mega_cl_reviewer')::text AS table_name;".to_owned(),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected mega_cl_reviewer to be dropped"
            );
        }

        {
            use sea_orm_migration::SchemaManager;
            let manager = SchemaManager::new(&db);
            crate::jupiter::migration::m20260919_000400_drop_mega_cl_reviewer::Migration
                .down(&manager)
                .await
                .expect("drop_mega_cl_reviewer down should be a no-op Ok(())");
        }

        {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                "SELECT to_regclass('mega_cl_reviewer')::text AS table_name;".to_owned(),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected mega_cl_reviewer to remain dropped after down no-op"
            );
        }
    }

    #[tokio::test]
    async fn test_delete_code_review_check_rows() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;

        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");

        for table in ["path_check_configs", "check_result"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!(
                    "SELECT COUNT(*)::bigint AS n FROM {table} WHERE check_type_code = 'code_review';"
                ),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("count query")
                .expect("count row");
            let n: i64 = row.try_get("", "n").expect("n");
            assert_eq!(n, 0, "expected no leftover {table} code_review rows");
        }

        {
            use sea_orm_migration::SchemaManager;
            let manager = SchemaManager::new(&db);
            crate::jupiter::migration::m20260919_000500_delete_code_review_check_rows::Migration
                .down(&manager)
                .await
                .expect("delete_code_review_check_rows down should be a no-op Ok(())");
        }
    }

    #[tokio::test]
    async fn test_delete_cla_sign_check_rows() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;

        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");

        for table in ["path_check_configs", "check_result"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!(
                    "SELECT COUNT(*)::bigint AS n FROM {table} WHERE check_type_code = 'cla_sign';"
                ),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("count query")
                .expect("count row");
            let n: i64 = row.try_get("", "n").expect("n");
            assert_eq!(n, 0, "expected no leftover {table} cla_sign rows");
        }

        {
            use sea_orm_migration::SchemaManager;
            let manager = SchemaManager::new(&db);
            crate::jupiter::migration::m20260919_000800_delete_cla_sign_check_rows::Migration
                .down(&manager)
                .await
                .expect("delete_cla_sign_check_rows down should be a no-op Ok(())");
        }
    }

    #[tokio::test]
    async fn test_drop_mega_code_review_tables() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;

        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");

        for table in [
            "mega_code_review_position",
            "mega_code_review_comment",
            "mega_code_review_anchor",
            "mega_code_review_thread",
        ] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to be dropped"
            );
        }

        {
            use sea_orm_migration::SchemaManager;
            let manager = SchemaManager::new(&db);
            crate::jupiter::migration::m20260919_000600_drop_mega_code_review::Migration
                .down(&manager)
                .await
                .expect("drop_mega_code_review down should be a no-op Ok(())");
        }

        for table in [
            "mega_code_review_position",
            "mega_code_review_comment",
            "mega_code_review_anchor",
            "mega_code_review_thread",
        ] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to remain dropped after down no-op"
            );
        }
    }

    #[tokio::test]
    async fn test_drop_label_tables() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;

        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");

        for table in ["item_labels", "item_assignees", "label"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to be dropped"
            );
        }

        {
            use sea_orm_migration::SchemaManager;
            let manager = SchemaManager::new(&db);
            crate::jupiter::migration::m20260919_000700_drop_label_tables::Migration
                .down(&manager)
                .await
                .expect("drop_label_tables down should be a no-op Ok(())");
        }

        for table in ["item_labels", "item_assignees", "label"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to remain dropped after down no-op"
            );
        }
    }

    #[tokio::test]
    async fn test_drop_mega_issue_tables_schema() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;

        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");

        for table in ["mega_issue", "git_issue", "git_pr"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to be dropped"
            );
        }

        for table in ["mega_cl", "mega_conversation"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_some(),
                "expected shared table '{table}' to remain"
            );
        }

        // Forward-only: down must be a no-op (Issue tables stay dropped).
        {
            use sea_orm_migration::SchemaManager;
            let manager = SchemaManager::new(&db);
            crate::jupiter::migration::m20260831_000000_drop_mega_issue_tables::Migration
                .down(&manager)
                .await
                .expect("drop_mega_issue_tables down should be a no-op Ok(())");
        }

        for table in ["mega_issue", "git_issue", "git_pr"] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(
                table_name.is_none(),
                "expected table '{table}' to remain dropped after down no-op"
            );
        }
    }

    #[tokio::test]
    async fn test_notification_center_schema_and_constraints() {
        let temp_dir = tempfile::TempDir::new().expect("Failed to create temporary directory");
        let db = test_db_connection(temp_dir.path()).await;

        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");

        for table in [
            "notification_event_types",
            "user_notification_settings",
            "user_notification_preferences",
        ] {
            let stmt = Statement::from_string(
                DbBackend::Postgres,
                format!("SELECT to_regclass('{table}')::text AS table_name;"),
            );
            let row = db
                .query_one_raw(stmt)
                .await
                .expect("query PostgreSQL catalog")
                .expect("PostgreSQL catalog query should return one row");
            let table_name: Option<String> = row
                .try_get("", "table_name")
                .expect("PostgreSQL catalog query should expose table_name");
            assert!(table_name.is_some(), "expected table '{table}' to exist");
        }

        let now = chrono::Utc::now().naive_utc();

        // Core event types are seeded by migrations.
        for event_type_code in [
            EVENT_CL_COMMENT_CREATED,
            EVENT_CL_MERGED,
            EVENT_ITEM_REFERENCED,
        ] {
            let seeded = notification_event_types::Entity::find_by_id(event_type_code)
                .one(&db)
                .await
                .expect("query seeded event type");
            assert!(
                seeded.is_some(),
                "{event_type_code} should be seeded by migration"
            );
        }

        // Insert a non-seeded event type for FK-probe tests below.
        notification_event_types::ActiveModel {
            code: Set("custom.event".to_owned()),
            category: Set("custom".to_owned()),
            description: Set("Custom test event".to_owned()),
            system_required: Set(false),
            default_enabled: Set(true),
            created_at: Set(now),
            updated_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("insert custom event type");

        user_notification_settings::ActiveModel {
            username: Set("alice".to_owned()),
            enabled: Set(true),
            created_at: Set(now),
            updated_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("insert user settings");

        user_notification_preferences::ActiveModel {
            username: Set("alice".to_owned()),
            event_type_code: Set("cl.comment.created".to_owned()),
            enabled: Set(false),
            created_at: Set(now),
            updated_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("insert user preference");

        let res = user_notification_preferences::ActiveModel {
            username: Set("alice".to_owned()),
            event_type_code: Set("does.not.exist".to_owned()),
            enabled: Set(true),
            created_at: Set(now),
            updated_at: Set(now),
        }
        .insert(&db)
        .await;
        assert!(res.is_err(), "expected FK violation for unknown event type");
    }
}
