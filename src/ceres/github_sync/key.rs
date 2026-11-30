use std::sync::{Arc, Mutex, OnceLock};

use ed25519_dalek::pkcs8::spki::der::pem::LineEnding;
use russh::keys::{Algorithm, PrivateKey};
use serde_json::{Map, Value};

use crate::{
    common::errors::MegaError,
    config::{GithubSyncConfig, secret::SecretRef, validate::parse_secret_ref_for_field},
    contract::vault::integration::vault_core::{VaultCore, VaultCoreInterface, with_audit_caller},
    jupiter::redis::{ConnectionManager, lock::RedLock},
};

const FIELD: &str = "github_sync.ssh_key_ref";
const INIT_LOCK_KEY: &str = "mega2:github_sync:ssh_key:init";
const INIT_LOCK_TTL_MS: u64 = 30_000;

const PUBLIC_KEY_COMMENT: &str = "mega2-github-sync";

/// Process-local hold for the GitHub-sync SSH private key (plan-20260916 GS-05).
#[derive(Clone)]
pub struct GithubSyncKey {
    inner: PrivateKey,
}

impl std::fmt::Debug for GithubSyncKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("GithubSyncKey")
            .field("algorithm", &"Ed25519")
            .finish_non_exhaustive()
    }
}

impl GithubSyncKey {
    fn from_openssh(openssh: &str) -> Result<Self, MegaError> {
        let inner = PrivateKey::from_openssh(openssh).map_err(|_| {
            MegaError::Other(
                "github_sync ssh key is not a valid OpenSSH Ed25519 private key".to_string(),
            )
        })?;
        if inner.algorithm() != Algorithm::Ed25519 {
            return Err(MegaError::Other(
                "github_sync ssh key is not a valid OpenSSH Ed25519 private key".to_string(),
            ));
        }
        Ok(Self { inner })
    }

    pub fn public_openssh(&self) -> Result<String, MegaError> {
        let encoded = self.inner.public_key().to_openssh().map_err(|_| {
            MegaError::Other("github_sync ssh public key could not be encoded".to_string())
        })?;
        let encoded = encoded.trim();
        if encoded.ends_with(PUBLIC_KEY_COMMENT) {
            Ok(encoded.to_string())
        } else {
            Ok(format!("{encoded} {PUBLIC_KEY_COMMENT}"))
        }
    }

    pub(crate) fn private_key(&self) -> &PrivateKey {
        &self.inner
    }

    pub(crate) fn algorithm(&self) -> Algorithm {
        self.inner.algorithm()
    }

    #[cfg(test)]
    pub(crate) fn from_private_key_for_test(inner: PrivateKey) -> Self {
        Self { inner }
    }
}

fn log_generated(key: &GithubSyncKey) -> Result<(), MegaError> {
    let public_key = key.public_openssh()?;
    tracing::info!(
        event = "github_sync_ssh_key_generated",
        public_key = %public_key,
        "github_sync ssh key 生成; add this public key to the GitHub machine account"
    );
    Ok(())
}

fn log_loaded(key: &GithubSyncKey) -> Result<(), MegaError> {
    let public_key = key.public_openssh()?;
    tracing::info!(
        event = "github_sync_ssh_key_loaded",
        public_key = %public_key,
        "github_sync ssh key 载入"
    );
    Ok(())
}

fn holder() -> &'static Mutex<Option<GithubSyncKey>> {
    static HOLDER: OnceLock<Mutex<Option<GithubSyncKey>>> = OnceLock::new();
    HOLDER.get_or_init(|| Mutex::new(None))
}

fn install(key: GithubSyncKey) -> GithubSyncKey {
    *holder().lock().expect("github_sync key holder") = Some(key.clone());
    key
}

pub fn held() -> Option<GithubSyncKey> {
    holder().lock().expect("github_sync key holder").clone()
}

pub(crate) fn install_openssh_for_it(openssh: &str) -> Result<GithubSyncKey, MegaError> {
    Ok(install(GithubSyncKey::from_openssh(openssh)?))
}

pub(crate) fn install_key_for_it(key: GithubSyncKey) -> GithubSyncKey {
    install(key)
}

pub(crate) fn clear_held_for_it() {
    *holder().lock().expect("github_sync key holder") = None;
}

#[cfg(test)]
pub(crate) static HOLDER_TEST_SERIAL: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

#[cfg(test)]
fn clear_held() {
    clear_held_for_it();
}

#[cfg(test)]
fn last_generated_openssh() -> &'static Mutex<Option<String>> {
    static LAST: OnceLock<Mutex<Option<String>>> = OnceLock::new();
    LAST.get_or_init(|| Mutex::new(None))
}

#[cfg(test)]
fn remember_generated_openssh(openssh: &str) {
    *last_generated_openssh()
        .lock()
        .expect("last generated openssh") = Some(openssh.to_string());
}

#[cfg(test)]
fn take_generated_openssh() -> Option<String> {
    last_generated_openssh()
        .lock()
        .expect("last generated openssh")
        .take()
}

/// Load or generate the GitHub-sync Ed25519 key and install the process hold.
///
/// First generation is mutually excluded across replicas with a RedLock; the
/// vault value is re-read inside the lock so concurrent initializers converge
/// on the single winner's key (plan-20260916 GS-16).
pub async fn ensure(
    config: &GithubSyncConfig,
    vault: &VaultCore,
    redis: ConnectionManager,
) -> Result<Option<GithubSyncKey>, MegaError> {
    with_audit_caller("startup:github-sync", ensure_inner(config, vault, redis)).await
}

fn corrupt_key_error() -> MegaError {
    MegaError::Other("github_sync ssh key is not a valid OpenSSH Ed25519 private key".to_string())
}

async fn load_existing(
    vault: &VaultCore,
    secret_ref: &SecretRef,
) -> Result<Option<GithubSyncKey>, MegaError> {
    let existing = vault.read_secret(secret_ref.secret_name()).await?;
    let Some(data) = existing.as_ref() else {
        return Ok(None);
    };
    let Some(value) = data.get(secret_ref.field()) else {
        return Ok(None);
    };
    let Some(openssh) = value.as_str() else {
        return Err(corrupt_key_error());
    };
    Ok(Some(GithubSyncKey::from_openssh(openssh)?))
}

async fn generate_and_store(
    vault: &VaultCore,
    secret_ref: &SecretRef,
) -> Result<GithubSyncKey, MegaError> {
    let generated = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).map_err(|_| {
        MegaError::Other("github_sync failed to generate Ed25519 ssh key".to_string())
    })?;
    if generated.algorithm() != Algorithm::Ed25519 {
        return Err(MegaError::Other(
            "github_sync failed to generate Ed25519 ssh key".to_string(),
        ));
    }
    let encoded = generated.to_openssh(LineEnding::LF).map_err(|_| {
        MegaError::Other("github_sync failed to encode Ed25519 ssh key as OpenSSH".to_string())
    })?;
    #[cfg(test)]
    remember_generated_openssh(encoded.as_str());
    let mut data = Map::new();
    data.insert(
        secret_ref.field().to_string(),
        Value::String(encoded.as_str().to_string()),
    );
    vault
        .write_secret(secret_ref.secret_name(), Some(data))
        .await?;
    Ok(install(GithubSyncKey { inner: generated }))
}

async fn ensure_inner(
    config: &GithubSyncConfig,
    vault: &VaultCore,
    redis: ConnectionManager,
) -> Result<Option<GithubSyncKey>, MegaError> {
    if !config.enabled {
        return Ok(None);
    }

    let secret_ref = parse_secret_ref_for_field(FIELD, &config.ssh_key_ref)?;
    if let Some(key) = load_existing(vault, &secret_ref).await? {
        let key = install(key);
        log_loaded(&key)?;
        return Ok(Some(key));
    }

    let lock = Arc::new(RedLock::new(redis, INIT_LOCK_KEY, INIT_LOCK_TTL_MS));
    let guard = lock.lock().await?;
    let result: Result<GithubSyncKey, MegaError> = async {
        if let Some(key) = load_existing(vault, &secret_ref).await? {
            let key = install(key);
            log_loaded(&key)?;
            return Ok(key);
        }

        // Acquire the SQL create-once fence on the resolved physical secret name
        // (shared across different `#field` aliases; Q8 / OX-07).
        match vault.claim_create_once(secret_ref.secret_name()).await? {
            crate::jupiter::storage::vault_storage::CreateOnceFence::Applied => {
                let key = generate_and_store(vault, &secret_ref).await?;
                log_generated(&key)?;
                Ok(key)
            }
            crate::jupiter::storage::vault_storage::CreateOnceFence::Conflict => {
                match load_existing(vault, &secret_ref).await? {
                    Some(key) => {
                        let key = install(key);
                        log_loaded(&key)?;
                        Ok(key)
                    }
                    None => Err(MegaError::Other(format!(
                        "github_sync ssh key create-once fence '{}' already exists but the secret \
                         field is missing; stop all replicas and run targeted repair for this \
                         secret and fence before single-replica startup",
                        secret_ref.secret_name()
                    ))),
                }
            }
        }
    }
    .await;
    let unlock_result = guard.unlock().await;
    let key = result?;
    unlock_result?;
    Ok(Some(key))
}

#[cfg(test)]
mod tests {
    use super::{HOLDER_TEST_SERIAL as TEST_SERIAL, *};
    use crate::{
        contract::vault::integration::vault_core::VaultCore,
        jupiter::storage::{
            base_storage::{BaseStorage, StorageConnector},
            vault_storage::VaultStorage,
        },
    };

    const KEY_REF: &str = "vault://secret/config/example/github_sync/ssh_key#value";
    const SECRET_NAME: &str = "config/example/github_sync/ssh_key";

    fn enabled_config() -> GithubSyncConfig {
        GithubSyncConfig {
            enabled: true,
            ssh_key_ref: KEY_REF.to_string(),
            ..GithubSyncConfig::default()
        }
    }

    fn disabled_config() -> GithubSyncConfig {
        GithubSyncConfig {
            enabled: false,
            ssh_key_ref: KEY_REF.to_string(),
            ..GithubSyncConfig::default()
        }
    }

    async fn test_vault() -> (
        tempfile::TempDir,
        VaultCore,
        crate::jupiter::tests::TestSchemaGuard,
    ) {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let (db_config, schema) = crate::jupiter::tests::test_db_config(temp_dir.path()).await;
        let vault =
            VaultCore::from_database_config(&db_config, temp_dir.path().join("core_key.json"))
                .await
                .expect("vault");
        (temp_dir, vault, schema)
    }

    async fn test_readonly_vault() -> (
        tempfile::TempDir,
        VaultCore,
        crate::jupiter::tests::TestSchemaGuard,
    ) {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let (db_config, schema) = crate::jupiter::tests::test_db_config(temp_dir.path()).await;
        let key_path = temp_dir.path().join("core_key.json");
        let _writable = VaultCore::from_database_config(&db_config, key_path.clone())
            .await
            .expect("writable vault");
        let connection = crate::jupiter::storage::init::database_connection(&db_config)
            .await
            .expect("readonly db");
        let storage = VaultStorage {
            base: BaseStorage::new(std::sync::Arc::new(connection)),
        };
        let vault = VaultCore::open_readonly(storage, key_path)
            .await
            .expect("readonly vault");
        (temp_dir, vault, schema)
    }

    async fn test_redis() -> ConnectionManager {
        crate::jupiter::tests::test_redis_manager().await
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn ensure_initializes_once_and_reloads() {
        let _serial = TEST_SERIAL.lock().await;
        clear_held();
        let (_temp, vault, _schema) = test_vault().await;
        let redis = test_redis().await;

        let first = ensure(&enabled_config(), &vault, redis.clone())
            .await
            .expect("generate")
            .expect("enabled hold");
        let first_pub = first.public_openssh().expect("public");
        assert!(first_pub.starts_with("ssh-ed25519 "), "{first_pub}");
        let stored = vault
            .read_secret(SECRET_NAME)
            .await
            .expect("read")
            .expect("written");
        let stored_openssh = stored
            .get("value")
            .and_then(|value| value.as_str())
            .expect("field")
            .to_string();
        assert!(
            stored_openssh.contains("BEGIN OPENSSH PRIVATE KEY"),
            "vault must store OpenSSH private key"
        );
        assert_eq!(
            held()
                .expect("holder")
                .public_openssh()
                .expect("holder public"),
            first_pub
        );

        let second = ensure(&enabled_config(), &vault, redis)
            .await
            .expect("reload")
            .expect("enabled hold");
        assert_eq!(second.public_openssh().expect("public"), first_pub);
        let stored_again = vault
            .read_secret(SECRET_NAME)
            .await
            .expect("reread")
            .expect("still present");
        assert_eq!(stored, stored_again, "load path must not overwrite vault");
        assert_eq!(
            held()
                .expect("holder after reload")
                .public_openssh()
                .expect("holder public"),
            first_pub
        );
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn disabled_does_not_generate_or_write() {
        let _serial = TEST_SERIAL.lock().await;
        clear_held();
        let (_temp, vault, _schema) = test_vault().await;

        let mut marker = Map::new();
        marker.insert("value".to_string(), Value::String("leave-me".to_string()));
        vault
            .write_secret(SECRET_NAME, Some(marker))
            .await
            .expect("seed");

        let redis = test_redis().await;
        let result = ensure(&disabled_config(), &vault, redis)
            .await
            .expect("disabled is a no-op");
        assert!(result.is_none());
        assert!(held().is_none());
        let stored = vault
            .read_secret(SECRET_NAME)
            .await
            .expect("read")
            .expect("untouched");
        assert_eq!(
            stored.get("value").and_then(|value| value.as_str()),
            Some("leave-me")
        );
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn claim_create_once_single_key() {
        let _serial = TEST_SERIAL.lock().await;
        clear_held();
        let (_temp, vault, _schema) = test_vault().await;
        let redis = test_redis().await;

        // AC-1/AC-2/AC-3/AC-4: concurrent replicas converge on a single key;
        // loser reads winner's key without overwriting vault.
        let left = {
            let config = enabled_config();
            let vault = vault.clone();
            let redis = redis.clone();
            tokio::spawn(async move { ensure(&config, &vault, redis).await })
        };
        let right = {
            let config = enabled_config();
            let vault = vault.clone();
            let redis = redis.clone();
            tokio::spawn(async move { ensure(&config, &vault, redis).await })
        };
        let left_pub = left
            .await
            .expect("left join")
            .expect("left ensure")
            .expect("left key")
            .public_openssh()
            .expect("left pub");
        let right_pub = right
            .await
            .expect("right join")
            .expect("right ensure")
            .expect("right key")
            .public_openssh()
            .expect("right pub");
        assert_eq!(left_pub, right_pub);

        let stored_before = vault
            .read_secret(SECRET_NAME)
            .await
            .expect("read secret")
            .expect("stored secret");

        // Different `#field` alias pointing to the same physical secret_name shares
        // the same create-once fence (Conflict -> fails closed without overwriting).
        let mut alt_field_config = enabled_config();
        alt_field_config.ssh_key_ref =
            "vault://secret/config/example/github_sync/ssh_key#alt_field".to_string();
        clear_held();
        let alt_err = ensure(&alt_field_config, &vault, redis).await.expect_err(
            "different #field on already-claimed secret_name must share fence and fail closed",
        );
        assert!(
            alt_err.to_string().contains(SECRET_NAME),
            "error should name physical secret: {alt_err}"
        );
        let stored_after = vault
            .read_secret(SECRET_NAME)
            .await
            .expect("re-read secret")
            .expect("stored secret untouched");
        assert_eq!(
            stored_before, stored_after,
            "AC-4: Conflict loser must never overwrite vault secret"
        );
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn claimed_missing_secret_fails_closed() {
        use crate::jupiter::storage::vault_storage::CreateOnceFence;

        let _serial = TEST_SERIAL.lock().await;
        clear_held();
        let (_temp, vault, _schema) = test_vault().await;
        let redis = test_redis().await;

        assert_eq!(
            vault
                .claim_create_once(SECRET_NAME)
                .await
                .expect("seed fence"),
            CreateOnceFence::Applied
        );

        // AC-5: existing fence + missing secret -> immediate fail-closed, no write, no process hold.
        let err = ensure(&enabled_config(), &vault, redis)
            .await
            .expect_err("claimed missing secret must fail closed");
        assert!(
            err.to_string().contains(SECRET_NAME),
            "error must reference fence logical_name: {err}"
        );
        assert!(
            vault
                .read_secret(SECRET_NAME)
                .await
                .expect("read secret")
                .is_none(),
            "failed ensure must not write any secret"
        );
        assert!(
            held().is_none(),
            "failed ensure must not install a process key"
        );
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn delete_then_claim_fails_closed_until_targeted_repair() {
        use sea_orm::{EntityTrait, QueryOrder};

        let _serial = TEST_SERIAL.lock().await;
        clear_held();
        let (_temp, vault, _schema) = test_vault().await;
        let redis = test_redis().await;

        // Seed server-signing keys (initial + rotated) so historical keys/index exist.
        let signing_v1 = vault
            .ensure_server_signing_key(redis.clone())
            .await
            .expect("init server signing key");
        let signing_v2 = vault
            .rotate_server_signing_key(redis.clone())
            .await
            .expect("rotate server signing key");
        assert_ne!(signing_v1.key_id, signing_v2.key_id);

        let snapshot_server_signing = |vault: VaultCore| async move {
            let rows = crate::callisto::vault::Entity::find()
                .order_by_asc(crate::callisto::vault::Column::Key)
                .all(vault.vault_storage().get_connection())
                .await
                .expect("read vault rows")
                .into_iter()
                .filter(|r| r.key.contains("server-signing"))
                .map(|r| (r.key, r.value))
                .collect::<Vec<_>>();
            let pub_keys = vault
                .list_server_signing_public_keys()
                .await
                .expect("list server signing public keys")
                .into_iter()
                .map(|k| k.key_id)
                .collect::<Vec<_>>();
            (rows, pub_keys)
        };

        let first = ensure(&enabled_config(), &vault, redis.clone())
            .await
            .expect("generate")
            .expect("hold");
        let first_pub = first.public_openssh().expect("public");

        let signing_before = snapshot_server_signing(vault.clone()).await;
        assert_eq!(
            signing_before.1,
            vec![signing_v1.key_id.clone(), signing_v2.key_id.clone()]
        );

        // Delete ONLY the SSH secret while keeping its create-once fence -> ensure fails closed.
        vault
            .delete_secret(SECRET_NAME)
            .await
            .expect("delete ssh secret");
        clear_held();
        assert!(
            ensure(&enabled_config(), &vault, redis.clone())
                .await
                .is_err(),
            "deleting secret without removing fence must fail closed"
        );
        assert!(held().is_none());

        // AC-6: targeted OX-32 repair removes ONLY this SSH secret's fence (secret already deleted).
        let removed_fences = vault
            .vault_storage()
            .delete_create_once(SECRET_NAME)
            .await
            .expect("targeted fence delete");
        assert_eq!(removed_fences, 1);

        // AC-7: single-replica startup regenerates a new SSH key with a different public key.
        let second = ensure(&enabled_config(), &vault, redis)
            .await
            .expect("regenerate after targeted repair")
            .expect("hold");
        let second_pub = second.public_openssh().expect("public");
        assert_ne!(first_pub, second_pub);
        assert!(second_pub.starts_with("ssh-ed25519 "), "{second_pub}");

        // AC-8: full server-signing vault namespace snapshot (including historical keys/* and index)
        // is byte-for-byte identical before and after targeted repair.
        let signing_after = snapshot_server_signing(vault).await;
        assert_eq!(signing_before, signing_after);
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn concurrent_bootstrap_converges() {
        let _serial = TEST_SERIAL.lock().await;
        clear_held();
        let (_temp, vault, _schema) = test_vault().await;
        let redis = test_redis().await;

        let left = {
            let config = enabled_config();
            let vault = vault.clone();
            let redis = redis.clone();
            tokio::spawn(async move { ensure(&config, &vault, redis).await })
        };
        let right = {
            let config = enabled_config();
            let vault = vault.clone();
            tokio::spawn(async move { ensure(&config, &vault, redis).await })
        };
        let left = left.await.expect("left join").expect("left ensure");
        let right = right.await.expect("right join").expect("right ensure");
        let left_pub = left.expect("left hold").public_openssh().expect("left pub");
        let right_pub = right
            .expect("right hold")
            .public_openssh()
            .expect("right pub");
        assert_eq!(left_pub, right_pub);
        assert!(left_pub.starts_with("ssh-ed25519 "), "{left_pub}");
        let stored = vault
            .read_secret(SECRET_NAME)
            .await
            .expect("read")
            .expect("written");
        let stored_key = GithubSyncKey::from_openssh(
            stored
                .get("value")
                .and_then(|value| value.as_str())
                .expect("field"),
        )
        .expect("stored openssh");
        assert_eq!(stored_key.public_openssh().expect("stored pub"), left_pub);
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn fails_closed_on_vault_error_and_corrupt_value() {
        let _serial = TEST_SERIAL.lock().await;
        clear_held();
        let redis = test_redis().await;

        let (_temp, vault, _schema) = test_vault().await;
        let mut corrupt = Map::new();
        corrupt.insert("value".to_string(), Value::String("not-a-key".to_string()));
        vault
            .write_secret(SECRET_NAME, Some(corrupt))
            .await
            .expect("seed corrupt");
        assert!(
            ensure(&enabled_config(), &vault, redis.clone())
                .await
                .is_err(),
            "corrupt vault value must fail closed"
        );
        assert!(held().is_none(), "corrupt value must not install a hold");
        let stored = vault
            .read_secret(SECRET_NAME)
            .await
            .expect("reread")
            .expect("still present");
        assert_eq!(
            stored.get("value").and_then(|value| value.as_str()),
            Some("not-a-key"),
            "corrupt value must not be overwritten"
        );

        clear_held();
        let (_temp_ro, readonly, _schema_ro) = test_readonly_vault().await;
        assert!(
            ensure(&enabled_config(), &readonly, redis).await.is_err(),
            "unwritable vault must fail closed"
        );
        assert!(
            held().is_none(),
            "vault error must not install an empty hold"
        );
    }

    struct LogCapture {
        buf: std::sync::Arc<std::sync::Mutex<Vec<u8>>>,
        _guard: tracing::subscriber::DefaultGuard,
    }

    impl LogCapture {
        fn start() -> Self {
            use std::{
                io::Write,
                sync::{Arc, Mutex},
            };

            use tracing_subscriber::fmt::MakeWriter;

            #[derive(Clone)]
            struct Buf(Arc<Mutex<Vec<u8>>>);
            impl Write for Buf {
                fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
                    self.0.lock().expect("log buffer").extend_from_slice(buf);
                    Ok(buf.len())
                }
                fn flush(&mut self) -> std::io::Result<()> {
                    Ok(())
                }
            }
            impl MakeWriter<'_> for Buf {
                type Writer = Buf;
                fn make_writer(&self) -> Self::Writer {
                    self.clone()
                }
            }

            let buf = Arc::new(Mutex::new(Vec::new()));
            let subscriber = tracing_subscriber::fmt()
                .with_writer(Buf(buf.clone()))
                .with_ansi(false)
                .with_max_level(tracing::Level::DEBUG)
                .finish();
            Self {
                buf,
                _guard: tracing::subscriber::set_default(subscriber),
            }
        }

        fn finish(self) -> String {
            let Self { buf, _guard } = self;
            drop(_guard);
            String::from_utf8(buf.lock().expect("log buffer").clone()).expect("utf8")
        }
    }

    fn private_material_fragments(openssh: &str) -> Vec<String> {
        let lines: Vec<&str> = openssh
            .lines()
            .filter(|line| !line.starts_with('-') && !line.is_empty())
            .collect();
        let joined: String = lines.concat();
        let mut frags = vec![openssh.to_string(), joined.clone()];
        frags.extend(lines.into_iter().map(str::to_string));
        let hexed: Vec<String> = frags
            .iter()
            .map(|frag| frag.bytes().map(|b| format!("{b:02x}")).collect())
            .collect();
        frags.extend(hexed);
        frags
    }

    fn assert_detector_sees_pem(openssh: &str) {
        let leaked = format!("leaked\n{openssh}\n");
        assert!(
            private_material_fragments(openssh)
                .iter()
                .any(|frag| leaked.contains(frag)),
            "leak detector must catch a multiline PEM disclosure"
        );
    }

    fn assert_no_private_material(haystack: &str, openssh: &str) {
        for frag in private_material_fragments(openssh) {
            assert!(
                !haystack.contains(&frag),
                "private-key material leaked ({frag}): {haystack}"
            );
        }
    }

    #[tokio::test(flavor = "current_thread")]
    async fn logs_generated_branch() {
        let _serial = TEST_SERIAL.lock().await;
        clear_held();
        let (_temp, vault, _schema) = test_vault().await;
        let redis = test_redis().await;

        let capture = LogCapture::start();
        let key = ensure(&enabled_config(), &vault, redis)
            .await
            .expect("generate")
            .expect("hold");
        let logs = capture.finish();
        let public = key.public_openssh().expect("public");
        assert!(
            logs.contains("github_sync_ssh_key_generated") && logs.contains("生成"),
            "generate marker missing: {logs}"
        );
        assert!(
            logs.contains(&public)
                && public.starts_with("ssh-ed25519 ")
                && public.ends_with(PUBLIC_KEY_COMMENT),
            "paste-ready public key missing: public={public} logs={logs}"
        );
        assert!(
            logs.contains("GitHub machine account"),
            "operator hint missing: {logs}"
        );
    }

    #[tokio::test(flavor = "current_thread")]
    async fn logs_loaded_branch_same_public_key() {
        let _serial = TEST_SERIAL.lock().await;
        clear_held();
        let (_temp, vault, _schema) = test_vault().await;
        let redis = test_redis().await;

        let generated = ensure(&enabled_config(), &vault, redis.clone())
            .await
            .expect("generate")
            .expect("hold");
        let generated_pub = generated.public_openssh().expect("generated public");
        clear_held();

        let capture = LogCapture::start();
        let loaded = ensure(&enabled_config(), &vault, redis)
            .await
            .expect("load")
            .expect("hold");
        let logs = capture.finish();
        let loaded_pub = loaded.public_openssh().expect("loaded public");
        assert_eq!(loaded_pub, generated_pub);
        assert!(
            logs.contains("github_sync_ssh_key_loaded") && logs.contains("载入"),
            "load marker missing: {logs}"
        );
        assert!(
            logs.contains(&loaded_pub),
            "loaded public key missing: {logs}"
        );
        assert!(
            !logs.contains("github_sync_ssh_key_generated"),
            "load path must not log generate: {logs}"
        );
    }

    #[tokio::test(flavor = "current_thread")]
    async fn private_key_never_leaks() {
        let _serial = TEST_SERIAL.lock().await;
        clear_held();
        let (_temp, vault, _schema) = test_vault().await;
        let redis = test_redis().await;

        let capture = LogCapture::start();
        let key = ensure(&enabled_config(), &vault, redis.clone())
            .await
            .expect("generate")
            .expect("hold");
        let generate_logs = capture.finish();
        let stored = vault
            .read_secret(SECRET_NAME)
            .await
            .expect("read")
            .expect("written");
        let openssh = stored
            .get("value")
            .and_then(|value| value.as_str())
            .expect("field")
            .to_string();
        assert_detector_sees_pem(&openssh);
        assert_no_private_material(&generate_logs, &openssh);
        assert_no_private_material(&format!("{key:?}"), &openssh);

        clear_held();
        let capture = LogCapture::start();
        ensure(&enabled_config(), &vault, redis.clone())
            .await
            .expect("load");
        let load_logs = capture.finish();
        assert_no_private_material(&load_logs, &openssh);

        clear_held();
        let broken = openssh.replacen("AAAA", "!!!!", 1);
        vault
            .write_secret(
                SECRET_NAME,
                Some({
                    let mut corrupt = Map::new();
                    corrupt.insert("value".to_string(), Value::String(broken.clone()));
                    corrupt
                }),
            )
            .await
            .expect("seed corrupt");
        let capture = LogCapture::start();
        let parse_err = ensure(&enabled_config(), &vault, redis.clone())
            .await
            .expect_err("corrupt");
        let parse_logs = capture.finish();
        assert_detector_sees_pem(&broken);
        assert_no_private_material(&parse_err.to_string(), &broken);
        assert_no_private_material(&parse_logs, &broken);
        assert_no_private_material(&format!("{parse_err:?}"), &broken);

        clear_held();
        let _ = take_generated_openssh();
        let (_temp_ro, readonly, _schema_ro) = test_readonly_vault().await;
        let capture = LogCapture::start();
        let claim_ro_err = ensure(&enabled_config(), &readonly, redis)
            .await
            .expect_err("readonly ensure fails at claim");
        let claim_ro_logs = capture.finish();
        assert!(!claim_ro_err.to_string().contains("OPENSSH PRIVATE KEY"));
        assert!(!claim_ro_logs.contains("OPENSSH PRIVATE KEY"));

        // Also exercise the post-generation write failure path directly on readonly vault.
        let secret_ref = parse_secret_ref_for_field(FIELD, KEY_REF).expect("parse secret ref");
        let capture = LogCapture::start();
        let vault_err = generate_and_store(&readonly, &secret_ref)
            .await
            .expect_err("readonly write");
        let vault_logs = capture.finish();
        let generated_on_fail = take_generated_openssh().expect("generated before write fail");
        assert_detector_sees_pem(&generated_on_fail);
        assert_no_private_material(&vault_err.to_string(), &generated_on_fail);
        assert_no_private_material(&vault_logs, &generated_on_fail);
        assert_no_private_material(&format!("{vault_err:?}"), &generated_on_fail);
    }
}
