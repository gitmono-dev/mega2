pub mod lock;
pub mod snowflake_worker;

pub use ::redis::{AsyncCommands, aio::ConnectionManager};
use sea_orm::{ConnectionTrait, DatabaseConnection, DbBackend, DbErr, Statement, TransactionTrait};
use tokio_util::sync::CancellationToken;

use crate::{
    common::errors::MegaError,
    config::{
        RedisConfig, redaction::redact_redis_url, secret::is_secret_ref_value,
        validate::validate_redis_config,
    },
};

/// How many times [`init_connection`] has been called, per URL.
///
/// UN-43 needs to assert that the read-only assembly does not initialize Redis
/// *at all*. Inferring it from "the assembly survived an unreachable address"
/// cannot tell a path that never connected from one that connected, swallowed
/// the failure and carried on — and the second is still a side effect.
///
/// Keyed by URL rather than a single counter because the test binary runs its
/// tests in parallel: a global count would be perturbed by whatever else
/// happens to initialize Redis at the same moment, and a test that only passes
/// when nothing else is running is worse than no test.
#[cfg(test)]
static INIT_CALLS: std::sync::LazyLock<std::sync::Mutex<std::collections::HashMap<String, usize>>> =
    std::sync::LazyLock::new(|| std::sync::Mutex::new(std::collections::HashMap::new()));

#[cfg(test)]
pub(crate) fn init_connection_calls_for(url: &str) -> usize {
    INIT_CALLS
        .lock()
        .map(|calls| calls.get(url).copied().unwrap_or(0))
        .unwrap_or(0)
}

fn ensure_redis_crypto_provider() {
    if rustls::crypto::ring::default_provider()
        .install_default()
        .is_err()
    {
        tracing::debug!("rustls crypto provider was already installed before Redis initialization");
    }
}

/// Initializes a Redis multiplexed asynchronous connection from the given configuration.
///
/// # Arguments
/// * `config` - Redis configuration including the connection URL
pub async fn init_connection(config: &RedisConfig) -> Result<ConnectionManager, MegaError> {
    #[cfg(test)]
    if let Ok(mut calls) = INIT_CALLS.lock() {
        *calls.entry(config.url.clone()).or_insert(0) += 1;
    }

    validate_redis_config(config)?;

    if is_secret_ref_value(config.url.trim_start()) {
        return Err(MegaError::Other(
            "redis.url contains an unresolved vault:// SecretRef; it must be resolved before initializing the Redis connection".to_string(),
        ));
    }

    ensure_redis_crypto_provider();

    let redis_url = redact_redis_url(&config.url);
    let client = ::redis::Client::open(config.url.as_str())
        .map_err(|e| MegaError::Other(format!("failed to open Redis URL {redis_url}: {e}")))?;
    let conn = ConnectionManager::new(client)
        .await
        .map_err(|e| MegaError::Other(format!("failed to connect to Redis at {redis_url}: {e}")))?;

    Ok(conn)
}

/// Identify the migrated catalog without including credentials or DSN options.
/// Keep this encoding in one place for runtime admission, cutover and fixtures.
pub async fn snowflake_db_id(
    db: &DatabaseConnection,
    config: &crate::config::DbConfig,
) -> Result<String, MegaError> {
    let invalid = || MegaError::Other("Snowflake database identity unavailable".into());
    // Match sqlx-postgres PgConnectOptions::new_without_pgpass.
    let default_port = std::env::var("PGPORT")
        .ok()
        .and_then(|port| port.parse().ok())
        .unwrap_or(5432);
    let endpoint = snowflake_endpoint(&config.db_url, default_port)?;
    let domain = match std::env::var("MEGA_SNOWFLAKE_DOMAIN") {
        Ok(value) => value,
        Err(std::env::VarError::NotPresent) => String::new(),
        Err(_) => return Err(invalid()),
    };
    let row = db
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT d.oid::text, current_database()::text, current_schema()::text,
                m.version::text, m.applied_at::text
         FROM pg_catalog.pg_database d CROSS JOIN seaql_migrations m
         WHERE d.datname=current_database()
         ORDER BY m.applied_at, m.version COLLATE \"C\" LIMIT 1",
        ))
        .await
        .map_err(|_| invalid())?
        .ok_or_else(invalid)?;
    let mut catalog: [String; 5] = Default::default();
    for (index, field) in catalog.iter_mut().enumerate() {
        *field = row.try_get_by_index(index).map_err(|_| invalid())?;
        if field.is_empty() {
            return Err(invalid());
        }
    }
    let [oid, name, schema, version, applied] = &catalog;
    Ok(catalog_digest([
        oid, name, schema, version, applied, &endpoint, &domain,
    ]))
}

fn snowflake_endpoint(raw: &str, default_port: u16) -> Result<String, MegaError> {
    let invalid = || MegaError::Other("Snowflake database identity unavailable".into());
    let url = url::Url::parse(raw).map_err(|_| invalid())?;
    if url
        .query_pairs()
        .any(|(key, _)| matches!(key.as_ref(), "host" | "hostaddr" | "port" | "dbname"))
    {
        return Err(MegaError::Other(
            "Snowflake requires the PostgreSQL endpoint in the URL authority and path, without connection target overrides in the query".into(),
        ));
    }
    let host = url
        .host_str()
        .filter(|s| !s.is_empty())
        .ok_or_else(invalid)?;
    let name =
        percent_encoding::percent_decode_str(url.path().strip_prefix('/').ok_or_else(invalid)?)
            .decode_utf8()
            .map_err(|_| invalid())?;
    if name.is_empty() || !matches!(url.scheme(), "postgres" | "postgresql") {
        return Err(invalid());
    }
    Ok(format!(
        "{}:{}/{}",
        host.to_ascii_lowercase(),
        url.port().unwrap_or(default_port),
        name
    ))
}

fn catalog_digest(fields: [&str; 7]) -> String {
    use sha2::{Digest, Sha256};

    let mut digest = Sha256::new();
    for field in fields {
        digest.update((field.len() as u64).to_be_bytes());
        digest.update(field.as_bytes());
    }
    hex::encode(digest.finalize())
}

// Keep this list in sync with the migrated schema. See the exclusions in
// k8s_readiness_snowflake_confirm_empty and docs/refactoring/integration.md.
const BUSINESS_TABLES: &str = "
access_token agent_capture_access_audit agent_capture_blob agent_capture_blob_ref
agent_capture_checkpoint agent_capture_deletion_ledger agent_capture_event agent_capture_file_op
agent_capture_ingest_receipt agent_capture_session agent_capture_source_stream
agent_capture_stream_blob agent_capture_tombstone artifact_objects artifact_set_files
artifact_sets audit_logs authz_notify_outbox blob_paths buck_session buck_session_file
check_result ci_callback_nonces cl_webhook_outbox commit_auths git_blob git_commit git_repo
git_tag git_tree github_sync_cursor github_sync_intent github_sync_outbox gpg_key import_refs
import_repo_cleanups issue_cl_references lfs_locks lfs_objects media_entry media_session
media_task mega2_admission_publish mega2_volume_reading mega_blob mega_cl mega_cl_commits
mega_commit mega_conversation mega_group mega_group_member mega_ref_tombstones mega_refs
mega_resource_permission mega_tag mega_tree mega_view mega_view_commit_map mega_view_filter
mega_view_object mega_view_object_ref mega_view_register_log mega_view_root_chain
mega_view_root_chain_scan mega_webhook mega_webhook_delivery mega_webhook_event_type
mst2_chunk_map mst2_chunk_map_gc mst2_chunk_map_leaf mst2_chunk_map_lifetime mst2_chunk_map_node
mst2_chunk_map_source mst2_chunk_reader mst2_chunk_receipt_generation mst2_composed_lease
mst2_composed_publication mst2_fixed_projection mst2_generic_session_storage_binding
mst2_lease_authorization mst2_lease_storage_route mst2_locator_compaction
mst2_metadata_current
mst2_metadata_gc_op mst2_metadata_graph_edge mst2_metadata_graph_node mst2_metadata_graph_root
mst2_metadata_install_seal mst2_metadata_lifetime mst2_metadata_payload mst2_metadata_prepare
mst2_metadata_prepare_page mst2_namespace_binding mst2_namespace_lease mst2_namespace_seq
mst2_namespace_source mst2_namespace_view mst2_native_head mst2_native_publication
mst2_projection_directory mst2_projection_reuse mst2_projection_segment
mst2_publication mst2_publication_outbox mst2_queue_noop_receipt mst2_retention_audit
mst2_retention_edge mst2_retention_gc_log mst2_retention_gc_op mst2_retention_node
mst2_retention_reclaim_halt mst2_retention_root mst2_rooted_source_tree_revision
mst2_snapshot_context mst2_snapshot_lease mst2_snapshot_storage_route mst2_storage_locator
mst2_verified_object
oci_blob_ref oci_manifest oci_tag oci_upload path_check_configs push_queue ssh_keys
trace_checkpoint trace_code_link trace_credential_binding trace_fragment
trace_fragment_membership trace_git_object trace_ingest_attempt trace_legacy_purge
trace_legacy_purge_item trace_legacy_writer_fence trace_object trace_principal trace_ref_update
trace_resource trace_session trace_snapshot trace_snapshot_head trace_snapshot_part
trace_snapshot_session trace_stream trace_target trace_typed_admission
trace_typed_import_cursor trace_typed_recovery trace_typed_reservation
user_notification_preferences user_notification_settings
";

async fn has_business_data(db: &DatabaseConnection) -> Result<bool, DbErr> {
    let tx = db.begin().await?;
    tx.execute_unprepared("SET LOCAL lock_timeout = '2s'")
        .await?;
    tx.execute_unprepared("SET LOCAL statement_timeout = '4s'")
        .await?;
    tx.execute_unprepared("SET LOCAL row_security = off")
        .await?;
    let missing = || DbErr::RecordNotFound("Snowflake history unavailable".to_owned());
    let schema: String = tx
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT pg_catalog.quote_ident(current_schema())",
        ))
        .await?
        .ok_or_else(missing)?
        .try_get_by_index(0)?;
    let checks = BUSINESS_TABLES
        .split_ascii_whitespace()
        .map(|table| format!(r#"EXISTS (SELECT 1 FROM {schema}."{table}")"#))
        .collect::<Vec<_>>()
        .join(" OR ");
    let found = tx
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            format!("SELECT {checks}"),
        ))
        .await?
        .ok_or_else(missing)?
        .try_get_by_index(0)?;
    tx.commit().await?;
    Ok(found)
}

pub(crate) struct DbSnowflakeContext {
    pub(crate) id: String,
    pub(crate) was_fresh_before_migrate: bool,
    pub(crate) auto_migrate: bool,
}

impl DbSnowflakeContext {
    /// The caller must have established that this database has no issuance history.
    pub(crate) async fn register_empty(&self, redis_url: &str) -> Result<uuid::Uuid, MegaError> {
        snowflake_worker::register_empty(redis_url, &self.id, None).await
    }

    /// Requires offline confirmation of zero issuance history for an unbound database.
    pub(crate) async fn confirm_cutover(
        &self,
        db: &DatabaseConnection,
        config: &RedisConfig,
    ) -> Result<uuid::Uuid, MegaError> {
        crate::config::validate::validate_redis_url_literal("redis.url", &config.url)?;
        ensure_redis_crypto_provider();
        snowflake_worker::register_empty(&config.url, &self.id, Some(db)).await
    }

    /// Requires an offline, fully drained domain and an audited relative upper bound.
    pub(crate) async fn restore_through(
        &self,
        config: &RedisConfig,
        through: u64,
    ) -> Result<uuid::Uuid, MegaError> {
        crate::config::validate::validate_redis_url_literal("redis.url", &config.url)?;
        ensure_redis_crypto_provider();
        snowflake_worker::restore_through(
            &config.url,
            &self.id,
            through,
            std::time::SystemTime::now,
        )
        .await
    }

    /// Only databases covered by the offline audit may join before the first lease.
    pub(crate) async fn join_generation(
        &self,
        config: &RedisConfig,
        through: u64,
        generation: uuid::Uuid,
    ) -> Result<uuid::Uuid, MegaError> {
        crate::config::validate::validate_redis_url_literal("redis.url", &config.url)?;
        ensure_redis_crypto_provider();
        snowflake_worker::join_generation(&config.url, &self.id, through, generation).await
    }

    pub(crate) async fn existing(
        db: &DatabaseConnection,
        config: &crate::config::DbConfig,
    ) -> Result<Self, MegaError> {
        Ok(Self {
            id: snowflake_db_id(db, config).await?,
            was_fresh_before_migrate: false,
            auto_migrate: config.auto_migrate,
        })
    }
}

pub(crate) async fn init_connection_with_context(
    config: &RedisConfig,
    db: Option<&DbSnowflakeContext>,
    shutdown: &CancellationToken,
) -> Result<ConnectionManager, MegaError> {
    let db = db.ok_or_else(crate::jupiter::utils::id_generator::unavailable)?;
    let conn = init_connection(config).await?;
    #[cfg(not(test))]
    {
        // Only the migration lock winner observed the pre-migration catalog.
        // A failed or interrupted registration must never be inferred on retry.
        if db.auto_migrate && db.was_fresh_before_migrate && !shutdown.is_cancelled() {
            let registration_enabled = match std::env::var("MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER") {
                Err(std::env::VarError::NotPresent) => true,
                Ok(value) => value.eq_ignore_ascii_case("false"),
                Err(std::env::VarError::NotUnicode(_)) => false,
            };
            if registration_enabled {
                let generation = db.register_empty(&config.url).await?;
                tracing::info!(%generation, "Snowflake fresh database registered");
            }
        }
        snowflake_worker::start(&config.url, &db.id, shutdown).await?;
    }
    #[cfg(test)]
    {
        if db.id.is_empty() || shutdown.is_cancelled() {
            return Err(crate::jupiter::utils::id_generator::unavailable());
        }
        crate::jupiter::utils::id_generator::ensure_initialized();
    }
    Ok(conn)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stable_identity_rejects_connection_target_overrides() {
        for raw in [
            "postgres://DB/mono%E5%BA%93",
            "postgresql://other@db:5432/mono库?application_name=test",
        ] {
            let endpoint = snowflake_endpoint(raw, 5432).unwrap();
            assert_eq!(endpoint, "db:5432/mono库");
            assert_eq!(
                catalog_digest([
                    "123",
                    "mono库",
                    "public",
                    "m001",
                    "1700000000",
                    &endpoint,
                    ""
                ]),
                "8aae4f4331c2f4e64b1f1ff15de11b22c4ffbda5732e251bd45797c62c044492"
            );
        }
        assert_eq!(
            snowflake_endpoint("postgres://db/main", 15432).unwrap(),
            "db:15432/main"
        );
        assert_eq!(
            snowflake_endpoint("postgres://db:6432/main", 15432).unwrap(),
            "db:6432/main"
        );
        for key in ["host", "hostaddr", "port", "dbname", "h%6fst"] {
            let error =
                snowflake_endpoint(&format!("postgres://db/main?{key}=private"), 5432).unwrap_err();
            assert!(error.to_string().contains("connection target overrides"));
            assert!(!error.to_string().contains("private"));
        }
    }

    #[tokio::test]
    async fn k8s_readiness_init_connection_without_context_refuses_id_gen() {
        let server = snowflake_worker::tests::PrivateRedis::start();
        let config = RedisConfig {
            url: server.url.clone(),
        };
        let mut connection = init_connection(&config).await.unwrap();
        assert!(
            init_connection_with_context(&config, None, &CancellationToken::new())
                .await
                .is_err()
        );
        assert!(crate::jupiter::utils::id_generator::active().is_err());
        assert_eq!(
            redis::cmd("DBSIZE")
                .query_async::<usize>(&mut connection)
                .await
                .unwrap(),
            0
        );
    }

    #[tokio::test]
    async fn init_connection_returns_error_for_invalid_config() {
        let config = RedisConfig {
            url: "http://localhost:6379".to_string(),
        };

        let err = init_connection(&config)
            .await
            .expect_err("invalid Redis URL scheme should fail before connecting");

        assert!(err.to_string().contains("redis.url scheme"));
    }

    #[tokio::test]
    async fn init_connection_rejects_unresolved_secret_ref_without_leaking_path() {
        let config = RedisConfig {
            url: "vault://secret/config/test/redis/url#value".to_string(),
        };

        let err = init_connection(&config)
            .await
            .expect_err("unresolved redis.url SecretRef should fail before opening client");
        let message = err.to_string();

        assert!(message.contains("unresolved vault:// SecretRef"));
        assert!(!message.contains("config/test/redis/url"));
        assert!(!message.contains("#value"));
    }
}
