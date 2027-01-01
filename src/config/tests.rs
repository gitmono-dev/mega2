//! TP-15: `push_policy` / `max_push_commits` / `push_auth` parse, validate,
//! restart-required fields, and DB-backed startup checks ②③⑥.

use super::{
    DEFAULT_MAX_PUSH_COMMITS, GitConfig, GithubSyncBinding, GithubSyncConfig, MonoConfig, PushAuth,
    PushPolicy, PushTokenConfig, StorageEventsConfig, reload::ConfigHandle,
    testing::isolated_config, token_path_authorizes, validate,
};
use crate::{
    callisto::sea_orm_active_enums::PushQueueKindEnum,
    jupiter::{
        service::push_queue_service::EnqueueRequest,
        storage::blob_path_index::BlobPathIndexMode,
        tests::{test_storage, test_storage_with_config},
    },
};

fn trunk_config(base: &std::path::Path) -> super::Config {
    let mut config = isolated_config(base.join("config"));
    config.monorepo.push_policy = PushPolicy::Trunk;
    config.git.push_auth = Some(PushAuth::None);
    config.git.ssh_receive_pack = Some(false);
    config.cedar.enforcement = "off".to_string();
    config
}

fn valid_config() -> super::Config {
    isolated_config(std::env::temp_dir().join("mega2-config-tp15"))
}

#[test]
fn mst2_epoch_defaults_validates_and_reloads() {
    let mut config = valid_config();
    assert_eq!(config.mst2.authorization_epoch, "1");
    let parsed: super::Mst2Config = toml::from_str("enabled = false").unwrap();
    assert_eq!(parsed.authorization_epoch, "1");
    let handle = ConfigHandle::new(config.clone());
    config.mst2.authorization_epoch = "  ".into();
    assert!(
        handle
            .reload(config.clone())
            .unwrap_err()
            .to_string()
            .contains("mst2.authorization_epoch")
    );
    config.mst2.authorization_epoch = "rollout-2".into();
    assert!(
        handle
            .reload(config)
            .unwrap()
            .applied_fields
            .contains(&"mst2.authorization_epoch")
    );
    assert_eq!(
        handle.snapshot().unwrap().mst2.authorization_epoch,
        "rollout-2"
    );
}

#[test]
fn defaults_are_trunk_250_and_omitted_push_auth() {
    assert_eq!(PushPolicy::default(), PushPolicy::Trunk);
    assert_eq!(MonoConfig::default().push_policy, PushPolicy::Trunk);
    // The isolated test fixture opts into review explicitly.
    let config = valid_config();
    assert_eq!(config.monorepo.push_policy, PushPolicy::Review);
    assert_eq!(config.monorepo.max_push_commits, DEFAULT_MAX_PUSH_COMMITS);
    assert_eq!(config.git.push_auth, None);
    assert!(config.git.push_tokens.is_empty());
    config.validate().expect("default sample-equivalent config");
}

#[test]
fn trunk_with_explicit_push_auth_none_validates() {
    let mut config = valid_config();
    config.monorepo.push_policy = PushPolicy::Trunk;
    config.git.push_auth = Some(PushAuth::None);
    config.git.ssh_receive_pack = Some(false);
    config.cedar.enforcement = "off".to_string();
    config
        .validate()
        .expect("trunk + push_auth=none + cedar off");
}

#[test]
fn trunk_plus_cedar_not_off_is_rejected() {
    let mut config = valid_config();
    config.monorepo.push_policy = PushPolicy::Trunk;
    config.git.push_auth = Some(PushAuth::None);
    config.cedar.enforcement = "enforce".to_string();
    let err = config.validate().expect_err("①");
    assert!(err.to_string().contains("cedar.enforcement"), "{}", err);
}

#[test]
fn push_auth_token_requires_trunk() {
    let mut config = valid_config();
    config.git.push_auth = Some(PushAuth::Token);
    config.git.push_tokens = vec![PushTokenConfig {
        name: "ci".into(),
        token: "literal-for-tests".into(),
        paths: None,
    }];
    let err = config.validate().expect_err("④ token ⇒ trunk");
    assert!(err.to_string().contains("push_policy"), "{err}");
}

#[test]
fn storage_only_requires_explicit_ssh_receive_pack_false() {
    let mut config = valid_config();
    config.monorepo.push_policy = PushPolicy::Trunk;
    config.git.push_auth = Some(PushAuth::None);
    config.cedar.enforcement = "off".to_string();
    let err = config
        .validate()
        .expect_err("storage-only must fail closed without ssh_receive_pack=false");
    assert!(err.to_string().contains("ssh_receive_pack"), "{err}");
}

#[test]
fn trunk_without_push_auth_is_rejected() {
    let mut config = valid_config();
    config.monorepo.push_policy = PushPolicy::Trunk;
    config.git.push_auth = None;
    let err = config.validate().expect_err("⑤");
    assert!(err.to_string().contains("push_auth"), "{err}");
}

#[test]
fn oci_enabled_by_default_in_review_and_storage_only() {
    assert!(crate::config::OciConfig::default().enabled);

    let mut review = valid_config();
    assert!(review.oci.enabled);
    review
        .validate()
        .expect("[oci] enabled by default in review mode");
    review.oci.enabled = false;
    review
        .validate()
        .expect("[oci] can be disabled explicitly in review mode");

    let mut storage_only = trunk_config(std::env::temp_dir().as_path());
    assert!(storage_only.oci.enabled);
    storage_only
        .validate()
        .expect("[oci] enabled by default in storage-only");
    storage_only.oci.enabled = false;
    storage_only
        .validate()
        .expect("[oci] can be disabled explicitly in storage-only");
}

#[test]
fn oci_max_upload_chunk_defaults_to_1gib_and_is_configurable() {
    let default = crate::config::OciConfig::default();
    assert_eq!(default.max_upload_chunk_bytes, 1024 * 1024 * 1024);
    assert_eq!(default.max_upload_chunk(), 1024 * 1024 * 1024);

    let omitted: crate::config::OciConfig =
        toml::from_str("enabled = true").expect("parse [oci] without max_upload_chunk_bytes");
    assert_eq!(omitted.max_upload_chunk_bytes, 1024 * 1024 * 1024);

    let configured: crate::config::OciConfig =
        toml::from_str("max_upload_chunk_bytes = 4294967296").expect("parse custom limit");
    assert_eq!(configured.max_upload_chunk_bytes, 4 * 1024 * 1024 * 1024);
    assert!(
        validate::known_fields("oci")
            .expect("oci schema")
            .contains(&"max_upload_chunk_bytes")
    );

    let mut config = valid_config();
    config.oci.max_upload_chunk_bytes = 64 * 1024 * 1024;
    config.validate().expect("positive upload limit is valid");
    config.oci.max_upload_chunk_bytes = 0;
    let err = config.validate().expect_err("zero upload limit rejected");
    assert!(
        err.to_string().contains("oci.max_upload_chunk_bytes"),
        "{err}"
    );
}

#[test]
fn storage_events_known_fields() {
    assert!(
        validate::known_fields("")
            .expect("root schema")
            .contains(&"storage_events")
    );

    let from_default = StorageEventsConfig::default();
    assert!(!from_default.enabled);
    assert_eq!(from_default.installation_id, None);
    assert_eq!(from_default.max_in_flight, 16);
    assert_eq!(from_default.connect_timeout_seconds, 2);
    assert_eq!(from_default.request_timeout_seconds, 5);
    assert_eq!(from_default.shutdown_grace_seconds, 5);
    assert!(from_default.targets.is_empty());

    let parsed: StorageEventsConfig =
        toml::from_str("enabled = false").expect("partial table deserializes");
    assert!(!parsed.enabled);
    assert_eq!(parsed.max_in_flight, 16);
    assert_eq!(parsed.connect_timeout_seconds, 2);
    assert_eq!(parsed.request_timeout_seconds, 5);
    assert_eq!(parsed.shutdown_grace_seconds, 5);

    let value = toml::from_str::<toml::Value>(
        r#"
        base_dir = "/tmp"
        [database]
        db_url = "postgres://localhost:5432/mono"
        [monorepo]
        import_dir = "/third-party"
        admin = ["admin"]
        root_dirs = ["project"]
        [storage_events]
        unexpected = true
        "#,
    )
    .unwrap();
    let err = crate::config::validate::reject_unknown_fields(&value)
        .expect_err("unknown storage_events key must fail closed");
    assert!(err.to_string().contains("unexpected"), "{err}");
}

#[test]
fn max_push_commits_zero_is_rejected() {
    let mut config = valid_config();
    config.monorepo.max_push_commits = 0;
    let err = config.validate().expect_err("max_push_commits > 0");
    assert!(err.to_string().contains("max_push_commits"), "{err}");
}

#[test]
fn push_auth_token_requires_at_least_one_token() {
    let mut config = valid_config();
    config.monorepo.push_policy = PushPolicy::Trunk;
    config.git.push_auth = Some(PushAuth::Token);
    config.git.ssh_receive_pack = Some(false);
    config.cedar.enforcement = "off".to_string();
    let err = config.validate().expect_err("token table required");
    assert!(err.to_string().contains("push_tokens"), "{err}");
}

#[test]
fn push_token_secret_ref_must_use_config_namespace() {
    let mut config = valid_config();
    config.monorepo.push_policy = PushPolicy::Trunk;
    config.git.push_auth = Some(PushAuth::Token);
    config.git.ssh_receive_pack = Some(false);
    config.cedar.enforcement = "off".to_string();
    config.git.push_tokens = vec![PushTokenConfig {
        name: "ci".into(),
        token: "vault://secret/config/prod/mail/password#value".into(),
        paths: None,
    }];
    let err = config.validate().expect_err("wrong SecretRef namespace");
    assert!(err.to_string().contains("git.push_tokens"), "{err}");

    config.git.push_tokens[0].token =
        "vault://secret/config/prod/git/push_tokens/ci#value".to_string();
    config
        .validate()
        .expect("matching git/push_tokens/<name> SecretRef");
}

#[test]
fn token_paths_use_component_boundaries() {
    assert!(token_path_authorizes("/foo", "/foo"));
    assert!(token_path_authorizes("/foo", "/foo/bar"));
    assert!(
        !token_path_authorizes("/foo", "/foobar"),
        "/foo must not authorize /foobar"
    );
    assert!(token_path_authorizes("/", "/anything"));
}

#[test]
fn git_push_tokens_omitted_paths_mean_whole_repo() {
    let git: GitConfig = toml::from_str(
        r#"
        anonymous_access = true
        push_auth = "token"
        [[push_tokens]]
        name = "ci"
        token = "literal-for-tests"
        "#,
    )
    .expect("parse GitConfig");
    assert!(git.push_tokens[0].paths.is_none());
}

#[test]
fn push_token_file_placeholder_expands_through_config_load() {
    let _lock = super::testing::env_lock();
    let dir = tempfile::tempdir().expect("temp dir");
    let secret = dir.path().join("token");
    std::fs::write(&secret, "loaded-secret").expect("write secret");
    let template = super::template::config_init_template(dir.path());
    let none_auth = "push_auth = \"none\"\nssh_receive_pack = false\n";
    assert!(
        template.contains(none_auth),
        "init template must carry trunk [git]"
    );
    let content = template.replacen(
        none_auth,
        &format!(
            r#"push_auth = "token"
ssh_receive_pack = false
[[git.push_tokens]]
name = "ci"
token = "${{file:{}}}"
"#,
            secret.display()
        ),
        1,
    );
    let loaded = super::Config::load_str(&content).expect("load");
    assert_eq!(loaded.git.push_tokens[0].token, "loaded-secret");
    loaded.validate().expect("expanded token must validate");
}

#[test]
fn token_path_must_start_with_slash() {
    let mut config = valid_config();
    config.monorepo.push_policy = PushPolicy::Trunk;
    config.git.push_auth = Some(PushAuth::Token);
    config.cedar.enforcement = "off".to_string();
    config.git.push_tokens = vec![PushTokenConfig {
        name: "ci".into(),
        token: "literal-for-tests".into(),
        paths: Some(vec!["project/foo".into()]),
    }];
    let err = config.validate().expect_err("component-boundary path");
    assert!(err.to_string().contains("must start with '/'"), "{err}");
}

#[test]
fn restart_required_fields_include_trunk_surface() {
    let temp_dir = tempfile::tempdir().expect("temp dir");
    let mut current = isolated_config(temp_dir.path().join("current"));
    current.monorepo.push_policy = PushPolicy::Trunk;
    current.git.push_auth = Some(PushAuth::None);
    current.git.ssh_receive_pack = Some(false);
    current.cedar.enforcement = "off".to_string();
    let handle = ConfigHandle::new(current);
    let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
    candidate.monorepo.max_push_commits = 10;
    candidate.git.push_auth = Some(PushAuth::Token);
    candidate.git.push_tokens = vec![PushTokenConfig {
        name: "ci".into(),
        token: "x".into(),
        paths: None,
    }];
    let report = handle.reload(candidate).expect("reload");
    assert!(
        report
            .restart_required_fields
            .contains(&"monorepo.max_push_commits")
    );
    assert!(report.restart_required_fields.contains(&"git.push_auth"));
    assert!(report.restart_required_fields.contains(&"git.push_tokens"));
}

#[test]
fn ssh_receive_pack_change_is_restart_required() {
    let temp_dir = tempfile::tempdir().expect("temp dir");
    let mut current = isolated_config(temp_dir.path().join("current"));
    current.git.ssh_receive_pack = Some(false);
    let handle = ConfigHandle::new(current);
    let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
    candidate.git.ssh_receive_pack = None;
    let report = handle.reload(candidate).expect("reload");
    assert!(
        report
            .restart_required_fields
            .contains(&"git.ssh_receive_pack")
    );
}

#[tokio::test]
async fn startup_rejects_trunk_with_open_cl() {
    let temp = tempfile::TempDir::new().unwrap();
    let storage = test_storage_with_config(temp.path(), trunk_config(temp.path())).await;
    storage
        .cl_storage()
        .new_cl(
            "/project/x",
            "CL-TP15-OPEN",
            "open",
            "main",
            &"a".repeat(40),
            &"b".repeat(40),
            "tester",
        )
        .await
        .unwrap();
    let err = storage
        .prepare_push_policy_startup()
        .await
        .expect_err("② open CL");
    assert!(err.to_string().contains("open change list"), "{err}");
}

#[tokio::test]
async fn startup_rejects_policy_change_with_non_terminal_rows() {
    let temp = tempfile::TempDir::new().unwrap();
    let storage = test_storage_with_config(temp.path(), trunk_config(temp.path())).await;
    storage
        .push_queue_service
        .enqueue(EnqueueRequest {
            kind: PushQueueKindEnum::Merge,
            operation_id: "CL-TP15-Q".into(),
            path: "/queued".into(),
            old_id: "0".repeat(40),
            new_id: "1".repeat(40),
            requester: None,
            payload: serde_json::json!({}),
            ref_name: None,
            is_delete: false,
        })
        .await
        .unwrap();
    let err = storage
        .prepare_push_policy_startup()
        .await
        .expect_err("③ non-terminal");
    assert!(err.to_string().contains("non-terminal"), "{err}");
    assert_eq!(
        storage
            .push_queue_storage()
            .get_control()
            .await
            .unwrap()
            .last_policy,
        "review"
    );
}

#[tokio::test]
async fn unchanged_review_policy_does_not_reset_watermarks() {
    let temp = tempfile::TempDir::new().unwrap();
    let storage = test_storage(temp.path()).await;
    let blob = "d".repeat(40);
    storage
        .mono_storage()
        .upsert_blob_path(&blob, "/keep.txt", BlobPathIndexMode::Queue { push_id: 9 })
        .await
        .unwrap();
    storage.prepare_push_policy_startup().await.unwrap();
    assert_eq!(
        storage.mono_storage().list_blob_paths().await.unwrap()[0].indexed_push_id,
        Some(9)
    );
    assert_eq!(
        storage
            .push_queue_storage()
            .get_control()
            .await
            .unwrap()
            .last_policy,
        "review"
    );
}

#[tokio::test]
async fn review_to_trunk_null_rows_can_be_queue_overwritten() {
    let temp = tempfile::TempDir::new().unwrap();
    let storage = test_storage_with_config(temp.path(), trunk_config(temp.path())).await;
    let blob = "e".repeat(40);
    let path = "/r2t.txt";
    storage
        .mono_storage()
        .upsert_blob_path(blob.as_str(), path, BlobPathIndexMode::Review)
        .await
        .unwrap();
    storage.prepare_push_policy_startup().await.unwrap();
    assert_eq!(
        storage
            .push_queue_storage()
            .get_control()
            .await
            .unwrap()
            .last_policy,
        "trunk"
    );
    assert!(
        storage
            .mono_storage()
            .upsert_blob_path(blob.as_str(), path, BlobPathIndexMode::Queue { push_id: 4 })
            .await
            .unwrap(),
        "review→trunk: NULL rows can be queue-overwritten"
    );
    assert_eq!(
        storage.mono_storage().list_blob_paths().await.unwrap()[0].indexed_push_id,
        Some(4)
    );
}

#[tokio::test]
async fn trunk_to_review_reset_lets_review_update_all_rows() {
    let temp = tempfile::TempDir::new().unwrap();
    let storage = test_storage(temp.path()).await;
    storage
        .push_queue_storage()
        .set_last_policy("trunk")
        .await
        .unwrap();
    let blob = "f".repeat(40);
    let path = "/t2r.txt";
    storage
        .mono_storage()
        .upsert_blob_path(blob.as_str(), path, BlobPathIndexMode::Queue { push_id: 8 })
        .await
        .unwrap();
    assert!(
        !storage
            .mono_storage()
            .upsert_blob_path(blob.as_str(), path, BlobPathIndexMode::Review)
            .await
            .unwrap(),
        "review must not punch through a trunk watermark before reset"
    );
    storage.prepare_push_policy_startup().await.unwrap();
    assert!(
        storage.mono_storage().list_blob_paths().await.unwrap()[0]
            .indexed_push_id
            .is_none()
    );
    assert!(
        storage
            .mono_storage()
            .upsert_blob_path(blob.as_str(), path, BlobPathIndexMode::Review)
            .await
            .unwrap(),
        "trunk→review: after reset, review can update all rows"
    );
    assert_eq!(
        storage
            .push_queue_storage()
            .get_control()
            .await
            .unwrap()
            .last_policy,
        "review"
    );
}

#[test]
fn github_sync_shape_and_defaults() {
    let defaulted = GithubSyncConfig::default();
    assert!(!defaulted.enabled);
    assert!(defaulted.ssh_host.is_empty());
    assert!(defaulted.ssh_user.is_empty());
    assert!(defaulted.ssh_host_key.is_empty());
    assert!(defaulted.ssh_key_ref.is_empty());
    assert!(defaulted.bindings.is_empty());
    assert_eq!(
        defaulted.advertise_timeout_seconds,
        crate::config::DEFAULT_GITHUB_SYNC_ADVERTISE_TIMEOUT_SECONDS
    );
    assert_eq!(
        defaulted.send_timeout_seconds,
        crate::config::DEFAULT_GITHUB_SYNC_SEND_TIMEOUT_SECONDS
    );
    assert_eq!(
        defaulted.report_timeout_seconds,
        crate::config::DEFAULT_GITHUB_SYNC_REPORT_TIMEOUT_SECONDS
    );
    assert_eq!(
        defaulted.exit_timeout_seconds,
        crate::config::DEFAULT_GITHUB_SYNC_EXIT_TIMEOUT_SECONDS
    );
    assert_eq!(
        defaulted.diagnostic_budget_bytes,
        crate::config::DEFAULT_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES
    );

    let parsed: GithubSyncConfig = toml::from_str("").expect("empty table loads");
    assert_eq!(parsed, GithubSyncConfig::default());

    let with_binding: GithubSyncConfig = toml::from_str(
        r#"
enabled = false
ssh_host = "github.com"
ssh_user = "git"
ssh_host_key = "ssh-ed25519 AAAA"
ssh_key_ref = "secret/github-sync"
[[bindings]]
id = "core"
path = "/project/core"
remote = "git@github.com:example/core.git"
"#,
    )
    .expect("explicit schema loads");
    assert_eq!(
        with_binding,
        GithubSyncConfig {
            enabled: false,
            ssh_host: "github.com".into(),
            ssh_user: "git".into(),
            ssh_host_key: "ssh-ed25519 AAAA".into(),
            ssh_key_ref: "secret/github-sync".into(),
            bindings: vec![GithubSyncBinding {
                id: "core".into(),
                path: "/project/core".into(),
                remote: "git@github.com:example/core.git".into(),
            }],
            operator_tokens: Vec::new(),
            advertise_timeout_seconds: crate::config::DEFAULT_GITHUB_SYNC_ADVERTISE_TIMEOUT_SECONDS,
            send_timeout_seconds: crate::config::DEFAULT_GITHUB_SYNC_SEND_TIMEOUT_SECONDS,
            report_timeout_seconds: crate::config::DEFAULT_GITHUB_SYNC_REPORT_TIMEOUT_SECONDS,
            exit_timeout_seconds: crate::config::DEFAULT_GITHUB_SYNC_EXIT_TIMEOUT_SECONDS,
            diagnostic_budget_bytes: crate::config::DEFAULT_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES,
            poll_interval_seconds: crate::config::DEFAULT_GITHUB_SYNC_POLL_INTERVAL_SECONDS,
        }
    );

    let cfg = isolated_config(std::env::temp_dir().join("mega2-gs03-github-sync"));
    assert_eq!(cfg.github_sync, GithubSyncConfig::default());
    let _enabled: bool = cfg.github_sync.enabled;
    let _host: String = cfg.github_sync.ssh_host;
    let _user: String = cfg.github_sync.ssh_user;
    let _host_key: String = cfg.github_sync.ssh_host_key;
    let _key_ref: String = cfg.github_sync.ssh_key_ref;
    let _bindings: Vec<GithubSyncBinding> = cfg.github_sync.bindings;
    let _budget: u64 = cfg.github_sync.diagnostic_budget_bytes;
}

#[test]
fn github_sync_deadline_defaults() {
    let defaulted = GithubSyncConfig::default();
    assert_eq!(
        defaulted.advertise_timeout_seconds,
        crate::config::DEFAULT_GITHUB_SYNC_ADVERTISE_TIMEOUT_SECONDS
    );
    assert_eq!(
        defaulted.send_timeout_seconds,
        crate::config::DEFAULT_GITHUB_SYNC_SEND_TIMEOUT_SECONDS
    );
    assert_eq!(
        defaulted.report_timeout_seconds,
        crate::config::DEFAULT_GITHUB_SYNC_REPORT_TIMEOUT_SECONDS
    );
    assert_eq!(
        defaulted.exit_timeout_seconds,
        crate::config::DEFAULT_GITHUB_SYNC_EXIT_TIMEOUT_SECONDS
    );
    assert!(defaulted.advertise_timeout_seconds > 0);
    assert!(defaulted.send_timeout_seconds > 0);
    assert!(defaulted.report_timeout_seconds > 0);
    assert!(defaulted.exit_timeout_seconds > 0);

    let parsed: GithubSyncConfig = toml::from_str(
        r#"
advertise_timeout_seconds = 12
send_timeout_seconds = 34
report_timeout_seconds = 56
exit_timeout_seconds = 7
"#,
    )
    .expect("explicit deadlines");
    assert_eq!(parsed.advertise_timeout_seconds, 12);
    assert_eq!(parsed.send_timeout_seconds, 34);
    assert_eq!(parsed.report_timeout_seconds, 56);
    assert_eq!(parsed.exit_timeout_seconds, 7);
    let applied = crate::ceres::github_sync::send_pack::ReceivePackDeadlines::from_config(&parsed);
    assert_eq!(applied.advertise, std::time::Duration::from_secs(12));
    assert_eq!(applied.send, std::time::Duration::from_secs(34));
    assert_eq!(applied.report, std::time::Duration::from_secs(56));
    assert_eq!(applied.exit, std::time::Duration::from_secs(7));

    let mut zero = isolated_config(std::env::temp_dir().join("mega2-gs20-zero-deadline"));
    zero.github_sync.advertise_timeout_seconds = 0;
    let err = zero.validate().expect_err("zero advertise");
    assert!(
        err.to_string().contains("advertise_timeout_seconds"),
        "{err}"
    );
}

#[test]
fn github_sync_diagnostic_budget_default() {
    let defaulted = GithubSyncConfig::default();
    assert_eq!(
        defaulted.diagnostic_budget_bytes,
        crate::config::DEFAULT_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES
    );
    assert!(defaulted.diagnostic_budget_bytes > 0);
    assert_eq!(
        crate::ceres::github_sync::send_pack::diagnostic_budget_from_config(&defaulted),
        crate::config::DEFAULT_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES as usize
    );

    let parsed: GithubSyncConfig = toml::from_str(
        r#"
diagnostic_budget_bytes = 128
"#,
    )
    .expect("explicit budget");
    assert_eq!(parsed.diagnostic_budget_bytes, 128);
    assert_eq!(
        crate::ceres::github_sync::send_pack::diagnostic_budget_from_config(&parsed),
        128
    );

    let mut zero = isolated_config(std::env::temp_dir().join("mega2-gs26-zero-budget"));
    zero.github_sync.diagnostic_budget_bytes = 0;
    let err = zero.validate().expect_err("zero budget");
    assert!(err.to_string().contains("diagnostic_budget_bytes"), "{err}");

    let mut too_small = isolated_config(std::env::temp_dir().join("mega2-gs26-small-budget"));
    too_small.github_sync.diagnostic_budget_bytes =
        crate::config::MIN_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES - 1;
    let err = too_small.validate().expect_err("below marker");
    assert!(err.to_string().contains("diagnostic_budget_bytes"), "{err}");

    let mut min_ok = isolated_config(std::env::temp_dir().join("mega2-gs26-min-budget"));
    min_ok.github_sync.diagnostic_budget_bytes =
        crate::config::MIN_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES;
    min_ok.validate().expect("minimum budget is accepted");

    let temp_dir = tempfile::tempdir().expect("temp dir");
    let current = isolated_config(temp_dir.path().join("current"));
    let handle = ConfigHandle::new(current);
    let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
    candidate.github_sync.diagnostic_budget_bytes = 128;
    let report = handle.reload(candidate).expect("reload");
    assert!(
        report
            .restart_required_fields
            .contains(&"github_sync.diagnostic_budget_bytes"),
        "{report:?}"
    );
}

#[test]
fn github_sync_poll_interval_validation() {
    // AC-1 & AC-2: Default is 60 and legacy configs omitting `poll_interval_seconds` still load.
    let defaulted = GithubSyncConfig::default();
    assert_eq!(defaulted.poll_interval_seconds, 60);
    assert_eq!(
        defaulted.poll_interval_seconds,
        crate::config::DEFAULT_GITHUB_SYNC_POLL_INTERVAL_SECONDS
    );

    let legacy: GithubSyncConfig = toml::from_str(
        r#"
enabled = true
ssh_host = "github.com"
ssh_user = "git"
ssh_host_key = "ssh-ed25519 AAAAEXAMPLE"
ssh_key_ref = "vault://secret/config/prod/github_sync/ssh_key#value"
[[bindings]]
id = "core"
path = "/project/core"
remote = "acme/core"
"#,
    )
    .expect("legacy config without poll_interval_seconds must deserialize");
    assert_eq!(legacy.poll_interval_seconds, 60);

    // Helper for valid enabled storage-only config.
    let make_enabled = |interval: u64| {
        let mut cfg = isolated_config(std::env::temp_dir().join("mega2-ox55-poll-interval"));
        cfg.monorepo.push_policy = crate::config::PushPolicy::Trunk;
        cfg.git.push_auth = Some(crate::config::PushAuth::None);
        cfg.git.ssh_receive_pack = Some(false);
        cfg.github_sync = legacy.clone();
        cfg.github_sync.poll_interval_seconds = interval;
        cfg
    };

    // AC-1: Valid bounds 10..=3600 accepted.
    make_enabled(10).validate().expect("min bound 10 accepted");
    make_enabled(60).validate().expect("default 60 accepted");
    make_enabled(3600)
        .validate()
        .expect("max bound 3600 accepted");

    // AC-1: Out-of-range values fail closed.
    for invalid in [0_u64, 9, 3601, u64::MAX] {
        let err = make_enabled(invalid)
            .validate()
            .expect_err("out-of-range poll_interval_seconds must fail");
        assert!(
            err.to_string().contains("poll_interval_seconds"),
            "invalid={invalid}, err={err}"
        );
    }

    // AC-1: Reload reports `github_sync.poll_interval_seconds` as restart-required
    // and leaves live snapshot unchanged.
    let temp_dir = tempfile::tempdir().expect("temp dir");
    let current = isolated_config(temp_dir.path().join("current"));
    let handle = ConfigHandle::new(current);
    let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
    candidate.github_sync.poll_interval_seconds = 120;
    let report = handle.reload(candidate).expect("reload");
    assert!(
        report
            .restart_required_fields
            .contains(&"github_sync.poll_interval_seconds"),
        "{report:?}"
    );
    assert_eq!(
        handle
            .snapshot()
            .expect("snapshot after reload")
            .github_sync
            .poll_interval_seconds,
        60
    );

    // AC-2: Rendered template documents `poll_interval_seconds`, default 60, range 10..=3600,
    // and restart-required.
    let rendered =
        crate::config::template::default_config_template("mega2").expect("default template");
    assert!(
        rendered.contains("poll_interval_seconds = 60")
            && rendered.contains("10..=3600")
            && rendered.contains("restart-required"),
        "template missing poll_interval_seconds guidance"
    );
}

#[test]
fn github_sync_rejects_unknown_key() {
    assert!(
        validate::known_fields("")
            .expect("root schema")
            .contains(&"github_sync")
    );
    assert_eq!(
        validate::known_fields("github_sync").expect("section schema"),
        [
            "enabled",
            "ssh_host",
            "ssh_user",
            "ssh_host_key",
            "ssh_key_ref",
            "bindings",
            "operator_tokens",
            "advertise_timeout_seconds",
            "send_timeout_seconds",
            "report_timeout_seconds",
            "exit_timeout_seconds",
            "diagnostic_budget_bytes",
            "poll_interval_seconds",
        ]
    );
    assert_eq!(
        validate::known_fields("github_sync.bindings").expect("binding schema"),
        ["id", "path", "remote"]
    );
    assert_eq!(
        validate::known_fields("github_sync.operator_tokens").expect("operator token schema"),
        ["name", "token", "bindings", "actions"]
    );

    let value = toml::from_str::<toml::Value>(
        r#"
        base_dir = "/tmp"
        [database]
        db_url = "postgres://localhost:5432/mono"
        [monorepo]
        import_dir = "/third-party"
        admin = ["admin"]
        root_dirs = ["project"]
        [github_sync]
        unexpected = true
        "#,
    )
    .unwrap();
    let err = crate::config::validate::reject_unknown_fields(&value)
        .expect_err("unknown github_sync key must fail closed");
    assert!(err.to_string().contains("unexpected"), "{err}");

    let binding_value = toml::from_str::<toml::Value>(
        r#"
        base_dir = "/tmp"
        [database]
        db_url = "postgres://localhost:5432/mono"
        [monorepo]
        import_dir = "/third-party"
        admin = ["admin"]
        root_dirs = ["project"]
        [[github_sync.bindings]]
        unexpected = true
        "#,
    )
    .unwrap();
    let binding_err = crate::config::validate::reject_unknown_fields(&binding_value)
        .expect_err("unknown github_sync.bindings key must fail closed");
    assert!(
        binding_err.to_string().contains("unexpected"),
        "{binding_err}"
    );
}

#[test]
fn protocol_limits_76_constants_match_contract_and_reject_override() {
    assert_eq!(super::TracesProtocolLimits::MAX_OBJECT_BYTES, 67_108_864);
    assert_eq!(super::TracesProtocolLimits::MAX_METADATA_BYTES, 1_048_576);
    assert_eq!(std::mem::size_of::<super::TracesProtocolLimits>(), 0);

    let value = toml::from_str::<toml::Value>(
        r#"
        [traces]
        max_object_bytes = 1
        max_metadata_bytes = 1
        "#,
    )
    .unwrap();
    let err = crate::config::validate::reject_unknown_fields(&value)
        .expect_err("budget overrides stay unknown");
    let text = err.to_string();
    assert!(text.contains("max_object_bytes"), "{text}");
    assert!(text.contains("max_metadata_bytes"), "{text}");
}

#[test]
fn protocol_limits_77_constants_match_contract_and_reject_override() {
    assert_eq!(super::TracesProtocolLimits::MAX_MANIFEST_BYTES, 1_048_576);
    assert_eq!(super::TracesProtocolLimits::MAX_PACK_BYTES, 536_870_912);

    let value = toml::from_str::<toml::Value>(
        r#"
        [traces]
        max_manifest_bytes = 1
        max_pack_bytes = 1
        "#,
    )
    .unwrap();
    let err = crate::config::validate::reject_unknown_fields(&value)
        .expect_err("budget overrides stay unknown");
    let text = err.to_string();
    assert!(text.contains("max_manifest_bytes"), "{text}");
    assert!(text.contains("max_pack_bytes"), "{text}");
}

#[test]
fn protocol_limits_78_constants_match_contract_and_reject_override() {
    assert_eq!(
        super::TracesProtocolLimits::MAX_DECODED_BYTES,
        1_073_741_824
    );
    assert_eq!(super::TracesProtocolLimits::MAX_OBJECTS, 100_000);

    let value = toml::from_str::<toml::Value>(
        r#"
        [traces]
        max_decoded_bytes = 1
        max_objects = 1
        "#,
    )
    .unwrap();
    let err = crate::config::validate::reject_unknown_fields(&value)
        .expect_err("budget overrides stay unknown");
    let text = err.to_string();
    assert!(text.contains("max_decoded_bytes"), "{text}");
    assert!(text.contains("max_objects"), "{text}");
}

#[test]
fn protocol_limits_79_constants_match_contract_and_reject_override() {
    assert_eq!(super::TracesProtocolLimits::MAX_NEW_COMMITS, 10_000);
    assert_eq!(super::TracesProtocolLimits::MAX_DELTA_DEPTH, 64);

    let value = toml::from_str::<toml::Value>(
        r#"
        [traces]
        max_new_commits = 1
        max_delta_depth = 1
        "#,
    )
    .unwrap();
    let err = crate::config::validate::reject_unknown_fields(&value)
        .expect_err("budget overrides stay unknown");
    let text = err.to_string();
    assert!(text.contains("max_new_commits"), "{text}");
    assert!(text.contains("max_delta_depth"), "{text}");
}

#[test]
fn protocol_limits_80_constants_match_contract_and_reject_override() {
    assert_eq!(super::TracesProtocolLimits::MAX_TREE_DEPTH, 64);
    assert_eq!(super::TracesProtocolLimits::INGEST_TIMEOUT_SECONDS, 300);

    let value = toml::from_str::<toml::Value>(
        r#"
        [traces]
        max_tree_depth = 1
        ingest_timeout_seconds = 1
        "#,
    )
    .unwrap();
    let err = crate::config::validate::reject_unknown_fields(&value)
        .expect_err("budget overrides stay unknown");
    let text = err.to_string();
    assert!(text.contains("max_tree_depth"), "{text}");
    assert!(text.contains("ingest_timeout_seconds"), "{text}");
}

#[test]
fn protocol_limits_81_constants_match_contract_and_reject_override() {
    assert_eq!(super::TracesProtocolLimits::METADATA_LIMIT_DEFAULT, 50);
    assert_eq!(super::TracesProtocolLimits::SEARCH_LIMIT_DEFAULT, 20);
    assert_eq!(super::TracesProtocolLimits::METADATA_LIMIT_MAX, 200);
    assert_eq!(super::TracesProtocolLimits::SEARCH_LIMIT_MAX, 100);

    let value = toml::from_str::<toml::Value>(
        r#"
        [traces]
        metadata_limit_default = 1
        search_limit_default = 1
        metadata_limit_max = 1
        search_limit_max = 1
        "#,
    )
    .unwrap();
    let err = crate::config::validate::reject_unknown_fields(&value)
        .expect_err("budget overrides stay unknown");
    let text = err.to_string();
    assert!(text.contains("metadata_limit_default"), "{text}");
    assert!(text.contains("search_limit_default"), "{text}");
    assert!(text.contains("metadata_limit_max"), "{text}");
    assert!(text.contains("search_limit_max"), "{text}");
}

#[test]
fn protocol_limits_82_constants_match_contract_and_reject_override() {
    assert_eq!(super::TracesProtocolLimits::TEXT_BYTES_DEFAULT, 16_384);
    assert_eq!(super::TracesProtocolLimits::TEXT_BYTES_MAX, 131_072);
    assert_eq!(super::TracesProtocolLimits::QUERY_BYTES_MIN, 1);
    assert_eq!(super::TracesProtocolLimits::QUERY_BYTES_MAX, 256);
    assert_eq!(super::TracesProtocolLimits::QUERY_TIMEOUT_MS, 2_000);

    let value = toml::from_str::<toml::Value>(
        r#"
        [traces]
        text_bytes_default = 1
        text_bytes_max = 1
        query_bytes_min = 1
        query_bytes_max = 1
        query_timeout_ms = 1
        "#,
    )
    .unwrap();
    let err = crate::config::validate::reject_unknown_fields(&value)
        .expect_err("budget overrides stay unknown");
    let text = err.to_string();
    assert!(text.contains("text_bytes_default"), "{text}");
    assert!(text.contains("text_bytes_max"), "{text}");
    assert!(text.contains("query_bytes_min"), "{text}");
    assert!(text.contains("query_bytes_max"), "{text}");
    assert!(text.contains("query_timeout_ms"), "{text}");
}

#[test]
fn protocol_limits_83_constants_match_contract_and_reject_override() {
    assert_eq!(super::TracesProtocolLimits::RESPONSE_BYTES_MAX, 1_048_576);
    assert_eq!(super::TracesProtocolLimits::CANDIDATE_FRAGMENTS_MAX, 2_000);
    assert_eq!(super::TracesProtocolLimits::SCAN_BYTES_MAX, 16_777_216);

    let value = toml::from_str::<toml::Value>(
        r#"
        [traces]
        response_bytes_max = 1
        candidate_fragments_max = 1
        scan_bytes_max = 1
        "#,
    )
    .unwrap();
    let err = crate::config::validate::reject_unknown_fields(&value)
        .expect_err("budget overrides stay unknown");
    let text = err.to_string();
    assert!(text.contains("response_bytes_max"), "{text}");
    assert!(text.contains("candidate_fragments_max"), "{text}");
    assert!(text.contains("scan_bytes_max"), "{text}");
}

const STABLE_SERVER_ID: &str = "11111111-1111-4111-8111-111111111111";

fn traces_identity_toml(base: &std::path::Path, db_url: &str, host_key: &str) -> String {
    let body = super::template::config_init_template(base);
    let body = body.replacen(
        r#"db_url = "postgres://localhost:5432/mega2""#,
        &format!(r#"db_url = "{db_url}""#),
        1,
    );
    format!(
        "{body}\n[github_sync]\nenabled = false\nssh_host_key = \"{host_key}\"\n\n[traces]\nenabled = true\nserver_id = \"{STABLE_SERVER_ID}\"\n"
    )
}

fn load_traces_identity(base: &std::path::Path, db_url: &str, host_key: &str) -> super::Config {
    let _lock = super::testing::env_lock();
    let _db = super::testing::EnvVarGuard::remove(&_lock, "MEGA_DATABASE__DB_URL");
    let _id = super::testing::EnvVarGuard::remove(&_lock, "MEGA_TRACES__SERVER_ID");
    super::Config::load_str(&traces_identity_toml(base, db_url, host_key))
        .expect("load traces identity")
}

#[test]
fn server_identity_stability_repeated_load_keeps_operator_uuid() {
    let dir = tempfile::tempdir().expect("temp dir");
    let first = load_traces_identity(
        dir.path(),
        "postgres://mega:one@127.0.0.1/mega",
        "ssh-ed25519 AAAAONE",
    );
    let second = load_traces_identity(
        &dir.path().join("other-base"),
        "postgres://mega:one@127.0.0.1/mega",
        "ssh-ed25519 AAAAONE",
    );
    assert_eq!(
        super::loader::reinitialized_server_id(&first),
        Some(STABLE_SERVER_ID)
    );
    assert_eq!(
        super::loader::reinitialized_server_id(&second),
        Some(STABLE_SERVER_ID)
    );
    assert_eq!(
        first.traces.deployment_server_id(),
        second.traces.deployment_server_id()
    );

    let handle = ConfigHandle::new(first);
    let report = handle.reload(second).expect("reload same identity");
    assert!(
        !report.restart_required_fields.contains(&"traces.server_id"),
        "{report:?}"
    );
    assert_eq!(
        handle
            .snapshot()
            .expect("snapshot")
            .traces
            .deployment_server_id(),
        Some(STABLE_SERVER_ID)
    );
}

#[test]
fn server_identity_stability_certificate_rotation_keeps_server_id() {
    let dir = tempfile::tempdir().expect("temp dir");
    let current = load_traces_identity(
        dir.path(),
        "postgres://mega:one@127.0.0.1/mega",
        "ssh-ed25519 AAAAONE",
    );
    let rotated = load_traces_identity(
        dir.path(),
        "postgres://mega:one@127.0.0.1/mega",
        "ssh-ed25519 AAAATWO",
    );
    assert_eq!(
        rotated.traces.deployment_server_id(),
        Some(STABLE_SERVER_ID)
    );
    assert_ne!(
        current.github_sync.ssh_host_key,
        rotated.github_sync.ssh_host_key
    );

    let handle = ConfigHandle::new(current);
    let report = handle
        .reload(rotated)
        .expect("reload after host-key rotation");
    assert!(
        !report.restart_required_fields.contains(&"traces.server_id"),
        "{report:?}"
    );
    assert_eq!(
        handle
            .snapshot()
            .expect("snapshot")
            .traces
            .deployment_server_id(),
        Some(STABLE_SERVER_ID)
    );
}

#[test]
fn server_identity_stability_credential_rotation_keeps_server_id() {
    let dir = tempfile::tempdir().expect("temp dir");
    let current = load_traces_identity(
        dir.path(),
        "postgres://mega:one@127.0.0.1/mega",
        "ssh-ed25519 AAAAONE",
    );
    let rotated = load_traces_identity(
        dir.path(),
        "postgres://mega:two@127.0.0.1/mega",
        "ssh-ed25519 AAAAONE",
    );
    assert_eq!(
        rotated.traces.deployment_server_id(),
        Some(STABLE_SERVER_ID)
    );
    assert_ne!(current.database.db_url, rotated.database.db_url);

    let handle = ConfigHandle::new(current);
    let report = handle
        .reload(rotated)
        .expect("reload after credential rotation");
    assert!(
        !report.restart_required_fields.contains(&"traces.server_id"),
        "{report:?}"
    );
    assert_eq!(
        super::loader::reinitialized_server_id(&handle.snapshot().expect("snapshot")),
        Some(STABLE_SERVER_ID)
    );
}

#[test]
fn traces_public_read_defaults_true_and_parses_explicit_values() {
    use super::{Config, TracesConfig, testing::EnvVarGuard};

    let defaults = TracesConfig::default();
    assert!(defaults.public_read);
    assert!(!defaults.enabled);
    assert_eq!(defaults.server_id, None);
    assert_eq!(defaults.scope, None);
    assert_eq!(toml::from_str::<TracesConfig>("").unwrap(), defaults);

    let parse = |body: &str| {
        let value = toml::from_str::<toml::Value>(body).unwrap();
        crate::config::validate::reject_unknown_fields(&value).expect("known traces fields");
        value["traces"].clone().try_into::<TracesConfig>()
    };
    let enabled = parse("[traces]\nenabled = true").unwrap();
    assert!(enabled.enabled && enabled.public_read);
    assert!(!parse("[traces]\npublic_read = false").unwrap().public_read);
    assert!(parse("[traces]\npublic_read = true").unwrap().public_read);
    parse("[traces]\npublic_read = \"sometimes\"").expect_err("public_read is a boolean");

    // Full loads accept the key and the matching environment override.
    let dir = tempfile::tempdir().expect("temp dir");
    let body = traces_identity_toml(
        dir.path(),
        "postgres://mega:one@127.0.0.1/mega",
        "ssh-ed25519 AAAAONE",
    );
    let lock = super::testing::env_lock();
    let _db = EnvVarGuard::remove(&lock, "MEGA_DATABASE__DB_URL");
    let _unset = EnvVarGuard::remove(&lock, "MEGA_TRACES__PUBLIC_READ");
    assert!(Config::load_str(&body).unwrap().traces.public_read);
    let strict = format!("{body}public_read = false\n");
    assert!(!Config::load_str(&strict).unwrap().traces.public_read);
    let _strict = EnvVarGuard::set(&lock, "MEGA_TRACES__PUBLIC_READ", "false");
    assert!(!Config::load_str(&body).unwrap().traces.public_read);
}

#[test]
fn traces_public_read_is_documented_in_sample_profiles() {
    for (name, body) in [
        ("config.toml", include_str!("../../config/config.toml")),
        (
            "config-review.toml",
            include_str!("../../config/config-review.toml"),
        ),
        (
            "config-storage-only.toml",
            include_str!("../../config/config-storage-only.toml"),
        ),
    ] {
        let value = toml::from_str::<toml::Value>(body).unwrap();
        let traces = &value["traces"];
        assert_eq!(traces["enabled"].as_bool(), Some(false), "{name}");
        assert_eq!(traces["public_read"].as_bool(), Some(true), "{name}");
    }
}

#[test]
fn traces_public_read_reloads_without_restart() {
    let mut config = valid_config();
    assert!(config.traces.public_read);
    let handle = ConfigHandle::new(config.clone());
    for public_read in [false, true] {
        config.traces.public_read = public_read;
        let report = handle.reload(config.clone()).expect("reload");
        assert_eq!(report.applied_fields, vec!["traces.public_read"]);
        assert!(!report.requires_restart(), "{report:?}");
        assert_eq!(handle.snapshot().unwrap().traces.public_read, public_read);
    }

    // A restart-required change beside it still waits for the restart.
    config.traces.public_read = false;
    config.traces.enabled = true;
    config.traces.server_id = Some(STABLE_SERVER_ID.to_owned());
    let report = handle.reload(config).expect("mixed reload");
    assert_eq!(report.applied_fields, vec!["traces.public_read"]);
    assert_eq!(
        report.restart_required_fields,
        vec!["traces.enabled", "traces.server_id"]
    );
    let after = handle.snapshot().unwrap();
    assert!(!after.traces.public_read);
    assert!(!after.traces.enabled);
}

#[test]
fn operator_tokens_syntax_and_scope_defaults() {
    use crate::config::{Config, GithubSyncOperatorAction};
    let dir = tempfile::tempdir().expect("temp dir");
    let base = super::template::config_init_template(dir.path());
    let toml_body = format!(
        r#"{base}

[github_sync]
enabled = true
ssh_host = "github.com"
ssh_user = "git"
ssh_host_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
ssh_key_ref = "vault://secret/config/default/github_sync/ssh_key#value"

[[github_sync.bindings]]
id = "core"
path = "/project/core"
remote = "acme/core"

[[github_sync.operator_tokens]]
name = "wildcard-no-actions"
token = "op-secret-wildcard-only"
bindings = ["*"]

[[github_sync.operator_tokens]]
name = "explicit-empty-actions"
token = "op-secret-empty-actions"
bindings = ["core"]
actions = []

[[github_sync.operator_tokens]]
name = "scoped-ops"
token = "op-secret-scoped"
bindings = ["core"]
actions = ["status", "abort"]
"#
    );
    let _lock = super::testing::env_lock();
    let cfg = Config::load_str(&toml_body).expect("parse config");
    cfg.validate().expect("valid config with operator_tokens");

    assert_eq!(cfg.github_sync.operator_tokens.len(), 3);

    // AC-1: `bindings = ["*"]` covers all bindings, NEVER implies any action.
    let wildcard = &cfg.github_sync.operator_tokens[0];
    assert_eq!(wildcard.name, "wildcard-no-actions");
    assert_eq!(wildcard.token, "op-secret-wildcard-only");
    assert!(wildcard.allows_binding("core"));
    assert!(wildcard.allows_binding("any-binding"));
    assert!(wildcard.actions.is_empty());
    for action in GithubSyncOperatorAction::ALL {
        assert!(
            !wildcard.allows_action(action),
            "bindings=[\"*\"] must not imply action {action:?}"
        );
        assert!(
            !wildcard.authorizes("core", action),
            "bindings=[\"*\"] with omitted actions must deny {action:?}"
        );
    }
    // Redacted Debug never reveals secret.
    let debug_str = format!("{wildcard:?}");
    assert!(!debug_str.contains("op-secret-wildcard-only"));
    assert!(debug_str.contains("[REDACTED]"));

    // AC-2: explicit `actions = []` denies every action.
    let empty_actions = &cfg.github_sync.operator_tokens[1];
    assert_eq!(empty_actions.name, "explicit-empty-actions");
    assert!(empty_actions.allows_binding("core"));
    for action in GithubSyncOperatorAction::ALL {
        assert!(!empty_actions.authorizes("core", action));
    }

    // AC-1: explicit binding + action list authorizes only the intersection.
    let scoped = &cfg.github_sync.operator_tokens[2];
    assert!(scoped.authorizes("core", GithubSyncOperatorAction::Status));
    assert!(scoped.authorizes("core", GithubSyncOperatorAction::Abort));
    assert!(!scoped.authorizes("core", GithubSyncOperatorAction::CursorReset));
    assert!(!scoped.authorizes("core", GithubSyncOperatorAction::Force));
    assert!(!scoped.authorizes("other", GithubSyncOperatorAction::Status));

    // AC-2: empty `operator_tokens` denies all operations and does NOT prevent startup validation.
    let mut empty_tokens_cfg = cfg.clone();
    empty_tokens_cfg.github_sync.operator_tokens.clear();
    empty_tokens_cfg
        .validate()
        .expect("empty operator_tokens list must not prevent startup");
    assert!(
        !empty_tokens_cfg
            .github_sync
            .operator_tokens
            .iter()
            .any(|t| t.authorizes("core", GithubSyncOperatorAction::Status))
    );
}

#[tokio::test]
async fn operator_token_rejects_invalid() {
    use crate::config::{Config, GithubSyncBinding, GithubSyncOperatorToken};

    let dir = tempfile::tempdir().expect("temp dir");
    let base = super::template::config_init_template(dir.path());
    let mut valid_cfg = {
        let _lock = super::testing::env_lock();
        Config::load_str(&base).expect("load template")
    };
    valid_cfg.github_sync.enabled = true;
    valid_cfg.github_sync.ssh_host = "github.com".into();
    valid_cfg.github_sync.ssh_user = "git".into();
    valid_cfg.github_sync.ssh_host_key =
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl".into();
    valid_cfg.github_sync.ssh_key_ref =
        "vault://secret/config/default/github_sync/ssh_key#value".into();
    valid_cfg.github_sync.bindings = vec![GithubSyncBinding {
        id: "core".into(),
        path: "/project/core".into(),
        remote: "acme/core".into(),
    }];
    valid_cfg.github_sync.operator_tokens = vec![GithubSyncOperatorToken {
        name: "ops-1".into(),
        token: "secret-valid-token-ox29".into(),
        bindings: vec!["core".into()],
        actions: vec!["status".into()],
    }];
    valid_cfg.validate().expect("baseline valid");

    // AC-1: duplicate operator token name must fail validation & startup.
    let mut dup_name = valid_cfg.clone();
    dup_name
        .github_sync
        .operator_tokens
        .push(GithubSyncOperatorToken {
            name: "ops-1".into(),
            token: "secret-second-token-ox29".into(),
            bindings: vec!["*".into()],
            actions: vec!["abort".into()],
        });
    let err = dup_name
        .validate()
        .expect_err("duplicate operator token name must fail");
    let err_msg = err.to_string();
    assert!(err_msg.contains("duplicates"), "{err_msg}");
    assert!(!err_msg.contains("secret-second-token-ox29"));
    assert!(crate::context::AppContext::new(dup_name).await.is_err());

    // AC-2: empty operator token secret must fail validation & startup.
    let mut empty_secret = valid_cfg.clone();
    empty_secret.github_sync.operator_tokens[0].token = "   ".into();
    let err = empty_secret
        .validate()
        .expect_err("empty operator token secret must fail");
    assert!(
        err.to_string().contains(".token must not be empty"),
        "{err}"
    );
    assert!(crate::context::AppContext::new(empty_secret).await.is_err());

    // AC-3: unknown binding ID must fail validation & startup.
    let mut unknown_binding = valid_cfg.clone();
    unknown_binding.github_sync.operator_tokens[0].bindings = vec!["nonexistent-bind".into()];
    let err = unknown_binding
        .validate()
        .expect_err("unknown binding ID must fail");
    let err_msg = err.to_string();
    assert!(
        err_msg.contains("unknown binding id 'nonexistent-bind'"),
        "{err_msg}"
    );
    assert!(!err_msg.contains("secret-valid-token-ox29"));
    assert!(
        crate::context::AppContext::new(unknown_binding)
            .await
            .is_err()
    );

    // AC-4: unknown action must fail validation & startup.
    let mut unknown_action = valid_cfg.clone();
    unknown_action.github_sync.operator_tokens[0].actions = vec!["destroy_everything".into()];
    let err = unknown_action
        .validate()
        .expect_err("unknown action must fail");
    let err_msg = err.to_string();
    assert!(
        err_msg.contains("unknown action 'destroy_everything'"),
        "{err_msg}"
    );
    assert!(!err_msg.contains("secret-valid-token-ox29"));
    assert!(
        crate::context::AppContext::new(unknown_action)
            .await
            .is_err()
    );

    // AC-5: startup binary exits non-zero on invalid operator token config (config validate CLI).
    let bad_toml_path = dir.path().join("bad-operator-token.toml");
    let bad_toml = format!(
        r#"{base}

[github_sync]
enabled = false

[[github_sync.bindings]]
id = "core"
path = "/project/core"
remote = "acme/core"

[[github_sync.operator_tokens]]
name = "bad-ops"
token = ""
bindings = ["core"]
actions = ["status"]
"#
    );
    std::fs::write(&bad_toml_path, bad_toml).expect("write bad toml");
    let loaded = Config::new(bad_toml_path.to_str().expect("utf8")).expect("parse syntax");
    assert!(loaded.validate().is_err());
    assert!(crate::context::AppContext::new(loaded).await.is_err());
}

#[tokio::test]
async fn operator_token_redacts_sources_and_logs() {
    use std::sync::{Arc, Mutex};

    use crate::{
        commands::config::format_source_diagnostics_for_show_sources,
        config::{Config, validate::collect_source_diagnostics},
    };

    #[derive(Clone, Default)]
    struct CaptureWriter(Arc<Mutex<Vec<u8>>>);
    impl std::io::Write for CaptureWriter {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.0.lock().expect("lock").extend_from_slice(buf);
            Ok(buf.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    let secret_sentinel = "ox75-super-secret-operator-token-9f8e7d6c";
    let dir = tempfile::tempdir().expect("temp dir");
    let base = super::template::config_init_template(dir.path());
    let config_path = dir.path().join("ox75.toml");
    let toml_body = format!(
        r#"{base}

[github_sync]
enabled = true
ssh_host = "github.com"
ssh_user = "git"
ssh_host_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
ssh_key_ref = "vault://secret/config/default/github_sync/ssh_key#value"

[[github_sync.bindings]]
id = "core"
path = "/project/core"
remote = "acme/core"

[[github_sync.operator_tokens]]
name = "ops-auditor"
token = "{secret_sentinel}"
bindings = ["core"]
actions = ["status"]
"#
    );
    std::fs::write(&config_path, &toml_body).expect("write ox75 config");

    // AC-1: `config validate --show-sources` (both text and JSON) shows token `name`
    // and config source path, NEVER the raw secret value.
    let diagnostics =
        collect_source_diagnostics(Some(&config_path), None).expect("collect source diagnostics");
    let text_out =
        format_source_diagnostics_for_show_sources(&diagnostics, Some(&config_path), None, "text");
    assert!(
        text_out.contains("name=ops-auditor"),
        "text show-sources must include token name: {text_out}"
    );
    assert!(
        text_out.contains(&config_path.display().to_string()),
        "text show-sources must include source file path: {text_out}"
    );
    assert!(
        !text_out.contains(secret_sentinel),
        "text show-sources leaked operator token secret!"
    );

    let json_out =
        format_source_diagnostics_for_show_sources(&diagnostics, Some(&config_path), None, "json");
    assert!(
        json_out.contains("name=ops-auditor"),
        "json show-sources must include token name: {json_out}"
    );
    assert!(
        !json_out.contains(secret_sentinel),
        "json show-sources leaked operator token secret!"
    );

    // AC-2: validation & startup diagnostic logs never emit operator token secret.
    let log_buf = Arc::new(Mutex::new(Vec::<u8>::new()));
    let writer_handle = CaptureWriter(Arc::clone(&log_buf));
    let subscriber = tracing_subscriber::fmt()
        .with_ansi(false)
        .with_writer(move || writer_handle.clone())
        .finish();
    let cfg = {
        let _lock = super::testing::env_lock();
        tracing::subscriber::with_default(subscriber, || {
            let loaded = Config::new(config_path.to_str().expect("utf8")).expect("load config");
            loaded.validate().expect("validate config");
            diagnostics.emit_warnings();
            tracing::info!(config = ?loaded, "startup config debug audit");
            loaded
        })
    };
    let captured_logs = String::from_utf8_lossy(&log_buf.lock().expect("lock")).into_owned();
    assert!(
        !captured_logs.contains(secret_sentinel),
        "validation/startup logs leaked operator token secret: {captured_logs}"
    );

    // AC-3: Config Debug representation and every error path never leak raw token secret.
    let cfg_debug = format!("{cfg:?}");
    assert!(!cfg_debug.contains(secret_sentinel));
    assert!(cfg_debug.contains("[REDACTED]"));

    let mut bad_action = cfg.clone();
    bad_action.github_sync.operator_tokens[0].actions = vec!["invalid_verb".into()];
    let err1 = bad_action
        .validate()
        .expect_err("unknown action")
        .to_string();
    assert!(!err1.contains(secret_sentinel), "{err1}");
    assert!(!err1.contains("GithubSyncOperatorToken"), "{err1}");

    let mut bad_binding = cfg.clone();
    bad_binding.github_sync.operator_tokens[0].bindings = vec!["missing".into()];
    let err2 = crate::context::AppContext::new(bad_binding)
        .await
        .err()
        .expect("startup fails")
        .to_string();
    assert!(!err2.contains(secret_sentinel), "{err2}");
    assert!(!err2.contains("GithubSyncOperatorToken"), "{err2}");
}

#[test]
fn operator_token_restart_required() {
    use crate::config::{Config, GithubSyncOperatorAction};

    let dir = tempfile::tempdir().expect("temp dir");
    let base = super::template::config_init_template(dir.path());
    // AC-2: template explicitly documents operator_tokens as restart-required.
    assert!(
        base.contains("[[github_sync.operator_tokens]]") && base.contains("restart-required"),
        "config template must mark operator_tokens restart-required"
    );

    let make_toml = |secret: &str, actions: &str| {
        format!(
            r#"{base}

[github_sync]
enabled = true
ssh_host = "github.com"
ssh_user = "git"
ssh_host_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
ssh_key_ref = "vault://secret/config/default/github_sync/ssh_key#value"

[[github_sync.bindings]]
id = "core"
path = "/project/core"
remote = "acme/core"

[[github_sync.operator_tokens]]
name = "ops-rotate"
token = "{secret}"
bindings = ["core"]
actions = [{actions}]
"#
        )
    };

    let config_path = dir.path().join("ox30.toml");
    let old_secret = "ox30-old-secret-token";
    let new_secret = "ox30-new-secret-token";

    let _lock = super::testing::env_lock();
    std::fs::write(&config_path, make_toml(old_secret, r#""status""#)).expect("write v1");
    let current = Config::new(config_path.to_str().expect("utf8")).expect("load v1");

    std::fs::write(&config_path, make_toml(new_secret, r#""status", "abort""#)).expect("write v2");
    let candidate = Config::new(config_path.to_str().expect("utf8")).expect("load v2");

    // AC-1: hot reload records `github_sync.operator_tokens` as restart-required
    // and keeps the running snapshot's old token untouched (never hot-replaces secrets).
    let handle = ConfigHandle::new(current);
    let report = handle.reload(candidate).expect("reload completes");
    assert!(
        report
            .restart_required_fields
            .contains(&"github_sync.operator_tokens"),
        "expected github_sync.operator_tokens in restart_required_fields: {report:?}"
    );
    let report_debug = format!("{report:?}");
    assert!(!report_debug.contains(old_secret));
    assert!(!report_debug.contains(new_secret));

    let running = handle.snapshot().expect("running snapshot");
    assert_eq!(running.github_sync.operator_tokens.len(), 1);
    assert_eq!(running.github_sync.operator_tokens[0].token, old_secret);
    assert!(
        !running.github_sync.operator_tokens[0].authorizes("core", GithubSyncOperatorAction::Abort),
        "new action must not take effect before restart"
    );

    // AC-1: after process restart (fresh load from config file), the new token & scope take effect.
    let restarted = Config::new(config_path.to_str().expect("utf8")).expect("load after restart");
    restarted.validate().expect("valid after restart");
    assert_eq!(restarted.github_sync.operator_tokens[0].token, new_secret);
    assert!(
        restarted.github_sync.operator_tokens[0]
            .authorizes("core", GithubSyncOperatorAction::Abort),
        "new token & scope must take effect after restart"
    );
}

fn storage_events_subscription_base_config(events: Vec<&str>) -> super::Config {
    let mut cfg = super::Config::mock();
    cfg.monorepo.push_policy = super::PushPolicy::Trunk;
    cfg.cedar.enforcement = "off".to_string();
    cfg.git.push_auth = Some(super::PushAuth::None);
    cfg.git.ssh_receive_pack = Some(false);
    cfg.storage_events.enabled = true;
    cfg.storage_events.installation_id = Some("prod-primary-01".to_string());
    cfg.storage_events.targets = vec![super::StorageEventsTargetConfig {
        id: "ops-sync".to_string(),
        url: "https://events.example.invalid/ingest".to_string(),
        secret_ref: "vault://secret/config/example/storage_events/targets/ops-sync/hmac#value"
            .to_string(),
        events: events.into_iter().map(str::to_string).collect(),
        git_paths: vec!["/project/core".to_string()],
        oci_repositories: Vec::new(),
        lfs_paths: Vec::new(),
        include_unscoped_lfs: false,
    }];
    cfg
}

/// `OX-57` VER-1 (AC-1..AC-2):
/// - Accepts `github_sync.state_changed` as a subscribed event literal.
/// - Raises per-target subscription cap to 7 literals; rejects 8th item,
///   unknown literals, and duplicate entries.
#[test]
fn github_sync_storage_event_subscription_limit() {
    // Valid single subscription to github_sync.state_changed.
    let single = storage_events_subscription_base_config(vec!["github_sync.state_changed"]);
    single
        .validate()
        .expect("github_sync.state_changed literal must be accepted");

    // Combined with existing active literals passes.
    let combined = storage_events_subscription_base_config(vec![
        "repo.push",
        "oci.manifest.published",
        "lfs.object.uploaded",
        "lfs.media.finalized",
        "github_sync.state_changed",
    ]);
    combined
        .validate()
        .expect("all active literals including github_sync.state_changed must pass");

    // Unknown literal rejected.
    let unknown = storage_events_subscription_base_config(vec!["github_sync.unknown"]);
    let err = unknown.validate().expect_err("unknown literal must fail");
    assert!(err.to_string().contains("unknown literal"), "{err}");

    // Duplicate literal rejected.
    let duplicate = storage_events_subscription_base_config(vec![
        "github_sync.state_changed",
        "github_sync.state_changed",
    ]);
    let err = duplicate.validate().expect_err("duplicate must fail");
    assert!(err.to_string().contains("duplicate"), "{err}");

    // 8th literal rejected by the per-target limit of 7.
    let over_limit = storage_events_subscription_base_config(vec![
        "repo.push",
        "oci.manifest.published",
        "lfs.object.uploaded",
        "lfs.media.finalized",
        "github_sync.state_changed",
        "extra.six",
        "extra.seven",
        "extra.eight",
    ]);
    let err = over_limit
        .validate()
        .expect_err("8th literal must exceed cap of 7");
    assert!(err.to_string().contains("at most 7 literals"), "{err}");
}

/// `OX-57` VER-2 (AC-2):
/// - All active legacy storage_events literals remain valid individually and
///   together after adding `github_sync.state_changed` (while MTR-57 retired
///   `agent_capture.*` literals remain rejected).
#[test]
fn storage_events_legacy_six_values_still_valid() {
    let legacy_active = [
        "repo.push",
        "oci.manifest.published",
        "lfs.object.uploaded",
        "lfs.media.finalized",
    ];
    for literal in legacy_active {
        let cfg = storage_events_subscription_base_config(vec![literal]);
        cfg.validate()
            .unwrap_or_else(|err| panic!("legacy literal {literal} should remain valid: {err}"));
    }

    let all_legacy = storage_events_subscription_base_config(legacy_active.to_vec());
    all_legacy
        .validate()
        .expect("combined active legacy literals must remain valid");

    // Unknown event literals outside the active allowlist remain rejected.
    for unknown in ["github_sync.unknown_event", "unknown.event.type"] {
        let cfg = storage_events_subscription_base_config(vec![unknown]);
        let err = cfg
            .validate()
            .expect_err("unknown storage_events literal must stay rejected");
        assert!(err.to_string().contains("unknown literal"), "{err}");
    }
}

#[test]
fn shipped_sample_configs_have_bot_auth_disabled_by_default() {
    let _env = crate::config::testing::env_lock();
    for (name, raw) in [
        (
            "config/config.toml",
            include_str!("../../config/config.toml"),
        ),
        (
            "config/config-review.toml",
            include_str!("../../config/config-review.toml"),
        ),
    ] {
        let loaded = super::Config::load_str(raw)
            .unwrap_or_else(|err| panic!("{name} failed to load: {err}"));
        assert!(
            !loaded.bot_auth.enabled,
            "{name} must keep bot_auth.enabled = false by default"
        );
        assert_eq!(loaded.bot_auth.issuer, "megaui", "{name}");
        assert_eq!(loaded.bot_auth.audience, "mega2", "{name}");
        assert_eq!(loaded.bot_auth.max_skew_secs, 10, "{name}");
        assert_eq!(loaded.cedar.enforcement, "off", "{name}");
        loaded
            .validate()
            .unwrap_or_else(|err| panic!("{name} failed Config::validate: {err}"));
    }
}
