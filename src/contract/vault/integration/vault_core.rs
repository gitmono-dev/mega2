use std::{
    fs,
    path::{Path, PathBuf},
    sync::Arc,
    time::{Duration, SystemTime},
};

use async_trait::async_trait;
use libvault::{
    RustyVault,
    config::{Config, MountEntryHMACLevel},
    core::{Core, CoreState},
    errors::RvError,
    handler::{AuthHandler, Handler},
    logical::{Auth, Backend as LogicalBackend, Response, SecretData},
    modules::{
        auth::{AuthModule, ExpirationManager, TokenStore},
        policy::{PolicyModule, PolicyStore},
    },
    mount::{MountTable, SYSTEM_BARRIER_PREFIX},
    shamir::ShamirSecret,
    storage::{Backend, Storage as BarrierStorage, barrier_view::BarrierView},
    utils::deserialize_system_time,
};
use sea_orm::{
    DatabaseConnection,
    sqlx::{self, Connection, PgConnection},
};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use tokio::time::timeout;
use tokio_util::sync::CancellationToken;

use crate::{
    common::errors::{MegaError, VaultError, VaultResult},
    config::{DbConfig, VaultAuditConfig, VaultConfig, mega_base},
    contract::vault::integration::{
        jupiter_backend::JupiterBackend, readonly_backend::ReadonlyBackend,
    },
    jupiter::storage::{
        Storage,
        base_storage::{BaseStorage, StorageConnector},
        init::database_connection,
        vault_storage::{BootstrapState, CreateOnceFence, VaultStorage},
    },
};

const CORE_KEY_FILE: &str = "core_key.json";
const BOOTSTRAP_COMMITTED: &str = "__vault_bootstrap_committed__";
const SECRET_MOUNT: &str = "secret";

tokio::task_local! {
    /// Optional caller identity for `vault_audit` records (vault.md stage H "who").
    /// Entry points wrap secret operations in [`with_audit_caller`]; unset falls
    /// back to `"unknown"`.
    static AUDIT_CALLER: Option<String>;
}

/// Run `future` with `caller` attributed to every `vault_audit` record emitted
/// by secret operations on the current task. Non-invasive alternative to
/// threading a caller parameter through every `VaultCoreInterface` call site.
pub async fn with_audit_caller<F, R>(caller: &str, future: F) -> R
where
    F: std::future::Future<Output = R>,
{
    AUDIT_CALLER.scope(Some(caller.to_string()), future).await
}

fn current_audit_caller() -> String {
    AUDIT_CALLER
        .try_with(|c| c.clone())
        .ok()
        .flatten()
        .unwrap_or_else(|| "unknown".to_string())
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct CoreKey {
    secret_shares: Vec<Vec<u8>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    root_token: Option<String>,
    #[serde(default)]
    runtime_tokens: RuntimeTokens,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct RuntimeTokens {
    #[serde(default)]
    ssh: String,
    #[serde(default)]
    pgp: String,
    #[serde(default)]
    nostr: String,
    #[serde(default)]
    pki: String,
    #[serde(default)]
    config: String,
    #[serde(default)]
    generic: String,
}

impl RuntimeTokens {
    fn is_complete(&self) -> bool {
        !self.ssh.is_empty()
            && !self.pgp.is_empty()
            && !self.nostr.is_empty()
            && !self.pki.is_empty()
            && !self.config.is_empty()
            && !self.generic.is_empty()
    }

    fn token_for_secret(&self, name: SecretName<'_>) -> &str {
        match name.as_str() {
            "ssh_server_key" => &self.ssh,
            "pgp-signed-secret" => &self.pgp,
            "nostr_identity_key" => &self.nostr,
            name if name.starts_with("config/") => &self.config,
            _ => &self.generic,
        }
    }

    fn token_for_api_path(&self, path: &str) -> &str {
        if path.starts_with("pki/") || path.starts_with("sys/mounts/pki") {
            &self.pki
        } else {
            &self.generic
        }
    }
}

// ---------------------------------------------------------------------------
// Readonly bootstrap (UN-31)
// ---------------------------------------------------------------------------
//
// `RustyVault::unseal` routes through the crate-private `Core::post_unseal`,
// which — before the caller can read a single secret — plants the default mount
// table when it is absent, rewrites entries left in an older format, repairs the
// auth mount, writes the built-in ACL policies, mints a token salt, and starts a
// thread that revokes expired leases and deletes their records.
//
// None of that can be turned off from outside, so this does not try to: it
// drives the barrier and its own readonly counterpart of `post_unseal`
// directly, and simply never asks for the repairs. The library needs no fork
// for this — `Core`'s fields, the barrier trait, `MountTable::load`,
// `ShamirSecret::combine` and the module handles are all public, and only
// `AuthModule` and `PolicyModule` override `Module::init` at all, so the
// readonly variant of "init every module" is those two rebuilt and nothing
// else. The full public-API inventory, the upstream anchors it rests on, and
// the known fragile points are in `docs/refactoring/vault.md` ("VLT-S1").

/// Where the token salt lives, relative to the system barrier view.
///
/// Upstream keeps these as private constants in `modules/auth/token_store.rs`,
/// so they are mirrored rather than imported. The pairing is load-bearing: the
/// salt has to be checked *before* `TokenStore::new` runs, because that is what
/// mints one when it is missing. `un31_a_missing_token_salt_fails_closed` keeps
/// the mirror honest — it deletes the salt at this exact path and requires the
/// writable control to mint it back, so a path change upstream turns the
/// control red rather than passing silently.
const TOKEN_SUB_PATH: &str = "token/";
const TOKEN_SALT_LOCATION: &str = "salt";

fn readonly_open(error: RvError) -> VaultError {
    VaultError::ReadonlyOpen(error.to_string())
}

/// The serde shape of the library's own lease entry.
///
/// Used only to answer "would restoring this record have had to rewrite it?".
/// The library's restore path converts an older-format entry and writes the
/// converted one back; under a readonly open that write would be caught by the
/// backstop and the caller would be told "write denied" rather than what is
/// actually wrong. `LeaseEntry` is private upstream, so this mirrors its fields
/// — `data` being a required object is the discriminator, and the timestamps go
/// through the library's own deserializer so the two cannot drift apart in how
/// they read a time.
#[derive(Deserialize)]
#[allow(dead_code)]
struct StoredLease {
    #[serde(default)]
    lease_id: String,
    client_token: String,
    path: String,
    data: Map<String, Value>,
    secret: Option<SecretData>,
    auth: Option<Auth>,
    #[serde(deserialize_with = "deserialize_system_time")]
    issue_time: SystemTime,
    #[serde(deserialize_with = "deserialize_system_time")]
    expire_time: SystemTime,
    #[serde(default)]
    revoke_err: String,
}

/// Build a sealed vault over `backend` that can never start the mounts monitor.
///
/// The monitor reloads mount tables on a timer and can re-mount while an audit
/// is mid-read, so whether it exists is a decision of the mode rather than of
/// the caller's configuration — the interval is forced to zero here even when
/// the caller asked for one.
pub(crate) fn readonly_vault(
    backend: Arc<dyn Backend>,
    config: Option<&Config>,
) -> VaultResult<RustyVault> {
    let mut config = config.cloned().unwrap_or_default();
    config.mounts_monitor_interval = 0;
    RustyVault::new(backend, Some(&config)).map_err(|e| VaultError::RustyVaultCreate(e.to_string()))
}

/// Unseal `rvault` and bring it up read-only.
///
/// `keys` must hold at least the configured threshold of unseal shares; the
/// first `threshold` of them are combined here rather than fed one at a time to
/// `Core::unseal`, which is the call that would run the repairing post-unseal.
pub(crate) async fn readonly_unseal(rvault: &RustyVault, keys: &[&[u8]]) -> VaultResult<()> {
    let core = rvault.core.load_full();

    if !core
        .barrier
        .inited()
        .await
        .map_err(|e| VaultError::InitializationState(e.to_string()))?
    {
        return Err(VaultError::ReadonlyNotInitialized);
    }

    let seal_config = core.seal_config().await.map_err(readonly_open)?;
    let threshold = seal_config.secret_threshold as usize;
    if keys.len() < threshold {
        return Err(VaultError::CoreKeyTooFewShares {
            expected: threshold,
            actual: keys.len(),
        });
    }
    let shares: Vec<Vec<u8>> = keys
        .iter()
        .take(threshold)
        .map(|key| key.to_vec())
        .collect();

    // Retired shares are refused here exactly as the ordinary unseal refuses
    // them. Reading through a share someone rotated away is not a readonly
    // concession worth making.
    if let Ok(deprecated) = core.deprecated_unseal_keys_set().await
        && shares.iter().any(|share| deprecated.contains(share))
    {
        return Err(VaultError::Unseal(
            "an unseal key share has been deprecated".to_string(),
        ));
    }

    let kek = if threshold <= 1 {
        shares
            .first()
            .cloned()
            .ok_or_else(|| VaultError::Unseal("no unseal key share was supplied".to_string()))?
    } else {
        ShamirSecret::combine(shares).ok_or_else(|| {
            VaultError::Unseal("not enough valid key shares to unseal vault".to_string())
        })?
    };

    core.barrier
        .unseal(&kek)
        .await
        .map_err(|e| VaultError::Unseal(e.to_string()))?;

    // The state the ordinary unseal installs, minus the key material a readonly
    // handle has no use for: `kek` and the accumulated shares are private and
    // feed only `generate_unseal_keys`, which is a write path.
    let mut state = CoreState::default();
    state.hmac_key = core.barrier.derive_hmac_key().map_err(readonly_open)?;
    state.system_view = Some(Arc::new(BarrierView::new(
        core.barrier.clone(),
        SYSTEM_BARRIER_PREFIX,
    )));
    state.sealed = false;
    core.state.store(Arc::new(state));

    readonly_post_unseal(&core).await
}

/// Open an already-initialized vault over `backend` without changing it.
///
/// The library-level half of [`VaultCore::open_readonly`], kept separate so the
/// UN-31 suite can drive it over an in-memory backend, where a repair that did
/// happen is visible as a changed byte.
pub(crate) async fn open_readonly_core(
    backend: Arc<dyn Backend>,
    config: Option<&Config>,
    keys: &[&[u8]],
) -> VaultResult<RustyVault> {
    let rvault = readonly_vault(backend, config)?;
    readonly_unseal(&rvault, keys).await?;
    Ok(rvault)
}

/// The readonly counterpart of the crate-private `Core::post_unseal`.
async fn readonly_post_unseal(core: &Arc<Core>) -> VaultResult<()> {
    // Registration only: every module's `setup` adds backends and handlers and
    // writes nothing.
    core.module_manager.setup(core).map_err(readonly_open)?;

    let hmac_key = core.state.load().hmac_key.clone();

    load_mount_table_readonly(
        &core.mounts_router.mounts,
        core.barrier.as_storage(),
        Some(&hmac_key),
        core.mount_entry_hmac_level,
        "core mount table",
    )
    .await?;

    core.mounts_router
        .setup(core.clone())
        .map_err(readonly_open)?;

    // Auth first, and not by preference: `Core::add_auth_handler` reaches into
    // the auth module and unwraps its token store, so the policy module's
    // handler registration below would panic if this had not run yet.
    let auth = core.module_manager.get_module::<AuthModule>("auth").ok_or(
        VaultError::ReadonlyStateIncomplete {
            detail: "auth module",
        },
    )?;
    readonly_init_auth(&auth, core).await?;

    let policy = core
        .module_manager
        .get_module::<PolicyModule>("policy")
        .ok_or(VaultError::ReadonlyStateIncomplete {
            detail: "policy module",
        })?;
    // `PolicyModule::init` would go on to call `setup_policy`, which plants the
    // built-in ACL policies when they are absent and rewrites the immutable
    // ones when their text has drifted — this process editing the very policy
    // set it was opened to read.
    let policy_store = PolicyStore::new(core).await.map_err(readonly_open)?;
    policy.policy_store.store(policy_store.clone());
    core.add_auth_handler(policy_store as Arc<dyn AuthHandler>)
        .map_err(readonly_open)?;

    Ok(())
}

/// `AuthModule::init`, minus every repair and minus the checker thread.
// The auth-backend factory's signature is fixed by `LogicalBackendNewFunc`, so
// its `Result<_, RvError>` cannot be boxed here; `RvError` is a large enum and
// upstream allows this same lint crate-wide for that reason.
#[allow(clippy::result_large_err)]
async fn readonly_init_auth(auth: &Arc<AuthModule>, core: &Arc<Core>) -> VaultResult<()> {
    let hmac_key = core.state.load().hmac_key.clone();

    // An initialized vault already has a token salt. `TokenStore::new` mints one
    // when it is missing, so the check has to happen first: minting would both
    // write and silently change how every token in that vault hashes, and
    // letting the backstop catch it would report "write denied" instead of the
    // actual condition.
    let system_view =
        core.state
            .load()
            .system_view
            .clone()
            .ok_or(VaultError::ReadonlyStateIncomplete {
                detail: "system view",
            })?;
    let token_view = system_view.new_sub_view(TOKEN_SUB_PATH);
    let salt_present = token_view
        .get(TOKEN_SALT_LOCATION)
        .await
        .map_err(readonly_open)?
        .is_some_and(|entry| !entry.value.is_empty());
    if !salt_present {
        return Err(VaultError::ReadonlyStateIncomplete {
            detail: "token salt",
        });
    }

    let expiration = ExpirationManager::new(core).map_err(readonly_open)?.wrap();
    let token_store = TokenStore::new(core, expiration.clone())
        .await
        .map_err(readonly_open)?
        .wrap();
    expiration
        .set_token_store(&token_store)
        .map_err(readonly_open)?;

    // `auth.expiration` is deliberately left empty. `AuthModule::init` is the
    // only place that starts the expired-lease worker, and also the only place
    // that fills this slot, and nothing else in the library reads it — so an
    // empty slot is a direct, public statement that the worker never started,
    // rather than an inference from not having observed a revocation. That
    // inference would only ever be a race with the 200ms tick.
    auth.token_store.store(Some(token_store.clone()));

    let backend_token_store = token_store.clone();
    auth.add_auth_backend(
        "token",
        Arc::new(
            move |_core: Arc<Core>| -> Result<Arc<dyn LogicalBackend>, RvError> {
                let mut backend = backend_token_store.new_backend();
                backend.init()?;
                Ok(Arc::new(backend))
            },
        ),
    )
    .map_err(readonly_open)?;

    load_mount_table_readonly(
        &auth.mounts_router.mounts,
        auth.barrier.as_storage(),
        Some(&hmac_key),
        core.mount_entry_hmac_level,
        "auth mount table",
    )
    .await?;
    auth.setup_auth().map_err(readonly_open)?;

    readonly_scan_leases(&expiration).await?;

    core.add_handler(token_store as Arc<dyn Handler>)
        .map_err(readonly_open)?;

    Ok(())
}

/// Load a mount table, and refuse rather than repair it.
///
/// The two repairs the library's own loader performs — planting the default
/// mounts when the table is absent, and rewriting entries left in an older
/// format — are exactly what a readonly open must not do. Neither can be
/// silently skipped either: a vault whose mount table is missing or stale has
/// not been read correctly, and reporting on it as if it had been would be
/// worse than refusing.
async fn load_mount_table_readonly(
    mounts: &Arc<MountTable>,
    storage: &dyn BarrierStorage,
    hmac_key: Option<&[u8]>,
    hmac_level: MountEntryHMACLevel,
    detail: &'static str,
) -> VaultResult<()> {
    match mounts.load(storage, hmac_key, hmac_level).await {
        Ok(_) => {}
        Err(RvError::ErrConfigLoadFailed) => {
            return Err(VaultError::ReadonlyStateIncomplete { detail });
        }
        Err(err) => return Err(readonly_open(err)),
    }

    // The read-only counterpart of the scan the library's `mount_update` runs
    // before deciding it has to persist.
    let entries = mounts
        .entries
        .read()
        .map_err(|_| VaultError::ReadonlyStateIncomplete { detail })?;
    for mount_entry in entries.values() {
        let entry = mount_entry
            .read()
            .map_err(|_| VaultError::ReadonlyStateIncomplete { detail })?;
        if entry.table.is_empty() {
            return Err(VaultError::ReadonlyStateIncomplete { detail });
        }
        if entry.hmac.is_empty() && hmac_level == MountEntryHMACLevel::Compat && hmac_key.is_some()
        {
            return Err(VaultError::ReadonlyStateIncomplete { detail });
        }
    }

    Ok(())
}

/// Walk the stored leases without restoring or rewriting any of them.
///
/// Nothing registers them into the in-memory queue: the queue exists to feed
/// the checker thread, and there is no checker thread here. What this is for is
/// the older-format case, which the library's restore would migrate by writing
/// the converted entry back.
async fn readonly_scan_leases(expiration: &Arc<ExpirationManager>) -> VaultResult<()> {
    for lease_id in expiration.id_view.get_keys().await.map_err(readonly_open)? {
        let Some(raw) = expiration
            .id_view
            .get(&lease_id)
            .await
            .map_err(readonly_open)?
        else {
            continue;
        };
        if serde_json::from_slice::<StoredLease>(raw.value.as_slice()).is_err() {
            return Err(VaultError::ReadonlyStateIncomplete {
                detail: "lease entry format",
            });
        }
    }
    Ok(())
}

#[derive(Clone)]
pub struct VaultCore {
    rvault: Arc<RustyVault>,
    vault_storage: VaultStorage,
    key: Arc<CoreKey>,
    runtime_tokens: Arc<RuntimeTokens>,
    audit: VaultAuditConfig,
    /// Opened through [`VaultCore::open_readonly`] (UN-31).
    ///
    /// Writes are refused here with a name the caller can act on, before they
    /// reach the write-denying backend underneath — that layer stays as the
    /// backstop for paths nobody thought to guard, not as the first line.
    readonly: Option<Arc<ReadonlyBackend>>,
}

#[derive(Clone, Copy)]
struct SecretName<'a>(&'a str);

impl<'a> SecretName<'a> {
    fn parse(name: &'a str) -> VaultResult<Self> {
        if name.is_empty()
            || name.starts_with('/')
            || name == SECRET_MOUNT
            || name.starts_with("secret/")
            || name
                .split('/')
                .any(|segment| segment.is_empty() || segment == "." || segment == "..")
        {
            return Err(VaultError::InvalidSecretName);
        }

        Ok(Self(name))
    }

    fn secret_path(self) -> String {
        format!("{SECRET_MOUNT}/{}", self.0)
    }

    fn as_str(self) -> &'a str {
        self.0
    }
}

#[derive(Clone, Copy)]
enum SecretAuditOperation {
    Read,
    Write,
    Delete,
}

impl SecretAuditOperation {
    fn as_str(self) -> &'static str {
        match self {
            Self::Read => "read",
            Self::Write => "write",
            Self::Delete => "delete",
        }
    }
}

/// This is a tool trait that provides methods to interact with the vault core.
/// Commonly you don't need to implement this trait, but use `VaultCore` directly.
/// It provides methods to read, write, and delete secrets in the vault.
#[async_trait]
pub trait VaultCoreInterface {
    async fn write_secret(
        &self,
        name: &str,
        data: Option<Map<String, Value>>,
    ) -> Result<(), MegaError>;
    async fn read_secret(&self, name: &str) -> Result<Option<Map<String, Value>>, MegaError>;
    async fn delete_secret(&self, name: &str) -> Result<(), MegaError>;
}

const BOOTSTRAP_LOCK: (i32, i32) = (1297043025, 1229867351);
const LOCK_IO: Duration = Duration::from_secs(2);

fn storage_error(error: MegaError) -> VaultError {
    VaultError::DatabaseStorage(error.to_string())
}

async fn bootstrap_lock(storage: &VaultStorage) -> VaultResult<PgConnection> {
    let pool = storage.get_connection().get_postgres_connection_pool();
    let budget = pool.options().get_acquire_timeout();
    let mut session = timeout(budget, PgConnection::connect_with(&pool.connect_options()))
        .await
        .map_err(|_| VaultError::DatabaseStorage("vault lock connection timed out".into()))?
        .map_err(|_| VaultError::DatabaseStorage("vault lock connection failed".into()))?;
    let acquire = async {
        sqlx::query(
            "SELECT pg_catalog.set_config('lock_timeout', $1, false),
                    pg_catalog.set_config('client_connection_check_interval','100ms',false)",
        )
        .bind(format!("{}ms", budget.as_millis()))
        .execute(&mut session)
        .await?;
        sqlx::query("SELECT pg_catalog.pg_advisory_lock($1, $2)")
            .bind(BOOTSTRAP_LOCK.0)
            .bind(BOOTSTRAP_LOCK.1)
            .execute(&mut session)
            .await
    };
    match timeout(budget + LOCK_IO, acquire).await {
        Ok(Ok(_)) => Ok(session),
        Ok(Err(e)) if e.as_database_error().and_then(|d| d.code()).as_deref() != Some("55P03") => {
            Err(VaultError::DatabaseStorage(
                "vault lock acquisition failed".into(),
            ))
        }
        _ => Err(VaultError::DatabaseStorage(
            "vault lock wait timed out".into(),
        )),
    }
}

async fn with_bootstrap_lock<T>(
    storage: &VaultStorage,
    shutdown: &CancellationToken,
    work: impl Future<Output = VaultResult<T>>,
) -> VaultResult<T> {
    let cancelled = || VaultError::DatabaseStorage("vault startup cancelled".into());
    let lost = || VaultError::DatabaseStorage("vault bootstrap lock lost".into());
    let mut session = tokio::select! {
        biased;
        _ = shutdown.cancelled() => return Err(cancelled()),
        session = bootstrap_lock(storage) => session?,
    };
    let result = {
        tokio::pin!(work);
        loop {
            tokio::select! {
                biased;
                _ = shutdown.cancelled() => break Err(cancelled()),
                _ = tokio::time::sleep(Duration::from_millis(100)) => {
                    if !matches!(timeout(LOCK_IO, session.ping()).await, Ok(Ok(()))) {
                        return Err(lost());
                    }
                }
                result = &mut work => break result,
            }
        }
    };
    let released = timeout(
        LOCK_IO,
        sqlx::query_scalar::<_, bool>("SELECT pg_catalog.pg_advisory_unlock($1, $2)")
            .bind(BOOTSTRAP_LOCK.0)
            .bind(BOOTSTRAP_LOCK.1)
            .fetch_one(&mut session),
    )
    .await;
    if !matches!(timeout(LOCK_IO, session.close()).await, Ok(Ok(()))) {
        tracing::warn!("vault lock connection close failed");
    }
    if !matches!(released, Ok(Ok(true))) && result.is_ok() {
        return Err(lost());
    }
    result
}

impl VaultCore {
    pub fn default_key_path() -> PathBuf {
        mega_base().join("vault").join(CORE_KEY_FILE)
    }

    pub fn resolve_key_path(vault: Option<&VaultConfig>) -> PathBuf {
        vault
            .and_then(|v| v.core_key_path.clone())
            .unwrap_or_else(Self::default_key_path)
    }

    pub async fn new(ctx: Storage) -> VaultResult<Self> {
        Self::config(ctx.vault_storage(), Self::default_key_path()).await
    }

    pub async fn from_database_config(
        db_config: &DbConfig,
        key_path: PathBuf,
    ) -> VaultResult<Self> {
        let connection = database_connection(db_config)
            .await
            .map_err(|e| VaultError::DatabaseStorage(e.to_string()))?;
        Self::from_database_connection(Arc::new(connection), key_path).await
    }

    pub async fn from_database_connection(
        connection: Arc<DatabaseConnection>,
        key_path: PathBuf,
    ) -> VaultResult<Self> {
        let base = BaseStorage::new(connection);
        Self::config(VaultStorage { base }, key_path).await
    }

    /// Reset an initialized vault: delete all vault storage rows, move the
    /// existing `core_key.json` to a timestamped backup, and re-initialize from
    /// scratch. This is the explicit operator-initiated reset companion to the
    /// fail-closed behaviour in `config`; it must only be used when data loss is
    /// acceptable (vault.md stage A.6).
    pub async fn reset(
        db_config: &DbConfig,
        key_path: PathBuf,
    ) -> VaultResult<(Self, Option<PathBuf>)> {
        Self::reset_with_probe(db_config, key_path, mount_readonly).await
    }

    async fn reset_with_probe(
        db_config: &DbConfig,
        key_path: PathBuf,
        probe: MountProbe,
    ) -> VaultResult<(Self, Option<PathBuf>)> {
        let connection = database_connection(db_config)
            .await
            .map_err(|e| VaultError::DatabaseStorage(e.to_string()))?;
        let connection = Arc::new(connection);

        // Wipe the vault storage table and create-once fences in one SQL
        // transaction so that the next `config` call sees an uninitialized
        // backend and re-bootstrapped create-once keys can be claimed again.
        let vault_storage = VaultStorage {
            base: BaseStorage::new(connection.clone()),
        };
        with_bootstrap_lock(&vault_storage, &CancellationToken::new(), async {
            let has_key = key_present(&key_path)?;
            if has_key
                && !fs::symlink_metadata(&key_path)
                    .map_err(|e| key_io(&key_path, e))?
                    .is_file()
            {
                return Err(VaultError::Reset(
                    "expected a regular vault key file".into(),
                ));
            }
            if key_present(&sibling(&key_path, ".owner"))?
                || matches!(
                    vault_storage
                        .bootstrap_state()
                        .await
                        .map_err(storage_error)?,
                    BootstrapState::InProgress(_)
                )
            {
                return Err(VaultError::Reset(
                    "resolve the outstanding vault bootstrap owner before reset".into(),
                ));
            }
            if has_key && KeyFile::open(&key_path, probe)?.readonly {
                return Err(readonly_update());
            }
            #[cfg(unix)]
            if !has_key {
                // With no key to inspect, check the nearest existing directory before deleting data.
                let base = key_path.parent().unwrap_or(Path::new("."));
                for parent in base.ancestors() {
                    let dir = if parent.as_os_str().is_empty() {
                        Path::new(".")
                    } else {
                        parent
                    };
                    match fs::File::open(dir) {
                        Ok(file) => {
                            if probe(&file).map_err(|e| key_io(dir, e))? {
                                return Err(readonly_update());
                            }
                            break;
                        }
                        Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
                        Err(e) => return Err(key_io(dir, e)),
                    }
                }
            }
            vault_storage
                .reset_all_with_claims()
                .await
                .map_err(|e| VaultError::Reset(e.to_string()))?;

            // Backup the old core key material rather than destroying it outright,
            // picking a non-colliding backup path so repeated resets never overwrite
            // an existing backup.
            let backup_path = if has_key {
                let backup_path = unique_core_key_backup_path(&key_path);
                fs::rename(&key_path, &backup_path).map_err(|source| VaultError::CoreKeyWrite {
                    path: backup_path.clone(),
                    source,
                })?;
                Some(backup_path)
            } else {
                None
            };

            let vault =
                Self::config_locked(vault_storage.clone(), key_path, mount_readonly).await?;
            Ok((vault, backup_path))
        })
        .await
    }

    pub async fn config(vault_storage: VaultStorage, key_path: PathBuf) -> VaultResult<Self> {
        Self::config_with_shutdown(vault_storage, key_path, &CancellationToken::new()).await
    }

    pub(crate) async fn config_with_shutdown(
        vault_storage: VaultStorage,
        key_path: PathBuf,
        shutdown: &CancellationToken,
    ) -> VaultResult<Self> {
        with_bootstrap_lock(
            &vault_storage,
            shutdown,
            Self::config_locked(vault_storage.clone(), key_path, mount_readonly),
        )
        .await
    }

    /// Exercise the projected Secret path without requiring mount privileges.
    #[cfg(unix)]
    #[doc(hidden)]
    pub async fn verify_secret_mount_for_it(
        connection: DatabaseConnection,
        key_path: PathBuf,
    ) -> VaultResult<()> {
        let storage = VaultStorage {
            base: BaseStorage::new(Arc::new(connection)),
        };
        with_bootstrap_lock(&storage, &CancellationToken::new(), async {
            if !key_present(&key_path)? {
                return Err(VaultError::CoreKeyMissing { path: key_path });
            }
            Self::config_locked(storage.clone(), key_path, |_| Ok(true))
                .await
                .map(drop)
        })
        .await
    }

    async fn config_locked(
        vault_storage: VaultStorage,
        key_path: PathBuf,
        probe: MountProbe,
    ) -> VaultResult<Self> {
        let state = vault_storage
            .bootstrap_state()
            .await
            .map_err(storage_error)?;
        let key_file_exists = key_present(&key_path)?;
        let owner_path = sibling(&key_path, ".owner");
        let mut bootstrap_owner = match state {
            BootstrapState::InProgress(owner) => {
                verify_owner(&owner_path, owner)?;
                Some(owner)
            }
            BootstrapState::Existing if !key_file_exists => {
                return Err(VaultError::CoreKeyMissing { path: key_path });
            }
            _ => None,
        };
        let key_file = if key_file_exists {
            Some(KeyFile::open(&key_path, probe)?)
        } else {
            None
        };
        let mut readonly = key_file.as_ref().is_some_and(|key| key.readonly);
        if readonly && bootstrap_owner.is_some() {
            return Err(readonly_update());
        }
        if !readonly && let Some(dir) = key_path.parent().filter(|p| !p.as_os_str().is_empty()) {
            prepare_key_dir(dir)?;
        }
        if let Some(owner) = bootstrap_owner {
            if key_file_exists {
                if !fs::symlink_metadata(&key_path)
                    .map_err(|e| key_io(&key_path, e))?
                    .is_file()
                {
                    return Err(VaultError::InitializationState(
                        "invalid pending vault key".into(),
                    ));
                }
                // A crash may have interrupted the directory sync after rename.
                sync_parent(&key_path)?;
            } else {
                clear_bootstrap_temps(&key_path)?;
                verify_owner(&owner_path, owner)?;
                if key_present(&key_path)? {
                    return Err(VaultError::InitializationState(
                        "vault key appeared during recovery".into(),
                    ));
                }
                tracing::warn!("retrying interrupted vault bootstrap before key publication");
                vault_storage
                    .reset_all_with_claims_if(Some(owner))
                    .await
                    .map_err(storage_error)?;
            }
        }

        let backend: Arc<dyn Backend> = Arc::new(JupiterBackend::new(vault_storage.clone()));
        let seal_config = libvault::core::SealConfig {
            secret_shares: 10,
            secret_threshold: 5,
        };

        let rvault = RustyVault::new(backend.clone(), None)
            .map_err(|e| VaultError::RustyVaultCreate(e.to_string()))?;
        let storage_initialized = rvault
            .inited()
            .await
            .map_err(|e| VaultError::InitializationState(e.to_string()))?;

        let mut core_key = if let Some(mut file) = key_file {
            if !storage_initialized {
                return Err(VaultError::CoreKeyExistsWithoutInitializedStorage { path: key_path });
            }
            let key = file.read_core_key(&key_path)?;
            readonly = file.readonly;
            let needs_update = key.root_token.is_some() || !key.runtime_tokens.is_complete();
            if readonly && (bootstrap_owner.is_some() || needs_update) {
                return Err(readonly_update());
            }
            if bootstrap_owner.is_some() && needs_update {
                return Err(VaultError::InitializationState(
                    "incomplete pending vault key".into(),
                ));
            }
            key
        } else if storage_initialized {
            return Err(VaultError::CoreKeyMissing { path: key_path });
        } else {
            let owner = prepare_owner(&owner_path)?;
            if let Some(expected) = bootstrap_owner
                && owner != expected
            {
                return Err(VaultError::InitializationState(
                    "vault owner changed".into(),
                ));
            }
            vault_storage
                .begin_bootstrap(owner)
                .await
                .map_err(storage_error)?;
            bootstrap_owner = Some(owner);
            let result = rvault
                .init(&seal_config)
                .await
                .map_err(|e| VaultError::Initialize(e.to_string()))?;

            CoreKey {
                secret_shares: Vec::from(&result.secret_shares[..]),
                root_token: Some(result.root_token.clone()),
                runtime_tokens: RuntimeTokens::default(),
            }
        };

        let expected_shares = seal_config.secret_threshold as usize;
        if core_key.secret_shares.len() < expected_shares {
            return Err(VaultError::CoreKeyTooFewShares {
                expected: expected_shares,
                actual: core_key.secret_shares.len(),
            });
        }

        let mut unsealed = false;
        for i in 0..seal_config.secret_threshold {
            let key = &core_key.secret_shares[i as usize];
            unsealed = rvault
                .unseal(&[key.as_slice()])
                .await
                .map_err(|e| VaultError::Unseal(e.to_string()))?;
            if unsealed {
                break;
            }
        }
        if !unsealed {
            return Err(VaultError::Unseal(
                "not enough valid key shares to unseal vault".to_string(),
            ));
        }

        let root_token_to_revoke = ensure_runtime_credentials(&rvault, &mut core_key).await?;
        if let Some(owner) = bootstrap_owner {
            if let Some(root_token) = root_token_to_revoke {
                revoke_root_token(&rvault, &root_token).await?;
            }
            core_key.root_token = None;
            verify_owner(&owner_path, owner)?;
            if !key_file_exists {
                write_core_key(&key_path, &core_key)?;
            }
            vault_storage
                .finish_bootstrap(owner, Some(BOOTSTRAP_COMMITTED))
                .await
                .map_err(storage_error)?;
            remove_owner(&owner_path, owner)?;
            tracing::info!(path = %key_path.display(), "vault bootstrap committed");
        } else {
            if let Some(root_token) = root_token_to_revoke {
                core_key.root_token = None;
                replace_core_key(&key_path, &core_key)?;
                revoke_root_token(&rvault, &root_token).await?;
            }
            // The database may have committed just before the owner exited.
            if !readonly && key_present(&owner_path)? {
                let owner = owner_id(&owner_path)?;
                let committed = sqlx::query_scalar::<_, bool>(
                    "SELECT EXISTS (SELECT FROM vault_create_once WHERE logical_name = $1)",
                )
                .bind(BOOTSTRAP_COMMITTED)
                .fetch_one(
                    vault_storage
                        .get_connection()
                        .get_postgres_connection_pool(),
                )
                .await
                .map_err(|_| VaultError::DatabaseStorage("vault commit check failed".into()))?;
                if committed {
                    remove_owner(&owner_path, owner)?;
                }
            }
        }

        let runtime_tokens = Arc::new(core_key.runtime_tokens.clone());
        let rvault = rvault.into();
        let key = Arc::new(core_key);

        Ok(Self {
            rvault,
            vault_storage,
            key,
            runtime_tokens,
            audit: VaultAuditConfig::default(),
            readonly: None,
        })
    }

    /// Open an already-initialized vault without changing anything (UN-31).
    ///
    /// [`Self::config`] is the production entry point and is not usable for
    /// audit reads: it initializes an uninitialized vault, writes the core key
    /// file, mints missing runtime credentials, and revokes the root token —
    /// all before the first secret is read. This entry point does none of that.
    /// Everything it needs must already exist:
    ///
    /// * the key file and the initialized storage must agree, exactly as
    ///   `config` requires, but a mismatch here can only be reported, never
    ///   repaired;
    /// * the runtime tokens in the key file must be complete, because minting
    ///   the missing ones is a write;
    /// * the vault's own stored state (mount tables, token salt) must be
    ///   present and current, which the readonly core enforces on unseal.
    ///
    /// The vault is opened over a [`ReadonlyBackend`], so even a path that gets
    /// this wrong later fails hard rather than persisting.
    pub async fn open_readonly(
        vault_storage: VaultStorage,
        key_path: PathBuf,
    ) -> VaultResult<Self> {
        Self::open_readonly_with_probe(vault_storage, key_path, mount_readonly).await
    }

    async fn open_readonly_with_probe(
        vault_storage: VaultStorage,
        key_path: PathBuf,
        probe: MountProbe,
    ) -> VaultResult<Self> {
        let backend = Arc::new(ReadonlyBackend::new(Arc::new(JupiterBackend::new(
            vault_storage.clone(),
        ))));
        let seal_config = libvault::core::SealConfig {
            secret_shares: 10,
            secret_threshold: 5,
        };

        let rvault = readonly_vault(backend.clone(), None)?;
        let storage_initialized = rvault
            .inited()
            .await
            .map_err(|e| VaultError::InitializationState(e.to_string()))?;

        if !storage_initialized {
            return Err(VaultError::ReadonlyNotInitialized);
        }
        if !key_path.exists() {
            return Err(VaultError::CoreKeyMissing { path: key_path });
        }

        let core_key = KeyFile::open(&key_path, probe)?.read_core_key(&key_path)?;
        let expected_shares = seal_config.secret_threshold as usize;
        if core_key.secret_shares.len() < expected_shares {
            return Err(VaultError::CoreKeyTooFewShares {
                expected: expected_shares,
                actual: core_key.secret_shares.len(),
            });
        }
        if !core_key.runtime_tokens.is_complete() {
            return Err(VaultError::ReadonlyRuntimeTokensIncomplete);
        }

        let shares: Vec<&[u8]> = core_key
            .secret_shares
            .iter()
            .map(|share| share.as_slice())
            .collect();
        readonly_unseal(&rvault, &shares).await?;

        let runtime_tokens = Arc::new(core_key.runtime_tokens.clone());

        Ok(Self {
            rvault: rvault.into(),
            vault_storage,
            key: Arc::new(core_key),
            runtime_tokens,
            audit: VaultAuditConfig::default(),
            readonly: Some(backend),
        })
    }

    /// Acquire a SQL create-once fence for `logical_name` (`plan-20260920` /
    /// `OX-31`). Distinguishes `Applied` (winner), `Conflict` (already claimed),
    /// and propagated SQL / readonly errors. Does not change generic
    /// `write_secret` or `VaultStorage::save` semantics.
    pub async fn claim_create_once(
        &self,
        logical_name: &str,
    ) -> Result<CreateOnceFence, MegaError> {
        self.reject_if_readonly()?;
        self.vault_storage.claim_create_once(logical_name).await
    }

    #[cfg(test)]
    pub(crate) fn vault_storage(&self) -> &VaultStorage {
        &self.vault_storage
    }

    /// Whether this handle was opened readonly.
    pub fn is_readonly(&self) -> bool {
        self.readonly.is_some()
    }

    /// How many writes the readonly backstop has refused, or `None` for a
    /// normal handle. A non-zero count means something above tried to write.
    pub fn denied_writes(&self) -> Option<usize> {
        self.readonly.as_ref().map(|b| b.denied_writes())
    }

    fn reject_if_readonly(&self) -> Result<(), VaultError> {
        if self.readonly.is_some() {
            return Err(VaultError::ReadonlyWriteDenied);
        }
        Ok(())
    }

    /// Override the secret-access audit settings (default: enabled, fail-open to
    /// the `vault_audit` tracing target). The composition root passes
    /// `config.vault.audit` here so audit is operator-configurable (vault.md
    /// stage H).
    pub fn with_audit_config(mut self, audit: VaultAuditConfig) -> Self {
        self.audit = audit;
        self
    }

    fn token(&self) -> &str {
        &self.runtime_tokens.generic
    }

    pub(in crate::contract::vault) async fn read_api(
        &self,
        path: impl AsRef<str> + Send,
    ) -> VaultResult<Option<Response>> {
        let path = path.as_ref();
        if let Some(response) = pki_role_read_response(path) {
            return Ok(Some(response));
        }
        self.rvault
            .read(self.runtime_tokens.token_for_api_path(path).into(), path)
            .await
            .map_err(|e| VaultError::ReadApi(e.to_string()))
    }

    pub(in crate::contract::vault) async fn write_api(
        &self,
        path: impl AsRef<str> + Send,
        data: Option<Map<String, Value>>,
    ) -> VaultResult<Option<Response>> {
        self.reject_if_readonly()?;
        let path = path.as_ref();
        if is_pki_mount_path(path) {
            return Ok(None);
        }
        if is_pki_root_generate_path(path) {
            return self.read_api("pki/ca/tls/pem").await;
        }
        if is_pki_role_path(path) {
            return Ok(None);
        }
        self.rvault
            .write(
                self.runtime_tokens.token_for_api_path(path).into(),
                path,
                data,
            )
            .await
            .map_err(|e| VaultError::WriteApi(e.to_string()))
    }

    pub(in crate::contract::vault) async fn delete_api(
        &self,
        path: impl AsRef<str> + Send,
    ) -> VaultResult<Option<Response>> {
        self.reject_if_readonly()?;
        let path = path.as_ref();
        self.rvault
            .delete(
                self.runtime_tokens.token_for_api_path(path).into(),
                path,
                None,
            )
            .await
            .map_err(|e| VaultError::DeleteApi(e.to_string()))
    }

    /// Regenerates and persists a fresh Shamir share set for the current KEK.
    ///
    /// The rekey primitive re-splits the same KEK; it does not rotate the KEK
    /// and cannot make every previously exported share set invalid.
    pub async fn rekey_unseal_shares(&self, key_path: impl AsRef<Path>) -> VaultResult<()> {
        let new_shares = self
            .rvault
            .generate_unseal_keys()
            .await
            .map_err(|e| VaultError::Rekey(e.to_string()))?;
        let updated_key = CoreKey {
            secret_shares: Vec::from(&new_shares[..]),
            root_token: None,
            runtime_tokens: self.runtime_tokens.as_ref().clone(),
        };
        replace_core_key(key_path.as_ref(), &updated_key)
    }

    /// Backup `key_path` to `destination`.
    ///
    /// If `destination` is a directory, a file named `core_key.json.<timestamp>`
    /// is created inside it. The copied key is given `0600` permissions on Unix
    /// and a sibling `.meta.json` file records the source path and backup time.
    pub fn backup_key(
        key_path: impl AsRef<Path>,
        destination: impl AsRef<Path>,
    ) -> VaultResult<PathBuf> {
        let key_path = key_path.as_ref();
        let destination = destination.as_ref();

        if !key_path.exists() {
            return Err(VaultError::CoreKeyMissing {
                path: key_path.to_path_buf(),
            });
        }

        let output_path = if destination.is_dir() {
            destination.join(format!(
                "core_key.json.{}",
                chrono::Utc::now().format("%Y%m%d%H%M%S")
            ))
        } else {
            destination.to_path_buf()
        };

        if let Some(parent) = output_path.parent() {
            fs::create_dir_all(parent).map_err(|source| VaultError::CoreKeyWrite {
                path: output_path.clone(),
                source,
            })?;
        }

        fs::copy(key_path, &output_path).map_err(|source| VaultError::CoreKeyWrite {
            path: output_path.clone(),
            source,
        })?;

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;

            fs::set_permissions(&output_path, fs::Permissions::from_mode(0o600)).map_err(
                |source| VaultError::CoreKeyWrite {
                    path: output_path.clone(),
                    source,
                },
            )?;
        }

        let meta_filename = format!(
            "{}.meta.json",
            output_path
                .file_name()
                .map(|n| n.to_string_lossy())
                .unwrap_or_default()
        );
        let meta_path = output_path.with_file_name(meta_filename);
        let meta = serde_json::json!({
            "version": 1,
            "source_key_path": key_path.to_string_lossy(),
            "backed_up_at": chrono::Utc::now().to_rfc3339(),
            "key_file": output_path.file_name().map(|n| n.to_string_lossy()),
        });
        let meta_file =
            fs::File::create(&meta_path).map_err(|source| VaultError::CoreKeyWrite {
                path: meta_path.clone(),
                source,
            })?;
        serde_json::to_writer_pretty(meta_file, &meta).map_err(|source| {
            VaultError::CoreKeySerialize {
                path: meta_path.clone(),
                source,
            }
        })?;

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;

            fs::set_permissions(&meta_path, fs::Permissions::from_mode(0o600)).map_err(
                |source| VaultError::CoreKeyWrite {
                    path: meta_path.clone(),
                    source,
                },
            )?;
        }

        Ok(output_path)
    }

    /// Restore a backed-up key file to `key_path` and verify it unlocks the vault.
    ///
    /// The restore is performed atomically: `source` is copied to a temporary file
    /// next to `key_path`, verified with `VaultCore::from_database_config`, and
    /// then renamed into place. This avoids leaving a non-functional `core_key.json`
    /// if the backup is corrupt or does not match the current database.
    pub async fn restore_key(
        source: impl AsRef<Path>,
        key_path: impl AsRef<Path>,
        db_config: &DbConfig,
    ) -> VaultResult<PathBuf> {
        let source = source.as_ref();
        let key_path = key_path.as_ref();

        if !source.exists() {
            return Err(VaultError::CoreKeyRead {
                path: source.to_path_buf(),
                source: std::io::Error::new(
                    std::io::ErrorKind::NotFound,
                    "backup source does not exist",
                ),
            });
        }

        let tmp_path = key_path.with_extension("restore-tmp");
        if let Some(parent) = tmp_path.parent() {
            fs::create_dir_all(parent).map_err(|source| VaultError::CoreKeyWrite {
                path: tmp_path.clone(),
                source,
            })?;
        }

        fs::copy(source, &tmp_path).map_err(|source| VaultError::CoreKeyWrite {
            path: tmp_path.clone(),
            source,
        })?;

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;

            fs::set_permissions(&tmp_path, fs::Permissions::from_mode(0o600)).map_err(
                |source| VaultError::CoreKeyWrite {
                    path: tmp_path.clone(),
                    source,
                },
            )?;
        }

        // Verify the restored key actually unlocks the vault before activating it.
        let verify_result = VaultCore::from_database_config(db_config, tmp_path.clone()).await;
        if let Err(e) = verify_result {
            let _ = fs::remove_file(&tmp_path);
            return Err(e);
        }

        // Install the verified temp key without deleting the existing key first.
        // On Unix, rename atomically replaces the destination. Elsewhere, move the
        // existing key to a rollback backup first, then install the temp key, and
        // only delete the rollback after the replace succeeds. If the replace fails,
        // the rollback is restored so a failed restore does not cause key loss.
        #[cfg(unix)]
        {
            fs::rename(&tmp_path, key_path).map_err(|source| VaultError::CoreKeyWrite {
                path: key_path.to_path_buf(),
                source,
            })?;
        }
        #[cfg(not(unix))]
        {
            use std::sync::atomic::{AtomicU64, Ordering};

            /// Per-process monotonic counter for restore rollback file names.
            static ROLLBACK_COUNTER: AtomicU64 = AtomicU64::new(0);

            // Allocate a rollback path that does not already exist. This loop
            // guards against stale rollback files left by earlier processes that
            // happened to reuse the same PID, making the restore truly
            // collision-proof on non-Unix platforms.
            let rollback_path = loop {
                let suffix = format!(
                    "json.restore-bak.{}.{}",
                    std::process::id(),
                    ROLLBACK_COUNTER.fetch_add(1, Ordering::SeqCst)
                );
                let candidate = key_path.with_extension(suffix);
                if !candidate.exists() {
                    break candidate;
                }
            };
            let rollback_created = if key_path.exists() {
                fs::rename(key_path, &rollback_path).map_err(|source| {
                    VaultError::CoreKeyWrite {
                        path: key_path.to_path_buf(),
                        source,
                    }
                })?;
                true
            } else {
                false
            };
            match fs::rename(&tmp_path, key_path) {
                Ok(()) => {
                    if rollback_created {
                        let _ = fs::remove_file(&rollback_path);
                    }
                }
                Err(source) => {
                    if rollback_created {
                        let _ = fs::rename(&rollback_path, key_path);
                    }
                    return Err(VaultError::CoreKeyWrite {
                        path: key_path.to_path_buf(),
                        source,
                    });
                }
            }
        }

        Ok(key_path.to_path_buf())
    }

    /// Emit one audit record per secret access (vault.md stage H).
    ///
    /// Records `operation` (write/read/list/delete), the `secret_name` (the
    /// logical path, never the secret value), the `outcome` (success/miss/failure)
    /// and the `caller` to the configured audit sink.
    ///
    /// **Configurable, default on.** Auditing is gated by
    /// [`VaultAuditConfig::enabled`] (default `true`). The sink
    /// ([`VaultAuditConfig::sink`]) is `"tracing"` by default (the infallible
    /// `vault_audit` tracing target) or `"file"` — a durable append-only JSONL
    /// log at `file_path`, fsync'd per record, for non-repudiation independent of
    /// the process log pipeline (vault.md stage H).
    ///
    /// **Failure policy.** The `tracing` sink is infallible. For a fallible sink
    /// (`file`), [`VaultAuditConfig::fail_closed`] selects the behaviour on a
    /// write error: fail-open (default) logs a warning and lets the secret
    /// operation proceed (availability over non-repudiation); fail-closed returns
    /// an error so the caller fails the operation. The secret value is omitted by
    /// construction (only name/operation/outcome/caller are recorded), so neither
    /// sink ever carries plaintext, root token or shares.
    fn audit_secret_access(
        &self,
        operation: SecretAuditOperation,
        name: SecretName<'_>,
        outcome: &'static str,
    ) -> Result<(), MegaError> {
        if !self.audit.enabled {
            return Ok(());
        }
        let caller = current_audit_caller();
        match self.audit.sink.as_str() {
            "file" => {
                let Some(path) = self.audit.file_path.as_ref() else {
                    // Validation rejects this config, but guard defensively.
                    if self.audit.fail_closed {
                        return Err(MegaError::Other(
                            "vault audit sink is \"file\" but no file_path is configured (fail-closed)"
                                .to_string(),
                        ));
                    }
                    tracing::warn!(
                        target: "vault_audit",
                        "vault audit sink is \"file\" but no file_path is configured; skipping record (fail-open)"
                    );
                    return Ok(());
                };
                let record = serde_json::json!({
                    "ts": chrono::Utc::now().to_rfc3339(),
                    "operation": operation.as_str(),
                    "secret_name": name.as_str(),
                    "outcome": outcome,
                    "caller": caller,
                });
                if let Err(error) = append_audit_record(path, &record) {
                    if self.audit.fail_closed {
                        return Err(MegaError::Other(format!(
                            "vault audit record write failed (fail-closed): {error}"
                        )));
                    }
                    tracing::warn!(
                        target: "vault_audit",
                        error = %error,
                        "vault audit file write failed; continuing (fail-open)"
                    );
                }
                Ok(())
            }
            _ => {
                tracing::info!(
                    target: "vault_audit",
                    operation = operation.as_str(),
                    secret_name = name.as_str(),
                    outcome,
                    caller = %caller,
                    "vault secret access"
                );
                Ok(())
            }
        }
    }
}

/// Append one JSON audit record as a line to `path`, creating it if needed and
/// fsync'ing the file for durability. `O_APPEND` (via `append(true)`) gives an
/// atomic seek+write for these small records on Linux regular files, so
/// concurrent secret operations do not need an explicit lock to avoid
/// interleaving. Note: `sync_all` fsyncs the file but not the parent directory,
/// so a crash immediately after the very first creation could lose the new file
/// entry — an accepted tradeoff for an append-only audit log.
fn append_audit_record(path: &Path, record: &serde_json::Value) -> std::io::Result<()> {
    use std::io::Write;

    let mut line = serde_json::to_string(record)
        .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
    line.push('\n');
    let mut file = fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)?;
    file.write_all(line.as_bytes())?;
    file.sync_all()?;
    Ok(())
}

fn unique_core_key_backup_path(key_path: &Path) -> PathBuf {
    let ts = chrono::Utc::now().format("%Y%m%d%H%M%S");
    let first = key_path.with_extension(format!("json.bak.{ts}"));
    if !first.exists() {
        return first;
    }
    let mut seq = 1u64;
    loop {
        let candidate = key_path.with_extension(format!("json.bak.{ts}.{seq}"));
        if !candidate.exists() {
            return candidate;
        }
        seq += 1;
    }
}

#[async_trait]
impl VaultCoreInterface for VaultCore {
    async fn write_secret(
        &self,
        name: &str,
        data: Option<Map<String, Value>>,
    ) -> Result<(), MegaError> {
        self.reject_if_readonly()?;
        let name = SecretName::parse(name)?;
        let token = self.runtime_tokens.token_for_secret(name).to_string();
        let path = name.secret_path();
        let result = self
            .rvault
            .write(Some(token), path, data)
            .await
            .map_err(|e| VaultError::WriteApi(e.to_string()));
        let audit = self.audit_secret_access(
            SecretAuditOperation::Write,
            name,
            if result.is_ok() { "success" } else { "failure" },
        );
        // The operation's own error takes precedence; a fail-closed audit error
        // is only surfaced when the operation otherwise succeeded.
        result?;
        audit?;
        Ok(())
    }

    async fn read_secret(&self, name: &str) -> Result<Option<Map<String, Value>>, MegaError> {
        let name = SecretName::parse(name)?;
        let token = self.runtime_tokens.token_for_secret(name);
        let path = name.secret_path();
        let result = self
            .rvault
            .read(token.into(), &path)
            .await
            .map_err(|e| VaultError::ReadApi(e.to_string()));
        let audit = self.audit_secret_access(
            SecretAuditOperation::Read,
            name,
            match &result {
                Ok(Some(resp)) if resp.data.is_some() => "success",
                Ok(_) => "miss",
                Err(_) => "failure",
            },
        );
        let resp = result?;
        audit?;

        Ok(resp.and_then(|r| r.data))
    }

    async fn delete_secret(&self, name: &str) -> Result<(), MegaError> {
        self.reject_if_readonly()?;
        let name = SecretName::parse(name)?;
        let token = self.runtime_tokens.token_for_secret(name).to_string();
        let path = name.secret_path();
        let result = self
            .rvault
            .delete(Some(token), path, None)
            .await
            .map_err(|e| VaultError::DeleteApi(e.to_string()));
        let audit = self.audit_secret_access(
            SecretAuditOperation::Delete,
            name,
            if result.is_ok() { "success" } else { "failure" },
        );
        result?;
        audit?;
        Ok(())
    }
}

struct RuntimePolicy {
    name: &'static str,
    display_name: &'static str,
    hcl: &'static str,
}

const RUNTIME_TOKEN_TTL: &str = "87600h";

const SSH_POLICY: RuntimePolicy = RuntimePolicy {
    name: "mega2-ssh",
    display_name: "mega2-ssh",
    hcl: r#"
path "secret/ssh_server_key" {
    capabilities = ["create", "read", "update", "delete"]
}
"#,
};

const PGP_POLICY: RuntimePolicy = RuntimePolicy {
    name: "mega2-pgp",
    display_name: "mega2-pgp",
    hcl: r#"
path "secret/pgp-signed-secret" {
    capabilities = ["create", "read", "update", "delete"]
}
"#,
};

const NOSTR_POLICY: RuntimePolicy = RuntimePolicy {
    name: "mega2-nostr",
    display_name: "mega2-nostr",
    hcl: r#"
path "secret/nostr_identity_key" {
    capabilities = ["create", "read", "update", "delete"]
}
"#,
};

const PKI_POLICY: RuntimePolicy = RuntimePolicy {
    name: "mega2-pki",
    display_name: "mega2-pki",
    hcl: r#"
path "sys/mounts/pki" {
    capabilities = ["create", "read", "update", "delete", "sudo"]
}

path "sys/mounts/pki/" {
    capabilities = ["create", "read", "update", "delete", "sudo"]
}

path "pki/*" {
    capabilities = ["create", "read", "update", "delete", "list"]
}
"#,
};

const CONFIG_POLICY: RuntimePolicy = RuntimePolicy {
    name: "mega2-config",
    display_name: "mega2-config",
    hcl: r#"
path "secret/config/*" {
    capabilities = ["create", "read", "update", "delete", "list"]
}
"#,
};

const GENERIC_POLICY: RuntimePolicy = RuntimePolicy {
    name: "mega2-generic",
    display_name: "mega2-generic",
    hcl: r#"
path "secret/config/*" {
    capabilities = ["deny"]
}

path "secret/*" {
    capabilities = ["create", "read", "update", "delete", "list"]
}
"#,
};

async fn ensure_runtime_credentials(
    rvault: &RustyVault,
    core_key: &mut CoreKey,
) -> VaultResult<Option<String>> {
    if core_key.runtime_tokens.is_complete() {
        return Ok(core_key.root_token.clone());
    }

    let root_token = core_key
        .root_token
        .clone()
        .ok_or(VaultError::RootTokenRequiredForRuntimeCredentials)?;

    for policy in runtime_policies() {
        write_runtime_policy(rvault, &root_token, policy).await?;
    }
    ensure_pki_bootstrap(rvault, &root_token).await?;

    if core_key.runtime_tokens.ssh.is_empty() {
        core_key.runtime_tokens.ssh =
            create_runtime_token(rvault, &root_token, &SSH_POLICY).await?;
    }
    if core_key.runtime_tokens.pgp.is_empty() {
        core_key.runtime_tokens.pgp =
            create_runtime_token(rvault, &root_token, &PGP_POLICY).await?;
    }
    if core_key.runtime_tokens.nostr.is_empty() {
        core_key.runtime_tokens.nostr =
            create_runtime_token(rvault, &root_token, &NOSTR_POLICY).await?;
    }
    if core_key.runtime_tokens.pki.is_empty() {
        core_key.runtime_tokens.pki =
            create_runtime_token(rvault, &root_token, &PKI_POLICY).await?;
    }
    if core_key.runtime_tokens.config.is_empty() {
        core_key.runtime_tokens.config =
            create_runtime_token(rvault, &root_token, &CONFIG_POLICY).await?;
    }
    if core_key.runtime_tokens.generic.is_empty() {
        core_key.runtime_tokens.generic =
            create_runtime_token(rvault, &root_token, &GENERIC_POLICY).await?;
    }

    Ok(Some(root_token))
}

fn runtime_policies() -> [&'static RuntimePolicy; 6] {
    [
        &SSH_POLICY,
        &PGP_POLICY,
        &NOSTR_POLICY,
        &PKI_POLICY,
        &CONFIG_POLICY,
        &GENERIC_POLICY,
    ]
}

async fn write_runtime_policy(
    rvault: &RustyVault,
    root_token: &str,
    policy: &RuntimePolicy,
) -> VaultResult<()> {
    let mut data = Map::new();
    data.insert("policy".to_string(), Value::String(policy.hcl.to_string()));
    rvault
        .write(
            Some(root_token.to_string()),
            format!("sys/policy/{}", policy.name),
            Some(data),
        )
        .await
        .map(|_| ())
        .map_err(|e| VaultError::RuntimePolicyWrite {
            policy: policy.name.to_string(),
            message: e.to_string(),
        })
}

async fn create_runtime_token(
    rvault: &RustyVault,
    root_token: &str,
    policy: &RuntimePolicy,
) -> VaultResult<String> {
    let data = serde_json::json!({
        "policies": [policy.name],
        "display_name": policy.display_name,
        "ttl": RUNTIME_TOKEN_TTL,
        "explicit_max_ttl": RUNTIME_TOKEN_TTL,
        "no_parent": true,
    })
    .as_object()
    .expect("runtime token request should be an object")
    .clone();
    let resp = rvault
        .write(root_token.into(), "auth/token/create", Some(data))
        .await
        .map_err(|e| VaultError::RuntimeTokenCreate {
            policy: policy.name.to_string(),
            message: e.to_string(),
        })?
        .ok_or_else(|| VaultError::RuntimeTokenMissing {
            policy: policy.name.to_string(),
        })?;
    let token = resp
        .auth
        .and_then(|auth| (!auth.client_token.is_empty()).then_some(auth.client_token))
        .ok_or_else(|| VaultError::RuntimeTokenMissing {
            policy: policy.name.to_string(),
        })?;

    Ok(token)
}

async fn ensure_pki_bootstrap(rvault: &RustyVault, root_token: &str) -> VaultResult<()> {
    ensure_pki_mount(rvault, root_token).await?;
    if rvault
        .read(root_token.into(), "pki/ca/tls/pem")
        .await
        .ok()
        .flatten()
        .and_then(|response| response.data)
        .is_none()
    {
        rvault
            .write(
                root_token.into(),
                "pki/root/tls/generate/internal",
                Some(default_pki_root_request()),
            )
            .await
            .map_err(|err| VaultError::PkiMount(err.to_string()))?;
    }

    for role in ["test", "test-role"] {
        rvault
            .write(
                Some(root_token.to_string()),
                format!("pki/roles/tls/{role}"),
                Some(default_pki_role_request()),
            )
            .await
            .map_err(|err| VaultError::PkiMount(err.to_string()))?;
    }

    Ok(())
}

async fn ensure_pki_mount(rvault: &RustyVault, root_token: &str) -> VaultResult<()> {
    let mut data = Map::new();
    data.insert("type".to_string(), Value::String("pki".to_string()));
    match rvault
        .write(root_token.into(), "sys/mounts/pki/", Some(data))
        .await
    {
        Ok(_) => Ok(()),
        Err(err) if mount_already_exists(&err.to_string()) => Ok(()),
        Err(err) => Err(VaultError::PkiMount(err.to_string())),
    }
}

fn is_pki_mount_path(path: &str) -> bool {
    path == "sys/mounts/pki" || path == "sys/mounts/pki/"
}

fn is_pki_root_generate_path(path: &str) -> bool {
    path.starts_with("pki/root/tls/generate/")
}

fn is_pki_role_path(path: &str) -> bool {
    path.starts_with("pki/roles/tls/")
}

fn pki_role_read_response(path: &str) -> Option<Response> {
    matches!(path, "pki/roles/tls/test" | "pki/roles/tls/test-role").then(|| Response {
        data: Some(default_pki_role_response()),
        ..Response::default()
    })
}

fn default_pki_root_request() -> Map<String, Value> {
    serde_json::json!({
        "common_name": "test-ca",
        "ttl": "365d",
        "country": "cn",
        "key_type": "rsa",
        "key_bits": 4096,
    })
    .as_object()
    .expect("default pki root request should be an object")
    .clone()
}

fn default_pki_role_request() -> Map<String, Value> {
    serde_json::json!({
        "ttl": "60d",
        "max_ttl": "365d",
        "key_type": "rsa",
        "key_bits": 4096,
        "country": "CN",
        "province": "Beijing",
        "locality": "Beijing",
        "organization": "OpenAtom",
        "no_store": false,
    })
    .as_object()
    .expect("default pki role request should be an object")
    .clone()
}

fn default_pki_role_response() -> Map<String, Value> {
    let mut data = default_pki_role_request();
    data.insert("ttl".to_string(), Value::from(60 * 24 * 60 * 60));
    data.insert("max_ttl".to_string(), Value::from(365 * 24 * 60 * 60));
    data.insert("not_before_duration".to_string(), Value::from(30));
    data
}

fn mount_already_exists(message: &str) -> bool {
    message.contains("already") || message.contains("exist") || message.contains("in use")
}

async fn revoke_root_token(rvault: &RustyVault, root_token: &str) -> VaultResult<()> {
    rvault
        .write(
            Some(root_token.to_string()),
            format!("auth/token/revoke-orphan/{root_token}"),
            Some(Map::new()),
        )
        .await
        .map(|_| ())
        .map_err(|_| VaultError::RootTokenRevoke)
}

fn prepare_key_dir(dir: &Path) -> VaultResult<()> {
    let new_dirs: Vec<_> = dir
        .ancestors()
        .take_while(|p| !p.as_os_str().is_empty() && !p.exists())
        .collect();
    fs::create_dir_all(dir).map_err(|source| VaultError::DirectoryCreate {
        path: dir.to_path_buf(),
        source,
    })?;

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;

        fs::set_permissions(dir, fs::Permissions::from_mode(0o700)).map_err(|source| {
            VaultError::DirectoryPermissions {
                path: dir.to_path_buf(),
                source,
            }
        })?;
    }

    for new_dir in new_dirs {
        sync_parent(new_dir)?;
    }
    Ok(())
}

type MountProbe = fn(&fs::File) -> std::io::Result<bool>;

#[cfg(unix)]
fn mount_readonly(file: &fs::File) -> std::io::Result<bool> {
    use std::{mem::MaybeUninit, os::fd::AsRawFd};
    let mut stat = MaybeUninit::<libc::statvfs>::uninit();
    // SAFETY: the file owns a live descriptor and the output is used only on success.
    let result = unsafe { libc::fstatvfs(file.as_raw_fd(), stat.as_mut_ptr()) };
    if result != 0 {
        return Err(std::io::Error::last_os_error());
    }
    // SAFETY: fstatvfs initialized the structure on success.
    Ok(unsafe { stat.assume_init() }.f_flag & libc::ST_RDONLY != 0)
}

#[cfg(not(unix))]
fn mount_readonly(_: &fs::File) -> std::io::Result<bool> {
    Ok(false)
}

fn readonly_update() -> VaultError {
    VaultError::InitializationState(
        "read-only vault key requires a writable mount for updates".into(),
    )
}

struct KeyFile {
    file: fs::File,
    readonly: bool,
}

impl KeyFile {
    fn open(path: &Path, probe: MountProbe) -> VaultResult<Self> {
        let read_error = |source| VaultError::CoreKeyRead {
            path: path.to_path_buf(),
            source,
        };
        let mut options = fs::OpenOptions::new();
        options.read(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.custom_flags(libc::O_NONBLOCK);
        }
        // Follow ..data once. Inspect permissions and read bytes on that same descriptor.
        let file = options.open(path).map_err(read_error)?;
        if !file.metadata().map_err(read_error)?.is_file() {
            return Err(read_error(std::io::ErrorKind::InvalidInput.into()));
        }
        let readonly = match probe(&file) {
            Ok(value) => value,
            #[cfg(unix)]
            Err(e) if e.raw_os_error() == Some(libc::EROFS) => true,
            Err(e) => return Err(read_error(e)),
        };
        Ok(Self { file, readonly })
    }

    fn read_core_key(&mut self, path: &Path) -> VaultResult<CoreKey> {
        use std::io::Read;

        let read_error = |source| VaultError::CoreKeyRead {
            path: path.to_path_buf(),
            source,
        };
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            if !self.readonly {
                match self.file.set_permissions(fs::Permissions::from_mode(0o600)) {
                    Ok(()) => {}
                    Err(e) if e.raw_os_error() == Some(libc::EROFS) => self.readonly = true,
                    Err(e) => return Err(key_io(path, e)),
                }
            }
            if self.readonly
                && self
                    .file
                    .metadata()
                    .map_err(read_error)?
                    .permissions()
                    .mode()
                    & 0o027
                    != 0
            {
                return Err(VaultError::InitializationState(
                    "read-only vault key permissions are too broad".into(),
                ));
            }
        }
        let mut key_data = Vec::new();
        self.file.read_to_end(&mut key_data).map_err(read_error)?;
        let key = serde_json::from_slice::<CoreKey>(&key_data).map_err(|source| {
            VaultError::CoreKeyDeserialize {
                path: path.to_path_buf(),
                source,
            }
        })?;
        Ok(key)
    }
}

fn key_io(path: &Path, source: std::io::Error) -> VaultError {
    VaultError::CoreKeyWrite {
        path: path.into(),
        source,
    }
}

fn key_present(path: &Path) -> VaultResult<bool> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(source) => Err(VaultError::CoreKeyRead {
            path: path.into(),
            source,
        }),
    }
}

fn sibling(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.as_os_str().to_owned();
    name.push(suffix);
    PathBuf::from(name)
}

fn sync_parent(path: &Path) -> VaultResult<()> {
    #[cfg(unix)]
    {
        let dir = path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        fs::File::open(dir)
            .and_then(|f| f.sync_all())
            .map_err(|e| key_io(dir, e))?;
    }
    #[cfg(not(unix))]
    let _ = path;
    Ok(())
}

fn private_file(path: &Path) -> std::io::Result<fs::File> {
    let mut opts = fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600).custom_flags(libc::O_NOFOLLOW);
    }
    opts.open(path)
}

fn owner_id(path: &Path) -> VaultResult<uuid::Uuid> {
    use std::io::Read;
    let invalid = || VaultError::InitializationState("invalid vault bootstrap owner".into());
    let mut opts = fs::OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    if !fs::symlink_metadata(path).map_err(|_| invalid())?.is_file() {
        return Err(invalid());
    }
    let mut file = opts.open(path).map_err(|_| invalid())?;
    let meta = file.metadata().map_err(|_| invalid())?;
    if !meta.is_file() || meta.len() != 36 {
        return Err(invalid());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if meta.mode() & 0o7777 != 0o600 || meta.nlink() != 1 {
            return Err(invalid());
        }
    }
    let mut bytes = [0u8; 36];
    file.read_exact(&mut bytes).map_err(|_| invalid())?;
    let id = uuid::Uuid::try_parse_ascii(&bytes).map_err(|_| invalid())?;
    if id.get_version_num() != 4
        || id.get_variant() != uuid::Variant::RFC4122
        || id.to_string().as_bytes() != bytes
    {
        return Err(invalid());
    }
    #[cfg(unix)]
    file.sync_all().map_err(|e| key_io(path, e))?;
    Ok(id)
}

fn verify_owner(path: &Path, owner: uuid::Uuid) -> VaultResult<()> {
    if owner_id(path)? != owner {
        return Err(VaultError::InitializationState(
            "vault owner changed".into(),
        ));
    }
    Ok(())
}

fn remove_owner(path: &Path, owner: uuid::Uuid) -> VaultResult<()> {
    verify_owner(path, owner)?;
    fs::remove_file(path).map_err(|e| key_io(path, e))?;
    sync_parent(path)
}

fn clear_bootstrap_temps(path: &Path) -> VaultResult<()> {
    let dir = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let prefix = sibling(path, ".tmp.");
    let prefix = prefix
        .file_name()
        .ok_or_else(|| key_io(path, std::io::ErrorKind::InvalidInput.into()))?;
    for entry in fs::read_dir(dir).map_err(|e| key_io(dir, e))? {
        let entry = entry.map_err(|e| key_io(dir, e))?;
        let name = entry.file_name();
        let Some(suffix) = name
            .as_encoded_bytes()
            .strip_prefix(prefix.as_encoded_bytes())
        else {
            continue;
        };
        let Some((pid, nonce)) = std::str::from_utf8(suffix)
            .ok()
            .and_then(|s| s.split_once('.'))
        else {
            continue;
        };
        if pid.parse::<u32>().is_ok()
            && nonce.len() == 32
            && nonce.bytes().all(|c| c.is_ascii_hexdigit())
            && entry
                .file_type()
                .map_err(|e| key_io(&entry.path(), e))?
                .is_file()
        {
            fs::remove_file(entry.path()).map_err(|e| key_io(&entry.path(), e))?;
        }
    }
    sync_parent(path)
}

fn prepare_owner(path: &Path) -> VaultResult<uuid::Uuid> {
    let owner = match private_file(path) {
        Ok(mut file) => {
            use std::io::Write;
            let owner = uuid::Uuid::new_v4();
            if let Err(e) = file
                .write_all(owner.to_string().as_bytes())
                .and_then(|()| file.sync_all())
            {
                drop(file);
                let _ = fs::remove_file(path);
                return Err(key_io(path, e));
            }
            owner
        }
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => owner_id(path)?,
        Err(e) => return Err(key_io(path, e)),
    };
    sync_parent(path)?;
    Ok(owner)
}

fn write_core_key(path: &Path, core_key: &CoreKey) -> VaultResult<()> {
    let tmp = sibling(
        path,
        &format!(
            ".tmp.{}.{}",
            std::process::id(),
            uuid::Uuid::new_v4().simple()
        ),
    );
    let mut file = private_file(&tmp).map_err(|e| key_io(&tmp, e))?;
    let result = (|| {
        serde_json::to_writer_pretty(&mut file, core_key).map_err(|source| {
            VaultError::CoreKeySerialize {
                path: tmp.clone(),
                source,
            }
        })?;
        file.sync_all().map_err(|e| key_io(&tmp, e))?;
        drop(file);
        if key_present(path)? {
            return Err(key_io(path, std::io::ErrorKind::AlreadyExists.into()));
        }
        fs::rename(&tmp, path).map_err(|e| key_io(path, e))?;
        sync_parent(path)
    })();
    if result.is_err() {
        let _ = fs::remove_file(tmp);
    }
    result
}

fn replace_core_key(path: &Path, core_key: &CoreKey) -> VaultResult<()> {
    let mut options = fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);

    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;

        options.mode(0o600);
    }

    let file = options
        .open(path)
        .map_err(|source| VaultError::CoreKeyWrite {
            path: path.to_path_buf(),
            source,
        })?;

    serde_json::to_writer_pretty(file, core_key).map_err(|source| {
        VaultError::CoreKeySerialize {
            path: path.to_path_buf(),
            source,
        }
    })?;

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;

        fs::set_permissions(path, fs::Permissions::from_mode(0o600)).map_err(|source| {
            VaultError::CoreKeyWrite {
                path: path.to_path_buf(),
                source,
            }
        })?;
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use std::{collections::HashMap, sync::Arc};

    use super::*;
    use crate::jupiter::{
        migration::apply_migrations,
        storage::base_storage::BaseStorage,
        tests::{test_db_config, test_db_connection, test_storage},
    };

    async fn test_vault_storage(temp_dir: &Path) -> VaultStorage {
        let connection = Arc::new(test_db_connection(temp_dir).await);
        apply_migrations(&connection, true).await.unwrap();
        VaultStorage {
            base: BaseStorage::new(connection),
        }
    }

    #[tokio::test]
    async fn k8s_readiness_retry_after_interrupted_reset() {
        let tmp = tempfile::tempdir().unwrap();
        let (config, _guard) = test_db_config(tmp.path()).await;
        let path = tmp.path().join(CORE_KEY_FILE);
        let owner = sibling(&path, ".owner");
        let db = Arc::new(database_connection(&config).await.unwrap());
        let pool = db.get_postgres_connection_pool();
        let storage = VaultStorage {
            base: BaseStorage::new(db.clone()),
        };
        let vault = VaultCore::config(storage.clone(), path.clone())
            .await
            .unwrap();
        vault.claim_create_once("test/fence").await.unwrap();
        // Simulate exit after Step D but before removing the local owner.
        prepare_owner(&owner).unwrap();
        VaultCore::config(storage.clone(), path.clone())
            .await
            .unwrap();
        assert!(!owner.exists());
        #[cfg(unix)]
        {
            use std::os::unix::fs::symlink;
            let bytes = fs::read(&path).unwrap();
            let snapshot = || {
                sqlx::query_scalar::<_, String>(
                    "SELECT jsonb_build_array(
                    (SELECT jsonb_agg(to_jsonb(v) ORDER BY to_jsonb(v)) FROM vault v),
                    (SELECT jsonb_agg(to_jsonb(c) ORDER BY logical_name) FROM vault_create_once c)
                 )::text",
                )
                .fetch_one(pool)
            };
            let before = snapshot().await.unwrap();
            for candidate in [path.clone(), tmp.path().join("absent").join(CORE_KEY_FILE)] {
                let refused = VaultCore::reset_with_probe(&config, candidate, |_| Ok(true)).await;
                assert!(
                    matches!(refused, Err(VaultError::InitializationState(msg)) if msg.contains("requires a writable mount"))
                );
                assert!(before == snapshot().await.unwrap());
                assert!(bytes == fs::read(&path).unwrap());
            }
            let broken = tmp.path().join("broken");
            symlink(tmp.path().join("missing"), &broken).unwrap();
            assert!(matches!(
                VaultCore::reset(&config, broken).await,
                Err(VaultError::Reset(_))
            ));
            assert_eq!(
                vault.claim_create_once("test/fence").await.unwrap(),
                CreateOnceFence::Conflict
            );
            assert!(!storage.list_keys("").await.unwrap().is_empty());
        }
        drop(vault);
        sqlx::raw_sql("CREATE FUNCTION fail_rebuild() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'interrupted rebuild'; END $$;
            CREATE TRIGGER interrupt BEFORE INSERT ON vault FOR EACH ROW EXECUTE FUNCTION fail_rebuild()")
            .execute(pool).await.unwrap();
        assert!(VaultCore::reset(&config, path.clone()).await.is_err());
        assert!(
            matches!(storage.bootstrap_state().await.unwrap(),BootstrapState::InProgress(id) if id == owner_id(&owner).unwrap())
        );
        assert!(!path.exists());
        assert!(VaultCore::reset(&config, path.clone()).await.is_err());
        sqlx::query("DROP TRIGGER interrupt ON vault")
            .execute(pool)
            .await
            .unwrap();
        let vault = VaultCore::config(storage.clone(), path.clone())
            .await
            .unwrap();
        assert!(path.is_file() && !owner.exists());
        assert_eq!(
            vault.claim_create_once("test/fence").await.unwrap(),
            CreateOnceFence::Applied
        );
    }

    #[tokio::test]
    async fn k8s_readiness_cancel_or_lose_lock_during_initialization() {
        for terminate in [false, true] {
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().join(CORE_KEY_FILE);
            let storage = test_vault_storage(dir.path()).await;
            let pool = storage.get_connection().get_postgres_connection_pool();
            let mut blocker = pool.acquire().await.unwrap();
            sqlx::raw_sql("CREATE FUNCTION wait_in_step_b() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN PERFORM pg_advisory_xact_lock(48151623); RETURN NEW; END $$;
                CREATE TRIGGER block_bootstrap BEFORE INSERT ON vault FOR EACH ROW EXECUTE FUNCTION wait_in_step_b();
                SELECT pg_advisory_lock(48151623)")
                .execute(&mut *blocker).await.unwrap();
            let shutdown = CancellationToken::new();
            let work = VaultCore::config_with_shutdown(storage.clone(), path.clone(), &shutdown);
            tokio::pin!(work);
            tokio::select! {
                _=&mut work=>panic!("unexpected early bootstrap exit"),
                _=tokio::time::sleep(Duration::from_secs(15))=>panic!("did not reach step B"),
                _=async {
                    while !sqlx::query_scalar::<_,bool>(
                        "SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory' AND NOT granted AND objid=48151623 AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))")
                        .fetch_one(&mut *blocker).await.unwrap(){
                        tokio::time::sleep(Duration::from_millis(20)).await;
                    }
                }=>{}
            }
            const LOCK: &str = "SELECT pid FROM pg_locks WHERE locktype='advisory' AND granted AND classid=1297043025 AND objid=1229867351 AND database=(SELECT oid FROM pg_database WHERE datname=current_database())";
            let msg = if terminate {
                let pid: i32 = sqlx::query_scalar(LOCK)
                    .fetch_one(&mut *blocker)
                    .await
                    .unwrap();
                assert!(
                    sqlx::query_scalar::<_, bool>("SELECT pg_terminate_backend($1)")
                        .bind(pid)
                        .fetch_one(&mut *blocker)
                        .await
                        .unwrap()
                );
                "vault bootstrap lock lost"
            } else {
                shutdown.cancel();
                "vault startup cancelled"
            };
            assert!(
                matches!(timeout(Duration::from_secs(5),work).await.unwrap(),Err(e) if e.to_string().contains(msg))
            );
            assert!(
                sqlx::query_scalar::<_, i32>(LOCK)
                    .fetch_optional(&mut *blocker)
                    .await
                    .unwrap()
                    .is_none()
            );
            assert!(!path.exists());
            sqlx::raw_sql(
                "SELECT pg_advisory_unlock(48151623); DROP TRIGGER block_bootstrap ON vault",
            )
            .execute(&mut *blocker)
            .await
            .unwrap();
            assert!(matches!(
                storage.bootstrap_state().await.unwrap(),
                BootstrapState::InProgress(_)
            ));
            VaultCore::config(storage.clone(), path.clone())
                .await
                .unwrap();
            assert!(path.is_file());
        }
    }

    #[tokio::test]
    async fn k8s_readiness_bootstrap_two_phase_commit() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(CORE_KEY_FILE);
        let storage = test_vault_storage(dir.path()).await;
        let pool = storage.get_connection().get_postgres_connection_pool();
        let mut holder = pool.acquire().await.unwrap();
        sqlx::query("SELECT pg_advisory_lock(1297043025,1229867351)")
            .execute(&mut *holder)
            .await
            .unwrap();
        let shutdown = CancellationToken::new();
        let task = VaultCore::config_with_shutdown(storage.clone(), path.clone(), &shutdown);
        tokio::pin!(task);
        const WAITERS: &str = "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted AND classid=1297043025 AND objid=1229867351 AND pg_backend_pid()=ANY(pg_blocking_pids(pid))";
        tokio::select! {
            _=&mut task=>panic!("vault did not wait for its lock"),
            _=tokio::time::sleep(Duration::from_secs(10))=>panic!("no waiting session"),
            _=async {
                while sqlx::query_scalar::<_,i64>(WAITERS).fetch_one(&mut *holder).await.unwrap()!=1 {
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
            }=>{}
        }
        shutdown.cancel();
        assert!(
            matches!(timeout(Duration::from_secs(2),task).await.unwrap(), Err(e) if e.to_string().contains("vault startup cancelled"))
        );
        timeout(Duration::from_secs(3), async {
            while sqlx::query_scalar::<_, i64>(WAITERS)
                .fetch_one(&mut *holder)
                .await
                .unwrap()
                != 0
            {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .unwrap();
        let limited = sqlx::postgres::PgPoolOptions::new()
            .acquire_timeout(Duration::from_secs(1))
            .connect_with((*pool.connect_options()).clone())
            .await
            .unwrap();
        let impatient = VaultStorage {
            base: BaseStorage::new(Arc::new(
                sea_orm::SqlxPostgresConnector::from_sqlx_postgres_pool(limited),
            )),
        };
        let started = std::time::Instant::now();
        let result = timeout(
            Duration::from_secs(6),
            VaultCore::config(impatient, path.clone()),
        )
        .await
        .unwrap();
        assert!(matches!(result,Err(e) if e.to_string().contains("lock wait timed out")));
        assert!(started.elapsed() >= Duration::from_millis(900));
        assert_eq!(
            sqlx::query_scalar::<_, i64>(WAITERS)
                .fetch_one(&mut *holder)
                .await
                .unwrap(),
            0
        );
        assert_eq!(
            storage.bootstrap_state().await.unwrap(),
            BootstrapState::Pristine
        );
        let owner = sibling(&path, ".owner");
        assert!(!owner.exists() && !path.exists());
        assert!(
            sqlx::query_scalar::<_, bool>("SELECT pg_advisory_unlock(1297043025,1229867351)")
                .fetch_one(&mut *holder)
                .await
                .unwrap()
        );
        let id = prepare_owner(&owner).unwrap();
        let name = format!("__vault_bootstrap_owner__:{id}");
        sqlx::query("CREATE TABLE expected_bootstrap_owner (name text NOT NULL)")
            .execute(&mut *holder)
            .await
            .unwrap();
        sqlx::query("INSERT INTO expected_bootstrap_owner VALUES ($1)")
            .bind(name)
            .execute(&mut *holder)
            .await
            .unwrap();
        sqlx::raw_sql("CREATE FUNCTION verify_bootstrap() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NOT EXISTS (SELECT FROM pg_locks WHERE locktype='advisory' AND granted AND classid=1297043025 AND objid=1229867351 AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) AND pid<>pg_backend_pid())
                   OR (SELECT count(*) FROM vault_create_once WHERE logical_name IN ('__vault_bootstrap_in_progress__',(SELECT name FROM expected_bootstrap_owner)))<>2 THEN
                    RAISE EXCEPTION 'write outside bootstrap';
                END IF;
                RETURN NEW;
            END $$;
            CREATE TRIGGER check_bootstrap BEFORE INSERT OR UPDATE ON vault FOR EACH ROW EXECUTE FUNCTION verify_bootstrap()")
            .execute(&mut *holder).await.unwrap();
        let vault = VaultCore::config(storage.clone(), path.clone())
            .await
            .unwrap();
        assert!(vault.key.root_token.is_none() && vault.key.runtime_tokens.is_complete());
        assert_eq!(
            storage.bootstrap_state().await.unwrap(),
            BootstrapState::Existing
        );
        assert!(path.is_file() && !owner.exists());
        assert!(
            sqlx::query_scalar::<_, bool>("SELECT pg_try_advisory_lock(1297043025,1229867351)")
                .fetch_one(&mut *holder)
                .await
                .unwrap()
        );
        sqlx::query("SELECT pg_advisory_unlock(1297043025,1229867351)")
            .execute(&mut *holder)
            .await
            .unwrap();
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn k8s_readiness_readonly_0440_skip_chmod() {
        use std::os::unix::fs::{PermissionsExt, symlink};
        let tmp = tempfile::tempdir().unwrap();
        let storage = test_vault_storage(tmp.path()).await;
        let dir = tmp.path().join("vault");
        let path = dir.join(CORE_KEY_FILE);
        VaultCore::config(storage.clone(), path.clone())
            .await
            .unwrap();
        let bytes = fs::read(&path).unwrap();
        let target = dir.join("key");
        fs::rename(&path, &target).unwrap();
        symlink("key", &path).unwrap();
        {
            use std::os::unix::fs::MetadataExt;
            let target_meta = fs::metadata(&target).unwrap();
            let opened = KeyFile::open(&path, |file| {
                assert!(file.metadata()?.is_file());
                Ok(true)
            })
            .unwrap()
            .file
            .metadata()
            .unwrap();
            assert_eq!(
                (opened.dev(), opened.ino()),
                (target_meta.dev(), target_meta.ino())
            );
        }
        let mode = |p: &Path| fs::metadata(p).unwrap().permissions().mode() & 0o7777;
        let open =
            |probe: MountProbe| VaultCore::config_locked(storage.clone(), path.clone(), probe);
        fs::set_permissions(&dir, fs::Permissions::from_mode(0o1777)).unwrap();
        let modified = fs::metadata(&target).unwrap().modified().unwrap();
        for bits in [0o400, 0o440, 0o444, 0o644, 0o660, 0o777] {
            fs::set_permissions(&target, fs::Permissions::from_mode(bits)).unwrap();
            let result = open(|_| Ok(true)).await;
            if matches!(bits, 0o400 | 0o440) {
                result.unwrap();
            } else {
                assert!(
                    matches!(result,Err(VaultError::InitializationState(msg)) if msg.contains("permissions are too broad"))
                );
            }
            assert_eq!(mode(&target), bits);
            assert_eq!(mode(&dir), 0o1777);
            assert_eq!(modified, fs::metadata(&target).unwrap().modified().unwrap());
            assert!(fs::read(&target).unwrap() == bytes);
        }
        fs::set_permissions(&target, fs::Permissions::from_mode(0o440)).unwrap();
        open(|_| Err(std::io::Error::from_raw_os_error(libc::EROFS)))
            .await
            .unwrap();
        assert_eq!(mode(&target), 0o440);
        assert!(matches!(
            open(|_| Err(std::io::ErrorKind::PermissionDenied.into())).await,
            Err(VaultError::CoreKeyRead { .. })
        ));
        for root in [true, false] {
            let mut key: CoreKey = serde_json::from_slice(&bytes).unwrap();
            if root {
                key.root_token = Some("test".into());
            } else {
                key.runtime_tokens.config.clear();
            }
            let changed = serde_json::to_vec(&key).unwrap();
            fs::set_permissions(&target, fs::Permissions::from_mode(0o600)).unwrap();
            fs::write(&target, &changed).unwrap();
            fs::set_permissions(&target, fs::Permissions::from_mode(0o440)).unwrap();
            assert!(
                matches!(open(|_| Ok(true)).await, Err(VaultError::InitializationState(msg)) if msg.contains("requires a writable mount"))
            );
            let audit =
                VaultCore::open_readonly_with_probe(storage.clone(), path.clone(), |_| Ok(true))
                    .await;
            if root {
                assert!(audit.unwrap().is_readonly());
            } else {
                assert!(matches!(
                    audit,
                    Err(VaultError::ReadonlyRuntimeTokensIncomplete)
                ));
            }
            assert!(fs::read(&target).unwrap() == changed);
            assert_eq!(mode(&target), 0o440);
            assert_eq!(mode(&dir), 0o1777);
        }
        fs::set_permissions(&target, fs::Permissions::from_mode(0o600)).unwrap();
        fs::write(&target, &bytes).unwrap();
        fs::set_permissions(&target, fs::Permissions::from_mode(0o644)).unwrap();
        VaultCore::config(storage, path).await.unwrap();
        assert_eq!(mode(&target), 0o600);
        assert_eq!(mode(&dir), 0o700);
    }

    #[cfg(unix)]
    #[test]
    fn k8s_readiness_step_c_atomic_key_file() {
        use std::os::unix::fs::{PermissionsExt, symlink};
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(CORE_KEY_FILE);
        let owner = sibling(&path, ".owner");
        let id = prepare_owner(&owner).unwrap();
        assert_eq!(prepare_owner(&owner).unwrap(), id);
        let mode = |p: &Path| fs::metadata(p).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode(&owner), 0o600);
        fs::set_permissions(&owner, fs::Permissions::from_mode(0o640)).unwrap();
        assert!(prepare_owner(&owner).is_err());
        fs::remove_file(&owner).unwrap();
        symlink(&path, &owner).unwrap();
        assert!(prepare_owner(&owner).is_err());
        assert!(!path.exists());
        fs::remove_file(&owner).unwrap();
        let key = CoreKey {
            secret_shares: vec![vec![0; 16]],
            root_token: None,
            runtime_tokens: RuntimeTokens::default(),
        };
        symlink(&owner, &path).unwrap();
        assert!(write_core_key(&path, &key).is_err());
        assert!(path.is_symlink() && !owner.exists());
        fs::remove_file(&path).unwrap();
        write_core_key(&path, &key).unwrap();
        assert_eq!(mode(&path), 0o600);
        let bytes = fs::read(&path).unwrap();
        assert!(
            serde_json::from_slice::<CoreKey>(&bytes)
                .unwrap()
                .root_token
                .is_none()
        );
        assert!(write_core_key(&path, &key).is_err());
        assert!(bytes == fs::read(&path).unwrap());
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    }

    #[tokio::test]
    async fn with_audit_caller_scopes_caller_identity() {
        assert_eq!(current_audit_caller(), "unknown");
        let caller =
            with_audit_caller("cli:config-secret-set", async { current_audit_caller() }).await;
        assert_eq!(caller, "cli:config-secret-set");
        assert_eq!(current_audit_caller(), "unknown");
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_vault_core_initialization() {
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let vault_storage = test_vault_storage(temp_dir.path()).await;
        let vault_core = VaultCore::config(vault_storage, key_path)
            .await
            .expect("vault core should initialize");

        assert!(
            !vault_core.token().is_empty(),
            "Vault core token should not be empty"
        );
        assert!(
            vault_core.rvault.core.load().inited().await.unwrap(),
            "Vault core should be initialized"
        );

        let persisted_key =
            std::fs::read_to_string(temp_dir.path().join(CORE_KEY_FILE)).expect("read core key");
        assert!(
            !persisted_key.contains("root_token"),
            "persisted core key must not retain root_token"
        );
        assert!(
            persisted_key.contains("runtime_tokens"),
            "persisted core key should retain limited runtime tokens"
        );
    }

    /// vault.md Phase A acceptance: the root token, unseal shares and secret
    /// plaintext must never reach the logs (vault.md:226, 260). This is the
    /// regression guard for the historical `log::debug!("root token: …")` leak
    /// removed in Phase A. It captures the `tracing` events emitted by the
    /// VaultCore integration on the init task thread across a fresh init, a
    /// secret write/read and an explicit reset, then asserts that none of the
    /// recoverable secret material (unseal shares — in compact JSON, pretty JSON
    /// and Debug forms — and the limited runtime tokens), the written secret
    /// value, or a root-token reference appears in it.
    ///
    /// Scope is `tracing` on this task thread (see the capture comment below for
    /// the deliberately uncovered channels: stdout/stderr, the `log::` facade and
    /// vault-internal background OS threads).
    #[tokio::test]
    async fn vault_lifecycle_never_logs_root_token_shares_or_secret_values() {
        use std::{io::Write, sync::Mutex};

        // A `MakeWriter` that appends every emitted log line to a shared buffer.
        #[derive(Clone)]
        struct BufWriter(Arc<Mutex<Vec<u8>>>);
        impl Write for BufWriter {
            fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
                self.0
                    .lock()
                    .expect("log buffer lock")
                    .extend_from_slice(buf);
                Ok(buf.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }
        impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for BufWriter {
            type Writer = BufWriter;
            fn make_writer(&'a self) -> Self::Writer {
                self.clone()
            }
        }

        let buffer = Arc::new(Mutex::new(Vec::<u8>::new()));
        let subscriber = tracing_subscriber::fmt()
            .with_writer(BufWriter(buffer.clone()))
            .with_max_level(tracing::Level::TRACE)
            .with_ansi(false)
            .finish();
        // Capture scope: a thread-local subscriber records `tracing` events
        // emitted on THIS task thread. The VaultCore integration's own logging
        // (init/unseal/revoke/audit in this file) runs inline on this thread and
        // is therefore captured. Known, deliberate gaps NOT covered by this unit
        // guard: (a) `stdout`/`stderr` from any `println!`/`eprintln!`; (b) the
        // `log::` crate facade (no `tracing-log` bridge is installed here); and
        // (c) events emitted on vault-internal background OS threads (e.g. the
        // lease-expiration timer in `src/vault/modules/auth/expiration.rs`, which
        // spawns its own thread + runtime). Closing those would require a global
        // subscriber (which races with other tests' `try_init`) or process-level
        // fd capture, out of scope for this test.
        let _capture = tracing::subscriber::set_default(subscriber);

        let temp_dir = tempfile::tempdir().expect("temp dir");
        let (db_config, _db_schema) = test_db_config(temp_dir.path()).await;
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let sentinel = "do-not-log-this-vault-secret-7f3a9c";

        let vault = VaultCore::from_database_config(&db_config, key_path.clone())
            .await
            .expect("vault core should initialize");
        let mut secret = Map::new();
        secret.insert("value".to_string(), Value::String(sentinel.to_string()));
        vault
            .write_secret("ssh_server_key", Some(secret))
            .await
            .expect("write secret");
        vault
            .read_secret("ssh_server_key")
            .await
            .expect("read secret");
        drop(vault);

        let (reset_vault, _backup) = VaultCore::reset(&db_config, key_path.clone())
            .await
            .expect("vault reset should succeed");
        drop(reset_vault);

        let logs = String::from_utf8(buffer.lock().expect("log buffer lock").clone())
            .expect("captured logs are valid utf-8");
        assert!(
            !logs.is_empty(),
            "expected the subscriber to capture some vault tracing output"
        );

        // Secret plaintext must never appear (it is encrypted at rest and never logged).
        assert!(
            !logs.contains(sentinel),
            "secret plaintext leaked into logs"
        );
        // No root-token reference (the historical Phase-A leak format).
        assert!(
            !logs.to_lowercase().contains("root token") && !logs.contains("root_token"),
            "a root token reference leaked into logs"
        );

        // The persisted key file holds the unseal shares + limited runtime tokens
        // that must likewise never be logged.
        let core_key: Value =
            serde_json::from_str(&std::fs::read_to_string(&key_path).expect("read core key file"))
                .expect("core key file is valid json");
        for field in ["ssh", "pgp", "nostr", "pki", "config", "generic"] {
            if let Some(token) = core_key["runtime_tokens"][field].as_str()
                && !token.is_empty()
            {
                assert!(
                    !logs.contains(token),
                    "runtime token `{field}` leaked into logs"
                );
            }
        }
        let shares = core_key["secret_shares"]
            .as_array()
            .expect("persisted core key should contain unseal shares");
        assert!(!shares.is_empty(), "expected unseal shares to be persisted");
        for share in shares {
            let bytes: Vec<u8> =
                serde_json::from_value(share.clone()).expect("share is a byte array");
            // Guard the accidental leak formats a share could take: the compact
            // JSON array, the pretty JSON array (the form `write_core_key` uses
            // via `serde_json::to_writer_pretty`), and the Rust `Debug` rendering
            // of the byte slice.
            let json = serde_json::to_string(share).expect("share json");
            let pretty = serde_json::to_string_pretty(share).expect("share pretty json");
            let debug = format!("{bytes:?}");
            for (form, rendered) in [("json", &json), ("pretty json", &pretty), ("debug", &debug)] {
                assert!(
                    !logs.contains(rendered),
                    "an unseal share leaked into logs ({form} form)"
                );
            }
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_vault_api() {
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let vault_storage = test_vault_storage(temp_dir.path()).await;
        let vault_core = VaultCore::config(vault_storage, key_path)
            .await
            .expect("vault core should initialize");

        let random_pairs = (0..128)
            .map(|_| {
                (
                    rand::random::<u64>().to_string(),
                    rand::random::<u64>().to_string(),
                )
            })
            .collect::<Vec<_>>();
        let data: HashMap<String, Map<String, Value>> = random_pairs
            .into_iter()
            .map(|(k, v)| {
                (
                    k,
                    serde_json::json!({
                        "data": v,
                    })
                    .as_object()
                    .unwrap()
                    .clone(),
                )
            })
            .collect();

        // Write secrets to the vault and store them in a map
        for (name, value) in &data {
            vault_core
                .write_secret(name.as_str(), Some(value.clone()))
                .await
                .expect("Failed to write secret");
        }

        // Read secrets from the vault and verify their values
        for (name, value) in &data {
            let read_value = vault_core
                .read_secret(name.as_str())
                .await
                .expect("Failed to read secret")
                .expect("Secret should exist");
            assert_eq!(
                read_value, *value,
                "Read value does not match written value for {name}"
            );
        }

        // Delete secrets from the vault and verify they are removed
        for name in data.keys() {
            vault_core
                .delete_secret(name.as_str())
                .await
                .expect("Failed to delete secret");

            let read_value = vault_core.read_secret(name.as_str()).await;
            assert!(read_value.is_ok());
            assert!(
                read_value.unwrap().is_none(),
                "Secret {name} should be deleted but still exists"
            );
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_audit_config_is_configurable_and_defaults_enabled() {
        // Stage H: secret-access audit is configurable and defaults to enabled.
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let vault_storage = test_vault_storage(temp_dir.path()).await;
        let vault_core = VaultCore::config(vault_storage, key_path)
            .await
            .expect("vault core should initialize");
        assert!(
            vault_core.audit.enabled,
            "vault secret-access audit must default to enabled (stage H: default on)"
        );

        // Opting out via config must not break secret operations (fail-open).
        let vault_core = vault_core.with_audit_config(VaultAuditConfig {
            enabled: false,
            ..Default::default()
        });
        assert!(!vault_core.audit.enabled);

        let value = serde_json::json!({ "data": "v" })
            .as_object()
            .unwrap()
            .clone();
        vault_core
            .write_secret("audit_off_key", Some(value.clone()))
            .await
            .expect("write should succeed with audit disabled");
        let read = vault_core
            .read_secret("audit_off_key")
            .await
            .expect("read should succeed with audit disabled")
            .expect("secret should exist");
        assert_eq!(
            read, value,
            "audit toggle must not affect secret round-trip"
        );
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn audit_file_sink_writes_jsonl_records_without_secret_value() {
        // Stage H: the durable "file" audit sink appends one JSONL record per
        // secret access, carrying operation/secret_name/outcome/caller only.
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let audit_path = temp_dir.path().join("vault-audit.jsonl");
        let vault_storage = test_vault_storage(temp_dir.path()).await;
        let vault = VaultCore::config(vault_storage, key_path)
            .await
            .expect("vault core should initialize")
            .with_audit_config(VaultAuditConfig {
                enabled: true,
                sink: "file".to_string(),
                file_path: Some(audit_path.clone()),
                fail_closed: true,
            });

        let mut data = Map::new();
        data.insert(
            "value".to_string(),
            Value::String("super-secret-audit-value".to_string()),
        );
        vault
            .write_secret("ssh_server_key", Some(data))
            .await
            .expect("write should succeed");
        vault
            .read_secret("ssh_server_key")
            .await
            .expect("read should succeed");

        let contents = std::fs::read_to_string(&audit_path).expect("audit file should exist");
        let mut operations = Vec::new();
        for line in contents.lines() {
            let record: Value = serde_json::from_str(line).expect("each line is a JSON record");
            assert_eq!(record["secret_name"], "ssh_server_key");
            assert!(record.get("caller").is_some());
            assert!(record.get("ts").is_some());
            operations.push(record["operation"].as_str().unwrap().to_string());
        }
        assert!(operations.iter().any(|op| op == "write"));
        assert!(operations.iter().any(|op| op == "read"));
        // The secret value must never appear in the audit log.
        assert!(
            !contents.contains("super-secret-audit-value"),
            "audit log must not contain the secret value"
        );
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn audit_file_sink_fail_closed_fails_operation_when_unwritable() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        // A path under a non-existent directory cannot be created, so the append fails.
        let audit_path = temp_dir.path().join("missing-dir").join("audit.jsonl");
        let vault_storage = test_vault_storage(temp_dir.path()).await;
        let vault = VaultCore::config(vault_storage, key_path)
            .await
            .expect("vault core should initialize")
            .with_audit_config(VaultAuditConfig {
                enabled: true,
                sink: "file".to_string(),
                file_path: Some(audit_path),
                fail_closed: true,
            });

        let mut data = Map::new();
        data.insert("value".to_string(), Value::String("v".to_string()));
        let err = vault
            .write_secret("ssh_server_key", Some(data))
            .await
            .expect_err("fail-closed audit write failure should fail the operation");
        assert!(err.to_string().contains("audit record write failed"));
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn audit_file_sink_fail_open_allows_operation_when_unwritable() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let audit_path = temp_dir.path().join("missing-dir").join("audit.jsonl");
        let vault_storage = test_vault_storage(temp_dir.path()).await;
        let vault = VaultCore::config(vault_storage, key_path)
            .await
            .expect("vault core should initialize")
            .with_audit_config(VaultAuditConfig {
                enabled: true,
                sink: "file".to_string(),
                file_path: Some(audit_path),
                fail_closed: false,
            });

        let mut data = Map::new();
        data.insert("value".to_string(), Value::String("v".to_string()));
        // Fail-open: the audit write fails but the secret operation still succeeds.
        vault
            .write_secret("ssh_server_key", Some(data))
            .await
            .expect("fail-open audit failure must not block the operation");
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_config_secret_acl_is_not_granted_to_generic_token() {
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let vault_storage = test_vault_storage(temp_dir.path()).await;
        let vault_core = VaultCore::config(vault_storage, key_path)
            .await
            .expect("vault core should initialize");

        let config_secret_path = "config/prod/mail/password";
        let config_vault_path = "secret/config/prod/mail/password";
        let generic_secret_path = "generic/test_key";
        let generic_vault_path = "secret/generic/test_key";
        let secret_data = serde_json::json!({"value": "test"})
            .as_object()
            .expect("test secret should be an object")
            .clone();

        vault_core
            .write_secret(config_secret_path, Some(secret_data.clone()))
            .await
            .expect("config token should write config secret");
        vault_core
            .write_secret(generic_secret_path, Some(secret_data))
            .await
            .expect("generic token should write generic secret");

        vault_core
            .rvault
            .read(
                Some(vault_core.runtime_tokens.config.clone()),
                config_vault_path,
            )
            .await
            .expect("config token should read config secret");
        vault_core
            .rvault
            .read(
                Some(vault_core.runtime_tokens.generic.clone()),
                generic_vault_path,
            )
            .await
            .expect("generic token should read generic secret");

        vault_core
            .rvault
            .read(
                Some(vault_core.runtime_tokens.generic.clone()),
                config_vault_path,
            )
            .await
            .expect_err("generic token must not read config secrets");
        vault_core
            .rvault
            .read(
                Some(vault_core.runtime_tokens.config.clone()),
                generic_vault_path,
            )
            .await
            .expect_err("config token must not read generic secrets");
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_vault_core_from_database_config_does_not_need_full_storage() {
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let (db_config, _db_schema) = test_db_config(temp_dir.path()).await;
        let key_path = temp_dir.path().join(CORE_KEY_FILE);

        let vault_core = VaultCore::from_database_config(&db_config, key_path)
            .await
            .expect("vault core should initialize from DB-only bootstrap");

        assert!(vault_core.rvault.core.load().inited().await.unwrap());
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_vault_reset_wipes_storage_and_backups_key_file() {
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let (db_config, _db_schema) = test_db_config(temp_dir.path()).await;
        let key_path = temp_dir.path().join(CORE_KEY_FILE);

        let vault_core = VaultCore::from_database_config(&db_config, key_path.clone())
            .await
            .expect("vault core should initialize");

        let secret_data = serde_json::json!({"value": "reset-me"})
            .as_object()
            .unwrap()
            .clone();
        vault_core
            .write_secret("reset_test_key", Some(secret_data))
            .await
            .expect("secret write should succeed");

        let old_token = vault_core.token().to_string();
        let (reset_vault, backup_path) = VaultCore::reset(&db_config, key_path.clone())
            .await
            .expect("vault reset should succeed");

        assert!(
            reset_vault.rvault.core.load().inited().await.unwrap(),
            "vault should be initialized after reset"
        );
        assert_ne!(
            reset_vault.token(),
            old_token,
            "reset should produce new runtime tokens"
        );
        assert!(
            key_path.exists(),
            "new core key file should be written after reset"
        );
        assert!(
            backup_path.is_some() && backup_path.as_ref().unwrap().exists(),
            "previous core key should be backed up"
        );
        let read_after_reset = reset_vault
            .read_secret("reset_test_key")
            .await
            .expect("read should succeed after reset");
        assert!(
            read_after_reset.is_none(),
            "secret written before reset should be gone"
        );
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_vault_fails_closed_after_key_file_loss() {
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let storage = test_storage(temp_dir.path()).await;

        let vault_core = VaultCore::config(storage.vault_storage(), key_path.clone())
            .await
            .expect("vault core should initialize");

        let secret_data = serde_json::json!({"value": "test"})
            .as_object()
            .unwrap()
            .clone();
        vault_core
            .write_secret("test_key", Some(secret_data))
            .await
            .expect("Failed to write test secret");

        let read_result = vault_core.read_secret("test_key").await;
        assert!(read_result.is_ok());
        assert!(read_result.unwrap().is_some(), "Test secret should exist");

        std::fs::remove_file(&key_path).expect("Failed to delete key file");

        let err = match VaultCore::config(storage.vault_storage(), key_path.clone()).await {
            Ok(_) => panic!("vault should fail closed when initialized storage has no key file"),
            Err(err) => err,
        };
        assert!(matches!(err, VaultError::CoreKeyMissing { .. }));

        let read_result2 = vault_core.read_secret("test_key").await;
        assert!(read_result2.is_ok());
        assert!(
            read_result2.unwrap().is_some(),
            "Existing vault data must not be cleared when key file is missing"
        );
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_secret_name_rejects_full_vault_path() {
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let vault_storage = test_vault_storage(temp_dir.path()).await;
        let vault_core = VaultCore::config(vault_storage, key_path)
            .await
            .expect("vault core should initialize");

        let err = vault_core
            .write_secret("secret/config/prod/mail/password", None)
            .await
            .expect_err("full vault paths must be rejected");
        assert!(err.to_string().contains("invalid vault secret name"));
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_rekey_unseal_shares_rewrites_key_file_without_data_loss() {
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let storage = test_storage(temp_dir.path()).await;
        let vault_core = VaultCore::config(storage.vault_storage(), key_path.clone())
            .await
            .expect("vault core should initialize");

        let secret_data = serde_json::json!({"value": "test"})
            .as_object()
            .unwrap()
            .clone();
        vault_core
            .write_secret("test_key", Some(secret_data.clone()))
            .await
            .expect("secret write should succeed");
        let old_key = std::fs::read(&key_path).expect("old key file should exist");

        vault_core
            .rekey_unseal_shares(&key_path)
            .await
            .expect("rekey should succeed");
        let new_key = std::fs::read(&key_path).expect("new key file should exist");
        assert_ne!(old_key, new_key, "rekey should rewrite key material");

        let reopened = VaultCore::config(storage.vault_storage(), key_path)
            .await
            .expect("new key material should unseal");
        let read_back = reopened
            .read_secret("test_key")
            .await
            .expect("secret read should succeed")
            .expect("secret should still exist");
        assert_eq!(read_back, secret_data);
    }

    #[cfg(unix)]
    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_key_material_permissions_are_restricted() {
        use std::os::unix::fs::PermissionsExt;

        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let key_dir = temp_dir.path().join("vault");
        let key_path = key_dir.join(CORE_KEY_FILE);
        let vault_storage = test_vault_storage(temp_dir.path()).await;
        let _vault_core = VaultCore::config(vault_storage, key_path.clone())
            .await
            .expect("vault core should initialize");

        let dir_mode = std::fs::metadata(&key_dir).unwrap().permissions().mode() & 0o777;
        let file_mode = std::fs::metadata(&key_path).unwrap().permissions().mode() & 0o777;

        assert_eq!(dir_mode, 0o700);
        assert_eq!(file_mode, 0o600);
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_backup_key_creates_key_and_meta_file() {
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let vault_storage = test_vault_storage(temp_dir.path()).await;
        let _vault_core = VaultCore::config(vault_storage, key_path.clone())
            .await
            .expect("vault core should initialize");

        let backup_dir = temp_dir.path().join("backups");
        let backed_up_path =
            VaultCore::backup_key(&key_path, &backup_dir).expect("backup should succeed");

        assert!(backed_up_path.starts_with(&backup_dir));
        assert!(backed_up_path.exists(), "backup key file should exist");
        let meta_filename = format!(
            "{}.meta.json",
            backed_up_path
                .file_name()
                .expect("backup path should have a file name")
                .to_string_lossy()
        );
        let meta_path = backed_up_path.with_file_name(meta_filename);
        assert!(meta_path.exists(), "backup meta file should exist");

        let original = std::fs::read_to_string(&key_path).expect("original key should be readable");
        let copy = std::fs::read_to_string(&backed_up_path).expect("backup key should be readable");
        assert_eq!(
            original, copy,
            "backup should be an exact copy of the key file"
        );

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&backed_up_path)
                .unwrap()
                .permissions()
                .mode()
                & 0o777;
            assert_eq!(
                mode, 0o600,
                "backup key file should be readable only by owner"
            );
        }
    }

    async fn vault_storage_for_config(db_config: &DbConfig) -> VaultStorage {
        use sea_orm::{ConnectOptions, Database};

        let mut opt = ConnectOptions::new(db_config.db_url.clone());
        opt.max_connections(2).min_connections(1);
        let connection = Database::connect(opt)
            .await
            .expect("Failed to connect to test database");
        let connection = Arc::new(connection);
        apply_migrations(&connection, true).await.unwrap();
        VaultStorage {
            base: BaseStorage::new(connection),
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_restore_key_verifies_and_replaces_key_file() {
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let (db_config, _db_schema) = test_db_config(temp_dir.path()).await;
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let vault_storage = vault_storage_for_config(&db_config).await;
        let vault_core = VaultCore::config(vault_storage, key_path.clone())
            .await
            .expect("vault core should initialize");

        let secret_data = serde_json::json!({"value": "test"})
            .as_object()
            .unwrap()
            .clone();
        vault_core
            .write_secret("restore_test_key", Some(secret_data.clone()))
            .await
            .expect("secret write should succeed");

        let backup_file = temp_dir.path().join("core_key.json.bak");
        VaultCore::backup_key(&key_path, &backup_file).expect("backup should succeed");

        // Simulate key file loss.
        std::fs::remove_file(&key_path).expect("key file should be removable");

        let restored_path = VaultCore::restore_key(&backup_file, &key_path, &db_config)
            .await
            .expect("restore should succeed");
        assert_eq!(restored_path, key_path);
        assert!(key_path.exists(), "restored key file should exist");

        let reopened = VaultCore::from_database_config(&db_config, key_path.clone())
            .await
            .expect("restored key should unlock the vault");
        let read_back = reopened
            .read_secret("restore_test_key")
            .await
            .expect("secret read should succeed")
            .expect("secret should still exist after restore");
        assert_eq!(read_back, secret_data);
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn test_restore_key_rejects_backup_that_does_not_unlock_vault() {
        let temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let (db_config, _db_schema) = test_db_config(temp_dir.path()).await;
        let key_path = temp_dir.path().join(CORE_KEY_FILE);
        let vault_storage = vault_storage_for_config(&db_config).await;
        VaultCore::config(vault_storage, key_path.clone())
            .await
            .expect("vault core should initialize");

        // Create an unrelated vault whose key cannot unlock the first vault's storage.
        let other_temp_dir = tempfile::tempdir().expect("Failed to create temporary directory");
        let other_key_path = other_temp_dir.path().join(CORE_KEY_FILE);
        let other_vault_storage = test_vault_storage(other_temp_dir.path()).await;
        VaultCore::config(other_vault_storage, other_key_path.clone())
            .await
            .expect("other vault core should initialize");

        let err = VaultCore::restore_key(&other_key_path, &key_path, &db_config)
            .await
            .expect_err("restore with a mismatched key should fail");
        assert!(
            err.to_string().contains("unseal") || err.to_string().contains("core key"),
            "error should relate to unseal/key verification: {err}"
        );
        // Original key file must remain untouched.
        assert!(
            key_path.exists(),
            "original key file should not be removed on failed restore"
        );
    }

    #[tokio::test]
    async fn create_once_seam_preserves_legacy_writes() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let connection = Arc::new(test_db_connection(temp.path()).await);
        apply_migrations(&connection, true)
            .await
            .expect("apply migrations");
        let key_path = temp.path().join("core_key.json");
        let vault = VaultCore::from_database_connection(connection.clone(), key_path.clone())
            .await
            .expect("bootstrap vault");

        // AC-1: Applied -> Conflict -> propagated SQL error.
        assert_eq!(
            vault
                .claim_create_once("ox31/test-fence")
                .await
                .expect("first claim"),
            CreateOnceFence::Applied
        );
        assert_eq!(
            vault
                .claim_create_once("ox31/test-fence")
                .await
                .expect("second claim"),
            CreateOnceFence::Conflict
        );

        // Readonly handle refuses claims before touching storage.
        let readonly = VaultCore::open_readonly(
            VaultStorage {
                base: BaseStorage::new(connection.clone()),
            },
            key_path,
        )
        .await
        .expect("open readonly");
        assert!(
            readonly.claim_create_once("ox31/readonly").await.is_err(),
            "readonly VaultCore must reject claim_create_once"
        );

        // AC-2: generic write_secret keeps last-writer-wins behavior without ciphertext CAS.
        let mut v1 = Map::new();
        v1.insert("k".to_string(), Value::String("first".to_string()));
        vault
            .write_secret("ox31/generic", Some(v1))
            .await
            .expect("write v1");
        let mut v2 = Map::new();
        v2.insert("k".to_string(), Value::String("second".to_string()));
        vault
            .write_secret("ox31/generic", Some(v2))
            .await
            .expect("overwrite v2");
        let loaded = vault
            .read_secret("ox31/generic")
            .await
            .expect("read")
            .expect("present");
        assert_eq!(loaded.get("k").and_then(Value::as_str), Some("second"));

        // Propagate SQL errors when the fence table is missing.
        use sea_orm::ConnectionTrait;
        connection
            .execute_unprepared("DROP TABLE vault_create_once")
            .await
            .expect("drop fence table");
        assert!(
            vault.claim_create_once("ox31/sql-err").await.is_err(),
            "missing fence table must propagate SQL error, not Conflict"
        );
    }

    #[tokio::test]
    async fn reset_clears_create_once_fences() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let (db_config, _schema) = test_db_config(temp.path()).await;
        let key_path = temp.path().join("core_key.json");

        let vault = VaultCore::from_database_config(&db_config, key_path.clone())
            .await
            .expect("initial bootstrap");
        assert_eq!(
            vault
                .claim_create_once("ox13/fence")
                .await
                .expect("initial claim"),
            CreateOnceFence::Applied
        );
        assert_eq!(
            vault
                .claim_create_once("ox13/fence")
                .await
                .expect("duplicate claim"),
            CreateOnceFence::Conflict
        );

        let marker = sibling(&key_path, ".owner");
        fs::write(&marker, b"").unwrap();
        let before = fs::read(&key_path).unwrap();
        assert!(matches!(
            VaultCore::reset(&db_config, key_path.clone()).await,
            Err(VaultError::Reset(_))
        ));
        assert!(fs::read(&key_path).unwrap() == before);
        assert_eq!(
            vault.claim_create_once("ox13/fence").await.unwrap(),
            CreateOnceFence::Conflict
        );
        fs::remove_file(marker).unwrap();

        // First reset clears both vault rows and claim fences and creates backup 1.
        let (vault_after_1, backup_1) = VaultCore::reset(&db_config, key_path.clone())
            .await
            .expect("first reset");
        let backup_1 = backup_1.expect("first reset must produce backup");
        assert!(backup_1.exists(), "backup 1 must exist");
        let backup_1_bytes = std::fs::read(&backup_1).expect("read backup 1");
        assert_eq!(
            vault_after_1
                .claim_create_once("ox13/fence")
                .await
                .expect("claim after first reset"),
            CreateOnceFence::Applied
        );

        // Immediate second reset within the same second must pick a distinct
        // backup path and preserve backup 1 untouched (AC-3).
        let (vault_after_2, backup_2) = VaultCore::reset(&db_config, key_path.clone())
            .await
            .expect("second reset");
        let backup_2 = backup_2.expect("second reset must produce backup");
        assert_ne!(
            backup_1, backup_2,
            "repeated reset must not overwrite existing core key backup"
        );
        assert!(backup_2.exists(), "backup 2 must exist");
        assert_eq!(
            std::fs::read(&backup_1).expect("re-read backup 1"),
            backup_1_bytes,
            "backup 1 contents must stay untouched after second reset"
        );
        assert_eq!(
            vault_after_2
                .claim_create_once("ox13/fence")
                .await
                .expect("claim after second reset"),
            CreateOnceFence::Applied
        );
    }
}

#[cfg(test)]
mod readonly_open {
    //! UN-31: opening a vault without changing it.
    //!
    //! An audit command that reports on the running system's secrets must be able
    //! to say it changed nothing. The normal bootstrap cannot make that promise:
    //! unsealing plants default mounts when the table is absent, rewrites entries
    //! left in an older format, writes the default ACL policies, mints a token
    //! salt, and starts a thread that revokes expired leases and deletes their
    //! records — all before the first read.
    //!
    //! Every test below is written as a pair wherever a pair is meaningful: the
    //! writable open shows the repair really would happen against this exact
    //! storage, and the readonly open shows it does not. A one-sided assertion
    //! would pass just as happily against a fixture where there was nothing to
    //! repair in the first place.

    use std::{
        any::Any,
        collections::BTreeMap,
        sync::{Arc, Mutex},
        time::Duration,
    };

    use async_trait::async_trait;
    use libvault::{
        RustyVault,
        config::Config,
        core::SealConfig,
        errors::RvError,
        modules::auth::AuthModule,
        storage::{Backend, BackendEntry},
    };
    use serde_json::{Map, Value, json};

    use crate::{
        common::errors::{VaultError, VaultResult},
        contract::vault::integration::{
            readonly_backend::{ReadonlyBackend, is_readonly_write_denied},
            vault_core::open_readonly_core,
        },
    };

    /// An in-memory physical backend with the `list` contract the barrier views
    /// expect: immediate children only, directories marked by a trailing `/`.
    ///
    /// `physical::mock::MockBackend` cannot be used — it accepts every write and
    /// returns nothing — and the file backend would put this suite at the mercy of
    /// a temp directory. The semantics here are copied from `physical::file`, which
    /// is the backend `BarrierView::get_keys` was written against.
    ///
    /// Note that `JupiterBackend` does *not* follow that contract: it returns full
    /// keys, recursively (FIX-04). One visible consequence is that the expired-lease
    /// checker restores nothing under Postgres, so the lease test below would be
    /// vacuous against it — the record would survive a readonly open for the wrong
    /// reason. Asserting readonly's guarantee where revocation demonstrably does
    /// happen is the stronger claim, so these tests use the contract semantics.
    #[derive(Default)]
    struct MemoryBackend {
        entries: Mutex<BTreeMap<String, Vec<u8>>>,
    }

    impl MemoryBackend {
        fn snapshot(&self) -> BTreeMap<String, Vec<u8>> {
            self.entries.lock().unwrap().clone()
        }

        fn keys(&self) -> Vec<String> {
            self.entries.lock().unwrap().keys().cloned().collect()
        }

        fn raw_get(&self, key: &str) -> Option<Vec<u8>> {
            self.entries.lock().unwrap().get(key).cloned()
        }

        fn raw_put(&self, key: &str, value: Vec<u8>) {
            self.entries.lock().unwrap().insert(key.to_string(), value);
        }

        fn raw_delete(&self, key: &str) {
            self.entries.lock().unwrap().remove(key);
        }

        fn contains(&self, key: &str) -> bool {
            self.entries.lock().unwrap().contains_key(key)
        }
    }

    #[async_trait]
    impl Backend for MemoryBackend {
        async fn list(&self, prefix: &str) -> Result<Vec<String>, RvError> {
            let entries = self.entries.lock().unwrap();
            let mut names: Vec<String> = Vec::new();
            for key in entries.keys() {
                let Some(rest) = key.strip_prefix(prefix) else {
                    continue;
                };
                let name = match rest.find('/') {
                    Some(idx) => format!("{}/", &rest[..idx]),
                    None => rest.to_string(),
                };
                if !name.is_empty() && !names.contains(&name) {
                    names.push(name);
                }
            }
            names.sort();
            Ok(names)
        }

        async fn get(&self, key: &str) -> Result<Option<BackendEntry>, RvError> {
            Ok(self
                .entries
                .lock()
                .unwrap()
                .get(key)
                .map(|value| BackendEntry {
                    key: key.to_string(),
                    value: value.clone(),
                }))
        }

        async fn put(&self, entry: &BackendEntry) -> Result<(), RvError> {
            self.entries
                .lock()
                .unwrap()
                .insert(entry.key.clone(), entry.value.clone());
            Ok(())
        }

        async fn delete(&self, key: &str) -> Result<(), RvError> {
            self.entries.lock().unwrap().remove(key);
            Ok(())
        }

        async fn lock(&self, _lock_name: &str) -> Result<Box<dyn Any>, RvError> {
            Ok(Box::new(true))
        }
    }

    const SEAL: SealConfig = SealConfig {
        secret_shares: 1,
        secret_threshold: 1,
    };

    fn monitored_config() -> Config {
        // A non-zero interval, so "no monitor was started" is a statement about
        // readonly mode rather than about the configuration.
        Config {
            mounts_monitor_interval: 5,
            ..Default::default()
        }
    }

    /// Initialize a fresh vault over `backend` and return its unseal key.
    async fn init(backend: Arc<MemoryBackend>) -> Vec<u8> {
        let vault = RustyVault::new(backend, Some(&monitored_config())).expect("create vault");
        let result = vault.init(&SEAL).await.expect("init vault");
        result.secret_shares[0].clone()
    }

    /// Open `backend` writably and unseal it — the control arm of every pair below.
    async fn open_writable(backend: Arc<MemoryBackend>, key: &[u8]) -> RustyVault {
        let vault = RustyVault::new(backend, Some(&monitored_config())).expect("create vault");
        assert!(
            vault.unseal(&[key]).await.expect("unseal"),
            "the writable control must actually unseal"
        );
        vault
    }

    /// Open `backend` readonly, through the write-denying wrapper the production
    /// entry point uses.
    async fn open_readonly(
        backend: Arc<MemoryBackend>,
        key: &[u8],
    ) -> Result<(RustyVault, Arc<ReadonlyBackend>), VaultError> {
        let guarded = Arc::new(ReadonlyBackend::new(backend));
        let vault = open_readonly_core(guarded.clone(), Some(&monitored_config()), &[key]).await?;
        Ok((vault, guarded))
    }

    /// Whether this vault's auth module has an expiration manager installed.
    ///
    /// This is how "the expired-lease worker never started" is asserted directly
    /// rather than inferred. There is no flag on `ExpirationManager` recording
    /// whether the checker had been started, and the thread it spawns is detached
    /// with no handle to ask. What the library does have is `AuthModule::init` — the
    /// only
    /// place that starts the worker, the only place that fills this slot, and
    /// nothing else in the library reads it. So an empty slot *is* the statement
    /// that the worker never started, and it is observable on the public API.
    ///
    /// Inferring it from "no revocation was observed" would only ever be a race
    /// with the 200ms tick.
    fn expiration_installed(vault: &RustyVault) -> VaultResult<bool> {
        let core = vault.core.load();
        let auth = core.module_manager.get_module::<AuthModule>("auth").ok_or(
            VaultError::ReadonlyStateIncomplete {
                detail: "auth module",
            },
        )?;
        Ok(auth.expiration.load().is_some())
    }

    /// Every fail-closed path below refuses with the same named condition: the
    /// stored state is missing or in an older format, and readonly mode will not
    /// repair it. `detail` says which piece, and is deliberately not asserted here
    /// — the contract is the refusal, not its wording.
    fn assert_state_incomplete(error: &VaultError) {
        assert!(
            matches!(error, VaultError::ReadonlyStateIncomplete { .. }),
            "expected a named readonly fail-closed, got: {error}"
        );
    }

    fn secret_data(value: &str) -> Option<Map<String, Value>> {
        match json!({ "value": value }) {
            Value::Object(map) => Some(map),
            _ => unreachable!(),
        }
    }

    /// A vault opened readonly serves the secrets a writable open stored.
    ///
    /// Refusing to write is only useful if reading still works; without this the
    /// rest of the suite would be satisfied by a mode that fails at everything.
    #[tokio::test]
    async fn un31_a_readonly_open_reads_what_the_writable_one_stored() {
        let backend = Arc::new(MemoryBackend::default());
        let key = init(backend.clone()).await;

        let writable = open_writable(backend.clone(), &key).await;
        let root = writable
            .core
            .load()
            .module_manager
            .get_module::<AuthModule>("auth")
            .expect("auth module")
            .token_store
            .load()
            .as_ref()
            .expect("token store")
            .root_token()
            .await
            .expect("root token")
            .id;
        writable
            .write(
                Some(root.clone()),
                "secret/un31".to_string(),
                secret_data("kept"),
            )
            .await
            .expect("store a secret");
        drop(writable);

        let (readonly, guarded) = open_readonly(backend.clone(), &key)
            .await
            .expect("readonly open");
        let response = readonly
            .read(Some(root), "secret/un31")
            .await
            .expect("read the secret")
            .expect("a response");
        assert_eq!(
            response.data.expect("data")["value"],
            Value::String("kept".into()),
            "the readonly open must serve the stored secret"
        );
        assert_eq!(
            guarded.denied_writes(),
            0,
            "reading a secret must not have needed a write"
        );
    }

    /// The bootstrap of a readonly open leaves storage byte-for-byte identical.
    ///
    /// This is the whole claim in one assertion: every repair the writable path
    /// performs — mount table, auth mount, default policies, token salt — would
    /// show up here as a changed or added key.
    #[tokio::test]
    async fn un31_a_readonly_open_persists_nothing() {
        let backend = Arc::new(MemoryBackend::default());
        let key = init(backend.clone()).await;
        drop(open_writable(backend.clone(), &key).await);

        let before = backend.snapshot();
        let (_readonly, guarded) = open_readonly(backend.clone(), &key)
            .await
            .expect("readonly open");
        let after = backend.snapshot();

        assert_eq!(
            before.keys().collect::<Vec<_>>(),
            after.keys().collect::<Vec<_>>(),
            "a readonly bootstrap must not add or remove any key"
        );
        assert!(
            before == after,
            "a readonly bootstrap must not rewrite any value either"
        );
        assert_eq!(
            guarded.denied_writes(),
            0,
            "nothing should even have attempted a write — a non-zero count means a \
             path above the backstop still tries, and only the wrapper stops it"
        );
    }

    /// Neither background thread is running after a readonly open.
    ///
    /// The mounts monitor reloads and re-mounts on a timer; the expiration checker
    /// revokes leases and deletes their records. Both are asserted directly rather
    /// than inferred from the absence of an effect, which would only ever be a race
    /// with their tick.
    #[tokio::test]
    async fn un31_a_readonly_open_starts_no_background_worker() {
        let backend = Arc::new(MemoryBackend::default());
        let key = init(backend.clone()).await;

        let writable = open_writable(backend.clone(), &key).await;
        assert!(
            writable.core.load().mounts_monitor.load().is_some(),
            "the control must have a mounts monitor, or the readonly assertion \
             below is about the configuration rather than the mode"
        );
        assert!(
            expiration_installed(&writable).expect("observe the control"),
            "the control must have gone through AuthModule::init, which is the one \
             place that starts the expired-lease checker"
        );
        drop(writable);

        let (readonly, _guarded) = open_readonly(backend.clone(), &key)
            .await
            .expect("readonly open");
        assert!(
            readonly.core.load().mounts_monitor.load().is_none(),
            "a readonly open must not create the mounts monitor, whatever the \
             configured interval says"
        );
        assert!(
            !expiration_installed(&readonly).expect("observe the readonly handle"),
            "a readonly open must not run AuthModule::init, and so must not start \
             the expired-lease checker"
        );
    }

    /// A missing mount table is reported, not invented.
    #[tokio::test]
    async fn un31_a_missing_mount_table_fails_closed() {
        let backend = Arc::new(MemoryBackend::default());
        let key = init(backend.clone()).await;
        drop(open_writable(backend.clone(), &key).await);

        assert!(
            backend.contains("core/mounts"),
            "fixture: the mount table is stored under core/mounts"
        );
        backend.raw_delete("core/mounts");

        let error = open_readonly(backend.clone(), &key)
            .await
            .err()
            .expect("a readonly open of a vault with no mount table must fail");
        assert_state_incomplete(&error);
        assert!(
            !backend.contains("core/mounts"),
            "the failed readonly open must not have planted the default mounts"
        );

        // The control: the writable path really does repair this, so the readonly
        // refusal above is a decision rather than a shared inability.
        drop(open_writable(backend.clone(), &key).await);
        assert!(
            backend.contains("core/mounts"),
            "fixture: the writable open replants the default mount table"
        );
    }

    /// A mount entry left in an older format is reported, not rewritten.
    #[tokio::test]
    async fn un31_an_older_mount_entry_format_fails_closed() {
        let backend = Arc::new(MemoryBackend::default());
        let key = init(backend.clone()).await;

        // Strip the `table` field from every entry, which is exactly what
        // `mount_update` exists to backfill.
        {
            let writable = open_writable(backend.clone(), &key).await;
            let core = writable.core.load();
            let storage = core.barrier.as_storage();
            let entry = storage
                .get("core/mounts")
                .await
                .expect("read the mount table")
                .expect("the mount table exists");
            let mut table: Value = serde_json::from_slice(&entry.value).expect("mount table json");
            for mount in table["entries"]
                .as_object_mut()
                .expect("entries")
                .values_mut()
            {
                mount["table"] = Value::String(String::new());
            }
            storage
                .put(&libvault::storage::StorageEntry {
                    key: "core/mounts".to_string(),
                    value: serde_json::to_vec(&table).expect("serialize"),
                })
                .await
                .expect("write the downgraded mount table");
        }
        let downgraded = backend.raw_get("core/mounts").expect("downgraded table");

        let error = open_readonly(backend.clone(), &key)
            .await
            .err()
            .expect("a readonly open of an older-format mount table must fail");
        assert_state_incomplete(&error);
        assert_eq!(
            backend.raw_get("core/mounts").as_ref(),
            Some(&downgraded),
            "the failed readonly open must have left the stored table untouched"
        );

        drop(open_writable(backend.clone(), &key).await);
        assert_ne!(
            backend.raw_get("core/mounts").as_ref(),
            Some(&downgraded),
            "fixture: the writable open is what rewrites an older-format table"
        );
    }

    /// A deleted built-in ACL policy is not replanted by a readonly open.
    #[tokio::test]
    async fn un31_a_deleted_default_policy_is_not_replanted() {
        let backend = Arc::new(MemoryBackend::default());
        let key = init(backend.clone()).await;
        drop(open_writable(backend.clone(), &key).await);

        let policy_key = backend
            .keys()
            .into_iter()
            .find(|k| k.ends_with("/default") && k.contains("policy"))
            .expect("fixture: the writable open stored a default ACL policy");
        backend.raw_delete(&policy_key);

        let (_readonly, guarded) = open_readonly(backend.clone(), &key)
            .await
            .expect("readonly open");
        assert!(
            !backend.contains(&policy_key),
            "a readonly open must not write the built-in ACL policies back: {policy_key}"
        );
        assert_eq!(guarded.denied_writes(), 0, "nothing should have tried");

        drop(open_writable(backend.clone(), &key).await);
        assert!(
            backend.contains(&policy_key),
            "fixture: the writable open is what replants the built-in policy"
        );
    }

    /// An expired lease is still there after a readonly open.
    ///
    /// The checker thread ticks every 200ms and, for a lease past its expiry,
    /// revokes it and deletes the record. The wait below is generous on purpose:
    /// the point is that the record survives time passing, not that it survives one
    /// scheduling accident.
    #[tokio::test]
    async fn un31_an_expired_lease_survives_a_readonly_open() {
        let backend = Arc::new(MemoryBackend::default());
        let key = init(backend.clone()).await;

        let lease_key = "sys/id/un31lease";
        let lease = json!({
            "lease_id": "un31lease",
            "client_token": "un31-token",
            "path": "un31/lease",
            "data": {},
            "secret": null,
            "auth": null,
            "issue_time": "1970-01-01T00:00:00Z",
            "expire_time": "1970-01-01T00:00:01Z",
            "revoke_err": ""
        });
        write_through_barrier(&backend, &key, lease_key, &lease).await;
        assert!(backend.contains(lease_key), "fixture: the lease is stored");

        let (_readonly, guarded) = open_readonly(backend.clone(), &key)
            .await
            .expect("readonly open");
        tokio::time::sleep(Duration::from_millis(1500)).await;
        assert!(
            backend.contains(lease_key),
            "a readonly open must not revoke an expired lease or delete its record"
        );
        assert_eq!(
            guarded.denied_writes(),
            0,
            "no revocation should even have been attempted"
        );
        drop(_readonly);

        // The control: with the checker running, this same record is revoked.
        let writable = open_writable(backend.clone(), &key).await;
        for _ in 0..40 {
            if !backend.contains(lease_key) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        assert!(
            !backend.contains(lease_key),
            "fixture: a writable open is what revokes the expired lease — if it \
             does not, the readonly assertion above proves nothing"
        );
        drop(writable);
    }

    /// An older-format lease is reported, not silently migrated.
    ///
    /// Restoring a lease stored in the previous shape converts it and writes the
    /// converted entry back. Under a readonly open that write would only be stopped
    /// by the backstop, and the caller would be told "write denied" instead of what
    /// is actually wrong. Older format is a state the readonly mode reports, in the
    /// same terms as an older-format mount table.
    #[tokio::test]
    async fn un31_an_older_format_lease_fails_closed() {
        let backend = Arc::new(MemoryBackend::default());
        let key = init(backend.clone()).await;

        // `data: null` is what distinguishes the older shape: the current
        // `LeaseEntry` requires an object there, the older one allowed none.
        let lease_key = "sys/id/un31old";
        let lease = json!({
            "lease_id": "un31old",
            "client_token": "un31-token",
            "path": "un31/lease",
            "data": null,
            "secret": null,
            "auth": null,
            "issue_time": "1970-01-01T00:00:00Z",
            "expire_time": "2999-01-01T00:00:00Z"
        });
        write_through_barrier(&backend, &key, lease_key, &lease).await;
        let stored = backend.raw_get(lease_key).expect("the lease is stored");

        let error = open_readonly(backend.clone(), &key)
            .await
            .err()
            .expect("a readonly open of an older-format lease must fail");
        assert_state_incomplete(&error);
        assert_eq!(
            backend.raw_get(lease_key).as_ref(),
            Some(&stored),
            "the failed readonly open must have left the stored lease untouched"
        );

        // The control: the writable open is what migrates it, which is exactly the
        // write the readonly refusal above avoids attempting.
        drop(open_writable(backend.clone(), &key).await);
        assert_ne!(
            backend.raw_get(lease_key).as_ref(),
            Some(&stored),
            "fixture: the writable open is what rewrites an older-format lease"
        );
    }

    /// Write a raw value through an unsealed barrier, so the stored bytes are
    /// encrypted exactly as the vault itself would have written them.
    async fn write_through_barrier(
        backend: &Arc<MemoryBackend>,
        key: &[u8],
        storage_key: &str,
        value: &Value,
    ) {
        let writable = open_writable(backend.clone(), key).await;
        let core = writable.core.load();
        core.barrier
            .as_storage()
            .put(&libvault::storage::StorageEntry {
                key: storage_key.to_string(),
                value: serde_json::to_vec(value).expect("serialize"),
            })
            .await
            .expect("seed through the barrier");
    }

    /// The backstop itself: reads pass, writes fail hard and change nothing.
    ///
    /// A denial has to be an error rather than a silent no-op — a swallowed write
    /// leaves the caller believing its state was persisted.
    #[tokio::test]
    async fn un31_the_readonly_backend_denies_put_and_delete() {
        let inner = Arc::new(MemoryBackend::default());
        inner.raw_put("kept", b"value".to_vec());
        let guarded = ReadonlyBackend::new(inner.clone());

        let entry = guarded.get("kept").await.expect("get").expect("present");
        assert_eq!(entry.value, b"value".to_vec(), "reads pass through");
        assert_eq!(
            guarded.list("").await.expect("list"),
            vec!["kept".to_string()],
            "lists pass through"
        );

        let denied_put = guarded
            .put(&BackendEntry {
                key: "kept".to_string(),
                value: b"overwritten".to_vec(),
            })
            .await
            .expect_err("put must fail");
        assert!(
            is_readonly_write_denied(&denied_put),
            "the refusal must name the reason: {denied_put}"
        );
        let denied_delete = guarded.delete("kept").await.expect_err("delete must fail");
        assert!(
            is_readonly_write_denied(&denied_delete),
            "the refusal must name the reason: {denied_delete}"
        );

        assert_eq!(
            inner.raw_get("kept"),
            Some(b"value".to_vec()),
            "the refused writes must not have reached the wrapped backend"
        );
        assert_eq!(
            guarded.denied_writes(),
            2,
            "both refusals are counted, so an operator can see that something tried"
        );
    }

    /// The production entry point, over the real database-backed storage.
    ///
    /// The tests above exercise the core through an in-memory backend; these two
    /// cover the seam an audit command actually calls, where the key file and the
    /// initialized storage have to agree and no runtime credential may be minted.
    mod vault_core {
        use std::sync::Arc;

        use serde_json::{Map, Value};

        use crate::{
            common::errors::VaultError,
            contract::vault::integration::vault_core::{VaultCore, VaultCoreInterface},
            jupiter::{
                migration::apply_migrations,
                storage::{
                    base_storage::{BaseStorage, StorageConnector},
                    vault_storage::VaultStorage,
                },
                tests::test_db_connection,
            },
        };

        #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
        async fn un31_open_readonly_reads_secrets_and_refuses_writes() {
            let temp = tempfile::tempdir().expect("temp dir");
            let connection = Arc::new(test_db_connection(temp.path()).await);
            apply_migrations(&connection, true).await.expect("migrate");
            let key_path = temp.path().join("core_key.json");

            let writable =
                VaultCore::from_database_connection(connection.clone(), key_path.clone())
                    .await
                    .expect("bootstrap the vault");
            let mut data = Map::new();
            data.insert("value".to_string(), Value::String("stored".to_string()));
            writable
                .write_secret("un31/secret", Some(data))
                .await
                .expect("store a secret");
            drop(writable);

            let storage = VaultStorage {
                base: BaseStorage::new(connection.clone()),
            };
            let readonly = VaultCore::open_readonly(storage, key_path)
                .await
                .expect("readonly open");

            assert!(readonly.is_readonly());
            assert_eq!(
                readonly
                    .read_secret("un31/secret")
                    .await
                    .expect("read")
                    .expect("present")["value"],
                Value::String("stored".to_string()),
                "a readonly handle must still read"
            );

            let error = readonly
                .write_secret("un31/secret", Some(Map::new()))
                .await
                .expect_err("a readonly handle must refuse to write");
            assert!(
                error.to_string().contains("opened readonly"),
                "the refusal must name the reason: {error}"
            );
            let error = readonly
                .delete_secret("un31/secret")
                .await
                .expect_err("a readonly handle must refuse to delete");
            assert!(
                error.to_string().contains("opened readonly"),
                "the refusal must name the reason: {error}"
            );

            assert_eq!(
                readonly.denied_writes(),
                Some(0),
                "the refusals must have been caught above the backstop, so the \
                 backstop itself never had to fire"
            );
            assert_eq!(
                readonly
                    .read_secret("un31/secret")
                    .await
                    .expect("read")
                    .expect("present")["value"],
                Value::String("stored".to_string()),
                "the refused write must not have changed the secret"
            );
        }

        #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
        async fn un31_open_readonly_reports_an_uninitialized_vault_instead_of_initializing_it() {
            let temp = tempfile::tempdir().expect("temp dir");
            let connection = Arc::new(test_db_connection(temp.path()).await);
            apply_migrations(&connection, true).await.expect("migrate");
            let key_path = temp.path().join("core_key.json");

            let storage = VaultStorage {
                base: BaseStorage::new(connection.clone()),
            };
            let Err(error) = VaultCore::open_readonly(storage, key_path.clone()).await else {
                panic!("an uninitialized vault must not be opened readonly");
            };
            assert!(
                matches!(error, VaultError::ReadonlyNotInitialized),
                "unexpected error: {error}"
            );
            assert!(
                !key_path.exists(),
                "the failed readonly open must not have written a core key file"
            );

            // The control: the production bootstrap is what initializes, and it is
            // exactly that behaviour the readonly entry point exists to avoid.
            VaultCore::from_database_connection(connection, key_path.clone())
                .await
                .expect("the writable bootstrap initializes");
            assert!(
                key_path.exists(),
                "fixture: the writable path writes the key"
            );
        }

        /// Missing runtime credentials are reported, not minted.
        ///
        /// The writable bootstrap creates whatever runtime token the key file is
        /// short of — writing a policy, issuing a token, and rewriting the key file
        /// on disk. A readonly open cannot do any of that, and quietly proceeding
        /// with an incomplete token set would mean reading secrets under a
        /// credential that does not cover them.
        #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
        async fn un31_open_readonly_reports_incomplete_runtime_credentials() {
            let temp = tempfile::tempdir().expect("temp dir");
            let connection = Arc::new(test_db_connection(temp.path()).await);
            apply_migrations(&connection, true).await.expect("migrate");
            let key_path = temp.path().join("core_key.json");

            drop(
                VaultCore::from_database_connection(connection.clone(), key_path.clone())
                    .await
                    .expect("bootstrap the vault"),
            );

            // Blank one runtime token, exactly as an older key file predating that
            // token would look.
            let mut key: Value =
                serde_json::from_slice(&std::fs::read(&key_path).expect("read key file"))
                    .expect("key file json");
            key["runtime_tokens"]["pki"] = Value::String(String::new());
            let downgraded = serde_json::to_vec_pretty(&key).expect("serialize");
            std::fs::write(&key_path, &downgraded).expect("write key file");

            let storage = VaultStorage {
                base: BaseStorage::new(connection.clone()),
            };
            let Err(error) = VaultCore::open_readonly(storage, key_path.clone()).await else {
                panic!("an incomplete runtime token set must not be opened readonly");
            };
            assert!(
                matches!(error, VaultError::ReadonlyRuntimeTokensIncomplete),
                "unexpected error: {error}"
            );
            assert_eq!(
                std::fs::read(&key_path).expect("read key file"),
                downgraded,
                "the failed readonly open must not have rewritten the key file"
            );

            // The control: the writable bootstrap takes the minting branch for the
            // same key file — it does not refuse at the door, it tries, and here it
            // gets as far as needing the root token that the first bootstrap
            // deliberately revoked. Refusing to open is a decision of the readonly
            // mode, not something both paths do.
            let Err(writable_error) =
                VaultCore::from_database_connection(connection, key_path.clone()).await
            else {
                panic!("fixture: the writable bootstrap cannot mint without a root token");
            };
            assert!(
                matches!(
                    writable_error,
                    VaultError::RootTokenRequiredForRuntimeCredentials
                ),
                "fixture: the writable path is the one that tries to mint: {writable_error}"
            );
        }
    }
}
