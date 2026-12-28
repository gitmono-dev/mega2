use std::{collections::HashMap, net::SocketAddr, str::FromStr, sync::Arc, time::Duration};

use clap::Args;
use ed25519_dalek::pkcs8::spki::der::pem::LineEnding;
use russh::{
    Preferred,
    keys::{Algorithm, PrivateKey},
    server::Server,
};
use sea_orm::sqlx::{self, Connection, PgConnection, PgPool};
use tokio::{sync::Mutex, time::timeout};
use tokio_util::sync::CancellationToken;

use crate::{
    ceres::api_service::{cache::GitObjectCache, state::ProtocolApiState},
    common::errors::{MegaError, MegaResult},
    context::AppContext,
    contract::{
        git_protocol::ssh::SshServer,
        policy::enforcement::Enforcement,
        vault::integration::vault_core::{VaultCore, VaultCoreInterface},
    },
    server::CommonHttpOptions,
};

#[derive(Args, Clone, Debug)]
pub struct SshOptions {
    #[clap(flatten)]
    pub common: CommonHttpOptions,

    #[clap(flatten)]
    pub custom: SshCustom,
}

#[derive(Args, Clone, Debug)]
pub struct SshCustom {
    #[arg(long, default_value_t = 2222)]
    ssh_port: u16,
}

/// start an ssh server
pub async fn start_server(
    ctx: AppContext,
    command: &SshOptions,
    bound: tokio::sync::oneshot::Sender<()>,
) -> MegaResult {
    // we need to persist the key to prevent key expired after server restart.
    let p_key = load_key(ctx.clone()).await?;
    let ru_config = russh::server::Config {
        auth_rejection_time: std::time::Duration::from_secs(3),
        keys: vec![p_key],
        preferred: Preferred {
            // key: Cow::Borrowed(&[CERT_ECDSA_SHA2_P256]),
            ..Preferred::default()
        },
        auth_rejection_time_initial: Some(std::time::Duration::from_secs(0)),
        ..Default::default()
    };

    let ru_config = Arc::new(ru_config);

    let SshOptions {
        common: CommonHttpOptions { host, .. },
        custom: SshCustom { ssh_port },
    } = command;

    // First-build the shared authorization snapshot before the SSH listener
    // binds (UN-03). `off` is a no-op; in `multi` the HTTP server already built
    // it (idempotent `ensure`).
    let enforcement = Enforcement::parse(&ctx.storage.config().cedar.enforcement)
        .ok_or_else(|| MegaError::Other("invalid cedar.enforcement".to_string()))?;
    crate::server::http_server::ensure_authz_first_build(
        &ctx.entity_store,
        &ctx.storage,
        enforcement,
    )
    .await?;

    if ctx.storage.config().git.storage_only()
        && ctx.storage.config().git.ssh_receive_pack != Some(false)
    {
        return Err(MegaError::Other(
            "git.push_auth requires git.ssh_receive_pack=false (SSH receive-pack must be explicitly disabled for storage-only)".to_string(),
        ));
    }

    ctx.storage.check_view_reserved_startup().await?;

    let state = ProtocolApiState {
        storage: ctx.storage.clone(),
        git_object_cache: Arc::new(GitObjectCache {
            connection: ctx.connection.clone(),
            prefix: std::env::var("MEGA_GIT_OBJECT_CACHE_PREFIX")
                .unwrap_or_else(|_| "git-object-rkyv:v1".to_string()),
        }),
        entity_store: ctx.entity_store.clone(),
    };
    let mut ssh_server = SshServer {
        clients: Arc::new(Mutex::new(HashMap::new())),
        state,
        id: 0,
        channels: HashMap::new(),
        v2_channels: HashMap::new(),
        authenticated_user: None,
        authenticated_credential: None,
    };
    let server_url = format!("{host}:{ssh_port}");
    let addr = SocketAddr::from_str(&server_url)
        .map_err(|e| MegaError::Other(format!("Invalid SSH listen address {server_url}: {e}")))?;
    let listener = tokio::net::TcpListener::bind(addr)
        .await
        .map_err(|e| MegaError::Other(format!("SSH server failed: {e}")))?;
    let bound_addr = listener
        .local_addr()
        .map_err(|e| MegaError::Other(format!("SSH server failed: {e}")))?;
    if ctx.service_shutdown.is_cancelled() {
        return Err(MegaError::Other("SSH startup cancelled".into()));
    }
    let _ = bound.send(());
    tracing::info!(address = %bound_addr, "SSH server started up");
    ssh_server
        .run_on_socket(ru_config, &listener)
        .await
        .map_err(|e| MegaError::Other(format!("SSH server failed: {e}")))?;
    Ok(())
}

const KEY_LOCK: (i32, i32) = (1297043025, 1229867352);
const LOCK_IO: Duration = Duration::from_secs(2);

pub async fn load_key(ctx: AppContext) -> Result<PrivateKey, MegaError> {
    let storage = ctx.storage.vault_storage();
    load_host_key(
        &ctx.vault,
        storage.base.connection.get_postgres_connection_pool(),
        &ctx.service_shutdown,
    )
    .await
}

fn cancelled() -> MegaError {
    MegaError::Other("SSH startup cancelled".into())
}

fn lost() -> MegaError {
    MegaError::Other("SSH host key lock lost".into())
}

async fn load_host_key(
    vault: &VaultCore,
    pool: &PgPool,
    shutdown: &CancellationToken,
) -> Result<PrivateKey, MegaError> {
    let existing = tokio::select! {
        biased;
        _ = shutdown.cancelled() => return Err(cancelled()),
        key = read_key(vault) => key?,
    };
    if let Some(key) = existing {
        return Ok(key);
    }
    with_key_lock(pool, shutdown, async {
        if let Some(key) = read_key(vault).await? {
            return Ok(key);
        }
        generate_key(vault).await
    })
    .await
}

async fn with_key_lock<T>(
    pool: &PgPool,
    shutdown: &CancellationToken,
    work: impl Future<Output = Result<T, MegaError>>,
) -> Result<T, MegaError> {
    let budget = pool.options().get_acquire_timeout();
    let options = pool.connect_options();
    let mut session = tokio::select! {
        biased;
        _ = shutdown.cancelled() => return Err(cancelled()),
        result = timeout(budget, PgConnection::connect_with(&options)) => {
            result.map_err(|_| MegaError::Other("SSH host key lock connection timed out".into()))?
                .map_err(|_| MegaError::Other("SSH host key lock connection failed".into()))?
        }
    };
    let result = lock_and_run(&mut session, shutdown, budget, work).await;
    let closed = timeout(LOCK_IO, session.close()).await;
    if !matches!(closed, Ok(Ok(()))) {
        tracing::warn!("SSH host key lock connection close failed");
        if result.is_ok() {
            return Err(lost());
        }
    }
    result
}

async fn lock_and_run<T>(
    session: &mut PgConnection,
    shutdown: &CancellationToken,
    budget: Duration,
    work: impl Future<Output = Result<T, MegaError>>,
) -> Result<T, MegaError> {
    let (class, object) = KEY_LOCK;
    #[cfg(test)]
    let object = object
        ^ sqlx::query_scalar::<_, i32>("SELECT hashtext(current_schema())")
            .fetch_one(&mut *session)
            .await
            .map_err(|_| lost())?;
    let acquire = async {
        sqlx::query(
            "SELECT pg_catalog.set_config('lock_timeout', $1, false),
                      pg_catalog.set_config('client_connection_check_interval', '100ms', false)",
        )
        .bind(format!("{}ms", budget.as_millis().max(1)))
        .execute(&mut *session)
        .await?;
        sqlx::query("SELECT pg_catalog.pg_advisory_lock($1, $2)")
            .bind(class)
            .bind(object)
            .execute(&mut *session)
            .await
    };
    tokio::select! {
        biased;
        _ = shutdown.cancelled() => return Err(cancelled()),
        acquired = timeout(budget.saturating_add(LOCK_IO), acquire) => match acquired {
            Ok(Ok(_)) => {}
            Ok(Err(e)) if e.as_database_error().and_then(|d| d.code()).as_deref() != Some("55P03") => {
                return Err(MegaError::Other("SSH host key lock acquisition failed".into()));
            }
            _ => return Err(MegaError::Other("SSH host key lock wait timed out".into())),
        }
    }

    let result = {
        tokio::pin!(work);
        loop {
            tokio::select! {
                biased;
                _ = shutdown.cancelled() => break Err(cancelled()),
                _ = tokio::time::sleep(Duration::from_millis(100)) => {
                    if !matches!(timeout(LOCK_IO,session.ping()).await, Ok(Ok(()))) {
                        break Err(lost());
                    }
                }
                outcome = &mut work => break outcome,
            }
        }
    };
    let released = timeout(
        LOCK_IO,
        sqlx::query_scalar::<_, bool>("SELECT pg_catalog.pg_advisory_unlock($1, $2)")
            .bind(class)
            .bind(object)
            .fetch_one(&mut *session),
    )
    .await;
    if !matches!(released, Ok(Ok(true))) {
        return Err(lost());
    }
    result
}

async fn read_key(vault: &VaultCore) -> Result<Option<PrivateKey>, MegaError> {
    vault
        .read_secret("ssh_server_key")
        .await?
        .map(|ssh_key| {
            let secret_key = ssh_key
                .get("secret_key")
                .and_then(|value| value.as_str())
                .ok_or_else(|| {
                    MegaError::Other(
                        "Vault secret ssh_server_key is missing secret_key".to_string(),
                    )
                })?;
            PrivateKey::from_openssh(secret_key).map_err(|e| {
                MegaError::Other(format!(
                    "Vault secret ssh_server_key contains an invalid OpenSSH private key: {e}"
                ))
            })
        })
        .transpose()
}

async fn generate_key(vault: &VaultCore) -> Result<PrivateKey, MegaError> {
    // Generate a keypair if not present in the vault.
    //
    // `rand::rng()` returns rand 0.10's thread-local CSPRNG (ChaCha, OS-seeded),
    // which implements `CryptoRng` — the bound required by `ssh-key` 0.7's
    // `PrivateKey::random`. This matches the pattern used by russh's own tests
    // and avoids the `OsRng.unwrap_err()` dance that the new `TryRngCore`-only
    // `rand_core::OsRng` would otherwise force on us.
    let keys = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519)
        .map_err(|e| MegaError::Other(format!("Failed to generate SSH server key: {e}")))?;
    let encoded_key = keys.to_openssh(LineEnding::CR).map_err(|e| {
        MegaError::Other(format!("Failed to encode SSH server key as OpenSSH: {e}"))
    })?;
    let secret = serde_json::json!({
        "secret_key": encoded_key.as_str(),
    })
    .as_object()
    .ok_or_else(|| MegaError::Other("Failed to build SSH server key secret".to_string()))?
    .clone();

    vault.write_secret("ssh_server_key", Some(secret)).await?;
    Ok(keys)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::jupiter::tests::test_storage;

    const LOCKS: &str = "SELECT count(*) FROM pg_locks
        WHERE locktype = 'advisory' AND classid = 1297043025 AND objsubid = 2
        AND objid = (1229867352 # hashtext(current_schema()))::oid
        AND database = (SELECT oid FROM pg_database WHERE datname = current_database())";

    async fn wait_for_locks(pool: &PgPool, count: i64) {
        timeout(Duration::from_secs(10), async {
            while sqlx::query_scalar::<_, i64>(LOCKS)
                .fetch_one(pool)
                .await
                .unwrap()
                != count
            {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .unwrap();
    }

    #[tokio::test]
    async fn k8s_readiness_host_key_advisory_lock() {
        let root = tempfile::tempdir().unwrap();
        let storage = test_storage(root.path()).await;
        let vault = VaultCore::config(storage.vault_storage(), root.path().join("vault.key"))
            .await
            .unwrap();
        let store = storage.vault_storage();
        let pool = store.base.connection.get_postgres_connection_pool();
        let shutdown = CancellationToken::new();
        assert!(read_key(&vault).await.unwrap().is_none());
        let options = pool.connect_options();
        let mut blocker = PgConnection::connect_with(&options).await.unwrap();
        sqlx::query("SELECT pg_advisory_lock(1297043025, 1229867352 # hashtext(current_schema()))")
            .execute(&mut blocker)
            .await
            .unwrap();

        let spawn = |token: CancellationToken| {
            let vault = vault.clone();
            let pool = pool.clone();
            tokio::spawn(async move { load_host_key(&vault, &pool, &token).await })
        };
        let cancelled_wait = CancellationToken::new();
        let waiter = spawn(cancelled_wait.clone());
        wait_for_locks(pool, 2).await;
        cancelled_wait.cancel();
        assert!(
            timeout(Duration::from_secs(4), waiter)
                .await
                .unwrap()
                .unwrap()
                .is_err()
        );
        wait_for_locks(pool, 1).await;
        let jobs: Vec<_> = (0..4).map(|_| spawn(shutdown.clone())).collect();
        wait_for_locks(pool, 5).await;
        assert!(read_key(&vault).await.unwrap().is_none());
        assert!(
            sqlx::query_scalar::<_, bool>(
                "SELECT pg_advisory_unlock(1297043025, 1229867352 # hashtext(current_schema()))"
            )
            .fetch_one(&mut blocker)
            .await
            .unwrap()
        );
        blocker.close().await.unwrap();
        let mut public_keys = Vec::new();
        for job in jobs {
            let key = timeout(Duration::from_secs(15), job)
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            assert_eq!(key.algorithm(), Algorithm::Ed25519);
            public_keys.push(key.public_key().clone());
        }
        wait_for_locks(pool, 0).await;
        let saved = read_key(&vault).await.unwrap().unwrap();
        assert!(public_keys.iter().all(|key| key == saved.public_key()));

        // The hot path must still succeed while another backend holds the key lock.
        let result: Result<(), MegaError> = with_key_lock(pool, &shutdown, async {
            let key = timeout(
                Duration::from_secs(3),
                load_host_key(&vault, pool, &shutdown),
            )
            .await
            .unwrap()
            .unwrap();
            assert_eq!(key.public_key(), saved.public_key());
            Err(MegaError::Other("test work failed".into()))
        })
        .await;
        assert!(result.unwrap_err().to_string().contains("test work failed"));
        wait_for_locks(pool, 0).await;
        let stop = CancellationToken::new();
        let result = with_key_lock(pool, &stop, async {
            stop.cancel();
            std::future::pending::<Result<(), MegaError>>().await
        })
        .await;
        assert!(
            result
                .unwrap_err()
                .to_string()
                .contains("SSH startup cancelled")
        );
        wait_for_locks(pool, 0).await;
    }
}
