#[path = "common/traces_db.rs"]
mod traces_db;

#[path = "common/traces_retirement_inventory.rs"]
mod traces_retirement_inventory;
#[path = "common/traces_runtime.rs"]
mod traces_runtime;

#[path = "common/snowflake.rs"]
pub mod snowflake;

use std::path::PathBuf;

use chrono::Utc;
use mega2_core::{
    config::{
        Config,
        loader::{ConfigInput, ConfigLoader},
        reload::ConfigHandle,
    },
    trace_checkpoint, trace_credential_binding, trace_fragment, trace_ingest_attempt,
    trace_principal, trace_ref_update, trace_resource, trace_stream, trace_target,
};
use sea_orm::{
    ActiveModelTrait, ColumnTrait, ConnectionTrait, DatabaseBackend, EntityTrait, QueryFilter, Set,
    Statement, TransactionTrait,
};
use uuid::Uuid;

struct CredentialCliFixture {
    binary: PathBuf,
    root: tempfile::TempDir,
    config: PathBuf,
    database_url: String,
}

impl CredentialCliFixture {
    async fn new(db: &sea_orm::DatabaseConnection) -> Self {
        let database: String = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT current_database() AS name",
            ))
            .await
            .expect("database name")
            .expect("name row")
            .try_get("", "name")
            .expect("name");
        let admin = std::env::var("MEGA_DATABASE__DB_URL").unwrap_or_else(|_| {
            "postgres://mega2:mega2_test_password@127.0.0.1:15432/mega2".to_owned()
        });
        let mut url = url::Url::parse(&admin).expect("test database URL");
        url.set_path(&database);
        let root = tempfile::tempdir().expect("credential fixture");
        let config = root.path().join("operator.toml");
        let mut text = std::fs::read_to_string(
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
        )
        .expect("config template");
        assert!(
            !text
                .lines()
                .any(|line| line.trim() == "[[git.push_tokens]]")
        );
        for name in ["first", "second", "third", "access-token:31"] {
            text.push_str(&format!("\n[[git.push_tokens]]\nname = \"{name}\"\ntoken = \"synthetic-config-secret-{name}\"\npaths = [\"/project\"]\n"));
        }
        std::fs::write(&config, text).expect("named config");
        Self {
            binary: PathBuf::from(env!("CARGO_BIN_EXE_mega2")),
            root,
            config,
            database_url: url.to_string(),
        }
    }

    fn command(&self, args: &[&str], named: bool) -> std::process::Command {
        let mut command = std::process::Command::new(&self.binary);
        command
            .current_dir(self.root.path())
            .env_remove("MEGA_CONFIG")
            .env_remove("MEGA_PROFILE")
            .env_remove("MEGA_GIT__PUSH_TOKENS")
            .env("MEGA_DATABASE__DB_TYPE", "postgres")
            .env("MEGA_DATABASE__DB_URL", &self.database_url)
            .env("MEGA_DATABASE__MIN_CONNECTION", "0")
            .env("MEGA_DATABASE__MAX_CONNECTION", "2")
            .env("MEGA_BASE_DIR", self.root.path().join("base"))
            .env("MEGA_CACHE_DIR", self.root.path().join("cache"))
            .env("MEGA_LOG__PRINT_STD", "true");
        if named {
            command.arg("--config").arg(&self.config);
        }
        command.args(args);
        command
    }

    fn spawn(&self, args: &[&str], named: bool) -> CredentialProcess {
        CredentialProcess::spawn(self.command(args, named), self.root.path())
    }

    fn run(&self, args: &[&str], named: bool) -> std::process::Output {
        self.spawn(args, named).finish()
    }
}

struct CredentialProcess {
    child: std::process::Child,
    stdout: PathBuf,
    stderr: PathBuf,
}

impl CredentialProcess {
    fn spawn(mut command: std::process::Command, root: &std::path::Path) -> Self {
        let id = Uuid::new_v4();
        let stdout = root.join(format!("{id}.stdout"));
        let stderr = root.join(format!("{id}.stderr"));
        command
            .stdout(std::fs::File::create(&stdout).expect("stdout file"))
            .stderr(std::fs::File::create(&stderr).expect("stderr file"));
        Self {
            child: command.spawn().expect("credential CLI"),
            stdout,
            stderr,
        }
    }

    fn finish(mut self) -> std::process::Output {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(60);
        let status = loop {
            if let Some(status) = self.child.try_wait().expect("poll credential CLI") {
                break status;
            }
            assert!(
                std::time::Instant::now() < deadline,
                "credential CLI did not exit"
            );
            std::thread::sleep(std::time::Duration::from_millis(10));
        };
        std::process::Output {
            status,
            stdout: std::fs::read(&self.stdout).expect("CLI stdout"),
            stderr: std::fs::read(&self.stderr).expect("CLI stderr"),
        }
    }
}

impl Drop for CredentialProcess {
    fn drop(&mut self) {
        if !matches!(self.child.try_wait(), Ok(Some(_))) {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}

fn credential_output(output: &std::process::Output, success: bool) -> String {
    let text = format!(
        "{}\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(output.status.success(), success, "{text}");
    for secret in [
        "synthetic-config-secret-",
        "synthetic-access-secret",
        "synthetic-database-secret",
        "synthetic-private-key-value",
    ] {
        assert!(
            !text.contains(secret),
            "credential diagnostic leaked a synthetic secret"
        );
    }
    text
}

fn credential_success(output: &std::process::Output, action: &str) -> (String, String, String) {
    credential_output(output, true);
    let stdout = String::from_utf8_lossy(&output.stdout);
    let line = stdout
        .lines()
        .find(|line| line.starts_with(&format!("{action} ")))
        .expect("credential success row");
    let fields: Vec<_> = line.split_whitespace().collect();
    assert_eq!(fields.len(), 4);
    for id in &fields[1..3] {
        assert_eq!(Uuid::parse_str(id).expect("UUID").to_string(), *id);
    }
    (
        fields[1].to_owned(),
        fields[2].to_owned(),
        fields[3].to_owned(),
    )
}

async fn credential_row(
    db: &sea_orm::DatabaseConnection,
    id: &str,
) -> trace_credential_binding::Model {
    trace_credential_binding::Entity::find_by_id(id)
        .one(db)
        .await
        .expect("binding query")
        .expect("binding retained")
}

async fn credential_counts(db: &sea_orm::DatabaseConnection) -> (i64, i64) {
    let row = db.query_one_raw(Statement::from_string(DatabaseBackend::Postgres,
        "SELECT (SELECT count(*) FROM trace_principal)::bigint AS principals, (SELECT count(*) FROM trace_credential_binding)::bigint AS bindings"
    )).await.expect("identity counts").expect("counts row");
    (
        row.try_get("", "principals").expect("principals"),
        row.try_get("", "bindings").expect("bindings"),
    )
}

async fn credential_sources(db: &sea_orm::DatabaseConnection) {
    mega2_core::access_token::ActiveModel {
        id: Set(31),
        username: Set("same-synthetic-account".to_owned()),
        token: Set("synthetic-access-secret".to_owned()),
        created_at: Set(Utc::now().naive_utc()),
        ..Default::default()
    }
    .insert(db)
    .await
    .expect("access-token source");
    mega2_core::ssh_keys::ActiveModel {
        id: Set(31),
        username: Set("same-synthetic-account".to_owned()),
        title: Set("fixture".to_owned()),
        ssh_key: Set("synthetic-public-key".to_owned()),
        finger: Set("fixture-fingerprint".to_owned()),
        created_at: Set(Utc::now().naive_utc()),
    }
    .insert(db)
    .await
    .expect("SSH source");
}

#[test]
fn credential_binding_cli_help_exposes_only_lifecycle_inputs() {
    let root = tempfile::tempdir().expect("help fixture");
    for operation in [None, Some("bind"), Some("rotate"), Some("retire")] {
        let mut args = vec!["traces", "credentials"];
        if let Some(operation) = operation {
            args.push(operation);
        }
        args.push("--help");
        let output = rebind_output(root.path(), &args, &[]);
        let text = credential_output(&output, true);
        match operation {
            None => {
                for child in ["bind", "rotate", "retire"] {
                    assert!(text.contains(child));
                }
            }
            Some("bind") => {
                assert!(text.contains("--principal"));
                assert!(text.contains("--namespace"));
                assert!(text.contains("--credential"));
            }
            Some("rotate") => {
                assert!(text.contains("--binding"));
                assert!(text.contains("--namespace"));
                assert!(text.contains("--credential"));
            }
            _ => {
                assert!(text.contains("--binding"));
                assert!(!text.contains("--credential"));
            }
        }
        assert!(!text.contains("--secret"));
    }
}

#[tokio::test]
async fn credential_binding_cli_requires_named_existing_configuration() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let fixture = CredentialCliFixture::new(&db).await;
    let principal = Uuid::new_v4().to_string();
    let args = [
        "traces",
        "credentials",
        "bind",
        "--principal",
        &principal,
        "--namespace",
        "static_push_token",
        "--credential",
        "first",
    ];
    let unnamed = fixture.run(&args, false);
    credential_output(&unnamed, false);
    assert!(!fixture.root.path().join("base/etc/config.toml").exists());
    let discovered = fixture.root.path().join("config");
    std::fs::create_dir(&discovered).expect("discovered config directory");
    std::fs::copy(&fixture.config, discovered.join("config.toml")).expect("discovered config");
    assert!(credential_output(&fixture.run(&args, false), false).contains("was not named"));
    let mut missing = vec!["--config", "missing.toml"];
    missing.extend(args);
    credential_output(&fixture.run(&missing, false), false);
    assert_eq!(credential_counts(&db).await, (0, 0));
    let mut command = fixture.command(&args, false);
    command.env("MEGA_CONFIG", &fixture.config);
    let output = CredentialProcess::spawn(command, fixture.root.path()).finish();
    let (_, owner, state) = credential_success(&output, "bind");
    assert_eq!(owner, principal);
    assert_eq!(state, "active");
    assert_eq!(credential_counts(&db).await, (1, 1));
    db.close().await.expect("close database");
}

#[tokio::test]
async fn credential_binding_cli_rejects_old_and_unknown_schema_without_writes() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let fixture = CredentialCliFixture::new(&db).await;
    let principal = Uuid::new_v4().to_string();
    let args = [
        "traces",
        "credentials",
        "bind",
        "--principal",
        &principal,
        "--namespace",
        "static_push_token",
        "--credential",
        "first",
    ];
    let removed = db.query_one_raw(Statement::from_string(DatabaseBackend::Postgres,
        "DELETE FROM seaql_migrations WHERE version = (SELECT version FROM seaql_migrations ORDER BY version DESC LIMIT 1) RETURNING version, applied_at"
    )).await.expect("old ledger fixture").expect("removed row");
    let version: String = removed.try_get("", "version").expect("version");
    let applied_at: i64 = removed
        .try_get("", "applied_at")
        .expect("applied timestamp");
    assert!(credential_output(&fixture.run(&args, true), false).contains("schema is behind"));
    assert_eq!(credential_counts(&db).await, (0, 0));
    let still_absent = db
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT version FROM seaql_migrations WHERE version = $1",
            [version.clone().into()],
        ))
        .await
        .expect("unchanged old ledger");
    assert!(still_absent.is_none());
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO seaql_migrations(version, applied_at) VALUES ($1, $2)",
        [version.into(), applied_at.into()],
    ))
    .await
    .expect("restore fixture ledger");
    db.execute_unprepared("INSERT INTO seaql_migrations(version, applied_at) VALUES ('m99999999_synthetic-private-key-value', 0)").await.expect("unknown migration fixture");
    assert!(credential_output(&fixture.run(&args, true), false).contains("cannot confirm"));
    assert_eq!(credential_counts(&db).await, (0, 0));
    assert!(db.query_one_raw(Statement::from_string(DatabaseBackend::Postgres,
        "SELECT version FROM seaql_migrations WHERE version = 'm99999999_synthetic-private-key-value'"
    )).await.expect("unknown ledger retained").is_some());
    db.close().await.expect("close database");
}

#[tokio::test]
async fn credential_binding_cli_accepts_real_sources_with_explicit_principals() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    credential_sources(&db).await;
    let fixture = CredentialCliFixture::new(&db).await;
    for (namespace, key) in [
        ("static_push_token", "access-token:31"),
        ("mono_account", "access-token:31"),
        ("mono_account", "ssh-key:31"),
    ] {
        let principal = Uuid::new_v4();
        let form = principal.urn().to_string();
        let args = [
            "traces",
            "credentials",
            "bind",
            "--principal",
            &form,
            "--namespace",
            namespace,
            "--credential",
            key,
        ];
        let (id, owner, state) = credential_success(&fixture.run(&args, true), "bind");
        assert_eq!(owner, principal.to_string());
        assert_eq!(state, "active");
        let row = credential_row(&db, &id).await;
        assert_eq!(row.principal_id, owner);
        assert_eq!(row.namespace, namespace);
        assert_eq!(row.credential_id, key);
        assert!(row.retired_at.is_none());
        let repeated = credential_success(&fixture.run(&args, true), "bind");
        assert_eq!(repeated.0, id);
        assert_eq!(credential_row(&db, &id).await, row);
    }
    assert_eq!(credential_counts(&db).await, (3, 3));
    db.close().await.expect("close database");
}

#[tokio::test]
async fn credential_binding_cli_invalid_credentials_and_config_do_not_leak_or_write() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let fixture = CredentialCliFixture::new(&db).await;
    let principal = Uuid::new_v4().to_string();
    for (owner, namespace, key) in [
        ("synthetic-private-key-value", "static_push_token", "first"),
        (principal.as_str(), "unknown", "synthetic-private-key-value"),
        (
            principal.as_str(),
            "static_push_token",
            "synthetic-config-secret-first",
        ),
        (principal.as_str(), "mono_account", "access-token:31"),
        (principal.as_str(), "mono_account", "ssh-key:31"),
        (principal.as_str(), "mono_account", "access-token:01"),
        (
            principal.as_str(),
            "mono_account",
            "access-token:9223372036854775808",
        ),
        (
            principal.as_str(),
            "mono_account",
            "username:synthetic-private-key-value",
        ),
    ] {
        credential_output(
            &fixture.run(
                &[
                    "traces",
                    "credentials",
                    "bind",
                    "--principal",
                    owner,
                    "--namespace",
                    namespace,
                    "--credential",
                    key,
                ],
                true,
            ),
            false,
        );
        assert_eq!(credential_counts(&db).await, (0, 0));
    }
    let mut text = std::fs::read_to_string(&fixture.config).expect("fixture config");
    text.push_str(
        "\n[[git.push_tokens]]\nname = \"first\"\ntoken = \"synthetic-private-key-value\"\n",
    );
    std::fs::write(&fixture.config, text).expect("invalid duplicate token config");
    assert!(
        credential_output(
            &fixture.run(
                &[
                    "traces",
                    "credentials",
                    "bind",
                    "--principal",
                    &principal,
                    "--namespace",
                    "static_push_token",
                    "--credential",
                    "first"
                ],
                true
            ),
            false
        )
        .contains("invalid maintenance configuration")
    );
    assert_eq!(credential_counts(&db).await, (0, 0));
    db.close().await.expect("close database");
}

#[tokio::test]
async fn credential_binding_cli_rotation_conflicts_and_retirement_keep_history() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let fixture = CredentialCliFixture::new(&db).await;
    let principal = Uuid::new_v4().to_string();
    let (old_id, _, _) = credential_success(
        &fixture.run(
            &[
                "traces",
                "credentials",
                "bind",
                "--principal",
                &principal,
                "--namespace",
                "static_push_token",
                "--credential",
                "first",
            ],
            true,
        ),
        "bind",
    );
    let old = credential_row(&db, &old_id).await;
    let losing_principal = Uuid::new_v4().to_string();
    credential_output(
        &fixture.run(
            &[
                "traces",
                "credentials",
                "bind",
                "--principal",
                &losing_principal,
                "--namespace",
                "static_push_token",
                "--credential",
                "first",
            ],
            true,
        ),
        false,
    );
    assert!(
        trace_principal::Entity::find_by_id(losing_principal)
            .one(&db)
            .await
            .expect("losing principal")
            .is_none()
    );
    assert_eq!(credential_counts(&db).await, (1, 1));
    let (destination, _, _) = credential_success(
        &fixture.run(
            &[
                "traces",
                "credentials",
                "bind",
                "--principal",
                &principal,
                "--namespace",
                "static_push_token",
                "--credential",
                "second",
            ],
            true,
        ),
        "bind",
    );
    for key in ["first", "second"] {
        credential_output(
            &fixture.run(
                &[
                    "traces",
                    "credentials",
                    "rotate",
                    "--binding",
                    &old_id,
                    "--namespace",
                    "static_push_token",
                    "--credential",
                    key,
                ],
                true,
            ),
            false,
        );
        assert_eq!(credential_row(&db, &old_id).await, old);
    }
    credential_success(
        &fixture.run(
            &["traces", "credentials", "retire", "--binding", &destination],
            true,
        ),
        "retire",
    );
    let (replacement, owner, state) = credential_success(
        &fixture.run(
            &[
                "traces",
                "credentials",
                "rotate",
                "--binding",
                &old_id,
                "--namespace",
                "static_push_token",
                "--credential",
                "third",
            ],
            true,
        ),
        "rotate",
    );
    assert_eq!(owner, principal);
    assert_eq!(state, "active");
    assert_ne!(replacement, old_id);
    let retired_old = credential_row(&db, &old_id).await;
    assert!(retired_old.retired_at.is_some());
    assert_eq!(retired_old.credential_id, old.credential_id);
    assert_eq!(retired_old.created_at, old.created_at);
    assert_eq!(
        credential_row(&db, &replacement).await.principal_id,
        principal
    );
    credential_output(
        &fixture.run(
            &[
                "traces",
                "credentials",
                "rotate",
                "--binding",
                &old_id,
                "--namespace",
                "static_push_token",
                "--credential",
                "second",
            ],
            true,
        ),
        false,
    );
    let missing = Uuid::new_v4().to_string();
    credential_output(
        &fixture.run(
            &["traces", "credentials", "retire", "--binding", &missing],
            true,
        ),
        false,
    );
    credential_output(
        &fixture.run(
            &[
                "traces",
                "credentials",
                "rotate",
                "--binding",
                &missing,
                "--namespace",
                "static_push_token",
                "--credential",
                "second",
            ],
            true,
        ),
        false,
    );
    let (_, _, state) = credential_success(
        &fixture.run(
            &["traces", "credentials", "retire", "--binding", &replacement],
            true,
        ),
        "retire",
    );
    assert_eq!(state, "retired");
    let retired = credential_row(&db, &replacement).await;
    credential_success(
        &fixture.run(
            &["traces", "credentials", "retire", "--binding", &replacement],
            true,
        ),
        "retire",
    );
    assert_eq!(credential_row(&db, &replacement).await, retired);
    assert_eq!(credential_row(&db, &old_id).await, retired_old);
    assert!(
        trace_credential_binding::Entity::find()
            .filter(trace_credential_binding::Column::RetiredAt.is_null())
            .all(&db)
            .await
            .expect("active bindings")
            .is_empty()
    );
    assert_eq!(credential_counts(&db).await, (1, 3));
    db.close().await.expect("close database");
}

#[tokio::test]
async fn credential_binding_cli_database_failure_rolls_back_rotation_and_redacts_error() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let fixture = CredentialCliFixture::new(&db).await;
    let principal = Uuid::new_v4().to_string();
    let (id, _, _) = credential_success(
        &fixture.run(
            &[
                "traces",
                "credentials",
                "bind",
                "--principal",
                &principal,
                "--namespace",
                "static_push_token",
                "--credential",
                "first",
            ],
            true,
        ),
        "bind",
    );
    let old = credential_row(&db, &id).await;
    db.execute_unprepared("CREATE FUNCTION reject_fixture_retire() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'synthetic-database-secret'; END $$; CREATE TRIGGER reject_fixture_retire BEFORE UPDATE ON trace_credential_binding FOR EACH ROW EXECUTE FUNCTION reject_fixture_retire()")
        .await.expect("transaction failure fixture");
    let text = credential_output(
        &fixture.run(
            &[
                "traces",
                "credentials",
                "rotate",
                "--binding",
                &id,
                "--namespace",
                "static_push_token",
                "--credential",
                "second",
            ],
            true,
        ),
        false,
    );
    assert!(text.contains("credential storage failed"));
    assert_eq!(credential_row(&db, &id).await, old);
    assert_eq!(credential_counts(&db).await, (1, 1));
    db.close().await.expect("close database");
}

async fn credential_barrier_pid(txn: &sea_orm::DatabaseTransaction) -> i32 {
    txn.query_one_raw(Statement::from_string(
        DatabaseBackend::Postgres,
        "SELECT pg_backend_pid() AS pid",
    ))
    .await
    .expect("barrier PID")
    .expect("PID row")
    .try_get("", "pid")
    .expect("PID")
}

async fn credential_wait_for_cli_lock_waiters(db: &sea_orm::DatabaseConnection, blocker: i32) {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    loop {
        let count: i64 = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "WITH RECURSIVE waits(pid, blocker) AS ( \
             SELECT pid, unnest(pg_blocking_pids(pid)) FROM pg_stat_activity \
             WHERE datname = current_database() UNION \
             SELECT waits.pid, unnest(pg_blocking_pids(waits.blocker)) FROM waits) \
             SELECT count(DISTINCT pid)::bigint AS n FROM waits WHERE blocker = $1",
                [blocker.into()],
            ))
            .await
            .expect("CLI wait graph")
            .expect("wait count")
            .try_get("", "n")
            .expect("wait count");
        if count >= 2 {
            return;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "both CLI transactions must reach the lock barrier"
        );
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
}

async fn credential_concurrent_bind_case(same_principal: bool) {
    use sea_orm::TransactionTrait;

    let (_traces, db) = traces_db::TracesDb::migrated().await;
    credential_sources(&db).await;
    let fixture = CredentialCliFixture::new(&db).await;
    let first = Uuid::new_v4().to_string();
    let second = if same_principal {
        first.clone()
    } else {
        Uuid::new_v4().to_string()
    };
    let barrier = db.begin().await.expect("source barrier");
    assert!(
        barrier
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT id FROM access_token WHERE id = 31 FOR UPDATE"
            ))
            .await
            .expect("hold source")
            .is_some()
    );
    let pid = credential_barrier_pid(&barrier).await;
    let left = fixture.spawn(
        &[
            "traces",
            "credentials",
            "bind",
            "--principal",
            &first,
            "--namespace",
            "mono_account",
            "--credential",
            "access-token:31",
        ],
        true,
    );
    let right = fixture.spawn(
        &[
            "traces",
            "credentials",
            "bind",
            "--principal",
            &second,
            "--namespace",
            "mono_account",
            "--credential",
            "access-token:31",
        ],
        true,
    );
    assert_ne!(left.child.id(), right.child.id());
    credential_wait_for_cli_lock_waiters(&db, pid).await;
    barrier.rollback().await.expect("release source barrier");
    let left = left.finish();
    let right = right.finish();
    if same_principal {
        let left = credential_success(&left, "bind");
        let right = credential_success(&right, "bind");
        assert_eq!(left, right);
        assert_eq!(left.1, first);
        assert_eq!(credential_row(&db, &left.0).await.principal_id, first);
    } else {
        assert_ne!(left.status.success(), right.status.success());
        let (success, failure, loser) = if left.status.success() {
            (&left, &right, &second)
        } else {
            (&right, &left, &first)
        };
        let (_, winner, state) = credential_success(success, "bind");
        assert_eq!(state, "active");
        assert_ne!(winner, *loser);
        assert!(credential_output(failure, false).contains("active binding"));
        assert!(
            trace_principal::Entity::find_by_id(loser.as_str())
                .one(&db)
                .await
                .expect("losing principal")
                .is_none()
        );
    }
    assert_eq!(credential_counts(&db).await, (1, 1));
    db.close().await.expect("close database");
}

#[tokio::test]
async fn credential_binding_cli_concurrent_new_principal_bind_is_idempotent() {
    credential_concurrent_bind_case(true).await;
}

#[tokio::test]
async fn credential_binding_cli_concurrent_owner_conflict_rolls_back_loser() {
    credential_concurrent_bind_case(false).await;
}

#[tokio::test]
async fn credential_binding_cli_concurrent_rotations_commit_only_one_replacement() {
    use sea_orm::TransactionTrait;

    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let fixture = CredentialCliFixture::new(&db).await;
    let principal = Uuid::new_v4().to_string();
    let (id, _, _) = credential_success(
        &fixture.run(
            &[
                "traces",
                "credentials",
                "bind",
                "--principal",
                &principal,
                "--namespace",
                "static_push_token",
                "--credential",
                "first",
            ],
            true,
        ),
        "bind",
    );
    let barrier = db.begin().await.expect("binding barrier");
    assert!(
        barrier
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT id FROM trace_credential_binding WHERE id = $1 FOR UPDATE",
                [id.clone().into()],
            ))
            .await
            .expect("hold binding")
            .is_some()
    );
    let pid = credential_barrier_pid(&barrier).await;
    let left = fixture.spawn(
        &[
            "traces",
            "credentials",
            "rotate",
            "--binding",
            &id,
            "--namespace",
            "static_push_token",
            "--credential",
            "second",
        ],
        true,
    );
    let right = fixture.spawn(
        &[
            "traces",
            "credentials",
            "rotate",
            "--binding",
            &id,
            "--namespace",
            "static_push_token",
            "--credential",
            "third",
        ],
        true,
    );
    assert_ne!(left.child.id(), right.child.id());
    credential_wait_for_cli_lock_waiters(&db, pid).await;
    barrier.rollback().await.expect("release binding barrier");
    let left = left.finish();
    let right = right.finish();
    assert_ne!(left.status.success(), right.status.success());
    let (success, failure) = if left.status.success() {
        (&left, &right)
    } else {
        (&right, &left)
    };
    let (replacement, owner, state) = credential_success(success, "rotate");
    assert_eq!(owner, principal);
    assert_eq!(state, "active");
    assert_ne!(replacement, id);
    assert!(credential_output(failure, false).contains("already been retired"));
    assert!(credential_row(&db, &id).await.retired_at.is_some());
    let replacement = credential_row(&db, &replacement).await;
    assert_eq!(replacement.principal_id, principal);
    assert!(replacement.retired_at.is_none());
    assert_eq!(credential_counts(&db).await, (1, 2));
    db.close().await.expect("close database");
}

async fn table_exists(db: &sea_orm::DatabaseConnection, table: &str) -> bool {
    let row = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("SELECT to_regclass('public.{table}')::text AS table_name"),
        ))
        .await
        .expect("catalog query")
        .expect("catalog row");
    row.try_get::<Option<String>>("", "table_name")
        .expect("table_name")
        .is_some()
}

#[tokio::test]
async fn schema_identity_principal_persists() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let id = Uuid::new_v4().to_string();
    trace_principal::ActiveModel {
        id: Set(id.clone()),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("insert principal");
    let loaded = trace_principal::Entity::find_by_id(id.clone())
        .one(&db)
        .await
        .expect("load principal")
        .expect("principal row");
    assert_eq!(loaded.id, id);
    db.close().await.expect("close traces database");
}

#[tokio::test]
async fn schema_identity_namespaces_are_independent() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let token_owner = Uuid::new_v4().to_string();
    let account_owner = Uuid::new_v4().to_string();
    for id in [&token_owner, &account_owner] {
        trace_principal::ActiveModel {
            id: Set(id.clone()),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(&db)
        .await
        .expect("insert principal");
    }
    let credential_id = "cred-synthetic-beta";
    for (principal_id, namespace) in [
        (token_owner.as_str(), "static_push_token"),
        (account_owner.as_str(), "mono_account"),
    ] {
        trace_credential_binding::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal_id.to_owned()),
            namespace: Set(namespace.to_owned()),
            credential_id: Set(credential_id.to_owned()),
            created_at: Set(Utc::now().fixed_offset()),
            retired_at: Set(None),
        }
        .insert(&db)
        .await
        .expect("insert binding");
    }
    let rows = trace_credential_binding::Entity::find()
        .filter(trace_credential_binding::Column::CredentialId.eq(credential_id))
        .all(&db)
        .await
        .expect("load bindings");
    assert_eq!(rows.len(), 2);
    db.close().await.expect("close traces database");
}

#[tokio::test]
async fn schema_identity_path_rebuild_keeps_code_and_capture_tables() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let path = "/team/rebuild";
    let first = trace_target::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        target_kind: Set("native".to_owned()),
        project_path: Set(path.to_owned()),
        backing_import_repo_id: Set(None),
        active: Set(true),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("first target");
    let mut inactive: trace_target::ActiveModel =
        trace_target::Entity::find_by_id(first.id.clone())
            .one(&db)
            .await
            .expect("load first")
            .expect("first row")
            .into();
    inactive.active = Set(false);
    inactive.update(&db).await.expect("deactivate");
    let rebuilt = trace_target::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        target_kind: Set("native".to_owned()),
        project_path: Set(path.to_owned()),
        backing_import_repo_id: Set(None),
        active: Set(true),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("rebuilt target");
    assert_ne!(first.id, rebuilt.id);
    assert!(table_exists(&db, "git_repo").await);
    assert!(table_exists(&db, "agent_capture_session").await);
    assert!(table_exists(&db, "trace_principal").await);
    db.close().await.expect("close traces database");
}

async fn published_stream(db: &sea_orm::DatabaseConnection) -> String {
    let principal_id = Uuid::new_v4().to_string();
    let target_id = Uuid::new_v4().to_string();
    trace_principal::ActiveModel {
        id: Set(principal_id.clone()),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(db)
    .await
    .expect("principal");
    trace_target::ActiveModel {
        id: Set(target_id.clone()),
        target_kind: Set("native".to_owned()),
        project_path: Set(format!("/pub/{target_id}")),
        backing_import_repo_id: Set(None),
        active: Set(true),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(db)
    .await
    .expect("target");
    trace_stream::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        principal_id: Set(principal_id),
        target_id: Set(target_id),
        source_repo_id: Set("source-opaque".to_owned()),
        epoch_id: Set(Uuid::new_v4().to_string()),
        hash_kind: Set("sha1".to_owned()),
        tip_oid: Set(None),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(db)
    .await
    .expect("stream")
    .id
}

#[tokio::test]
async fn schema_publication_stream_natural_key() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let principal_id = Uuid::new_v4().to_string();
    let target_id = Uuid::new_v4().to_string();
    let epoch_id = Uuid::new_v4().to_string();
    trace_principal::ActiveModel {
        id: Set(principal_id.clone()),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("principal");
    trace_target::ActiveModel {
        id: Set(target_id.clone()),
        target_kind: Set("native".to_owned()),
        project_path: Set(format!("/pub/{target_id}")),
        backing_import_repo_id: Set(None),
        active: Set(true),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("target");
    let first = trace_stream::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        principal_id: Set(principal_id.clone()),
        target_id: Set(target_id.clone()),
        source_repo_id: Set("source-opaque".to_owned()),
        epoch_id: Set(epoch_id.clone()),
        hash_kind: Set("sha1".to_owned()),
        tip_oid: Set(None),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("stream");
    let duplicate = trace_stream::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        principal_id: Set(principal_id),
        target_id: Set(target_id),
        source_repo_id: Set("source-opaque".to_owned()),
        epoch_id: Set(epoch_id),
        hash_kind: Set("sha1".to_owned()),
        tip_oid: Set(None),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await;
    assert!(duplicate.is_err(), "natural key is unique");
    let changed = db
        .execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE trace_stream SET hash_kind = 'sha256' WHERE id = $1",
            [first.id.into()],
        ))
        .await;
    assert!(changed.is_err(), "hash_kind is immutable");
    db.close().await.expect("close traces database");
}

#[tokio::test]
async fn schema_publication_ref_journal_unique() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let stream_id = published_stream(&db).await;
    trace_ingest_attempt::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        stream_id: Set(stream_id.clone()),
        idempotency_key: Set("attempt-1".to_owned()),
        state: Set("published".to_owned()),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("attempt");
    trace_ref_update::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        stream_id: Set(stream_id.clone()),
        ref_sequence: Set(1),
        idempotency_key: Set("journal-1".to_owned()),
        old_tip: Set(None),
        new_tip: Set("aabb".to_owned()),
        state: Set("pending".to_owned()),
        claim_until: Set(None),
        attempt_count: Set(0),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("journal");
    let same_sequence = trace_ref_update::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        stream_id: Set(stream_id),
        ref_sequence: Set(1),
        idempotency_key: Set("journal-2".to_owned()),
        old_tip: Set(None),
        new_tip: Set("ccdd".to_owned()),
        state: Set("pending".to_owned()),
        claim_until: Set(None),
        attempt_count: Set(0),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await;
    assert!(same_sequence.is_err(), "ref_sequence is unique");
    db.close().await.expect("close traces database");
}

#[tokio::test]
async fn schema_publication_keeps_code_and_capture_rows() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    db.execute_unprepared(
        "INSERT INTO git_repo (id, repo_path, repo_name, created_at, updated_at) \
         VALUES (91004, '/code/it', 'it', now(), now())",
    )
    .await
    .expect("code row");
    db.execute_unprepared(
        "INSERT INTO agent_capture_session (
            deployment_id, tenant_id, repo_id, producer_id, session_kind,
            client_session_id, completeness, created_at, updated_at
         ) VALUES (
            'dep', 'tenant', 'repo', 'producer', 'external_capture',
            'client-mtr03-it', 'complete', now(), now()
         )",
    )
    .await
    .expect("capture row");
    assert!(table_exists(&db, "trace_stream").await);
    assert!(table_exists(&db, "trace_ref_update").await);
    let code = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT count(*)::bigint AS n FROM git_repo WHERE id = 91004".to_owned(),
        ))
        .await
        .expect("count code")
        .expect("code row");
    let capture = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT count(*)::bigint AS n FROM agent_capture_session WHERE client_session_id = 'client-mtr03-it'".to_owned(),
        ))
        .await
        .expect("count capture")
        .expect("capture row");
    assert_eq!(code.try_get::<i64>("", "n").expect("n"), 1);
    assert_eq!(capture.try_get::<i64>("", "n").expect("n"), 1);
    db.close().await.expect("close traces database");
}

#[tokio::test]
async fn schema_projection_checkpoint_resource_and_fragment() {
    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let stream_id = published_stream(&db).await;
    let checkpoint = trace_checkpoint::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        stream_id: Set(stream_id.clone()),
        checkpoint_key: Set("ckpt-public".to_owned()),
        original_tree: Set("tree-public".to_owned()),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("checkpoint");
    let duplicate = trace_checkpoint::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        stream_id: Set(stream_id.clone()),
        checkpoint_key: Set("ckpt-public".to_owned()),
        original_tree: Set("tree-other".to_owned()),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await;
    assert!(duplicate.is_err(), "checkpoint key is unique in the stream");
    let changed = db
        .execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE trace_checkpoint SET original_tree = 'tree-mutated' WHERE id = $1",
            [checkpoint.id.clone().into()],
        ))
        .await;
    assert!(changed.is_err(), "original_tree is immutable");
    let resource = trace_resource::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        stream_id: Set(stream_id.clone()),
        checkpoint_id: Set(checkpoint.id.clone()),
        ordinal: Set(4),
        byte_start: Set(32),
        byte_end: Set(64),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("resource");
    let fragment = trace_fragment::ActiveModel {
        id: Set(Uuid::new_v4().to_string()),
        stream_id: Set(stream_id.clone()),
        content_digest: Set("digest-public".to_owned()),
        index_version: Set(1),
        body: Set("Hello".to_owned()),
        ascii_fold: Set("hello".to_owned()),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("fragment");
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_fragment_membership (
            id, fragment_id, stream_id, checkpoint_id, resource_id, created_at
         ) VALUES ($1, $2, $3, $4, $5, now())",
        [
            Uuid::new_v4().to_string().into(),
            fragment.id.clone().into(),
            stream_id.into(),
            checkpoint.id.into(),
            resource.id.clone().into(),
        ],
    ))
    .await
    .expect("membership");
    let loaded = trace_resource::Entity::find_by_id(resource.id)
        .one(&db)
        .await
        .expect("load resource")
        .expect("resource row");
    assert_eq!(
        (loaded.ordinal, loaded.byte_start, loaded.byte_end),
        (4, 32, 64)
    );
    let text = db
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT index_version, ascii_fold FROM trace_fragment WHERE id = $1",
            [fragment.id.into()],
        ))
        .await
        .expect("fragment sql")
        .expect("fragment row");
    assert_eq!(
        text.try_get::<i64>("", "index_version").expect("version"),
        1
    );
    assert_eq!(
        text.try_get::<String>("", "ascii_fold").expect("fold"),
        "hello"
    );
    let gin = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT count(*)::bigint AS n FROM pg_indexes \
             WHERE tablename = 'trace_fragment' AND indexdef ILIKE '%gin%'"
                .to_owned(),
        ))
        .await
        .expect("gin count")
        .expect("gin row");
    assert_eq!(gin.try_get::<i64>("", "n").expect("n"), 0);
    db.close().await.expect("close traces database");
}

const TRACE_SERVER_ID: &str = "00000000-0000-4000-8000-000000000050";

fn load_profile(path: &str) -> Config {
    let loaded = ConfigLoader::new(ConfigInput {
        cli_path: Some(PathBuf::from(path)),
        ..ConfigInput::default()
    })
    .load()
    .expect("resolve profile");
    let body = std::fs::read_to_string(&loaded.path).expect("read profile");
    // Sample storage-only mounts a deploy secret. Substitute only that
    // placeholder so the shipped `[traces]` table still loads through Config.
    let rendered = substitute_file_secrets(&body);
    Config::load_str(&rendered).unwrap_or_else(|err| panic!("load {path}: {err}"))
}

fn substitute_file_secrets(body: &str) -> String {
    let mut out = String::new();
    let mut rest = body;
    const OPEN: &str = "${file:";
    while let Some(start) = rest.find(OPEN) {
        let after = &rest[start + OPEN.len()..];
        let Some(end) = after.find('}') else {
            break;
        };
        out.push_str(&rest[..start]);
        out.push_str("fixture-token");
        rest = &after[end + 1..];
    }
    out.push_str(rest);
    out
}

fn sample_with_traces(replacement: &str) -> String {
    let body = std::fs::read_to_string("config/config.toml").expect("sample");
    let marker = "[traces]\nenabled = false\n";
    assert!(body.contains(marker), "sample traces block");
    body.replacen(marker, replacement, 1)
}

#[tokio::test]
async fn trace_config_model_profiles_stay_disabled() {
    for path in [
        "config/config.toml",
        "config/config-review.toml",
        "config/config-storage-only.toml",
        "config/config-storage-only.none.toml",
    ] {
        let config = load_profile(path);
        assert!(!config.traces.enabled, "{path}");
        assert!(config.traces.server_id.is_none(), "{path}");
        assert!(config.traces.scope.is_none(), "{path}");
    }
}

#[tokio::test]
async fn trace_config_model_explicit_enable_keeps_configured_server_id() {
    let rendered = sample_with_traces(&format!(
        "[traces]\nenabled = true\nserver_id = \"{TRACE_SERVER_ID}\"\nscope = \"fixture-a\"\n"
    ));
    let first = Config::load_str(&rendered).expect("first load");
    let second = Config::load_str(&rendered).expect("second load");
    first.validate().expect("explicit enable validates");
    second.validate().expect("second load validates");
    assert!(first.traces.enabled);
    assert_eq!(first.traces.server_id.as_deref(), Some(TRACE_SERVER_ID));
    assert_eq!(first.traces.scope.as_deref(), Some("fixture-a"));
    assert_eq!(first.traces.server_id, second.traces.server_id);
    assert_eq!(first.traces.scope, second.traces.scope);
}

#[tokio::test]
async fn trace_config_model_enabled_without_server_id_is_rejected() {
    let rendered = sample_with_traces("[traces]\nenabled = true\n");
    let config = Config::load_str(&rendered).expect("toml parses");
    let error = config.validate().expect_err("enabled requires server_id");
    let text = error.to_string();
    assert!(
        text.contains("traces.server_id"),
        "rejection names server_id: {text}"
    );
}

#[tokio::test]
async fn trace_config_model_rejects_budget_override() {
    let rendered = sample_with_traces("[traces]\nenabled = false\nmax_object_bytes = 1\n");
    let error = Config::load_str(&rendered).expect_err("budget key is unknown");
    let text = error.to_string();
    assert!(
        text.contains("max_object_bytes") || text.contains("unknown"),
        "unknown budget field: {text}"
    );
}

#[tokio::test]
async fn trace_config_model_reload_classifies_traces() {
    let current = load_profile("config/config.toml");
    let handle = ConfigHandle::new(current);
    let before = handle.snapshot().expect("snapshot");
    let mut candidate = before.as_ref().clone();
    candidate.traces.enabled = true;
    candidate.traces.server_id = Some(TRACE_SERVER_ID.to_owned());
    candidate.traces.scope = Some("fixture-a".to_owned());
    let report = handle.reload(candidate).expect("reload");
    assert!(report.restart_required_fields.contains(&"traces.enabled"));
    assert!(report.restart_required_fields.contains(&"traces.server_id"));
    assert!(report.restart_required_fields.contains(&"traces.scope"));
    let after = handle.snapshot().expect("snapshot after reload");
    assert!(!after.traces.enabled);
    assert!(after.traces.server_id.is_none());
    assert!(after.traces.scope.is_none());
}

#[tokio::test]
async fn import_target_remove_blackbox_deactivates_matching_target() {
    use std::{
        process::{Command, Stdio},
        time::{Duration, Instant},
    };

    use sea_orm::{ActiveModelTrait, DatabaseBackend, Statement};
    use url::Url;

    let (traces, db) = traces_db::TracesDb::migrated().await;
    let database_name: String = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT current_database() AS name".to_owned(),
        ))
        .await
        .expect("database name")
        .expect("row")
        .try_get("", "name")
        .expect("name");
    let admin = std::env::var("MEGA_DATABASE__DB_URL").unwrap_or_else(|_| {
        "postgres://mega2:mega2_test_password@127.0.0.1:15432/mega2".to_owned()
    });
    let mut database_url = Url::parse(&admin).expect("admin url");
    database_url.set_path(&database_name);
    let database_url = database_url.to_string();
    let temp = tempfile::tempdir().expect("temp");
    let config_path = temp.path().join("config.toml");
    std::fs::copy(
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
        &config_path,
    )
    .expect("copy config");
    let port = std::net::TcpListener::bind("127.0.0.1:0")
        .expect("port")
        .local_addr()
        .expect("addr")
        .port();
    let stdout_path = temp.path().join("service.out");
    let stderr_path = temp.path().join("service.err");
    snowflake::confirm(
        std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
            .arg("--config")
            .arg(&config_path)
            .env("MEGA_DATABASE__DB_URL", &database_url)
            .env("MEGA_DATABASE__DB_TYPE", "postgres")
            .env("MEGA_BASE_DIR", temp.path())
            .env("MEGA_CACHE_DIR", temp.path().join("cache"))
            .env("MEGA_REDIS__URL", snowflake::redis_url()),
    );
    let mut service = Command::new(env!("CARGO_BIN_EXE_mega2"))
        .arg("--config")
        .arg(&config_path)
        .args(["service", "http", "--host", "127.0.0.1", "-p"])
        .arg(port.to_string())
        .env("MEGA_DATABASE__DB_URL", &database_url)
        .env("MEGA_REDIS__URL", snowflake::redis_url())
        .env("MEGA_DATABASE__DB_TYPE", "postgres")
        .env("MEGA_BASE_DIR", temp.path())
        .env("MEGA_CACHE_DIR", temp.path().join("cache"))
        .env("MEGA_LOG__PRINT_STD", "true")
        .stdout(Stdio::from(
            std::fs::File::create(&stdout_path).expect("stdout"),
        ))
        .stderr(Stdio::from(
            std::fs::File::create(&stderr_path).expect("stderr"),
        ))
        .spawn()
        .expect("spawn service");
    let deadline = Instant::now() + Duration::from_secs(180);
    let ready = loop {
        if Instant::now() >= deadline {
            break false;
        }
        if service.try_wait().expect("poll service").is_some() {
            break false;
        }
        let count: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS n FROM mega_refs".to_owned(),
            ))
            .await
            .expect("count refs")
            .expect("row")
            .try_get("", "n")
            .expect("n");
        if count > 0 {
            break true;
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    };
    let _ = service.kill();
    let _ = service.wait();
    assert!(
        ready,
        "service did not initialize\nstdout:\n{}\nstderr:\n{}",
        std::fs::read_to_string(&stdout_path).unwrap_or_default(),
        std::fs::read_to_string(&stderr_path).unwrap_or_default()
    );

    let path = "/third-party/blackbox";
    let repo_id = 910_048_i64;
    let target_id = Uuid::new_v4().to_string();
    mega2_core::git_repo::ActiveModel {
        id: Set(repo_id),
        repo_path: Set(path.to_owned()),
        repo_name: Set("blackbox".to_owned()),
        created_at: Set(Utc::now().naive_utc()),
        updated_at: Set(Utc::now().naive_utc()),
    }
    .insert(&db)
    .await
    .expect("seed repo");
    trace_target::ActiveModel {
        id: Set(target_id.clone()),
        target_kind: Set("import".to_owned()),
        project_path: Set(path.to_owned()),
        backing_import_repo_id: Set(Some(repo_id.to_string())),
        active: Set(true),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("seed target");

    let remove = Command::new(env!("CARGO_BIN_EXE_mega2"))
        .arg("--config")
        .arg(&config_path)
        .args(["import-repo", "remove", "--path", path, "--yes"])
        .env("MEGA_DATABASE__DB_URL", &database_url)
        .env("MEGA_REDIS__URL", snowflake::redis_url())
        .env("MEGA_DATABASE__DB_TYPE", "postgres")
        .env("MEGA_BASE_DIR", temp.path())
        .env("MEGA_CACHE_DIR", temp.path().join("cache"))
        .env("MEGA_LOG__PRINT_STD", "true")
        .output()
        .expect("run remove");
    let stdout = String::from_utf8_lossy(&remove.stdout);
    let stderr = String::from_utf8_lossy(&remove.stderr);
    assert!(
        remove.status.success(),
        "remove failed\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stdout.contains(&format!("removed {path}")),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    let retired = trace_target::Entity::find_by_id(&target_id)
        .one(&db)
        .await
        .expect("load")
        .expect("target");
    assert!(!retired.active);
    let generation: i64 = db
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT COALESCE(MAX((metadata->>'binding_generation')::bigint), 1) AS generation
             FROM audit_logs WHERE metadata->>'trace_target_id' = $1",
            [target_id.clone().into()],
        ))
        .await
        .expect("generation")
        .expect("row")
        .try_get("", "generation")
        .expect("generation");
    assert_eq!(generation, 2);
    let repo_left: i64 = db
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT count(*)::bigint AS n FROM git_repo WHERE id = $1",
            [repo_id.into()],
        ))
        .await
        .expect("repo count")
        .expect("row")
        .try_get("", "n")
        .expect("n");
    assert_eq!(repo_left, 0);

    let replacement = Uuid::new_v4().to_string();
    trace_target::ActiveModel {
        id: Set(replacement.clone()),
        target_kind: Set("import".to_owned()),
        project_path: Set(path.to_owned()),
        backing_import_repo_id: Set(Some("910049".to_owned())),
        active: Set(true),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("replacement target");
    let again = Command::new(env!("CARGO_BIN_EXE_mega2"))
        .arg("--config")
        .arg(&config_path)
        .args(["import-repo", "remove", "--path", path, "--yes"])
        .env("MEGA_DATABASE__DB_URL", &database_url)
        .env("MEGA_REDIS__URL", snowflake::redis_url())
        .env("MEGA_DATABASE__DB_TYPE", "postgres")
        .env("MEGA_BASE_DIR", temp.path())
        .env("MEGA_CACHE_DIR", temp.path().join("cache"))
        .env("MEGA_LOG__PRINT_STD", "true")
        .output()
        .expect("run continuation");
    let again_out = String::from_utf8_lossy(&again.stdout);
    let again_err = String::from_utf8_lossy(&again.stderr);
    assert!(
        again.status.success(),
        "second remove failed\nstdout:\n{again_out}\nstderr:\n{again_err}"
    );
    let kept = trace_target::Entity::find_by_id(&replacement)
        .one(&db)
        .await
        .expect("load replacement")
        .expect("replacement");
    assert!(kept.active);
    assert_eq!(kept.id, replacement);
    let _ = traces;
}

fn rebind_output(
    cwd: &std::path::Path,
    args: &[&str],
    env: &[(&str, Option<&str>)],
) -> std::process::Output {
    let mut command = std::process::Command::new(env!("CARGO_BIN_EXE_mega2"));
    command
        .current_dir(cwd)
        .args(args)
        .env("MEGA_LOG__PRINT_STD", "true")
        .env_remove("MEGA_CONFIG")
        .env_remove("MEGA_PROFILE");
    for (key, value) in env {
        match value {
            Some(value) => {
                command.env(key, value);
            }
            None => {
                command.env_remove(key);
            }
        }
    }
    command.output().expect("spawn mega2")
}

fn rebind_text(output: &std::process::Output) -> (String, String) {
    (
        String::from_utf8_lossy(&output.stdout).into_owned(),
        String::from_utf8_lossy(&output.stderr).into_owned(),
    )
}

#[test]
fn rebind_target_cli_help_lists_parent_and_subcommand() {
    let cwd = tempfile::tempdir().expect("cwd");
    let parent = rebind_output(cwd.path(), &["traces", "--help"], &[]);
    let (stdout, stderr) = rebind_text(&parent);
    assert!(
        parent.status.success(),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(stdout.contains("rebind-target"), "{stdout}");
    let child = rebind_output(cwd.path(), &["traces", "rebind-target", "--help"], &[]);
    let (stdout, stderr) = rebind_text(&child);
    assert!(
        child.status.success(),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(stdout.contains("--target"), "{stdout}");
    assert!(stdout.contains("--path"), "{stdout}");
}

#[test]
fn rebind_target_cli_refuses_unnamed_or_missing_config() {
    let root = tempfile::tempdir().expect("root");
    let cwd = root.path().join("cwd");
    let base = root.path().join("base");
    std::fs::create_dir_all(&cwd).expect("cwd");
    std::fs::create_dir_all(&base).expect("base");
    let missing = rebind_output(
        &cwd,
        &[
            "traces",
            "rebind-target",
            "--target",
            "00000000-0000-0000-0000-000000000001",
            "--path",
            "/project",
        ],
        &[("MEGA_BASE_DIR", Some(base.to_str().expect("utf-8")))],
    );
    let (stdout, stderr) = rebind_text(&missing);
    assert!(
        !missing.status.success(),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stderr.contains("will not generate a default"),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(!base.join("etc/config.toml").exists());
    assert!(!cwd.join("config/config.toml").exists());

    let discovered = cwd.join("config");
    std::fs::create_dir_all(&discovered).expect("config dir");
    std::fs::copy(
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
        discovered.join("config.toml"),
    )
    .expect("copy cwd config");
    let cwd_config = rebind_output(
        &cwd,
        &[
            "traces",
            "rebind-target",
            "--target",
            "00000000-0000-0000-0000-000000000001",
            "--path",
            "/project",
        ],
        &[("MEGA_BASE_DIR", Some(base.to_str().expect("utf-8")))],
    );
    let (stdout, stderr) = rebind_text(&cwd_config);
    assert!(
        !cwd_config.status.success(),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stderr.contains("was not named") && stderr.contains("source: cwd"),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
}

#[tokio::test]
async fn rebind_target_cli_rebinds_existing_target_and_rejects_bad_paths() {
    use std::{
        process::Stdio,
        time::{Duration, Instant},
    };

    use sea_orm::{ActiveModelTrait, DatabaseBackend, Statement};
    use url::Url;

    let (_traces, db) = traces_db::TracesDb::migrated().await;
    let database_name: String = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT current_database() AS name".to_owned(),
        ))
        .await
        .expect("database name")
        .expect("row")
        .try_get("", "name")
        .expect("name");
    let admin = std::env::var("MEGA_DATABASE__DB_URL").unwrap_or_else(|_| {
        "postgres://mega2:mega2_test_password@127.0.0.1:15432/mega2".to_owned()
    });
    let mut database_url = Url::parse(&admin).expect("admin url");
    database_url.set_path(&database_name);
    let database_url = database_url.to_string();
    let temp = tempfile::tempdir().expect("temp");
    let config_path = temp.path().join("config.toml");
    std::fs::copy(
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
        &config_path,
    )
    .expect("copy config");
    let port = std::net::TcpListener::bind("127.0.0.1:0")
        .expect("port")
        .local_addr()
        .expect("addr")
        .port();
    let stdout_path = temp.path().join("service.out");
    let stderr_path = temp.path().join("service.err");
    snowflake::confirm(
        std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
            .arg("--config")
            .arg(&config_path)
            .env("MEGA_DATABASE__DB_URL", &database_url)
            .env("MEGA_DATABASE__DB_TYPE", "postgres")
            .env("MEGA_BASE_DIR", temp.path())
            .env("MEGA_CACHE_DIR", temp.path().join("cache"))
            .env("MEGA_REDIS__URL", snowflake::redis_url()),
    );
    let mut service = std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
        .arg("--config")
        .arg(&config_path)
        .args(["service", "http", "--host", "127.0.0.1", "-p"])
        .arg(port.to_string())
        .env("MEGA_DATABASE__DB_URL", &database_url)
        .env("MEGA_REDIS__URL", snowflake::redis_url())
        .env("MEGA_DATABASE__DB_TYPE", "postgres")
        .env("MEGA_BASE_DIR", temp.path())
        .env("MEGA_CACHE_DIR", temp.path().join("cache"))
        .env("MEGA_LOG__PRINT_STD", "true")
        .env_remove("MEGA_CONFIG")
        .stdout(Stdio::from(
            std::fs::File::create(&stdout_path).expect("stdout"),
        ))
        .stderr(Stdio::from(
            std::fs::File::create(&stderr_path).expect("stderr"),
        ))
        .spawn()
        .expect("spawn service");
    let deadline = Instant::now() + Duration::from_secs(180);
    let ready = loop {
        if Instant::now() >= deadline || service.try_wait().expect("poll service").is_some() {
            break false;
        }
        let count: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS n FROM mega_refs".to_owned(),
            ))
            .await
            .expect("count refs")
            .expect("row")
            .try_get("", "n")
            .expect("n");
        if count > 0 {
            break true;
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    };
    let _ = service.kill();
    let _ = service.wait();
    assert!(
        ready,
        "service did not initialize\nstdout:\n{}\nstderr:\n{}",
        std::fs::read_to_string(&stdout_path).unwrap_or_default(),
        std::fs::read_to_string(&stderr_path).unwrap_or_default()
    );

    let target_id = Uuid::new_v4().to_string();
    trace_target::ActiveModel {
        id: Set(target_id.clone()),
        target_kind: Set("native".to_owned()),
        project_path: Set("/project".to_owned()),
        backing_import_repo_id: Set(None),
        active: Set(true),
        created_at: Set(Utc::now().fixed_offset()),
    }
    .insert(&db)
    .await
    .expect("seed target");

    let config = config_path.to_str().expect("utf-8 config");
    let base = temp.path().to_str().expect("utf-8 base");
    let run = |args: &[&str], mega_config: bool| {
        let mut command = std::process::Command::new(env!("CARGO_BIN_EXE_mega2"));
        command
            .current_dir(temp.path())
            .env("MEGA_DATABASE__DB_URL", &database_url)
            .env("MEGA_REDIS__URL", snowflake::redis_url())
            .env("MEGA_DATABASE__DB_TYPE", "postgres")
            .env("MEGA_BASE_DIR", base)
            .env("MEGA_CACHE_DIR", temp.path().join("cache"))
            .env("MEGA_LOG__PRINT_STD", "true")
            .env_remove("MEGA_PROFILE");
        if mega_config {
            command.env("MEGA_CONFIG", config);
        } else {
            command.env_remove("MEGA_CONFIG");
            command.arg("--config").arg(config);
        }
        command.args(args).output().expect("run rebind")
    };

    let moved = run(
        &[
            "traces",
            "rebind-target",
            "--target",
            &target_id,
            "--path",
            "/third-party",
        ],
        false,
    );
    let (stdout, stderr) = rebind_text(&moved);
    assert!(
        moved.status.success(),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stdout
            .lines()
            .any(|line| line == format!("rebound {target_id} /third-party")),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    let row = trace_target::Entity::find_by_id(&target_id)
        .one(&db)
        .await
        .expect("load")
        .expect("target");
    assert_eq!(row.project_path, "/third-party");
    assert_eq!(row.id, target_id);
    assert!(row.active);

    let slash = run(
        &[
            "traces",
            "rebind-target",
            "--target",
            &target_id,
            "--path",
            "/third-party/",
        ],
        false,
    );
    let (stdout, stderr) = rebind_text(&slash);
    assert!(
        !slash.status.success(),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stderr.contains("not a canonical project path"),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    let row = trace_target::Entity::find_by_id(&target_id)
        .one(&db)
        .await
        .expect("load after slash")
        .expect("target");
    assert_eq!(row.project_path, "/third-party");

    let missing_path = run(
        &[
            "traces",
            "rebind-target",
            "--target",
            &target_id,
            "--path",
            "/project/missing",
        ],
        false,
    );
    let (stdout, stderr) = rebind_text(&missing_path);
    assert!(
        !missing_path.status.success(),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stderr.contains("not an existing directory"),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    let row = trace_target::Entity::find_by_id(&target_id)
        .one(&db)
        .await
        .expect("load after missing path")
        .expect("target");
    assert_eq!(row.project_path, "/third-party");

    let unknown = "00000000-0000-0000-0000-000000000099";
    let missing_target = run(
        &[
            "traces",
            "rebind-target",
            "--target",
            unknown,
            "--path",
            "/project",
        ],
        false,
    );
    let (stdout, stderr) = rebind_text(&missing_target);
    assert!(
        !missing_target.status.success(),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stderr.contains("target does not exist"),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        trace_target::Entity::find_by_id(unknown)
            .one(&db)
            .await
            .expect("lookup unknown")
            .is_none()
    );

    let via_env = run(
        &[
            "traces",
            "rebind-target",
            "--target",
            &target_id,
            "--path",
            "/project",
        ],
        true,
    );
    let (stdout, stderr) = rebind_text(&via_env);
    assert!(
        via_env.status.success(),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    let row = trace_target::Entity::find_by_id(&target_id)
        .one(&db)
        .await
        .expect("load after env rebind")
        .expect("target");
    assert_eq!(row.id, target_id);
    assert_eq!(row.project_path, "/project");
    assert!(row.active);
}

#[allow(
    dead_code,
    reason = "shared git-cli helper also contains SSH/LFS/auth probes unused by traces HTTP cases"
)]
#[path = "common/git_cli.rs"]
mod git_cli;

mod disabled_http {
    use std::{
        collections::{BTreeMap, BTreeSet},
        fs,
        panic::AssertUnwindSafe,
        path::Path,
        process::{Child, Command, Stdio},
        time::{Duration, Instant},
    };

    use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
    use futures::FutureExt;
    use sea_orm::{AccessMode, IsolationLevel, TransactionTrait};
    use sha2::{Digest, Sha256};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    use super::*;

    const LIMIT: Duration = Duration::from_secs(90);
    const SENTINEL: &[u8] = b"mtr94 ordinary Git sentinel\n";
    const SYNTHETIC_BASIC: &str = "Basic bXRyOTQ6c3ludGhldGljLWludmFsaWQtdG9rZW4=";
    const SYNTHETIC_BEARER: &str = "Bearer mtr94-synthetic-invalid-token";
    const LFS_CONTENT_TYPE: &str = "application/vnd.git-lfs+json";
    type Snapshot = BTreeMap<String, Vec<String>>;

    #[derive(Clone, Copy)]
    pub enum Endpoint {
        Discovery,
        ReceiveDiscovery,
        Upload,
        Receive,
    }

    impl Endpoint {
        fn method(self) -> &'static str {
            match self {
                Self::Discovery | Self::ReceiveDiscovery => "GET",
                Self::Upload | Self::Receive => "POST",
            }
        }

        fn content_type(self) -> Option<&'static str> {
            match self {
                Self::Discovery | Self::ReceiveDiscovery => None,
                Self::Upload => Some("application/x-git-upload-pack-request"),
                Self::Receive => Some("application/x-git-receive-pack-request"),
            }
        }

        fn suffix(self) -> &'static str {
            match self {
                Self::Discovery => "/info/refs?service=git-upload-pack",
                Self::ReceiveDiscovery => "/info/refs?service=git-receive-pack",
                Self::Upload => "/git-upload-pack",
                Self::Receive => "/git-receive-pack",
            }
        }
    }

    struct OwnedChild(Option<Child>);

    impl OwnedChild {
        fn spawn(command: &mut Command) -> Self {
            Self(Some(
                command.spawn().expect("spawn isolated fixture process"),
            ))
        }

        fn stop(&mut self) {
            if let Some(mut child) = self.0.take() {
                let _ = child.kill();
                child.wait().expect("reap isolated fixture process");
            }
        }

        async fn require_success(&mut self) {
            let deadline = Instant::now() + LIMIT;
            loop {
                let child = self.0.as_mut().expect("owned child");
                if let Some(status) = child.try_wait().expect("poll fixture process") {
                    self.0.take();
                    assert!(status.success(), "fixture command failed: {status}");
                    return;
                }
                assert!(Instant::now() < deadline, "fixture command exceeded 90s");
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
        }
    }

    impl Drop for OwnedChild {
        fn drop(&mut self) {
            self.stop();
        }
    }

    struct Fixture {
        binary: PathBuf,
        temp: tempfile::TempDir,
        shared: tempfile::TempDir,
        database_url: String,
        db: sea_orm::DatabaseConnection,
        service: OwnedChild,
        port: u16,
        scope: String,
        epoch: String,
        epoch_sha256: String,
        scope_sha256: String,
        source: String,
        tip: String,
        pack: Vec<u8>,
        traces_auth: bool,
        static_auth: bool,
        object_format: String,
    }

    fn fixture_file_sha256(path: &Path) -> String {
        let mut file = fs::File::open(path).expect("open pinned fixture input");
        let mut digest = Sha256::new();
        let mut buffer = [0; 64 * 1024];
        loop {
            let size =
                std::io::Read::read(&mut file, &mut buffer).expect("hash pinned fixture input");
            if size == 0 {
                break;
            }
            digest.update(&buffer[..size]);
        }
        hex::encode(digest.finalize())
    }

    struct ProviderBridgeChild(Option<Child>);

    impl Drop for ProviderBridgeChild {
        fn drop(&mut self) {
            let Some(mut child) = self.0.take() else {
                return;
            };
            if matches!(child.try_wait(), Ok(Some(_))) {
                return;
            }
            #[cfg(unix)]
            {
                let group = i32::try_from(child.id()).expect("owned provider process group");
                // This unreaped child was created as its own group leader;
                // its PID cannot be reused while we signal its owned group.
                unsafe {
                    libc::kill(-group, libc::SIGTERM);
                }
                let deadline = Instant::now() + Duration::from_secs(5);
                loop {
                    if matches!(child.try_wait(), Ok(Some(_))) {
                        return;
                    }
                    if Instant::now() >= deadline {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(20));
                }
                unsafe {
                    libc::kill(-group, libc::SIGKILL);
                }
            }
            #[cfg(not(unix))]
            {
                let _ = child.kill();
            }
            child.wait().expect("reap owned provider bridge");
        }
    }

    async fn qualify_fixture_local_root(fixture: &Fixture) {
        // Normal repository tests remain self-contained. Formal MTR92/C
        // windows require and pin both environment inputs in their runner.
        let Some(manifest_path) = std::env::var_os("MEGA2_MTR92_PROVIDER_QUALIFICATION_MANIFEST")
        else {
            return;
        };
        let manifest_path = PathBuf::from(manifest_path);
        assert!(
            manifest_path.is_absolute(),
            "explicit provider manifest path"
        );
        let manifest_bytes = fs::read(&manifest_path).expect("provider qualification manifest");
        let manifest_sha = hex::encode(Sha256::digest(&manifest_bytes));
        let manifest: serde_json::Value =
            serde_json::from_slice(&manifest_bytes).expect("provider manifest JSON");
        assert_eq!(manifest["schema_version"].as_u64(), Some(1));
        assert_eq!(
            manifest["kind"].as_str(),
            Some("mega2-local-provider-qualification")
        );
        assert_eq!(
            manifest["local_requires_exact_fixture_probe"].as_bool(),
            Some(true)
        );
        let bridge = &manifest["bridge"];
        let text = |value: &serde_json::Value| {
            value.as_str().expect("provider manifest string").to_owned()
        };
        let script = PathBuf::from(text(&bridge["script_path"]));
        let python = PathBuf::from(text(&bridge["python_path"]));
        let artifact = PathBuf::from(text(&manifest["archived_libtest"]["path"]));
        assert!(script.is_absolute() && python.is_absolute() && artifact.is_absolute());
        assert_eq!(fixture_file_sha256(&script), text(&bridge["script_sha256"]));
        assert_eq!(fixture_file_sha256(&python), text(&bridge["python_sha256"]));
        assert_eq!(
            fixture_file_sha256(&artifact),
            text(&manifest["archived_libtest"]["sha256"])
        );
        let seconds = bridge["total_budget_seconds"]
            .as_u64()
            .expect("declared provider bridge budget");
        assert!(
            (1..=180).contains(&seconds),
            "provider bridge keeps its declared aggregate budget"
        );
        let archive = PathBuf::from(
            std::env::var_os("MEGA2_MTR92_PROVIDER_ROOT_RECEIPTS")
                .expect("provider manifest requires durable receipt archive"),
        );
        assert!(archive.is_absolute());
        let archive_metadata =
            fs::symlink_metadata(&archive).expect("existing durable provider archive");
        assert!(archive_metadata.is_dir() && !archive_metadata.file_type().is_symlink());
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(archive_metadata.permissions().mode() & 0o777, 0o700);
        }
        let root = fixture.temp.path().join("objects");
        assert!(
            !root.exists(),
            "a new fixture owns its fresh exact object root"
        );
        let mut directory = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            directory.mode(0o700);
        }
        directory
            .create(&root)
            .expect("create exact fixture Local root");
        let root = root.canonicalize().expect("canonical fixture Local root");
        let receipt_dir = archive
            .canonicalize()
            .expect("canonical durable provider archive")
            .join(format!("fixture-{}", Uuid::new_v4()));
        assert!(!receipt_dir.exists());
        let receipt_path = receipt_dir.join("ROOT-RECEIPT.json");
        let mut command = Command::new(&python);
        command
            .env_clear()
            .current_dir(fixture.temp.path())
            .env("PATH", std::env::var_os("PATH").unwrap_or_default())
            .arg(&script)
            .arg("--manifest")
            .arg(&manifest_path)
            .arg("--root")
            .arg(&root)
            .arg("--receipt-dir")
            .arg(&receipt_dir)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::from(
                fs::File::create(fixture.temp.path().join("provider-bridge.stderr"))
                    .expect("private provider bridge stderr"),
            ));
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            command.process_group(0);
        }
        let mut child = ProviderBridgeChild(Some(
            command
                .spawn()
                .expect("start pinned exact-root provider bridge"),
        ));
        // The bridge's 180s includes its internal 20s cleanup reserve. The
        // outer 5s allows its controlled stop receipt; Drop owns TERM/KILL.
        let deadline = Instant::now() + Duration::from_secs(seconds + 5);
        let status = loop {
            if let Some(status) = child
                .0
                .as_mut()
                .expect("owned provider bridge")
                .try_wait()
                .expect("poll provider bridge")
            {
                child.0.take();
                break status;
            }
            assert!(
                Instant::now() < deadline,
                "provider bridge exceeded declared budget plus 5s closeout"
            );
            tokio::time::sleep(Duration::from_millis(20)).await;
        };
        assert!(
            status.success(),
            "exact-root provider qualification failed: {status}"
        );
        let receipt_bytes = fs::read(&receipt_path).expect("actual exact-root provider receipt");
        let receipt: serde_json::Value =
            serde_json::from_slice(&receipt_bytes).expect("exact-root receipt JSON");
        assert_eq!(receipt["accepted"].as_bool(), Some(true));
        assert_eq!(receipt["total_cases"].as_u64(), Some(16));
        assert_eq!(receipt["completed_cases"].as_u64(), Some(16));
        assert_eq!(
            receipt["cases"]
                .as_array()
                .expect("exact-root actual cases")
                .len(),
            16
        );
        assert_eq!(
            receipt["local_root"]["canonical_path"].as_str(),
            root.to_str()
        );
        assert_eq!(
            receipt["local_root_after"]["canonical_path"].as_str(),
            root.to_str()
        );
        for key in ["device", "inode", "uid", "gid", "mode"] {
            assert_eq!(receipt["local_root"][key], receipt["local_root_after"][key]);
        }
        assert_eq!(
            receipt["cleanup"]["all_owned_keys_absent"].as_bool(),
            Some(true)
        );
        assert_eq!(
            receipt["cleanup"]["all_children_reaped"].as_bool(),
            Some(true)
        );
        assert!(
            receipt["cleanup"]["errors"]
                .as_array()
                .expect("provider cleanup errors")
                .is_empty()
        );
        assert!(
            receipt["errors"]
                .as_array()
                .expect("provider errors")
                .is_empty()
        );
        assert_eq!(
            receipt["manifest_sha256"].as_str(),
            Some(manifest_sha.as_str())
        );
        assert_eq!(receipt["bridge_sha256"], bridge["script_sha256"]);
        assert_eq!(
            receipt["artifact_sha256"],
            manifest["archived_libtest"]["sha256"]
        );
        assert_eq!(
            receipt["provider_source_before_sha256"],
            receipt["provider_source_after_sha256"]
        );
        let summary = serde_json::json!({
            "schema_version": 1,
            "root_path": root.to_str().expect("UTF8 fixture root"),
            "root_sha256": hex::encode(Sha256::digest(root.to_str().expect("UTF8 fixture root").as_bytes())),
            "receipt_path": receipt_path,
            "receipt_sha256": hex::encode(Sha256::digest(&receipt_bytes)),
            "manifest_sha256": manifest_sha,
            "cases": 16,
        });
        // Direct stderr avoids splitting libtest's partial stdout identity.
        let mut stderr = std::io::stderr().lock();
        std::io::Write::write_all(
            &mut stderr,
            format!("MTR92_PROVIDER_ROOT_OK {summary}\n").as_bytes(),
        )
        .expect("write provider root receipt marker");
        std::io::Write::flush(&mut stderr).expect("flush provider root receipt marker");
    }

    impl Fixture {
        async fn new(db: &sea_orm::DatabaseConnection) -> Self {
            assert!(!git_cli::git_cli_skip_requested(), "Docker Git is required");
            assert_ne!(
                std::env::var("MEGA2_IT_ALLOW_HOST_GIT").as_deref(),
                Ok("1"),
                "host Git fallback is not this oracle"
            );
            git_cli::require_git_cli_runner();
            let work = git_cli::git_cli_workdir();
            fs::create_dir_all(&work).expect("shared Git work root");
            let shared = tempfile::Builder::new()
                .prefix("traces-http-")
                .tempdir_in(work)
                .expect("isolated Docker Git workdir");
            let temp = tempfile::tempdir().expect("HTTP fixture directory");
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                fs::set_permissions(temp.path(), fs::Permissions::from_mode(0o700))
                    .expect("make the owned fixture directory private");
            }
            let mut config: toml::Value = toml::from_str(
                &fs::read_to_string(
                    Path::new(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
                )
                .expect("read fixture config"),
            )
            .expect("parse fixture config");
            config
                .get_mut("git")
                .and_then(toml::Value::as_table_mut)
                .expect("Git config table")
                .remove("push_auth");
            fs::write(
                temp.path().join("config.toml"),
                toml::to_string(&config).expect("serialize fixture config"),
            )
            .expect("write fixture config");
            let name = scalar(db, "SELECT current_database() AS value").await;
            let admin = std::env::var("MEGA_DATABASE__DB_URL").unwrap_or_else(|_| {
                "postgres://mega2:mega2_test_password@127.0.0.1:15432/mega2".to_owned()
            });
            let mut url = url::Url::parse(&admin).expect("test database URL");
            url.set_path(&name);
            let fixture = Self {
                binary: PathBuf::from(env!("CARGO_BIN_EXE_mega2")),
                temp,
                shared,
                database_url: url.to_string(),
                db: db.clone(),
                service: OwnedChild(None),
                port: 0,
                scope: Uuid::new_v4().to_string(),
                epoch: Uuid::new_v4().to_string(),
                epoch_sha256: Uuid::new_v4().to_string(),
                scope_sha256: Uuid::new_v4().to_string(),
                source: "mtr94-source".to_owned(),
                tip: String::new(),
                pack: Vec::new(),
                traces_auth: false,
                static_auth: false,
                object_format: std::env::var("MEGA_TRACES_TEST_FORMAT")
                    .unwrap_or_else(|_| "sha1".to_owned()),
            };
            qualify_fixture_local_root(&fixture).await;
            let mut migrate = fixture.command(false, "trunk", "/third-party");
            migrate.args(["service", "migrate", "--confirm-snowflake-cutover"]);
            OwnedChild::spawn(&mut migrate).require_success().await;
            fixture
        }

        fn command(&self, enabled: bool, policy: &str, import_dir: &str) -> Command {
            let mut command = Command::new(&self.binary);
            command.env_clear().current_dir(self.temp.path());
            for key in ["PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"] {
                if let Some(value) = std::env::var_os(key) {
                    command.env(key, value);
                }
            }
            command
                .arg("--config")
                .arg(self.temp.path().join("config.toml"))
                .env("MEGA_BASE_DIR", self.temp.path().join("base"))
                .env("MEGA_CACHE_DIR", self.temp.path().join("cache"))
                .env("MEGA_DATABASE__DB_TYPE", "postgres")
                .env("MEGA_DATABASE__DB_URL", &self.database_url)
                .env("MEGA_DATABASE__MAX_CONNECTION", "4")
                .env("MEGA_DATABASE__MIN_CONNECTION", "1")
                .env("MEGA_DATABASE__ACQUIRE_TIMEOUT", "60")
                .env("MEGA_DATABASE__CONNECT_TIMEOUT", "60")
                .env("MEGA_DATABASE__SQLX_LOGGING", "false")
                .env("MEGA_REDIS__URL", crate::snowflake::redis_url())
                .env("MEGA_OBJECT_STORAGE__STORAGE_TYPE", "local")
                .env(
                    "MEGA_OBJECT_STORAGE__LOCAL__ROOT_DIR",
                    self.temp.path().join("objects"),
                )
                .env("MEGA_MONOREPO__PUSH_POLICY", policy)
                .env("MEGA_MONOREPO__OBJECT_FORMAT", &self.object_format)
                .env("MEGA_MONOREPO__IMPORT_DIR", import_dir)
                .env(
                    "MEGA_MONOREPO__ROOT_DIRS",
                    "third-party,project,%2etraces,.traces-backup,.tracesx,.TRACES,.traces.git",
                )
                .env("MEGA_GIT__ANONYMOUS_ACCESS", "true")
                .env(
                    "MEGA_CEDAR__ENFORCEMENT",
                    if self.traces_auth && !self.static_auth {
                        "enforce"
                    } else {
                        "off"
                    },
                )
                .env("MEGA_TRACES__ENABLED", enabled.to_string())
                .env("MEGA_TRACES__SERVER_ID", TRACE_SERVER_ID)
                .env("MEGA_TRACES__PUBLIC_READ", "false")
                .env("MEGA_NOTIFICATION__ENABLED", "false")
                .env("MEGA_BUCK__ENABLE_SESSION_CLEANUP", "false")
                .env("MEGA_ARTIFACTS_GC__ENABLE", "false")
                .env("MEGA_VIEWS__ENABLED", "false")
                .env("MEGA_MST2__ENABLED", "false")
                .env("MEGA_STORAGE_EVENTS__ENABLED", "false")
                .env("MEGA_LOG__PRINT_STD", "true")
                .env("MEGA_LOG__WITH_ANSI", "false")
                .stdin(Stdio::null())
                .stdout(Stdio::from(
                    fs::OpenOptions::new()
                        .create(true)
                        .append(true)
                        .open(self.temp.path().join("process.out"))
                        .expect("stdout file"),
                ))
                .stderr(Stdio::from(
                    fs::OpenOptions::new()
                        .create(true)
                        .append(true)
                        .open(self.temp.path().join("process.err"))
                        .expect("stderr file"),
                ));
            if policy == "trunk" {
                command.env(
                    "MEGA_GIT__PUSH_AUTH",
                    if self.static_auth { "token" } else { "none" },
                );
            }
            if self.traces_auth {
                let spool = self.temp.path().join("owned-spool");
                fs::create_dir_all(&spool).expect("owned HTTP spool");
                command.env("TMPDIR", spool);
            }
            command
        }

        async fn start(&mut self, enabled: bool, policy: &str, import_dir: &str) {
            self.stop();
            self.port = git_cli::reserve_ephemeral_port();
            let mut command = self.command(enabled, policy, import_dir);
            command.args([
                "service",
                "http",
                "--host",
                git_cli::service_listen_host(),
                "-p",
            ]);
            command.arg(self.port.to_string());
            self.service = OwnedChild::spawn(&mut command);
            git_cli::record_service_pid(self.service.0.as_ref().expect("child").id());
            let deadline = Instant::now() + LIMIT;
            let client = reqwest::Client::builder()
                .timeout(Duration::from_secs(2))
                .build()
                .expect("readiness client");
            loop {
                assert!(
                    self.service
                        .0
                        .as_mut()
                        .expect("child")
                        .try_wait()
                        .expect("poll service")
                        .is_none(),
                    "HTTP service exited before readiness"
                );
                if let Ok(response) = client
                    .get(git_cli::mega2_host_http_url(self.port, "/api/openapi.json"))
                    .send()
                    .await
                    && response.status() == reqwest::StatusCode::OK
                {
                    break;
                }
                assert!(
                    Instant::now() < deadline,
                    "HTTP service readiness exceeded 90s"
                );
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
            tokio::time::timeout_at(tokio::time::Instant::from_std(deadline), async {
                while !self.initial_index_ready().await {
                    assert!(
                        self.service
                            .0
                            .as_mut()
                            .expect("child")
                            .try_wait()
                            .expect("poll service")
                            .is_none(),
                        "HTTP service exited before initial index readiness"
                    );
                    tokio::time::sleep(Duration::from_millis(100)).await;
                }
            })
            .await
            .expect("HTTP listener and initial index readiness exceeded 90s");
        }

        async fn initial_index_ready(&self) -> bool {
            let txn = self
                .db
                .begin_with_config(
                    Some(IsolationLevel::RepeatableRead),
                    Some(AccessMode::ReadOnly),
                )
                .await
                .expect("initial index snapshot");
            let root: String = txn
                .query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT ref_tree_hash FROM mega_refs WHERE path='/' AND ref_name='refs/heads/main'",
                ))
                .await
                .expect("fixture root query")
                .expect("initialized fixture root")
                .try_get("", "ref_tree_hash")
                .expect("fixture root tree");
            let oid_bytes = match root.len() {
                40 => 20,
                64 => 32,
                _ => panic!("invalid fixture root tree identity"),
            };
            let mut stack = vec![(root, String::new())];
            let mut expected = BTreeSet::new();
            let mut final_paths = BTreeMap::new();
            while let Some((oid, parent)) = stack.pop() {
                let body: Vec<u8> = txn
                    .query_one_raw(Statement::from_sql_and_values(
                        DatabaseBackend::Postgres,
                        "SELECT sub_trees FROM mega_tree WHERE tree_id=$1",
                        [oid.into()],
                    ))
                    .await
                    .expect("fixture raw tree query")
                    .expect("fixture tree exists")
                    .try_get("", "sub_trees")
                    .expect("fixture raw tree bytes");
                let mut remaining = body.as_slice();
                while !remaining.is_empty() {
                    let nul = remaining
                        .iter()
                        .position(|byte| *byte == 0)
                        .expect("fixture tree entry terminator");
                    let (mode, name) = std::str::from_utf8(&remaining[..nul])
                        .expect("fixture tree entry text")
                        .split_once(' ')
                        .expect("fixture tree mode/name");
                    let end = nul + 1 + oid_bytes;
                    assert!(end <= remaining.len(), "fixture tree object identity");
                    let child = hex::encode(&remaining[nul + 1..end]);
                    let path = format!("{parent}/{name}");
                    if mode == "40000" || mode == "040000" {
                        stack.push((child, path));
                    } else {
                        expected.insert((child.clone(), path.clone()));
                        final_paths.insert(child, path);
                    }
                    remaining = &remaining[end..];
                }
            }
            assert!(!expected.is_empty(), "initialized fixture root has blobs");
            let actual: BTreeSet<(String, String)> = txn
                .query_all_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT blob_id, path FROM blob_paths",
                ))
                .await
                .expect("initial blob paths query")
                .into_iter()
                .map(|row| {
                    (
                        row.try_get("", "blob_id").expect("initial blob identity"),
                        row.try_get("", "path").expect("initial blob path"),
                    )
                })
                .collect();
            let legacy: BTreeMap<String, String> = txn
                .query_all_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT blob_id, file_path FROM mega_blob",
                ))
                .await
                .expect("initial legacy paths query")
                .into_iter()
                .map(|row| {
                    (
                        row.try_get("", "blob_id").expect("legacy blob identity"),
                        row.try_get("", "file_path").expect("legacy blob path"),
                    )
                })
                .collect();
            let pending: i64 = txn
                .query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT count(*) AS pending FROM push_queue WHERE status::text IN ('Queued','Running')",
                ))
                .await
                .expect("initial queue query")
                .expect("initial queue row")
                .try_get("", "pending")
                .expect("initial queue count");
            txn.commit().await.expect("finish initial index snapshot");
            pending == 0
                && actual == expected
                && final_paths
                    .iter()
                    .all(|(oid, path)| legacy.get(oid) == Some(path))
        }

        fn stop(&mut self) {
            self.service.stop();
            if self.port != 0 {
                git_cli::wait_until_port_closed(self.port, Duration::from_secs(5));
            }
        }

        fn git(&self, args: &[&str]) -> Vec<u8> {
            let output = git_cli::git_cli_no_auth(self.shared.path(), args);
            assert!(
                output.status.success(),
                "Docker Git fixture command failed ({}) args={args:?}: {}",
                output.status,
                String::from_utf8_lossy(&output.stderr)
            );
            output.stdout
        }

        fn git_text(&self, args: &[&str]) -> String {
            String::from_utf8(self.git(args))
                .expect("Git text output")
                .trim()
                .to_owned()
        }

        async fn prepare(&mut self, db: &sea_orm::DatabaseConnection) {
            let mut init = self.command(false, "trunk", "/third-party");
            init.args(["service", "init", "--yes"]);
            OwnedChild::spawn(&mut init).require_success().await;
            self.start(true, "trunk", "/third-party").await;
            let root_url = git_cli::mega2_http_url(self.port, "/");
            let native_alias = format!("%2etraces/by-scope/{}", self.scope);
            let scope_dir = format!("by-scope/{}", self.scope);
            let roots: [(&str, Vec<&str>); 6] = [
                ("project", vec!["control", ".traces/repo"]),
                (".traces-backup", vec!["repo"]),
                (".tracesx", vec!["repo"]),
                (".TRACES", vec!["repo"]),
                (".traces.git", vec!["ordinary"]),
                ("%2etraces", vec![&scope_dir]),
            ];
            for (index, (root, directories)) in roots.into_iter().enumerate() {
                let source = format!("native-source-{index}");
                let new_child = root == ".traces.git";
                let url = git_cli::mega2_http_url(
                    self.port,
                    &if new_child {
                        "/.traces.git/ordinary.git".to_owned()
                    } else {
                        format!("/{root}.git")
                    },
                );
                let source_url = if new_child {
                    git_cli::mega2_http_url(self.port, "/project.git")
                } else {
                    url.clone()
                };
                self.git(&["clone", &source_url, &source]);
                for directory in &directories {
                    let path = self.shared.path().join(&source).join(if new_child {
                        ""
                    } else {
                        directory
                    });
                    fs::create_dir_all(&path).expect("native subtree");
                    fs::write(path.join("sentinel.txt"), SENTINEL).expect("native sentinel");
                }
                self.git(&["-C", &source, "add", "."]);
                self.git(&[
                    "-C",
                    &source,
                    "-c",
                    "user.name=Traces Test",
                    "-c",
                    "user.email=traces@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-m",
                    "MTR94 native sentinel",
                ]);
                self.git(&[
                    "-C",
                    &source,
                    "push",
                    "--no-thin",
                    &url,
                    "HEAD:refs/heads/main",
                ]);
                for (child_index, directory) in directories.into_iter().enumerate() {
                    let child_url =
                        git_cli::mega2_http_url(self.port, &format!("/{root}/{directory}.git"));
                    let check = format!("native-target-{index}-{child_index}");
                    self.git(&["clone", &child_url, &check]);
                    assert_eq!(
                        fs::read(self.shared.path().join(check).join("sentinel.txt"))
                            .expect("native target clone bytes"),
                        SENTINEL
                    );
                }
            }
            let root_tip = scalar(db, "SELECT ref_commit_hash AS value FROM mega_refs WHERE path='/' AND ref_name='refs/heads/main'").await;
            let mut fetch = Vec::new();
            pkt(&mut fetch, "command=fetch\n");
            fetch.extend_from_slice(b"0001");
            pkt(&mut fetch, &format!("want {root_tip}\n"));
            pkt(&mut fetch, "done\n");
            fetch.extend_from_slice(b"0000");
            let root_fetch =
                request(self.port, Endpoint::Upload, "", true, &fetch, None, false).await;
            assert_eq!(
                root_fetch.status,
                200,
                "ordinary root fetch failed: {}",
                String::from_utf8_lossy(&root_fetch.body)
            );
            self.git(&["clone", &root_url, "native-check"]);
            assert_eq!(
                fs::read(
                    self.shared
                        .path()
                        .join("native-check/project/control/sentinel.txt")
                )
                .expect("native clone bytes"),
                SENTINEL
            );
            assert_eq!(
                fs::read(
                    self.shared
                        .path()
                        .join("native-check")
                        .join(&native_alias)
                        .join("sentinel.txt")
                )
                .expect("native alias root tree bytes"),
                SENTINEL
            );
            self.git(&[
                "init",
                "--initial-branch=main",
                &format!("--object-format={}", self.object_format),
                "import",
            ]);
            fs::write(self.shared.path().join("import/sentinel.txt"), SENTINEL)
                .expect("import sentinel");
            self.git(&["-C", "import", "add", "sentinel.txt"]);
            self.git(&[
                "-C",
                "import",
                "-c",
                "user.name=Traces Test",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "MTR94 import sentinel",
            ]);
            let import_url = git_cli::mega2_http_url(self.port, "/third-party/mtr94-control.git");
            self.git(&["-C", "import", "push", &import_url, "HEAD:refs/heads/main"]);
            self.git(&["clone", &import_url, "import-check"]);
            assert_eq!(
                fs::read(self.shared.path().join("import-check/sentinel.txt"))
                    .expect("import clone bytes"),
                SENTINEL
            );
            self.tip = self.git_text(&["-C", "import", "rev-parse", "HEAD"]);
            self.pack = self.git(&[
                "-C",
                "import",
                "pack-objects",
                "--stdout",
                "--revs",
                "--all",
                "--window=0",
                "--no-reuse-delta",
                "--no-reuse-object",
            ]);
            assert!(self.pack.starts_with(b"PACK"));
            for path in [
                "/project/control.git",
                "/project/.traces/repo.git",
                "/.traces-backup/repo.git",
                "/.tracesx/repo.git",
                "/.TRACES/repo.git",
                "/.traces.git/ordinary.git",
            ] {
                for version in ["0", "2"] {
                    let refs = self.git_text(&[
                        "-c",
                        &format!("protocol.version={version}"),
                        "ls-remote",
                        &git_cli::mega2_http_url(self.port, path),
                    ]);
                    assert!(
                        refs.contains("refs/heads/main"),
                        "ordinary path missing main"
                    );
                }
            }
            let principal = Uuid::new_v4().to_string();
            let target = Uuid::new_v4().to_string();
            trace_principal::ActiveModel {
                id: Set(principal.clone()),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .expect("seed trace principal");
            trace_target::ActiveModel {
                id: Set(target.clone()),
                target_kind: Set("native".to_owned()),
                project_path: Set("/project/control".to_owned()),
                backing_import_repo_id: Set(None),
                active: Set(true),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .expect("seed trace target");
            trace_stream::ActiveModel {
                id: Set(self.scope.clone()),
                principal_id: Set(principal.clone()),
                target_id: Set(target.clone()),
                source_repo_id: Set(self.source.clone()),
                epoch_id: Set(self.epoch.clone()),
                hash_kind: Set("sha1".to_owned()),
                tip_oid: Set(None),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .expect("seed trace stream");
            trace_stream::ActiveModel {
                id: Set(self.scope_sha256.clone()),
                principal_id: Set(principal),
                target_id: Set(target),
                source_repo_id: Set(self.source.clone()),
                epoch_id: Set(self.epoch_sha256.clone()),
                hash_kind: Set("sha256".to_owned()),
                tip_oid: Set(None),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .expect("seed sha256 trace stream");
            self.start(false, "trunk", "/third-party").await;
            self.converge(db).await;
            for (index, path) in [
                "/project/control.git",
                "/project/.traces/repo.git",
                "/.traces-backup/repo.git",
                "/.tracesx/repo.git",
                "/.TRACES/repo.git",
                "/.traces.git/ordinary.git",
                "/third-party/mtr94-control.git",
            ]
            .into_iter()
            .enumerate()
            {
                let url = git_cli::mega2_http_url(self.port, path);
                for version in ["0", "2"] {
                    let refs = self.git_text(&[
                        "-c",
                        &format!("protocol.version={version}"),
                        "ls-remote",
                        &url,
                    ]);
                    assert!(
                        refs.contains("refs/heads/main"),
                        "disabled traces guard rejected ordinary path {path}"
                    );
                }
                let check = format!("disabled-ordinary-{index}");
                self.git(&["clone", &url, &check]);
                assert_eq!(
                    fs::read(self.shared.path().join(check).join("sentinel.txt"))
                        .expect("ordinary clone bytes with traces disabled"),
                    SENTINEL
                );
            }
        }

        async fn converge(&self, db: &sea_orm::DatabaseConnection) {
            let deadline = Instant::now() + LIMIT;
            loop {
                let pending = scalar(db, "SELECT count(*)::text AS value FROM push_queue WHERE status::text IN ('Queued','Running')").await;
                if pending == "0" {
                    break;
                }
                assert!(
                    Instant::now() < deadline,
                    "fixture queue did not finish within 90s"
                );
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
            let root_url = git_cli::mega2_http_url(self.port, "/");
            self.git(&["-C", "native-check", "fetch", &root_url, "main"]);
            let root_tip = self.git_text(&["-C", "native-check", "rev-parse", "FETCH_HEAD"]);
            assert_eq!(scalar(db, "SELECT ref_commit_hash AS value FROM mega_refs WHERE path='/' AND ref_name='refs/heads/main'").await, root_tip);
            let tree = self.git_text(&["-C", "native-check", "ls-tree", "-r", "-t", "FETCH_HEAD"]);
            let mut entries: BTreeMap<String, Vec<(String, String, String)>> = BTreeMap::new();
            for line in tree.lines() {
                let (header, path) = line.split_once('\t').expect("ls-tree record");
                let parts: Vec<_> = header.split_whitespace().collect();
                let parent = path.rsplit_once('/').map_or("", |(parent, _)| parent);
                entries.entry(parent.to_owned()).or_default().push((
                    parts[1].to_owned(),
                    parts[2].to_owned(),
                    path.to_owned(),
                ));
            }
            let mut stack = vec![String::new()];
            let mut expected = BTreeSet::new();
            let mut final_paths = BTreeMap::new();
            while let Some(parent) = stack.pop() {
                for (kind, oid, path) in entries.get(&parent).into_iter().flatten() {
                    if kind == "tree" {
                        stack.push(path.clone());
                    } else {
                        let absolute = format!("/{path}");
                        expected.insert((oid.clone(), absolute.clone()));
                        final_paths.insert(oid.clone(), absolute);
                    }
                }
            }
            assert!(!expected.is_empty(), "real root tree must have blobs");
            loop {
                let pending = scalar(db, "SELECT count(*)::text AS value FROM push_queue WHERE status::text IN ('Queued','Running')").await;
                let rows = db
                    .query_all_raw(Statement::from_string(
                        DatabaseBackend::Postgres,
                        "SELECT blob_id, path FROM blob_paths".to_owned(),
                    ))
                    .await
                    .expect("blob paths convergence query");
                let actual: BTreeSet<(String, String)> = rows
                    .iter()
                    .map(|row| {
                        (
                            row.try_get("", "blob_id").expect("blob id"),
                            row.try_get("", "path").expect("blob path"),
                        )
                    })
                    .collect();
                let blobs = db
                    .query_all_raw(Statement::from_string(
                        DatabaseBackend::Postgres,
                        "SELECT blob_id, file_path FROM mega_blob".to_owned(),
                    ))
                    .await
                    .expect("blob filepath convergence query");
                let paths_match = blobs.iter().all(|row| {
                    let oid: String = row.try_get("", "blob_id").expect("blob oid");
                    let path: String = row.try_get("", "file_path").expect("blob filepath");
                    final_paths
                        .get(&oid)
                        .is_none_or(|expected| expected == &path)
                });
                if pending == "0" && actual == expected && paths_match {
                    break;
                }
                assert!(
                    Instant::now() < deadline,
                    "fixture queue/root/blob_paths did not converge within 90s"
                );
                tokio::time::sleep(Duration::from_millis(200)).await;
            }
        }

        fn locators(&self) -> Vec<String> {
            let target = URL_SAFE_NO_PAD.encode("/project/control");
            let source = URL_SAFE_NO_PAD.encode(&self.source);
            let scope = &self.scope;
            let canonical = format!("/.traces/by-scope/{scope}.git");
            vec![
                canonical.clone(),
                format!("/.traces/by-scope/{}.git", self.scope_sha256),
                format!("/.traces/by-scope/{}.git", Uuid::new_v4()),
                format!(
                    "/.traces/by-path/{target}/self/{source}/{}/sha1.git",
                    self.epoch
                ),
                format!(
                    "/.traces/by-path/{target}/self/{source}/{}/sha256.git",
                    self.epoch_sha256
                ),
                format!(
                    "/.traces/by-path/{target}/self/{source}/{}/sha1.git",
                    Uuid::new_v4()
                ),
                format!(
                    "/.traces/by-path/{target}/self/{source}/{}/sha256.git",
                    Uuid::new_v4()
                ),
                format!("/{canonical}"),
                format!("/./{}", &canonical[1..]),
                format!("/other/..{canonical}"),
                "/.traces/../project/control.git".to_owned(),
                "//.traces/../project/control.git".to_owned(),
                format!("/%2etraces/by-scope/{scope}.git"),
                format!("/.%74races/by-scope/{scope}.git"),
                format!("/%2Etraces/by-scope/{scope}.git"),
                format!("/.traces%2Fby-scope/{scope}.git"),
                format!("/%2f.traces/by-scope/{scope}.git"),
                format!("/other/%2e%2e{canonical}"),
                "/.traces/by-scope".to_owned(),
                "/.traces/by-scope/not-a-uuid.git".to_owned(),
                format!("/.traces/by-scope/{}.git", scope.to_uppercase()),
                format!("/.traces/by-scope/{scope}/extra.git"),
                format!(
                    "/.traces/by-path/{target}=/self/{source}/{}/sha1.git",
                    self.epoch
                ),
                format!(
                    "/.traces/by-path/{target}/self/{source}/{}/sha512.git",
                    self.epoch
                ),
                format!("/.traces/by-scope/{scope}"),
                "/.traces/%FF/bad.git".to_owned(),
                "/.traces/%GG/bad.git".to_owned(),
                "/.traces.git".to_owned(),
            ]
        }

        fn request_body(&self, endpoint: Endpoint, v2: bool) -> Vec<u8> {
            match endpoint {
                Endpoint::Discovery | Endpoint::ReceiveDiscovery => Vec::new(),
                Endpoint::Upload => {
                    let mut body = Vec::new();
                    if v2 {
                        pkt(&mut body, "command=fetch\n");
                        body.extend_from_slice(b"0001");
                        pkt(&mut body, &format!("want {}\n", self.tip));
                        pkt(&mut body, "done\n");
                        body.extend_from_slice(b"0000");
                    } else {
                        pkt(&mut body, &format!("want {}\n", self.tip));
                        body.extend_from_slice(b"0000");
                        pkt(&mut body, "done\n");
                    }
                    body
                }
                Endpoint::Receive => {
                    let mut body = Vec::new();
                    pkt(
                        &mut body,
                        &format!(
                            "{} {} refs/libra/traces\0report-status\n",
                            "0".repeat(40),
                            self.tip
                        ),
                    );
                    body.extend_from_slice(b"0000");
                    body.extend_from_slice(&self.pack);
                    body
                }
            }
        }

        async fn disabled(&self, db: &sea_orm::DatabaseConnection, endpoint: Endpoint) {
            let before = snapshot(db).await;
            let mut common = None;
            for locator in self.locators() {
                for v2 in [false, true] {
                    let response = request(
                        self.port,
                        endpoint,
                        &locator,
                        v2,
                        &self.request_body(endpoint, v2),
                        None,
                        false,
                    )
                    .await;
                    response.refused(&self.tip);
                    if let Some(expected) = &common {
                        assert_eq!(
                            &response.body, expected,
                            "disabled responses disclose locator differences"
                        );
                    } else {
                        common = Some(response.body.clone());
                    }
                    unchanged(&before, &snapshot(db).await);
                }
            }
            for prefix in [".traces", "%2etraces"] {
                let path = format!("/{prefix}/by-scope/{}.git{}", self.scope, endpoint.suffix());
                for authorization in [SYNTHETIC_BASIC, SYNTHETIC_BEARER] {
                    for v2 in [false, true] {
                        let mut headers = vec![("Authorization", authorization)];
                        if v2 {
                            headers.push(("Git-Protocol", "version=2"));
                        }
                        let response = raw_request(
                            self.port,
                            endpoint.method(),
                            &path,
                            endpoint.content_type(),
                            &self.request_body(endpoint, v2),
                            &headers,
                            false,
                        )
                        .await;
                        response.refused(&self.tip);
                        assert_eq!(
                            Some(&response.body),
                            common.as_ref(),
                            "credentials must not affect disabled refusal"
                        );
                        unchanged(&before, &snapshot(db).await);
                    }
                }
            }
            for encoding in ["unknown-mtr94-encoding", "gzip"] {
                let response = request(
                    self.port,
                    endpoint,
                    &format!("/.traces/by-scope/{}.git", self.scope),
                    false,
                    b"invalid-compressed-body",
                    Some(encoding),
                    false,
                )
                .await;
                response.refused(&self.tip);
                unchanged(&before, &snapshot(db).await);
            }
            let response = request(
                self.port,
                endpoint,
                &format!("/.traces/by-scope/{}.git", self.scope),
                false,
                b"",
                None,
                true,
            )
            .await;
            response.refused(&self.tip);
            unchanged(&before, &snapshot(db).await);
            if matches!(endpoint, Endpoint::Receive) {
                let response = request(
                    self.port,
                    endpoint,
                    &format!("/.traces/by-scope/{}.git", self.scope),
                    false,
                    b"0000",
                    None,
                    false,
                )
                .await;
                response.refused(&self.tip);
                unchanged(&before, &snapshot(db).await);
            }
        }

        async fn lfs_controls(&self, db: &sea_orm::DatabaseConnection, enabled: bool) {
            let before = snapshot(db).await;
            let mut paths = vec!["/project/control.git/info/lfs/objects/batch".to_owned()];
            if enabled {
                paths.push(format!(
                    "/%2etraces/by-scope/{}.git/info/lfs/objects/batch",
                    self.scope
                ));
            }
            for path in paths {
                for operation in ["download", "upload"] {
                    let body = lfs_batch(operation);
                    let response = raw_request(
                        self.port,
                        "POST",
                        &path,
                        Some(LFS_CONTENT_TYPE),
                        &body,
                        &[],
                        false,
                    )
                    .await;
                    assert_eq!(
                        response.status, 200,
                        "ordinary LFS {operation} failed at {path}"
                    );
                    let json: serde_json::Value =
                        serde_json::from_slice(&response.body).expect("ordinary LFS batch JSON");
                    assert_eq!(json["objects"], serde_json::json!([]));
                    assert_eq!(json["transfer"], "basic");
                    assert_eq!(json["hash_algo"], "sha256");
                    unchanged(&before, &snapshot(db).await);
                }
            }
        }

        async fn disabled_lfs(&self, db: &sea_orm::DatabaseConnection) {
            let before = snapshot(db).await;
            let canonical = request(
                self.port,
                Endpoint::Discovery,
                &format!("/.traces/by-scope/{}.git", self.scope),
                false,
                b"",
                None,
                false,
            )
            .await;
            canonical.refused(&self.tip);
            unchanged(&before, &snapshot(db).await);
            for prefix in ["%2etraces", ".%74races", ".traces"] {
                let path = format!(
                    "/{prefix}/by-scope/{}.git/info/lfs/objects/batch",
                    self.scope
                );
                for operation in ["download", "upload"] {
                    let body = lfs_batch(operation);
                    for authorization in [None, Some(SYNTHETIC_BASIC), Some(SYNTHETIC_BEARER)] {
                        let headers: Vec<_> = authorization
                            .map(|value| ("Authorization", value))
                            .into_iter()
                            .collect();
                        let response = raw_request(
                            self.port,
                            "POST",
                            &path,
                            Some(LFS_CONTENT_TYPE),
                            &body,
                            &headers,
                            false,
                        )
                        .await;
                        assert_eq!(
                            response.status, 404,
                            "disabled LFS {operation} alias bypass: {path}"
                        );
                        response.refused(&self.tip);
                        assert_eq!(
                            response.body, canonical.body,
                            "LFS alias must use the same disabled refusal"
                        );
                        unchanged(&before, &snapshot(db).await);
                    }
                }
                for (content_type, body, omit_body) in [
                    (LFS_CONTENT_TYPE, b"{".as_slice(), false),
                    ("text/plain", b"invalid LFS JSON".as_slice(), false),
                    (LFS_CONTENT_TYPE, b"".as_slice(), true),
                ] {
                    let response = raw_request(
                        self.port,
                        "POST",
                        &path,
                        Some(content_type),
                        body,
                        &[],
                        omit_body,
                    )
                    .await;
                    response.refused(&self.tip);
                    assert_eq!(
                        response.body, canonical.body,
                        "LFS body must not affect disabled refusal"
                    );
                    unchanged(&before, &snapshot(db).await);
                }
            }
        }

        async fn relocate_import(&mut self, db: &sea_orm::DatabaseConnection) {
            self.stop();
            let before = snapshot(db).await;
            let id = scalar(db, "SELECT id::text AS value FROM git_repo WHERE repo_path='/third-party/mtr94-control'").await;
            let path = format!("/%2etraces/by-scope/{}", self.scope);
            let result = db
                .execute_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "UPDATE git_repo SET repo_path=$1 WHERE id::text=$2",
                    [path.into(), id.clone().into()],
                ))
                .await
                .expect("relocate import fixture");
            assert_eq!(result.rows_affected(), 1);
            let after = snapshot(db).await;
            let mut before_rest = before.clone();
            let mut after_rest = after.clone();
            before_rest.remove("git_repo");
            after_rest.remove("git_repo");
            unchanged(&before_rest, &after_rest);
            assert_eq!(scalar(db, &format!("SELECT id::text AS value FROM git_repo WHERE repo_path='/%2etraces/by-scope/{}'", self.scope)).await, id);
            self.start(true, "trunk", "/%2etraces").await;
            let url = git_cli::mega2_http_url(
                self.port,
                &format!("/%2etraces/by-scope/{}.git", self.scope),
            );
            self.git(&["clone", &url, "relocated-import-check"]);
            assert_eq!(
                fs::read(
                    self.shared
                        .path()
                        .join("relocated-import-check/sentinel.txt")
                )
                .expect("relocated import clone bytes before disabling traces"),
                SENTINEL
            );
            let tip = self.git_text(&["-C", "relocated-import-check", "rev-parse", "HEAD"]);
            let mut command = Vec::new();
            pkt(&mut command, &format!("want {tip}\n"));
            command.extend_from_slice(b"0000");
            pkt(&mut command, "done\n");
            let response = raw_request(
                self.port,
                "POST",
                &format!("/%2etraces/by-scope/{}.git/git-upload-pack", self.scope),
                Endpoint::Upload.content_type(),
                &http_git_gzip(&command),
                &[("Content-Encoding", "gzip")],
                false,
            )
            .await;
            assert_eq!(
                response.status, 200,
                "enabled literal alias keeps ordinary gzip decompression"
            );
            let pack = http_git_unpack_response(&response.body, false);
            let pack = pack
                .strip_suffix(b"0000")
                .expect("ordinary v0 response includes a trailing flush");
            fs::write(self.shared.path().join("alias-gzip.pack"), pack)
                .expect("ordinary gzip response PACK");
            self.git(&[
                "-C",
                "relocated-import-check",
                "index-pack",
                "../alias-gzip.pack",
            ]);
            self.start(false, "trunk", "/%2etraces").await;
            self.converge(db).await;
        }

        async fn enabled(&mut self, db: &sea_orm::DatabaseConnection, endpoint: Endpoint) {
            self.start(true, "trunk", "/%2etraces").await;
            self.converge(db).await;
            let before = snapshot(db).await;
            let locator = format!("/.traces/by-scope/{}.git", self.scope);
            for v2 in [false, true] {
                let response = request(
                    self.port,
                    endpoint,
                    &locator,
                    v2,
                    &self.request_body(endpoint, v2),
                    None,
                    false,
                )
                .await;
                assert_eq!(response.status, 401);
                assert!(
                    response
                        .headers
                        .to_ascii_lowercase()
                        .contains("www-authenticate:")
                );
                assert!(
                    response.body.is_empty(),
                    "anonymous traces must not advertise or decode"
                );
                unchanged(&before, &snapshot(db).await);
            }
            if matches!(endpoint, Endpoint::Receive) {
                let mut no_pack = Vec::new();
                pkt(
                    &mut no_pack,
                    &format!(
                        "{} {} refs/libra/traces\0report-status\n",
                        "0".repeat(40),
                        self.tip
                    ),
                );
                no_pack.extend_from_slice(b"0000");
                for body in [b"0000".as_slice(), self.pack.as_slice(), no_pack.as_slice()] {
                    let response =
                        request(self.port, endpoint, &locator, false, body, None, false).await;
                    assert_eq!(response.status, 401);
                    assert!(
                        response
                            .headers
                            .to_ascii_lowercase()
                            .contains("www-authenticate:")
                    );
                    assert!(response.body.is_empty());
                    unchanged(&before, &snapshot(db).await);
                }
                let output = git_cli::git_cli_no_auth(
                    self.shared.path(),
                    &[
                        "-C",
                        "import",
                        "push",
                        &git_cli::mega2_http_url(self.port, &locator),
                        "HEAD:refs/libra/traces",
                    ],
                );
                assert!(
                    !output.status.success(),
                    "anonymous trace push must be rejected"
                );
                let error = String::from_utf8_lossy(&output.stderr).to_ascii_lowercase();
                assert!(
                    error.contains("authentication")
                        || error.contains("401")
                        || error.contains("could not read username"),
                    "Git must report authentication refusal: {error}"
                );
                unchanged(&before, &snapshot(db).await);
            }
        }
    }

    struct SshClient;

    impl russh::client::Handler for SshClient {
        type Error = russh::Error;

        async fn check_server_key(
            &mut self,
            _key: &russh::keys::PublicKeyOrCertificate,
        ) -> Result<bool, Self::Error> {
            // Only the isolated loopback fixture is contacted by this raw client.
            Ok(true)
        }
    }

    type SshSession = russh::client::Handle<SshClient>;

    impl Fixture {
        /// Issue a v0 upload-pack request whose want line carries `include-tag` and
        /// which asks for no tag ref, then return the deframed pack bytes. Stock git
        /// cannot isolate this: `--no-tags` suppresses the capability and
        /// `--tags`/clone fetch the tag ref anyway.
        async fn crafted_include_tag_pack(&self, path: &str, want_oid: &str) -> Vec<u8> {
            let pkt = |line: &str| format!("{:04x}{line}", line.len() + 4);
            let body = format!(
                "{}{}{}",
                pkt(&format!("want {want_oid} include-tag side-band-64k\n")),
                "0000",
                pkt("done\n")
            );
            let response = reqwest::Client::new()
                .post(git_cli::mega2_host_http_url(
                    self.port,
                    &format!("{path}/git-upload-pack"),
                ))
                .header("content-type", "application/x-git-upload-pack-request")
                .body(body)
                .send()
                .await
                .expect("crafted upload-pack request");
            let status = response.status();
            let bytes = response.bytes().await.expect("crafted response body");
            let mut pack: Vec<u8> = Vec::new();
            let mut offset = 0usize;
            while offset + 4 <= bytes.len() {
                let header = String::from_utf8_lossy(&bytes[offset..offset + 4]).to_string();
                offset += 4;
                if header == "0000" {
                    continue;
                }
                let Ok(len) = usize::from_str_radix(&header, 16) else {
                    break;
                };
                if len == 0 || offset + len - 4 > bytes.len() {
                    break;
                }
                let payload = &bytes[offset..offset + len - 4];
                offset += len - 4;
                if payload.first() == Some(&1) {
                    pack.extend_from_slice(&payload[1..]);
                }
            }
            assert!(
                pack.starts_with(b"PACK"),
                "crafted include-tag request returned no pack (status {status})"
            );
            pack
        }

        /// Same crafted request over protocol v2: `command=fetch` with
        /// `include-tag` in the argument list, then the `packfile` section is
        /// walked for side-band data.
        async fn crafted_include_tag_pack_v2(&self, path: &str, want_oid: &str) -> Vec<u8> {
            let pkt = |line: &str| format!("{:04x}{line}", line.len() + 4);
            let body = format!(
                "{}{}0001{}{}{}0000",
                pkt("command=fetch\n"),
                pkt("agent=git/2\n"),
                pkt(&format!("want {want_oid}\n")),
                pkt("include-tag\n"),
                pkt("done\n")
            );
            let response = reqwest::Client::new()
                .post(git_cli::mega2_host_http_url(
                    self.port,
                    &format!("{path}/git-upload-pack"),
                ))
                .header("content-type", "application/x-git-upload-pack-request")
                .header("git-protocol", "version=2")
                .body(body)
                .send()
                .await
                .expect("crafted v2 request");
            let status = response.status();
            let bytes = response.bytes().await.expect("crafted v2 body");
            let start = bytes
                .windows(8)
                .position(|window| window == b"packfile")
                .unwrap_or_else(|| {
                    panic!("v2 include-tag response had no packfile section (status {status})")
                });
            let mut pack: Vec<u8> = Vec::new();
            let mut offset = start - 4; // point at the pkt-line length
            while offset + 4 <= bytes.len() {
                let header = String::from_utf8_lossy(&bytes[offset..offset + 4]).to_string();
                offset += 4;
                if header == "0000" {
                    break;
                }
                let Ok(len) = usize::from_str_radix(&header, 16) else {
                    break;
                };
                // Delimiters are length 1 and carry no payload.
                if len < 4 || offset + len - 4 > bytes.len() {
                    continue;
                }
                let payload = &bytes[offset..offset + len - 4];
                offset += len - 4;
                if payload.first() == Some(&1) {
                    pack.extend_from_slice(&payload[1..]);
                }
            }
            assert!(
                pack.starts_with(b"PACK"),
                "crafted v2 include-tag request returned no pack (status {status})"
            );
            pack
        }

        /// Crafted v0 shallow fetch that also asks for include-tag: the want line
        /// carries the capability and a `deepen` line limits the walk.
        async fn crafted_shallow_include_tag_pack(
            &self,
            path: &str,
            want_oid: &str,
            depth: u32,
        ) -> Vec<u8> {
            let pkt = |line: &str| format!("{:04x}{line}", line.len() + 4);
            let body = format!(
                "{}{}{}{}{}",
                pkt(&format!("want {want_oid} include-tag side-band-64k\n")),
                pkt(&format!("deepen {depth}\n")),
                "0000",
                pkt("done\n"),
                ""
            );
            let response = reqwest::Client::new()
                .post(git_cli::mega2_host_http_url(
                    self.port,
                    &format!("{path}/git-upload-pack"),
                ))
                .header("content-type", "application/x-git-upload-pack-request")
                .body(body)
                .send()
                .await
                .expect("crafted shallow request");
            let status = response.status();
            let bytes = response.bytes().await.expect("crafted shallow body");
            // The response is side-band framed, so slicing from the PACK magic would
            // include pkt-line headers and corrupt the pack.
            let mut pack: Vec<u8> = Vec::new();
            let mut offset = 0usize;
            while offset + 4 <= bytes.len() {
                let header = String::from_utf8_lossy(&bytes[offset..offset + 4]).to_string();
                offset += 4;
                if header == "0000" {
                    continue;
                }
                let Ok(len) = usize::from_str_radix(&header, 16) else {
                    break;
                };
                if len < 4 || offset + len - 4 > bytes.len() {
                    continue;
                }
                let payload = &bytes[offset..offset + len - 4];
                offset += len - 4;
                if payload.first() == Some(&1) {
                    pack.extend_from_slice(&payload[1..]);
                }
            }
            assert!(
                pack.starts_with(b"PACK"),
                "crafted shallow request returned no pack (status {status})"
            );
            pack
        }

        /// Crafted v2 fetch combining a pack filter with include-tag. Used to prove
        /// that an authorised tag on a *retained* tree still arrives when blobs are
        /// withheld.
        async fn crafted_filtered_include_tag_pack_v2(
            &self,
            path: &str,
            want_oid: &str,
            filter: &str,
        ) -> Vec<u8> {
            let pkt = |line: &str| format!("{:04x}{line}", line.len() + 4);
            let body = format!(
                "{}{}0001{}{}{}{}0000",
                pkt("command=fetch\n"),
                pkt("agent=git/2\n"),
                pkt(&format!("want {want_oid}\n")),
                pkt(&format!("filter {filter}\n")),
                pkt("include-tag\n"),
                pkt("done\n")
            );
            let response = reqwest::Client::new()
                .post(git_cli::mega2_host_http_url(
                    self.port,
                    &format!("{path}/git-upload-pack"),
                ))
                .header("content-type", "application/x-git-upload-pack-request")
                .header("git-protocol", "version=2")
                .body(body)
                .send()
                .await
                .expect("crafted filtered v2 request");
            let status = response.status();
            let bytes = response.bytes().await.expect("crafted filtered v2 body");
            let start = bytes
                .windows(8)
                .position(|window| window == b"packfile")
                .unwrap_or_else(|| {
                    panic!(
                        "filtered include-tag response had no packfile section (status {status})"
                    )
                });
            let mut pack: Vec<u8> = Vec::new();
            let mut offset = start - 4;
            while offset + 4 <= bytes.len() {
                let header = String::from_utf8_lossy(&bytes[offset..offset + 4]).to_string();
                offset += 4;
                if header == "0000" {
                    break;
                }
                let Ok(len) = usize::from_str_radix(&header, 16) else {
                    break;
                };
                if len < 4 || offset + len - 4 > bytes.len() {
                    continue;
                }
                let payload = &bytes[offset..offset + len - 4];
                offset += len - 4;
                if payload.first() == Some(&1) {
                    pack.extend_from_slice(&payload[1..]);
                }
            }
            pack
        }

        async fn seed_ssh(&self, db: &sea_orm::DatabaseConnection) {
            let key = self.shared.path().join("ssh/client_ed25519");
            git_cli::generate_client_ed25519(&key);
            let public = fs::read_to_string(key.with_extension("pub")).expect("SSH public key");
            let finger = git_cli::ssh_fingerprint_sha256_col2(&key.with_extension("pub"));
            let result = db.execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO ssh_keys (id, username, title, ssh_key, finger, created_at) VALUES ($1, $2, $3, $4, $5, now())",
                [Utc::now().timestamp_micros().into(), git_cli::DEFAULT_SSH_AUTH_USER.into(),
                    "MTR100 disposable fixture".into(), public.into(), finger.into()],
            )).await.expect("seed real SSH key without a nested runtime");
            assert_eq!(result.rows_affected(), 1);
        }

        async fn start_ssh(&mut self, enabled: bool, storage_only: bool) {
            self.stop();
            self.port = git_cli::reserve_ephemeral_port();
            let policy = if storage_only { "trunk" } else { "review" };
            let mut command = self.command(enabled, policy, "/third-party");
            command.env("MEGA_GIT__SSH_RECEIVE_PACK", (!storage_only).to_string());
            command.env("MEGA_GIT_OBJECT_CACHE_PREFIX", "disabled");
            command.args([
                "service",
                "ssh",
                "--host",
                git_cli::service_listen_host(),
                "--ssh-port",
            ]);
            command.arg(self.port.to_string());
            self.service = OwnedChild::spawn(&mut command);
            git_cli::record_service_pid(self.service.0.as_ref().expect("SSH child").id());
            let deadline = Instant::now() + LIMIT;
            loop {
                assert!(
                    self.service
                        .0
                        .as_mut()
                        .expect("SSH child")
                        .try_wait()
                        .expect("poll SSH")
                        .is_none(),
                    "SSH service exited before readiness"
                );
                if let Ok(mut socket) =
                    tokio::net::TcpStream::connect(("127.0.0.1", self.port)).await
                {
                    let mut banner = [0; 4];
                    if matches!(
                        tokio::time::timeout(
                            Duration::from_secs(2),
                            socket.read_exact(&mut banner)
                        )
                        .await,
                        Ok(Ok(_))
                    ) {
                        assert_eq!(&banner, b"SSH-", "real SSH listener banner");
                        break;
                    }
                }
                assert!(Instant::now() < deadline, "SSH readiness exceeded 90s");
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
            git_cli::write_known_hosts_via_keyscan(
                &self.shared.path().join("ssh/known_hosts"),
                self.port,
            );
        }

        async fn ssh_none_authenticated(&self, user: &str) -> bool {
            tokio::time::timeout(Duration::from_secs(10), async {
                let mut session = russh::client::connect(
                    std::sync::Arc::new(russh::client::Config::default()),
                    ("127.0.0.1", self.port),
                    SshClient,
                )
                .await
                .expect("connect fresh SSH none-auth probe");
                let accepted = session
                    .authenticate_none(user)
                    .await
                    .expect("receive SSH none-auth response")
                    .success();
                session
                    .disconnect(russh::Disconnect::ByApplication, "probe complete", "en")
                    .await
                    .expect("disconnect SSH none-auth probe");
                assert!(
                    matches!(session.await, Ok(()) | Err(russh::Error::Disconnect)),
                    "SSH none-auth probe task failed during close"
                );
                accepted
            })
            .await
            .expect("SSH none-auth probe deadline")
        }

        async fn ssh_session(&self, storage_only: bool) -> SshSession {
            let (session,) = tokio::time::timeout(Duration::from_secs(10), async {
                let mut session = russh::client::connect(
                    std::sync::Arc::new(russh::client::Config::default()),
                    ("127.0.0.1", self.port),
                    SshClient,
                )
                .await
                .expect("connect real SSH fixture");
                let result = if storage_only {
                    session
                        .authenticate_none(git_cli::DEFAULT_SSH_AUTH_USER)
                        .await
                        .expect("storage-only anonymous SSH auth")
                } else {
                    let key = russh::keys::load_secret_key(
                        self.shared.path().join("ssh/client_ed25519"),
                        None,
                    )
                    .expect("SSH private key");
                    session
                        .authenticate_publickey(
                            git_cli::DEFAULT_SSH_AUTH_USER,
                            russh::keys::PrivateKeyWithHashAlg::new(std::sync::Arc::new(key), None),
                        )
                        .await
                        .expect("real SSH public key authentication")
                };
                assert!(
                    result.success(),
                    "SSH oracle requires successful authentication"
                );
                (session,)
            })
            .await
            .expect("SSH authentication deadline");
            session
        }

        fn ssh_git(&self, args: &[&str]) -> std::process::Output {
            git_cli::git_cli_ssh(
                self.shared.path(),
                &git_cli::git_ssh_command(self.shared.path(), self.port),
                args,
            )
        }

        fn ssh_url(&self, path: &str) -> String {
            // Git decodes the SSH URL before sending the literal exec argument.
            let path = path.replace('%', "%25");
            format!(
                "ssh://{}@{}:{}{path}",
                git_cli::DEFAULT_SSH_AUTH_USER,
                git_cli::mega2_reachable_host(),
                self.port
            )
        }

        fn ssh_locators(&self) -> Vec<String> {
            // SSH exec arguments are literal paths, not HTTP percent-encoded URIs.
            let canonical = format!("/.traces/by-scope/{}.git", self.scope);
            let mut paths: Vec<_> = self
                .locators()
                .into_iter()
                .filter(|p| {
                    p.starts_with("/.traces/")
                        || p.starts_with("//.traces/")
                        || p.starts_with("/./.traces/")
                        || p.starts_with("/other/../.traces/")
                        || p == "/.traces.git"
                })
                .collect();
            paths.extend([
                canonical.trim_start_matches('/').to_owned(),
                format!("/other/../../{canonical}"),
                "/.traces/../third-party/mtr94-control.git".to_owned(),
                "/.traces".to_owned(),
            ]);
            paths
        }

        async fn ssh_ordinary(&self, db: &sea_orm::DatabaseConnection, session: &SshSession) {
            let before = snapshot(db).await;
            let paths = [
                "/project/control.git".to_owned(),
                "/project/.traces/repo.git".to_owned(),
                "/.traces-backup/repo.git".to_owned(),
                "/.tracesx/repo.git".to_owned(),
                "/.TRACES/repo.git".to_owned(),
                "/.traces.git/ordinary.git".to_owned(),
                format!("/%2etraces/by-scope/{}.git", self.scope),
                "/third-party/mtr94-control.git".to_owned(),
            ];
            for (index, path) in paths.iter().enumerate() {
                let output =
                    self.ssh_git(&["-c", "protocol.version=0", "ls-remote", &self.ssh_url(path)]);
                assert!(
                    output.status.success(),
                    "ordinary SSH {path}: {}",
                    String::from_utf8_lossy(&output.stderr)
                );
                assert!(String::from_utf8_lossy(&output.stdout).contains("refs/heads/main"));
                let destination = format!("ssh-ordinary-{index}");
                let output = self.ssh_git(&["clone", &self.ssh_url(path), &destination]);
                assert!(
                    output.status.success(),
                    "ordinary SSH clone {path}: {}",
                    String::from_utf8_lossy(&output.stderr)
                );
                assert_eq!(
                    fs::read(self.shared.path().join(destination).join("sentinel.txt"))
                        .expect("SSH clone sentinel"),
                    SENTINEL
                );
                unchanged(&before, &snapshot(db).await);
            }
            // The same authenticated connection remains usable after rejected channels.
            tokio::time::timeout(Duration::from_secs(10), async {
                let mut channel = session
                    .channel_open_session()
                    .await
                    .expect("ordinary channel after rejection");
                channel
                    .exec(true, "git-upload-pack '/project/control.git'")
                    .await
                    .expect("ordinary exec");
                let mut advertised = Vec::new();
                loop {
                    match channel.wait().await.expect("ordinary advertisement") {
                        russh::ChannelMsg::Data { data } => {
                            advertised.extend_from_slice(&data);
                            assert!(
                                advertised.len() < 1024 * 1024,
                                "bounded ordinary advertisement"
                            );
                            if advertised.ends_with(b"0000") {
                                break;
                            }
                        }
                        russh::ChannelMsg::Failure | russh::ChannelMsg::Close => {
                            panic!("rejected channel poisoned ordinary exec")
                        }
                        _ => {}
                    }
                }
                assert!(String::from_utf8_lossy(&advertised).contains("refs/heads/main"));
                channel.eof().await.expect("finish ordinary discovery");
                channel.close().await.expect("close ordinary channel");
            })
            .await
            .expect("ordinary SSH discovery deadline");
            unchanged(&before, &snapshot(db).await);
        }

        async fn ssh_disabled(
            &self,
            db: &sea_orm::DatabaseConnection,
            session: &SshSession,
            receive: bool,
        ) {
            let service = if receive {
                "git-receive-pack"
            } else {
                "git-upload-pack"
            };
            for path in self.ssh_locators() {
                for v2 in [false, true] {
                    let before = snapshot(db).await;
                    // Exercise both supported quote forms through the real exec parser.
                    let command = if v2 {
                        format!("{service} \"{path}\"")
                    } else {
                        format!("{service} '{path}'")
                    };
                    ssh_refused(session, &command, v2).await;
                    unchanged(&before, &snapshot(db).await);
                }
            }
            let url = self.ssh_url(&format!("/.traces/by-scope/{}.git", self.scope));
            let before = snapshot(db).await;
            let output = if receive {
                self.ssh_git(&["-C", "import", "push", &url, "HEAD:refs/libra/traces"])
            } else {
                self.ssh_git(&["ls-remote", &url])
            };
            assert!(
                !output.status.success(),
                "real Git must reject disabled SSH traces"
            );
            assert!(
                String::from_utf8_lossy(&output.stderr).contains("traces locator not found"),
                "not an authentication/connection failure: {}",
                String::from_utf8_lossy(&output.stderr)
            );
            unchanged(&before, &snapshot(db).await);
        }

        async fn ssh_enabled(&mut self, db: &sea_orm::DatabaseConnection, receive: bool) {
            self.start_ssh(true, false).await;
            let session = self.ssh_session(false).await;
            let before = snapshot(db).await;
            let service = if receive {
                "git-receive-pack"
            } else {
                "git-upload-pack"
            };
            // This is an ordinary code-login key with no trace credential
            // binding. Enabling traces must not authorize it or advertise a
            // scope. MTR39's separate bound-owner probes cover true admission.
            ssh_refused(
                &session,
                &format!("{service} '/.traces/by-scope/{}.git'", self.scope),
                false,
            )
            .await;
            unchanged(&before, &snapshot(db).await);
            close_scope_session(session).await;
        }

        async fn ssh_storage_only(&mut self, db: &sea_orm::DatabaseConnection, receive: bool) {
            self.start_ssh(false, true).await;
            let session = self.ssh_session(true).await;
            let before = snapshot(db).await;
            let service = if receive {
                "git-receive-pack"
            } else {
                "git-upload-pack"
            };
            ssh_refused(
                &session,
                &format!("{service} '/.traces/by-scope/{}.git'", self.scope),
                false,
            )
            .await;
            unchanged(&before, &snapshot(db).await);
            tokio::time::timeout(Duration::from_secs(10), async {
                let mut channel = session
                    .channel_open_session()
                    .await
                    .expect("storage-only ordinary channel");
                channel
                    .exec(true, "git-receive-pack '/project/control.git'")
                    .await
                    .expect("storage-only exec");
                let mut stderr = Vec::new();
                let mut eof = false;
                let mut closed = false;
                while let Some(message) = channel.wait().await {
                    match message {
                        russh::ChannelMsg::ExtendedData { data, ext } => {
                            assert_eq!(ext, 1);
                            stderr.extend_from_slice(&data);
                        }
                        russh::ChannelMsg::Data { data } => {
                            assert!(data.is_empty(), "storage-only receive must not advertise")
                        }
                        russh::ChannelMsg::Eof => eof = true,
                        russh::ChannelMsg::Close => {
                            closed = true;
                            break;
                        }
                        russh::ChannelMsg::Failure => {
                            panic!("storage-only refusal must identify the existing gate")
                        }
                        _ => {}
                    }
                }
                assert_eq!(stderr, b"error: SSH receive-pack is disabled\n");
                assert!(eof && closed, "storage-only early refusal EOF and close");
            })
            .await
            .expect("storage-only receive refusal with stdin held open");
            unchanged(&before, &snapshot(db).await);
            session
                .disconnect(russh::Disconnect::ByApplication, "fixture complete", "en")
                .await
                .expect("disconnect storage-only SSH");
        }
    }

    async fn ssh_refused(session: &SshSession, command: &str, v2: bool) {
        tokio::time::timeout(Duration::from_secs(10), async {
            let mut channel = session
                .channel_open_session()
                .await
                .expect("disabled SSH channel");
            if v2 {
                channel
                    .set_env(false, "GIT_PROTOCOL", "version=2")
                    .await
                    .expect("SSH protocol env");
            }
            channel
                .exec(true, command)
                .await
                .expect("disabled SSH exec");
            // Deliberately send neither data nor EOF: refusal must precede stdin consumption.
            let mut expected = Vec::new();
            pkt(&mut expected, "ERR traces locator not found\n");
            let mut actual = Vec::new();
            let mut status = None;
            let mut eof = false;
            let mut closed = false;
            let mut accepted = false;
            while let Some(message) = channel.wait().await {
                match message {
                    russh::ChannelMsg::Data { data } => {
                        actual.extend_from_slice(&data);
                        assert!(
                            expected.starts_with(&actual),
                            "disabled SSH leaked advertisement/fallback for {command}: {}",
                            String::from_utf8_lossy(&actual)
                        );
                    }
                    russh::ChannelMsg::ExtendedData { data, .. } => assert!(
                        data.is_empty(),
                        "expected traces ERR, not generic SSH refusal"
                    ),
                    russh::ChannelMsg::Success => accepted = true,
                    russh::ChannelMsg::Failure => {
                        panic!("exec failure is not the traces protocol oracle")
                    }
                    russh::ChannelMsg::ExitStatus { exit_status } => {
                        assert!(status.replace(exit_status).is_none());
                    }
                    russh::ChannelMsg::Eof => eof = true,
                    russh::ChannelMsg::Close => {
                        closed = true;
                        break;
                    }
                    _ => {}
                }
            }
            assert_eq!(actual, expected, "precise traces refusal for {command}");
            assert_eq!(status, Some(1), "traces refusal exit status");
            assert!(
                accepted && eof && closed,
                "exec success, EOF and close required for {command}"
            );
        })
        .await
        .expect("disabled SSH must refuse before stdin/EOF within 10s");
    }

    // MTR39 drives only the public binary and SSH transport. These identities
    // are independent: a Cedar account is not a trace principal or a key id.
    const SCOPE_WRITER: &str = "mtr39-project-writer";
    const SCOPE_NONWRITER: &str = "mtr39-project-nonwriter";

    struct ScopeKey {
        id: i64,
        path: PathBuf,
        public: String,
        fingerprint: String,
    }

    struct WrongScopeSigner {
        wrong: std::sync::Arc<russh::keys::PrivateKey>,
        called: bool,
    }

    impl russh::Signer for WrongScopeSigner {
        type Error = russh::AgentAuthError;

        async fn auth_sign(
            &mut self,
            _key: &russh::keys::agent::AgentIdentity,
            _hash_alg: Option<russh::keys::HashAlg>,
            mut data: Vec<u8>,
        ) -> Result<Vec<u8>, Self::Error> {
            use russh::keys::ssh_encoding::Encode;
            self.called = true;
            let signature: russh::keys::ssh_key::Signature =
                russh::keys::signature::Signer::try_sign(self.wrong.as_ref(), &data)
                    .map_err(|_| russh::keys::Error::InvalidSignature)?;
            let mut encoded_signature = Vec::new();
            signature
                .encode(&mut encoded_signature)
                .map_err(russh::keys::Error::from)?;
            encoded_signature
                .encode(&mut data)
                .map_err(russh::keys::Error::from)?;
            Ok(data)
        }
    }

    struct ScopeAuthFixture {
        fixture: Fixture,
        http_port: u16,
        owner: String,
        outsider: String,
        next_key_id: i64,
    }

    impl ScopeAuthFixture {
        async fn new(db: &sea_orm::DatabaseConnection) -> Self {
            Self::new_with_kind(db, "sha1").await
        }

        async fn new_with_kind(db: &sea_orm::DatabaseConnection, kind: &str) -> Self {
            Self::new_with_web(db, kind, None).await
        }

        async fn new_with_web(
            db: &sea_orm::DatabaseConnection,
            kind: &str,
            web: Option<&WebOracle>,
        ) -> Self {
            Self::new_with_native_kind(db, kind, web, None).await
        }

        async fn new_with_native_kind(
            db: &sea_orm::DatabaseConnection,
            kind: &str,
            web: Option<&WebOracle>,
            native: Option<&str>,
        ) -> Self {
            assert!(matches!(kind, "sha1" | "sha256"));
            let mut fixture = Fixture::new(db).await;
            if web.is_some_and(|oracle| oracle.live) {
                // Keep every process and restart on the executable that
                // initialized this isolated test database.
                let pinned = fixture.temp.path().join("mega2");
                fs::copy(&fixture.binary, &pinned).unwrap();
                fixture.binary = pinned;
            }
            if let Some(format) = native {
                assert!(matches!(format, "sha1" | "sha256"));
                fixture.object_format = format.to_owned();
            }
            let config_path = fixture.temp.path().join("config.toml");
            let mut config: toml::Value =
                toml::from_str(&fs::read_to_string(&config_path).expect("scope config"))
                    .expect("parse scope config");
            config["monorepo"]["admin"] =
                toml::Value::Array(vec![toml::Value::String(SCOPE_WRITER.to_owned())]);
            if let Some(web) = web {
                config["monorepo"]["admin"]
                    .as_array_mut()
                    .unwrap()
                    .push(toml::Value::String(format!("web_{}", web.ids[0])));
                config["oauth"]["website_api_base_url"] = toml::Value::String(web.url.clone());
            }
            fs::write(
                &config_path,
                toml::to_string(&config).expect("scope config TOML"),
            )
            .expect("write isolated scope config");
            // Init writes the real main /.mega_cedar.json with this account as
            // admin. No synthetic policy snapshot or private auth API is used.
            let mut init = fixture.command(false, "trunk", "/third-party");
            init.args(["service", "init", "--yes"]);
            OwnedChild::spawn(&mut init).require_success().await;
            let owner = Uuid::new_v4().to_string();
            let outsider = Uuid::new_v4().to_string();
            assert_ne!(owner, outsider);
            for id in [&owner, &outsider] {
                trace_principal::ActiveModel {
                    id: Set(id.clone()),
                    created_at: Set(Utc::now().fixed_offset()),
                }
                .insert(db)
                .await
                .expect("seed independent scope principal");
            }
            let target = Uuid::new_v4().to_string();
            trace_target::ActiveModel {
                id: Set(target.clone()),
                target_kind: Set("native".to_owned()),
                project_path: Set("/project".to_owned()),
                backing_import_repo_id: Set(None),
                active: Set(true),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .expect("seed real project target");
            trace_stream::ActiveModel {
                id: Set(fixture.scope.clone()),
                principal_id: Set(owner.clone()),
                target_id: Set(target),
                source_repo_id: Set("mtr39-auth-only".to_owned()),
                epoch_id: Set(fixture.epoch.clone()),
                hash_kind: Set(kind.to_owned()),
                tip_oid: Set(None),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .expect("seed owner scope without PACK");
            Self {
                fixture,
                http_port: 0,
                owner,
                outsider,
                next_key_id: Utc::now().timestamp_micros(),
            }
        }

        async fn key(&mut self, username: &str) -> ScopeKey {
            self.next_key_id += 1;
            let id = self.next_key_id;
            let path = self.fixture.shared.path().join(format!("ssh/scope-{id}"));
            git_cli::generate_client_ed25519(&path);
            let public = fs::read_to_string(path.with_extension("pub")).expect("scope public key");
            let fingerprint = git_cli::ssh_fingerprint_sha256_col2(&path.with_extension("pub"));
            self.fixture.db.execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO ssh_keys (id, username, title, ssh_key, finger, created_at) VALUES ($1,$2,$3,$4,$5,now())",
                [id.into(), username.into(), "MTR39 disposable key".into(), public.clone().into(), fingerprint.clone().into()],
            )).await.expect("seed source SSH key");
            let actual: i64 = self
                .fixture
                .db
                .query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT id FROM ssh_keys WHERE id=$1",
                    [id.into()],
                ))
                .await
                .expect("read actual key id")
                .expect("source key row")
                .try_get("", "id")
                .expect("source row id");
            assert_eq!(actual, id);
            ScopeKey {
                id: actual,
                path,
                public,
                fingerprint,
            }
        }

        async fn bind(&self, principal: &str, namespace: &str, credential_id: &str) {
            trace_credential_binding::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                principal_id: Set(principal.to_owned()),
                namespace: Set(namespace.to_owned()),
                credential_id: Set(credential_id.to_owned()),
                created_at: Set(Utc::now().fixed_offset()),
                retired_at: Set(None),
            }
            .insert(&self.fixture.db)
            .await
            .expect("bind actual credential namespace");
        }

        fn static_token(&self, name: &str, path: &str) -> String {
            let token = format!("mtr39-disposable-{}", Uuid::new_v4());
            let config_path = self.fixture.temp.path().join("config.toml");
            let mut config = fs::read_to_string(&config_path).expect("static scope config");
            config.push_str(&format!(
                "\n[[git.push_tokens]]\nname = {name:?}\ntoken = {token:?}\npaths = [{path:?}]\n"
            ));
            fs::write(config_path, config).expect("configure disposable static token");
            token
        }

        async fn start(&mut self, storage_only: bool, token: bool, enforcement: &str) {
            self.start_on(storage_only, token, enforcement, None).await;
        }

        async fn start_on(
            &mut self,
            storage_only: bool,
            token: bool,
            enforcement: &str,
            port: Option<u16>,
        ) {
            self.stop();
            self.fixture.traces_auth = true;
            self.fixture.static_auth = token;
            self.http_port = port.unwrap_or_else(git_cli::reserve_ephemeral_port);
            self.fixture.port = git_cli::reserve_ephemeral_port();
            git_cli::record_allocated_port(self.http_port);
            git_cli::record_allocated_port(self.fixture.port);
            let mut command = self.fixture.command(
                true,
                if storage_only { "trunk" } else { "review" },
                "/third-party",
            );
            command
                .env("MEGA_CEDAR__ENFORCEMENT", enforcement)
                .env("MEGA_GIT__SSH_RECEIVE_PACK", "false")
                .env("MEGA_GIT_OBJECT_CACHE_PREFIX", "disabled");
            git_cli::apply_mega2_public_http_base_env(&mut command, self.http_port);
            command
                .args([
                    "service",
                    "multi",
                    "http",
                    "ssh",
                    "--host",
                    git_cli::service_listen_host(),
                    "-p",
                ])
                .arg(self.http_port.to_string())
                .arg("--ssh-port")
                .arg(self.fixture.port.to_string());
            self.fixture.service = OwnedChild::spawn(&mut command);
            git_cli::record_service_pid(
                self.fixture
                    .service
                    .0
                    .as_ref()
                    .expect("scope multi child")
                    .id(),
            );
            let client = reqwest::Client::builder()
                .timeout(Duration::from_secs(2))
                .build()
                .expect("scope readiness client");
            tokio::time::timeout(LIMIT, async {
                loop {
                    assert!(self.fixture.service.0.as_mut().expect("scope multi child").try_wait().expect("poll scope multi").is_none(), "scope multi exited before readiness");
                    let http = matches!(client.get(git_cli::mega2_host_http_url(self.http_port, "/api/openapi.json")).send().await, Ok(response) if response.status() == reqwest::StatusCode::OK);
                    let ssh = if let Ok(mut socket) = tokio::net::TcpStream::connect(("127.0.0.1", self.fixture.port)).await {
                        let mut banner = [0;4];
                        matches!(tokio::time::timeout(Duration::from_secs(2), socket.read_exact(&mut banner)).await, Ok(Ok(_))) && banner == *b"SSH-"
                    } else { false };
                    if http && ssh && self.fixture.initial_index_ready().await { break; }
                    tokio::time::sleep(Duration::from_millis(100)).await;
                }
            }).await.expect("scope shared HTTP/SSH readiness deadline");
        }

        fn stop(&mut self) {
            self.fixture.stop();
            if self.http_port != 0 {
                git_cli::wait_until_port_closed(self.http_port, Duration::from_secs(5));
                self.http_port = 0;
            }
        }

        async fn connect(&self) -> SshSession {
            let (session,) = tokio::time::timeout(Duration::from_secs(10), async {
                (russh::client::connect(
                    std::sync::Arc::new(russh::client::Config::default()),
                    ("127.0.0.1", self.fixture.port),
                    SshClient,
                )
                .await
                .expect("fresh scope SSH connection"),)
            })
            .await
            .expect("scope SSH connection deadline");
            session
        }

        async fn key_session(&self, login: &str, key: &ScopeKey, expected: bool) -> SshSession {
            let mut session = self.connect().await;
            let key = russh::keys::load_secret_key(&key.path, None).expect("scope private key");
            let result = tokio::time::timeout(
                Duration::from_secs(10),
                session.authenticate_publickey(
                    login,
                    russh::keys::PrivateKeyWithHashAlg::new(std::sync::Arc::new(key), None),
                ),
            )
            .await
            .expect("scope signed-key deadline")
            .expect("scope signed-key response");
            assert_eq!(
                result.success(),
                expected,
                "real key authentication result for requested login"
            );
            session
        }

        async fn password_session(&self, password: &str, expected: bool) -> SshSession {
            let mut session = self.connect().await;
            let result = tokio::time::timeout(
                Duration::from_secs(10),
                session.authenticate_password("traces", password),
            )
            .await
            .expect("scope password deadline")
            .expect("scope password response");
            assert_eq!(
                result.success(),
                expected,
                "real static-password authentication result"
            );
            session
        }

        fn receive_command(&self) -> String {
            format!(
                "git-receive-pack '/.traces/by-scope/{}.git'",
                self.fixture.scope
            )
        }

        async fn receive_allowed(&self, session: &SshSession) {
            let before = snapshot(&self.fixture.db).await;
            tokio::time::timeout(Duration::from_secs(10), async {
                let mut channel = session
                    .channel_open_session()
                    .await
                    .expect("authorized scope channel");
                channel
                    .exec(true, self.receive_command())
                    .await
                    .expect("authorized receive exec");
                let mut data = Vec::new();
                let mut accepted = false;
                while let Some(message) = channel.wait().await {
                    match message {
                        russh::ChannelMsg::Success => accepted = true,
                        russh::ChannelMsg::Data { data: bytes } => {
                            data.extend_from_slice(&bytes);
                            assert!(data.len() < 64 * 1024, "bounded scope advertisement");
                        }
                        russh::ChannelMsg::ExtendedData { data, .. } => assert!(
                            data.is_empty(),
                            "authorized receive cannot use code-write refusal"
                        ),
                        russh::ChannelMsg::Failure | russh::ChannelMsg::Close => {
                            panic!("authorized TraceRepo receive was refused")
                        }
                        _ => {}
                    }
                    if accepted && data.ends_with(b"0000") {
                        break;
                    }
                }
                assert!(
                    accepted && data.ends_with(b"0000"),
                    "real exec success and trace advertisement required"
                );
                assert!(
                    String::from_utf8_lossy(&data).contains("capabilities^{}"),
                    "empty seeded TraceRepo advertisement"
                );
                assert!(!data.windows(4).any(|part| part == b"PACK"));
                assert!(!String::from_utf8_lossy(&data).contains("refs/heads/main"));
                // No PACK/data-plane assertion belongs to this card.
                channel.eof().await.expect("finish auth-only receive");
                channel.close().await.expect("close auth-only receive");
            })
            .await
            .expect("authorized trace receive advertisement deadline");
            unchanged(&before, &snapshot(&self.fixture.db).await);
        }

        async fn receive_refused(&self, session: &SshSession) {
            let before = snapshot(&self.fixture.db).await;
            ssh_refused(session, &self.receive_command(), false).await;
            ssh_refused(
                session,
                &format!(
                    "git-receive-pack '/.traces/by-scope/{}.git'",
                    Uuid::new_v4()
                ),
                false,
            )
            .await;
            unchanged(&before, &snapshot(&self.fixture.db).await);
        }

        async fn code_receive_refused(&self, session: &SshSession) {
            let before = snapshot(&self.fixture.db).await;
            tokio::time::timeout(Duration::from_secs(10), async {
                let mut channel = session
                    .channel_open_session()
                    .await
                    .expect("ordinary code receive channel");
                channel
                    .exec(true, "git-receive-pack '/project/control.git'")
                    .await
                    .expect("ordinary code receive exec");
                let mut stderr = Vec::new();
                let mut eof = false;
                let mut close = false;
                while let Some(message) = channel.wait().await {
                    match message {
                        russh::ChannelMsg::ExtendedData { data, ext } => {
                            assert_eq!(ext, 1);
                            stderr.extend_from_slice(&data);
                        }
                        russh::ChannelMsg::Data { data } => {
                            assert!(data.is_empty(), "ordinary code receive must not advertise")
                        }
                        russh::ChannelMsg::Failure => {
                            panic!("ordinary receive requires existing disabled oracle")
                        }
                        russh::ChannelMsg::Eof => eof = true,
                        russh::ChannelMsg::Close => {
                            close = true;
                            break;
                        }
                        _ => {}
                    }
                }
                assert_eq!(stderr, b"error: SSH receive-pack is disabled\n");
                assert!(eof && close, "ordinary receive disabled EOF/close");
            })
            .await
            .expect("ordinary code receive refused before stdin");
            unchanged(&before, &snapshot(&self.fixture.db).await);
        }
    }

    async fn close_scope_session(session: SshSession) {
        tokio::time::timeout(Duration::from_secs(10), async {
            session
                .disconnect(
                    russh::Disconnect::ByApplication,
                    "scope probe complete",
                    "en",
                )
                .await
                .expect("disconnect scope probe");
            assert!(
                matches!(session.await, Ok(()) | Err(russh::Error::Disconnect)),
                "scope transport close failed"
            );
        })
        .await
        .expect("scope transport close deadline");
    }

    async fn discovery_wire_curl_v0(
        fixture: &ScopeAuthFixture,
        token: Option<&str>,
        label: &str,
    ) -> Response {
        wire_http_request(
            fixture,
            token,
            label,
            &format!("/.traces/by-scope/{}.git", fixture.fixture.scope),
            false,
            false,
            None,
        )
        .await
    }

    async fn wire_http_request(
        fixture: &ScopeAuthFixture,
        token: Option<&str>,
        label: &str,
        locator: &str,
        v2: bool,
        receive: bool,
        request_body: Option<&[u8]>,
    ) -> Response {
        let config_path = fixture
            .fixture
            .temp
            .path()
            .join(format!("{label}.curl-config"));
        let body_path = fixture
            .fixture
            .temp
            .path()
            .join(format!("{label}.curl-body"));
        let header_path = fixture
            .fixture
            .temp
            .path()
            .join(format!("{label}.curl-headers"));
        let stderr_path = fixture
            .fixture
            .temp
            .path()
            .join(format!("{label}.curl-stderr"));
        let service = if receive {
            "git-receive-pack"
        } else {
            "git-upload-pack"
        };
        let endpoint = if request_body.is_some() {
            format!("{locator}/{service}")
        } else {
            format!("{locator}/info/refs?service={service}")
        };
        let url = format!("http://127.0.0.1:{}{endpoint}", fixture.http_port);
        let method = if request_body.is_some() {
            "POST"
        } else {
            "GET"
        };
        let mut config = format!(
            "url = \"{url}\"\nrequest = \"{method}\"\nhttp1.1\nsilent\nshow-error\nconnect-timeout = 2\nmax-time = 10\nmax-filesize = 1048575\nproxy = \"\"\nnoproxy = \"*\"\n"
        );
        if let Some(token) = token {
            config.push_str(&format!("header = \"Authorization: Bearer {token}\"\n"));
        }
        if v2 {
            config.push_str("header = \"Git-Protocol: version=2\"\n");
        }
        if let Some(body) = request_body {
            let request_path = fixture
                .fixture
                .temp
                .path()
                .join(format!("{label}.curl-request"));
            fs::write(&request_path, body).expect("private curl request bytes");
            config.push_str(&format!("header = \"Content-Type: application/x-{service}-request\"\ndata-binary = \"@{}\"\n", request_path.display()));
        }
        let mut options = fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut private_config = options
            .open(&config_path)
            .expect("private curl configuration");
        std::io::Write::write_all(&mut private_config, config.as_bytes())
            .expect("write private curl configuration");
        drop(private_config);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(
                fs::metadata(&config_path)
                    .expect("curl config metadata")
                    .permissions()
                    .mode()
                    & 0o777,
                0o600,
                "curl credential config must be private"
            );
        }
        // -q is deliberately the first argument. No curlrc, proxy environment,
        // credential in argv/URL, verbose trace, or inherited auth is used.
        let mut command = Command::new("/usr/bin/curl");
        command
            .env_clear()
            .current_dir(fixture.fixture.temp.path())
            .args(["-q", "--config"])
            .arg(&config_path)
            .arg("--output")
            .arg(&body_path)
            .arg("--dump-header")
            .arg(&header_path)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::from(
                fs::File::create(&stderr_path).expect("private curl stderr"),
            ));
        let mut child = OwnedChild::spawn(&mut command);
        let deadline = Instant::now() + Duration::from_secs(10);
        let status = loop {
            if let Some(status) = child
                .0
                .as_mut()
                .expect("owned curl")
                .try_wait()
                .expect("poll curl")
            {
                child.0.take();
                break status;
            }
            for (path, limit) in [(&body_path, 1024 * 1024), (&header_path, 64 * 1024)] {
                if let Ok(metadata) = fs::metadata(path) {
                    assert!(metadata.len() < limit, "bounded curl discovery output");
                }
            }
            assert!(Instant::now() < deadline, "curl discovery exceeded 10s");
            tokio::time::sleep(Duration::from_millis(20)).await;
        };
        assert!(
            status.success(),
            "standard curl discovery process failed: {status}"
        );
        let headers = fs::read_to_string(header_path).expect("curl HTTP headers");
        let body = fs::read(body_path).expect("curl raw pkt-line body");
        assert!(headers.len() < 64 * 1024 && body.len() < 1024 * 1024);
        let status = headers
            .lines()
            .next()
            .expect("curl status line")
            .split_whitespace()
            .nth(1)
            .expect("curl status value")
            .parse()
            .expect("numeric curl HTTP status");
        Response {
            status,
            headers,
            body,
        }
    }

    fn discovery_wire_packets(mut bytes: &[u8]) -> Vec<Vec<u8>> {
        let mut packets = Vec::new();
        while !bytes.is_empty() {
            assert!(
                bytes.len() >= 4 && bytes[..4].iter().all(u8::is_ascii_hexdigit),
                "complete Git pkt-line header"
            );
            let size =
                usize::from_str_radix(std::str::from_utf8(&bytes[..4]).expect("pkt-line hex"), 16)
                    .expect("pkt-line length");
            if size == 0 {
                packets.push(Vec::new());
                bytes = &bytes[4..];
            } else {
                assert!(
                    (5..=65520).contains(&size) && size <= bytes.len(),
                    "complete bounded Git pkt-line"
                );
                packets.push(bytes[4..size].to_vec());
                bytes = &bytes[size..];
            }
        }
        packets
    }

    pub async fn http_v0_metadata_discovery_probe() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(ScopeAuthFixture::new(&db).await);
            let fixture = fixture.as_mut().expect("HTTP v0 discovery fixture");
            let token = fixture.static_token("mtr92-discovery-owner", "/project");
            fixture
                .bind(&fixture.owner, "static_push_token", "mtr92-discovery-owner")
                .await;
            fixture.start(true, true, "off").await;
            let before = snapshot(&db).await;
            let unauthenticated =
                discovery_wire_curl_v0(fixture, None, "mtr92-unauthenticated").await;
            assert_eq!(
                unauthenticated.status, 401,
                "the same real discovery requires authentication"
            );
            assert!(unauthenticated.body.is_empty());
            let authorized =
                discovery_wire_curl_v0(fixture, Some(&token), "mtr92-authorized").await;
            assert_eq!(
                authorized.status, 200,
                "current bound owner must receive real HTTP discovery"
            );
            assert!(
                authorized
                    .headers
                    .to_ascii_lowercase()
                    .contains("application/x-git-upload-pack-advertisement")
            );
            let packets = discovery_wire_packets(&authorized.body);
            assert_eq!(
                packets.len(),
                4,
                "HTTP v0 service, flush, one empty ref, flush"
            );
            assert_eq!(packets[0], b"# service=git-upload-pack\n");
            assert!(packets[1].is_empty() && packets[3].is_empty());
            assert!(
                packets[2]
                    .starts_with(format!("{} capabilities^{{}}\0", "0".repeat(40)).as_bytes()),
                "real existing empty SHA1 scope advertisement"
            );
            let line = std::str::from_utf8(&packets[2]).expect("UTF8 v0 advertisement");
            let (_, capabilities) = line.split_once('\0').expect("v0 capabilities follow NUL");
            assert!(
                capabilities
                    .split_ascii_whitespace()
                    .any(|cap| cap == "object-format=sha1")
            );
            unchanged(&before, &snapshot(&db).await);
            assert!(
                capabilities
                    .split_ascii_whitespace()
                    .any(|cap| cap == "libra-traces-v1"),
                "MTR92_WIRE_ORACLE: missing libra-traces-v1 on authenticated HTTP v0 discovery"
            );
        })
        .catch_unwind()
        .await;
        let cleanup = std::panic::catch_unwind(AssertUnwindSafe(|| {
            if let Some(fixture) = &mut fixture {
                fixture.stop();
            }
        }));
        let closed = db.close().await;
        drop(guard);
        if (result.is_err() || cleanup.is_err())
            && let Some(fixture) = fixture.take()
        {
            let logs = fixture.fixture.temp.keep();
            for name in [
                "process.out",
                "process.err",
                "mtr92-authorized.curl-body",
                "mtr92-authorized.curl-headers",
                "mtr92-authorized.curl-stderr",
            ] {
                if let Ok(bytes) = fs::read(logs.join(name)) {
                    eprintln!(
                        "HTTP v0 discovery failure artifact: file={} sha256={}",
                        logs.join(name).display(),
                        hex::encode(Sha256::digest(bytes))
                    );
                }
            }
        }
        drop(fixture);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        if let Err(panic) = cleanup {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close discovery pool before database guard");
    }

    #[derive(Debug, PartialEq, Eq)]
    struct WireMetadata {
        server: String,
        scope: Option<String>,
        format: String,
    }

    struct WireExpected<'a> {
        locator: &'a str,
        kind: &'a str,
        scope: Option<&'a str>,
        v2: bool,
        receive: bool,
    }

    fn wire_metadata(bytes: &[u8], http: bool, expected: &WireExpected<'_>) -> WireMetadata {
        wire_metadata_with_tip(bytes, http, expected, None)
    }

    fn wire_metadata_with_tip(
        bytes: &[u8],
        http: bool,
        expected: &WireExpected<'_>,
        tip: Option<&str>,
    ) -> WireMetadata {
        let mut packets = discovery_wire_packets(bytes);
        if http && !expected.v2 {
            let service = if expected.receive {
                "git-receive-pack"
            } else {
                "git-upload-pack"
            };
            assert_eq!(
                packets.remove(0),
                format!("# service={service}\n").as_bytes()
            );
            assert!(packets.remove(0).is_empty(), "HTTP service flush");
        }
        assert!(packets.pop().expect("advertisement flush").is_empty());
        let capabilities: Vec<String> = if expected.v2 {
            assert!(!expected.receive, "Git v2 is upload discovery only");
            let lines: Vec<_> = packets
                .into_iter()
                .map(|line| String::from_utf8(line).expect("v2 UTF8 capability"))
                .collect();
            assert_eq!(lines.first().map(String::as_str), Some("version 2\n"));
            assert_eq!(lines.get(1).map(String::as_str), Some("agent=mega/0.1.0\n"));
            assert_eq!(lines.get(2).map(String::as_str), Some("ls-refs\n"));
            assert_eq!(lines.get(3).map(String::as_str), Some("fetch\n"));
            assert!(lines.iter().all(|line| line.ends_with('\n')));
            lines
                .into_iter()
                .skip(1)
                .map(|line| line.trim_end_matches('\n').to_owned())
                .collect()
        } else {
            assert_eq!(packets.len(), 1, "one seeded empty trace ref");
            let line = std::str::from_utf8(&packets[0]).expect("v0 UTF8 trace ref");
            let (reference, capabilities) =
                line.split_once('\0').expect("v0 NUL capability separator");
            let width = if expected.kind == "sha1" { 40 } else { 64 };
            let expected_reference = match tip {
                Some(tip) => {
                    assert_eq!(tip.len(), width, "actual tip has authorized hash width");
                    format!("{tip} refs/libra/traces")
                }
                None => format!("{} capabilities^{{}}", "0".repeat(width)),
            };
            assert_eq!(
                reference, expected_reference,
                "authorized metadata and actual tip"
            );
            assert!(capabilities.ends_with('\n'));
            capabilities
                .split_ascii_whitespace()
                .map(str::to_owned)
                .collect()
        };
        assert_eq!(
            capabilities
                .iter()
                .filter(|cap| cap.as_str() == "libra-traces-v1")
                .count(),
            1
        );
        let values = |prefix: &str| {
            capabilities
                .iter()
                .filter_map(|cap| cap.strip_prefix(prefix).map(str::to_owned))
                .collect::<Vec<_>>()
        };
        let servers = values("libra-traces-server=");
        assert_eq!(servers, [TRACE_SERVER_ID]);
        let scopes = values("libra-traces-scope=");
        assert_eq!(
            scopes,
            expected
                .scope
                .into_iter()
                .map(str::to_owned)
                .collect::<Vec<_>>(),
            "only the actual existing stream UUID is advertised"
        );
        assert_eq!(values("object-format="), [expected.kind]);
        for unsupported in [
            "shallow",
            "filter",
            "ofs-delta",
            "delete-refs",
            "side-band-64k",
            "fetch=shallow filter",
        ] {
            assert!(
                !capabilities.iter().any(|cap| cap == unsupported),
                "traces advertises only implemented capabilities"
            );
        }
        if !expected.v2 {
            assert_eq!(
                capabilities.iter().any(|cap| cap == "report-status"),
                expected.receive
            );
            assert_eq!(
                capabilities.iter().any(|cap| cap == "no-thin"),
                expected.receive
            );
        }
        if expected.v2 {
            let mut exact = vec![
                "agent=mega/0.1.0".to_owned(),
                "ls-refs".to_owned(),
                "fetch".to_owned(),
                format!("object-format={}", expected.kind),
                "libra-traces-v1".to_owned(),
                format!("libra-traces-server={TRACE_SERVER_ID}"),
            ];
            if let Some(scope) = expected.scope {
                exact.push(format!("libra-traces-scope={scope}"));
            }
            assert_eq!(capabilities, exact, "exact authorized v2 capability lines");
        }
        WireMetadata {
            server: servers[0].clone(),
            scope: scopes.into_iter().next(),
            format: expected.kind.to_owned(),
        }
    }

    async fn wire_ssh_advertisement(
        session: &SshSession,
        locator: &str,
        v2: bool,
        receive: bool,
    ) -> Vec<u8> {
        tokio::time::timeout(Duration::from_secs(10), async {
            let mut channel = session
                .channel_open_session()
                .await
                .expect("wire discovery SSH channel");
            if v2 {
                channel
                    .set_env(false, "GIT_PROTOCOL", "version=2")
                    .await
                    .expect("wire SSH Git protocol env");
            }
            let service = if receive {
                "git-receive-pack"
            } else {
                "git-upload-pack"
            };
            channel
                .exec(true, format!("{service} '{locator}'"))
                .await
                .expect("wire SSH discovery exec");
            let mut bytes = Vec::new();
            let mut accepted = false;
            while let Some(message) = channel.wait().await {
                match message {
                    russh::ChannelMsg::Success => accepted = true,
                    russh::ChannelMsg::Data { data } => {
                        bytes.extend_from_slice(&data);
                        assert!(bytes.len() < 64 * 1024, "bounded SSH discovery");
                    }
                    russh::ChannelMsg::ExtendedData { data, .. } => assert!(
                        data.is_empty(),
                        "discovery cannot use generic SSH error output"
                    ),
                    russh::ChannelMsg::Failure | russh::ChannelMsg::Close => {
                        panic!("authorized SSH discovery refused")
                    }
                    _ => {}
                }
                if accepted && bytes.ends_with(b"0000") {
                    break;
                }
            }
            assert!(
                accepted && bytes.ends_with(b"0000"),
                "actual exec success and complete advertisement required"
            );
            channel
                .eof()
                .await
                .expect("finish discovery-only SSH request");
            channel
                .close()
                .await
                .expect("close discovery-only SSH channel");
            bytes
        })
        .await
        .expect("wire SSH advertisement deadline")
    }

    async fn wire_expect_metadata(
        fixture: &ScopeAuthFixture,
        token: &str,
        ssh: Option<&SshSession>,
        expected: WireExpected<'_>,
    ) -> WireMetadata {
        let before = snapshot(&fixture.fixture.db).await;
        let response = wire_http_request(
            fixture,
            Some(token),
            &format!("wire-{}", Uuid::new_v4()),
            expected.locator,
            expected.v2,
            expected.receive,
            None,
        )
        .await;
        assert_eq!(response.status, 200, "authorized actual curl discovery");
        let service = if expected.receive {
            "git-receive-pack"
        } else {
            "git-upload-pack"
        };
        assert!(
            response
                .headers
                .to_ascii_lowercase()
                .contains(&format!("application/x-{service}-advertisement"))
        );
        let http = wire_metadata(&response.body, true, &expected);
        if let Some(session) = ssh {
            let bytes =
                wire_ssh_advertisement(session, expected.locator, expected.v2, expected.receive)
                    .await;
            assert_eq!(
                wire_metadata(&bytes, false, &expected),
                http,
                "same configured server and actual stream on HTTP/SSH"
            );
        }
        unchanged(&before, &snapshot(&fixture.fixture.db).await);
        http
    }

    async fn wire_expect_refusal(
        fixture: &ScopeAuthFixture,
        token: Option<&str>,
        ssh: Option<&SshSession>,
        locator: &str,
        v2: bool,
        receive: bool,
        status: u16,
    ) -> Vec<u8> {
        let before = snapshot(&fixture.fixture.db).await;
        let response = wire_http_request(
            fixture,
            token,
            &format!("wire-denied-{}", Uuid::new_v4()),
            locator,
            v2,
            receive,
            None,
        )
        .await;
        assert_eq!(
            response.status, status,
            "actual discovery refusal, not setup/transport failure"
        );
        assert!(
            !response
                .body
                .windows(b"libra-traces".len())
                .any(|part| part == b"libra-traces")
        );
        if status == 401 {
            assert!(response.body.is_empty());
        }
        if let Some(session) = ssh {
            let service = if receive {
                "git-receive-pack"
            } else {
                "git-upload-pack"
            };
            ssh_refused(session, &format!("{service} '{locator}'"), v2).await;
        }
        unchanged(&before, &snapshot(&fixture.fixture.db).await);
        response.body
    }

    fn wire_by_path(target: &str, source: &str, epoch: &str, kind: &str) -> String {
        format!(
            "/.traces/by-path/{}/self/{}/{epoch}/{kind}.git",
            URL_SAFE_NO_PAD.encode(target),
            URL_SAFE_NO_PAD.encode(source)
        )
    }

    async fn wire_access_token(
        fixture: &mut ScopeAuthFixture,
        username: &str,
        principal: &str,
    ) -> String {
        fixture.next_key_id += 1;
        let id = fixture.next_key_id;
        let token = format!("mtr92-disposable-{}", Uuid::new_v4());
        mega2_core::access_token::ActiveModel {
            id: Set(id),
            username: Set(username.to_owned()),
            token: Set(token.clone()),
            created_at: Set(Utc::now().naive_utc()),
            ..Default::default()
        }
        .insert(&fixture.fixture.db)
        .await
        .expect("current real Mono access token");
        fixture
            .bind(principal, "mono_account", &format!("access-token:{id}"))
            .await;
        token
    }

    async fn wire_code_control(fixture: &ScopeAuthFixture, ssh: Option<&SshSession>, v2: bool) {
        let before = snapshot(&fixture.fixture.db).await;
        let response = wire_http_request(
            fixture,
            None,
            &format!("wire-code-{}", Uuid::new_v4()),
            "/.git",
            v2,
            false,
            None,
        )
        .await;
        assert_eq!(response.status, 200);
        let mut advertisements = vec![response.body];
        if let Some(session) = ssh {
            advertisements.push(wire_ssh_advertisement(session, "/.git", v2, false).await);
        }
        for bytes in advertisements {
            assert!(
                !bytes
                    .windows(b"libra-traces".len())
                    .any(|part| part == b"libra-traces"),
                "ordinary code has no traces capabilities"
            );
            let packets = discovery_wire_packets(&bytes);
            assert!(packets.last().expect("code advertisement flush").is_empty());
            if v2 {
                assert_eq!(packets[0], b"version 2\n");
                assert!(packets.iter().any(|line| line == b"fetch=shallow filter\n"));
            } else {
                assert!(
                    bytes
                        .windows(b"refs/heads/main".len())
                        .any(|part| part == b"refs/heads/main"),
                    "positive ordinary code refs remain"
                );
            }
            assert!(
                bytes
                    .windows(b"object-format=sha1".len())
                    .any(|part| part == b"object-format=sha1")
            );
        }
        unchanged(&before, &snapshot(&fixture.fixture.db).await);
    }

    async fn wire_standard_push_status(fixture: &ScopeAuthFixture, token: &str, kind: &str) {
        let git = &fixture.fixture;
        git.git(&[
            "init",
            "--initial-branch=main",
            &format!("--object-format={kind}"),
            "trace-source",
        ]);
        git.git(&["-C", "trace-source", "config", "pack.window", "0"]);
        git.git(&["-C", "trace-source", "config", "gc.auto", "0"]);
        let checkpoint = git.shared.path().join("trace-source/checkpoint/ab/cd");
        fs::create_dir_all(&checkpoint).expect("standard status checkpoint");
        fs::write(
            checkpoint.join("metadata.json"),
            b"{\"schema_version\":2}\n",
        )
        .expect("standard status metadata");
        fs::write(
            checkpoint.join("raw.bin"),
            b"MTR92 standard report-status fixture\n",
        )
        .expect("standard status raw capture");
        let tip = http_git_commit(git, "MTR92 standard push status");
        let width = if kind == "sha1" { 40 } else { 64 };
        assert_eq!(tip.len(), width);
        let pack = git.git(&[
            "-C",
            "trace-source",
            "pack-objects",
            "--stdout",
            "--revs",
            "--all",
            "--window=0",
            "--no-reuse-delta",
            "--no-reuse-object",
        ]);
        assert!(pack.starts_with(b"PACK"));
        let epoch = Uuid::new_v4().to_string();
        let locator = wire_by_path("/project", "mtr92-status-source", &epoch, kind);
        let mut request = Vec::new();
        pkt(
            &mut request,
            &format!(
                "{} {tip} refs/libra/traces\0report-status object-format={kind}\n",
                "0".repeat(width)
            ),
        );
        request.extend_from_slice(b"0000");
        request.extend_from_slice(&pack);
        // Only the already delivered HTTP data plane is used here. SSH PACK
        // roundtrips remain MTR12; both discovery selectors regress this status.
        let response = wire_http_request(
            fixture,
            Some(token),
            &format!("wire-status-{}", Uuid::new_v4()),
            &locator,
            false,
            true,
            Some(&request),
        )
        .await;
        assert_eq!(response.status, 200, "real standard report-status push");
        assert!(
            response
                .headers
                .to_ascii_lowercase()
                .contains("application/x-git-receive-pack-result")
        );
        assert_eq!(
            discovery_wire_packets(&response.body),
            vec![
                b"unpack ok\n".to_vec(),
                b"ok refs/libra/traces\n".to_vec(),
                Vec::new()
            ],
            "standard ok never carries custom metadata or UUIDs"
        );
        let stream = trace_stream::Entity::find()
            .filter(trace_stream::Column::EpochId.eq(epoch))
            .one(&git.db)
            .await
            .expect("actual standard push stream")
            .expect("standard push published a stream");
        assert_eq!(stream.principal_id, fixture.owner);
        assert_eq!(stream.tip_oid.as_deref(), Some(tip.as_str()));
        assert_eq!(stream.hash_kind, kind);
        wait_for_trace_indexed(&git.db, &stream.id).await;
    }

    // MTR-16: a real push of a multi-part UTF-8 transcript is sliced by the service.
    pub async fn run_fragment_projection(without_extension: bool) {
        let (guard, db) = if without_extension {
            super::no_extension_database().await
        } else {
            traces_db::TracesDb::migrated().await
        };
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(ScopeAuthFixture::new(&db).await);
            let f = fixture.as_mut().expect("fragment fixture");
            if without_extension {
                let extension = db.query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT extname FROM pg_catalog.pg_extension WHERE extname = 'pg_trgm'".to_owned(),
                )).await.expect("query extension");
                assert!(extension.is_none(), "fixture must not contain pg_trgm");
                f.fixture.start(false, "trunk", "/third-party").await;
                let code_url = git_cli::mega2_http_url(f.fixture.port, "/.git");
                let output = git_cli::git_cli_no_auth(f.fixture.shared.path(), &["ls-remote", &code_url]);
                assert!(output.status.success(), "ordinary Git discovery without pg_trgm: {}", String::from_utf8_lossy(&output.stderr));
                f.fixture.stop();
            }
            let key = f.key(SCOPE_WRITER).await;
            let name = format!("trace-ssh-key:{}", key.id);
            let _token = f.static_token(&name, "/project");
            f.bind(&f.owner, "mono_account", &format!("ssh-key:{}", key.id))
                .await;
            f.bind(&f.owner, "static_push_token", &name).await;
            f.start(true, true, "off").await;
            let path = wire_by_path("/project", "mtr16-source", &f.fixture.epoch, "sha1");
            let shared = f.fixture.shared.path();
            let ssh_dir = shared.join("ssh");
            fs::create_dir_all(&ssh_dir).expect("fragment SSH directory");
            fs::copy(&key.path, ssh_dir.join("client_ed25519")).expect("fragment client key");
            git_cli::write_known_hosts_via_keyscan(&ssh_dir.join("known_hosts"), f.fixture.port);
            let ssh = git_cli::git_ssh_command(shared, f.fixture.port);
            let url = format!(
                "ssh://traces@{}:{}{}",
                git_cli::mega2_reachable_host(),
                f.fixture.port,
                path
            );
            f.fixture
                .git(&["init", "--object-format=sha1", "mtr16-source"]);
            let leaf = shared.join("mtr16-source/checkpoint/ab/cd");
            fs::create_dir_all(leaf.join("events")).expect("events dir");
            fs::create_dir_all(leaf.join("transcript")).expect("transcript dir");
            let metadata = br#"{"schema_version":2,"checkpoint_id":"abcd","agent_kind":"claude_code","created_at":1700000000}"#;
            let events = b"{}\n";
            let mut part_a = String::new();
            while part_a.len() < 16_383 {
                part_a.push_str(&format!("{:08x}-", part_a.len()));
            }
            part_a.push('中');
            let part_b = "PART-TWO-中";
            let report = b"{}";
            fs::write(leaf.join("metadata.json"), metadata).expect("metadata");
            fs::write(leaf.join("events/lifecycle.jsonl"), events).expect("events");
            fs::write(leaf.join("transcript/claude_code.jsonl.001"), &part_a).expect("part 1");
            fs::write(leaf.join("transcript/claude_code.jsonl.002"), part_b).expect("part 2");
            fs::write(leaf.join("redaction_report.json"), report).expect("report");
            let oid = |relative: &str| {
                f.fixture.git_text(&[
                    "-C",
                    "mtr16-source",
                    "hash-object",
                    "-w",
                    &format!("checkpoint/ab/cd/{relative}"),
                ])
            };
            let metadata_oid = oid("metadata.json");
            let events_oid = oid("events/lifecycle.jsonl");
            let part_a_oid = oid("transcript/claude_code.jsonl.001");
            let part_b_oid = oid("transcript/claude_code.jsonl.002");
            let report_oid = oid("redaction_report.json");
            let mut logical = part_a.into_bytes();
            logical.extend_from_slice(part_b.as_bytes());
            let mut covered = Sha256::new();
            covered.update(metadata);
            covered.update(events);
            covered.update(&logical);
            covered.update(report);
            let digest = hex::encode(covered.finalize());
            let hash_file = format!("sha256:{digest}");
            fs::write(leaf.join("content_hash.txt"), &hash_file).expect("content hash");
            let hash_oid = oid("content_hash.txt");
            let manifest = serde_json::json!({
                "schema_version": 1,
                "checkpoint_id": "abcd",
                "content_hash": {
                    "algorithm": "sha256",
                    "path": "content_hash.txt",
                    "coverage": ["metadata", "lifecycle_events", "transcript", "redaction_report"]
                },
                "entries": {
                    "metadata": {"path": "metadata.json", "oid": metadata_oid, "byte_len": metadata.len()},
                    "lifecycle_events": {"path": "events/lifecycle.jsonl", "oid": events_oid, "byte_len": events.len(), "schema_version": 2},
                    "transcript": {
                        "path": "transcript/claude_code.jsonl",
                        "redaction": "redacted",
                        "byte_len": logical.len(),
                        "chunked": true,
                        "parts": [
                            {"path": "transcript/claude_code.jsonl.001", "oid": part_a_oid, "byte_len": logical.len() - part_b.len()},
                            {"path": "transcript/claude_code.jsonl.002", "oid": part_b_oid, "byte_len": part_b.len()}
                        ]
                    },
                    "redaction_report": {"path": "redaction_report.json", "oid": report_oid, "byte_len": report.len()},
                    "content_hash": {"path": "content_hash.txt", "oid": hash_oid, "byte_len": hash_file.len()}
                }
            });
            fs::write(leaf.join("manifest.json"), serde_json::to_vec(&manifest).expect("manifest json")).expect("manifest");
            f.fixture.git(&["-C", "mtr16-source", "add", "."]);
            f.fixture.git(&[
                "-C",
                "mtr16-source",
                "-c",
                "user.name=MTR16",
                "-c",
                "user.email=mtr16@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "fragments",
            ]);
            let tip = f
                .fixture
                .git_text(&["-C", "mtr16-source", "rev-parse", "HEAD"]);
            let _ = &tip;
            let stored_part = fs::read(leaf.join("transcript/claude_code.jsonl.001")).expect("reread part");
            let push = git_cli::git_cli_ssh(
                shared,
                &ssh,
                &[
                    "-C",
                    "mtr16-source",
                    "push",
                    "--no-thin",
                    &url,
                    "HEAD:refs/libra/traces",
                ],
            );
            assert!(
                push.status.success(),
                "fragment push failed: {}",
                String::from_utf8_lossy(&push.stderr)
            );
            let deadline = Instant::now() + Duration::from_secs(30);
            let bodies: Vec<String> = loop {
                let rows = db
                    .query_all_raw(Statement::from_string(
                        DatabaseBackend::Postgres,
                        "SELECT body, ascii_fold, index_version FROM trace_fragment".to_owned(),
                    ))
                    .await
                    .expect("fragment query");
                if !rows.is_empty() {
                    break rows
                        .into_iter()
                        .map(|row| {
                            let version: i64 = row.try_get("", "index_version").expect("version");
                            assert_eq!(version, 1);
                            let body: String = row.try_get("", "body").expect("body");
                            let folded: String = row.try_get("", "ascii_fold").expect("fold");
                            assert!(body.len() <= 16 * 1024);
                            assert_eq!(folded, {
                                body.chars()
                                    .map(|ch| if ch.is_ascii_uppercase() { ch.to_ascii_lowercase() } else { ch })
                                    .collect::<String>()
                            });
                            body
                        })
                        .collect();
                }
                let journals = db
                    .query_all_raw(Statement::from_string(
                        DatabaseBackend::Postgres,
                        "SELECT state FROM trace_ref_update".to_owned(),
                    ))
                    .await
                    .expect("journal diag")
                    .into_iter()
                    .map(|row| row.try_get::<String>("", "state").unwrap_or_default())
                    .collect::<Vec<_>>();
                let sessions = db
                    .query_all_raw(Statement::from_string(
                        DatabaseBackend::Postgres,
                        "SELECT session_key FROM trace_session".to_owned(),
                    ))
                    .await
                    .expect("session diag")
                    .into_iter()
                    .map(|row| row.try_get::<String>("", "session_key").unwrap_or_default())
                    .collect::<Vec<_>>();
                assert!(
                    Instant::now() < deadline,
                    "fragments were not projected\njournals: {journals:?}\nsessions: {sessions:?}\nstderr:\n{}",
                    fs::read_to_string(f.fixture.temp.path().join("process.err")).unwrap_or_default()
                );
                tokio::time::sleep(Duration::from_millis(200)).await;
            };
            let text = String::from_utf8(logical).expect("logical utf-8");
            assert!(bodies.len() >= 2, "long transcript splits");
            let mut bodies = bodies;
            bodies.sort_by_key(|body| text.find(body).expect("fragment is a slice of the transcript"));
            let mut rebuilt = bodies[0].clone();
            for body in bodies.iter().skip(1) {
                let previous = rebuilt.len();
                let max = previous.min(body.len());
                let overlap = (256..=max)
                    .rev()
                    .find(|size| body.is_char_boundary(*size) && rebuilt.ends_with(&body[..*size]))
                    .expect("adjacent overlap");
                assert!(overlap >= 256);
                rebuilt.push_str(&body[overlap..]);
            }
            assert_eq!(rebuilt, text);
            let reread = f.fixture.git_text(&[
                "-C",
                "mtr16-source",
                "cat-file",
                "blob",
                "HEAD:checkpoint/ab/cd/transcript/claude_code.jsonl.001",
            ]);
            assert_eq!(reread.as_bytes(), stored_part.as_slice());
        })
        .catch_unwind()
        .await;
        if let Some(fixture) = fixture.as_mut() {
            fixture.stop();
        }
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close fragment projection pool");
    }

    // TRB-64: a real typed publish writes commit/tree only to PostgreSQL and
    // keeps the blob body under the final stream object key.
    #[cfg(mega2_test_seam)]
    pub async fn trace_typed_publish_roundtrip() {
        use mega2_core::traces_typed_test_ops as ops;

        let (guard, db) = traces_db::TracesDb::migrated().await;
        // Seed the fixture while storage is still legacy: maintenance and
        // active states reject its stream insert.
        let mut fixture = Some(ScopeAuthFixture::new(&db).await);
        ops::prepare_indexes(&db).await.expect("indexes");
        ops::begin(&db, "it-publish-roundtrip")
            .await
            .expect("begin");
        let store = ops::mock_objects();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(60);
        ops::verify(&db, &store, false, deadline)
            .await
            .expect("verify");
        ops::ready(&db, &store, deadline).await.expect("ready");
        let evidence = b"continuous-archive: on\nrpo: 5m\nrestore-drill: 2026-12-03\n";
        let digest: [u8; 32] = Sha256::digest(evidence).into();
        ops::record_recovery(
            &db,
            "it-publish-roundtrip",
            evidence,
            &digest,
            &[1u8; 32],
            &[2u8; 32],
        )
        .await
        .expect("recovery");
        ops::admission_set_for_test(
            &db,
            10_000_000,
            "closed",
            None,
            0,
            0,
            "it-pub-data",
            "it-pub-wal",
            3600,
            1,
            1,
            0,
            1,
            0,
        )
        .await
        .expect("admission");
        db.execute_unprepared(
            "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
             VALUES ('it-pub-data', 100000000000, 1, clock_timestamp(), 'it-pub-data'),
                    ('it-pub-wal', 100000000000, 1, clock_timestamp(), 'it-pub-wal')",
        )
        .await
        .expect("readings");
        ops::activate_for_test(&db).await.expect("activate");

        let result = AssertUnwindSafe(async {
            let f = fixture.as_mut().expect("roundtrip fixture");
            let name = format!("trb64-token:{}", Uuid::new_v4().simple());
            let token = f.static_token(&name, "/project");
            f.bind(&f.owner, "static_push_token", &name).await;
            f.start(true, true, "off").await;
            let path = wire_by_path("/project", "trb64-source", &f.fixture.epoch, "sha1");
            let shared = f.fixture.shared.path();
            let url = git_cli::mega2_http_url(f.http_port, &path);
            f.fixture.git(&["init", "--object-format=sha1", "trb64-source"]);
            let leaf = shared.join("trb64-source/checkpoint/ab/cd");
            fs::create_dir_all(leaf.join("events")).expect("events");
            fs::create_dir_all(leaf.join("transcript")).expect("transcript");
            let metadata = br#"{"schema_version":2,"checkpoint_id":"abcd","agent_kind":"claude_code","created_at":1700000000}"#;
            let events = b"{}\n";
            let transcript = b"TRB64-TYPED-BLOB-BODY";
            let report = b"{}";
            fs::write(leaf.join("metadata.json"), metadata).expect("metadata");
            fs::write(leaf.join("events/lifecycle.jsonl"), events).expect("events");
            fs::write(leaf.join("transcript/claude_code.jsonl"), transcript).expect("transcript");
            fs::write(leaf.join("redaction_report.json"), report).expect("report");
            let oid = |relative: &str| {
                f.fixture.git_text(&[
                    "-C",
                    "trb64-source",
                    "hash-object",
                    "-w",
                    &format!("checkpoint/ab/cd/{relative}"),
                ])
            };
            let metadata_oid = oid("metadata.json");
            let events_oid = oid("events/lifecycle.jsonl");
            let transcript_oid = oid("transcript/claude_code.jsonl");
            let report_oid = oid("redaction_report.json");
            let mut covered = Sha256::new();
            covered.update(metadata);
            covered.update(events);
            covered.update(transcript);
            covered.update(report);
            let hash_file = format!("sha256:{}", hex::encode(covered.finalize()));
            fs::write(leaf.join("content_hash.txt"), &hash_file).expect("content hash");
            let hash_oid = oid("content_hash.txt");
            let manifest = serde_json::json!({
                "schema_version": 1,
                "checkpoint_id": "abcd",
                "content_hash": {
                    "algorithm": "sha256",
                    "path": "content_hash.txt",
                    "coverage": ["metadata", "lifecycle_events", "transcript", "redaction_report"]
                },
                "entries": {
                    "metadata": {"path": "metadata.json", "oid": metadata_oid, "byte_len": metadata.len()},
                    "lifecycle_events": {"path": "events/lifecycle.jsonl", "oid": events_oid, "byte_len": events.len(), "schema_version": 2},
                    "transcript": {"path": "transcript/claude_code.jsonl", "oid": transcript_oid, "byte_len": transcript.len()},
                    "redaction_report": {"path": "redaction_report.json", "oid": report_oid, "byte_len": report.len()},
                    "content_hash": {"path": "content_hash.txt", "oid": hash_oid, "byte_len": hash_file.len()}
                }
            });
            fs::write(leaf.join("manifest.json"), serde_json::to_vec(&manifest).expect("manifest json"))
                .expect("manifest");
            f.fixture.git(&["-C", "trb64-source", "add", "."]);
            f.fixture.git(&[
                "-C", "trb64-source", "-c", "user.name=TRB64", "-c",
                "user.email=trb64@example.invalid", "-c", "commit.gpgsign=false",
                "commit", "-m", "typed roundtrip",
            ]);
            let tip = f.fixture.git_text(&["-C", "trb64-source", "rev-parse", "HEAD"]);
            let tree = f.fixture.git_text(&["-C", "trb64-source", "rev-parse", "HEAD^{tree}"]);
            let push = git_cli::git_cli(
                shared,
                &token,
                &["-C", "trb64-source", "push", "--no-thin", &url, "HEAD:refs/libra/traces"],
            );
            assert!(
                push.status.success(),
                "typed push failed: {}\nstdout:\n{}\nstderr:\n{}",
                String::from_utf8_lossy(&push.stderr),
                fs::read_to_string(f.fixture.temp.path().join("process.out")).unwrap_or_default(),
                fs::read_to_string(f.fixture.temp.path().join("process.err")).unwrap_or_default()
            );
            let stream = trace_stream::Entity::find()
                .filter(trace_stream::Column::SourceRepoId.eq("trb64-source"))
                .one(&db)
                .await
                .expect("stream query")
                .expect("typed push created the stream");
            assert_eq!(stream.tip_oid.as_deref(), Some(tip.as_str()));
            let commit_row: (String, Option<Vec<u8>>) = db
                .query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT object_type, raw_bytes FROM trace_git_object \
                     WHERE stream_id = $1 AND oid = $2",
                    [stream.id.clone().into(), tip.clone().into()],
                ))
                .await
                .expect("commit row")
                .expect("commit typed row")
                .try_get::<String>("", "object_type")
                .map(|kind| (kind, None))
                .expect("commit type");
            assert_eq!(commit_row.0, "commit");
            for sentinel in [&tip, &tree] {
                let row = db
                    .query_one_raw(Statement::from_sql_and_values(
                        DatabaseBackend::Postgres,
                        "SELECT raw_bytes FROM trace_git_object WHERE stream_id = $1 AND oid = $2",
                        [stream.id.clone().into(), sentinel.clone().into()],
                    ))
                    .await
                    .expect("sentinel row")
                    .expect("sentinel typed row");
                let raw: Option<Vec<u8>> = row.try_get("", "raw_bytes").expect("raw");
                assert!(raw.is_some(), "commit/tree raw lives in PostgreSQL");
            }
            let blob = db
                .query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT raw_bytes FROM trace_git_object WHERE stream_id = $1 AND oid = $2",
                    [stream.id.clone().into(), transcript_oid.clone().into()],
                ))
                .await
                .expect("blob row")
                .expect("blob typed row");
            let blob_raw: Option<Vec<u8>> = blob.try_get("", "raw_bytes").expect("blob raw");
            assert!(blob_raw.is_none(), "blob witness stores no raw");
            // Object keys: commit/tree have none; blob has its final key.
            let root = f.fixture.temp.path().join("objects");
            let mut bodies = Vec::new();
            fn walk(dir: &std::path::Path, bodies: &mut Vec<Vec<u8>>) {
                if let Ok(entries) = fs::read_dir(dir) {
                    for entry in entries.flatten() {
                        let path = entry.path();
                        if path.is_dir() {
                            walk(&path, bodies);
                        } else if let Ok(bytes) = fs::read(&path) {
                            bodies.push(bytes);
                        }
                    }
                }
            }
            walk(&root, &mut bodies);
            let commit_raw = f.fixture.git(&["-C", "trb64-source", "cat-file", "commit", &tip]);
            let tree_raw = f.fixture.git(&["-C", "trb64-source", "cat-file", "tree", &tree]);
            assert!(
                !bodies.iter().any(|bytes| bytes == &commit_raw),
                "commit has no final object key"
            );
            assert!(
                !bodies.iter().any(|bytes| bytes == &tree_raw),
                "tree has no final object key"
            );
            assert!(
                bodies.iter().any(|bytes| bytes == transcript),
                "blob body is at the stream key"
            );
        })
        .catch_unwind()
        .await;
        if let Some(fixture) = fixture.as_mut() {
            fixture.stop();
        }
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close roundtrip pool");
    }

    // TRB-12: projection and transcript reads go through the unified reader.
    pub async fn trace_typed_projection_and_transcript() {
        check_transcript_visibility(true).await;
        check_transcript_visibility(false).await;
    }

    async fn check_transcript_visibility(redacted: bool) {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(ScopeAuthFixture::new(&db).await);
            let f = fixture.as_mut().expect("trb12 fixture");
            let name = format!("trb12-token:{}", Uuid::new_v4().simple());
            let token = f.static_token(&name, "/project");
            f.bind(&f.owner, "static_push_token", &name).await;
            f.start(true, true, "off").await;
            let path = wire_by_path("/project", "trb12-source", &f.fixture.epoch, "sha1");
            let shared = f.fixture.shared.path();
            let url = git_cli::mega2_http_url(f.http_port, &path);
            f.fixture.git(&["init", "--object-format=sha1", "trb12-source"]);
            let leaf = shared.join("trb12-source/checkpoint/ab/cd");
            fs::create_dir_all(leaf.join("events")).expect("trb12 events");
            fs::create_dir_all(leaf.join("transcript")).expect("trb12 transcript");
            let metadata = br#"{"schema_version":2,"checkpoint_id":"abcd","agent_kind":"claude_code","created_at":1700000000}"#;
            let events = b"{}\n";
            let transcript = b"TRB12-UNIFIED-READER-TRANSCRIPT";
            let report = b"{}";
            fs::write(leaf.join("metadata.json"), metadata).expect("metadata");
            fs::write(leaf.join("events/lifecycle.jsonl"), events).expect("events");
            fs::write(leaf.join("transcript/claude_code.jsonl"), transcript).expect("transcript");
            fs::write(leaf.join("redaction_report.json"), report).expect("report");
            let oid = |relative: &str| {
                f.fixture.git_text(&[
                    "-C",
                    "trb12-source",
                    "hash-object",
                    "-w",
                    &format!("checkpoint/ab/cd/{relative}"),
                ])
            };
            let metadata_oid = oid("metadata.json");
            let events_oid = oid("events/lifecycle.jsonl");
            let transcript_oid = oid("transcript/claude_code.jsonl");
            let report_oid = oid("redaction_report.json");
            let mut covered = Sha256::new();
            covered.update(metadata);
            covered.update(events);
            covered.update(transcript);
            covered.update(report);
            let hash_file = format!("sha256:{}", hex::encode(covered.finalize()));
            fs::write(leaf.join("content_hash.txt"), &hash_file).expect("content hash");
            let hash_oid = oid("content_hash.txt");
            let mut manifest = serde_json::json!({
                "schema_version": 1,
                "checkpoint_id": "abcd",
                "content_hash": {
                    "algorithm": "sha256",
                    "path": "content_hash.txt",
                    "coverage": ["metadata", "lifecycle_events", "transcript", "redaction_report"]
                },
                "entries": {
                    "metadata": {"path": "metadata.json", "oid": metadata_oid, "byte_len": metadata.len()},
                    "lifecycle_events": {"path": "events/lifecycle.jsonl", "oid": events_oid, "byte_len": events.len(), "schema_version": 2},
                    "transcript": {"path": "transcript/claude_code.jsonl", "oid": transcript_oid, "byte_len": transcript.len()},
                    "redaction_report": {"path": "redaction_report.json", "oid": report_oid, "byte_len": report.len()},
                    "content_hash": {"path": "content_hash.txt", "oid": hash_oid, "byte_len": hash_file.len()}
                }
            });
            if redacted {
                manifest["entries"]["transcript"]["redaction"] = serde_json::json!("redacted");
            }
            fs::write(leaf.join("manifest.json"), serde_json::to_vec(&manifest).expect("manifest json"))
                .expect("manifest");
            f.fixture.git(&["-C", "trb12-source", "add", "."]);
            f.fixture.git(&[
                "-C",
                "trb12-source",
                "-c",
                "user.name=TRB12",
                "-c",
                "user.email=trb12@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "trb12 projection",
            ]);
            let push = git_cli::git_cli(
                shared,
                &token,
                &[
                    "-C",
                    "trb12-source",
                    "push",
                    "--no-thin",
                    &url,
                    "HEAD:refs/libra/traces",
                ],
            );
            assert!(
                push.status.success(),
                "trb12 push failed: {}\nurl: {}\nstdout:\n{}\nstderr:\n{}",
                String::from_utf8_lossy(&push.stderr),
                url,
                fs::read_to_string(f.fixture.temp.path().join("process.out")).unwrap_or_default(),
                String::from_utf8_lossy(&push.stderr)
            );
            let stream = trace_stream::Entity::find()
                .filter(trace_stream::Column::SourceRepoId.eq("trb12-source"))
                .one(&db)
                .await
                .expect("trb12 stream query")
                .expect("trb12 push created the stream");
            wait_for_trace_indexed(&db, &stream.id).await;
            let bodies: Vec<String> = db
                .query_all_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT body FROM trace_fragment WHERE stream_id = $1 ORDER BY created_at",
                    [stream.id.clone().into()],
                ))
                .await
                .expect("trb12 fragments")
                .into_iter()
                .map(|row| row.try_get("", "body").expect("fragment body"))
                .collect();
            if redacted {
                assert!(
                    bodies.iter().any(|body| body.contains("TRB12-UNIFIED-READER-TRANSCRIPT")),
                    "redacted transcript should reach the search projection"
                );
            } else {
                assert!(bodies.is_empty(), "missing redaction must keep the body out of search");
            }
        })
        .catch_unwind()
        .await;
        if let Some(fixture) = fixture.as_mut() {
            fixture.stop();
        }
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close trb12 projection pool");
    }

    // MTR-15: the service process indexes a real Git push from the durable journal.
    pub async fn run_projection_worker() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(ScopeAuthFixture::new(&db).await);
            let f = fixture.as_mut().expect("projection fixture");
            let key = f.key(SCOPE_WRITER).await;
            let name = format!("trace-ssh-key:{}", key.id);
            let token = f.static_token(&name, "/project");
            f.bind(&f.owner, "mono_account", &format!("ssh-key:{}", key.id))
                .await;
            f.bind(&f.owner, "static_push_token", &name).await;
            f.start(true, true, "off").await;
            let path = wire_by_path("/project", "mtr15-source", &f.fixture.epoch, "sha1");
            let shared = f.fixture.shared.path();
            let ssh_dir = shared.join("ssh");
            fs::create_dir_all(&ssh_dir).expect("projection SSH directory");
            fs::copy(&key.path, ssh_dir.join("client_ed25519")).expect("projection client key");
            git_cli::write_known_hosts_via_keyscan(&ssh_dir.join("known_hosts"), f.fixture.port);
            let ssh = git_cli::git_ssh_command(shared, f.fixture.port);
            let url = format!(
                "ssh://traces@{}:{}{}",
                git_cli::mega2_reachable_host(),
                f.fixture.port,
                path
            );
            f.fixture
                .git(&["init", "--object-format=sha1", "mtr15-source"]);
            let leaf = shared.join("mtr15-source/checkpoint/ab/cd");
            fs::create_dir_all(&leaf).expect("checkpoint leaf");
            fs::write(
                leaf.join("metadata.json"),
                br#"{"schema_version":9,"checkpoint_id":"abcd"}"#,
            )
            .expect("metadata");
            fs::write(
                leaf.join("manifest.json"),
                br#"{"schema_version":9,"checkpoint_id":"abcd"}"#,
            )
            .expect("manifest");
            f.fixture.git(&["-C", "mtr15-source", "add", "."]);
            f.fixture.git(&[
                "-C",
                "mtr15-source",
                "-c",
                "user.name=MTR15",
                "-c",
                "user.email=mtr15@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "checkpoint",
                "-m",
                "Libra-Parent-Commit: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            ]);
            let tip = f
                .fixture
                .git_text(&["-C", "mtr15-source", "rev-parse", "HEAD"]);
            let push = git_cli::git_cli_ssh(
                shared,
                &ssh,
                &[
                    "-C",
                    "mtr15-source",
                    "push",
                    "--no-thin",
                    &url,
                    "HEAD:refs/libra/traces",
                ],
            );
            assert!(
                push.status.success(),
                "projection worker push failed: {}",
                String::from_utf8_lossy(&push.stderr)
            );
            let deadline = Instant::now() + Duration::from_secs(30);
            let (sessions, checkpoints) = loop {
                let state: Option<String> = db
                    .query_one_raw(Statement::from_sql_and_values(
                        DatabaseBackend::Postgres,
                        "SELECT state FROM trace_ref_update WHERE new_tip = $1",
                        [tip.clone().into()],
                    ))
                    .await
                    .expect("journal query")
                    .and_then(|row| row.try_get("", "state").ok());
                let session: Option<String> = db
                    .query_one_raw(Statement::from_string(
                        DatabaseBackend::Postgres,
                        "SELECT session_key FROM trace_session WHERE session_key = 'unsupported:abcd'".to_owned(),
                    ))
                    .await
                    .expect("session query")
                    .and_then(|row| row.try_get("", "session_key").ok());
                if state.as_deref() == Some("indexed") && session.as_deref() == Some("unsupported:abcd")
                {
                    let sessions: i64 = db
                        .query_one_raw(Statement::from_string(
                            DatabaseBackend::Postgres,
                            "SELECT count(*)::bigint AS n FROM trace_session".to_owned(),
                        ))
                        .await
                        .expect("session count")
                        .expect("row")
                        .try_get("", "n")
                        .expect("n");
                    let checkpoints: i64 = db
                        .query_one_raw(Statement::from_string(
                            DatabaseBackend::Postgres,
                            "SELECT count(*)::bigint AS n FROM trace_checkpoint".to_owned(),
                        ))
                        .await
                        .expect("checkpoint count")
                        .expect("row")
                        .try_get("", "n")
                        .expect("n");
                    break (sessions, checkpoints);
                }
                assert!(
                    Instant::now() < deadline,
                    "journal was not indexed from the durable push\nstderr:\n{}",
                    fs::read_to_string(f.fixture.temp.path().join("process.err")).unwrap_or_default()
                );
                tokio::time::sleep(Duration::from_millis(200)).await;
            };
            let accepted: String = db
                .query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT tip_oid FROM trace_stream WHERE tip_oid = $1",
                    [tip.clone().into()],
                ))
                .await
                .expect("accepted tip")
                .expect("accepted tip row")
                .try_get("", "tip_oid")
                .expect("tip");
            assert_eq!(accepted, tip, "publication tip stays independent of indexing");
            f.stop();
            f.start(true, true, "off").await;
            tokio::time::sleep(Duration::from_secs(1)).await;
            let sessions_after: i64 = db
                .query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT count(*)::bigint AS n FROM trace_session".to_owned(),
                ))
                .await
                .expect("session count after restart")
                .expect("row")
                .try_get("", "n")
                .expect("n");
            let checkpoints_after: i64 = db
                .query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT count(*)::bigint AS n FROM trace_checkpoint".to_owned(),
                ))
                .await
                .expect("checkpoint count after restart")
                .expect("row")
                .try_get("", "n")
                .expect("n");
            assert_eq!(sessions_after, sessions);
            assert_eq!(checkpoints_after, checkpoints);
            let _ = token;
        })
        .catch_unwind()
        .await;
        if let Some(fixture) = fixture.as_mut() {
            fixture.stop();
        }
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close projection worker pool");
    }

    struct WebOracle {
        url: String,
        ids: [String; 2],
        cookies: [String; 2],
        live: bool,
    }

    impl WebOracle {
        async fn new() -> Self {
            if let Ok(url) = std::env::var("MTS_UI_URL") {
                assert!(url.starts_with("http://127.0.0.1:"));
                return Self {
                    url,
                    ids: ["A", "B"].map(|k| std::env::var(format!("MTS_ID_{k}")).unwrap()),
                    cookies: ["A", "B"].map(|k| {
                        fs::read_to_string(std::env::var(format!("MTS_COOKIE_{k}")).unwrap())
                            .unwrap()
                            .trim()
                            .to_owned()
                    }),
                    live: true,
                };
            }
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let url = format!("http://{}", listener.local_addr().unwrap());
            let app = axum::Router::new().route("/api/auth/get-session", axum::routing::get(|headers: axum::http::HeaderMap| async move {
                let id = match headers.get("cookie").and_then(|v|v.to_str().ok()) {
                    Some("better-auth.session_token=synthetic-a")=>"accountA",
                    Some("better-auth.session_token=synthetic-b")=>"accountB",
                    _=>return axum::Json(serde_json::Value::Null),
                };
                axum::Json(serde_json::json!({"session":{"id":"s","userId":id},"user":{"id":id,"name":SCOPE_WRITER}}))
            }));
            tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
            Self {
                url,
                ids: ["accountA".into(), "accountB".into()],
                cookies: ["a", "b"].map(|k| format!("better-auth.session_token=synthetic-{k}")),
                live: false,
            }
        }

        fn change(
            &self,
            cli: &CredentialCliFixture,
            action: &str,
            key: &str,
            id: &str,
            cookie: &str,
        ) -> std::process::Output {
            let mut cmd = cli.command(
                &[
                    "traces",
                    "credentials",
                    action,
                    if action == "bind" {
                        "--principal"
                    } else {
                        "--binding"
                    },
                    key,
                ],
                true,
            );
            cmd.env("MEGA_OAUTH__WEBSITE_API_BASE_URL", &self.url);
            if action != "retire" {
                cmd.args(["--namespace", "web_account", "--credential", id]);
            }
            let mut child = cmd
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .spawn()
                .unwrap();
            std::io::Write::write_all(&mut child.stdin.take().unwrap(), cookie.as_bytes()).unwrap();
            let out = child.wait_with_output().unwrap();
            for value in &self.cookies {
                for bytes in [&out.stdout, &out.stderr] {
                    assert!(!String::from_utf8_lossy(bytes).contains(value));
                }
            }
            out
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn traces_snapshot_binding() {
        let web = WebOracle::new().await;
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let cli = CredentialCliFixture::new(&db).await;
        let p = Uuid::new_v4().to_string();
        let [a, b] = &web.ids;
        let [ca, cb] = &web.cookies;
        assert_ne!(a, b);
        for (id, cookie) in [
            (a.as_str(), cb.as_str()),
            ("unknown", ca.as_str()),
            (a.as_str(), &format!("{ca}; {cb}")),
        ] {
            credential_output(&web.change(&cli, "bind", &p, id, cookie), false);
        }
        assert_eq!(credential_counts(&db).await, (0, 0));
        let (old, _, _) = credential_success(&web.change(&cli, "bind", &p, a, ca), "bind");
        credential_output(&web.change(&cli, "bind", &p, a, ca), false);
        credential_output(
            &web.change(&cli, "bind", &Uuid::new_v4().to_string(), a, ca),
            false,
        );
        let (new, owner, _) =
            credential_success(&web.change(&cli, "rotate", &old, b, cb), "rotate");
        assert_eq!(owner, p);
        assert!(credential_row(&db, &old).await.retired_at.is_some());
        let row = credential_row(&db, &new).await;
        assert_eq!(row.namespace, "web_account");
        assert_eq!(&row.credential_id, b);
        assert!(row.retired_at.is_none());
        credential_success(&web.change(&cli, "retire", &new, "", ""), "retire");
        assert!(credential_row(&db, &new).await.retired_at.is_some());
        db.close().await.unwrap();
        drop(guard);
    }

    async fn start_snapshot_replica(f: &ScopeAuthFixture, port: u16, cookie: &str) -> OwnedChild {
        git_cli::record_allocated_port(port);
        let mut command = f.fixture.command(true, "review", "/third-party");
        let dir = f.fixture.temp.path().join("replica");
        fs::create_dir_all(&dir).unwrap();
        command
            .env("MEGA_CACHE_DIR", dir.join("cache"))
            .env("MEGA_GIT_OBJECT_CACHE_PREFIX", "disabled")
            .env("MEGA_CEDAR__ENFORCEMENT", "enforce")
            .env("TMPDIR", &dir);
        git_cli::apply_mega2_public_http_base_env(&mut command, port);
        command
            .args([
                "service",
                "http",
                "--host",
                git_cli::service_listen_host(),
                "-p",
            ])
            .arg(port.to_string());
        let mut child = OwnedChild::spawn(&mut command);
        git_cli::record_service_pid(child.0.as_ref().unwrap().id());
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(8))
            .build()
            .unwrap();
        let path = "/api/v1/traces/targets/resolve?path=%2Fproject";
        let deadline = Instant::now() + LIMIT;
        loop {
            assert!(
                child.0.as_mut().unwrap().try_wait().unwrap().is_none(),
                "replica exited"
            );
            if let Ok(res) = client
                .get(git_cli::mega2_host_http_url(port, path))
                .header("cookie", cookie)
                .send()
                .await
                && res.status().is_success()
            {
                let primary = client
                    .get(git_cli::mega2_host_http_url(f.http_port, path))
                    .header("cookie", cookie)
                    .send()
                    .await
                    .unwrap()
                    .error_for_status()
                    .unwrap();
                assert_eq!(res.bytes().await.unwrap(), primary.bytes().await.unwrap());
                return child;
            }
            assert!(Instant::now() < deadline, "replica did not become ready");
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn traces_snapshot_human() {
        let web = WebOracle::new().await;
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut cli = CredentialCliFixture::new(&db).await;
        let [a, b] = &web.ids;
        let [ca, cb] = &web.cookies;
        let kind = std::env::var("MEGA_TRACES_TEST_FORMAT").unwrap_or_else(|_| "sha1".to_owned());
        let state = std::env::var("MTS_STORAGE").unwrap_or_else(|_| "legacy".to_owned());
        assert!(matches!(state.as_str(), "legacy" | "active"));
        let mut f = ScopeAuthFixture::new_with_web(&db, &kind, Some(&web)).await;
        cli.binary = f.fixture.binary.clone();
        let result = AssertUnwindSafe(async {
            prepare_snapshot_storage(&db,&state).await;
            let (binding, _, _) =
                credential_success(&web.change(&cli, "bind", &f.owner, a, ca), "bind");
            let token = format!("mts10-http-{}", Uuid::new_v4());
            mega2_core::access_token::ActiveModel {
                id: Set(1001),
                username: Set(SCOPE_WRITER.to_owned()),
                token: Set(token.clone()),
                created_at: Set(Utc::now().naive_utc()),
                ..Default::default()
            }
            .insert(&db)
            .await
            .unwrap();
            f.bind(&f.owner, "mono_account", "access-token:1001").await;
            let port = std::env::var("MTS_HUMAN_PORT").map(|s|s.parse::<u16>().unwrap()).unwrap_or(34672);
            f.start_on(false, false, "enforce", web.live.then_some(port))
                .await;
            let url = git_cli::mega2_host_http_url(
                f.http_port,
                "/api/v1/traces/targets/resolve?path=%2Fproject",
            );
            let client = reqwest::Client::builder()
                .timeout(Duration::from_secs(10))
                .build()
                .unwrap();
            let request = |cookie: &str| client.get(&url).header("cookie", cookie);
            assert_eq!(client.get(&url).send().await.unwrap().status(), 401);
            assert_eq!(
                request(ca)
                    .bearer_auth(&token)
                    .send()
                    .await
                    .unwrap()
                    .status(),
                401
            );
            assert_eq!(
                request(&format!("{ca}; {cb}"))
                    .send()
                    .await
                    .unwrap()
                    .status(),
                401
            );
            assert_eq!(request(cb).send().await.unwrap().status(), 404);
            assert_eq!(request(ca).send().await.unwrap().status(), 200);
            assert_eq!(
                client
                    .get(&url)
                    .bearer_auth(&token)
                    .send()
                    .await
                    .unwrap()
                    .status(),
                200
            );
            let (other, _, _) =
                credential_success(&web.change(&cli, "rotate", &binding, b, cb), "rotate");
            assert_eq!(request(ca).send().await.unwrap().status(), 404);
            assert_eq!(
                client
                    .get(git_cli::mega2_host_http_url(
                        f.http_port,
                        "/api/v1/traces/capabilities"
                    ))
                    .header("cookie", cb)
                    .send()
                    .await
                    .unwrap()
                    .status(),
                200
            );
            assert_eq!(request(cb).send().await.unwrap().status(), 404);
            let (renewed, _, _) =
                credential_success(&web.change(&cli, "rotate", &other, a, ca), "rotate");
            assert_eq!(request(ca).send().await.unwrap().status(), 200);
            credential_success(&web.change(&cli, "retire", &renewed, "", ""), "retire");
            assert_eq!(request(ca).send().await.unwrap().status(), 404);
            if web.live && std::env::var("MTS_HUMAN_HANDOFF").as_deref() == Ok("1") {
                let mut current =
                    credential_success(&web.change(&cli, "bind", &f.owner, a, ca), "bind").0;
                let dir = f.fixture.temp.path().to_owned();
                let mut opts = fs::OpenOptions::new();
                opts.create_new(true).write(true);
                #[cfg(unix)]
                {
                    use std::os::unix::fs::OpenOptionsExt;
                    opts.mode(0o600);
                }
                std::io::Write::write_all(
                    &mut opts.open(dir.join("token")).unwrap(),
                    token.as_bytes(),
                )
                .unwrap();
                let pinned=f.fixture.binary.clone();
                let binary=pinned.as_path();
                let base=std::env::var("MTS_BASE_SHA").expect("identify the tested source revision");
                assert!(base.len()==40 && base.bytes().all(|b|b.is_ascii_hexdigit()));
                let replica_port=if port==34672 {34670} else {port.checked_add(10).unwrap()};
                let mut replica=start_snapshot_replica(&f,replica_port,ca).await;
                let metadata=serde_json::json!({
                    "port":port,
                    "replica_port":replica_port,
                    "server_id":TRACE_SERVER_ID,
                    "target_id":scalar(&db,"SELECT id AS value FROM trace_target WHERE project_path='/project'").await,
                    "storage":scalar(&db,"SELECT state AS value FROM trace_storage_state WHERE singleton").await,
                    "hash":f.fixture.object_format,
                    "sha":base,
                    "binary":binary,
                    "binary_sha256":fixture_file_sha256(binary),
                    "project_path":"/project"
                });
                fs::write(dir.join("metadata.json"),serde_json::to_vec(&metadata).unwrap()).unwrap();
                let mut index_lock=None;
                println!(
                    "MTS_HUMAN_READY dir={} db={} port={}",
                    dir.display(),
                    guard.name,
                    f.http_port
                );
                let deadline = Instant::now() + Duration::from_secs(6*3600);
                let mut refresh=Instant::now()+Duration::from_secs(900);
                while !dir.join("stop").exists() {
                    assert!(Instant::now() < deadline, "human handoff timed out");
                    if state=="active" && Instant::now()>=refresh {
                        db.execute_unprepared("UPDATE mega2_volume_reading SET sampled_at=clock_timestamp() WHERE probe_id IN ('mts-data','mts-wal')").await.unwrap();
                        refresh=Instant::now()+Duration::from_secs(900);
                    }
                    for action in ["revoke", "restore", "pause", "resume", "index-pause", "index-resume"] {
                        if !dir.join(action).exists() {
                            continue;
                        }
                        match action {
                            "revoke" => {
                                credential_success(
                                    &web.change(&cli, "retire", &current, "", ""),
                                    "retire",
                                );
                            }
                            "restore" => {
                                current = credential_success(
                                    &web.change(&cli, "bind", &f.owner, a, ca),
                                    "bind",
                                )
                                .0;
                            }
                            "index-pause" => {
                                assert!(index_lock.is_none());
                                let tx=db.begin().await.unwrap();
                                tx.execute_unprepared("LOCK TABLE trace_snapshot IN SHARE MODE").await.unwrap();
                                index_lock=Some(tx);
                            }
                            "index-resume"=>index_lock.take().expect("index lock held").rollback().await.unwrap(),
                            "pause" => {replica.stop();f.stop();}
                            "resume" => {
                                assert_eq!(metadata["binary_sha256"],fixture_file_sha256(binary),"service binary changed during handoff");
                                f.start_on(false, false, "enforce", Some(port)).await;
                                replica=start_snapshot_replica(&f,replica_port,ca).await;
                            }
                            _ => unreachable!(),
                        }
                        fs::remove_file(dir.join(action)).unwrap();
                        fs::write(dir.join(format!("{action}.done")), b"").unwrap();
                    }
                    tokio::time::sleep(Duration::from_millis(250)).await;
                }
            }
        })
        .catch_unwind()
        .await;
        f.stop();
        drop(f);
        db.close().await.unwrap();
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
    }

    // Opt-in cross-repository service. Create a new temporary DB for each
    // storage/hash cell. Signal teardown by creating "stop" next to token.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn traces_snapshot_stack() {
        let kind = std::env::var("LTS_HASH_KIND").unwrap_or_else(|_| "sha1".to_owned());
        let state = std::env::var("MTS_STORAGE").unwrap_or_else(|_| "legacy".to_owned());
        assert!(matches!(state.as_str(), "legacy" | "active"));
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut f = ScopeAuthFixture::new_with_kind(&db, &kind).await;
        let result = AssertUnwindSafe(async {
            let name = format!("mts-stack-{}", Uuid::new_v4().simple());
            let token = f.static_token(&name, "/project");
            f.bind(&f.owner, "static_push_token", &name).await;
            prepare_snapshot_storage(&db,&state).await;
            f.start(true, true, "off").await;
            let client = reqwest::Client::builder().timeout(Duration::from_secs(10)).build().unwrap();
            let endpoint = git_cli::mega2_host_http_url(f.http_port, "/api/v1/traces/capabilities");
            let response = client.get(&endpoint).bearer_auth(&token).send().await.unwrap().error_for_status().unwrap();
            let caps: serde_json::Value = serde_json::from_str(&response.text().await.unwrap()).unwrap();
            assert_eq!(caps["server_id"], TRACE_SERVER_ID);
            assert_eq!(caps["protocol"], "libra-traces/v1");
            assert_eq!(client.get(endpoint).send().await.unwrap().status(),reqwest::StatusCode::UNAUTHORIZED);
            if std::env::var("MTS_HANDOFF").as_deref() != Ok("1") {
                return;
            }
            let dir = f.fixture.temp.path();
            let mut options = fs::OpenOptions::new();
            options.create_new(true).write(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                options.mode(0o600);
            }
            let file = dir.join("token");
            std::io::Write::write_all(&mut options.open(&file).unwrap(), token.as_bytes()).unwrap();
            let url = git_cli::mega2_host_http_url(f.http_port, "/project.git");
            println!("MTS_READY LTS_MEGA2_URL={url} LTS_MEGA2_TOKEN_FILE={} LTS_HASH_KIND={kind} MTS_STORAGE={state} db={}",file.display(),guard.name);
            let deadline = Instant::now() + Duration::from_secs(3 * 3600);
            while !dir.join("stop").exists() {
                assert!(Instant::now() < deadline, "handoff timed out");
                tokio::time::sleep(Duration::from_millis(250)).await;
            }
        }).catch_unwind().await;
        f.stop();
        drop(f);
        db.close().await.expect("close handoff pool");
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn traces_snapshot_rebuild() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut f = ScopeAuthFixture::new(&db).await;
        let result = AssertUnwindSafe(async {
            let name = format!("mts05-{}", Uuid::new_v4().simple());
            let token = f.static_token(&name, "/project");
            f.bind(&f.owner, "static_push_token", &name).await;
            f.start(true, true, "off").await;
            let repo = "mts05";
            let path = wire_by_path("/project", repo, &f.fixture.epoch, "sha1");
            let url = git_cli::mega2_http_url(f.http_port, &path);
            f.fixture.git(&["init", "--object-format=sha1", repo]);
            let publish = |key: &str| {
                write_snapshot_checkpoint(&f, repo, key, key.as_bytes(), Some("fixture__S1"));
                let code = key.repeat(10);
                let tip = rebuild_commit(
                    &f,
                    repo,
                    &format!("capture\n\nLibra-Checkpoint-ID: {key}\nLibra-Parent-Commit: {code}"),
                );
                let push = git_cli::git_cli(
                    f.fixture.shared.path(),
                    &token,
                    &[
                        "-C",
                        repo,
                        "-c",
                        "pack.window=0",
                        "push",
                        "--no-thin",
                        &url,
                        "HEAD:refs/libra/traces",
                    ],
                );
                assert!(
                    push.status.success(),
                    "snapshot push failed at {key}: {}",
                    String::from_utf8_lossy(&push.stderr).replace(&token, "[redacted]")
                );
                tip
            };
            publish("aa01");
            let stream = trace_stream::Entity::find()
                .filter(trace_stream::Column::SourceRepoId.eq(repo))
                .one(&db)
                .await
                .unwrap()
                .unwrap();
            let id = stream.id;
            wait_rebuild_indexed(&db, &f, &id, 1).await;
            // Request a replay and publish another tip without waiting for
            // cutover. The second update must appear in the serving generation.
            db.execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "UPDATE trace_snapshot_head SET replay_generation=generation+1
                 WHERE stream_id=$1",
                [id.clone().into()],
            ))
            .await
            .unwrap();
            let tip = publish("aa02");
            wait_rebuild_indexed(&db, &f, &id, 2).await;
            let deadline = Instant::now() + Duration::from_secs(45);
            loop {
                let valid = scalar(
                    &db,
                    &format!(
                        "SELECT count(*)::text AS value FROM trace_snapshot_head h
                     JOIN trace_snapshot a USING(stream_id,generation)
                     JOIN trace_checkpoint c ON c.id=a.checkpoint_id AND c.stream_id=h.stream_id
                     JOIN trace_stream s ON s.id=h.stream_id
                     WHERE h.stream_id='{id}' AND h.generation=2 AND h.indexed_seq=2
                       AND h.replay_generation IS NULL AND s.tip_oid='{tip}'
                       AND a.code_oid=repeat(c.checkpoint_key,10) AND a.status='complete'
                       AND a.first_seq=right(c.checkpoint_key,1)::bigint
                       AND a.content_digest IS NOT NULL"
                    ),
                )
                .await;
                if valid == "2" {
                    break;
                }
                assert!(
                    Instant::now() < deadline,
                    "rebuild did not publish both code links"
                );
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
            assert_eq!(
                scalar(
                    &db,
                    &format!(
                        "SELECT count(*)::text AS value FROM trace_snapshot
                 WHERE stream_id='{id}' AND generation=1 AND first_seq=1"
                    )
                )
                .await,
                "1"
            );
        })
        .catch_unwind()
        .await;
        f.stop();
        drop(f);
        db.close().await.unwrap();
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn traces_snapshot_descriptor() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut f = ScopeAuthFixture::new(&db).await;
        let result = AssertUnwindSafe(async {
            let name = format!("mts03-{}", Uuid::new_v4().simple());
            let token = f.static_token(&name, "/project");
            f.bind(&f.owner, "static_push_token", &name).await;
            f.start(true, true, "off").await;
            let repo = "mts03";
            let path = wire_by_path("/project", repo, &f.fixture.epoch, "sha1");
            let url = git_cli::mega2_http_url(f.http_port, &path);
            f.fixture.git(&["init", "--object-format=sha1", repo]);
            for (key, text) in [("cc01", ""), ("cc02", "valid"), ("cc03", "broken")] {
                write_capture_fixture(&f, repo, key, text.as_bytes(), Some("fixture__S1"),key=="cc02");
                if key == "cc03" {
                    fs::write(
                        f.fixture
                            .shared
                            .path()
                            .join(repo)
                            .join("checkpoint/cc/03/transcript/claude_code.jsonl"),
                        b"wrong",
                    )
                    .unwrap();
                }
                let code = key.repeat(10);
                rebuild_commit(
                    &f,
                    repo,
                    &format!("capture\n\nLibra-Checkpoint-ID: {key}\nLibra-Parent-Commit: {code}"),
                );
            }
            let push = git_cli::git_cli(
                f.fixture.shared.path(),
                &token,
                &[
                    "-C",
                    repo,
                    "-c",
                    "pack.window=0",
                    "push",
                    "--no-thin",
                    &url,
                    "HEAD:refs/libra/traces",
                ],
            );
            assert!(push.status.success());
            let stream = trace_stream::Entity::find()
                .filter(trace_stream::Column::SourceRepoId.eq(repo))
                .one(&db)
                .await
                .unwrap()
                .unwrap();
            wait_for_trace_indexed(&db, &stream.id).await;
            assert_eq!(scalar(&db,"SELECT count(*)::text AS value FROM trace_snapshot WHERE capture_partial AND status='complete' AND byte_len=5").await,"1");
            assert_eq!(
                scalar(&db, "SELECT count(*)::text AS value FROM trace_checkpoint").await,
                "3"
            );
            assert_eq!(
                scalar(
                    &db,
                    "SELECT count(*)::text AS value FROM trace_fragment WHERE body='valid'"
                )
                .await,
                "1"
            );
            assert_eq!(
                scalar(&db, "SELECT count(*)::text AS value FROM trace_fragment").await,
                "1"
            );
            assert_eq!(scalar(&db,"SELECT string_agg(status,',' ORDER BY checkpoint_key) AS value FROM trace_snapshot a JOIN trace_checkpoint c ON a.checkpoint_id=c.id").await,"complete,complete,invalid");
            assert_eq!(scalar(&db,"SELECT count(*)::text AS value FROM trace_snapshot a JOIN trace_checkpoint c ON a.checkpoint_id=c.id WHERE code_oid=repeat(checkpoint_key,10)").await,"2");
            assert_eq!(scalar(&db,"SELECT content_digest AS value FROM trace_snapshot WHERE byte_len=0").await,hex::encode(Sha256::digest(b"")));
        })
        .catch_unwind()
        .await;
        f.stop();
        drop(f);
        db.close().await.unwrap();
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn traces_snapshot_project() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut f = ScopeAuthFixture::new(&db).await;
        let result=AssertUnwindSafe(async{
            let name=format!("mts04-{}",Uuid::new_v4().simple());
            let token=f.static_token(&name,"/project");
            f.bind(&f.owner,"static_push_token",&name).await;
            f.start(true,true,"off").await;
            for repo in ["mts04a","mts04b"] {
                let path=wire_by_path("/project",repo,&f.fixture.epoch,"sha1");
                let url=git_cli::mega2_http_url(f.http_port,&path);
                f.fixture.git(&["init","--object-format=sha1",repo]);
                for key in ["aa01","aa02"]{
                    write_snapshot_checkpoint(&f,repo,key,b"same",Some("shared"));
                    rebuild_commit(&f,repo,&format!("capture\n\nLibra-Checkpoint-ID: {key}"));
                    let push=git_cli::git_cli(f.fixture.shared.path(),&token,&["-C",repo,"-c","pack.window=0","push","--no-thin",&url,"HEAD:refs/libra/traces"]);
                    assert!(push.status.success());
                    let stream=trace_stream::Entity::find().filter(trace_stream::Column::SourceRepoId.eq(repo)).one(&db).await.unwrap().unwrap();
                    wait_for_trace_indexed(&db,&stream.id).await;
                }
            }
            for _ in 0..2{
                assert_eq!(scalar(&db,"SELECT count(DISTINCT session_id)::text AS value FROM trace_snapshot WHERE status='complete'").await,"2");
                assert_eq!(scalar(&db,"SELECT count(*)::text AS value FROM trace_snapshot a JOIN trace_checkpoint c ON c.id=a.checkpoint_id WHERE (first_seq=1 AND checkpoint_key='aa01') OR (first_seq=2 AND checkpoint_key='aa02')").await,"4");
                assert_eq!(scalar(&db,"SELECT count(*)::text AS value FROM trace_fragment").await,"2");
                assert_eq!(scalar(&db,"SELECT count(*)::text AS value FROM trace_fragment_membership").await,"4");
                assert_eq!(scalar(&db,"SELECT count(*)::text AS value FROM trace_snapshot_part").await,"4");
                db.execute_unprepared("UPDATE trace_ref_update SET state='pending' WHERE ref_sequence=2").await.unwrap();
                for stream in trace_stream::Entity::find().all(&db).await.unwrap(){
                    if stream.source_repo_id.starts_with("mts04"){wait_for_trace_indexed(&db,&stream.id).await;}
                }
            }
        }).catch_unwind().await;
        f.stop();
        drop(f);
        db.close().await.unwrap();
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
    }

    async fn prepare_snapshot_storage(db: &sea_orm::DatabaseConnection, state: &str) {
        if state == "active" {
            // Fresh test DB only. No historical objects to backfill.
            assert_eq!(
                scalar(db, "SELECT count(*)::text AS value FROM trace_object").await,
                "0"
            );
            db.execute_unprepared(
                    "INSERT INTO trace_typed_admission (
                        singleton, reserved_bytes, reserved_byte_limit, archive_gate,
                        data_probe_id, wal_probe_id, probe_fresh_seconds, instance_limit,
                        wal_coefficient, external_wal_bytes, data_coefficient, external_data_bytes,
                        data_free_bytes, wal_free_bytes, data_fixed_bytes, data_per_object_bytes,
                        wal_fixed_bytes, wal_per_object_bytes
                     ) VALUES (true, 0, 1073741824, 'closed', 'mts-data', 'mts-wal',
                         3600, 64, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0);
                     INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
                     VALUES ('mts-data', 10000000000000, 1, clock_timestamp(), 'mts-data'),
                            ('mts-wal', 10000000000000, 1, clock_timestamp(), 'mts-wal');
                     UPDATE trace_storage_state SET state='active' WHERE singleton;"
                ).await.expect("isolated active setup");
        }
        assert_eq!(
            scalar(
                db,
                "SELECT state AS value FROM trace_storage_state WHERE singleton"
            )
            .await,
            state
        );
    }

    // MTS-01: Use a fresh repo for fetch, never derive expected membership from SQL.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn traces_snapshot_oracle() {
        snapshot_chain("sha1", "legacy", false).await;
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn traces_snapshot_search() {
        snapshot_chain("sha1", "legacy", true).await;
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn traces_snapshot_storage() {
        for state in ["legacy", "active"] {
            for kind in ["sha1", "sha256"] {
                snapshot_chain(kind, state, true).await;
            }
        }
    }

    async fn snapshot_chain(kind: &str, state: &str, check_read: bool) {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut f = ScopeAuthFixture::new_with_native_kind(&db, kind, None, Some(kind)).await;
        prepare_snapshot_storage(&db, state).await;
        let result = AssertUnwindSafe(async {
            let name = format!("mts01-{}", Uuid::new_v4().simple());
            let token = f.static_token(&name, "/project");
            f.bind(&f.owner, "static_push_token", &name).await;
            f.start(true, true, "off").await;
            let repo = "mts01";
            let path = wire_by_path("/project", repo, &f.fixture.epoch, kind);
            let url = git_cli::mega2_http_url(f.http_port, &path);
            f.fixture.git(&["init", &format!("--object-format={kind}"), repo]);
            let s1 = Uuid::new_v4().to_string();
            let s2 = Uuid::new_v4().to_string();
            let long: String = (0..5000)
                .map(|i| format!("{{\"turn\":{i},\"text\":\"正文\"}}\n"))
                .collect();
            let expected = [
                ("aa01", &s1, "first\n"),
                ("aa02", &s2, "second\n"),
                ("aa03", &s1, long.as_str()),
            ];
            for (key, session, body) in expected {
                write_snapshot_checkpoint(&f, repo, key, body.as_bytes(), Some(session));
                rebuild_commit(
                    &f,
                    repo,
                    &format!("capture\n\nLibra-Session: {session}\nLibra-Checkpoint-ID: {key}"),
                );
            }
            let shared = f.fixture.shared.path();
            let push = git_cli::git_cli(
                shared,
                &token,
                &[
                    "-C",
                    repo,
                    "-c",
                    "pack.window=0",
                    "push",
                    "--no-thin",
                    &url,
                    "HEAD:refs/libra/traces",
                ],
            );
            assert!(push.status.success(), "oracle push failed ({})", push.status);
            let stream = trace_stream::Entity::find()
                .filter(trace_stream::Column::SourceRepoId.eq(repo))
                .one(&db)
                .await
                .unwrap()
                .unwrap();
            if check_read {
                let count_sql = format!("SELECT count(*)::text AS value FROM trace_object WHERE visible AND stream_id='{}'",stream.id);
                let before = scalar(&db,&count_sql).await;
                let retry = git_cli::git_cli(shared,&token,&["-C",repo,"push",&url,"HEAD:refs/libra/traces"]);
                assert!(retry.status.success());
                assert_eq!(before,scalar(&db,&count_sql).await);
            }
            let read_url = git_cli::mega2_http_url(
                f.http_port,
                &format!("/.traces/by-scope/{}.git", stream.id),
            );
            f.fixture
                .git(&["init", &format!("--object-format={kind}"), "recovered"]);
            let fetch = git_cli::git_cli(
                shared,
                &token,
                &["-C", "recovered", "fetch", &read_url, "refs/libra/traces"],
            );
            assert!(fetch.status.success(), "oracle fetch failed");
            assert_eq!(
                f.fixture
                    .git_text(&["-C", "recovered", "rev-parse", "FETCH_HEAD"]),
                f.fixture.git_text(&["-C", repo, "rev-parse", "HEAD"])
            );
            let mut membership = BTreeMap::<String, Vec<&str>>::new();
            for (key, session, body) in expected {
                let file = |name: &str| {
                    f.fixture.git(&[
                        "-C",
                        "recovered",
                        "show",
                        &format!("FETCH_HEAD:checkpoint/aa/{}/{name}", &key[2..]),
                    ])
                };
                let meta: serde_json::Value =
                    serde_json::from_slice(&file("metadata.json")).unwrap();
                assert_eq!(meta["session_id"].as_str(), Some(session.as_str()));
                membership.entry(session.clone()).or_default().push(key);
                assert_eq!(file("transcript/claude_code.jsonl"), body.as_bytes());
            }
            assert_eq!(membership[&s1], ["aa01", "aa03"]);
            assert_eq!(membership[&s2], ["aa02"]);
            wait_for_trace_indexed(&db, &stream.id).await;
            let count = scalar(
                &db,
                &format!(
                    "SELECT count(*)::text AS value FROM trace_fragment WHERE stream_id='{}'",
                    stream.id
                ),
            )
            .await;
            assert!(count.parse::<usize>().unwrap() > 5);
            let client = reqwest::Client::builder()
                .timeout(Duration::from_secs(10))
                .build()
                .unwrap();
            let get = |path: String| async {
                let response = client
                    .get(path)
                    .bearer_auth(&token)
                    .send()
                    .await
                    .unwrap()
                    .error_for_status()
                    .unwrap();
                serde_json::from_str::<serde_json::Value>(&response.text().await.unwrap()).unwrap()
            };
            let root = format!("http://127.0.0.1:{}/api/v1/traces", f.http_port);
            let sessions = get(format!("{root}/streams/{}/sessions", stream.id)).await;
            let caps = get(format!("{root}/capabilities")).await;
            let rows = sessions["items"].as_array().unwrap();
            if check_read {
                assert_eq!(caps["snapshot_read_version"],2);
                let deadline = Instant::now()+Duration::from_secs(60);
                while get(format!("{root}/capabilities")).await["search_ready"] != true {
                    assert!(Instant::now()<deadline,"trigram index unavailable");
                    tokio::time::sleep(Duration::from_millis(250)).await;
                }
                let base=format!("{root}/streams/{}",stream.id);
                let first=get(format!("{base}/search?q=turn&limit=1")).await;
                let cursor=first["next_cursor"].as_str().expect("more than one matching fragment");
                let mut following=url::Url::parse(&format!("{base}/search?q=turn&limit=1")).unwrap();
                following.query_pairs_mut().append_pair("cursor",cursor);
                let second=get(following.to_string()).await;
                assert_eq!(first["snapshot"],second["snapshot"]);
                assert_eq!(second["items"].as_array().unwrap().len(),1);
                assert_ne!(first["items"][0]["fragment_id"],second["items"][0]["fragment_id"]);
                let invalid=client.get(format!("{base}/search?q=turn&cursor=invalid")).bearer_auth(&token).send().await.unwrap();
                assert!(invalid.status().is_client_error());
                for (word,key,session,body) in [("first","aa01",&s1,"first\n"),("second","aa02",&s2,"second\n"),("4999","aa03",&s1,long.as_str())] {
                    let hits=get(format!("{base}/search?q={word}")).await;
                    let hit=&hits["items"][0];
                    let start=hit["byte_start"].as_u64().unwrap() as usize;
                    let end=hit["byte_end"].as_u64().unwrap() as usize;
                    assert!(body[start..end].contains(word));
                    assert_eq!(hit["content_digest"],hex::encode(Sha256::digest(&body.as_bytes()[start..end])));
                    let owner=rows.iter().find(|row|row["session_key"]==*session).expect("expected session");
                    assert_eq!(hit["session_id"],owner["session_id"]);
                    let sid=hit["session_id"].as_str().unwrap();
                    let cid=hit["checkpoint_id"].as_str().unwrap();
                    let path=format!("{base}/sessions/{sid}/checkpoints/{cid}");
                    let detail=get(path.clone()).await;
                    assert_eq!(detail["checkpoint_key"],key);
                    assert_eq!(detail["byte_end"],body.len());
                    let digest=hex::encode(Sha256::digest(body.as_bytes()));
                    let mut received=String::new();
                    let mut next:Option<String>=None;
                    loop {
                        let mut url=url::Url::parse(&format!("{path}/transcript?max_bytes=16383")).unwrap();
                        if let Some(cursor)=next.take() {url.query_pairs_mut().append_pair("cursor",&cursor);}
                        let page=get(url.to_string()).await;
                        assert_eq!(page["byte_start"],received.len());
                        assert_eq!(page["content_digest"],digest);
                        assert_eq!(page["resource_id"],hit["resource_id"]);
                        let text=page["text"].as_str().unwrap();
                        assert!(!text.is_empty() && text.len()<=16383);
                        received.push_str(text);
                        assert_eq!(page["byte_end"],received.len());
                        assert!(received.len()<=body.len());
                        next=page["next_cursor"].as_str().map(str::to_owned);
                        assert_eq!(page["truncated"],next.is_some());
                        if next.is_none(){break;}
                    }
                    assert_eq!(received.len(),body.len());
                    assert!(received==body,"transcript did not match the fetched Git tree");
                }
            }
            if caps["snapshot_read_version"] == 2 {
                assert_eq!(rows.len(), membership.len());
                for row in rows {
                    let key = row["session_key"].as_str().unwrap();
                    assert_eq!(
                        row["checkpoint_count"].as_u64().unwrap() as usize,
                        membership[key].len()
                    );
                }
            } else {
                // Baseline groups by checkpoint key, not Libra session_id.
                let keys: BTreeSet<_> = rows
                    .iter()
                    .map(|row| row["session_key"].as_str().unwrap())
                    .collect();
                assert_eq!(keys, BTreeSet::from(["aa01", "aa02", "aa03"]));
            }
        })
        .catch_unwind()
        .await;
        f.stop();
        drop(f);
        db.close().await.expect("close snapshot fixture");
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
    }

    fn write_rebuild_checkpoint(
        fixture: &ScopeAuthFixture,
        source_repo: &str,
        checkpoint_id: &str,
        transcript: &[u8],
    ) -> String {
        write_snapshot_checkpoint(fixture, source_repo, checkpoint_id, transcript, None)
    }

    fn write_snapshot_checkpoint(
        fixture: &ScopeAuthFixture,
        source_repo: &str,
        checkpoint_id: &str,
        transcript: &[u8],
        session: Option<&str>,
    ) -> String {
        write_capture_fixture(
            fixture,
            source_repo,
            checkpoint_id,
            transcript,
            session,
            false,
        )
    }

    fn write_capture_fixture(
        fixture: &ScopeAuthFixture,
        source_repo: &str,
        checkpoint_id: &str,
        transcript: &[u8],
        session: Option<&str>,
        partial: bool,
    ) -> String {
        let checkpoint_path = format!("checkpoint/{}/{}", &checkpoint_id[..2], &checkpoint_id[2..]);
        let leaf = fixture
            .fixture
            .shared
            .path()
            .join(source_repo)
            .join(&checkpoint_path);
        fs::create_dir_all(leaf.join("events")).expect("rebuild events directory");
        fs::create_dir_all(leaf.join("transcript")).expect("rebuild transcript directory");
        let mut metadata = serde_json::json!({
            "schema_version": 2,
            "checkpoint_id": checkpoint_id,
            "agent_kind": "claude_code",
            "created_at": 1700000000
        });
        if let Some(session) = session {
            metadata["session_id"] = session.into();
        }
        if partial {
            metadata["transcript_snapshot"] =
                serde_json::json!({"completeness":"partial","partial_reason":"source_unavailable"});
        }
        let metadata = serde_json::to_vec(&metadata).expect("rebuild checkpoint metadata");
        let events = b"{}\n";
        let report = b"{}";
        fs::write(leaf.join("metadata.json"), &metadata).expect("rebuild metadata");
        fs::write(leaf.join("events/lifecycle.jsonl"), events).expect("rebuild events");
        fs::write(leaf.join("transcript/claude_code.jsonl"), transcript)
            .expect("rebuild transcript");
        fs::write(leaf.join("redaction_report.json"), report).expect("rebuild report");

        let mut covered = Sha256::new();
        covered.update(&metadata);
        covered.update(events);
        covered.update(transcript);
        covered.update(report);
        let content_hash = format!("sha256:{}", hex::encode(covered.finalize()));
        fs::write(leaf.join("content_hash.txt"), &content_hash).expect("rebuild content hash");

        // All callers stage these files with git add. Hash in-process so the
        // 210-checkpoint fixtures do not start over 1,000 Git containers.
        let config = fs::read_to_string(
            fixture
                .fixture
                .shared
                .path()
                .join(source_repo)
                .join(".git/config"),
        )
        .unwrap();
        let sha256 = config
            .lines()
            .filter_map(|line| line.split_once('='))
            .any(|(key, value)| {
                key.trim().eq_ignore_ascii_case("objectformat") && value.trim() == "sha256"
            });
        let oid = |relative: &str| {
            let bytes = fs::read(leaf.join(relative)).unwrap();
            let mut raw = format!("blob {}\0", bytes.len()).into_bytes();
            raw.extend_from_slice(&bytes);
            if sha256 {
                hex::encode(Sha256::digest(&raw))
            } else {
                hex::encode(sha1::Sha1::digest(&raw))
            }
        };
        let metadata_oid = oid("metadata.json");
        let events_oid = oid("events/lifecycle.jsonl");
        let transcript_oid = oid("transcript/claude_code.jsonl");
        let report_oid = oid("redaction_report.json");
        let content_hash_oid = oid("content_hash.txt");
        let manifest = serde_json::json!({
            "schema_version": 1,
            "checkpoint_id": checkpoint_id,
            "content_hash": {
                "algorithm": "sha256",
                "path": "content_hash.txt",
                "coverage": ["metadata", "lifecycle_events", "transcript", "redaction_report"]
            },
            "entries": {
                "metadata": {
                    "path": "metadata.json",
                    "oid": metadata_oid,
                    "byte_len": metadata.len()
                },
                "lifecycle_events": {
                    "path": "events/lifecycle.jsonl",
                    "oid": events_oid,
                    "byte_len": events.len(),
                    "schema_version": 2
                },
                "transcript": {
                    "path": "transcript/claude_code.jsonl",
                    "oid": transcript_oid,
                    "redaction": "redacted",
                    "byte_len": transcript.len()
                },
                "redaction_report": {
                    "path": "redaction_report.json",
                    "oid": report_oid,
                    "byte_len": report.len()
                },
                "content_hash": {
                    "path": "content_hash.txt",
                    "oid": content_hash_oid,
                    "byte_len": content_hash.len()
                }
            }
        });

        fs::write(
            leaf.join("manifest.json"),
            serde_json::to_vec(&manifest).expect("rebuild manifest JSON"),
        )
        .expect("rebuild manifest");
        transcript_oid
    }

    pub(super) enum NavigationCase {
        Transcript,
        Checkpoints,
        Sessions,
    }

    pub(super) struct NavigationClient {
        client: reqwest::Client,
        port: u16,
        token: String,
        pub(super) stream: String,
    }

    impl NavigationClient {
        pub(super) async fn get(&self, path: &str) -> (u16, String) {
            let response = self
                .client
                .get(format!("http://127.0.0.1:{}{path}", self.port))
                .bearer_auth(&self.token)
                .send()
                .await
                .expect("navigation request");
            (
                response.status().as_u16(),
                response.text().await.expect("navigation response"),
            )
        }

        pub(super) async fn items(&self, path: &str) -> Vec<serde_json::Value> {
            let (status, body) = self.get(path).await;
            assert_eq!(status, 200, "{body}");
            let page: serde_json::Value = serde_json::from_str(&body).expect("navigation page");
            page["items"].as_array().expect("navigation items").clone()
        }
    }

    pub(super) const NAV_BODY: &str = "第一行中文\n第二行 english\n第三行 tail";
    pub(super) const NAV_SESSION: &str = "00000000-0000-4000-8000-000000000000";
    pub(super) const NAV_CODE: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

    // Publish through the same Git and journal path as a real capture. The first
    // checkpoint has a proven code link, the rest share a batch with no trailer.
    pub(super) async fn with_navigation_snapshot<F: std::future::Future<Output = ()>>(
        case: NavigationCase,
        check: impl FnOnce(NavigationClient) -> F,
    ) {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut f = ScopeAuthFixture::new(&db).await;
        let result = AssertUnwindSafe(async {
            let repo = "snapshot-nav";
            let name = format!("nav-{}", Uuid::new_v4().simple());
            let token = f.static_token(&name, "/project");
            f.bind(&f.owner, "static_push_token", &name).await;
            f.fixture.git(&["init", "--object-format=sha1", repo]);
            write_snapshot_checkpoint(&f, repo, "aa0000", NAV_BODY.as_bytes(), Some(NAV_SESSION));
            let message = format!(
                "capture\n\nLibra-Session: {NAV_SESSION}\n\
                 Libra-Parent-Commit: {NAV_CODE}\nLibra-Checkpoint-ID: aa0000"
            );
            rebuild_commit(&f, repo, &message);
            if !matches!(case, NavigationCase::Transcript) {
                for index in 1..210 {
                    let session = match case {
                        NavigationCase::Sessions => format!("00000000-0000-4000-8000-{index:012}"),
                        _ => NAV_SESSION.to_owned(),
                    };
                    write_snapshot_checkpoint(
                        &f,
                        repo,
                        &format!("aa{index:04}"),
                        NAV_BODY.as_bytes(),
                        Some(&session),
                    );
                }
                if matches!(case, NavigationCase::Checkpoints) {
                    write_snapshot_checkpoint(
                        &f,
                        repo,
                        "aa0000b",
                        b"other session\n",
                        Some("ffffffff-ffff-4fff-8fff-ffffffffffff"),
                    );
                }
                rebuild_commit(&f, repo, "navigation batch");
            }
            f.start(true, true, "off").await;
            let path = wire_by_path("/project", repo, &f.fixture.epoch, "sha1");
            let url = git_cli::mega2_http_url(f.http_port, &path);
            let push = git_cli::git_cli(
                f.fixture.shared.path(),
                &token,
                &[
                    "-C",
                    repo,
                    "-c",
                    "pack.window=0",
                    "push",
                    "--no-thin",
                    &url,
                    "HEAD:refs/libra/traces",
                ],
            );
            assert!(push.status.success(), "navigation push failed");
            let stream = trace_stream::Entity::find()
                .filter(trace_stream::Column::SourceRepoId.eq(repo))
                .one(&db)
                .await
                .expect("navigation stream query")
                .expect("published stream");
            // A single batch contains up to 211 checkpoints. Cover both bounded
            // background phases, but fail on a retry even if it later succeeds.
            let started = Instant::now();
            loop {
                let journal = trace_ref_update::Entity::find()
                    .filter(trace_ref_update::Column::StreamId.eq(&stream.id))
                    .one(&db)
                    .await
                    .unwrap()
                    .expect("published journal");
                assert!(journal.attempt_count <= 1, "projection retried the batch");
                if journal.state == "indexed" {
                    break;
                }
                assert!(
                    started.elapsed() < Duration::from_secs(245),
                    "batch index deadline"
                );
                tokio::time::sleep(Duration::from_millis(200)).await;
            }
            check(NavigationClient {
                client: reqwest::Client::builder()
                    .timeout(Duration::from_secs(10))
                    .build()
                    .unwrap(),
                port: f.http_port,
                token,
                stream: stream.id,
            })
            .await;
        })
        .catch_unwind()
        .await;
        f.stop();
        drop(f);
        db.close().await.expect("close navigation database");
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
    }

    fn rebuild_commit(fixture: &ScopeAuthFixture, source_repo: &str, message: &str) -> String {
        fixture.fixture.git(&["-C", source_repo, "add", "."]);
        fixture.fixture.git(&[
            "-C",
            source_repo,
            "-c",
            "user.name=MTR21",
            "-c",
            "user.email=mtr21@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message,
        ]);
        fixture
            .fixture
            .git_text(&["-C", source_repo, "rev-parse", "HEAD"])
    }

    fn rebuild_push(fixture: &ScopeAuthFixture, ssh: &str, source_repo: &str, url: &str) {
        let push = git_cli::git_cli_ssh(
            fixture.fixture.shared.path(),
            ssh,
            &[
                "-C",
                source_repo,
                "push",
                "--no-thin",
                url,
                "HEAD:refs/libra/traces",
            ],
        );
        assert!(
            push.status.success(),
            "MTR21 real Git push failed: {}",
            String::from_utf8_lossy(&push.stderr)
        );
    }

    async fn wait_rebuild_indexed(
        db: &sea_orm::DatabaseConnection,
        fixture: &ScopeAuthFixture,
        stream_id: &str,
        expected: i64,
    ) {
        let deadline = Instant::now() + Duration::from_secs(45);
        loop {
            let rows = db
                .query_all_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT ref_sequence, state
                     FROM trace_ref_update
                     WHERE stream_id = $1
                     ORDER BY ref_sequence",
                    [stream_id.to_owned().into()],
                ))
                .await
                .expect("rebuild journal states")
                .into_iter()
                .map(|row| {
                    (
                        row.try_get::<i64>("", "ref_sequence")
                            .expect("journal sequence"),
                        row.try_get::<String>("", "state").expect("journal state"),
                    )
                })
                .collect::<Vec<_>>();
            if rows.iter().filter(|(_, state)| state == "indexed").count() >= expected as usize {
                return;
            }
            if Instant::now() >= deadline {
                let logs = fs::read_to_string(fixture.fixture.temp.path().join("process.err"))
                    .unwrap_or_default();
                let tail = logs
                    .lines()
                    .rev()
                    .take(40)
                    .collect::<Vec<_>>()
                    .into_iter()
                    .rev()
                    .collect::<Vec<_>>()
                    .join("\n");
                panic!(
                    "the real service worker did not index journal sequence {expected}; \
                     journal={rows:?}; service log tail:\n{tail}"
                );
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }

    async fn rebuild_cli_search(
        fixture: &ScopeAuthFixture,
        stream_id: &str,
        token: &str,
        query: &str,
    ) -> serde_json::Value {
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(10))
            .build()
            .expect("rebuild search client");
        let url = format!(
            "http://127.0.0.1:{}/api/v1/traces/streams/{}/search",
            fixture.http_port, stream_id
        );
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            let response = client
                .get(format!("{url}?q={query}"))
                .bearer_auth(token)
                .send()
                .await
                .expect("rebuild public search request");
            let status = response.status();
            let body = response.text().await.expect("rebuild public search body");
            if status == reqwest::StatusCode::OK {
                return serde_json::from_str(&body).expect("rebuild search JSON");
            }
            assert!(
                status == reqwest::StatusCode::SERVICE_UNAVAILABLE && Instant::now() < deadline,
                "rebuild public search returned {status}: {body}"
            );
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }

    async fn rebuild_version_checkpoints(
        db: &sea_orm::DatabaseConnection,
        stream_id: &str,
        index_version: i64,
    ) -> BTreeMap<String, (i64, i64)> {
        db.query_all_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT c.checkpoint_key,
                    count(DISTINCT f.id)::bigint AS fragments,
                    count(*)::bigint AS memberships
             FROM trace_fragment f
             JOIN trace_fragment_membership m ON m.fragment_id = f.id
             JOIN trace_checkpoint c ON c.id = m.checkpoint_id
             WHERE f.stream_id = $1 AND f.index_version = $2
             GROUP BY c.checkpoint_key
             ORDER BY c.checkpoint_key",
            [stream_id.to_owned().into(), index_version.into()],
        ))
        .await
        .expect("rebuild version checkpoint query")
        .into_iter()
        .map(|row| {
            (
                row.try_get("", "checkpoint_key")
                    .expect("rebuild checkpoint key"),
                (
                    row.try_get("", "fragments")
                        .expect("rebuild fragment count"),
                    row.try_get("", "memberships")
                        .expect("rebuild membership count"),
                ),
            )
        })
        .collect()
    }

    async fn clear_rebuild_fragments(db: &sea_orm::DatabaseConnection, stream_id: &str) {
        let txn = db.begin().await.expect("begin rebuild index reset");
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "DELETE FROM trace_fragment_membership WHERE stream_id = $1",
            [stream_id.to_owned().into()],
        ))
        .await
        .expect("clear rebuild memberships");
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "DELETE FROM trace_fragment WHERE stream_id = $1",
            [stream_id.to_owned().into()],
        ))
        .await
        .expect("clear rebuild fragments");
        txn.commit().await.expect("commit rebuild index reset");
    }

    fn rebuild_raw_path(
        fixture: &ScopeAuthFixture,
        stream_id: &str,
        oid: &str,
    ) -> std::path::PathBuf {
        let oid_shard = format!("{}/{}/{}/{}", &oid[..2], &oid[2..4], &oid[4..6], &oid[6..]);
        let key = mega2_core::orbit_api::object_storage::ObjectKey {
            namespace: mega2_core::orbit_api::object_storage::ObjectNamespace::Traces,
            key: format!("v1/{stream_id}/objects/sha1/{oid_shard}"),
        };
        fixture
            .fixture
            .temp
            .path()
            .join("objects")
            .join(key.default_sharding())
    }

    fn run_rebuild_cli_command(
        fixture: &ScopeAuthFixture,
        stream_id: &str,
        index_version: i64,
    ) -> std::process::Output {
        let mut command = fixture.fixture.command(true, "trunk", "/third-party");
        let version = index_version.to_string();
        command.args([
            "traces",
            "rebuild-index",
            "--stream",
            stream_id,
            "--index-version",
            &version,
        ]);
        command.stdout(Stdio::piped()).stderr(Stdio::piped());
        command.output().expect("run real traces rebuild-index CLI")
    }

    pub async fn run_rebuild_cli() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(ScopeAuthFixture::new(&db).await);
            let scope_fixture = fixture.as_mut().expect("rebuild CLI fixture");
            let key = scope_fixture.key(SCOPE_WRITER).await;
            let name = format!("trace-ssh-key:{}", key.id);
            let token = scope_fixture.static_token(&name, "/project");
            scope_fixture
                .bind(
                    &scope_fixture.owner,
                    "mono_account",
                    &format!("ssh-key:{}", key.id),
                )
                .await;
            scope_fixture
                .bind(&scope_fixture.owner, "static_push_token", &name)
                .await;
            scope_fixture.start(true, true, "off").await;

            let source_repo = "mtr21-rebuild-source";
            let shared = scope_fixture.fixture.shared.path();
            let ssh_dir = shared.join("ssh");
            fs::create_dir_all(&ssh_dir).expect("rebuild SSH directory");
            fs::copy(&key.path, ssh_dir.join("client_ed25519")).expect("rebuild client key");
            git_cli::write_known_hosts_via_keyscan(
                &ssh_dir.join("known_hosts"),
                scope_fixture.fixture.port,
            );
            let ssh = git_cli::git_ssh_command(shared, scope_fixture.fixture.port);
            let path = wire_by_path(
                "/project",
                source_repo,
                &scope_fixture.fixture.epoch,
                "sha1",
            );
            let url = format!(
                "ssh://traces@{}:{}{}",
                git_cli::mega2_reachable_host(),
                scope_fixture.fixture.port,
                path
            );
            scope_fixture
                .fixture
                .git(&["init", "--object-format=sha1", source_repo]);

            let first_transcript = b"mtr21firsttoken first indexed transcript\n";
            let first_transcript_oid =
                write_rebuild_checkpoint(scope_fixture, source_repo, "beef", first_transcript);
            let first_tip = rebuild_commit(scope_fixture, source_repo, "first rebuild checkpoint");
            rebuild_push(scope_fixture, &ssh, source_repo, &url);
            let stream_id = trace_stream::Entity::find()
                .filter(trace_stream::Column::SourceRepoId.eq(source_repo))
                .filter(trace_stream::Column::EpochId.eq(scope_fixture.fixture.epoch.clone()))
                .one(&db)
                .await
                .expect("query rebuilt stream")
                .expect("first push created stream")
                .id;
            wait_rebuild_indexed(&db, scope_fixture, &stream_id, 1).await;

            let second_transcript = b"mtr21secondtoken second indexed transcript\n";
            let second_transcript_oid =
                write_rebuild_checkpoint(scope_fixture, source_repo, "cafe", second_transcript);
            let second_tip =
                rebuild_commit(scope_fixture, source_repo, "second rebuild checkpoint");
            rebuild_push(scope_fixture, &ssh, source_repo, &url);
            wait_rebuild_indexed(&db, scope_fixture, &stream_id, 2).await;

            let first_search =
                rebuild_cli_search(scope_fixture, &stream_id, &token, "mtr21firsttoken").await;
            let second_search =
                rebuild_cli_search(scope_fixture, &stream_id, &token, "mtr21secondtoken").await;
            assert_eq!(first_search["items"].as_array().map(Vec::len), Some(1));
            assert_eq!(second_search["items"].as_array().map(Vec::len), Some(1));
            assert_eq!(first_search["snapshot"]["accepted_seq"], 2);
            assert_eq!(second_search["snapshot"]["indexed_seq"], 2);
            assert_eq!(first_search["snapshot"]["index_version"], 1);
            let first_digest = first_search["items"][0]["content_digest"].clone();
            let second_digest = second_search["items"][0]["content_digest"].clone();

            let raw_count: i64 = db
                .query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT count(*)::bigint AS n FROM trace_object WHERE stream_id = $1",
                    [stream_id.clone().into()],
                ))
                .await
                .expect("rebuild raw object count")
                .expect("rebuild raw object count row")
                .try_get("", "n")
                .expect("rebuild raw object count value");
            clear_rebuild_fragments(&db, &stream_id).await;
            let missing_path = rebuild_raw_path(scope_fixture, &stream_id, &second_transcript_oid);
            let archived_transcript = fs::read(&missing_path).expect("second archived transcript");
            assert_eq!(archived_transcript, second_transcript);
            let first_path = rebuild_raw_path(scope_fixture, &stream_id, &first_transcript_oid);
            let archived_first_transcript =
                fs::read(&first_path).expect("first archived transcript");
            assert_eq!(archived_first_transcript, first_transcript);
            fs::remove_file(&missing_path).expect("remove second sequence transcript temporarily");

            let interrupted = run_rebuild_cli_command(scope_fixture, &stream_id, 1);
            fs::write(&missing_path, &archived_transcript)
                .expect("restore second sequence transcript");
            let interrupted_text = format!(
                "{}\n{}",
                String::from_utf8_lossy(&interrupted.stdout),
                String::from_utf8_lossy(&interrupted.stderr)
            );
            assert!(
                !interrupted.status.success(),
                "rebuild must stop when a raw member is missing: {interrupted_text}"
            );
            assert!(
                interrupted_text.contains("accepted_seq=2 indexed_seq=2 rebuilt_seq=1"),
                "the completed first sequence must remain committed: {interrupted_text}"
            );
            assert_eq!(
                rebuild_version_checkpoints(&db, &stream_id, 1).await,
                BTreeMap::from([("beef".to_owned(), (1, 1))])
            );
            let first_partial =
                rebuild_cli_search(scope_fixture, &stream_id, &token, "mtr21firsttoken").await;
            let second_partial =
                rebuild_cli_search(scope_fixture, &stream_id, &token, "mtr21secondtoken").await;
            assert_eq!(first_partial["items"].as_array().map(Vec::len), Some(1));
            assert!(
                second_partial["items"]
                    .as_array()
                    .expect("search items")
                    .is_empty()
            );
            assert_eq!(first_partial["items"][0]["content_digest"], first_digest);

            let state = db
                .query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT s.tip_oid,
                            (SELECT count(*)::bigint FROM trace_ref_update r
                             WHERE r.stream_id = s.id AND r.state = 'indexed') AS indexed_rows,
                            (SELECT count(*)::bigint FROM trace_object o
                             WHERE o.stream_id = s.id) AS raw_objects
                     FROM trace_stream s
                     WHERE s.id = $1",
                    [stream_id.clone().into()],
                ))
                .await
                .expect("rebuild accepted state")
                .expect("rebuild accepted stream");
            let accepted_tip: String = state.try_get("", "tip_oid").expect("accepted tip");
            let indexed_rows: i64 = state.try_get("", "indexed_rows").expect("indexed rows");
            let raw_objects: i64 = state.try_get("", "raw_objects").expect("raw objects");
            assert_eq!(accepted_tip, second_tip);
            assert_eq!(indexed_rows, 2);
            assert_eq!(raw_objects, raw_count);

            let resumed = run_rebuild_cli_command(scope_fixture, &stream_id, 1);
            let resumed_text = format!(
                "{}\n{}",
                String::from_utf8_lossy(&resumed.stdout),
                String::from_utf8_lossy(&resumed.stderr)
            );
            assert!(resumed.status.success(), "{resumed_text}");
            assert!(
                resumed_text.contains("accepted_seq=2 indexed_seq=2 rebuilt_seq=2"),
                "{resumed_text}"
            );
            let complete =
                BTreeMap::from([("beef".to_owned(), (1, 1)), ("cafe".to_owned(), (1, 1))]);
            assert_eq!(
                rebuild_version_checkpoints(&db, &stream_id, 1).await,
                complete
            );

            let repeated = run_rebuild_cli_command(scope_fixture, &stream_id, 1);
            let repeated_text = format!(
                "{}\n{}",
                String::from_utf8_lossy(&repeated.stdout),
                String::from_utf8_lossy(&repeated.stderr)
            );
            assert!(repeated.status.success(), "{repeated_text}");
            assert_eq!(
                rebuild_version_checkpoints(&db, &stream_id, 1).await,
                complete
            );
            let first_search_after =
                rebuild_cli_search(scope_fixture, &stream_id, &token, "mtr21firsttoken").await;
            let second_search_after =
                rebuild_cli_search(scope_fixture, &stream_id, &token, "mtr21secondtoken").await;
            assert_eq!(
                first_search_after["items"].as_array().map(Vec::len),
                Some(1)
            );
            assert_eq!(
                second_search_after["items"].as_array().map(Vec::len),
                Some(1)
            );
            assert_eq!(
                first_search_after["items"][0]["content_digest"],
                first_digest
            );
            assert_eq!(
                second_search_after["items"][0]["content_digest"],
                second_digest
            );
            assert_eq!(first_search_after["snapshot"]["accepted_seq"], 2);
            assert_eq!(second_search_after["snapshot"]["indexed_seq"], 2);
            assert_eq!(first_search_after["snapshot"]["index_version"], 1);
            assert_eq!(
                fs::read(&first_path).expect("first raw transcript after rebuild"),
                archived_first_transcript
            );
            assert_eq!(
                fs::read(&missing_path).expect("second raw transcript after rebuild"),
                archived_transcript
            );

            let tips: Vec<(i64, Option<String>, String)> = db
                .query_all_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT ref_sequence, old_tip, new_tip
                     FROM trace_ref_update
                     WHERE stream_id = $1
                     ORDER BY ref_sequence",
                    [stream_id.clone().into()],
                ))
                .await
                .expect("rebuild journal tip query")
                .into_iter()
                .map(|row| {
                    (
                        row.try_get("", "ref_sequence").expect("journal sequence"),
                        row.try_get("", "old_tip").expect("journal old tip"),
                        row.try_get("", "new_tip").expect("journal new tip"),
                    )
                })
                .collect();
            assert_eq!(
                tips,
                vec![
                    (1, None, first_tip.clone()),
                    (2, Some(first_tip), second_tip)
                ]
            );

            let version_two = run_rebuild_cli_command(scope_fixture, &stream_id, 2);
            let version_two_text = format!(
                "{}\n{}",
                String::from_utf8_lossy(&version_two.stdout),
                String::from_utf8_lossy(&version_two.stderr)
            );
            assert!(version_two.status.success(), "{version_two_text}");
            assert!(
                version_two_text
                    .contains("index_version=2 accepted_seq=2 indexed_seq=2 rebuilt_seq=2"),
                "{version_two_text}"
            );
            assert_eq!(
                rebuild_version_checkpoints(&db, &stream_id, 1).await,
                complete
            );
            assert_eq!(
                rebuild_version_checkpoints(&db, &stream_id, 2).await,
                complete
            );
            let final_stream = trace_stream::Entity::find_by_id(stream_id.clone())
                .one(&db)
                .await
                .expect("query stream after version two rebuild")
                .expect("stream remains after version two rebuild");
            assert_eq!(final_stream.tip_oid.as_deref(), Some(accepted_tip.as_str()));
            let final_raw_count: i64 = db
                .query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT count(*)::bigint AS n FROM trace_object WHERE stream_id = $1",
                    [stream_id.clone().into()],
                ))
                .await
                .expect("query raw objects after version two rebuild")
                .expect("raw object count after version two rebuild")
                .try_get("", "n")
                .expect("raw object count value after version two rebuild");
            assert_eq!(final_raw_count, raw_count);
            assert_eq!(
                fs::read(&first_path).expect("first raw transcript after version two rebuild"),
                archived_first_transcript
            );
            assert_eq!(
                fs::read(&missing_path).expect("second raw transcript after version two rebuild"),
                archived_transcript
            );
        })
        .catch_unwind()
        .await;
        if let Some(fixture) = fixture.as_mut() {
            fixture.stop();
        }
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close rebuild CLI pool");
    }

    // MTR12: real standard Git over the running binary and authorized SSH key.
    pub async fn run_ssh_scoped_token_key_roundtrip() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(ScopeAuthFixture::new(&db).await);
            let f = fixture.as_mut().expect("FIX29 fixture");
            let key = f.key(SCOPE_WRITER).await;
            let name = format!("trace-ssh-key:{}", key.id);
            let token = f.static_token(&name, "/project");
            f.bind(&f.owner, "mono_account", &format!("ssh-key:{}", key.id))
                .await;
            f.bind(&f.owner, "static_push_token", &name).await;
            f.start(true, true, "off").await;
            let path = wire_by_path("/project", "fix29-source", &f.fixture.epoch, "sha1");
            let password = f.password_session(&token, true).await;
            wire_expect_metadata(
                f,
                &token,
                Some(&password),
                WireExpected {
                    locator: &path,
                    kind: "sha1",
                    scope: None,
                    v2: false,
                    receive: true,
                },
            )
            .await;
            close_scope_session(password).await;
            // The signed SSH key authenticates on the same live service before
            // standard Git proves its mapped path authorization.
            let key_session = f.key_session("traces", &key, true).await;
            close_scope_session(key_session).await;
            let shared = f.fixture.shared.path();
            let ssh_dir = shared.join("ssh");
            fs::create_dir_all(&ssh_dir).expect("FIX29 SSH directory");
            fs::copy(&key.path, ssh_dir.join("client_ed25519")).expect("FIX29 client key");
            git_cli::write_known_hosts_via_keyscan(&ssh_dir.join("known_hosts"), f.fixture.port);
            let ssh = git_cli::git_ssh_command(shared, f.fixture.port);
            let url = format!(
                "ssh://traces@{}:{}{}",
                git_cli::mega2_reachable_host(),
                f.fixture.port,
                path
            );
            f.fixture
                .git(&["init", "--object-format=sha1", "fix29-source"]);
            fs::write(
                shared.join("fix29-source/payload.bin"),
                b"FIX29 synthetic key scope\0\xff\n",
            )
            .expect("synthetic payload");
            f.fixture.git(&["-C", "fix29-source", "add", "payload.bin"]);
            f.fixture.git(&[
                "-C",
                "fix29-source",
                "-c",
                "user.name=FIX29",
                "-c",
                "user.email=fix29@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "key scope",
            ]);
            let tip = f
                .fixture
                .git_text(&["-C", "fix29-source", "rev-parse", "HEAD"]);
            let push = git_cli::git_cli_ssh(
                shared,
                &ssh,
                &[
                    "-C",
                    "fix29-source",
                    "push",
                    "--no-thin",
                    &url,
                    "HEAD:refs/libra/traces",
                ],
            );
            assert!(
                push.status.success(),
                "FIX29_REAL_KEY_PUSH_ORACLE: mapped signed-key Git push failed: {}",
                String::from_utf8_lossy(&push.stderr)
            );
            let stream = trace_stream::Entity::find()
                .filter(trace_stream::Column::PrincipalId.eq(f.owner.clone()))
                .filter(trace_stream::Column::SourceRepoId.eq("fix29-source"))
                .one(&db)
                .await
                .expect("FIX29 stream query")
                .expect("FIX29 stream created");
            assert_eq!(stream.tip_oid.as_deref(), Some(tip.as_str()));
            let scope = format!("/.traces/by-scope/{}.git", stream.id);
            let session = f.key_session("traces", &key, true).await;
            let response = wire_http_request(
                f,
                Some(&token),
                "fix29-after-push",
                &scope,
                false,
                false,
                None,
            )
            .await;
            assert_eq!(response.status, 200);
            let expected = WireExpected {
                locator: &scope,
                kind: "sha1",
                scope: Some(&stream.id),
                v2: false,
                receive: false,
            };
            let http = wire_metadata_with_tip(&response.body, true, &expected, Some(&tip));
            let advertisement = wire_ssh_advertisement(&session, &scope, false, false).await;
            assert_eq!(
                wire_metadata_with_tip(&advertisement, false, &expected, Some(&tip)),
                http
            );
            close_scope_session(session).await;
            // Fetch actual PACK through both authenticated transports and
            // compare the original raw bytes, not just advertisements.
            f.fixture
                .git(&["init", "--object-format=sha1", "fix29-ssh-fetch"]);
            let scoped_ssh = format!(
                "ssh://traces@{}:{}{}",
                git_cli::mega2_reachable_host(),
                f.fixture.port,
                scope
            );
            let fetched = git_cli::git_cli_ssh(
                shared,
                &ssh,
                &[
                    "-C",
                    "fix29-ssh-fetch",
                    "fetch",
                    &scoped_ssh,
                    "refs/libra/traces:refs/remotes/h1/traces",
                ],
            );
            git_cli::assert_git_success(&fetched, "FIX29 real scoped SSH fetch");
            assert_eq!(
                f.fixture.git_text(&[
                    "-C",
                    "fix29-ssh-fetch",
                    "rev-parse",
                    "refs/remotes/h1/traces"
                ]),
                tip
            );
            assert_eq!(
                f.fixture.git(&[
                    "-C",
                    "fix29-ssh-fetch",
                    "show",
                    "refs/remotes/h1/traces:payload.bin"
                ]),
                b"FIX29 synthetic key scope\0\xff\n"
            );
            f.fixture
                .git(&["init", "--object-format=sha1", "fix29-http-fetch"]);
            let scoped_http = git_cli::mega2_http_url(f.http_port, &scope);
            let fetched = git_cli::git_cli_as_user(
                shared,
                SCOPE_WRITER,
                &token,
                &[
                    "-C",
                    "fix29-http-fetch",
                    "fetch",
                    &scoped_http,
                    "refs/libra/traces:refs/remotes/h1/traces",
                ],
            );
            git_cli::assert_git_success(&fetched, "FIX29 actual HTTP fetch of SSH-pushed scope");
            assert_eq!(
                f.fixture.git_text(&[
                    "-C",
                    "fix29-http-fetch",
                    "rev-parse",
                    "refs/remotes/h1/traces"
                ]),
                tip
            );
            assert_eq!(
                f.fixture.git(&[
                    "-C",
                    "fix29-http-fetch",
                    "show",
                    "refs/remotes/h1/traces:payload.bin"
                ]),
                b"FIX29 synthetic key scope\0\xff\n"
            );
        })
        .catch_unwind()
        .await;
        let cleanup = std::panic::catch_unwind(AssertUnwindSafe(|| {
            if let Some(fixture) = &mut fixture {
                fixture.stop();
            }
        }));
        let closed = db.close().await;
        drop(guard);
        if (result.is_err() || cleanup.is_err())
            && let Some(fixture) = fixture.take()
        {
            let logs = fixture.fixture.temp.keep();
            for name in ["process.out", "process.err"] {
                if let Ok(bytes) = fs::read(logs.join(name)) {
                    eprintln!(
                        "FIX29 fixture failure log: file={} sha256={}",
                        logs.join(name).display(),
                        hex::encode(Sha256::digest(bytes))
                    );
                }
            }
        }
        drop(fixture);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        if let Err(panic) = cleanup {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close FIX29 pool");
    }

    pub async fn run_ssh_scoped_token_key_matrix() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(ScopeAuthFixture::new(&db).await);
            let f = fixture.as_mut().expect("FIX29 matrix fixture");
            let target_b = Uuid::new_v4().to_string();
            trace_target::ActiveModel {
                id: Set(target_b), target_kind: Set("native".into()), project_path: Set("/.traces-backup".into()),
                backing_import_repo_id: Set(None), active: Set(true), created_at: Set(Utc::now().fixed_offset()),
            }.insert(&db).await.expect("second target");
            let a = f.key(SCOPE_WRITER).await;
            let b = f.key(SCOPE_WRITER).await;
            let mismatch = f.key(SCOPE_WRITER).await;
            let unbound = f.key(SCOPE_WRITER).await;
            let a_name = format!("trace-ssh-key:{}", a.id);
            let b_name = format!("trace-ssh-key:{}", b.id);
            let mismatch_name = format!("trace-ssh-key:{}", mismatch.id);
            let unbound_name = format!("trace-ssh-key:{}", unbound.id);
            let a_token = f.static_token(&a_name, "/");
            let b_token = f.static_token(&b_name, "/project");
            let mismatch_token = f.static_token(&mismatch_name, "/project");
            let _unbound_token = f.static_token(&unbound_name, "/project");
            f.bind(&f.owner, "mono_account", &format!("ssh-key:{}", a.id)).await;
            f.bind(&f.owner, "static_push_token", &a_name).await;
            f.bind(&f.outsider, "mono_account", &format!("ssh-key:{}", b.id)).await;
            f.bind(&f.outsider, "static_push_token", &b_name).await;
            f.bind(&f.outsider, "mono_account", &format!("ssh-key:{}", mismatch.id)).await;
            f.bind(&f.owner, "static_push_token", &mismatch_name).await;
            f.bind(&f.owner, "mono_account", &format!("ssh-key:{}", unbound.id)).await;
            f.start(true, true, "off").await;
            let shared = f.fixture.shared.path();
            let ssh_dir = shared.join("ssh");
            fs::create_dir_all(&ssh_dir).expect("FIX29 matrix ssh dir");
            git_cli::write_known_hosts_via_keyscan(&ssh_dir.join("known_hosts"), f.fixture.port);
            let ssh = git_cli::git_ssh_command(shared, f.fixture.port);
            f.fixture.git(&["init", "--object-format=sha1", "fix29-matrix-source"]);
            fs::write(shared.join("fix29-matrix-source/sentinel"), b"FIX29 matrix synthetic\0\xff\n").unwrap();
            f.fixture.git(&["-C", "fix29-matrix-source", "add", "sentinel"]);
            f.fixture.git(&["-C", "fix29-matrix-source", "-c", "user.name=FIX29", "-c", "user.email=fix29@example.invalid", "-c", "commit.gpgsign=false", "commit", "-m", "matrix"]);
            let tip = f.fixture.git_text(&["-C", "fix29-matrix-source", "rev-parse", "HEAD"]);
            let mut scopes = Vec::new();
            for (key, target, source, owner) in [(&a, "/project", "fix29-a-one", &f.owner), (&a, "/.traces-backup", "fix29-a-two", &f.owner), (&b, "/project", "fix29-b-one", &f.outsider)] {
                fs::copy(&key.path, ssh_dir.join("client_ed25519")).expect("select actual SSH key");
                let locator = wire_by_path(target, source, &f.fixture.epoch, "sha1");
                let url = format!("ssh://traces@{}:{}{}", git_cli::mega2_reachable_host(), f.fixture.port, locator);
                let output = git_cli::git_cli_ssh(shared, &ssh, &["-C", "fix29-matrix-source", "push", "--no-thin", &url, "HEAD:refs/libra/traces"]);
                git_cli::assert_git_success(&output, "FIX29 matrix actual SSH push");
                let stream = trace_stream::Entity::find().filter(trace_stream::Column::PrincipalId.eq(owner.clone())).filter(trace_stream::Column::SourceRepoId.eq(source)).one(&db).await.unwrap().expect("matrix stream");
                assert_eq!(stream.tip_oid.as_deref(), Some(tip.as_str()));
                scopes.push(format!("/.traces/by-scope/{}.git", stream.id));
            }
            // B can read A's T1, but neither read nor write A's T2.
            let b_session = f.key_session("traces", &b, true).await;
            let a_scope = scopes[0].clone();
            let a_scope_id = a_scope.trim_start_matches("/.traces/by-scope/").trim_end_matches(".git");
            wire_expect_metadata(f, &b_token, Some(&b_session), WireExpected { locator: &a_scope, kind: "sha1", scope: Some(a_scope_id), v2: true, receive: false }).await;
            for receive in [false, true] {
                wire_expect_refusal(f, Some(&b_token), Some(&b_session), &scopes[1], false, receive, 404).await;
            }
            fs::copy(&b.path, ssh_dir.join("client_ed25519")).expect("peer key");
            f.fixture.git(&["init", "--object-format=sha1", "fix29-peer-fetch"]);
            let url = format!("ssh://traces@{}:{}{}", git_cli::mega2_reachable_host(), f.fixture.port, scopes[0]);
            let fetch = git_cli::git_cli_ssh(shared, &ssh, &["-C", "fix29-peer-fetch", "fetch", &url, "refs/libra/traces:refs/remotes/h1/traces"]);
            git_cli::assert_git_success(&fetch, "FIX29 peer actual SSH read");
            assert_eq!(f.fixture.git(&["-C", "fix29-peer-fetch", "show", "refs/remotes/h1/traces:sentinel"]), b"FIX29 matrix synthetic\0\xff\n");
            // A valid password for the other principal is a positive control;
            // the mismatched key cannot inherit that token's rights.
            let wrong = f.key_session("traces", &mismatch, true).await;
            let status = wire_http_request(f, Some(&mismatch_token), "fix29-mismatch-positive", &scopes[0], false, false, None).await;
            assert_eq!(status.status, 200);
            ssh_refused(&wrong, &format!("git-upload-pack '{}'", scopes[0]), false).await;
            close_scope_session(wrong).await;
            let missing = f.key_session("traces", &unbound, true).await;
            ssh_refused(&missing, &format!("git-upload-pack '{}'", scopes[0]), false).await;
            close_scope_session(missing).await;
            // Revoke static binding while a verified SSH session stays open.
            db.execute_raw(Statement::from_sql_and_values(DatabaseBackend::Postgres,
                "UPDATE trace_credential_binding SET retired_at=now() WHERE namespace='static_push_token' AND credential_id=$1 AND retired_at IS NULL", [b_name.clone().into()])).await.unwrap();
            ssh_refused(&b_session, &format!("git-upload-pack '{}'", scopes[0]), false).await;
            f.bind(&f.outsider, "static_push_token", &b_name).await;
            db.execute_raw(Statement::from_sql_and_values(DatabaseBackend::Postgres,
                "UPDATE trace_credential_binding SET retired_at=now() WHERE namespace='mono_account' AND credential_id=$1 AND retired_at IS NULL", [format!("ssh-key:{}", b.id).into()])).await.unwrap();
            let status = wire_http_request(f, Some(&b_token), "fix29-key-revoked-http-positive", &scopes[0], false, false, None).await;
            assert_eq!(status.status, 200);
            ssh_refused(&b_session, &format!("git-upload-pack '{}'", scopes[0]), false).await;
            close_scope_session(b_session).await;
            let a_session = f.key_session("traces", &a, true).await;
            let scope_id = scopes[1].trim_start_matches("/.traces/by-scope/").trim_end_matches(".git");
            wire_expect_metadata(f, &a_token, Some(&a_session), WireExpected { locator: &scopes[1], kind: "sha1", scope: Some(scope_id), v2: true, receive: false }).await;
            close_scope_session(a_session).await;
        }).catch_unwind().await;
        let cleanup = std::panic::catch_unwind(AssertUnwindSafe(|| {
            if let Some(fixture) = &mut fixture {
                fixture.stop();
            }
        }));
        let closed = db.close().await;
        drop(guard);
        if (result.is_err() || cleanup.is_err())
            && let Some(fixture) = fixture.take()
        {
            let logs = fixture.fixture.temp.keep();
            for name in ["process.out", "process.err"] {
                if let Ok(bytes) = fs::read(logs.join(name)) {
                    eprintln!(
                        "FIX29 matrix log: file={} sha256={}",
                        logs.join(name).display(),
                        hex::encode(Sha256::digest(bytes))
                    );
                }
            }
        }
        drop(fixture);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        if let Err(panic) = cleanup {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close FIX29 matrix pool");
    }

    pub async fn ssh_git_roundtrip(kind: &str) {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(ScopeAuthFixture::new_with_kind(&db, kind).await);
            let f = fixture.as_mut().expect("SSH Git fixture");
            let writer = f.key(SCOPE_WRITER).await;
            f.bind(&f.owner, "mono_account", &format!("ssh-key:{}", writer.id))
                .await;
            let outsider = f.key(SCOPE_WRITER).await;
            f.bind(
                &f.outsider,
                "mono_account",
                &format!("ssh-key:{}", outsider.id),
            )
            .await;
            let token = format!("mtr12-http-{}", Uuid::new_v4());
            mega2_core::access_token::ActiveModel {
                id: Set(1001),
                username: Set(SCOPE_WRITER.to_owned()),
                token: Set(token.clone()),
                created_at: Set(Utc::now().naive_utc()),
                ..Default::default()
            }
            .insert(&db)
            .await
            .expect("seed same-principal HTTP token");
            f.bind(&f.owner, "mono_account", "access-token:1001").await;
            f.start(false, false, "enforce").await;
            let locator = wire_by_path("/project", "mtr12-new-source", &f.fixture.epoch, kind);
            let session = f.key_session("traces", &writer, true).await;
            let expected = WireExpected {
                locator: &locator,
                kind,
                scope: None,
                v2: false,
                receive: true,
            };
            let advertisement = wire_ssh_advertisement(&session, &locator, false, true).await;
            wire_metadata(&advertisement, false, &expected);
            close_scope_session(session).await;
            let shared = f.fixture.shared.path();
            let ssh_dir = shared.join("ssh");
            fs::create_dir_all(&ssh_dir).expect("SSH fixture directory");
            fs::copy(&writer.path, ssh_dir.join("client_ed25519")).expect("owned Git key");
            git_cli::write_known_hosts_via_keyscan(&ssh_dir.join("known_hosts"), f.fixture.port);
            let ssh = git_cli::git_ssh_command(shared, f.fixture.port);
            let url = format!(
                "ssh://traces@{}:{}{}",
                git_cli::mega2_reachable_host(),
                f.fixture.port,
                locator
            );
            f.fixture
                .git(&["init", &format!("--object-format={kind}"), "mtr12-source"]);
            fs::write(
                shared.join("mtr12-source/payload.bin"),
                b"MTR12 actual SSH trace payload\0\xff\n",
            )
            .expect("synthetic blob");
            f.fixture.git(&["-C", "mtr12-source", "add", "payload.bin"]);
            f.fixture.git(&[
                "-C",
                "mtr12-source",
                "-c",
                "user.name=MTR12",
                "-c",
                "user.email=mtr12@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "SSH traces",
            ]);
            let tip = f
                .fixture
                .git_text(&["-C", "mtr12-source", "rev-parse", "HEAD"]);
            let blob = f
                .fixture
                .git_text(&["-C", "mtr12-source", "rev-parse", "HEAD:payload.bin"]);
            let push = git_cli::git_cli_ssh(
                shared,
                &ssh,
                &[
                    "-C",
                    "mtr12-source",
                    "push",
                    "--no-thin",
                    &url,
                    "HEAD:refs/libra/traces",
                ],
            );
            assert!(
                push.status.success(),
                "MTR12_SSH_PACK_ORACLE: authenticated standard Git first push failed: {}",
                String::from_utf8_lossy(&push.stderr)
            );
            let stream = trace_stream::Entity::find()
                .filter(trace_stream::Column::PrincipalId.eq(f.owner.clone()))
                .filter(trace_stream::Column::SourceRepoId.eq("mtr12-new-source"))
                .one(&db)
                .await
                .expect("query pushed stream")
                .expect("first push created scope");
            assert_eq!(stream.tip_oid.as_deref(), Some(tip.as_str()));
            assert_eq!(stream.hash_kind, kind);
            wait_for_trace_indexed(&db, &stream.id).await;
            let scope_path = format!("/.traces/by-scope/{}.git", stream.id);
            let http_scope = git_cli::mega2_http_url(f.http_port, &scope_path);
            let session = f.key_session("traces", &writer, true).await;
            let expected = WireExpected {
                locator: &scope_path,
                kind,
                scope: Some(&stream.id),
                v2: false,
                receive: false,
            };
            let before_discovery = snapshot(&db).await;
            let http_advertisement = wire_http_request(
                f,
                Some(&token),
                "mtr12-after-first-push",
                &scope_path,
                false,
                false,
                None,
            )
            .await;
            assert_eq!(
                http_advertisement.status, 200,
                "bound same-principal HTTP discovery"
            );
            let http_metadata =
                wire_metadata_with_tip(&http_advertisement.body, true, &expected, Some(&tip));
            let ssh_advertisement =
                wire_ssh_advertisement(&session, &scope_path, false, false).await;
            assert_eq!(
                wire_metadata_with_tip(&ssh_advertisement, false, &expected, Some(&tip)),
                http_metadata,
                "same server, scope, format, and tip over HTTP and SSH"
            );
            unchanged(&before_discovery, &snapshot(&db).await);
            close_scope_session(session).await;
            f.fixture.git(&[
                "init",
                &format!("--object-format={kind}"),
                "mtr12-http-download",
            ]);
            let http_fetch = git_cli::git_cli_as_user(
                shared,
                SCOPE_WRITER,
                &token,
                &[
                    "-C",
                    "mtr12-http-download",
                    "fetch",
                    &http_scope,
                    "refs/libra/traces:refs/remotes/origin/traces",
                ],
            );
            git_cli::assert_git_success(&http_fetch, "MTR12 SSH-to-HTTP fetch");
            assert_eq!(
                f.fixture.git_text(&[
                    "-C",
                    "mtr12-http-download",
                    "rev-parse",
                    "refs/remotes/origin/traces"
                ]),
                tip
            );
            fs::write(
                shared.join("mtr12-source/second.txt"),
                b"MTR12 HTTP append\n",
            )
            .expect("second synthetic blob");
            f.fixture.git(&["-C", "mtr12-source", "add", "second.txt"]);
            f.fixture.git(&[
                "-C",
                "mtr12-source",
                "-c",
                "user.name=MTR12",
                "-c",
                "user.email=mtr12@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "HTTP append",
            ]);
            let second_tip = f
                .fixture
                .git_text(&["-C", "mtr12-source", "rev-parse", "HEAD"]);
            let http_push = git_cli::git_cli_as_user(
                shared,
                SCOPE_WRITER,
                &token,
                &[
                    "-C",
                    "mtr12-source",
                    "push",
                    "--no-thin",
                    &http_scope,
                    "HEAD:refs/libra/traces",
                ],
            );
            git_cli::assert_git_success(&http_push, "MTR12 HTTP-to-SSH append");
            let current = trace_stream::Entity::find_by_id(&stream.id)
                .one(&db)
                .await
                .expect("query appended scope")
                .expect("scope retained");
            assert_eq!(current.tip_oid.as_deref(), Some(second_tip.as_str()));
            let scoped = format!(
                "ssh://traces@{}:{}/.traces/by-scope/{}.git",
                git_cli::mega2_reachable_host(),
                f.fixture.port,
                stream.id
            );
            f.fixture
                .git(&["init", &format!("--object-format={kind}"), "mtr12-download"]);
            let fetch = git_cli::git_cli_ssh(
                shared,
                &ssh,
                &[
                    "-C",
                    "mtr12-download",
                    "-c",
                    "protocol.version=0",
                    "fetch",
                    &scoped,
                    "refs/libra/traces:refs/remotes/origin/traces",
                ],
            );
            git_cli::assert_git_success(&fetch, "MTR12 SSH fetch");
            assert_eq!(
                f.fixture.git_text(&[
                    "-C",
                    "mtr12-download",
                    "rev-parse",
                    "refs/remotes/origin/traces"
                ]),
                second_tip
            );
            f.fixture.git(&[
                "init",
                &format!("--object-format={kind}"),
                "mtr12-download-v2",
            ]);
            let fetch_v2 = git_cli::git_cli_ssh(
                shared,
                &ssh,
                &[
                    "-C",
                    "mtr12-download-v2",
                    "-c",
                    "protocol.version=2",
                    "fetch",
                    &scoped,
                    "refs/libra/traces:refs/remotes/origin/traces",
                ],
            );
            git_cli::assert_git_success(&fetch_v2, "MTR12 SSH v2 fetch");
            assert_eq!(
                f.fixture.git_text(&[
                    "-C",
                    "mtr12-download-v2",
                    "rev-parse",
                    "refs/remotes/origin/traces"
                ]),
                second_tip
            );
            assert_eq!(
                f.fixture
                    .git(&["-C", "mtr12-download", "cat-file", "blob", &blob]),
                b"MTR12 actual SSH trace payload\0\xff\n"
            );
            f.fixture.git(&["-C", "mtr12-download", "fsck", "--strict"]);
            if kind == "sha1" {
                // Deterministic incompressible payload forces a real PACK larger
                // than the russh 100-message input queue, without a network mock.
                let mut state = 0x8ad4_b12c_79e3_5f01_u64;
                let mut bytes = vec![0_u8; 5 * 1024 * 1024];
                for byte in &mut bytes {
                    state ^= state << 13;
                    state ^= state >> 7;
                    state ^= state << 17;
                    *byte = state as u8;
                }
                fs::write(shared.join("mtr12-source/large.bin"), &bytes)
                    .expect("large synthetic blob");
                f.fixture.git(&["-C", "mtr12-source", "add", "large.bin"]);
                f.fixture.git(&[
                    "-C",
                    "mtr12-source",
                    "-c",
                    "user.name=MTR12",
                    "-c",
                    "user.email=mtr12@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-m",
                    "large SSH append",
                ]);
                let large_tip = f
                    .fixture
                    .git_text(&["-C", "mtr12-source", "rev-parse", "HEAD"]);
                let large_blob =
                    f.fixture
                        .git_text(&["-C", "mtr12-source", "rev-parse", "HEAD:large.bin"]);
                let pack =
                    f.fixture
                        .git(&["-C", "mtr12-source", "pack-objects", "--stdout", "--all"]);
                assert!(
                    pack.len() > 4 * 1024 * 1024,
                    "actual standard Git PACK must exceed 4 MiB"
                );
                drop(pack);
                let push = git_cli::git_cli_ssh(
                    shared,
                    &ssh,
                    &[
                        "-C",
                        "mtr12-source",
                        "push",
                        "--no-thin",
                        &scoped,
                        "HEAD:refs/libra/traces",
                    ],
                );
                git_cli::assert_git_success(&push, "MTR12 large SSH append");
                let http_fetch = git_cli::git_cli_as_user(
                    shared,
                    SCOPE_WRITER,
                    &token,
                    &[
                        "-C",
                        "mtr12-http-download",
                        "fetch",
                        &http_scope,
                        "refs/libra/traces:refs/remotes/origin/traces",
                    ],
                );
                git_cli::assert_git_success(&http_fetch, "MTR12 large SSH-to-HTTP fetch");
                assert_eq!(
                    f.fixture.git_text(&[
                        "-C",
                        "mtr12-http-download",
                        "rev-parse",
                        "refs/remotes/origin/traces"
                    ]),
                    large_tip
                );
                assert_eq!(
                    f.fixture
                        .git(&["-C", "mtr12-http-download", "cat-file", "blob", &large_blob]),
                    bytes
                );
                f.fixture
                    .git(&["-C", "mtr12-http-download", "fsck", "--strict"]);

                // Keep an authenticated SSH receive open after fragmented
                // commands and a partial PACK, then prove shared admission,
                // independent fetch and recovery after peer disconnect.
                let session = f.key_session("traces", &writer, true).await;
                let mut channel = session
                    .channel_open_session()
                    .await
                    .expect("held receive channel");
                channel
                    .exec(true, format!("git-receive-pack '{scope_path}'"))
                    .await
                    .expect("held receive exec");
                let advertisement = tokio::time::timeout(Duration::from_secs(10), async {
                    let mut bytes = Vec::new();
                    let mut accepted = false;
                    while let Some(message) = channel.wait().await {
                        match message {
                            russh::ChannelMsg::Success => accepted = true,
                            russh::ChannelMsg::Data { data } => bytes.extend_from_slice(&data),
                            russh::ChannelMsg::Failure | russh::ChannelMsg::Close => {
                                panic!("held receive refused")
                            }
                            _ => {}
                        }
                        if accepted && bytes.ends_with(b"0000") {
                            return bytes;
                        }
                    }
                    panic!("held receive closed before advertisement")
                })
                .await
                .expect("held receive advertisement deadline");
                let expected = WireExpected {
                    locator: &scope_path,
                    kind,
                    scope: Some(&stream.id),
                    v2: false,
                    receive: true,
                };
                wire_metadata_with_tip(&advertisement, false, &expected, Some(&large_tip));
                let command = format!(
                    "{} {} refs/libra/traces\0report-status object-format=sha1\n",
                    large_tip,
                    "1".repeat(40)
                );
                let header = format!("{:04x}", command.len() + 4);
                channel
                    .data_bytes(bytes::Bytes::copy_from_slice(&header.as_bytes()[..2]))
                    .await
                    .expect("fragment one");
                channel
                    .data_bytes(bytes::Bytes::copy_from_slice(&header.as_bytes()[2..]))
                    .await
                    .expect("fragment two");
                channel
                    .data_bytes(bytes::Bytes::copy_from_slice(command.as_bytes()))
                    .await
                    .expect("receive command");
                channel
                    .data_bytes(bytes::Bytes::from_static(b"0000PACK\0\0\0\x02\0\0\0\x01"))
                    .await
                    .expect("partial PACK");
                let busy = wire_http_request(
                    f,
                    Some(&token),
                    "mtr12-held-http",
                    &scope_path,
                    false,
                    true,
                    Some(b"0000"),
                )
                .await;
                assert_eq!(
                    busy.status, 503,
                    "HTTP and SSH must share the one receive slot"
                );
                f.fixture
                    .git(&["init", "--object-format=sha1", "mtr12-fetch-during-receive"]);
                let fetch = git_cli::git_cli_ssh(
                    shared,
                    &ssh,
                    &[
                        "-C",
                        "mtr12-fetch-during-receive",
                        "fetch",
                        &scoped,
                        "refs/libra/traces:refs/remotes/origin/traces",
                    ],
                );
                git_cli::assert_git_success(&fetch, "independent fetch while SSH receive is held");
                assert_eq!(
                    f.fixture.git_text(&[
                        "-C",
                        "mtr12-fetch-during-receive",
                        "rev-parse",
                        "refs/remotes/origin/traces"
                    ]),
                    large_tip
                );
                channel.close().await.expect("disconnect held receive");
                close_scope_session(session).await;
                let status = tokio::time::timeout(Duration::from_secs(10), async {
                    loop {
                        let label = format!("mtr12-after-close-{}", Uuid::new_v4());
                        let result = wire_http_request(
                            f,
                            Some(&token),
                            &label,
                            &scope_path,
                            false,
                            true,
                            Some(b"0000"),
                        )
                        .await;
                        if result.status != 503 {
                            break result.status;
                        }
                        tokio::time::sleep(Duration::from_millis(100)).await;
                    }
                })
                .await
                .expect("receive slot released after disconnect");
                assert_eq!(
                    status, 200,
                    "authorized empty receive must complete after slot release"
                );
                let current = trace_stream::Entity::find_by_id(&stream.id)
                    .one(&db)
                    .await
                    .expect("scope after disconnect")
                    .expect("scope retained");
                assert_eq!(
                    current.tip_oid.as_deref(),
                    Some(large_tip.as_str()),
                    "partial PACK must not publish"
                );
                fs::write(
                    shared.join("mtr12-source/after-disconnect.txt"),
                    b"post-disconnect\n",
                )
                .expect("recovery blob");
                f.fixture
                    .git(&["-C", "mtr12-source", "add", "after-disconnect.txt"]);
                f.fixture.git(&[
                    "-C",
                    "mtr12-source",
                    "-c",
                    "user.name=MTR12",
                    "-c",
                    "user.email=mtr12@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-m",
                    "recovery after disconnect",
                ]);
                let recovery_tip = f
                    .fixture
                    .git_text(&["-C", "mtr12-source", "rev-parse", "HEAD"]);
                let recovery = git_cli::git_cli_ssh(
                    shared,
                    &ssh,
                    &[
                        "-C",
                        "mtr12-source",
                        "push",
                        "--no-thin",
                        &scoped,
                        "HEAD:refs/libra/traces",
                    ],
                );
                git_cli::assert_git_success(&recovery, "actual SSH push after disconnect");
                let current = trace_stream::Entity::find_by_id(&stream.id)
                    .one(&db)
                    .await
                    .expect("scope after recovery")
                    .expect("scope retained");
                assert_eq!(current.tip_oid.as_deref(), Some(recovery_tip.as_str()));

                // Interrupt a real multi-megabyte upload response after PACK
                // starts, then prove the fetch slot is released by another
                // authenticated Git fetch and exact object verification.
                let output_session = f.key_session("traces", &writer, true).await;
                let mut output_channel = output_session
                    .channel_open_session()
                    .await
                    .expect("output-close channel");
                output_channel
                    .exec(true, format!("git-upload-pack '{scope_path}'"))
                    .await
                    .expect("output-close exec");
                let output_adv = tokio::time::timeout(Duration::from_secs(10), async {
                    let mut bytes = Vec::new();
                    let mut accepted = false;
                    while let Some(message) = output_channel.wait().await {
                        match message {
                            russh::ChannelMsg::Success => accepted = true,
                            russh::ChannelMsg::Data { data } => bytes.extend_from_slice(&data),
                            russh::ChannelMsg::Failure | russh::ChannelMsg::Close => {
                                panic!("output-close discovery refused")
                            }
                            _ => {}
                        }
                        if accepted && bytes.ends_with(b"0000") {
                            return bytes;
                        }
                    }
                    panic!("output-close discovery ended early")
                })
                .await
                .expect("output-close discovery deadline");
                let expected = WireExpected {
                    locator: &scope_path,
                    kind,
                    scope: Some(&stream.id),
                    v2: false,
                    receive: false,
                };
                wire_metadata_with_tip(&output_adv, false, &expected, Some(&recovery_tip));
                let want = format!("want {recovery_tip}\n");
                let request = format!("{:04x}{}00000009done\n", want.len() + 4, want);
                output_channel
                    .data_bytes(bytes::Bytes::from(request))
                    .await
                    .expect("send upload request");
                tokio::time::timeout(LIMIT, async {
                    let mut first = Vec::new();
                    while let Some(message) = output_channel.wait().await {
                        match message {
                            russh::ChannelMsg::Data { data } => {
                                first.extend_from_slice(&data);
                                if first.windows(4).any(|window| window == b"PACK") {
                                    return;
                                }
                            }
                            russh::ChannelMsg::Failure | russh::ChannelMsg::Close => {
                                panic!("output-close before PACK")
                            }
                            _ => {}
                        }
                    }
                    panic!("output-close ended before PACK")
                })
                .await
                .expect("output PACK start deadline");
                output_channel
                    .close()
                    .await
                    .expect("disconnect during PACK output");
                close_scope_session(output_session).await;
                f.fixture
                    .git(&["init", "--object-format=sha1", "mtr12-after-output-close"]);
                let recovery_fetch = git_cli::git_cli_ssh(
                    shared,
                    &ssh,
                    &[
                        "-C",
                        "mtr12-after-output-close",
                        "fetch",
                        &scoped,
                        "refs/libra/traces:refs/remotes/origin/traces",
                    ],
                );
                git_cli::assert_git_success(
                    &recovery_fetch,
                    "actual fetch after output disconnect",
                );
                assert_eq!(
                    f.fixture.git_text(&[
                        "-C",
                        "mtr12-after-output-close",
                        "rev-parse",
                        "refs/remotes/origin/traces"
                    ]),
                    recovery_tip
                );
                assert_eq!(
                    f.fixture.git(&[
                        "-C",
                        "mtr12-after-output-close",
                        "cat-file",
                        "blob",
                        &large_blob
                    ]),
                    bytes
                );
                let object_count =
                    scalar(&db, "SELECT count(*)::text AS value FROM trace_object").await;
                let journal_count =
                    scalar(&db, "SELECT count(*)::text AS value FROM trace_ref_update").await;
                fs::copy(&outsider.path, ssh_dir.join("client_ed25519"))
                    .expect("switch to bound outsider key");
                let read = git_cli::git_cli_ssh(shared, &ssh, &["ls-remote", &scoped]);
                git_cli::assert_git_success(&read, "authorized nonowner read");
                assert!(
                    String::from_utf8_lossy(&read.stdout).contains(&recovery_tip),
                    "nonowner sees authorized current tip"
                );
                let denied = git_cli::git_cli_ssh(
                    shared,
                    &ssh,
                    &[
                        "-C",
                        "mtr12-source",
                        "push",
                        &scoped,
                        "HEAD:refs/libra/traces",
                    ],
                );
                assert!(
                    !denied.status.success(),
                    "nonowner must not update owner's stream"
                );
                fs::copy(&writer.path, ssh_dir.join("client_ed25519"))
                    .expect("restore owned writer key");
                let extra_ref = git_cli::git_cli_ssh(
                    shared,
                    &ssh,
                    &[
                        "-C",
                        "mtr12-source",
                        "push",
                        &scoped,
                        "HEAD:refs/heads/other",
                    ],
                );
                assert!(!extra_ref.status.success(), "extra ref must be rejected");
                let delete = git_cli::git_cli_ssh(
                    shared,
                    &ssh,
                    &["-C", "mtr12-source", "push", &scoped, ":refs/libra/traces"],
                );
                assert!(
                    !delete.status.success(),
                    "trace ref deletion must be rejected"
                );
                let rewrite = git_cli::git_cli_ssh(
                    shared,
                    &ssh,
                    &[
                        "-C",
                        "mtr12-source",
                        "push",
                        "--force",
                        "--no-thin",
                        &scoped,
                        &format!("{tip}:refs/libra/traces"),
                    ],
                );
                assert!(
                    !rewrite.status.success(),
                    "non-fast-forward trace update must be rejected"
                );
                let current = trace_stream::Entity::find_by_id(&stream.id)
                    .one(&db)
                    .await
                    .expect("scope after denied writes")
                    .expect("scope retained");
                assert_eq!(current.tip_oid.as_deref(), Some(recovery_tip.as_str()));
                assert_eq!(
                    scalar(&db, "SELECT count(*)::text AS value FROM trace_object").await,
                    object_count,
                    "denied writes must not alter membership"
                );
                assert_eq!(
                    scalar(&db, "SELECT count(*)::text AS value FROM trace_ref_update").await,
                    journal_count,
                    "denied writes must not alter journal"
                );
            }
        })
        .catch_unwind()
        .await;
        if let Some(f) = fixture.as_mut() {
            f.stop();
        }
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            if let Some(f) = fixture {
                let logs = f.fixture.temp.keep();
                eprintln!("MTR12 SSH fixture logs retained at {}", logs.display());
            }
            std::panic::resume_unwind(panic);
        }
        closed.expect("close SSH Git fixture pool");
    }

    pub async fn run_metadata_wire_matrix(kind: &str, with_ssh: bool) {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(ScopeAuthFixture::new_with_kind(&db, kind).await);
            let fixture = fixture.as_mut().expect("metadata wire fixture");
            assert_eq!(
                fixture.fixture.object_format, "sha1",
                "code format remains SHA1 even for SHA256 trace by-scope discovery"
            );
            let owner = fixture.owner.clone();
            let outsider = fixture.outsider.clone();
            let stream = trace_stream::Entity::find_by_id(&fixture.fixture.scope)
                .one(&db)
                .await
                .expect("read actual wire scope")
                .expect("wire scope exists");
            assert_eq!(
                stream.hash_kind, kind,
                "scope kind is immutable from its initial insert"
            );
            let target_a = trace_target::Entity::find_by_id(&stream.target_id)
                .one(&db)
                .await
                .expect("read target A")
                .expect("target A exists");
            assert_eq!(target_a.project_path, "/project");
            // Both paths are actual native root trees made by service init;
            // their credential prefixes remain disjoint.
            let target_b = Uuid::new_v4().to_string();
            let scope_b = Uuid::new_v4().to_string();
            trace_target::ActiveModel {
                id: Set(target_b.clone()),
                target_kind: Set("native".to_owned()),
                project_path: Set("/.traces-backup".to_owned()),
                backing_import_repo_id: Set(None),
                active: Set(true),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(&db)
            .await
            .expect("distinct real target B");
            trace_stream::ActiveModel {
                id: Set(scope_b.clone()),
                principal_id: Set(owner.clone()),
                target_id: Set(target_b),
                source_repo_id: Set("mtr39-auth-only".to_owned()),
                epoch_id: Set(fixture.fixture.epoch.clone()),
                hash_kind: Set(kind.to_owned()),
                tip_oid: Set(None),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(&db)
            .await
            .expect("distinct same-tuple target B stream");
            let own_scope = format!("/.traces/by-scope/{}.git", fixture.fixture.scope);
            let other_scope = format!("/.traces/by-scope/{scope_b}.git");
            let unknown = format!("/.traces/by-scope/{}.git", Uuid::new_v4());
            let own_path =
                wire_by_path("/project", "mtr39-auth-only", &fixture.fixture.epoch, kind);
            let empty_path =
                wire_by_path("/project", "absent-source", &fixture.fixture.epoch, kind);
            let other_path = wire_by_path(
                "/.traces-backup",
                "mtr39-auth-only",
                &fixture.fixture.epoch,
                kind,
            );
            let other_empty = wire_by_path(
                "/.traces-backup",
                "absent-source",
                &fixture.fixture.epoch,
                kind,
            );
            let own = fixture.static_token("mtr92-owner-a", "/project");
            fixture
                .bind(&owner, "static_push_token", "mtr92-owner-a")
                .await;
            let other = fixture.static_token("mtr92-other-principal-a", "/project");
            fixture
                .bind(&outsider, "static_push_token", "mtr92-other-principal-a")
                .await;
            let target_b_token = fixture.static_token("mtr92-owner-b", "/.traces-backup");
            fixture
                .bind(&owner, "static_push_token", "mtr92-owner-b")
                .await;
            let unbound = fixture.static_token("mtr92-wire-unbound", "/project");
            fixture.start(true, true, "off").await;
            let owner_session = if with_ssh {
                Some(fixture.password_session(&own, true).await)
            } else {
                None
            };
            let other_session = if with_ssh {
                Some(fixture.password_session(&other, true).await)
            } else {
                None
            };
            let target_b_session = if with_ssh {
                Some(fixture.password_session(&target_b_token, true).await)
            } else {
                None
            };
            let unbound_session = if with_ssh {
                Some(fixture.password_session(&unbound, true).await)
            } else {
                None
            };
            let anonymous = if with_ssh {
                let mut session = fixture.connect().await;
                assert!(
                    tokio::time::timeout(Duration::from_secs(10), session.authenticate_none("git"))
                        .await
                        .expect("anonymous wire auth deadline")
                        .expect("anonymous wire auth")
                        .success()
                );
                Some(session)
            } else {
                None
            };
            for v2 in [false, true] {
                for (locator, scope) in [
                    (&own_scope, Some(fixture.fixture.scope.as_str())),
                    (&own_path, Some(fixture.fixture.scope.as_str())),
                    (&empty_path, None),
                ] {
                    wire_expect_metadata(
                        fixture,
                        &own,
                        owner_session.as_ref(),
                        WireExpected {
                            locator,
                            kind,
                            scope,
                            v2,
                            receive: false,
                        },
                    )
                    .await;
                }
                // Shared project read is allowed, while by-path self never aliases another principal.
                wire_expect_metadata(
                    fixture,
                    &other,
                    other_session.as_ref(),
                    WireExpected {
                        locator: &own_scope,
                        kind,
                        scope: Some(&fixture.fixture.scope),
                        v2,
                        receive: false,
                    },
                )
                .await;
                wire_expect_metadata(
                    fixture,
                    &other,
                    other_session.as_ref(),
                    WireExpected {
                        locator: &own_path,
                        kind,
                        scope: None,
                        v2,
                        receive: false,
                    },
                )
                .await;
                wire_expect_metadata(
                    fixture,
                    &target_b_token,
                    target_b_session.as_ref(),
                    WireExpected {
                        locator: &other_path,
                        kind,
                        scope: Some(&scope_b),
                        v2,
                        receive: false,
                    },
                )
                .await;
                let denied_existing = wire_expect_refusal(
                    fixture,
                    Some(&own),
                    owner_session.as_ref(),
                    &other_scope,
                    v2,
                    false,
                    404,
                )
                .await;
                let denied_unknown = wire_expect_refusal(
                    fixture,
                    Some(&own),
                    owner_session.as_ref(),
                    &unknown,
                    v2,
                    false,
                    404,
                )
                .await;
                assert_eq!(
                    denied_existing, denied_unknown,
                    "cross-target scope existence remains hidden"
                );
                let denied_existing = wire_expect_refusal(
                    fixture,
                    Some(&own),
                    owner_session.as_ref(),
                    &other_path,
                    v2,
                    false,
                    404,
                )
                .await;
                let denied_empty = wire_expect_refusal(
                    fixture,
                    Some(&own),
                    owner_session.as_ref(),
                    &other_empty,
                    v2,
                    false,
                    404,
                )
                .await;
                assert_eq!(
                    denied_existing, denied_empty,
                    "cross-target by-path existence remains hidden"
                );
                for locator in [&own_scope, &empty_path, &unknown] {
                    wire_expect_refusal(fixture, None, anonymous.as_ref(), locator, v2, false, 401)
                        .await;
                    wire_expect_refusal(
                        fixture,
                        Some(&unbound),
                        unbound_session.as_ref(),
                        locator,
                        v2,
                        false,
                        404,
                    )
                    .await;
                }
                wire_code_control(fixture, anonymous.as_ref(), v2).await;
            }
            for (locator, scope) in [
                (&own_scope, Some(fixture.fixture.scope.as_str())),
                (&own_path, Some(fixture.fixture.scope.as_str())),
                (&empty_path, None),
            ] {
                wire_expect_metadata(
                    fixture,
                    &own,
                    owner_session.as_ref(),
                    WireExpected {
                        locator,
                        kind,
                        scope,
                        v2: false,
                        receive: true,
                    },
                )
                .await;
            }
            let denied_existing = wire_expect_refusal(
                fixture,
                Some(&other),
                other_session.as_ref(),
                &own_scope,
                false,
                true,
                404,
            )
            .await;
            let denied_unknown = wire_expect_refusal(
                fixture,
                Some(&other),
                other_session.as_ref(),
                &unknown,
                false,
                true,
                404,
            )
            .await;
            assert_eq!(
                denied_existing, denied_unknown,
                "non-owner receive existence remains hidden"
            );
            wire_standard_push_status(fixture, &own, kind).await;
            if let Some(session) = owner_session {
                close_scope_session(session).await;
            }
            if let Some(session) = other_session {
                close_scope_session(session).await;
            }
            if let Some(session) = target_b_session {
                close_scope_session(session).await;
            }
            if let Some(session) = unbound_session {
                close_scope_session(session).await;
            }
            if let Some(session) = anonymous {
                close_scope_session(session).await;
            }
            fixture.start(true, true, "off").await;
            let session = if with_ssh {
                Some(fixture.password_session(&own, true).await)
            } else {
                None
            };
            wire_expect_metadata(
                fixture,
                &own,
                session.as_ref(),
                WireExpected {
                    locator: &own_scope,
                    kind,
                    scope: Some(&fixture.fixture.scope),
                    v2: true,
                    receive: false,
                },
            )
            .await;
            if let Some(session) = session {
                close_scope_session(session).await;
            }
            // A current Mono account/key is a separate credential source, with the real shared Cedar store.
            let mono = wire_access_token(fixture, SCOPE_WRITER, &owner).await;
            let nonwriter = wire_access_token(fixture, SCOPE_NONWRITER, &owner).await;
            let writer_key = if with_ssh {
                let key = fixture.key(SCOPE_WRITER).await;
                fixture
                    .bind(&owner, "mono_account", &format!("ssh-key:{}", key.id))
                    .await;
                Some(key)
            } else {
                None
            };
            let nonwriter_key = if with_ssh {
                let key = fixture.key(SCOPE_NONWRITER).await;
                fixture
                    .bind(&owner, "mono_account", &format!("ssh-key:{}", key.id))
                    .await;
                Some(key)
            } else {
                None
            };
            fixture.start(false, false, "enforce").await;
            let session = if let Some(key) = &writer_key {
                Some(fixture.key_session("traces", key, true).await)
            } else {
                None
            };
            let denied = if let Some(key) = &nonwriter_key {
                Some(fixture.key_session("traces", key, true).await)
            } else {
                None
            };
            for v2 in [false, true] {
                wire_expect_metadata(
                    fixture,
                    &mono,
                    session.as_ref(),
                    WireExpected {
                        locator: &own_scope,
                        kind,
                        scope: Some(&fixture.fixture.scope),
                        v2,
                        receive: false,
                    },
                )
                .await;
                let existing = wire_expect_refusal(
                    fixture,
                    Some(&nonwriter),
                    denied.as_ref(),
                    &own_scope,
                    v2,
                    false,
                    404,
                )
                .await;
                let missing = wire_expect_refusal(
                    fixture,
                    Some(&nonwriter),
                    denied.as_ref(),
                    &unknown,
                    v2,
                    false,
                    404,
                )
                .await;
                assert_eq!(
                    existing, missing,
                    "current owner credential without project read cannot discover existence"
                );
            }
            wire_expect_metadata(
                fixture,
                &mono,
                session.as_ref(),
                WireExpected {
                    locator: &own_scope,
                    kind,
                    scope: Some(&fixture.fixture.scope),
                    v2: false,
                    receive: true,
                },
            )
            .await;
            wire_expect_refusal(
                fixture,
                Some(&nonwriter),
                denied.as_ref(),
                &own_scope,
                false,
                true,
                404,
            )
            .await;
            if let Some(session) = session {
                close_scope_session(session).await;
            }
            if let Some(session) = denied {
                close_scope_session(session).await;
            }
        })
        .catch_unwind()
        .await;
        let cleanup = std::panic::catch_unwind(AssertUnwindSafe(|| {
            if let Some(fixture) = &mut fixture {
                fixture.stop();
            }
        }));
        let closed = db.close().await;
        drop(guard);
        if (result.is_err() || cleanup.is_err())
            && let Some(fixture) = fixture.take()
        {
            let logs = fixture.fixture.temp.keep();
            for name in ["process.out", "process.err"] {
                if let Ok(bytes) = fs::read(logs.join(name)) {
                    eprintln!(
                        "metadata wire failure log: file={} sha256={}",
                        logs.join(name).display(),
                        hex::encode(Sha256::digest(bytes))
                    );
                }
            }
        }
        drop(fixture);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        if let Err(panic) = cleanup {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close metadata wire pool before database guard");
    }

    #[derive(Clone, Copy)]
    pub enum ScopeAuthCase {
        Anonymous,
        Static,
        Mono,
        Deleted,
        Replaced,
        Ambiguous,
        VerifiedKey,
    }

    pub async fn scope_auth(case: ScopeAuthCase) {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(ScopeAuthFixture::new(&db).await);
            let f = fixture.as_mut().expect("scope auth fixture");
            let writer = f.key(SCOPE_WRITER).await;
            f.bind(&f.owner, "mono_account", &format!("ssh-key:{}", writer.id)).await;
            match case {
                ScopeAuthCase::Anonymous => {
                    f.start(true, false, "off").await;
                    let mut session = f.connect().await;
                    assert!(tokio::time::timeout(Duration::from_secs(10), session.authenticate_none("git")).await.expect("ordinary anonymous auth deadline").expect("ordinary anonymous auth").success());
                    f.receive_refused(&session).await;
                    let before = snapshot(&db).await;
                    let path = format!("/.traces/by-scope/{}.git", f.fixture.scope);
                    for service in ["git-upload-pack", "git-lfs-authenticate", "git-lfs-transfer"] {
                        let suffix = if service.starts_with("git-lfs") { " download" } else { "" };
                        ssh_refused(&session, &format!("{service} '{path}'{suffix}"), false).await;
                    }
                    unchanged(&before, &snapshot(&db).await);
                    f.code_receive_refused(&session).await;
                    close_scope_session(session).await;
                }
                ScopeAuthCase::Static => {
                    // Deliberate textual collision with the actual Mono row id.
                    let collision = format!("ssh-key:{}", writer.id);
                    let token = f.static_token(&collision, "/project");
                    f.bind(&f.outsider, "static_push_token", &collision).await;
                    let own_token = f.static_token("mtr39-owner", "/project");
                    f.bind(&f.owner, "static_push_token", "mtr39-owner").await;
                    let narrow = f.static_token("mtr39-uncovered", "/other-project");
                    f.bind(&f.owner, "static_push_token", "mtr39-uncovered").await;
                    let unbound = f.static_token("mtr39-unbound", "/project");
                    f.start(true, true, "off").await;
                    for password in [&token, &narrow, &unbound] {
                        let session = f.password_session(password, true).await;
                        f.receive_refused(&session).await;
                        close_scope_session(session).await;
                    }
                    let session = f.password_session(&own_token, true).await;
                    f.receive_allowed(&session).await;
                    f.code_receive_refused(&session).await;
                    close_scope_session(session).await;
                    close_scope_session(f.password_session("mtr39-invalid-password", false).await).await;
                }
                ScopeAuthCase::Mono => {
                    let nonwriter = f.key(SCOPE_NONWRITER).await;
                    f.bind(&f.owner, "mono_account", &format!("ssh-key:{}", nonwriter.id)).await;
                    let outsider = f.key(SCOPE_WRITER).await;
                    f.bind(&f.outsider, "mono_account", &format!("ssh-key:{}", outsider.id)).await;
                    let unbound = f.key(SCOPE_WRITER).await;
                    // A same-name static owner binding must not authorize this key.
                    f.bind(&f.owner, "static_push_token", &format!("ssh-key:{}", unbound.id)).await;
                    f.start(false, false, "enforce").await;
                    let session = f.key_session("traces", &writer, true).await;
                    f.receive_allowed(&session).await;
                    f.code_receive_refused(&session).await;
                    close_scope_session(session).await;
                    for key in [&nonwriter, &outsider, &unbound] {
                        let session = f.key_session("traces", key, true).await;
                        f.receive_refused(&session).await;
                        close_scope_session(session).await;
                    }
                    // Login text cannot impersonate a bound trace principal.
                    let session = f.key_session(SCOPE_WRITER, &unbound, true).await;
                    f.receive_refused(&session).await;
                    close_scope_session(session).await;
                    f.start(false, false, "off").await;
                    let session = f.key_session("traces", &writer, true).await;
                    f.receive_refused(&session).await;
                    close_scope_session(session).await;
                    // Traces shadow follows the real Cedar decision for this account.
                    f.start(false, false, "shadow").await;
                    let session = f.key_session("traces", &writer, true).await;
                    f.receive_allowed(&session).await;
                    close_scope_session(session).await;
                    let session = f.key_session("traces", &nonwriter, true).await;
                    f.receive_refused(&session).await;
                    close_scope_session(session).await;
                }
                ScopeAuthCase::Deleted | ScopeAuthCase::Replaced => {
                    f.start(false, false, "enforce").await;
                    let session = f.key_session("traces", &writer, true).await;
                    f.receive_allowed(&session).await;
                    if matches!(case, ScopeAuthCase::Deleted) {
                        db.execute_raw(Statement::from_sql_and_values(DatabaseBackend::Postgres, "DELETE FROM ssh_keys WHERE id=$1", [writer.id.into()])).await.expect("delete authenticated source row");
                    } else {
                        let replacement = f.key(SCOPE_WRITER).await;
                        db.execute_raw(Statement::from_sql_and_values(DatabaseBackend::Postgres, "DELETE FROM ssh_keys WHERE id=$1", [replacement.id.into()])).await.expect("remove temporary replacement source id");
                        db.execute_raw(Statement::from_sql_and_values(DatabaseBackend::Postgres, "UPDATE ssh_keys SET ssh_key=$1, finger=$2, created_at=created_at + interval '1 second' WHERE id=$3", [replacement.public.into(), replacement.fingerprint.into(), writer.id.into()])).await.expect("replace same authenticated source id");
                    }
                    f.receive_refused(&session).await;
                    close_scope_session(session).await;
                    close_scope_session(f.key_session("traces", &writer, false).await).await;
                }
                ScopeAuthCase::Ambiguous => {
                    f.start(false, false, "enforce").await;
                    for username in [SCOPE_WRITER, SCOPE_NONWRITER] {
                        let live = f.key_session("traces", &writer, true).await;
                        f.next_key_id += 1;
                        let duplicate = f.next_key_id;
                        db.execute_raw(Statement::from_sql_and_values(DatabaseBackend::Postgres,
                            "INSERT INTO ssh_keys (id,username,title,ssh_key,finger,created_at) VALUES ($1,$2,$3,$4,$5,now())",
                            [duplicate.into(), username.into(), "MTR39 ambiguous source".into(), writer.public.clone().into(), writer.fingerprint.clone().into()],
                        )).await.expect("duplicate real fingerprint source row");
                        f.receive_refused(&live).await;
                        close_scope_session(live).await;
                        close_scope_session(f.key_session("traces", &writer, false).await).await;
                        db.execute_raw(Statement::from_sql_and_values(DatabaseBackend::Postgres, "DELETE FROM ssh_keys WHERE id=$1", [duplicate.into()])).await.expect("remove own ambiguous source row");
                    }
                    let session = f.key_session("traces", &writer, true).await;
                    f.receive_allowed(&session).await;
                    close_scope_session(session).await;
                }
                ScopeAuthCase::VerifiedKey => {
                    let unbound = f.key(SCOPE_WRITER).await;
                    f.start(false, false, "enforce").await;
                    let mut session = f.connect().await;
                    let offered = russh::keys::load_secret_key(&writer.path, None).expect("offered bound public key");
                    let wrong = std::sync::Arc::new(russh::keys::load_secret_key(&unbound.path, None).expect("different signing key"));
                    let mut signer = WrongScopeSigner { wrong: wrong.clone(), called: false };
                    let response = tokio::time::timeout(Duration::from_secs(10), session.authenticate_publickey_with("traces", offered.public_key().clone(), None, &mut signer)).await.expect("wrong-signature response deadline").expect("real wrong-signature response");
                    assert!(signer.called, "known public key must reach actual signature request");
                    assert!(!response.success(), "offered key without its signature must not authenticate");
                    // This is still the same unauthenticated transport. A valid
                    // different key must not inherit the previously offered A.
                    assert!(tokio::time::timeout(Duration::from_secs(10), session.authenticate_publickey("traces", russh::keys::PrivateKeyWithHashAlg::new(wrong, None))).await.expect("valid second-key deadline").expect("valid second-key response").success());
                    f.receive_refused(&session).await;
                    close_scope_session(session).await;
                    let session = f.key_session("traces", &writer, true).await;
                    f.receive_allowed(&session).await;
                    close_scope_session(session).await;
                }
            }
        }).catch_unwind().await;
        let cleanup = std::panic::catch_unwind(AssertUnwindSafe(|| {
            if let Some(fixture) = &mut fixture {
                fixture.stop();
            }
        }));
        let closed = db.close().await;
        drop(guard);
        if (result.is_err() || cleanup.is_err())
            && let Some(fixture) = fixture.take()
        {
            let logs = fixture.fixture.temp.keep();
            for name in ["process.out", "process.err"] {
                if let Ok(bytes) = fs::read(logs.join(name)) {
                    eprintln!(
                        "SSH scope fixture failure log retained: file={} sha256={}",
                        logs.join(name).display(),
                        hex::encode(Sha256::digest(bytes))
                    );
                }
            }
        }
        drop(fixture);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        if let Err(panic) = cleanup {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close scope auth pool before schema guard");
    }

    pub async fn reserved_login_rejects_none() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(Fixture::new(&db).await);
            let fixture = fixture.as_mut().expect("SSH none-auth fixture");
            let mut init = fixture.command(false, "trunk", "/third-party");
            init.args(["service", "init", "--yes"]);
            OwnedChild::spawn(&mut init).require_success().await;
            fixture.start_ssh(true, true).await;
            assert!(
                fixture.ssh_none_authenticated("git").await,
                "ordinary storage-only git login must retain anonymous authentication"
            );
            assert!(
                !fixture.ssh_none_authenticated("traces").await,
                "reserved SSH login traces accepted none authentication"
            );
        })
        .catch_unwind()
        .await;
        let cleanup = std::panic::catch_unwind(AssertUnwindSafe(|| {
            if let Some(fixture) = &mut fixture {
                fixture.stop();
            }
        }));
        let closed = db.close().await;
        drop(guard);
        if (result.is_err() || cleanup.is_err())
            && let Some(fixture) = fixture.take()
        {
            let logs = fixture.temp.keep();
            for name in ["process.out", "process.err"] {
                if let Ok(bytes) = fs::read(logs.join(name)) {
                    eprintln!(
                        "SSH none-auth fixture failure log retained: file={} sha256={}",
                        logs.join(name).display(),
                        hex::encode(Sha256::digest(bytes))
                    );
                }
            }
        }
        drop(fixture);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        if let Err(panic) = cleanup {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close SSH none-auth pool before database guard");
    }

    pub async fn run_ssh(receive: bool) {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(Fixture::new(&db).await);
            let fixture = fixture.as_mut().expect("SSH fixture");
            fixture.prepare(&db).await;
            fixture.seed_ssh(&db).await;
            fixture.start_ssh(false, false).await;
            let session = fixture.ssh_session(false).await;
            fixture.ssh_disabled(&db, &session, receive).await;
            fixture.ssh_ordinary(&db, &session).await;
            session
                .disconnect(russh::Disconnect::ByApplication, "fixture complete", "en")
                .await
                .expect("disconnect disabled SSH");
            fixture.ssh_enabled(&db, receive).await;
            fixture.ssh_storage_only(&db, receive).await;
        })
        .catch_unwind()
        .await;
        let cleanup = std::panic::catch_unwind(AssertUnwindSafe(|| {
            if let Some(fixture) = &mut fixture {
                fixture.stop();
            }
        }));
        let closed = db.close().await;
        drop(guard);
        if (result.is_err() || cleanup.is_err())
            && let Some(fixture) = fixture.take()
        {
            let logs = fixture.temp.keep();
            for name in ["process.out", "process.err"] {
                if let Ok(bytes) = fs::read(logs.join(name)) {
                    eprintln!(
                        "SSH fixture failure log retained: file={} sha256={}",
                        logs.join(name).display(),
                        hex::encode(Sha256::digest(bytes))
                    );
                }
            }
        }
        drop(fixture);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        if let Err(panic) = cleanup {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close SSH fixture pool before database guard");
    }

    async fn scalar(db: &sea_orm::DatabaseConnection, sql: &str) -> String {
        db.query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            sql.to_owned(),
        ))
        .await
        .expect("fixture scalar query")
        .expect("fixture scalar row")
        .try_get("", "value")
        .expect("fixture scalar value")
    }

    async fn snapshot(db: &sea_orm::DatabaseConnection) -> Snapshot {
        let txn = db
            .begin_with_config(
                Some(IsolationLevel::RepeatableRead),
                Some(AccessMode::ReadOnly),
            )
            .await
            .expect("begin business snapshot");
        let tables = txn
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
                    .to_owned(),
            ))
            .await
            .expect("list public business tables");
        let mut snapshot = BTreeMap::new();
        for row in tables {
            let table: String = row.try_get("", "tablename").expect("table name");
            let quoted = table.replace('"', "\"\"");
            let rows = txn.query_all_raw(Statement::from_string(DatabaseBackend::Postgres,
                format!("SELECT to_jsonb(t)::text AS row_data FROM public.\"{quoted}\" t ORDER BY to_jsonb(t)::text"))).await.expect("read business table rows");
            let values = rows
                .into_iter()
                .map(|row| row.try_get("", "row_data").expect("business row JSON"))
                .collect();
            snapshot.insert(table, values);
        }
        txn.commit().await.expect("finish business snapshot");
        snapshot
    }

    /// Wait for the background journal indexer to settle before asserting that
    /// subsequent read-only Git requests do not change business state.
    async fn wait_for_trace_indexed(db: &sea_orm::DatabaseConnection, stream_id: &str) {
        let deadline = Instant::now() + Duration::from_secs(60);
        loop {
            let total = scalar(db, &format!(
                "SELECT count(*)::text AS value FROM trace_ref_update WHERE stream_id = '{stream_id}'"
            ))
            .await;
            let pending = scalar(db, &format!(
                "SELECT count(*)::text AS value FROM trace_ref_update WHERE stream_id = '{stream_id}' AND state <> 'indexed'"
            ))
            .await;
            // An empty result can mean publication has not inserted the journal
            // yet. Waiting only for zero pending rows would then return early.
            if total != "0" && pending == "0" {
                break;
            }
            assert!(
                Instant::now() < deadline,
                "trace journal did not reach indexed before the read-only snapshot"
            );
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }

    fn unchanged(before: &Snapshot, after: &Snapshot) {
        assert_eq!(
            before.keys().collect::<Vec<_>>(),
            after.keys().collect::<Vec<_>>(),
            "business table inventory changed"
        );
        for (table, rows) in before {
            if after.get(table) != Some(rows) {
                let old = Sha256::digest(serde_json::to_vec(rows).expect("snapshot JSON"));
                let new = Sha256::digest(serde_json::to_vec(&after[table]).expect("snapshot JSON"));
                panic!(
                    "business state changed: table={table} before={} after={}",
                    hex::encode(old),
                    hex::encode(new)
                );
            }
        }
    }

    fn pkt(out: &mut Vec<u8>, line: &str) {
        out.extend_from_slice(format!("{:04x}", line.len() + 4).as_bytes());
        out.extend_from_slice(line.as_bytes());
    }

    struct Response {
        status: u16,
        headers: String,
        body: Vec<u8>,
    }

    impl Response {
        fn refused(&self, oid: &str) {
            assert_eq!(self.status, 404, "disabled traces request must be refused");
            assert!(
                !self
                    .headers
                    .to_ascii_lowercase()
                    .contains("www-authenticate:")
            );
            assert!(!self.body.windows(4).any(|w| w == b"PACK"));
            assert!(!self.body.windows(oid.len()).any(|w| w == oid.as_bytes()));
            assert!(!self.body.windows(SENTINEL.len()).any(|w| w == SENTINEL));
            assert!(
                !self
                    .body
                    .windows(b"refs/heads/main".len())
                    .any(|w| w == b"refs/heads/main")
            );
        }
    }

    async fn request(
        port: u16,
        endpoint: Endpoint,
        locator: &str,
        v2: bool,
        body: &[u8],
        encoding: Option<&str>,
        omit_body: bool,
    ) -> Response {
        let mut headers = Vec::new();
        if v2 {
            headers.push(("Git-Protocol", "version=2"));
        }
        if let Some(encoding) = encoding {
            headers.push(("Content-Encoding", encoding));
        }
        raw_request(
            port,
            endpoint.method(),
            &format!("{locator}{}", endpoint.suffix()),
            endpoint.content_type(),
            body,
            &headers,
            omit_body,
        )
        .await
    }

    fn lfs_batch(operation: &str) -> Vec<u8> {
        serde_json::to_vec(&serde_json::json!({
            "operation": operation, "transfers": ["basic"], "objects": [], "hash_algo": "sha256"
        }))
        .expect("LFS fixture JSON")
    }

    async fn raw_request(
        port: u16,
        method: &str,
        path: &str,
        content_type: Option<&str>,
        body: &[u8],
        extra_headers: &[(&str, &str)],
        omit_body: bool,
    ) -> Response {
        tokio::time::timeout(Duration::from_secs(60), async {
            let mut socket = tokio::net::TcpStream::connect(("127.0.0.1", port)).await.expect("connect raw HTTP fixture");
            let length = if omit_body { 4096 } else { body.len() };
            let mut headers = format!("{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nContent-Length: {length}\r\n");
            for (name, value) in extra_headers {
                headers.push_str(&format!("{name}: {value}\r\n"));
            }
            if let Some(content_type) = content_type {
                headers.push_str(&format!("Content-Type: {content_type}\r\n"));
            }
            headers.push_str("\r\n");
            socket.write_all(headers.as_bytes()).await.expect("write request headers");
            if !omit_body { socket.write_all(body).await.expect("write request body"); }
            let mut bytes = Vec::new();
            let header_end = loop {
                let mut chunk = [0u8; 1024];
                let n = socket.read(&mut chunk).await.expect("read HTTP response headers");
                assert_ne!(n, 0, "HTTP response ended before headers");
                bytes.extend_from_slice(&chunk[..n]);
                assert!(bytes.len() <= 64 * 1024, "bounded HTTP response headers");
                if let Some(position) = bytes.windows(4).position(|w| w == b"\r\n\r\n") { break position + 4; }
            };
            let headers = String::from_utf8(bytes[..header_end].to_vec()).expect("HTTP headers UTF8");
            let status = headers.split_whitespace().nth(1).expect("HTTP status").parse().expect("numeric status");
            let length: Option<usize> = headers.lines().find_map(|line| line.split_once(':').filter(|(name, _)| name.eq_ignore_ascii_case("content-length")).map(|(_, value)| value.trim().parse().expect("response length")));
            let mut body = bytes[header_end..].to_vec();
            if let Some(length) = length {
                assert!(length < 1024 * 1024, "bounded fixture response");
                while body.len() < length {
                    let mut chunk = [0u8; 4096];
                    let n = socket.read(&mut chunk).await.expect("read response body");
                    assert_ne!(n, 0, "truncated HTTP response body");
                    body.extend_from_slice(&chunk[..n]);
                }
                assert_eq!(body.len(), length);
            } else {
                let mut tail = Vec::new();
                socket.take(1024 * 1024).read_to_end(&mut tail).await.expect("read bounded response");
                body.extend_from_slice(&tail);
                assert!(body.len() < 1024 * 1024);
                if headers.to_ascii_lowercase().contains("transfer-encoding: chunked") {
                    let mut decoded = Vec::new();
                    let mut remaining = body.as_slice();
                    loop {
                        let end = remaining.windows(2).position(|w| w == b"\r\n").expect("chunk size line");
                        let size = usize::from_str_radix(std::str::from_utf8(&remaining[..end]).expect("chunk size").split(';').next().expect("size"), 16).expect("hex chunk size");
                        remaining = &remaining[end + 2..];
                        if size == 0 { break; }
                        assert!(remaining.len() >= size + 2, "complete chunk");
                        decoded.extend_from_slice(&remaining[..size]);
                        assert_eq!(&remaining[size..size + 2], b"\r\n");
                        remaining = &remaining[size + 2..];
                    }
                    body = decoded;
                }
            }
            Response { status, headers, body }
        }).await.expect("raw HTTP response deadline (body deliberately omitted when requested)")
    }

    fn http_git_commit(fixture: &Fixture, message: &str) -> String {
        // The working tree lives on a host path bind-mounted into the Docker Git
        // container, and a host write can lag behind `git add`. Retry staging
        // until the index actually differs from HEAD, otherwise `commit` sees a
        // clean tree and exits 1 with empty stderr (a fixture race, not product
        // behaviour).
        let mut staged = false;
        for _ in 0..40 {
            fixture.git(&["-C", "trace-source", "add", "."]);
            let probe = git_cli::git_cli_no_auth(
                fixture.shared.path(),
                &["-C", "trace-source", "diff", "--cached", "--quiet"],
            );
            if !probe.status.success() {
                staged = true;
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(100));
        }
        assert!(staged, "HTTP traces fixture could not stage the mutation");
        fixture.git(&[
            "-C",
            "trace-source",
            "-c",
            "user.name=HTTP Traces",
            "-c",
            "user.email=http@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message,
        ]);
        fixture.git_text(&["-C", "trace-source", "rev-parse", "HEAD"])
    }

    fn http_git_gzip(bytes: &[u8]) -> Vec<u8> {
        let zlib =
            git_internal::internal::object::utils::compress_zlib(bytes).expect("fixture deflate");
        assert!(
            zlib.len() >= 6 && zlib[1] & 0x20 == 0,
            "zlib without dictionary"
        );
        let mut gzip = vec![0x1f, 0x8b, 8, 0, 0, 0, 0, 0, 0, 255];
        gzip.extend_from_slice(&zlib[2..zlib.len() - 4]);
        let mut crc = u32::MAX;
        for byte in bytes {
            crc ^= u32::from(*byte);
            for _ in 0..8 {
                crc = (crc >> 1) ^ (0xedb8_8320u32 & 0u32.wrapping_sub(crc & 1));
            }
        }
        gzip.extend_from_slice(&(!crc).to_le_bytes());
        gzip.extend_from_slice(
            &u32::try_from(bytes.len())
                .expect("fixture length")
                .to_le_bytes(),
        );
        gzip
    }

    fn http_git_rejected_history(push: &std::process::Output) {
        assert!(
            !push.status.success(),
            "checkpoint history rewrite must reject the whole push"
        );
        assert!(
            String::from_utf8_lossy(&push.stderr).contains("The requested URL returned error: 409"),
            "history rejection must be the typed HTTP conflict: {}",
            String::from_utf8_lossy(&push.stderr)
        );
    }

    fn http_git_authenticated(
        fixture: &Fixture,
        token: &str,
        args: &[&str],
    ) -> std::process::Output {
        git_cli::git_cli(fixture.shared.path(), token, args)
    }

    async fn http_git_body(
        fixture: &Fixture,
        locator: &str,
        token: &str,
        v2: bool,
        body: &[u8],
    ) -> Response {
        let authorization = format!("Bearer {token}");
        let mut headers = vec![("Authorization", authorization.as_str())];
        if v2 {
            headers.push(("Git-Protocol", "version=2"));
        }
        raw_request(
            fixture.port,
            "POST",
            &format!("{locator}/git-upload-pack"),
            Endpoint::Upload.content_type(),
            body,
            &headers,
            false,
        )
        .await
    }

    fn http_git_unpack_response(body: &[u8], v2: bool) -> Vec<u8> {
        let prefix = if v2 {
            b"000dpackfile\n".as_slice()
        } else {
            b"0008NAK\n".as_slice()
        };
        assert!(
            body.starts_with(prefix),
            "standard acknowledgment/section header"
        );
        let mut rest = &body[prefix.len()..];
        if !v2 {
            return rest.to_vec();
        }
        let mut pack = Vec::new();
        while rest != b"0000" {
            assert!(rest.len() >= 5, "complete v2 band packet");
            let length =
                usize::from_str_radix(std::str::from_utf8(&rest[..4]).expect("band header"), 16)
                    .expect("band length");
            assert!((5..=65520).contains(&length) && length <= rest.len());
            assert_eq!(rest[4], 1, "only PACK band 1");
            pack.extend_from_slice(&rest[5..length]);
            rest = &rest[length..];
        }
        pack
    }

    async fn http_git_failed_stream(
        fixture: &Fixture,
        locator: &str,
        token: &str,
        tip: &str,
        first: &str,
    ) {
        use futures::StreamExt;

        let client = reqwest::Client::builder()
            .timeout(LIMIT)
            .build()
            .expect("stream failure client");
        for v2 in [false, true] {
            let mut command = Vec::new();
            if v2 {
                pkt(&mut command, "command=fetch\n");
                pkt(&mut command, "object-format=sha1\n");
                command.extend_from_slice(b"0001");
                pkt(&mut command, &format!("want {tip}\n"));
            } else {
                pkt(&mut command, &format!("want {tip} object-format=sha1\n"));
                command.extend_from_slice(b"0000");
            }
            pkt(&mut command, "done\n");
            if v2 {
                command.extend_from_slice(b"0000");
            }
            let response = client
                .post(git_cli::mega2_host_http_url(
                    fixture.port,
                    &format!("{locator}/git-upload-pack"),
                ))
                .bearer_auth(token)
                .header("Git-Protocol", if v2 { "version=2" } else { "version=0" })
                .header("Content-Type", "application/x-git-upload-pack-request")
                .body(command.clone())
                .send()
                .await
                .expect("fetch headers before reading its large body");
            assert_eq!(response.status(), reqwest::StatusCode::OK);
            let overloaded = http_git_body(fixture, locator, token, v2, &command).await;
            assert_eq!(
                overloaded.status, 503,
                "in-flight body retains the sole fetch permit"
            );
            let spools: Vec<_> = fs::read_dir(fixture.temp.path().join("owned-spool"))
                .expect("owned spools")
                .map(|entry| entry.expect("owned entry").path())
                .filter(|path| {
                    path.file_name()
                        .expect("name")
                        .to_string_lossy()
                        .starts_with("mega2-traces-fetch-")
                })
                .collect();
            assert_eq!(
                spools.len(),
                1,
                "exactly this response owns an unfinished spool"
            );
            let mut removed = 0;
            for entry in fs::read_dir(&spools[0]).expect("owned response objects") {
                let payload = entry.expect("object entry").path().join("payload");
                if payload.is_file() {
                    fs::remove_file(payload).expect("inject loss only in the owned response spool");
                    removed += 1;
                }
            }
            assert!(
                removed > 1,
                "fault injection removed response-owned object files"
            );
            let mut body = response.bytes_stream();
            let mut received = Vec::new();
            let mut failed = false;
            while let Some(chunk) = body.next().await {
                match chunk {
                    Ok(chunk) => received.extend_from_slice(&chunk),
                    Err(_) => {
                        failed = true;
                        break;
                    }
                }
            }
            assert!(
                failed,
                "source failure must abort HTTP body, not produce successful EOF"
            );
            drop(body);
            let prefix = if v2 {
                b"000dpackfile\n".as_slice()
            } else {
                b"0008NAK\n".as_slice()
            };
            assert!(received.starts_with(prefix));
            let mut rest = &received[prefix.len()..];
            let mut pack = Vec::new();
            if v2 {
                while rest.len() >= 4 {
                    let size = usize::from_str_radix(
                        std::str::from_utf8(&rest[..4]).expect("band header"),
                        16,
                    )
                    .expect("packet size");
                    assert_ne!(size, 0, "failed response must not emit a successful flush");
                    assert!((5..=65520).contains(&size));
                    if rest.len() < size {
                        break;
                    }
                    assert_eq!(rest[4], 1);
                    pack.extend_from_slice(&rest[5..size]);
                    rest = &rest[size..];
                }
            } else {
                pack.extend_from_slice(rest);
            }
            fs::write(fixture.shared.path().join("interrupted.pack"), pack)
                .expect("interrupted wire bytes");
            let index = git_cli::git_cli_no_auth(
                fixture.shared.path(),
                &["-C", "trace-source", "index-pack", "../interrupted.pack"],
            );
            assert!(
                !index.status.success(),
                "interrupted stream must not contain a valid complete PACK"
            );
            let deadline = Instant::now() + Duration::from_secs(30);
            while spools[0].exists() {
                assert!(
                    Instant::now() < deadline,
                    "failed response spool was not released"
                );
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            let mut probe = Vec::new();
            pkt(&mut probe, &format!("want {first} object-format=sha1\n"));
            probe.extend_from_slice(b"0000");
            pkt(&mut probe, "done\n");
            loop {
                let response = http_git_body(fixture, locator, token, false, &probe).await;
                if response.status == 200 {
                    assert!(http_git_unpack_response(&response.body, false).starts_with(b"PACK"));
                    break;
                }
                assert_eq!(response.status, 503);
                assert!(
                    Instant::now() < deadline,
                    "failed response permit was not released"
                );
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        }
    }

    async fn http_git_roundtrip_inner(
        fixture: &mut Fixture,
        db: &sea_orm::DatabaseConnection,
        kind: &str,
    ) {
        let mut init = fixture.command(false, "trunk", "/third-party");
        init.args(["service", "init", "--yes"]);
        OwnedChild::spawn(&mut init).require_success().await;
        let token = format!("mtr11-synthetic-{}", Uuid::new_v4());
        mega2_core::access_token::ActiveModel {
            id: Set(1001),
            username: Set("mega2".to_owned()),
            token: Set(token.clone()),
            created_at: Set(Utc::now().naive_utc()),
            ..Default::default()
        }
        .insert(db)
        .await
        .expect("seed fixture token using the existing async connection");
        let token_id = mega2_core::access_token::Entity::find()
            .filter(mega2_core::access_token::Column::Token.eq(&token))
            .one(db)
            .await
            .expect("seeded token")
            .expect("one token")
            .id;
        let principal = Uuid::new_v4().to_string();
        trace_principal::ActiveModel {
            id: Set(principal.clone()),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(db)
        .await
        .expect("principal fixture");
        trace_credential_binding::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal.clone()),
            namespace: Set("mono_account".to_owned()),
            credential_id: Set(format!("access-token:{token_id}")),
            created_at: Set(Utc::now().fixed_offset()),
            retired_at: Set(None),
        }
        .insert(db)
        .await
        .expect("credential fixture binding");
        fixture.traces_auth = true;
        fixture.start(true, "review", "/third-party").await;
        let locator = format!(
            "/.traces/by-path/{}/self/{}/{}/{kind}.git",
            URL_SAFE_NO_PAD.encode(b"/project"),
            URL_SAFE_NO_PAD.encode(b"http-source"),
            fixture.epoch
        );
        let unknown = format!("/.traces/by-scope/{}.git", Uuid::new_v4());
        let before = snapshot(db).await;
        for path in [&locator, &unknown] {
            for endpoint in [
                Endpoint::Discovery,
                Endpoint::ReceiveDiscovery,
                Endpoint::Upload,
                Endpoint::Receive,
            ] {
                let response = request(
                    fixture.port,
                    endpoint,
                    path,
                    false,
                    b"invalid PACK",
                    Some("gzip"),
                    true,
                )
                .await;
                assert_eq!(
                    response.status, 401,
                    "authenticate before body/decompression/lookup"
                );
                assert!(
                    response
                        .headers
                        .to_ascii_lowercase()
                        .contains("www-authenticate:")
                );
                assert!(response.body.is_empty());
            }
        }
        unchanged(&before, &snapshot(db).await);
        let authorization = format!("Bearer {token}");
        let headers = [("Authorization", authorization.as_str())];
        let unbound = format!("mtr11-unbound-{}", Uuid::new_v4());
        mega2_core::access_token::ActiveModel {
            id: Set(1002),
            username: Set("mega2".to_owned()),
            token: Set(unbound.clone()),
            created_at: Set(Utc::now().naive_utc()),
            ..Default::default()
        }
        .insert(db)
        .await
        .expect("seed unbound token using the existing async connection");
        let unbound_authorization = format!("Bearer {unbound}");
        let mut denied_bodies = Vec::new();
        for path in [&locator, &unknown] {
            let invalid = raw_request(
                fixture.port,
                "POST",
                &format!("{path}/git-receive-pack"),
                Endpoint::Receive.content_type(),
                b"",
                &[("Authorization", SYNTHETIC_BEARER)],
                true,
            )
            .await;
            assert_eq!(invalid.status, 401);
            assert!(
                invalid
                    .headers
                    .to_ascii_lowercase()
                    .contains("www-authenticate:")
            );
            let denied = raw_request(
                fixture.port,
                "GET",
                &format!("{path}/info/refs?service=git-upload-pack"),
                None,
                b"",
                &[("Authorization", unbound_authorization.as_str())],
                false,
            )
            .await;
            assert_eq!(denied.status, 404);
            denied_bodies.push(denied.body);
        }
        assert_eq!(
            denied_bodies[0], denied_bodies[1],
            "valid unbound credentials cannot distinguish scope existence"
        );
        let before = snapshot(db).await;
        let probe = raw_request(
            fixture.port,
            "POST",
            &format!("{locator}/git-receive-pack"),
            Endpoint::Receive.content_type(),
            b"0000",
            &headers,
            false,
        )
        .await;
        assert_eq!(probe.status, 200);
        assert!(probe.body.is_empty());
        unchanged(&before, &snapshot(db).await);

        fixture.git(&[
            "init",
            "--initial-branch=main",
            &format!("--object-format={kind}"),
            "trace-source",
        ]);
        fixture.git(&["-C", "trace-source", "config", "pack.window", "0"]);
        fixture.git(&["-C", "trace-source", "config", "gc.auto", "0"]);
        let checkpoint = fixture.shared.path().join("trace-source/checkpoint/ab/cd");
        fs::create_dir_all(&checkpoint).expect("checkpoint fixture");
        let metadata = b"{\"schema_version\":2}\n";
        fs::write(checkpoint.join("metadata.json"), metadata).expect("checkpoint metadata");
        fs::write(checkpoint.join("raw.bin"), b"raw\0bytes\xff\n").expect("non-text raw blob");
        let first = http_git_commit(fixture, "first checkpoint");
        let url = git_cli::mega2_http_url(fixture.port, &locator);
        let push = http_git_authenticated(
            fixture,
            &token,
            &[
                "-C",
                "trace-source",
                "-c",
                "protocol.version=0",
                "push",
                &url,
                "HEAD:refs/libra/traces",
            ],
        );
        assert!(
            push.status.success(),
            "standard Git first push: {}",
            String::from_utf8_lossy(&push.stderr)
        );
        let stream = trace_stream::Entity::find()
            .filter(trace_stream::Column::EpochId.eq(&fixture.epoch))
            .one(db)
            .await
            .expect("new stream")
            .expect("first push created scope");
        assert_eq!(stream.tip_oid.as_deref(), Some(first.as_str()));
        assert_eq!(stream.hash_kind, kind);
        wait_for_trace_indexed(db, &stream.id).await;
        let by_scope = format!("/.traces/by-scope/{}.git", stream.id);
        let outsider = Uuid::new_v4().to_string();
        trace_principal::ActiveModel {
            id: Set(outsider.clone()),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(db)
        .await
        .expect("different bound principal");
        trace_credential_binding::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(outsider),
            namespace: Set("mono_account".to_owned()),
            credential_id: Set("access-token:1002".to_owned()),
            created_at: Set(Utc::now().fixed_offset()),
            retired_at: Set(None),
        }
        .insert(db)
        .await
        .expect("bind outsider token");
        let before = snapshot(db).await;
        for endpoint in [Endpoint::ReceiveDiscovery, Endpoint::Receive] {
            let mut bodies = Vec::new();
            for path in [&by_scope, &unknown] {
                let denied = raw_request(
                    fixture.port,
                    endpoint.method(),
                    &format!("{path}{}", endpoint.suffix()),
                    endpoint.content_type(),
                    b"",
                    &[("Authorization", unbound_authorization.as_str())],
                    true,
                )
                .await;
                assert_eq!(
                    denied.status, 404,
                    "non-owner writes are denied before reading the body"
                );
                bodies.push(denied.body);
            }
            assert_eq!(
                bodies[0], bodies[1],
                "unauthorized existing scope is indistinguishable from unknown"
            );
        }
        let mut fetch_command = Vec::new();
        pkt(
            &mut fetch_command,
            &format!("want {first} object-format={kind}\n"),
        );
        fetch_command.extend_from_slice(b"0000");
        pkt(&mut fetch_command, "done\n");
        let plain = http_git_body(fixture, &by_scope, &token, false, &fetch_command).await;
        assert_eq!(plain.status, 200);
        let shared_read = raw_request(
            fixture.port,
            "GET",
            &format!("{by_scope}/info/refs?service=git-upload-pack"),
            None,
            b"",
            &[("Authorization", unbound_authorization.as_str())],
            false,
        )
        .await;
        assert_eq!(
            shared_read.status, 200,
            "project read permission includes another principal's active traces"
        );
        assert!(
            shared_read
                .body
                .windows(first.len())
                .any(|part| part == first.as_bytes())
        );
        let shared_fetch = http_git_body(fixture, &by_scope, &unbound, false, &fetch_command).await;
        assert_eq!(shared_fetch.status, 200);
        assert_eq!(
            shared_fetch.body, plain.body,
            "project-authorized readers receive the same raw objects"
        );
        let compressed = raw_request(
            fixture.port,
            "POST",
            &format!("{by_scope}/git-upload-pack"),
            Endpoint::Upload.content_type(),
            &http_git_gzip(&fetch_command),
            &[
                ("Authorization", authorization.as_str()),
                ("Content-Encoding", "gzip"),
            ],
            false,
        )
        .await;
        assert_eq!(compressed.status, 200, "authenticated gzip fetch");
        assert_eq!(
            compressed.body, plain.body,
            "gzip and identity preserve exact PACK bytes"
        );
        let mut random = vec![0; 64 * 1024];
        let mut state = 0x4ca1_a784_5633_4acdu64;
        for byte in &mut random {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            *byte = state as u8;
        }
        let encoded_overflow = http_git_gzip(&random);
        assert!(encoded_overflow.len() > 64 * 1024 && random.len() == 64 * 1024);
        let decoded_overflow = http_git_gzip(&vec![b'x'; 64 * 1024 + 1]);
        assert!(decoded_overflow.len() < 64 * 1024);
        for (endpoint, encoding, body, status, code) in [
            (
                Endpoint::Upload,
                "br",
                fetch_command.clone(),
                400,
                "invalid_parameter",
            ),
            (
                Endpoint::Upload,
                "gzip",
                b"malformed gzip".to_vec(),
                400,
                "invalid_parameter",
            ),
            (
                Endpoint::Upload,
                "gzip",
                encoded_overflow,
                413,
                "response_budget",
            ),
            (
                Endpoint::Upload,
                "gzip",
                decoded_overflow,
                413,
                "response_budget",
            ),
            (
                Endpoint::Upload,
                "identity",
                vec![b'x'; 64 * 1024 + 1],
                413,
                "response_budget",
            ),
            (
                Endpoint::Receive,
                "gzip",
                http_git_gzip(b"0000"),
                400,
                "invalid_parameter",
            ),
        ] {
            let response = raw_request(
                fixture.port,
                "POST",
                &format!("{by_scope}{}", endpoint.suffix()),
                endpoint.content_type(),
                &body,
                &[
                    ("Authorization", authorization.as_str()),
                    ("Content-Encoding", encoding),
                ],
                false,
            )
            .await;
            assert_eq!(
                response.status, status,
                "encoding {encoding}, expected {code}"
            );
            assert!(
                response
                    .body
                    .windows(code.len())
                    .any(|part| part == code.as_bytes())
            );
        }
        unchanged(&before, &snapshot(db).await);
        for (index, path) in [&locator, &by_scope].into_iter().enumerate() {
            for version in ["0", "2"] {
                let remote = git_cli::mega2_http_url(fixture.port, path);
                let refs = http_git_authenticated(
                    fixture,
                    &token,
                    &[
                        "-c",
                        &format!("protocol.version={version}"),
                        "ls-remote",
                        &remote,
                    ],
                );
                assert!(
                    refs.status.success(),
                    "ls-remote: {}",
                    String::from_utf8_lossy(&refs.stderr)
                );
                assert_eq!(
                    String::from_utf8(refs.stdout).expect("refs"),
                    format!("{first}\trefs/libra/traces\n")
                );
                let destination = format!("fetch-{index}-{version}");
                fixture.git(&["init", &format!("--object-format={kind}"), &destination]);
                let fetch = http_git_authenticated(
                    fixture,
                    &token,
                    &[
                        "-C",
                        &destination,
                        "-c",
                        &format!("protocol.version={version}"),
                        "fetch",
                        "--no-tags",
                        &remote,
                        "refs/libra/traces:refs/libra/traces",
                    ],
                );
                assert!(
                    fetch.status.success(),
                    "standard Git fetch: {}",
                    String::from_utf8_lossy(&fetch.stderr)
                );
                assert_eq!(
                    fixture.git_text(&["-C", &destination, "rev-parse", "refs/libra/traces"]),
                    first
                );
            }
        }
        for v2 in [false, true] {
            let mut command = Vec::new();
            if v2 {
                pkt(&mut command, "command=fetch\n");
                pkt(&mut command, &format!("object-format={kind}\n"));
                command.extend_from_slice(b"0001");
                for option in ["thin-pack", "ofs-delta", "no-progress", "include-tag"] {
                    pkt(&mut command, &format!("{option}\n"));
                }
                pkt(&mut command, &format!("want {first}\n"));
            } else if kind == "sha256" {
                pkt(&mut command, &format!("want {first}\n"));
                command.extend_from_slice(b"0000");
            } else {
                pkt(
                    &mut command,
                    &format!("want {first} object-format={kind}\n"),
                );
                command.extend_from_slice(b"0000");
            }
            pkt(&mut command, "done\n");
            if v2 {
                command.extend_from_slice(b"0000");
            }
            let response = http_git_body(fixture, &by_scope, &token, v2, &command).await;
            assert_eq!(response.status, 200);
            let pack = http_git_unpack_response(&response.body, v2);
            assert_eq!(&pack[..8], b"PACK\0\0\0\x02");
            let trailer = if kind == "sha1" { 20 } else { 32 };
            let payload = &pack[..pack.len() - trailer];
            let digest = if kind == "sha1" {
                sha1::Sha1::digest(payload).to_vec()
            } else {
                Sha256::digest(payload).to_vec()
            };
            assert_eq!(
                digest,
                pack[pack.len() - trailer..],
                "independent PACK checksum"
            );
            let dir = format!("raw-{v2}");
            fixture.git(&["init", &format!("--object-format={kind}"), &dir]);
            let pack_path = format!("{dir}/.git/objects/pack/http.pack");
            fs::write(fixture.shared.path().join(&pack_path), pack).expect("raw PACK oracle input");
            fixture.git(&["-C", &dir, "index-pack", ".git/objects/pack/http.pack"]);
            let oids = fixture.git_text(&["-C", "trace-source", "rev-list", "--objects", "--all"]);
            for line in oids.lines() {
                let oid = line.split_whitespace().next().expect("OID");
                let object_type = fixture.git_text(&["-C", "trace-source", "cat-file", "-t", oid]);
                assert_eq!(
                    fixture.git(&["-C", &dir, "cat-file", &object_type, oid]),
                    fixture.git(&["-C", "trace-source", "cat-file", &object_type, oid]),
                    "raw object {oid}"
                );
            }
            let denied_oid = "f".repeat(first.len());
            let denied = String::from_utf8(command)
                .expect("command text")
                .replace(&first, &denied_oid);
            let denied = http_git_body(fixture, &by_scope, &token, v2, denied.as_bytes()).await;
            assert_eq!(denied.status, 404, "unpublished want denied");
            assert!(!denied.body.windows(4).any(|part| part == b"PACK"));
        }

        if kind == "sha256" {
            let before_invalid = snapshot(db).await;
            for capability in [
                "object-format=sha1",
                "object-format=sha256 object-format=sha256",
                "server-option=unknown",
            ] {
                let mut command = Vec::new();
                pkt(&mut command, &format!("want {first} {capability}\n"));
                command.extend_from_slice(b"0000");
                pkt(&mut command, "done\n");
                let rejected = http_git_body(fixture, &by_scope, &token, false, &command).await;
                assert_eq!(rejected.status, 400, "v0 capability {capability}");
                assert!(
                    rejected
                        .body
                        .windows(17)
                        .any(|part| part == b"invalid_parameter")
                );
            }
            let mut short_oid = Vec::new();
            pkt(&mut short_oid, &format!("want {}\n", &first[..40]));
            short_oid.extend_from_slice(b"0000");
            pkt(&mut short_oid, "done\n");
            let rejected = http_git_body(fixture, &by_scope, &token, false, &short_oid).await;
            assert_eq!(rejected.status, 400, "v0 SHA-256 OID width");
            assert!(
                rejected
                    .body
                    .windows(17)
                    .any(|part| part == b"invalid_parameter")
            );

            let mut v2_missing_format = Vec::new();
            pkt(&mut v2_missing_format, "command=fetch\n");
            v2_missing_format.extend_from_slice(b"0001");
            pkt(&mut v2_missing_format, &format!("want {first}\n"));
            pkt(&mut v2_missing_format, "done\n");
            v2_missing_format.extend_from_slice(b"0000");
            let rejected =
                http_git_body(fixture, &by_scope, &token, true, &v2_missing_format).await;
            assert_eq!(rejected.status, 400, "v2 SHA-256 format remains required");
            assert!(
                rejected
                    .body
                    .windows(17)
                    .any(|part| part == b"invalid_parameter")
            );

            let mut receive_missing_format = Vec::new();
            pkt(
                &mut receive_missing_format,
                &format!("{first} {first} refs/libra/traces\0report-status\n"),
            );
            receive_missing_format.extend_from_slice(b"0000");
            let rejected = raw_request(
                fixture.port,
                "POST",
                &format!("{by_scope}/git-receive-pack"),
                Endpoint::Receive.content_type(),
                &receive_missing_format,
                &headers,
                false,
            )
            .await;
            assert_eq!(
                rejected.status, 400,
                "receive SHA-256 format remains required"
            );
            assert!(
                rejected
                    .body
                    .windows(17)
                    .any(|part| part == b"invalid_parameter")
            );
            unchanged(&before_invalid, &snapshot(db).await);
        }

        let second_checkpoint = fixture.shared.path().join("trace-source/checkpoint/ef/01");
        fs::create_dir_all(&second_checkpoint).expect("second checkpoint");
        fs::write(second_checkpoint.join("metadata.json"), metadata).expect("second metadata");
        let second = http_git_commit(fixture, "preserve and append checkpoint");
        let by_scope_url = git_cli::mega2_http_url(fixture.port, &by_scope);
        let push = http_git_authenticated(
            fixture,
            &token,
            &[
                "-C",
                "trace-source",
                "push",
                &by_scope_url,
                "HEAD:refs/libra/traces",
            ],
        );
        assert!(
            push.status.success(),
            "second push: {}",
            String::from_utf8_lossy(&push.stderr)
        );
        assert_eq!(
            trace_stream::Entity::find_by_id(&stream.id)
                .one(db)
                .await
                .expect("stream")
                .expect("scope")
                .tip_oid
                .as_deref(),
            Some(second.as_str())
        );
        wait_for_trace_indexed(db, &stream.id).await;
        let second = if kind == "sha1" {
            #[cfg(target_os = "linux")]
            {
                let maximum = |name: &str| -> usize {
                    fs::read_to_string(format!("/proc/sys/net/ipv4/{name}"))
                        .expect("socket buffer qualification")
                        .split_whitespace()
                        .last()
                        .expect("maximum socket buffer")
                        .parse()
                        .expect("numeric buffer size")
                };
                assert!(
                    maximum("tcp_rmem") + maximum("tcp_wmem") + 8 * 1024 * 1024 < 64 * 1024 * 1024,
                    "64MiB fixture must exceed qualified socket buffers plus application buffering"
                );
            }
            let mut state = 0x1234_5678_9abc_def0u64;
            for index in 0..128 {
                let mut bytes = vec![0; 512 * 1024];
                for byte in &mut bytes {
                    state ^= state << 13;
                    state ^= state >> 7;
                    state ^= state << 17;
                    *byte = state as u8;
                }
                fs::write(
                    fixture
                        .shared
                        .path()
                        .join(format!("trace-source/stream-{index:02}.bin")),
                    bytes,
                )
                .expect("backpressure fixture");
            }
            let large_tip = http_git_commit(fixture, "large pull-driven stream fixture");
            let push = http_git_authenticated(
                fixture,
                &token,
                &["-C", "trace-source", "push", &url, "HEAD:refs/libra/traces"],
            );
            assert!(
                push.status.success(),
                "large stream fixture push: {}",
                String::from_utf8_lossy(&push.stderr)
            );
            wait_for_trace_indexed(db, &stream.id).await;
            let before = snapshot(db).await;
            http_git_failed_stream(fixture, &by_scope, &token, &large_tip, &first).await;
            unchanged(&before, &snapshot(db).await);
            large_tip
        } else {
            second
        };
        let before = snapshot(db).await;
        fs::write(
            checkpoint.join("metadata.json"),
            b"{\"schema_version\":2,\"mutation\":true}\n",
        )
        .expect("intermediate mutation");
        http_git_commit(fixture, "mutate existing checkpoint");
        fs::write(checkpoint.join("metadata.json"), metadata).expect("restore final bytes");
        http_git_commit(fixture, "restore checkpoint at final tip");
        let push = http_git_authenticated(
            fixture,
            &token,
            &["-C", "trace-source", "push", &url, "HEAD:refs/libra/traces"],
        );
        http_git_rejected_history(&push);
        unchanged(&before, &snapshot(db).await);

        for (new_checkpoint, remove) in [(false, true), (true, false), (true, true)] {
            fixture.git(&["-C", "trace-source", "switch", "--detach", &second]);
            let leaf = if new_checkpoint {
                fixture.shared.path().join("trace-source/checkpoint/aa/bb")
            } else {
                checkpoint.clone()
            };
            if new_checkpoint {
                fs::create_dir_all(&leaf).expect("new checkpoint in same push");
                fs::write(leaf.join("metadata.json"), metadata).expect("same-push metadata");
                http_git_commit(fixture, "introduce checkpoint in batch");
            }
            let original = fs::read(leaf.join("metadata.json")).expect("original metadata");
            if remove {
                fs::remove_file(leaf.join("metadata.json")).expect("intermediate removal");
            } else {
                fs::write(
                    leaf.join("metadata.json"),
                    b"{\"schema_version\":2,\"mutation\":true}",
                )
                .expect("intermediate edit");
            }
            http_git_commit(fixture, "intermediate checkpoint change");
            fs::create_dir_all(&leaf).expect("restore checkpoint directory");
            fs::write(leaf.join("metadata.json"), &original).expect("restore checkpoint metadata");
            http_git_commit(fixture, "restore final checkpoint bytes");
            let push = http_git_authenticated(
                fixture,
                &token,
                &["-C", "trace-source", "push", &url, "HEAD:refs/libra/traces"],
            );
            http_git_rejected_history(&push);
            unchanged(&before, &snapshot(db).await);
        }

        fixture.git(&["-C", "trace-source", "switch", "--detach", &second]);
        let repeated = b"standard Git delta candidate payload\n".repeat(4096);
        fs::write(
            fixture.shared.path().join("trace-source/delta-a.bin"),
            &repeated,
        )
        .expect("delta base");
        let mut similar = repeated.clone();
        similar[1024] ^= 1;
        fs::write(
            fixture.shared.path().join("trace-source/delta-b.bin"),
            &similar,
        )
        .expect("delta target");
        let delta_tip = http_git_commit(fixture, "default delta negative fixture");
        fs::write(
            fixture
                .shared
                .path()
                .join("trace-source/.git/mtr11-pack-revisions"),
            format!("{delta_tip}\n^{second}\n"),
        )
        .expect("pack only new objects relative to the published tip");
        let pack_alias = "alias.mtr11-pack=!git pack-objects --stdout --revs --no-reuse-delta --no-reuse-object < .git/mtr11-pack-revisions";
        fixture.git(&["-C", "trace-source", "config", "--unset", "pack.window"]);
        let delta_pack = fixture.git(&["-C", "trace-source", "-c", pack_alias, "mtr11-pack"]);
        assert!(
            delta_pack.len() < 512 * 1024,
            "early delta rejection must not block a large request writer"
        );
        fixture.git(&["-C", "trace-source", "config", "pack.window", "0"]);
        fs::write(fixture.shared.path().join("delta.pack"), &delta_pack)
            .expect("actual Git delta PACK");
        fixture.git(&["-C", "trace-source", "index-pack", "../delta.pack"]);
        let inspected =
            fixture.git_text(&["-C", "trace-source", "verify-pack", "-v", "../delta.idx"]);
        assert!(
            inspected.lines().any(|line| {
                let columns: Vec<_> = line.split_whitespace().collect();
                columns.len() == 7
                    && columns[0].len() == first.len()
                    && columns[5].parse::<u32>().is_ok_and(|depth| depth > 0)
            }),
            "negative fixture must actually contain a delta"
        );
        let mut receive = Vec::new();
        pkt(
            &mut receive,
            &format!(
                "{second} {delta_tip} refs/libra/traces\0report-status object-format={kind}\n"
            ),
        );
        receive.extend_from_slice(b"0000");
        receive.extend_from_slice(&delta_pack);
        let rejected = raw_request(
            fixture.port,
            "POST",
            &format!("{locator}/git-receive-pack"),
            Endpoint::Receive.content_type(),
            &receive,
            &headers,
            false,
        )
        .await;
        assert_eq!(
            rejected.status, 400,
            "PackError::Delta retains the existing InvalidParameter mapping"
        );
        assert!(
            rejected
                .body
                .windows(b"invalid_parameter".len())
                .any(|bytes| bytes == b"invalid_parameter")
        );
        unchanged(&before, &snapshot(db).await);

        let pack = fixture.git(&["-C", "trace-source", "-c", pack_alias, "mtr11-pack"]);
        let mut receive = Vec::new();
        pkt(
            &mut receive,
            &format!(
                "{second} {delta_tip} refs/libra/traces\0report-status object-format={kind}\n"
            ),
        );
        receive.extend_from_slice(b"0000");
        receive.extend_from_slice(&pack);
        let mut socket = tokio::time::timeout(Duration::from_secs(10), async {
            let mut socket = tokio::net::TcpStream::connect(("127.0.0.1", fixture.port)).await.expect("stalled receive connection");
            let head = format!("POST {locator}/git-receive-pack HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nConnection: close\r\nAuthorization: Bearer {token}\r\nContent-Type: application/x-git-receive-pack-request\r\nContent-Length: {}\r\nExpect: 100-continue\r\n\r\n", fixture.port, receive.len());
            socket.write_all(head.as_bytes()).await.expect("stalled receive headers");
            let mut interim = Vec::new();
            while !interim.ends_with(b"\r\n\r\n") {
                interim.push(socket.read_u8().await.expect("continue after authenticated body poll"));
                assert!(interim.len() < 64 * 1024, "bounded interim response");
            }
            assert_eq!(interim, b"HTTP/1.1 100 Continue\r\n\r\n", "body polling follows authentication and capacity acquisition");
            socket
        }).await.expect("authenticated receive barrier deadline");
        let probe = raw_request(
            fixture.port,
            "POST",
            &format!("{locator}/git-receive-pack"),
            Endpoint::Receive.content_type(),
            b"0000",
            &headers,
            false,
        )
        .await;
        assert_eq!(
            probe.status, 503,
            "one probe after the stalled receive owns its permit"
        );
        let mut fetch = Vec::new();
        pkt(&mut fetch, &format!("want {first} object-format={kind}\n"));
        fetch.extend_from_slice(b"0000");
        pkt(&mut fetch, "done\n");
        let response = http_git_body(fixture, &by_scope, &token, false, &fetch).await;
        assert_eq!(
            response.status, 200,
            "fetch capacity is independent of a stalled receive"
        );
        assert!(http_git_unpack_response(&response.body, false).starts_with(b"PACK"));
        mega2_core::access_token::Entity::delete_by_id(token_id)
            .exec(db)
            .await
            .expect("revoke after authorization");
        let revoked_state = snapshot(db).await;
        let response = tokio::time::timeout(LIMIT, async {
            socket
                .write_all(&receive)
                .await
                .expect("supply previously authorized request body");
            let mut response = Vec::new();
            socket
                .take(64 * 1024)
                .read_to_end(&mut response)
                .await
                .expect("revoked receive response");
            assert!(response.len() < 64 * 1024);
            response
        })
        .await
        .expect("revoked receive deadline");
        assert!(
            response.starts_with(b"HTTP/1.1 404 "),
            "publication rechecks the live token witness"
        );
        assert!(
            response
                .windows(b"unknown_scope".len())
                .any(|part| part == b"unknown_scope")
        );
        assert!(
            !response
                .windows(b"unpack ok".len())
                .any(|part| part == b"unpack ok")
        );
        unchanged(&revoked_state, &snapshot(db).await);

        fixture.stop();
        let static_token = format!("mtr11-static-{}", Uuid::new_v4());
        let config_path = fixture.temp.path().join("config.toml");
        let config = fs::read_to_string(&config_path).expect("fixture config");
        fs::write(&config_path, format!("{config}\n[[git.push_tokens]]\nname = \"mtr11-static\"\ntoken = \"{static_token}\"\npaths = [\"/project\"]\n")).expect("static token fixture config");
        trace_credential_binding::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal),
            namespace: Set("static_push_token".to_owned()),
            credential_id: Set("mtr11-static".to_owned()),
            created_at: Set(Utc::now().fixed_offset()),
            retired_at: Set(None),
        }
        .insert(db)
        .await
        .expect("bind configured static credential to same principal");
        fixture.static_auth = true;
        fixture.start(true, "trunk", "/third-party").await;
        let remote = git_cli::mega2_http_url(fixture.port, &by_scope);
        let push = http_git_authenticated(
            fixture,
            &static_token,
            &[
                "-C",
                "trace-source",
                "push",
                &remote,
                "HEAD:refs/libra/traces",
            ],
        );
        assert!(
            push.status.success(),
            "static credential by-scope update: {}",
            String::from_utf8_lossy(&push.stderr)
        );
        assert_eq!(
            trace_stream::Entity::find_by_id(&stream.id)
                .one(db)
                .await
                .expect("static push stream")
                .expect("scope")
                .tip_oid
                .as_deref(),
            Some(delta_tip.as_str())
        );
        let refs = http_git_authenticated(fixture, &static_token, &["ls-remote", &remote]);
        assert!(refs.status.success());
        assert_eq!(
            String::from_utf8(refs.stdout).expect("static refs"),
            format!("{delta_tip}\trefs/libra/traces\n")
        );
    }

    type BootstrapIndex = (BTreeSet<(String, String)>, BTreeMap<String, String>);

    fn bootstrap_git_index(fixture: &Fixture) -> BootstrapIndex {
        let listing = fixture.git_text(&[
            "-C",
            "bootstrap-index-oracle",
            "ls-tree",
            "-r",
            "-t",
            "HEAD",
        ]);
        let mut children: BTreeMap<String, Vec<(String, String, String)>> = BTreeMap::new();
        for line in listing.lines() {
            let (header, path) = line.split_once('\t').expect("Git tree record");
            let fields: Vec<_> = header.split_whitespace().collect();
            assert_eq!(fields.len(), 3);
            let parent = path.rsplit_once('/').map_or("", |(parent, _)| parent);
            children.entry(parent.to_owned()).or_default().push((
                fields[1].to_owned(),
                fields[2].to_owned(),
                path.to_owned(),
            ));
        }
        let mut stack = vec![String::new()];
        let mut paths = BTreeSet::new();
        let mut legacy = BTreeMap::new();
        while let Some(parent) = stack.pop() {
            for (kind, oid, path) in children.get(&parent).into_iter().flatten() {
                if kind == "tree" {
                    stack.push(path.clone());
                } else {
                    assert_eq!(kind, "blob");
                    let absolute = format!("/{path}");
                    paths.insert((oid.clone(), absolute.clone()));
                    legacy.insert(oid.clone(), absolute);
                }
            }
        }
        assert!(!paths.is_empty(), "Git oracle must contain real root blobs");
        (paths, legacy)
    }

    async fn bootstrap_index_matches(
        db: &sea_orm::DatabaseConnection,
        expected: &BootstrapIndex,
    ) -> bool {
        let paths: BTreeSet<(String, String)> = db
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT blob_id, path FROM blob_paths",
            ))
            .await
            .expect("controlled index rows")
            .into_iter()
            .map(|row| {
                (
                    row.try_get("", "blob_id")
                        .expect("controlled blob identity"),
                    row.try_get("", "path").expect("controlled blob path"),
                )
            })
            .collect();
        let legacy: BTreeMap<String, String> = db
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT blob_id, file_path FROM mega_blob",
            ))
            .await
            .expect("controlled legacy rows")
            .into_iter()
            .map(|row| {
                (
                    row.try_get("", "blob_id")
                        .expect("controlled legacy identity"),
                    row.try_get("", "file_path")
                        .expect("controlled legacy path"),
                )
            })
            .collect();
        paths == expected.0
            && expected
                .1
                .iter()
                .all(|(oid, path)| legacy.get(oid) == Some(path))
    }

    pub async fn bootstrap_index_readiness(case: &str) {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = Fixture::new(&db).await;
        let mut lock = None;
        let result = AssertUnwindSafe(async {
            if case == "shared" {
                fixture.prepare(&db).await;
            } else {
                let mut init = fixture.command(false, "trunk", "/third-party");
                init.args(["service", "init", "--yes"]);
                OwnedChild::spawn(&mut init).require_success().await;
                fixture.start(true, "trunk", "/third-party").await;
            }
            fixture.git(&[
                "clone",
                &git_cli::mega2_http_url(fixture.port, "/"),
                "bootstrap-index-oracle",
            ]);
            let expected = bootstrap_git_index(&fixture);
            let setup_deadline = Instant::now() + LIMIT;
            while !bootstrap_index_matches(&db, &expected).await {
                assert!(Instant::now() < setup_deadline, "initial oracle setup deadline");
                tokio::time::sleep(Duration::from_millis(25)).await;
            }
            fixture.stop();
            let (table, mutation, writer_pattern) = match case {
                "empty" => (
                    "blob_paths",
                    "DELETE FROM blob_paths",
                    "%INSERT INTO blob_paths%",
                ),
                "wrong" => (
                    "blob_paths",
                    "UPDATE blob_paths SET path='/fix23-wrong'||path",
                    "%INSERT INTO blob_paths%",
                ),
                "shared" => {
                    let mut appearances = BTreeMap::new();
                    for (oid, _) in &expected.0 {
                        *appearances.entry(oid).or_insert(0) += 1;
                    }
                    assert!(
                        appearances.values().any(|count| *count > 1),
                        "shared-blob case must contain actual multiple paths"
                    );
                    (
                        "mega_blob",
                        "UPDATE mega_blob SET file_path='/fix23-stale/'||blob_id",
                        "%UPDATE%mega_blob%",
                    )
                }
                _ => panic!("unknown bootstrap index case"),
            };
            db.execute_raw(Statement::from_string(DatabaseBackend::Postgres, mutation))
                .await
                .expect("seed controlled incomplete index");
            let count: usize = scalar(&db, "SELECT count(*)::text AS value FROM blob_paths")
                .await
                .parse()
                .expect("controlled index count");
            assert_eq!(count, if case == "empty" { 0 } else { expected.0.len() });
            assert!(!bootstrap_index_matches(&db, &expected).await);

            lock = Some(db.begin().await.expect("index blocker transaction"));
            let txn = lock.as_ref().expect("held index blocker");
            let lock_timeout: String = txn
                .query_one_raw(Statement::from_string(DatabaseBackend::Postgres, "SHOW lock_timeout"))
                .await
                .expect("read lock timeout")
                .expect("lock timeout row")
                .try_get("", "lock_timeout")
                .expect("lock timeout setting");
            assert_eq!(lock_timeout, "0");
            let locker: i32 = txn
                .query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT pg_backend_pid() AS pid",
                ))
                .await
                .expect("blocker backend")
                .expect("blocker row")
                .try_get("", "pid")
                .expect("blocker pid");
            txn.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("LOCK TABLE {table} IN SHARE MODE"),
            ))
            .await
            .expect("hold read-compatible index blocker");
            let log = fixture.temp.path().join("process.out");
            let offset = fs::read(&log).expect("prior service log").len();
            let premature = tokio::time::timeout(LIMIT, async {
                let mut start = Box::pin(fixture.start(true, "trunk", "/third-party"));
                let mut witness = Box::pin(async {
                    let client = reqwest::Client::builder()
                        .timeout(Duration::from_secs(2))
                        .build()
                        .expect("controlled listener client");
                    loop {
                        let blocked: bool = db
                            .query_one_raw(Statement::from_sql_and_values(
                                DatabaseBackend::Postgres,
                                "SELECT EXISTS (SELECT 1 FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid WHERE a.datname=current_database() AND l.relation=$1::regclass AND NOT l.granted AND l.mode='RowExclusiveLock' AND $2=ANY(pg_blocking_pids(a.pid)) AND a.query LIKE $3) AS blocked",
                                [table.into(), locker.into(), writer_pattern.into()],
                            ))
                            .await
                            .expect("observe actual blocked index writer")
                            .expect("blocked writer row")
                            .try_get("", "blocked")
                            .expect("blocked writer boolean");
                        let bytes = fs::read(&log).expect("controlled service log");
                        let lines = String::from_utf8_lossy(&bytes[offset..]);
                        let port = lines.lines().find_map(|line| {
                            if !line.contains("HTTP server started up") {
                                return None;
                            }
                            line.split_once("address=")?
                                .1
                                .split_whitespace()
                                .next()?
                                .rsplit_once(':')?
                                .1
                                .parse::<u16>()
                                .ok()
                        });
                        if blocked
                            && let Some(port) = port
                            && let Ok(response) = client
                                .get(git_cli::mega2_host_http_url(port, "/api/openapi.json"))
                                .send()
                                .await
                            && response.status() == reqwest::StatusCode::OK
                        {
                            eprintln!("FIX23_WITNESS case={case} listener=200 blocked_writer=true lock_timeout=0");
                            break;
                        }
                        tokio::time::sleep(Duration::from_millis(25)).await;
                    }
                });
                let mut premature = tokio::select! {
                    () = &mut start => {
                        witness.await;
                        true
                    }
                    () = &mut witness => false,
                };
                if !premature {
                    premature = tokio::time::timeout(Duration::from_secs(2), &mut start)
                        .await
                        .is_ok();
                }
                lock.take()
                    .expect("release exact blocker")
                    .rollback()
                    .await
                    .expect("release index blocker");
                if !premature {
                    start.await;
                }
                while !bootstrap_index_matches(&db, &expected).await {
                    tokio::time::sleep(Duration::from_millis(25)).await;
                }
                eprintln!("FIX23_COMPLETION case={case} real_index=true premature={premature}");
                premature
            })
            .await
            .expect("controlled startup and real index completion exceeded 90s");
            assert!(!premature, "fixture returned before initial index readiness");
        })
        .catch_unwind()
        .await;
        let rolled_back = if let Some(txn) = lock.take() {
            txn.rollback().await
        } else {
            Ok(())
        };
        let stopped = std::panic::catch_unwind(AssertUnwindSafe(|| fixture.stop()));
        let closed = db.close().await;
        drop(guard);
        rolled_back.expect("release blocker on failed readiness");
        if let Err(panic) = stopped {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close controlled readiness database pool");
        if let Err(panic) = result {
            let logs = fixture.temp.keep();
            eprintln!("FIX23 retained fixture: {}", logs.display());
            std::panic::resume_unwind(panic);
        }
    }

    /// Capacity, timeout, and same-barrier ref-race controls at the endpoint:
    /// 1. No-legacy >4,096 refs (4,099 refs) and >4,096 orphan `git_tag` rows
    ///    serve advertisement, `git clone`, and `git fetch` without 413.
    /// 2. Legacy view (`refs/libra/traces` present) with >4,096 refs answers 413.
    /// 3. Legacy view (`refs/libra/traces` present) with >4,096 tags answers 413.
    /// 4. Commit budget (>200,000 commits in `B(mode)`) answers 413 at upload-pack.
    /// 5. Object budget (>1,000,000 objects in `B(mode)`) answers 413 at upload-pack.
    /// 6. Locked `import_refs` answers 503 (`query_timeout`) at upload-pack.
    /// 7. Same-barrier upload-pack ref-race control (`LOCK TABLE git_tree IN ACCESS EXCLUSIVE MODE`
    ///    observed via `pg_stat_activity`): unchanged refs succeed with `PACK` (200),
    ///    and mutating `import_refs` at the exact same barrier rejects the pack (400).
    pub async fn code_clone_ref_budget_answers_413() {
        use std::str::FromStr;

        use git_internal::{
            hash::{HashKind, ObjectHash},
            internal::object::{
                ObjectTrait,
                tree::{Tree, TreeItem, TreeItemMode},
            },
        };

        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = Fixture::new(&db).await;
        let result = AssertUnwindSafe(async {
            let mut init = fixture.command(false, "trunk", "/third-party");
            init.args(["service", "init", "--yes"]);
            OwnedChild::spawn(&mut init).require_success().await;
            fixture.start(true, "trunk", "/third-party").await;

            fixture.git(&["init", "-q", "--initial-branch=main", "budget-work"]);
            fs::write(
                fixture.shared.path().join("budget-work/sentinel.txt"),
                SENTINEL,
            )
            .expect("budget sentinel");
            fixture.git(&["-C", "budget-work", "add", "sentinel.txt"]);
            fixture.git(&[
                "-C",
                "budget-work",
                "-c",
                "user.name=Traces Test",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "MTR13 budget seed",
            ]);
            let import_path = "/third-party/mtr94-control.git";
            let import_url = git_cli::mega2_http_url(fixture.port, import_path);
            fixture.git(&[
                "-C",
                "budget-work",
                "push",
                &import_url,
                "HEAD:refs/heads/main",
            ]);
            let main_tip = fixture.git_text(&["-C", "budget-work", "rev-parse", "HEAD"]);
            let main_tree = fixture.git_text(&["-C", "budget-work", "rev-parse", "HEAD^{tree}"]);
            let repo_id: i64 = scalar(
                &db,
                "SELECT repo_id::text AS value FROM import_refs WHERE ref_name = 'refs/heads/main' LIMIT 1",
            )
            .await
            .parse()
            .expect("repo_id");

            // 1. No-legacy >4,096 refs (4,099 refs) + >4,096 orphan git_tag rows:
            // ls-remote advertises all >=4,099 refs, and clone + fetch succeed.
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "INSERT INTO import_refs (id, repo_id, ref_name, ref_git_id, ref_type, default_branch, created_at, updated_at) \
                     SELECT (SELECT COALESCE(MAX(id), 0) FROM import_refs) + g, {repo_id}, \
                            'refs/heads/bulk' || g::text, '{main_tip}', 'branch', false, now(), now() \
                     FROM generate_series(1, 4098) g"
                ),
            ))
            .await
            .expect("insert 4098 no-legacy refs");
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "INSERT INTO git_tag (id, repo_id, tag_id, object_id, object_type, tag_name, tagger, message, created_at, pack_id, pack_offset) \
                     SELECT (SELECT COALESCE(MAX(id), 0) FROM git_tag) + g, {repo_id}, \
                            'e' || lpad(g::text, 39, '0'), '{main_tip}', 'commit', 'orphan-' || g::text, \
                            'tagger t <t@example.invalid> 1 +0000', 'orphan tag', now(), '', 0 \
                     FROM generate_series(1, 4100) g"
                ),
            ))
            .await
            .expect("insert 4100 orphan git_tag rows");

            let mut expected_refs = BTreeMap::from([
                ("HEAD".to_owned(), main_tip.clone()),
                ("refs/heads/main".to_owned(), main_tip.clone()),
            ]);
            for index in 1..=4098 {
                expected_refs.insert(format!("refs/heads/bulk{index}"), main_tip.clone());
            }
            for protocol in ["0", "2"] {
                let protocol_config = format!("protocol.version={protocol}");
                let no_legacy_ls = fixture.git_text(&[
                    "-c", &protocol_config, "ls-remote", &import_url,
                ]);
                let mut real_refs = BTreeMap::new();
                let mut pseudo_peels = 0usize;
                for line in no_legacy_ls.lines() {
                    let mut fields = line.split_whitespace();
                    let oid = fields.next().expect("ls-remote object ID");
                    let name = fields.next().expect("ls-remote ref name");
                    assert!(fields.next().is_none(), "unexpected ls-remote record: {line}");
                    if let Some(base_ref) = name.strip_suffix("^{}") {
                        // DEBT-MTR13-V2-PEEL remains open; branch peeled:self rows
                        // do not count toward the real-ref completeness oracle.
                        assert!(expected_refs.contains_key(base_ref), "unexpected peeled base ref: {base_ref}");
                        assert_eq!(oid, main_tip, "peeled row must name the actual seeded tip");
                        pseudo_peels += 1;
                        continue;
                    }
                    assert!(
                        real_refs.insert(name.to_owned(), oid.to_owned()).is_none(),
                        "duplicate real ref in protocol {protocol} advertisement: {name}"
                    );
                }
                let real_ref_count = real_refs.len();
                for (name, expected_oid) in &expected_refs {
                    assert_eq!(
                        real_refs.remove(name).as_deref(), Some(expected_oid.as_str()),
                        "missing or wrong real ref in protocol {protocol} advertisement: {name}"
                    );
                }
                assert!(real_refs.is_empty(), "unexpected real refs in protocol {protocol}: {:?}", real_refs.keys());
                eprintln!(
                    "MTR13_NO_LEGACY_OVER_4096 requested_protocol=v{protocol} real_refs={} head=1 pseudo_peels={pseudo_peels}",
                    real_ref_count - 1
                );
            }
            fixture.git(&[
                "clone",
                "--single-branch",
                "--branch",
                "main",
                &import_url,
                "no-legacy-over4096-clone",
            ]);
            assert_eq!(
                fixture.git_text(&["-C", "no-legacy-over4096-clone", "rev-parse", "HEAD"]),
                main_tip
            );
            fixture.git(&[
                "-C",
                "no-legacy-over4096-clone",
                "fetch",
                "origin",
                "refs/heads/main",
            ]);

            // 2. Legacy ref budget (>4,096 refs with refs/libra/traces present) -> 413.
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "INSERT INTO import_refs (id, repo_id, ref_name, ref_git_id, ref_type, default_branch, created_at, updated_at) \
                     VALUES ((SELECT COALESCE(MAX(id), 0) + 1 FROM import_refs), {repo_id}, 'refs/libra/traces', '{}', 'branch', false, now(), now())",
                    "b".repeat(40)
                ),
            ))
            .await
            .expect("insert legacy traces ref");
            let ref_budget_resp = reqwest::Client::new()
                .get(git_cli::mega2_host_http_url(
                    fixture.port,
                    "/third-party/mtr94-control.git/info/refs?service=git-upload-pack",
                ))
                .send()
                .await
                .expect("legacy ref budget request");
            let ref_budget_status = ref_budget_resp.status();
            eprintln!("FIX13_ENDPOINT_413_REFS status={ref_budget_status}");
            assert_eq!(
                ref_budget_status.as_u16(),
                413,
                "an over-budget legacy ref view must answer 413"
            );

            // Remove bulk refs so ref count is 2 (<= 4,096), keeping refs/libra/traces
            // and the 4,100 git_tag rows to isolate the legacy tag budget (>4,096 tags).
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("DELETE FROM import_refs WHERE repo_id = {repo_id} AND ref_name LIKE 'refs/heads/bulk%'"),
            ))
            .await
            .expect("delete bulk refs");

            // 3. Legacy tag budget (>4,096 tags in git_tag with refs/libra/traces) -> 413.
            let tag_budget_resp = reqwest::Client::new()
                .get(git_cli::mega2_host_http_url(
                    fixture.port,
                    "/third-party/mtr94-control.git/info/refs?service=git-upload-pack",
                ))
                .send()
                .await
                .expect("legacy tag budget request");
            let tag_budget_status = tag_budget_resp.status();
            eprintln!("FIX13_ENDPOINT_413_TAGS status={tag_budget_status}");
            assert_eq!(
                tag_budget_status.as_u16(),
                413,
                "an over-budget legacy tag view (>4,096 git_tag rows) must answer 413"
            );

            // Clean up synthetic git_tag rows and refs/libra/traces.
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("DELETE FROM git_tag WHERE repo_id = {repo_id} AND tag_name LIKE 'orphan-%'"),
            ))
            .await
            .expect("delete orphan tags");
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("DELETE FROM import_refs WHERE repo_id = {repo_id} AND ref_name = 'refs/libra/traces'"),
            ))
            .await
            .expect("delete legacy traces ref");

            // 4. Commit budget (>200,000 commits in B(mode)) -> 413 at upload-pack.
            // Use a 2-level fan-out DAG (1 hub -> 201 mid commits -> 201,000 leaf commits)
            // so BFS reaches >200,000 commits in 2 levels of batch queries.
            let commit_hub = "c".repeat(40);
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "INSERT INTO git_commit (id, repo_id, commit_id, tree, parents_id, author, committer, content, created_at, pack_id, pack_offset) \
                     SELECT (SELECT COALESCE(MAX(id), 0) FROM git_commit) + g, {repo_id}, \
                            'a' || lpad(g::text, 39, '0'), '{main_tree}', '[]'::jsonb, \
                            'author a <a@example.invalid> 1 +0000', 'committer c <c@example.invalid> 1 +0000', \
                            'leaf', now(), '', 0 \
                     FROM generate_series(1, 201000) g"
                ),
            ))
            .await
            .expect("insert 201000 leaf commits");
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "INSERT INTO git_commit (id, repo_id, commit_id, tree, parents_id, author, committer, content, created_at, pack_id, pack_offset) \
                     SELECT (SELECT COALESCE(MAX(id), 0) FROM git_commit) + m, {repo_id}, \
                            'b' || lpad(m::text, 39, '0'), '{main_tree}', \
                            (SELECT jsonb_agg('a' || lpad((((m - 1) * 1000) + k)::text, 39, '0')) FROM generate_series(1, 1000) k), \
                            'author a <a@example.invalid> 1 +0000', 'committer c <c@example.invalid> 1 +0000', \
                            'mid', now(), '', 0 \
                     FROM generate_series(1, 201) m"
                ),
            ))
            .await
            .expect("insert 201 mid commits");
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "INSERT INTO git_commit (id, repo_id, commit_id, tree, parents_id, author, committer, content, created_at, pack_id, pack_offset) \
                     VALUES ((SELECT COALESCE(MAX(id), 0) + 1 FROM git_commit), {repo_id}, '{commit_hub}', '{main_tree}', \
                             (SELECT jsonb_agg('b' || lpad(m::text, 39, '0')) FROM generate_series(1, 201) m), \
                             'author a <a@example.invalid> 1 +0000', 'committer c <c@example.invalid> 1 +0000', \
                             'hub', now(), '', 0)"
                ),
            ))
            .await
            .expect("insert commit budget hub");
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "INSERT INTO import_refs (id, repo_id, ref_name, ref_git_id, ref_type, default_branch, created_at, updated_at) \
                     VALUES ((SELECT COALESCE(MAX(id), 0) + 1 FROM import_refs), {repo_id}, 'refs/heads/commit-budget', '{commit_hub}', 'branch', false, now(), now())"
                ),
            ))
            .await
            .expect("insert commit-budget ref");

            let pkt_line = |line: &str| format!("{:04x}{line}", line.len() + 4);
            let commit_budget_resp = reqwest::Client::new()
                .post(git_cli::mega2_host_http_url(
                    fixture.port,
                    "/third-party/mtr94-control.git/git-upload-pack",
                ))
                .header("content-type", "application/x-git-upload-pack-request")
                .body(format!(
                    "{}0000{}",
                    pkt_line(&format!("want {commit_hub}\n")),
                    pkt_line("done\n")
                ))
                .send()
                .await
                .expect("commit budget upload-pack request");
            let commit_budget_status = commit_budget_resp.status();
            eprintln!("FIX13_ENDPOINT_413_COMMITS status={commit_budget_status}");
            assert_eq!(
                commit_budget_status.as_u16(),
                413,
                "a request exceeding 200,000 commits must answer 413 at upload-pack"
            );

            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("DELETE FROM import_refs WHERE repo_id = {repo_id} AND ref_name = 'refs/heads/commit-budget'"),
            ))
            .await
            .expect("delete commit-budget ref");
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("DELETE FROM git_commit WHERE repo_id = {repo_id} AND commit_id <> '{main_tip}'"),
            ))
            .await
            .expect("delete synthetic commits");

            // 5. Object budget (>1,000,000 objects in B(mode)) -> 413 at upload-pack.
            // Build 1,001 child git_tree rows each referencing 1,000 distinct blob
            // OIDs (1,001,000 blobs + 1,002 trees + 1 commit = 1,002,003 > 1,000,000).
            let mut root_items = Vec::with_capacity(1001);
            let mut tree_rows_sql = Vec::with_capacity(1002);
            let base_tree_id: i64 = scalar(
                &db,
                "SELECT (COALESCE(MAX(id), 0) + 1)::text AS value FROM git_tree",
            )
            .await
            .parse()
            .expect("base_tree_id");
            for s in 0..1001usize {
                let mut items = Vec::with_capacity(1000);
                for j in 0..1000usize {
                    let blob_hex = format!("d{s:04}{j:035}");
                    items.push(TreeItem::new(
                        TreeItemMode::Blob,
                        ObjectHash::from_str(&blob_hex).expect("synthetic blob hash"),
                        format!("b{j:04}"),
                    ));
                }
                let child_tree =
                    Tree::from_tree_items_with_kind(HashKind::Sha1, items).expect("child tree");
                let child_bytes = child_tree.to_data().expect("child tree bytes");
                root_items.push(TreeItem::new(
                    TreeItemMode::Tree,
                    child_tree.id,
                    format!("s{s:04}"),
                ));
                tree_rows_sql.push(format!(
                    "({}, {repo_id}, '{}', decode('{}', 'hex'), 0, now(), '', 0)",
                    base_tree_id + s as i64,
                    child_tree.id,
                    hex::encode(child_bytes)
                ));
            }
            let obj_root_tree =
                Tree::from_tree_items_with_kind(HashKind::Sha1, root_items).expect("root tree");
            let obj_root_bytes = obj_root_tree.to_data().expect("root tree bytes");
            tree_rows_sql.push(format!(
                "({}, {repo_id}, '{}', decode('{}', 'hex'), 0, now(), '', 0)",
                base_tree_id + 1001,
                obj_root_tree.id,
                hex::encode(obj_root_bytes)
            ));
            for chunk in tree_rows_sql.chunks(250) {
                db.execute_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    format!(
                        "INSERT INTO git_tree (id, repo_id, tree_id, sub_trees, size, created_at, pack_id, pack_offset) VALUES {}",
                        chunk.join(", ")
                    ),
                ))
                .await
                .expect("insert synthetic git_tree batch");
            }
            let obj_hub = "f".repeat(40);
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "INSERT INTO git_commit (id, repo_id, commit_id, tree, parents_id, author, committer, content, created_at, pack_id, pack_offset) \
                     VALUES ((SELECT COALESCE(MAX(id), 0) + 1 FROM git_commit), {repo_id}, '{obj_hub}', '{}', '[]'::jsonb, \
                             'author a <a@example.invalid> 1 +0000', 'committer c <c@example.invalid> 1 +0000', \
                             'obj-hub', now(), '', 0)",
                    obj_root_tree.id
                ),
            ))
            .await
            .expect("insert object budget hub commit");
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "INSERT INTO import_refs (id, repo_id, ref_name, ref_git_id, ref_type, default_branch, created_at, updated_at) \
                     VALUES ((SELECT COALESCE(MAX(id), 0) + 1 FROM import_refs), {repo_id}, 'refs/heads/obj-budget', '{obj_hub}', 'branch', false, now(), now())"
                ),
            ))
            .await
            .expect("insert obj-budget ref");

            let obj_budget_resp = reqwest::Client::new()
                .post(git_cli::mega2_host_http_url(
                    fixture.port,
                    "/third-party/mtr94-control.git/git-upload-pack",
                ))
                .header("content-type", "application/x-git-upload-pack-request")
                .body(format!(
                    "{}0000{}",
                    pkt_line(&format!("want {obj_hub}\n")),
                    pkt_line("done\n")
                ))
                .send()
                .await
                .expect("object budget upload-pack request");
            let obj_budget_status = obj_budget_resp.status();
            eprintln!("FIX13_ENDPOINT_413_OBJECTS status={obj_budget_status}");
            assert_eq!(
                obj_budget_status.as_u16(),
                413,
                "a request exceeding 1,000,000 objects must answer 413 at upload-pack"
            );

            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("DELETE FROM import_refs WHERE repo_id = {repo_id} AND ref_name = 'refs/heads/obj-budget'"),
            ))
            .await
            .expect("delete obj-budget ref");
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("DELETE FROM git_commit WHERE repo_id = {repo_id} AND commit_id = '{obj_hub}'"),
            ))
            .await
            .expect("delete obj_hub commit");
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("DELETE FROM git_tree WHERE repo_id = {repo_id} AND id >= {base_tree_id}"),
            ))
            .await
            .expect("delete synthetic git_tree rows");

            // 6. Endpoint 503 timeout control on locked import_refs.
            let lock_txn = db.begin().await.expect("lock transaction");
            sea_orm::ConnectionTrait::execute_unprepared(
                &lock_txn,
                "LOCK TABLE import_refs IN ACCESS EXCLUSIVE MODE",
            )
            .await
            .expect("exclusive lock on import_refs");
            let locked_response = reqwest::Client::new()
                .post(git_cli::mega2_host_http_url(
                    fixture.port,
                    "/third-party/mtr94-control.git/git-upload-pack",
                ))
                .header("content-type", "application/x-git-upload-pack-request")
                .body(format!(
                    "{}0000{}",
                    pkt_line(&format!("want {main_tip}\n")),
                    pkt_line("done\n")
                ))
                .send()
                .await
                .expect("locked fetch request");
            let locked_status = locked_response.status();
            lock_txn.rollback().await.expect("release ref lock");
            eprintln!("FIX13_ENDPOINT_503 status={locked_status}");
            assert_eq!(
                locked_status.as_u16(),
                503,
                "a blocked ref read must answer 503 at the endpoint"
            );

            // 7. Same-barrier upload-pack ref-race control using
            // `LOCK TABLE git_tree IN ACCESS EXCLUSIVE MODE` + `pg_stat_activity`.
            // First: positive control at the barrier (no ref mutation -> 200 + PACK).
            let ok_barrier = db.begin().await.expect("ok barrier txn");
            sea_orm::ConnectionTrait::execute_unprepared(
                &ok_barrier,
                "LOCK TABLE git_tree IN ACCESS EXCLUSIVE MODE",
            )
            .await
            .expect("lock git_tree for positive control");
            let upload_url = git_cli::mega2_host_http_url(
                fixture.port,
                "/third-party/mtr94-control.git/git-upload-pack",
            );
            let upload_body = format!(
                "{}0000{}",
                pkt_line(&format!("want {main_tip}\n")),
                pkt_line("done\n")
            );
            let ok_url = upload_url.clone();
            let ok_body = upload_body.clone();
            let ok_req = tokio::spawn(async move {
                reqwest::Client::new()
                    .post(ok_url)
                    .header("content-type", "application/x-git-upload-pack-request")
                    .body(ok_body)
                    .send()
                    .await
                    .expect("positive barrier upload-pack")
            });
            let mut parked = false;
            for _ in 0..100 {
                sea_orm::ConnectionTrait::execute_unprepared(
                    &ok_barrier,
                    "SELECT pg_stat_clear_snapshot()",
                )
                .await
                .expect("clear snapshot");
                let row = ok_barrier
                    .query_one_raw(Statement::from_string(
                        DatabaseBackend::Postgres,
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity \
                         WHERE datname = current_database() AND wait_event_type = 'Lock' \
                         AND pg_backend_pid() = ANY(pg_blocking_pids(pid))) AS v",
                    ))
                    .await
                    .expect("poll pg_stat_activity")
                    .expect("pg_stat_activity row");
                if row.try_get::<bool>("", "v").expect("bool") {
                    parked = true;
                    break;
                }
                tokio::time::sleep(Duration::from_millis(25)).await;
            }
            assert!(
                parked,
                "upload-pack positive control must park at the git_tree barrier"
            );
            ok_barrier.rollback().await.expect("release positive barrier");
            let ok_resp = ok_req.await.expect("join positive upload-pack");
            let ok_status = ok_resp.status();
            let ok_bytes = ok_resp.bytes().await.expect("positive body");
            eprintln!(
                "FIX13_RACE_BARRIER_OK status={ok_status} bytes={}",
                ok_bytes.len()
            );
            assert_eq!(ok_status.as_u16(), 200);
            assert!(
                ok_bytes.windows(4).any(|w| w == b"PACK"),
                "unchanged ref view at the barrier must return a valid PACK"
            );

            // Second: negative control at the exact same `LOCK TABLE git_tree`
            // barrier (mutate `import_refs` while parked -> 400 and no PACK).
            let race_barrier = db.begin().await.expect("race barrier txn");
            sea_orm::ConnectionTrait::execute_unprepared(
                &race_barrier,
                "LOCK TABLE git_tree IN ACCESS EXCLUSIVE MODE",
            )
            .await
            .expect("lock git_tree for negative race control");
            let race_req = tokio::spawn(async move {
                reqwest::Client::new()
                    .post(upload_url)
                    .header("content-type", "application/x-git-upload-pack-request")
                    .body(upload_body)
                    .send()
                    .await
                    .expect("negative barrier upload-pack")
            });
            let mut race_parked = false;
            for _ in 0..100 {
                sea_orm::ConnectionTrait::execute_unprepared(
                    &race_barrier,
                    "SELECT pg_stat_clear_snapshot()",
                )
                .await
                .expect("clear snapshot");
                let row = race_barrier
                    .query_one_raw(Statement::from_string(
                        DatabaseBackend::Postgres,
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity \
                         WHERE datname = current_database() AND wait_event_type = 'Lock' \
                         AND pg_backend_pid() = ANY(pg_blocking_pids(pid))) AS v",
                    ))
                    .await
                    .expect("poll pg_stat_activity")
                    .expect("pg_stat_activity row");
                if row.try_get::<bool>("", "v").expect("bool") {
                    race_parked = true;
                    break;
                }
                tokio::time::sleep(Duration::from_millis(25)).await;
            }
            assert!(
                race_parked,
                "upload-pack race control must park at the exact same git_tree barrier"
            );
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "INSERT INTO import_refs (id, repo_id, ref_name, ref_git_id, ref_type, default_branch, created_at, updated_at) \
                     VALUES ((SELECT COALESCE(MAX(id), 0) + 1 FROM import_refs), {repo_id}, 'refs/heads/race-moved', '{main_tip}', 'branch', false, now(), now())"
                ),
            ))
            .await
            .expect("mutate import_refs while upload-pack is parked at git_tree");
            race_barrier
                .rollback()
                .await
                .expect("release negative race barrier");
            let race_resp = race_req.await.expect("join negative upload-pack");
            let race_status = race_resp.status();
            let race_bytes = race_resp.bytes().await.expect("negative body");
            let race_text = String::from_utf8_lossy(&race_bytes);
            eprintln!("FIX13_RACE_BARRIER_REJECT status={race_status} body={race_text}");
            assert_eq!(
                race_status.as_u16(),
                400,
                "mutating import_refs between authorization and pack must fail upload-pack"
            );
            assert!(
                race_text.contains("refs changed while building the pack"),
                "race failure must report ref-view change: {race_text}"
            );
            assert!(
                !race_bytes.windows(4).any(|w| w == b"PACK"),
                "rejected race response must not emit a PACK"
            );
        })
        .catch_unwind()
        .await;
        fixture.stop();
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            let logs = fixture.temp.keep();
            eprintln!("ref-budget fixture logs: {}", logs.display());
            std::panic::resume_unwind(panic);
        }
        closed.expect("close ref-budget pool");
    }

    /// AC-7/AC-8 at the code-path view across the fetch modes the card names.
    ///
    /// Every arm clones the same seeded code path and must (a) contain no
    /// trace-plane entry and (b) contain the seeded code objects. `--depth=1`
    /// additionally must not carry the parent commit. The root view is a
    /// separate question: the legacy `%2etraces` alias is served there today,
    /// so it is not asserted here.
    pub async fn code_clone_isolation_code_path_objects() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = Fixture::new(&db).await;
        let result = AssertUnwindSafe(async {
            // Key before start: the SSH server loads its key table on boot.
            fixture.seed_ssh(&db).await;
            fixture.prepare(&db).await;
            let url = git_cli::mega2_http_url(fixture.port, "/project/control.git");

            let mut baseline_objects = 0usize;
            let arms: [(&str, Vec<&str>); 9] = [
                ("iso-default", vec![]),
                ("iso-bare", vec!["--bare"]),
                ("iso-no-tags", vec!["--no-tags"]),
                ("iso-mirror", vec!["--mirror"]),
                ("iso-depth1", vec!["--depth=1"]),
                ("iso-blobless", vec!["--filter=blob:none"]),
                // Explicit v0 and v2 arms: the object set and the absence of
                // trace entries must not depend on the wire protocol.
                ("iso-v0", vec!["-c", "protocol.version=0"]),
                ("iso-v2", vec!["-c", "protocol.version=2"]),
                // v2 is the only version that filters (`UPLOAD_CAP_LIST` has no
                // `filter`), so this is AC-4's real axis: blobs must be withheld.
                (
                    "iso-v2-blobless",
                    vec!["-c", "protocol.version=2", "--filter=blob:none"],
                ),
            ];
            for (dir, extra) in arms.iter() {
                let mut args = vec!["clone"];
                args.extend(extra.iter().copied());
                args.push(&url);
                args.push(dir);
                fixture.git(&args);

                let listing = fixture.git_text(&["-C", dir, "rev-list", "--objects", "--all"]);
                let traced: Vec<&str> = listing
                    .lines()
                    .filter(|line| line.to_ascii_lowercase().contains("traces"))
                    .collect();
                assert!(
                    traced.is_empty(),
                    "FIX13_AC7/8 {dir} must not contain trace entries: {traced:?}"
                );
                assert!(
                    !listing.is_empty(),
                    "FIX13_AC7 {dir} must contain the seeded code objects"
                );

                let commit_count = fixture.git_text(&["-C", dir, "rev-list", "--count", "--all"]);
                if *dir == "iso-depth1" {
                    assert_eq!(
                        commit_count, "1",
                        "FIX13_AC3 depth=1 must carry exactly one commit, got {commit_count}"
                    );
                } else if *dir == "iso-v2-blobless" {
                    // Measured: this arm receives the full closure, so v2
                    // filtering is not demonstrated here. An earlier version of
                    // this comment claimed the handler refused the filter, which
                    // was wrong. AC-4's positive case is asserted separately below
                    // on the ImportRepo path (`FIX13_AC4_IMPORT_FILTERED`).
                    let count = listing.lines().count();
                    eprintln!("FIX13_AC4_V2_BLOBLESS objects={count} full={baseline_objects}");
                    assert_eq!(
                        count, baseline_objects,
                        "FIX13_AC4 an ImportRepo must refuse `filter` and degrade to a full clone"
                    );
                } else if *dir == "iso-blobless" {
                    // `UPLOAD_CAP_LIST` advertises `shallow` but not `filter`, so
                    // a `--filter=blob:none` request is ignored by the client: it
                    // still records a promisor remote, yet the pack carries the
                    // full closure. The arm therefore has to behave exactly like a
                    // full clone rather than omit blobs; the promisor flag is
                    // recorded to show the request was made and degraded.
                    let promisor =
                        fixture.git_text(&["-C", dir, "config", "--get", "remote.origin.promisor"]);
                    eprintln!(
                        "FIX13_AC4_BLOBLESS promisor={promisor} objects={}",
                        listing.lines().count()
                    );
                    assert_eq!(
                        listing.lines().count(),
                        baseline_objects,
                        "FIX13_AC4 without a `filter` capability a blobless request must \
                         degrade to a full clone"
                    );
                } else {
                    if baseline_objects == 0 {
                        baseline_objects = listing.lines().count();
                    }
                    assert_eq!(
                        listing.lines().count(),
                        baseline_objects,
                        "FIX13_AC7 {dir} object count must match the default clone"
                    );
                }
            }

            // Object integrity per arm. `fsck` is skipped on promisor arms: it
            // lazily fetches the objects it is asked to check, which would both
            // mask a filtering bug and change the counts.
            for (dir, flags) in arms.iter() {
                if flags.iter().any(|flag| flag.contains("--filter")) {
                    eprintln!("FIX13_FSCK {dir} skipped=partial-clone");
                    continue;
                }
                fixture.git(&["-C", dir, "fsck", "--strict"]);
                eprintln!("FIX13_FSCK {dir} strict=ok");
            }

            // AC-6 oracle: every reachable object must be present in the client's
            // object database exactly once. Storage form is not asserted - the v0
            // arm keeps its objects loose rather than packed.
            for (dir, _) in arms.iter() {
                let reachable = fixture
                    .git_text(&["-C", dir, "rev-list", "--objects", "--all"])
                    .lines()
                    .count();
                let counted = fixture.git_text(&["-C", dir, "count-objects", "-v"]);
                let field = |name: &str| -> usize {
                    counted
                        .lines()
                        .find_map(|line| line.strip_prefix(name))
                        .and_then(|value| value.trim().parse().ok())
                        .unwrap_or_else(|| {
                            panic!("FIX13_AC6 {dir} missing {name} in count-objects")
                        })
                };
                let loose = field("count: ");
                let in_pack = field("in-pack: ");
                eprintln!(
                    "FIX13_AC6_ODB {dir} loose={loose} in-pack={in_pack} reachable={reachable}"
                );
                assert_eq!(
                    loose + in_pack,
                    reachable,
                    "FIX13_AC6 {dir} stored objects must equal the reachable set"
                );
            }

            // AC-4 on the card's own axis: an ImportRepo served from
            // `/third-party` must also withhold blobs over v2 blob:none.
            let import_url =
                git_cli::mega2_http_url(fixture.port, "/third-party/mtr94-control.git");
            fixture.git(&[
                "-c",
                "protocol.version=2",
                "clone",
                "--no-checkout",
                "--filter=blob:none",
                &import_url,
                "iso-import-blobless",
            ]);
            let import_types = fixture.git_text(&[
                "-C",
                "iso-import-blobless",
                "cat-file",
                "--batch-check=%(objecttype)",
                "--batch-all-objects",
            ]);
            let import_blobs = import_types
                .lines()
                .filter(|kind| kind.trim() == "blob")
                .count();
            eprintln!("FIX13_AC4_IMPORT_FILTERED blobs={import_blobs}");
            assert_eq!(
                import_blobs, 0,
                "FIX13_AC4 an ImportRepo must withhold every blob under v2 blob:none"
            );

            // AC-3 on the card's own axis: a depth-limited clone of an ImportRepo
            // must carry exactly one commit and must not hold the parent commit.
            fixture.git(&["clone", &import_url, "import-depth-work"]);
            std::fs::write(
                fixture.shared.path().join("import-depth-work/depth.txt"),
                b"FIX13 depth\n",
            )
            .expect("write depth file");
            fixture.git(&["-C", "import-depth-work", "add", "depth.txt"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "FIX13 depth advance",
            ]);
            let parent_oid = fixture.git_text(&["-C", "import-depth-work", "rev-parse", "HEAD~1"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                "HEAD:refs/heads/main",
            ]);
            fixture.git(&[
                "-c",
                "protocol.version=0",
                "clone",
                "--depth=1",
                "--no-checkout",
                &import_url,
                "iso-import-depth1",
            ]);
            let depth_count =
                fixture.git_text(&["-C", "iso-import-depth1", "rev-list", "--count", "--all"]);
            assert_eq!(
                depth_count, "1",
                "FIX13_AC3 an ImportRepo depth=1 clone must carry exactly one commit"
            );
            let parent = git_cli::git_cli_no_auth(
                fixture.shared.path(),
                &["-C", "iso-import-depth1", "cat-file", "-e", &parent_oid],
            );
            eprintln!(
                "FIX13_AC3_IMPORT_DEPTH1 parent_present={} parent={parent_oid}",
                parent.status.success()
            );
            assert!(
                !parent.status.success(),
                "FIX13_AC3 the parent commit must not be present in a depth=1 clone"
            );

            // AC-3 also forbids the parent's objects, not just the commit. The
            // parent tree differs from the child's (the child added a file), so it
            // must be absent from the shallow clone as well.
            let parent_tree = fixture.git_text(&[
                "-C",
                "import-depth-work",
                "rev-parse",
                &format!("{parent_oid}^{{tree}}"),
            ]);
            let parent_tree_present = git_cli::git_cli_no_auth(
                fixture.shared.path(),
                &["-C", "iso-import-depth1", "cat-file", "-e", &parent_tree],
            )
            .status
            .success();
            eprintln!(
                "FIX13_AC3_PARENT_TREE present={parent_tree_present} tree={parent_tree}"
            );
            assert!(
                !parent_tree_present,
                "FIX13_AC3 the parent tree must not be present in a depth=1 clone"
            );

            // AC-3: a blob that exists only in the excluded parent must be absent
            // too. A file is added and then deleted, so the blob is reachable from
            // the intermediate commit but not from the tip a depth=1 clone takes.
            std::fs::write(
                fixture.shared.path().join("import-depth-work/transient.txt"),
                b"FIX13 transient\n",
            )
            .expect("write transient file");
            fixture.git(&["-C", "import-depth-work", "add", "transient.txt"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "FIX13 add transient",
            ]);
            let transient_blob = fixture.git_text(&[
                "-C",
                "import-depth-work",
                "rev-parse",
                "HEAD:transient.txt",
            ]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                "HEAD:refs/heads/main",
            ]);
            fixture.git(&["-C", "import-depth-work", "rm", "-q", "transient.txt"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "FIX13 drop transient",
            ]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                "HEAD:refs/heads/main",
            ]);
            fixture.git(&[
                "-c",
                "protocol.version=0",
                "clone",
                "--depth=1",
                "--no-checkout",
                &import_url,
                "iso-import-depth2",
            ]);
            let shallow_commits = fixture.git_text(&[
                "-C",
                "iso-import-depth2",
                "rev-list",
                "--count",
                "--all",
            ]);
            assert_eq!(
                shallow_commits, "1",
                "FIX13_AC3 the second shallow clone must carry exactly one commit"
            );
            let transient_present = git_cli::git_cli_no_auth(
                fixture.shared.path(),
                &["-C", "iso-import-depth2", "cat-file", "-e", &transient_blob],
            )
            .status
            .success();
            eprintln!(
                "FIX13_AC3_PARENT_BLOB present={transient_present} blob={transient_blob}"
            );
            assert!(
                !transient_present,
                "FIX13_AC3 a parent-only blob must not be present in a depth=1 clone"
            );

            // AC-3: a tag pointing at the excluded parent must not arrive either,
            // even though the ref exists and the client asks for include-tag.
            let parent_of_tip =
                fixture.git_text(&["-C", "import-depth-work", "rev-parse", "HEAD~1"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "tag.gpgsign=false",
                "tag",
                "-a",
                "fix13-parent-tag",
                "-m",
                "FIX13 parent tag",
                &parent_of_tip,
            ]);
            let parent_tag_oid = fixture.git_text(&[
                "-C",
                "import-depth-work",
                "rev-parse",
                "fix13-parent-tag",
            ]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                "refs/tags/fix13-parent-tag",
            ]);
            fixture.git(&[
                "-c",
                "protocol.version=0",
                "clone",
                "--depth=1",
                "--no-checkout",
                &import_url,
                "iso-import-depth3",
            ]);
            let parent_tag_present = git_cli::git_cli_no_auth(
                fixture.shared.path(),
                &["-C", "iso-import-depth3", "cat-file", "-e", &parent_tag_oid],
            )
            .status
            .success();
            eprintln!(
                "FIX13_AC3_PARENT_TAG present={parent_tag_present} tag={parent_tag_oid}"
            );
            assert!(
                !parent_tag_present,
                "FIX13_AC3 a tag on the excluded parent must not be present"
            );

            // include-tag positive case on the ImportRepo path. Stock git cannot
            // distinguish it: `--no-tags` suppresses the capability and `--tags`
            // fetches the tag ref anyway. So the request is crafted by hand - a
            // want line carrying `include-tag`, no tag ref - and the returned pack
            // is indexed to see whether the tag object is inside it.
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "tag.gpgsign=false",
                "tag",
                "-a",
                "fix13-include-tag",
                "-m",
                "FIX13 include-tag probe",
            ]);
            let tag_oid =
                fixture.git_text(&["-C", "import-depth-work", "rev-parse", "fix13-include-tag"]);
            let want_oid = fixture.git_text(&["-C", "import-depth-work", "rev-parse", "HEAD"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                "refs/tags/fix13-include-tag",
            ]);
            let tag_rows = scalar(
                &db,
                "SELECT count(*)::text AS value FROM git_tag WHERE tag_name = 'fix13-include-tag'",
            )
            .await;
            assert_eq!(
                tag_rows, "1",
                "FIX13_INCLUDE_TAG the pushed tag must be persisted in git_tag"
            );

            // AC-2: an incremental fetch should deliver exactly the objects the
            // client lacks. This compares the client's object-id set before and
            // after the fetch, so it shows the fetch added the right objects - but
            // it CANNOT detect retransmission of objects the client already owns,
            // because those never change that set. Capturing the transmitted pack
            // would be required for that, and is not done here.
            fixture.git(&["clone", &import_url, "ac2-clone"]);
            // The delta must be measured against the client's pre-fetch tip;
            // excluding the base commit instead overstates it.
            let ac2_pre_tip = fixture.git_text(&["-C", "ac2-clone", "rev-parse", "HEAD"]);
            let before_ids = fixture.git_text(&[
                "-C",
                "ac2-clone",
                "cat-file",
                "--batch-all-objects",
                "--batch-check=%(objectname)",
            ]);
            std::fs::write(
                fixture.shared.path().join("import-depth-work/incremental.txt"),
                b"FIX13 incremental\n",
            )
            .expect("write incremental file");
            fixture.git(&["-C", "import-depth-work", "add", "incremental.txt"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "FIX13 incremental advance",
            ]);
            let advance_tip = fixture.git_text(&["-C", "import-depth-work", "rev-parse", "HEAD"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                "HEAD:refs/heads/main",
            ]);
            fixture.git(&["-C", "ac2-clone", "fetch", "origin"]);
            let after_ids = fixture.git_text(&[
                "-C",
                "ac2-clone",
                "cat-file",
                "--batch-all-objects",
                "--batch-check=%(objectname)",
            ]);
            let before: std::collections::HashSet<&str> = before_ids.lines().collect();
            let after: std::collections::HashSet<&str> = after_ids.lines().collect();
            let mut newly: Vec<&str> = after.difference(&before).copied().collect();
            newly.sort_unstable();
            let expected_text = fixture.git_text(&[
                "-C",
                "ac2-clone",
                "rev-list",
                "--objects",
                &advance_tip,
                "--not",
                &ac2_pre_tip,
            ]);
            let mut expected: Vec<&str> = expected_text
                .lines()
                .filter_map(|line| line.split_whitespace().next())
                .collect();
            expected.sort_unstable();
            expected.dedup();
            eprintln!(
                "FIX13_AC2_DELTA fetched={} expected={} ids={newly:?}",
                newly.len(),
                expected.len()
            );
            assert_eq!(
                newly, expected,
                "FIX13_AC2 the incremental fetch must transfer exactly the missing objects"
            );

            let pkt = |line: &str| format!("{:04x}{line}", line.len() + 4);
            let request_body = format!(
                "{}{}{}",
                pkt(&format!("want {want_oid} include-tag side-band-64k\n")),
                "0000",
                pkt("done\n")
            );
            let post = reqwest::Client::new()
                .post(git_cli::mega2_host_http_url(
                    fixture.port,
                    "/third-party/mtr94-control.git/git-upload-pack",
                ))
                .header("content-type", "application/x-git-upload-pack-request")
                .body(request_body)
                .send()
                .await
                .expect("include-tag probe request");
            let status = post.status();
            let bytes = post.bytes().await.expect("probe body");
            // The pack arrives as side-band-64k packets: a 4-hex length, a status
            // byte (1 = pack data, 2 = progress, 3 = error), then the payload.
            let mut pack: Vec<u8> = Vec::new();
            let mut offset = 0usize;
            let mut error_line = None;
            while offset + 4 <= bytes.len() {
                let header = String::from_utf8_lossy(&bytes[offset..offset + 4]).to_string();
                offset += 4;
                if header == "0000" {
                    continue;
                }
                let Ok(len) = usize::from_str_radix(&header, 16) else {
                    break;
                };
                if len == 0 || offset + len - 4 > bytes.len() {
                    break;
                }
                let payload = &bytes[offset..offset + len - 4];
                offset += len - 4;
                match payload.first() {
                    Some(1) => pack.extend_from_slice(&payload[1..]),
                    Some(3) => {
                        error_line = Some(String::from_utf8_lossy(&payload[1..]).to_string());
                        break;
                    }
                    _ => {}
                }
            }
            let pack = if pack.starts_with(b"PACK") {
                pack
            } else {
                let start = bytes
                    .windows(4)
                    .position(|window| window == b"PACK")
                    .unwrap_or_else(|| {
                        panic!(
                            "FIX13_INCLUDE_TAG no pack in response (status {status}, {} bytes, error {error_line:?})",
                            bytes.len()
                        )
                    });
                bytes[start..].to_vec()
            };
            std::fs::write(fixture.shared.path().join("include-tag-probe.pack"), &pack)
                .expect("write probe pack");

            // The probe repository must use the same object format as the server,
            // otherwise `index-pack` rejects the captured pack for a hash mismatch.
            let probe_format =
                std::env::var("MEGA_TRACES_TEST_FORMAT").unwrap_or_else(|_| "sha1".to_owned());
            fixture.git(&[
                "init",
                "-q",
                &format!("--object-format={probe_format}"),
                "iso-include-tag",
            ]);
            fixture.git(&[
                "-C",
                "iso-include-tag",
                "index-pack",
                "../include-tag-probe.pack",
            ]);
            let listing = fixture.git_text(&[
                "-C",
                "iso-include-tag",
                "verify-pack",
                "-v",
                "../include-tag-probe.idx",
            ]);
            let tag_in_pack = listing
                .lines()
                .any(|line| line.split_whitespace().next() == Some(tag_oid.as_str()));

            // AC-1 exactness: the pack must carry the requested closure plus the
            // attached tag, and nothing else. The closure is computed from the
            // server-side work tree with the same object walk a client would see.
            let pack_ids: Vec<&str> = listing
                .lines()
                .filter_map(|line| {
                    let first = line.split_whitespace().next()?;
                    // SHA-1 ids are 40 hex chars, SHA-256 ones are 64.
                    if matches!(first.len(), 40 | 64)
                        && first.chars().all(|c| c.is_ascii_hexdigit())
                    {
                        Some(first)
                    } else {
                        None
                    }
                })
                .collect();
            let closure_text = fixture.git_text(&[
                "-C",
                "import-depth-work",
                "rev-list",
                "--objects",
                &want_oid,
            ]);
            let closure_ids: Vec<&str> = closure_text
                .lines()
                .filter_map(|line| line.split_whitespace().next())
                .collect();
            // The number of attachable tags depends on what earlier probes left
            // behind, so it is derived rather than assumed: every authorised tag
            // whose peeled target is inside the closure must be attached.
            let tag_refs = fixture.git_text(&[
                "-C",
                "import-depth-work",
                "for-each-ref",
                "--format=%(objectname) %(*objectname)",
                "refs/tags",
            ]);
            let closure_set: std::collections::HashSet<&str> =
                closure_ids.iter().copied().collect();
            let attachable: Vec<&str> = tag_refs
                .lines()
                .filter_map(|line| line.split_whitespace().next())
                .filter(|_| true)
                .collect::<Vec<_>>();
            let attachable_count = tag_refs
                .lines()
                .filter(|line| {
                    let mut parts = line.split_whitespace();
                    let _tag = parts.next();
                    let target = parts.next().unwrap_or_default();
                    closure_set.contains(target)
                })
                .count();
            let _ = attachable;
            eprintln!(
                "FIX13_AC1_EXACT pack={} closure={} attachable_tags={attachable_count}",
                pack_ids.len(),
                closure_ids.len()
            );
            assert_eq!(
                pack_ids.len(),
                closure_ids.len() + attachable_count,
                "FIX13_AC1 the pack must be the closure plus exactly the attachable tags"
            );
            for oid in &closure_ids {
                assert!(
                    pack_ids.contains(oid),
                    "FIX13_AC1 the pack is missing closure object {oid}"
                );
            }
            eprintln!(
                "FIX13_INCLUDE_TAG status={status} pack_bytes={} tag_in_pack={tag_in_pack}",
                pack.len()
            );
            assert!(
                tag_in_pack,
                "FIX13_INCLUDE_TAG the crafted include-tag request must carry the tag object"
            );

            // include-tag on the shallow path: a tag on the requested tip is inside
            // a depth-1 closure, so the crafted shallow request must carry it.
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "tag.gpgsign=false",
                "tag",
                "-a",
                "fix13-shallow-tag",
                "-m",
                "FIX13 shallow tag",
            ]);
            let shallow_tag_oid = fixture.git_text(&[
                "-C",
                "import-depth-work",
                "rev-parse",
                "fix13-shallow-tag",
            ]);
            let shallow_tip =
                fixture.git_text(&["-C", "import-depth-work", "rev-parse", "HEAD"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                "refs/tags/fix13-shallow-tag",
            ]);
            let shallow_pack = fixture
                .crafted_shallow_include_tag_pack(
                    "/third-party/mtr94-control.git",
                    &shallow_tip,
                    1,
                )
                .await;
            std::fs::write(
                fixture.shared.path().join("shallow-include-tag.pack"),
                &shallow_pack,
            )
            .expect("write shallow pack");
            fixture.git(&[
                "-C",
                "iso-include-tag",
                "index-pack",
                "../shallow-include-tag.pack",
            ]);
            let shallow_listing = fixture.git_text(&[
                "-C",
                "iso-include-tag",
                "verify-pack",
                "-v",
                "../shallow-include-tag.idx",
            ]);
            let shallow_tag_in_pack = shallow_listing
                .lines()
                .any(|line| line.split_whitespace().next() == Some(shallow_tag_oid.as_str()));
            eprintln!(
                "FIX13_INCLUDE_TAG_SHALLOW tag_in_pack={shallow_tag_in_pack} bytes={}",
                shallow_pack.len()
            );
            assert!(
                shallow_tag_in_pack,
                "FIX13_INCLUDE_TAG_SHALLOW a tag inside the shallow closure must be attached"
            );

            // Filtered positive: a tag whose target is a retained tree must still be
            // attached when blobs are withheld, while a tag on a blob must not.
            let tree_oid = fixture.git_text(&[
                "-C",
                "import-depth-work",
                "rev-parse",
                "HEAD^{tree}",
            ]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "tag.gpgsign=false",
                "tag",
                "-a",
                "fix13-tree-tag",
                "-m",
                "FIX13 tree tag",
                &tree_oid,
            ]);
            let tree_tag_oid = fixture.git_text(&[
                "-C",
                "import-depth-work",
                "rev-parse",
                "fix13-tree-tag",
            ]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                "refs/tags/fix13-tree-tag",
            ]);
            let filtered_tip =
                fixture.git_text(&["-C", "import-depth-work", "rev-parse", "HEAD"]);
            let filtered_pack = fixture
                .crafted_filtered_include_tag_pack_v2(
                    "/third-party/mtr94-control.git",
                    &filtered_tip,
                    "blob:none",
                )
                .await;
            std::fs::write(
                fixture.shared.path().join("filtered-include-tag.pack"),
                &filtered_pack,
            )
            .expect("write filtered pack");
            fixture.git(&[
                "-C",
                "iso-include-tag",
                "index-pack",
                "../filtered-include-tag.pack",
            ]);
            let filtered_listing = fixture.git_text(&[
                "-C",
                "iso-include-tag",
                "verify-pack",
                "-v",
                "../filtered-include-tag.idx",
            ]);
            let tree_tag_in_pack = filtered_listing
                .lines()
                .any(|line| line.split_whitespace().next() == Some(tree_tag_oid.as_str()));
            let blob_count = filtered_listing
                .lines()
                .filter(|line| line.split_whitespace().nth(1) == Some("blob"))
                .count();
            eprintln!(
                "FIX13_INCLUDE_TAG_FILTERED tag_in_pack={tree_tag_in_pack} blobs={blob_count}"
            );
            assert!(
                tree_tag_in_pack,
                "FIX13_INCLUDE_TAG_FILTERED a tag on a retained tree must be attached"
            );
            assert_eq!(
                blob_count, 0,
                "FIX13_INCLUDE_TAG_FILTERED blob:none must still withhold every blob"
            );

            // v2 end-to-end: the same crafted request over protocol v2 must also
            // deliver the authorised tag, which is what advertising `include-tag`
            // in the v2 fetch features is for.
            let v2_pack = fixture
                .crafted_include_tag_pack_v2("/third-party/mtr94-control.git", &want_oid)
                .await;
            std::fs::write(fixture.shared.path().join("v2-include-tag.pack"), &v2_pack)
                .expect("write v2 pack");
            fixture.git(&["-C", "iso-include-tag", "index-pack", "../v2-include-tag.pack"]);
            let v2_listing = fixture.git_text(&[
                "-C",
                "iso-include-tag",
                "verify-pack",
                "-v",
                "../v2-include-tag.idx",
            ]);
            let v2_tag = v2_listing
                .lines()
                .any(|line| line.split_whitespace().next() == Some(tag_oid.as_str()));
            eprintln!("FIX13_INCLUDE_TAG_V2 tag_in_pack={v2_tag}");
            assert!(
                v2_tag,
                "FIX13_INCLUDE_TAG_V2 the v2 crafted request must attach the tag too"
            );

            // AC-5 negative: once the tag ref is deleted, the leftover row must not
            // be attached even though its target is still inside the closure.
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                ":refs/tags/fix13-include-tag",
            ]);
            let residue_rows = scalar(
                &db,
                "SELECT count(*)::text AS value FROM git_tag WHERE tag_name = 'fix13-include-tag'",
            )
            .await;
            let second = reqwest::Client::new()
                .post(git_cli::mega2_host_http_url(
                    fixture.port,
                    "/third-party/mtr94-control.git/git-upload-pack",
                ))
                .header("content-type", "application/x-git-upload-pack-request")
                .body({
                    let pkt = |line: &str| format!("{:04x}{line}", line.len() + 4);
                    format!(
                        "{}{}{}",
                        pkt(&format!("want {want_oid} include-tag side-band-64k\n")),
                        "0000",
                        pkt("done\n")
                    )
                })
                .send()
                .await
                .expect("second include-tag probe");
            let second_bytes = second.bytes().await.expect("second probe body");
            let mut pack: Vec<u8> = Vec::new();
            let mut offset = 0usize;
            while offset + 4 <= second_bytes.len() {
                let header =
                    String::from_utf8_lossy(&second_bytes[offset..offset + 4]).to_string();
                offset += 4;
                if header == "0000" {
                    continue;
                }
                let Ok(len) = usize::from_str_radix(&header, 16) else {
                    break;
                };
                if len == 0 || offset + len - 4 > second_bytes.len() {
                    break;
                }
                let payload = &second_bytes[offset..offset + len - 4];
                offset += len - 4;
                if payload.first() == Some(&1) {
                    pack.extend_from_slice(&payload[1..]);
                }
            }
            std::fs::write(
                fixture.shared.path().join("deleted-tag-probe.pack"),
                &pack,
            )
            .expect("write deleted-tag pack");
            fixture.git(&[
                "-C",
                "iso-include-tag",
                "index-pack",
                "../deleted-tag-probe.pack",
            ]);
            let second_listing = fixture.git_text(&[
                "-C",
                "iso-include-tag",
                "verify-pack",
                "-v",
                "../deleted-tag-probe.idx",
            ]);
            let tag_after_delete = second_listing
                .lines()
                .any(|line| line.split_whitespace().next() == Some(tag_oid.as_str()));
            eprintln!(
                "FIX13_INCLUDE_TAG_DELETED residue_rows={residue_rows} tag_in_pack={tag_after_delete}"
            );
            assert!(
                !tag_after_delete,
                "FIX13_INCLUDE_TAG a tag whose ref was deleted must not be attached"
            );

            // AC-5: a tag pointing at a commit outside the requested closure must
            // not be attached, even though its ref exists and is authorised.
            fixture.git(&[
                "-C",
                "import-depth-work",
                "checkout",
                "-q",
                "-b",
                "fix13-side",
            ]);
            std::fs::write(
                fixture.shared.path().join("import-depth-work/side.txt"),
                b"FIX13 side\n",
            )
            .expect("write side file");
            fixture.git(&["-C", "import-depth-work", "add", "side.txt"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "FIX13 side commit",
            ]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                "HEAD:refs/heads/fix13-side",
            ]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "tag.gpgsign=false",
                "tag",
                "-a",
                "fix13-outside",
                "-m",
                "FIX13 outside closure",
            ]);
            let outside_oid =
                fixture.git_text(&["-C", "import-depth-work", "rev-parse", "fix13-outside"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                "refs/tags/fix13-outside",
            ]);

            let outside_bytes = reqwest::Client::new()
                .post(git_cli::mega2_host_http_url(
                    fixture.port,
                    "/third-party/mtr94-control.git/git-upload-pack",
                ))
                .header("content-type", "application/x-git-upload-pack-request")
                .body({
                    let pkt = |line: &str| format!("{:04x}{line}", line.len() + 4);
                    format!(
                        "{}{}{}",
                        pkt(&format!("want {want_oid} include-tag side-band-64k\n")),
                        "0000",
                        pkt("done\n")
                    )
                })
                .send()
                .await
                .expect("outside-closure probe");
            let outside_raw = outside_bytes.bytes().await.expect("outside probe body");
            let mut pack: Vec<u8> = Vec::new();
            let mut offset = 0usize;
            while offset + 4 <= outside_raw.len() {
                let header = String::from_utf8_lossy(&outside_raw[offset..offset + 4]).to_string();
                offset += 4;
                if header == "0000" {
                    continue;
                }
                let Ok(len) = usize::from_str_radix(&header, 16) else {
                    break;
                };
                if len == 0 || offset + len - 4 > outside_raw.len() {
                    break;
                }
                let payload = &outside_raw[offset..offset + len - 4];
                offset += len - 4;
                if payload.first() == Some(&1) {
                    pack.extend_from_slice(&payload[1..]);
                }
            }
            std::fs::write(
                fixture.shared.path().join("outside-tag-probe.pack"),
                &pack,
            )
            .expect("write outside-tag pack");
            fixture.git(&[
                "-C",
                "iso-include-tag",
                "index-pack",
                "../outside-tag-probe.pack",
            ]);
            let outside_listing = fixture.git_text(&[
                "-C",
                "iso-include-tag",
                "verify-pack",
                "-v",
                "../outside-tag-probe.idx",
            ]);
            let outside_in_pack = outside_listing
                .lines()
                .any(|line| line.split_whitespace().next() == Some(outside_oid.as_str()));
            eprintln!("FIX13_INCLUDE_TAG_OUTSIDE tag_in_pack={outside_in_pack}");
            assert!(
                !outside_in_pack,
                "FIX13_INCLUDE_TAG a tag outside the closure must not be attached"
            );

            // AC-5: a nested chain (`outer -> inner -> commit`) must attach both
            // tag objects, and must do so regardless of row order.
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "tag.gpgsign=false",
                "tag",
                "-a",
                "fix13-inner",
                "-m",
                "FIX13 inner",
                &want_oid,
            ]);
            let inner_oid =
                fixture.git_text(&["-C", "import-depth-work", "rev-parse", "fix13-inner"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "tag.gpgsign=false",
                "tag",
                "-a",
                "fix13-outer",
                "-m",
                "FIX13 outer",
                &inner_oid,
            ]);
            let outer_oid =
                fixture.git_text(&["-C", "import-depth-work", "rev-parse", "fix13-outer"]);
            fixture.git(&[
                "-C",
                "import-depth-work",
                "push",
                &import_url,
                "refs/tags/fix13-inner",
                "refs/tags/fix13-outer",
            ]);
            // The previous pushes left a side branch and an outside tag; fetch the
            // same commit again so the comparison is only about the chain.
            let nested_pack = fixture
                .crafted_include_tag_pack("/third-party/mtr94-control.git", &want_oid)
                .await;
            std::fs::write(fixture.shared.path().join("nested-tag.pack"), &nested_pack)
                .expect("write nested pack");
            fixture.git(&["-C", "iso-include-tag", "index-pack", "../nested-tag.pack"]);
            let nested_listing = fixture.git_text(&[
                "-C",
                "iso-include-tag",
                "verify-pack",
                "-v",
                "../nested-tag.idx",
            ]);
            let has = |oid: &str| {
                nested_listing
                    .lines()
                    .any(|line| line.split_whitespace().next() == Some(oid))
            };
            let inner_in = has(&inner_oid);
            let outer_in = has(&outer_oid);
            eprintln!("FIX13_INCLUDE_TAG_NESTED inner={inner_in} outer={outer_in}");
            assert!(
                inner_in && outer_in,
                "FIX13_INCLUDE_TAG a nested chain must attach both tag objects"
            );

            // VER-1's SSH dimension: SSH is a separate service process, so the

            // Endpoint-level 503: while the ref view is locked the service cannot
            // read it, and the request must answer 503 rather than 400 or a hang.
            // Previously only the status mapping was proven, not the endpoint.
            let lock_txn = db.begin().await.expect("lock transaction");
            sea_orm::ConnectionTrait::execute_unprepared(
                &lock_txn,
                "LOCK TABLE import_refs IN ACCESS EXCLUSIVE MODE",
            )
            .await
            .expect("exclusive lock on import_refs");
            let locked_response = reqwest::Client::new()
                .post(git_cli::mega2_host_http_url(
                    fixture.port,
                    "/third-party/mtr94-control.git/git-upload-pack",
                ))
                .header("content-type", "application/x-git-upload-pack-request")
                .body({
                    let pkt = |line: &str| format!("{:04x}{line}", line.len() + 4);
                    format!("{}{}", pkt(&format!("want {want_oid}\n")), "0000",)
                })
                .send()
                .await
                .expect("locked fetch request");
            let locked_status = locked_response.status();
            lock_txn.rollback().await.expect("release ref lock");
            eprintln!("FIX13_ENDPOINT_503 status={locked_status}");
            assert_eq!(
                locked_status.as_u16(),
                503,
                "a blocked ref read must answer 503 at the endpoint"
            );

            // AC-7's control: the code clone must not change when trace data is
            // actually added between the two observations. The fixture seeds the
            // stream with `tip_oid = NULL`, so it is populated here and the same
            // code path is cloned again.
            let code_before = fixture
                .git_text(&["-C", "iso-default", "rev-list", "--objects", "--all"])
                .lines()
                .count();
            let populated = scalar(
                &db,
                &format!(
                    "UPDATE trace_stream SET tip_oid = '{}' WHERE id = '{}' RETURNING id AS value",
                    want_oid, fixture.scope
                ),
            )
            .await;
            assert_eq!(
                populated, fixture.scope,
                "FIX13_AC7 the trace stream must be populated for the comparison"
            );
            fixture.git(&["clone", &url, "iso-traces-populated"]);
            let after_listing =
                fixture.git_text(&["-C", "iso-traces-populated", "rev-list", "--objects", "--all"]);
            let code_after = after_listing.lines().count();
            let populated_traced = after_listing
                .lines()
                .any(|line| line.to_ascii_lowercase().contains("traces"));
            eprintln!(
                "FIX13_AC7_ADDED before={code_before} after={code_after} traced={populated_traced}"
            );
            assert_eq!(
                code_after, code_before,
                "FIX13_AC7 adding trace data must not change the code clone"
            );
            assert!(
                !populated_traced,
                "FIX13_AC8 the code clone must not carry trace entries after data was added"
            );

            // fixture is switched over only after every HTTP arm has run.
            fixture.start_ssh(true, false).await;
            let ssh_clone = fixture.ssh_git(&[
                "-c",
                "protocol.version=0",
                "clone",
                &fixture.ssh_url("/project/control.git"),
                "iso-ssh",
            ]);
            assert!(
                ssh_clone.status.success(),
                "FIX13_SSH ssh clone failed: {}",
                String::from_utf8_lossy(&ssh_clone.stderr)
            );
            let ssh_listing =
                fixture.git_text(&["-C", "iso-ssh", "rev-list", "--objects", "--all"]);
            let ssh_traced: Vec<&str> = ssh_listing
                .lines()
                .filter(|line| line.to_ascii_lowercase().contains("traces"))
                .collect();
            eprintln!(
                "FIX13_SSH objects={} traces={}",
                ssh_listing.lines().count(),
                ssh_traced.len()
            );
            assert!(
                ssh_traced.is_empty(),
                "FIX13_SSH the code clone must not contain trace entries: {ssh_traced:?}"
            );

            // The SSH transport must behave like HTTP across modes, not just for a
            // plain clone: bare and depth-limited clones are checked too.
            for (dir, mode_flags) in [
                ("iso-ssh-bare", vec!["--bare"]),
                ("iso-ssh-depth1", vec!["--depth=1"]),
                ("iso-ssh-no-tags", vec!["--no-tags"]),
                ("iso-ssh-blobless", vec!["--filter=blob:none"]),
                (
                    "iso-ssh-v2-blobless",
                    vec!["-c", "protocol.version=2", "--filter=blob:none"],
                ),
            ] {
                // `-c` options must precede the subcommand, while clone flags like
                // `--depth=1` must follow it. Split the mode flags accordingly.
                let mut args: Vec<String> = vec!["-c".into(), "protocol.version=0".into()];
                let mut clone_flags: Vec<String> = Vec::new();
                let mut index = 0;
                while index < mode_flags.len() {
                    if mode_flags[index] == "-c" {
                        args.push("-c".into());
                        args.push(mode_flags[index + 1].into());
                        index += 2;
                    } else {
                        clone_flags.push(mode_flags[index].into());
                        index += 1;
                    }
                }
                args.push("clone".into());
                args.extend(clone_flags);
                args.push(fixture.ssh_url("/project/control.git"));
                args.push(dir.into());
                let arg_refs: Vec<&str> = args.iter().map(String::as_str).collect();
                let clone = fixture.ssh_git(&arg_refs);
                assert!(
                    clone.status.success(),
                    "FIX13_SSH {dir} clone failed: {}",
                    String::from_utf8_lossy(&clone.stderr)
                );
                let listing = fixture.git_text(&["-C", dir, "rev-list", "--objects", "--all"]);
                let traced: Vec<&str> = listing
                    .lines()
                    .filter(|line| line.to_ascii_lowercase().contains("traces"))
                    .collect();
                let commits = fixture.git_text(&["-C", dir, "rev-list", "--count", "--all"]);
                eprintln!(
                    "FIX13_SSH_MODE {dir} objects={} commits={commits} traces={}",
                    listing.lines().count(),
                    traced.len()
                );
                assert!(
                    traced.is_empty(),
                    "FIX13_SSH {dir} must not contain trace entries: {traced:?}"
                );
                if dir == "iso-ssh-depth1" {
                    assert_eq!(commits, "1", "FIX13_SSH depth=1 over SSH must carry one commit");
                }
                // The SSH arms must not diverge from the HTTP baseline either: the
                // code view carries the same objects regardless of transport.
                assert_eq!(
                    listing.lines().count(),
                    baseline_objects,
                    "FIX13_SSH {dir} object count must match the HTTP default arm"
                );
            }
        })
        .catch_unwind()
        .await;
        fixture.stop();
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            let logs = fixture.temp.keep();
            eprintln!("code-clone isolation fixture logs: {}", logs.display());
            std::panic::resume_unwind(panic);
        }
        closed.expect("close isolation pool");
    }

    pub async fn code_clone_isolation_exact_pack_matrix() {
        for format in ["sha1", "sha256"] {
            verify_import_repo_exact_pack_matrix(format).await;
        }
    }

    async fn verify_import_repo_exact_pack_matrix(format: &str) {
        const TRACE_SENTINEL: &[u8] = b"MTR13_UNIQUE_TRACES_ONLY_SENTINEL_PAYLOAD\n";

        fn batch_objects(mut bytes: &[u8]) -> BTreeMap<String, (String, Vec<u8>)> {
            let mut objects = BTreeMap::new();
            while !bytes.is_empty() {
                let newline = bytes
                    .iter()
                    .position(|byte| *byte == b'\n')
                    .expect("batch header");
                let header = std::str::from_utf8(&bytes[..newline]).expect("batch header UTF-8");
                let fields: Vec<_> = header.split_whitespace().collect();
                assert_eq!(
                    fields.len(),
                    3,
                    "unexpected cat-file batch header: {header}"
                );
                let size: usize = fields[2].parse().expect("batch object size");
                bytes = &bytes[newline + 1..];
                assert!(
                    bytes.len() > size && bytes[size] == b'\n',
                    "truncated batch object"
                );
                assert!(
                    objects
                        .insert(
                            fields[0].to_owned(),
                            (fields[1].to_owned(), bytes[..size].to_vec())
                        )
                        .is_none(),
                    "duplicate batch object {}",
                    fields[0]
                );
                bytes = &bytes[size + 1..];
            }
            objects
        }

        #[derive(Clone, Default)]
        struct ClientBefore {
            pack_fingerprints: BTreeMap<PathBuf, String>,
            odb: BTreeSet<String>,
        }

        fn pack_fingerprints(root: &Path, bare: bool) -> BTreeMap<PathBuf, String> {
            let pack_dir = root.join(if bare {
                "objects/pack"
            } else {
                ".git/objects/pack"
            });
            if !pack_dir.exists() {
                return BTreeMap::new();
            }
            fs::read_dir(&pack_dir)
                .expect("read pre-request pack directory")
                .map(|entry| entry.expect("pre-request pack entry").path())
                .filter(|path| {
                    matches!(
                        path.extension().and_then(|ext| ext.to_str()),
                        Some("pack" | "idx")
                    )
                })
                .map(|path| {
                    let hash = hex::encode(Sha256::digest(
                        fs::read(&path).expect("read pre-request pack or index"),
                    ));
                    (path, hash)
                })
                .collect()
        }

        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = Fixture::new(&db).await;
        fixture.object_format = format.to_owned();
        let result = AssertUnwindSafe(async {
            fixture.seed_ssh(&db).await;
            let mut init = fixture.command(false, "trunk", "/third-party");
            init.args(["service", "init", "--yes"]);
            OwnedChild::spawn(&mut init).require_success().await;
            fixture.start(true, "trunk", "/third-party").await;

            let repo_path = "/third-party/mtr13-iso.git";
            let http_url = git_cli::mega2_http_url(fixture.port, repo_path);

            fixture.git(&[
                "init",
                "-q",
                "--initial-branch=main",
                &format!("--object-format={format}"),
                "mtr13-work",
            ]);
            let work_dir = fixture.shared.path().join("mtr13-work");
            fs::create_dir_all(work_dir.join("sub")).expect("create sub dir");
            fs::write(
                work_dir.join("sub/transient.txt"),
                b"MTR13 transient parent-only blob\n",
            )
            .expect("write transient.txt");
            fs::write(
                work_dir.join("shared.txt"),
                b"MTR13 shared code and trace blob\n",
            )
            .expect("write shared.txt");
            fixture.git(&["-C", "mtr13-work", "add", "."]);
            fixture.git(&[
                "-C",
                "mtr13-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "MTR13 c1 base",
            ]);
            let c1 = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD"]);
            let t1 = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD^{tree}"]);
            let sub1 = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD:sub"]);
            let b_transient =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD:sub/transient.txt"]);
            let b_shared =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD:shared.txt"]);

            fixture.git(&[
                "-C",
                "mtr13-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "tag.gpgsign=false",
                "tag",
                "-a",
                "v1-parent",
                "-m",
                "tag on c1",
                &c1,
            ]);
            let v1_parent_oid =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "v1-parent"]);

            // Push c1 + v1-parent first and create loose-object incremental base clones at c1.
            fixture.git(&[
                "-C",
                "mtr13-work",
                "push",
                &http_url,
                "HEAD:refs/heads/main",
                "refs/tags/v1-parent",
            ]);
            fixture.git(&[
                "-c",
                "fetch.unpackLimit=999999",
                "-c",
                "transfer.unpackLimit=999999",
                "clone",
                "--single-branch",
                "--branch",
                "main",
                &http_url,
                "inc-base",
            ]);
            fixture.git(&[
                "-c",
                "fetch.unpackLimit=999999",
                "-c",
                "transfer.unpackLimit=999999",
                "clone",
                "--single-branch",
                "--branch",
                "main",
                "--no-tags",
                &http_url,
                "inc-base-notags",
            ]);

            // Commit 2 (c2) on main: remove transient.txt, add sub/keep.txt and readme.txt.
            fixture.git(&["-C", "mtr13-work", "rm", "-q", "sub/transient.txt"]);
            fs::create_dir_all(work_dir.join("sub")).expect("recreate sub dir");
            fs::write(work_dir.join("sub/keep.txt"), b"MTR13 keep in c2\n")
                .expect("write keep.txt");
            fs::write(work_dir.join("readme.txt"), b"MTR13 readme in c2\n")
                .expect("write readme.txt");
            fixture.git(&["-C", "mtr13-work", "add", "."]);
            fixture.git(&[
                "-C",
                "mtr13-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "MTR13 c2 tip",
            ]);
            let c2 = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD"]);
            let t2 = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD^{tree}"]);
            let sub2 = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD:sub"]);
            let b_keep =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD:sub/keep.txt"]);
            let b_readme =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD:readme.txt"]);

            for (name, target, msg) in [
                ("v2-commit", c2.as_str(), "tag on c2 commit"),
                ("v2-nested-inner", c2.as_str(), "inner nested tag on c2"),
                ("v2-tree", t2.as_str(), "tag on c2 root tree"),
                ("v2-blob", b_readme.as_str(), "tag on c2 readme blob"),
                ("v-deleted", c2.as_str(), "tag whose ref will be deleted"),
            ] {
                fixture.git(&[
                    "-C",
                    "mtr13-work",
                    "-c",
                    "user.name=Traces Fixture",
                    "-c",
                    "user.email=traces@example.invalid",
                    "-c",
                    "tag.gpgsign=false",
                    "tag",
                    "-a",
                    name,
                    "-m",
                    msg,
                    target,
                ]);
            }
            let v2_commit_oid =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "v2-commit"]);
            let v2_inner_oid =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "v2-nested-inner"]);
            fixture.git(&[
                "-C",
                "mtr13-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "tag.gpgsign=false",
                "tag",
                "-a",
                "v2-nested-outer",
                "-m",
                "outer nested tag",
                &v2_inner_oid,
            ]);
            let v2_outer_oid =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "v2-nested-outer"]);
            let v2_tree_oid = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "v2-tree"]);
            let v2_blob_oid = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "v2-blob"]);
            let v_deleted_oid =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "v-deleted"]);

            // Unrelated side branch with its own annotated tag `v-outside`.
            fixture.git(&["-C", "mtr13-work", "checkout", "-q", "--orphan", "side"]);
            fixture.git(&["-C", "mtr13-work", "rm", "-rf", "-q", "."]);
            fs::write(work_dir.join("side.txt"), b"MTR13 side branch\n").expect("write side.txt");
            fixture.git(&["-C", "mtr13-work", "add", "side.txt"]);
            fixture.git(&[
                "-C",
                "mtr13-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "MTR13 side commit",
            ]);
            let c_side = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD"]);
            let t_side = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD^{tree}"]);
            let b_side = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD:side.txt"]);
            fixture.git(&[
                "-C",
                "mtr13-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "tag.gpgsign=false",
                "tag",
                "-a",
                "v-outside",
                "-m",
                "tag on side branch",
                &c_side,
            ]);
            let v_outside_oid =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "v-outside"]);

            fixture.git(&[
                "-C",
                "mtr13-work",
                "push",
                &http_url,
                &format!("{c2}:refs/heads/main"),
                "refs/tags/v2-commit",
                "refs/tags/v2-nested-inner",
                "refs/tags/v2-nested-outer",
                "refs/tags/v2-tree",
                "refs/tags/v2-blob",
                "refs/tags/v-outside",
                "refs/tags/v-deleted",
            ]);
            // Delete refs/tags/v-deleted so its row in git_tag is unreferenced.
            fixture.git(&[
                "-C",
                "mtr13-work",
                "push",
                &http_url,
                ":refs/tags/v-deleted",
            ]);

            let set_of = |items: &[&str]| -> BTreeSet<String> {
                items.iter().map(|s| (*s).to_owned()).collect()
            };
            let union_of = |a: &BTreeSet<String>, b: &BTreeSet<String>| -> BTreeSet<String> {
                a.union(b).cloned().collect()
            };

            let c1_objs = set_of(&[&c1, &t1, &sub1, &b_transient, &b_shared]);
            let c2_only_objs = set_of(&[&c2, &t2, &sub2, &b_keep, &b_readme]);
            let main_objs = union_of(&c1_objs, &c2_only_objs);
            let side_objs = set_of(&[&c_side, &t_side, &b_side]);
            let main_tags = set_of(&[
                &v1_parent_oid,
                &v2_commit_oid,
                &v2_inner_oid,
                &v2_outer_oid,
                &v2_tree_oid,
                &v2_blob_oid,
            ]);
            let main_with_tags = union_of(&main_objs, &main_tags);
            let c2_shallow_objs = set_of(&[&c2, &t2, &sub2, &b_keep, &b_readme, &b_shared]);
            let c2_shallow_tags = set_of(&[
                &v2_commit_oid,
                &v2_inner_oid,
                &v2_outer_oid,
                &v2_tree_oid,
                &v2_blob_oid,
            ]);
            let shallow_with_tags = union_of(&c2_shallow_objs, &c2_shallow_tags);
            let main_blobless_objs = set_of(&[&c1, &c2, &t1, &sub1, &t2, &sub2]);
            let main_blobless_tags = set_of(&[
                &v1_parent_oid,
                &v2_commit_oid,
                &v2_inner_oid,
                &v2_outer_oid,
                &v2_tree_oid,
            ]);
            let blobless_v2_with_tags = union_of(&main_blobless_objs, &main_blobless_tags);
            let mirror_all_objs = {
                let mut m = union_of(&main_with_tags, &side_objs);
                m.insert(v_outside_oid.clone());
                m
            };
            let inc_with_tags = union_of(&c2_only_objs, &c2_shallow_tags);

            let source_objects = batch_objects(&fixture.git(&[
                "-C", "mtr13-work", "cat-file", "--batch-all-objects", "--batch",
            ]));
            let wire_packs = std::cell::RefCell::new(BTreeMap::<String, PathBuf>::new());
            let client_before = std::cell::RefCell::new(BTreeMap::<String, ClientBefore>::new());
            let verify_pack_and_odb = |fixture: &Fixture,
                                       dir: &str,
                                       bare: bool,
                                       expected_pack: &BTreeSet<String>,
                                       expected_odb: &BTreeSet<String>,
                                       forbidden: &[&str],
                                       check_fsck: bool,
                                       check_c2_tags: bool,
                                       has_blob_tag: bool| {
                let pack_dir = fixture.shared.path().join(dir).join(if bare {
                    "objects/pack"
                } else {
                    ".git/objects/pack"
                });
                let before = client_before.borrow().get(dir).cloned().unwrap_or_default();
                for (path, expected_hash) in &before.pack_fingerprints {
                    let bytes = fs::read(path).expect("original pack or index must remain present");
                    assert_eq!(
                        hex::encode(Sha256::digest(bytes)), *expected_hash,
                        "MTR13_OLD_PACK {format} {dir} original pack/index changed: {}", path.display()
                    );
                }
                assert_eq!(
                    before.odb.union(expected_pack).cloned().collect::<BTreeSet<_>>(), *expected_odb,
                    "MTR13_ODB_UNION {format} {dir} expected ODB must be request-before ODB union exact received E"
                );
                let mut pack_files: Vec<PathBuf> = fs::read_dir(&pack_dir)
                    .unwrap_or_else(|e| panic!("read pack dir {}: {e}", pack_dir.display()))
                    .filter_map(|entry| {
                        let path = entry.ok()?.path();
                        if path.extension().and_then(|s| s.to_str()) == Some("pack")
                            && !before.pack_fingerprints.contains_key(&path)
                        {
                            Some(path)
                        } else {
                            None
                        }
                    })
                    .collect();
                pack_files.sort();
                assert_eq!(
                    pack_files.len(),
                    1,
                    "MTR13_EXACT_PACK {format} {dir} must receive exactly 1 new .pack file, found {pack_files:?}"
                );
                let pack_path = &pack_files[0];
                let pack_bytes = fs::read(pack_path).expect("read .pack bytes");
                assert!(
                    pack_bytes.len() >= 12 && &pack_bytes[0..4] == b"PACK",
                    "MTR13_EXACT_PACK {format} {dir} invalid PACK magic"
                );
                if let Some(wire_path) = wire_packs.borrow().get(dir) {
                    let wire_bytes = fs::read(wire_path).expect("read received wire PACK");
                    assert!(
                        wire_bytes == pack_bytes,
                        "MTR13_WIRE_PACK {format} {dir} received bytes differ from the sole indexed PACK: wire={} stored={}",
                        wire_bytes.len(), pack_bytes.len()
                    );
                } else {
                    assert!(dir.ends_with("-pre-trace"), "matrix case {dir} lacks wire capture");
                }
                let version = u32::from_be_bytes(pack_bytes[4..8].try_into().unwrap());
                let header_count =
                    u32::from_be_bytes(pack_bytes[8..12].try_into().unwrap()) as usize;
                assert_eq!(version, 2, "MTR13_EXACT_PACK {format} {dir} pack version");
                assert_eq!(
                    header_count,
                    expected_pack.len(),
                    "MTR13_EXACT_PACK {format} {dir} 12-byte PACK header count ({header_count}) != expected ({})",
                    expected_pack.len()
                );
                assert!(
                    !pack_bytes
                        .windows(TRACE_SENTINEL.len())
                        .any(|w| w == TRACE_SENTINEL),
                    "MTR13_AC8 {format} {dir} raw .pack bytes leaked trace sentinel payload"
                );

                let idx_name = pack_path
                    .with_extension("idx")
                    .file_name()
                    .unwrap()
                    .to_string_lossy()
                    .to_string();
                let rel_idx = if bare {
                    format!("objects/pack/{idx_name}")
                } else {
                    format!(".git/objects/pack/{idx_name}")
                };
                let verify_out = fixture.git_text(&["-C", dir, "verify-pack", "-v", &rel_idx]);
                let verify_vec: Vec<String> = verify_out
                    .lines()
                    .filter_map(|line| {
                        let first = line.split_whitespace().next()?;
                        if matches!(first.len(), 40 | 64)
                            && first.chars().all(|c| c.is_ascii_hexdigit())
                        {
                            Some(first.to_owned())
                        } else {
                            None
                        }
                    })
                    .collect();
                assert_eq!(
                    verify_vec.len(),
                    header_count,
                    "MTR13_EXACT_PACK {format} {dir} verify-pack entry count != 12-byte header count"
                );
                let verify_set: BTreeSet<String> = verify_vec.into_iter().collect();
                assert_eq!(
                    &verify_set, expected_pack,
                    "MTR13_EXACT_PACK {format} {dir} verify-pack object set mismatch"
                );

                let odb_out = fixture.git_text(&[
                    "-C",
                    dir,
                    "cat-file",
                    "--batch-all-objects",
                    "--batch-check=%(objectname)",
                ]);
                let odb_set: BTreeSet<String> = odb_out
                    .lines()
                    .filter(|l| !l.trim().is_empty())
                    .map(|l| l.trim().to_owned())
                    .collect();
                assert_eq!(
                    &odb_set, expected_odb,
                    "MTR13_AC6 {format} {dir} client ODB object set mismatch"
                );
                let odb_objects = batch_objects(&fixture.git(&[
                    "-C", dir, "cat-file", "--batch-all-objects", "--batch",
                ]));
                assert_eq!(odb_objects.keys().cloned().collect::<BTreeSet<_>>(), *expected_odb);
                for (oid, object) in &odb_objects {
                    assert_eq!(Some(object), source_objects.get(oid), "MTR13_OBJECT_BYTES {format} {dir} {oid}");
                    assert!(
                        !object.1.windows(TRACE_SENTINEL.len()).any(|bytes| bytes == TRACE_SENTINEL),
                        "MTR13_AC8 {format} {dir} decoded object {oid} contains trace sentinel"
                    );
                }
                for bad in forbidden {
                    assert!(
                        !verify_set.contains(*bad) && !odb_set.contains(*bad),
                        "MTR13_ISOLATION {format} {dir} leaked forbidden object {bad}"
                    );
                }
                eprintln!(
                    "MTR13_CASE_OK format={format} case={dir} pack_objects={} odb_objects={} pack_sha256={}",
                    verify_set.len(), odb_set.len(), hex::encode(Sha256::digest(&pack_bytes))
                );
                if check_fsck {
                    fixture.git(&["-C", dir, "fsck", "--strict"]);
                }
                if check_c2_tags {
                    assert_eq!(
                        fixture.git_text(&["-C", dir, "rev-parse", "v2-commit^{}"]),
                        c2,
                        "MTR13_AC5 {format} {dir} peel v2-commit"
                    );
                    assert_eq!(
                        fixture.git_text(&["-C", dir, "rev-parse", "v2-nested-outer^{}"]),
                        c2,
                        "MTR13_AC5 {format} {dir} peel v2-nested-outer"
                    );
                    assert_eq!(
                        fixture.git_text(&["-C", dir, "rev-parse", "v2-tree^{}"]),
                        t2,
                        "MTR13_AC5 {format} {dir} peel v2-tree"
                    );
                    if has_blob_tag {
                        assert_eq!(
                            fixture.git_text(&["-C", dir, "rev-parse", "v2-blob^{}"]),
                            b_readme,
                            "MTR13_AC5 {format} {dir} peel v2-blob"
                        );
                    }
                }
            };

            // AC-7 baseline clone BEFORE publishing any trace data.
            let pre_trace_dir = format!("mtr13-{format}-pre-trace");
            fixture.git(&[
                "-c",
                "fetch.unpackLimit=1",
                "-c",
                "transfer.unpackLimit=1",
                "clone",
                "--single-branch",
                "--branch",
                "main",
                &http_url,
                &pre_trace_dir,
            ]);
            verify_pack_and_odb(
                &fixture,
                &pre_trace_dir,
                false,
                &main_with_tags,
                &main_with_tags,
                &[&c_side, &v_outside_oid, &v_deleted_oid],
                true,
                true,
                true,
            );

            // Publish trace data on both legacy `refs/libra/traces` (sharing `b_shared`
            // with code while adding `TRACE_SENTINEL`) and `.traces` (`trace_stream.tip_oid`).
            fixture.git(&[
                "-C",
                "mtr13-work",
                "checkout",
                "-q",
                "--orphan",
                "trace-orphan",
            ]);
            fixture.git(&["-C", "mtr13-work", "rm", "-rf", "-q", "."]);
            fs::write(
                work_dir.join("shared.txt"),
                b"MTR13 shared code and trace blob\n",
            )
            .expect("write shared trace blob");
            fs::write(work_dir.join("trace-only.txt"), TRACE_SENTINEL)
                .expect("write trace sentinel blob");
            fixture.git(&["-C", "mtr13-work", "add", "."]);
            fixture.git(&[
                "-C",
                "mtr13-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "MTR13 legacy trace commit",
            ]);
            let c_trace = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD"]);
            let t_trace = fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD^{tree}"]);
            let b_trace =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD:trace-only.txt"]);
            let b_trace_shared =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "HEAD:shared.txt"]);
            assert_eq!(
                b_trace_shared, b_shared,
                "trace history must share b_shared with code"
            );
            fixture.git(&[
                "-C",
                "mtr13-work",
                "-c",
                "user.name=Traces Fixture",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "tag.gpgsign=false",
                "tag",
                "-a",
                "v-trace-tag",
                "-m",
                "tag on trace commit",
                &c_trace,
            ]);
            let v_trace_tag_oid =
                fixture.git_text(&["-C", "mtr13-work", "rev-parse", "v-trace-tag"]);
            fixture.git(&[
                "-C",
                "mtr13-work",
                "push",
                "--no-thin",
                &http_url,
                &format!("{c_trace}:refs/libra/traces"),
                "refs/tags/v-trace-tag",
            ]);
            fixture.git(&[
                "-C",
                "mtr13-work",
                "push",
                &http_url,
                ":refs/tags/v-trace-tag",
            ]);

            let principal = Uuid::new_v4().to_string();
            let target = Uuid::new_v4().to_string();
            let stream_id = Uuid::new_v4().to_string();
            trace_principal::ActiveModel {
                id: Set(principal.clone()),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(&db)
            .await
            .expect("seed mtr13 trace principal");
            trace_target::ActiveModel {
                id: Set(target.clone()),
                target_kind: Set("import".to_owned()),
                project_path: Set("/third-party/mtr13-iso".to_owned()),
                backing_import_repo_id: Set(None),
                active: Set(true),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(&db)
            .await
            .expect("seed mtr13 trace target");
            trace_stream::ActiveModel {
                id: Set(stream_id),
                principal_id: Set(principal),
                target_id: Set(target),
                source_repo_id: Set("mtr13-source".to_owned()),
                epoch_id: Set(Uuid::new_v4().to_string()),
                hash_kind: Set(format.to_owned()),
                tip_oid: Set(Some(c_trace.clone())),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(&db)
            .await
            .expect("seed mtr13 populated trace stream");

            let forbidden_trace_and_deleted = [
                c_trace.as_str(),
                t_trace.as_str(),
                b_trace.as_str(),
                v_trace_tag_oid.as_str(),
                v_deleted_oid.as_str(),
            ];
            let forbidden_single_branch = [
                c_trace.as_str(),
                t_trace.as_str(),
                b_trace.as_str(),
                v_trace_tag_oid.as_str(),
                v_deleted_oid.as_str(),
                c_side.as_str(),
                t_side.as_str(),
                b_side.as_str(),
                v_outside_oid.as_str(),
            ];

            for transport in ["http", "ssh"] {
                if transport == "ssh" {
                    fixture.start_ssh(true, false).await;
                }
                let remote_url = if transport == "http" {
                    git_cli::mega2_http_url(fixture.port, repo_path)
                } else {
                    fixture.ssh_url(repo_path)
                };
                let run_git = |fixture: &Fixture, args: &[&str]| {
                    let dir = if args.contains(&"fetch") {
                        let at = args.iter().position(|arg| *arg == "-C").expect("fetch directory");
                        args[at + 1]
                    } else {
                        *args.last().expect("clone directory")
                    };
                    let before = if args.contains(&"fetch") {
                        let root = fixture.shared.path().join(dir);
                        assert!(root.join(".git").is_dir(), "incremental client must already exist");
                        let odb = fixture.git_text(&[
                            "-C", dir, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)",
                        ]).lines().map(str::to_owned).collect();
                        ClientBefore { pack_fingerprints: pack_fingerprints(&root, false), odb }
                    } else {
                        assert!(!fixture.shared.path().join(dir).exists(), "clone client must be new");
                        ClientBefore::default()
                    };
                    assert!(client_before.borrow_mut().insert(dir.to_owned(), before.clone()).is_none());
                    let packet_path = fixture.shared.path().join(format!("{dir}.packet"));
                    let wire_path = fixture.shared.path().join(format!("{dir}.wire-pack"));
                    let work_root = git_cli::git_cli_workdir().canonicalize().expect("shared work root");
                    let case_root = fixture.shared.path().canonicalize().expect("case root");
                    let relative = case_root.strip_prefix(&work_root).expect("case inside shared work root");
                    let (packet_runner_path, wire_runner_path) =
                        if git_cli::mega2_reachable_host() == git_cli::HOST_LOOPBACK {
                            (
                                packet_path.to_string_lossy().into_owned(),
                                wire_path.to_string_lossy().into_owned(),
                            )
                        } else {
                            (
                                format!("/work/{}/{dir}.packet", relative.display()),
                                format!("/work/{}/{dir}.wire-pack", relative.display()),
                            )
                        };
                    let quote = |value: &str| format!("'{}'", value.replace('\'', "'\\''"));
                    let alias = format!(
                        "alias.mtr13-wire=!GIT_TRACE_PACKET={} GIT_TRACE_PACKFILE={} GIT_NO_LAZY_FETCH=1 git",
                        quote(&packet_runner_path), quote(&wire_runner_path)
                    );
                    let mut traced_args = vec!["-c", alias.as_str(), "mtr13-wire"];
                    traced_args.extend_from_slice(args);
                    let out = if transport == "http" {
                        git_cli::git_cli_no_auth(fixture.shared.path(), &traced_args)
                    } else {
                        fixture.ssh_git(&traced_args)
                    };
                    assert!(
                        out.status.success(),
                        "MTR13_WIRE {format} {transport} {args:?} failed: {}",
                        String::from_utf8_lossy(&out.stderr)
                    );
                    let packet = fs::read_to_string(&packet_path).expect("read packet negotiation");
                    let sent: Vec<_> = packet.lines().filter_map(|line| line.split_once("> ").map(|(_, payload)| payload)).collect();
                    let version_two = packet.lines().any(|line| line.split_once("< ").is_some_and(|(_, payload)| payload == "version 2"));
                    let want_count = sent.iter().filter(|payload| payload.starts_with("want ")).count();
                    let have_oids: BTreeSet<String> = sent.iter().filter_map(|payload| {
                        payload.strip_prefix("have ").map(|oid| oid.split_whitespace().next().expect("have OID").to_owned())
                    }).collect();
                    if args.contains(&"fetch") {
                        assert_eq!(have_oids, BTreeSet::from([c1.clone()]), "MTR13_ACTUAL_HAVE {dir} incremental request must name the c1 baseline commit");
                        let mut have_odb = c1_objs.clone();
                        if !args.contains(&"--no-tags") {
                            have_odb.insert(v1_parent_oid.clone());
                        }
                        assert_eq!(before.odb, have_odb, "MTR13_ACTUAL_HAVE {dir} pre-request ODB must equal the known have closure and original tag objects");
                    } else {
                        assert!(have_oids.is_empty(), "MTR13_ACTUAL_HAVE {dir} fresh clone must not negotiate existing objects");
                    }
                    assert!(want_count > 0, "MTR13_WIRE {dir} must record actual wants");
                    let requested_v2 = args.windows(2).any(|pair| pair == ["-c", "protocol.version=2"]);
                    assert_eq!(version_two, requested_v2, "MTR13_WIRE {dir} negotiated protocol differs from requested protocol");
                    if requested_v2 {
                        assert!(sent.contains(&"command=fetch"), "MTR13_WIRE {dir} lacks v2 fetch command");
                    }
                    let include_tag = sent.iter().any(|payload| payload.split_whitespace().any(|word| word == "include-tag"));
                    if args.contains(&"--no-tags") {
                        assert!(!include_tag, "MTR13_WIRE {dir} --no-tags requested include-tag");
                    } else if args.contains(&"--depth=1") || args.contains(&"fetch") || (requested_v2 && args.contains(&"--filter=blob:none")) {
                        assert!(include_tag, "MTR13_WIRE {dir} requires include-tag positive control");
                    }
                    if !requested_v2 && args.contains(&"--filter=blob:none") {
                        assert!(String::from_utf8_lossy(&out.stderr).contains("filtering not recognized"), "MTR13_WIRE {dir} v0 filter fallback must be explicit");
                    }
                    assert!(wire_packs.borrow_mut().insert(dir.to_owned(), wire_path).is_none());
                    eprintln!("MTR13_WIRE_OK format={format} case={dir} negotiated_v2={version_two} wants={want_count} haves={} before_objects={} old_pack_files={} include_tag={include_tag}", have_oids.len(), before.odb.len(), before.pack_fingerprints.len() / 2);
                };

                for proto in ["0", "2"] {
                    let p_flag = format!("protocol.version={proto}");
                    let prefix = format!("mtr13-{format}-{transport}-v{proto}");

                    // 1. normal
                    let dir_normal = format!("{prefix}-normal");
                    run_git(
                        &fixture,
                        &[
                            "-c",
                            &p_flag,
                            "-c",
                            "fetch.unpackLimit=1",
                            "-c",
                            "transfer.unpackLimit=1",
                            "clone",
                            "--single-branch",
                            "--branch",
                            "main",
                            &remote_url,
                            &dir_normal,
                        ],
                    );
                    verify_pack_and_odb(
                        &fixture,
                        &dir_normal,
                        false,
                        &main_with_tags,
                        &main_with_tags,
                        &forbidden_single_branch,
                        true,
                        true,
                        true,
                    );

                    // 2. bare
                    let dir_bare = format!("{prefix}-bare");
                    run_git(
                        &fixture,
                        &[
                            "-c",
                            &p_flag,
                            "-c",
                            "fetch.unpackLimit=1",
                            "-c",
                            "transfer.unpackLimit=1",
                            "clone",
                            "--bare",
                            "--single-branch",
                            "--branch",
                            "main",
                            &remote_url,
                            &dir_bare,
                        ],
                    );
                    verify_pack_and_odb(
                        &fixture,
                        &dir_bare,
                        true,
                        &main_with_tags,
                        &main_with_tags,
                        &forbidden_single_branch,
                        true,
                        true,
                        true,
                    );

                    // 3. mirror
                    let dir_mirror = format!("{prefix}-mirror");
                    run_git(
                        &fixture,
                        &[
                            "-c",
                            &p_flag,
                            "-c",
                            "fetch.unpackLimit=1",
                            "-c",
                            "transfer.unpackLimit=1",
                            "clone",
                            "--mirror",
                            &remote_url,
                            &dir_mirror,
                        ],
                    );
                    verify_pack_and_odb(
                        &fixture,
                        &dir_mirror,
                        true,
                        &mirror_all_objs,
                        &mirror_all_objs,
                        &forbidden_trace_and_deleted,
                        true,
                        true,
                        true,
                    );

                    // 4. no-tags
                    let dir_notags = format!("{prefix}-no-tags");
                    run_git(
                        &fixture,
                        &[
                            "-c",
                            &p_flag,
                            "-c",
                            "fetch.unpackLimit=1",
                            "-c",
                            "transfer.unpackLimit=1",
                            "clone",
                            "--no-tags",
                            &remote_url,
                            &dir_notags,
                        ],
                    );
                    verify_pack_and_odb(
                        &fixture,
                        &dir_notags,
                        false,
                        &main_objs,
                        &main_objs,
                        &[
                            c_trace.as_str(),
                            t_trace.as_str(),
                            b_trace.as_str(),
                            v_trace_tag_oid.as_str(),
                            v_deleted_oid.as_str(),
                            v1_parent_oid.as_str(),
                            v2_commit_oid.as_str(),
                            v2_inner_oid.as_str(),
                            v2_outer_oid.as_str(),
                            v2_tree_oid.as_str(),
                            v2_blob_oid.as_str(),
                            v_outside_oid.as_str(),
                        ],
                        true,
                        false,
                        false,
                    );

                    // 5. shallow (--depth=1)
                    let dir_shallow = format!("{prefix}-shallow");
                    run_git(
                        &fixture,
                        &[
                            "-c",
                            &p_flag,
                            "-c",
                            "fetch.unpackLimit=1",
                            "-c",
                            "transfer.unpackLimit=1",
                            "clone",
                            "--single-branch",
                            "--branch",
                            "main",
                            "--depth=1",
                            "--no-checkout",
                            &remote_url,
                            &dir_shallow,
                        ],
                    );
                    verify_pack_and_odb(
                        &fixture,
                        &dir_shallow,
                        false,
                        &shallow_with_tags,
                        &shallow_with_tags,
                        &[
                            c_trace.as_str(),
                            t_trace.as_str(),
                            b_trace.as_str(),
                            v_trace_tag_oid.as_str(),
                            v_deleted_oid.as_str(),
                            c1.as_str(),
                            t1.as_str(),
                            sub1.as_str(),
                            b_transient.as_str(),
                            v1_parent_oid.as_str(),
                            c_side.as_str(),
                            v_outside_oid.as_str(),
                        ],
                        true,
                        true,
                        true,
                    );

                    // 6. blob:none (--filter=blob:none)
                    let dir_blobless = format!("{prefix}-blobless");
                    run_git(
                        &fixture,
                        &[
                            "-c",
                            &p_flag,
                            "-c",
                            "fetch.unpackLimit=1",
                            "-c",
                            "transfer.unpackLimit=1",
                            "clone",
                            "--single-branch",
                            "--branch",
                            "main",
                            "--filter=blob:none",
                            "--no-checkout",
                            &remote_url,
                            &dir_blobless,
                        ],
                    );
                    if proto == "2" {
                        verify_pack_and_odb(
                            &fixture,
                            &dir_blobless,
                            false,
                            &blobless_v2_with_tags,
                            &blobless_v2_with_tags,
                            &[
                                c_trace.as_str(),
                                t_trace.as_str(),
                                b_trace.as_str(),
                                v_trace_tag_oid.as_str(),
                                v_deleted_oid.as_str(),
                                b_transient.as_str(),
                                b_shared.as_str(),
                                b_keep.as_str(),
                                b_readme.as_str(),
                                v2_blob_oid.as_str(),
                                c_side.as_str(),
                                v_outside_oid.as_str(),
                            ],
                            false,
                            true,
                            false,
                        );
                    } else {
                        verify_pack_and_odb(
                            &fixture,
                            &dir_blobless,
                            false,
                            &main_with_tags,
                            &main_with_tags,
                            &forbidden_single_branch,
                            false,
                            true,
                            true,
                        );
                    }

                    // 7a. incremental fetch from c1 -> c2 WITH include-tag (default fetch)
                    let dir_inc = format!("{prefix}-incremental");
                    fixture.git(&[
                        "-c",
                        "fetch.unpackLimit=999999",
                        "-c",
                        "transfer.unpackLimit=999999",
                        "clone",
                        "--no-local",
                        "inc-base",
                        &dir_inc,
                    ]);
                    run_git(
                        &fixture,
                        &[
                            "-C",
                            &dir_inc,
                            "-c",
                            &p_flag,
                            "-c",
                            "fetch.unpackLimit=1",
                            "-c",
                            "transfer.unpackLimit=1",
                            "fetch",
                            &remote_url,
                            "refs/heads/main:refs/remotes/origin/main",
                        ],
                    );
                    verify_pack_and_odb(
                        &fixture,
                        &dir_inc,
                        false,
                        &inc_with_tags,
                        &main_with_tags,
                        &forbidden_single_branch,
                        true,
                        true,
                        true,
                    );

                    // 7b. incremental fetch from c1 -> c2 WITH --no-tags (include-tag=false)
                    let dir_inc_notags = format!("{prefix}-incremental-notags");
                    fixture.git(&[
                        "-c",
                        "fetch.unpackLimit=999999",
                        "-c",
                        "transfer.unpackLimit=999999",
                        "clone",
                        "--no-local",
                        "--no-tags",
                        "inc-base-notags",
                        &dir_inc_notags,
                    ]);
                    run_git(
                        &fixture,
                        &[
                            "-C",
                            &dir_inc_notags,
                            "-c",
                            &p_flag,
                            "-c",
                            "fetch.unpackLimit=1",
                            "-c",
                            "transfer.unpackLimit=1",
                            "fetch",
                            "--no-tags",
                            &remote_url,
                            "refs/heads/main:refs/remotes/origin/main",
                        ],
                    );
                    verify_pack_and_odb(
                        &fixture,
                        &dir_inc_notags,
                        false,
                        &c2_only_objs,
                        &main_objs,
                        &forbidden_single_branch,
                        true,
                        false,
                        false,
                    );
                    eprintln!(
                        "MTR13_MATRIX_OK format={format} transport={transport} proto=v{proto} modes=8"
                    );
                }
            }
        })
        .catch_unwind()
        .await;
        fixture.stop();
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            let logs = fixture.temp.keep();
            eprintln!(
                "code-clone exact matrix ({format}) fixture logs: {}",
                logs.display()
            );
            std::panic::resume_unwind(panic);
        }
        closed.expect("close exact matrix pool");
    }

    pub async fn http_git_roundtrip(kind: &str) {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = Fixture::new(&db).await;
        let result = AssertUnwindSafe(http_git_roundtrip_inner(&mut fixture, &db, kind))
            .catch_unwind()
            .await;
        fixture.stop();
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            let logs = fixture.temp.keep();
            eprintln!("HTTP traces fixture logs retained at {}", logs.display());
            std::panic::resume_unwind(panic);
        }
        closed.expect("close HTTP traces pool");
    }

    pub async fn code_ref_boundary_legacy_advertisement() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = Fixture::new(&db).await;
        let result = AssertUnwindSafe(async {
            fixture.prepare(&db).await;
            let import_url =
                git_cli::mega2_http_url(fixture.port, "/third-party/mtr94-control.git");
            let code_tip = fixture.git_text(&["-C", "import", "rev-parse", "HEAD"]);
            let code_shared_blob = fixture.git_text(&[
                "-C",
                "import",
                "rev-parse",
                &format!("{code_tip}:sentinel.txt"),
            ]);
            fixture.git(&["-C", "import", "switch", "--orphan", "trace-records"]);
            fs::write(fixture.shared.path().join("import/sentinel.txt"), SENTINEL)
                .expect("shared code and traces blob");
            fs::write(
                fixture.shared.path().join("import/trace-only.txt"),
                b"legacy trace-only sentinel\n",
            )
            .expect("trace-only source file");
            fixture.git(&["-C", "import", "add", "-A"]);
            fixture.git(&[
                "-C",
                "import",
                "-c",
                "user.name=Traces Test",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "legacy traces orphan history",
            ]);
            fixture.git(&[
                "-C",
                "import",
                "push",
                "--no-thin",
                &import_url,
                "HEAD:refs/libra/traces",
            ]);
            let traces_tip = fixture.git_text(&["-C", "import", "rev-parse", "HEAD"]);
            let traces_tree =
                fixture.git_text(&["-C", "import", "rev-parse", "HEAD^{tree}"]);
            let traces_blob =
                fixture.git_text(&["-C", "import", "rev-parse", "HEAD:trace-only.txt"]);
            let traces_shared_blob =
                fixture.git_text(&["-C", "import", "rev-parse", "HEAD:sentinel.txt"]);
            assert_eq!(
                traces_shared_blob, code_shared_blob,
                "fixture must really share a blob across code and legacy traces history"
            );
            for version in ["0", "2"] {
                let refs = fixture.git_text(&[
                    "-c",
                    &format!("protocol.version={version}"),
                    "ls-remote",
                    &import_url,
                ]);
                assert!(
                    !refs.contains("refs/libra/traces"),
                    "ordinary code advertisement exposed legacy traces in v{version}: {refs}"
                );
                assert!(
                    refs.lines()
                        .any(|line| line == format!("{code_tip}\tHEAD")),
                    "ordinary code HEAD did not remain at its authorized tip in v{version}: {refs}"
                );
            }
            let traces_only_url =
                git_cli::mega2_http_url(fixture.port, "/third-party/mtr40-traces-only.git");
            fixture.git(&[
                "-C",
                "import",
                "push",
                "--no-thin",
                &traces_only_url,
                "HEAD:refs/libra/traces",
            ]);
            for version in ["0", "2"] {
                let refs = fixture.git_text(&[
                    "-c",
                    &format!("protocol.version={version}"),
                    "ls-remote",
                    &traces_only_url,
                ]);
                assert!(
                    refs.is_empty(),
                    "traces-only legacy repository must have no code HEAD or advertised code refs in v{version}: {refs}"
                );
            }
            fixture.git(&[
                "-C",
                "import",
                "push",
                "--no-thin",
                &traces_only_url,
                &format!("{code_tip}:refs/heads/main"),
            ]);
            for version in ["0", "2"] {
                let refs = fixture.git_text(&[
                    "-c",
                    &format!("protocol.version={version}"),
                    "ls-remote",
                    &traces_only_url,
                ]);
                assert!(
                    refs.lines()
                        .any(|line| line == format!("{code_tip}\tHEAD")),
                    "code HEAD must recover after a legacy traces ref was the first and default ref in v{version}: {refs}"
                );
            }
            for (kind, oid) in [
                ("commit", &traces_tip),
                ("tree", &traces_tree),
                ("blob", &traces_blob),
            ] {
                for v2 in [false, true] {
                    let mut body = Vec::new();
                    if v2 {
                        pkt(&mut body, "command=fetch\n");
                        body.extend_from_slice(b"0001");
                        pkt(&mut body, &format!("want {oid}\n"));
                        pkt(&mut body, "done\n");
                        body.extend_from_slice(b"0000");
                    } else {
                        pkt(&mut body, &format!("want {oid}\n"));
                        body.extend_from_slice(b"0000");
                        pkt(&mut body, "done\n");
                    }
                    let response = request(
                        fixture.port,
                        Endpoint::Upload,
                        "/third-party/mtr94-control.git",
                        v2,
                        &body,
                        None,
                        false,
                    )
                    .await;
                    assert_eq!(
                        response.status, 404,
                        "traces-only {kind} want must be rejected in v{v2}"
                    );
                    assert!(
                        response
                            .body
                            .windows(b"unknown_scope".len())
                            .any(|window| window == b"unknown_scope"),
                        "traces-only {kind} want must report the stable unknown_scope code"
                    );
                    assert!(
                        !response.body.windows(4).any(|window| window == b"PACK"),
                        "traces-only {kind} want must not produce a code pack"
                    );
                }
            }
            for v2 in [false, true] {
                let mut body = Vec::new();
                if v2 {
                    pkt(&mut body, "command=fetch\n");
                    body.extend_from_slice(b"0001");
                    pkt(&mut body, &format!("want {code_tip}\n"));
                    pkt(&mut body, &format!("have {traces_tip}\n"));
                    body.extend_from_slice(b"0000");
                } else {
                    pkt(&mut body, &format!("want {code_tip} multi_ack_detailed\n"));
                    body.extend_from_slice(b"0000");
                    pkt(&mut body, &format!("have {traces_tip}\n"));
                    pkt(&mut body, "done\n");
                }
                let response = request(
                    fixture.port,
                    Endpoint::Upload,
                    "/third-party/mtr94-control.git",
                    v2,
                    &body,
                    None,
                    false,
                )
                .await;
                assert_eq!(response.status, 200, "a trace-only local have must not break code fetch in v{v2}");
                assert_eq!(
                    response.body.windows(4).any(|window| window == b"PACK"),
                    !v2,
                    "v0 done fetch gets a full pack; v2 no-done round gets only NAK"
                );
                assert!(
                    !response.body.windows(format!("ACK {traces_tip}").len()).any(|window| window == format!("ACK {traces_tip}").as_bytes()),
                    "trace-only have must be dropped before ACK and pack generation"
                );
            }
            let unknown_have = "f".repeat(40);
            for v2 in [false, true] {
                let mut body = Vec::new();
                if v2 {
                    pkt(&mut body, "command=fetch\n");
                    body.extend_from_slice(b"0001");
                    pkt(&mut body, &format!("want {code_tip}\n"));
                    pkt(&mut body, &format!("have {unknown_have}\n"));
                    pkt(&mut body, "done\n");
                    body.extend_from_slice(b"0000");
                } else {
                    pkt(&mut body, &format!("want {code_tip} multi_ack_detailed\n"));
                    body.extend_from_slice(b"0000");
                    pkt(&mut body, &format!("have {unknown_have}\n"));
                    pkt(&mut body, "done\n");
                }
                let response = request(
                    fixture.port,
                    Endpoint::Upload,
                    "/third-party/mtr94-control.git",
                    v2,
                    &body,
                    None,
                    false,
                )
                .await;
                assert_eq!(
                    response.status, 200,
                    "an unknown local have must not break an ordinary code fetch in v{v2}"
                );
                assert!(
                    response.body.windows(4).any(|window| window == b"PACK"),
                    "an unknown local have still permits a code pack"
                );
            }
            for v2 in [false, true] {
                let mut body = Vec::new();
                if v2 {
                    pkt(&mut body, "command=fetch\n");
                    body.extend_from_slice(b"0001");
                    pkt(&mut body, &format!("want {code_tip}\n"));
                    pkt(&mut body, &format!("have {code_tip}\n"));
                    body.extend_from_slice(b"0000");
                } else {
                    pkt(&mut body, &format!("want {code_tip} multi_ack_detailed\n"));
                    body.extend_from_slice(b"0000");
                    pkt(&mut body, &format!("have {code_tip}\n"));
                    pkt(&mut body, "done\n");
                }
                let response = request(
                    fixture.port,
                    Endpoint::Upload,
                    "/third-party/mtr94-control.git",
                    v2,
                    &body,
                    None,
                    false,
                )
                .await;
                let expected_ack = format!("ACK {code_tip}");
                let protocol = if v2 { "v2" } else { "v0" };
                assert_eq!(response.status, 200, "authorized code have remains usable in {protocol}");
                assert!(response.body.windows(expected_ack.len()).any(|window| window == expected_ack.as_bytes()), "{protocol} must acknowledge the authorized code have");
                assert!(response.body.windows(4).any(|window| window == b"PACK"), "{protocol} must return a PACK even when want equals have");
                let pack = if v2 {
                    let mut acknowledgments = Vec::new();
                    pkt(&mut acknowledgments, "acknowledgments\n");
                    pkt(&mut acknowledgments, &format!("{expected_ack}\n"));
                    pkt(&mut acknowledgments, "ready\n");
                    acknowledgments.extend_from_slice(b"0001");
                    assert!(response.body.starts_with(&acknowledgments), "{protocol} negotiation without done must acknowledge the common have and become ready");
                    http_git_unpack_response(&response.body[acknowledgments.len()..], true)
                } else {
                    let mut remaining = response.body.as_slice();
                    let mut ack_count = 0;
                    while !remaining.starts_with(b"PACK") {
                        assert!(remaining.len() >= 4, "{protocol} truncated acknowledgment header");
                        let length = usize::from_str_radix(std::str::from_utf8(&remaining[..4]).expect("v0 acknowledgment header"), 16).expect("v0 acknowledgment length");
                        assert!((5..=65520).contains(&length) && length <= remaining.len(), "{protocol} invalid acknowledgment packet length {length}");
                        let acknowledgment = std::str::from_utf8(&remaining[4..length]).expect("v0 acknowledgment text").trim_end();
                        assert!(acknowledgment == expected_ack || acknowledgment == format!("{expected_ack} common"), "{protocol} unexpected acknowledgment {acknowledgment:?}");
                        ack_count += 1;
                        remaining = &remaining[length..];
                    }
                    assert!(ack_count > 0, "{protocol} must precede its raw PACK with an ACK");
                    remaining
                        .strip_suffix(b"0000")
                        .expect("v0 raw PACK must end with the transport flush")
                        .to_vec()
                };
                let checksum_bytes = match fixture.object_format.as_str() {
                    "sha1" => 20,
                    "sha256" | "blake3" => 32,
                    other => panic!("unsupported fixture object format {other}"),
                };
                assert_eq!(pack.len(), 12 + checksum_bytes, "{protocol} empty PACK must contain only its header and configured hash trailer");
                assert_eq!(&pack[..8], b"PACK\0\0\0\x02", "{protocol} empty PACK magic/version");
                assert_eq!(u32::from_be_bytes(pack[8..12].try_into().expect("PACK count")), 0, "{protocol} want-minus-have must contain zero objects");
                let checksum = match fixture.object_format.as_str() {
                    "sha1" => sha1::Sha1::digest(&pack[..12]).to_vec(),
                    "sha256" => Sha256::digest(&pack[..12]).to_vec(),
                    "blake3" => blake3::hash(&pack[..12]).as_bytes().to_vec(),
                    _ => unreachable!("object format validated above"),
                };
                assert_eq!(&pack[12..], checksum.as_slice(), "{protocol} empty PACK independent configured-hash checksum");
                eprintln!("MTR13_EMPTY_PACK protocol={protocol} object_format={} bytes={} count=0 checksum={}", fixture.object_format, pack.len(), hex::encode(checksum));
            }
            for v2 in [false, true] {
                let mut body = Vec::new();
                if v2 {
                    pkt(&mut body, "command=fetch\n");
                    body.extend_from_slice(b"0001");
                    pkt(&mut body, &format!("want {code_shared_blob}\n"));
                    pkt(&mut body, "done\n");
                    body.extend_from_slice(b"0000");
                } else {
                    pkt(&mut body, &format!("want {code_shared_blob}\n"));
                    body.extend_from_slice(b"0000");
                    pkt(&mut body, "done\n");
                }
                let response = request(
                    fixture.port,
                    Endpoint::Upload,
                    "/third-party/mtr94-control.git",
                    v2,
                    &body,
                    None,
                    false,
                )
                .await;
                assert_eq!(
                    response.status, 200,
                    "a shared blob reachable from a code ref remains fetchable in v{v2}"
                );
                assert!(response.body.windows(4).any(|window| window == b"PACK"));
            }
            fixture.git(&["clone", &import_url, "mtr40-code-check"]);
            assert_eq!(
                fs::read(fixture.shared.path().join("mtr40-code-check/sentinel.txt"))
                    .expect("authorized code blob after trace history"),
                SENTINEL,
                "a blob shared by code and traces remains readable in the code view"
            );
            fixture.git(&["-C", "import", "switch", "-c", "mixed-code"]);
            fs::write(
                fixture.shared.path().join("import/mixed-code.txt"),
                b"code commit descended from legacy traces\n",
            )
            .expect("mixed code source file");
            fixture.git(&["-C", "import", "add", "mixed-code.txt"]);
            fixture.git(&[
                "-C",
                "import",
                "-c",
                "user.name=Traces Test",
                "-c",
                "user.email=traces@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "code history mixed with legacy traces",
            ]);
            fixture.git(&[
                "-C",
                "import",
                "push",
                "--no-thin",
                &import_url,
                "HEAD:refs/heads/mixed-code",
            ]);
            let mixed_tip = fixture.git_text(&["-C", "import", "rev-parse", "HEAD"]);
            for v2 in [false, true] {
                let mut command = Vec::new();
                if v2 {
                    pkt(&mut command, "command=ls-refs\n");
                    command.extend_from_slice(b"0001");
                    pkt(&mut command, "symrefs\n");
                    command.extend_from_slice(b"0000");
                }
                let response = request(
                    fixture.port,
                    if v2 {
                        Endpoint::Upload
                    } else {
                        Endpoint::Discovery
                    },
                    "/third-party/mtr94-control.git",
                    v2,
                    &command,
                    None,
                    false,
                )
                .await;
                assert_eq!(response.status, 200, "clean code refs remain visible in v{v2}");
                assert!(
                    response
                        .body
                        .windows(code_tip.len())
                        .any(|window| window == code_tip.as_bytes()),
                    "clean main must remain discoverable"
                );
                assert!(
                    !response.body.windows(b"refs/heads/mixed-code".len()).any(|window| window == b"refs/heads/mixed-code"),
                    "contaminated ref must be isolated from upload discovery"
                );
                let mut want = Vec::new();
                if v2 {
                    pkt(&mut want, "command=fetch\n");
                    want.extend_from_slice(b"0001");
                    pkt(&mut want, &format!("want {mixed_tip}\n"));
                    pkt(&mut want, "done\n");
                    want.extend_from_slice(b"0000");
                } else {
                    pkt(&mut want, &format!("want {mixed_tip}\n"));
                    want.extend_from_slice(b"0000");
                    pkt(&mut want, "done\n");
                }
                let rejected = request(
                    fixture.port,
                    Endpoint::Upload,
                    "/third-party/mtr94-control.git",
                    v2,
                    &want,
                    None,
                    false,
                )
                .await;
                assert_eq!(rejected.status, 409, "mixed tip want must be rejected");
                assert!(rejected.body.windows(b"trace_history_in_code".len()).any(|window| window == b"trace_history_in_code"));
                assert!(!rejected.body.windows(4).any(|window| window == b"PACK"));

                let mut trace_want = Vec::new();
                if v2 {
                    pkt(&mut trace_want, "command=fetch\n");
                    trace_want.extend_from_slice(b"0001");
                    pkt(&mut trace_want, &format!("want {traces_tip}\n"));
                    pkt(&mut trace_want, "done\n");
                    trace_want.extend_from_slice(b"0000");
                } else {
                    pkt(&mut trace_want, &format!("want {traces_tip}\n"));
                    trace_want.extend_from_slice(b"0000");
                    pkt(&mut trace_want, "done\n");
                }
                let trace_rejected = request(
                    fixture.port,
                    Endpoint::Upload,
                    "/third-party/mtr94-control.git",
                    v2,
                    &trace_want,
                    None,
                    false,
                )
                .await;
                assert_eq!(trace_rejected.status, 404, "legacy trace tip remains outside the code view after contamination");
                assert!(trace_rejected.body.windows(b"unknown_scope".len()).any(|window| window == b"unknown_scope"));
            }
            fixture.git(&[
                "-C",
                "import",
                "push",
                "--no-thin",
                &import_url,
                ":refs/heads/mixed-code",
            ]);
            for version in ["0", "2"] {
                let refs = fixture.git_text(&[
                    "-c",
                    &format!("protocol.version={version}"),
                    "ls-remote",
                    &import_url,
                ]);
                assert!(
                    refs.lines()
                        .any(|line| line == format!("{code_tip}\tHEAD")),
                    "explicit contaminated-ref deletion must restore the clean code view in v{version}: {refs}"
                );
                assert!(!refs.contains("refs/heads/mixed-code"), "repair must actually remove the polluted ref");
                let v2 = version == "2";
                let mut stale_have = Vec::new();
                if v2 {
                    pkt(&mut stale_have, "command=fetch\n");
                    stale_have.extend_from_slice(b"0001");
                    pkt(&mut stale_have, &format!("want {code_tip}\n"));
                    pkt(&mut stale_have, &format!("have {mixed_tip}\n"));
                    pkt(&mut stale_have, "done\n");
                    stale_have.extend_from_slice(b"0000");
                } else {
                    pkt(&mut stale_have, &format!("want {code_tip} multi_ack_detailed\n"));
                    stale_have.extend_from_slice(b"0000");
                    pkt(&mut stale_have, &format!("have {mixed_tip}\n"));
                    pkt(&mut stale_have, "done\n");
                }
                let response = request(
                    fixture.port,
                    Endpoint::Upload,
                    "/third-party/mtr94-control.git",
                    v2,
                    &stale_have,
                    None,
                    false,
                )
                .await;
                assert_eq!(response.status, 200, "stale local have must not break fetch after repair");
                assert!(response.body.windows(4).any(|window| window == b"PACK"));
                let stale_ack = format!("ACK {mixed_tip}");
                assert!(!response.body.windows(stale_ack.len()).any(|window| window == stale_ack.as_bytes()));

                let mut stale_want = Vec::new();
                if v2 {
                    pkt(&mut stale_want, "command=fetch\n");
                    stale_want.extend_from_slice(b"0001");
                    pkt(&mut stale_want, &format!("want {mixed_tip}\n"));
                    pkt(&mut stale_want, "done\n");
                    stale_want.extend_from_slice(b"0000");
                } else {
                    pkt(&mut stale_want, &format!("want {mixed_tip}\n"));
                    stale_want.extend_from_slice(b"0000");
                    pkt(&mut stale_want, "done\n");
                }
                let response = request(
                    fixture.port,
                    Endpoint::Upload,
                    "/third-party/mtr94-control.git",
                    v2,
                    &stale_want,
                    None,
                    false,
                )
                .await;
                assert_eq!(response.status, 404, "deleted polluted tip is no longer code-reachable");
                assert!(response.body.windows(b"unknown_scope".len()).any(|window| window == b"unknown_scope"));
                assert!(!response.body.windows(4).any(|window| window == b"PACK"));
            }
            assert_eq!(fixture.git_text(&["-C", "import", "rev-parse", "refs/heads/trace-records"]), traces_tip);
            assert_eq!(fixture.git_text(&["-C", "import", "rev-parse", "refs/heads/mixed-code"]), mixed_tip);
            fixture.git(&["clone", &import_url, "mtr40-code-writer"]);
            for version in ["0", "2"] {
                let filename = format!("fetch-v{version}.txt");
                fs::write(fixture.shared.path().join("mtr40-code-writer").join(&filename), version)
                    .expect("new remote code commit");
                fixture.git(&["-C", "mtr40-code-writer", "add", &filename]);
                fixture.git(&[
                    "-C", "mtr40-code-writer", "-c", "user.name=Traces Test",
                    "-c", "user.email=traces@example.invalid", "-c", "commit.gpgsign=false",
                    "commit", "-m", &format!("code fetch v{version} positive control"),
                ]);
                fixture.git(&[
                    "-C", "mtr40-code-writer", "push", "--no-thin", &import_url,
                    "HEAD:refs/heads/main",
                ]);
                let expected = fixture.git_text(&["-C", "mtr40-code-writer", "rev-parse", "HEAD"]);
                fixture.git(&[
                    "-C", "import", "-c", &format!("protocol.version={version}"),
                    "fetch", &import_url, "refs/heads/main",
                ]);
                assert_eq!(
                    fixture.git_text(&["-C", "import", "rev-parse", "FETCH_HEAD"]),
                    expected,
                    "real Git fetch must succeed with local traces and stale polluted refs in v{version}"
                );
            }
            let polluted_only_url =
                git_cli::mega2_http_url(fixture.port, "/third-party/mtr40-polluted-only.git");
            fixture.git(&[
                "-C",
                "import",
                "push",
                "--no-thin",
                &polluted_only_url,
                &format!("{mixed_tip}:refs/heads/mixed-code"),
            ]);
            fixture.git(&[
                "-C",
                "import",
                "push",
                "--no-thin",
                &polluted_only_url,
                &format!("{traces_tip}:refs/libra/traces"),
            ]);
            fixture.git(&[
                "-C",
                "import",
                "push",
                "--no-thin",
                &polluted_only_url,
                ":refs/heads/mixed-code",
            ]);
            for version in ["0", "2"] {
                let refs = fixture.git_text(&[
                    "-c",
                    &format!("protocol.version={version}"),
                    "ls-remote",
                    &polluted_only_url,
                ]);
                assert!(refs.is_empty(), "delete-only repair must leave an unborn code HEAD in v{version}: {refs}");
            }
            let dev_only_url =
                git_cli::mega2_http_url(fixture.port, "/third-party/mtr40-dev-only.git");
            fixture.git(&[
                "-C",
                "import",
                "push",
                "--no-thin",
                &dev_only_url,
                &format!("{traces_tip}:refs/libra/traces"),
            ]);
            fixture.git(&[
                "-C",
                "import",
                "push",
                "--no-thin",
                &dev_only_url,
                &format!("{code_tip}:refs/heads/dev"),
            ]);
            let symrefs = fixture.git_text(&[
                "-c",
                "protocol.version=2",
                "ls-remote",
                "--symref",
                &dev_only_url,
            ]);
            assert!(symrefs.lines().any(|line| line == "ref: refs/heads/dev\tHEAD"), "v2 HEAD symref must name the visible fallback branch: {symrefs}");
        })
        .catch_unwind()
        .await;
        fixture.stop();
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            for name in ["process.out", "process.err"] {
                if let Ok(bytes) = fs::read(fixture.temp.path().join(name)) {
                    eprintln!(
                        "legacy fixture failure log: file={name} sha256={}",
                        hex::encode(Sha256::digest(&bytes))
                    );
                }
            }
            std::panic::resume_unwind(panic);
        }
        closed.expect("close legacy ref fixture pool before database guard");
    }

    pub async fn run(endpoint: Endpoint) {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(Fixture::new(&db).await);
            let fixture = fixture.as_mut().expect("fixture");
            fixture.prepare(&db).await;
            if matches!(endpoint, Endpoint::Discovery) {
                fixture.lfs_controls(&db, false).await;
                fixture.disabled_lfs(&db).await;
            }
            fixture.disabled(&db, endpoint).await;
            if matches!(endpoint, Endpoint::Discovery) {
                fixture.disabled(&db, Endpoint::ReceiveDiscovery).await;
            }
            let disabled_url = git_cli::mega2_http_url(
                fixture.port,
                &format!("/.traces/by-scope/{}.git", fixture.scope),
            );
            let before = snapshot(&db).await;
            let output = git_cli::git_cli_no_auth(
                fixture.shared.path(),
                &["clone", &disabled_url, "must-not-clone"],
            );
            assert!(!output.status.success());
            assert!(
                String::from_utf8_lossy(&output.stderr).contains("404")
                    || String::from_utf8_lossy(&output.stderr).contains("not found")
            );
            unchanged(&before, &snapshot(&db).await);
            let output = git_cli::git_cli_no_auth(
                fixture.shared.path(),
                &[
                    "-C",
                    "import",
                    "push",
                    &disabled_url,
                    "HEAD:refs/libra/traces",
                ],
            );
            assert!(!output.status.success());
            assert!(
                String::from_utf8_lossy(&output.stderr).contains("404")
                    || String::from_utf8_lossy(&output.stderr).contains("not found")
            );
            unchanged(&before, &snapshot(&db).await);
            fixture.relocate_import(&db).await;
            fixture.disabled(&db, endpoint).await;
            if matches!(endpoint, Endpoint::Discovery) {
                fixture.disabled_lfs(&db).await;
                fixture.disabled(&db, Endpoint::ReceiveDiscovery).await;
            }
            fixture.enabled(&db, endpoint).await;
            if matches!(endpoint, Endpoint::Discovery) {
                fixture.lfs_controls(&db, true).await;
                fixture.start(false, "review", "/%2etraces").await;
                fixture.converge(&db).await;
                fixture.disabled_lfs(&db).await;
                fixture.disabled(&db, endpoint).await;
                fixture.disabled(&db, Endpoint::ReceiveDiscovery).await;
            }
        })
        .catch_unwind()
        .await;
        let cleanup = std::panic::catch_unwind(AssertUnwindSafe(|| {
            if let Some(fixture) = &mut fixture {
                fixture.stop();
            }
        }));
        let closed = db.close().await;
        drop(guard);
        if (result.is_err() || cleanup.is_err())
            && let Some(fixture) = fixture.take()
        {
            let log_dir = fixture.temp.keep();
            for name in ["process.out", "process.err"] {
                if let Ok(bytes) = fs::read(log_dir.join(name)) {
                    let digest = Sha256::digest(&bytes);
                    eprintln!(
                        "HTTP fixture failure log retained: file={} sha256={}",
                        log_dir.join(name).display(),
                        hex::encode(digest)
                    );
                }
            }
        }
        drop(fixture);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        if let Err(panic) = cleanup {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close HTTP fixture pool before database guard");
    }

    pub async fn run_traces_router_mount() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(Fixture::new(&db).await);
            let fixture = fixture.as_mut().expect("mount fixture");
            let mut init = fixture.command(false, "trunk", "/third-party");
            init.args(["service", "init", "--yes"]);
            OwnedChild::spawn(&mut init).require_success().await;
            for (policy, enabled) in [
                ("trunk", false),
                ("trunk", true),
                ("review", false),
                ("review", true),
            ] {
                fixture.start(enabled, policy, "/third-party").await;
                let client = reqwest::Client::builder()
                    .timeout(Duration::from_secs(5))
                    .build()
                    .expect("client");
                let openapi: serde_json::Value = client
                    .get(git_cli::mega2_host_http_url(
                        fixture.port,
                        "/api/openapi.json",
                    ))
                    .send()
                    .await
                    .expect("openapi")
                    .json()
                    .await
                    .expect("openapi json");
                let paths = openapi["paths"].as_object().expect("paths");
                let mounted: Vec<_> = paths
                    .keys()
                    .filter(|path| path.contains("/traces/"))
                    .cloned()
                    .collect();
                if enabled {
                    for suffix in [
                        "/api/v1/traces/capabilities",
                        "/api/v1/traces/targets/resolve",
                        "/api/v1/traces/targets/{target_id}/streams",
                    ] {
                        let spec = paths
                            .get(suffix)
                            .unwrap_or_else(|| panic!("missing {suffix} in {mounted:?}"));
                        assert!(spec.get("get").is_some(), "{suffix} must be GET");
                        assert!(spec.get("post").is_none(), "{suffix} is read-only");
                        assert!(spec.get("put").is_none(), "{suffix} is read-only");
                        assert!(spec.get("delete").is_none(), "{suffix} is read-only");
                    }
                } else {
                    assert!(
                        mounted.is_empty(),
                        "{policy} disabled still lists {mounted:?}"
                    );
                }
                for path in [
                    "/api/v1/traces/capabilities",
                    "/api/v1/traces/targets/resolve",
                    "/api/v1/traces/targets/missing/streams",
                ] {
                    let status = client
                        .get(git_cli::mega2_host_http_url(fixture.port, path))
                        .send()
                        .await
                        .expect("probe")
                        .status();
                    if enabled {
                        assert_eq!(status, reqwest::StatusCode::UNAUTHORIZED, "{policy} {path}");
                    } else {
                        assert_eq!(status, reqwest::StatusCode::NOT_FOUND, "{policy} {path}");
                    }
                }
            }
        })
        .catch_unwind()
        .await;
        let cleanup = std::panic::catch_unwind(AssertUnwindSafe(|| {
            if let Some(fixture) = &mut fixture {
                fixture.stop();
            }
        }));
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        if let Err(panic) = cleanup {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close mount fixture pool");
    }

    /// TRB-14: the real HTTP and SSH binaries read through the unified reader.
    /// A legacy incremental push and fetch return the original bytes. After
    /// `active`, the same bytes stay in the object store and the read fails
    /// closed. A store-only constructor cannot serve that fetch.
    #[allow(clippy::too_many_lines)]
    pub async fn trace_typed_reader_paths() {
        let (guard, db) = traces_db::TracesDb::migrated().await;
        let mut fixture = None;
        let result = AssertUnwindSafe(async {
            fixture = Some(ScopeAuthFixture::new_with_kind(&db, "sha1").await);
            let f = fixture.as_mut().expect("reader fixture");
            let writer = f.key(SCOPE_WRITER).await;
            let owner = f.owner.clone();
            f.bind(&owner, "mono_account", &format!("ssh-key:{}", writer.id))
                .await;
            let token = wire_access_token(f, SCOPE_WRITER, &owner).await;
            f.start(false, false, "enforce").await;
            let locator = wire_by_path("/project", "trb14-reader", &f.fixture.epoch, "sha1");
            let shared = f.fixture.shared.path().to_path_buf();
            let ssh_dir = shared.join("ssh");
            fs::create_dir_all(&ssh_dir).expect("ssh dir");
            fs::copy(&writer.path, ssh_dir.join("client_ed25519")).expect("ssh key");
            git_cli::write_known_hosts_via_keyscan(&ssh_dir.join("known_hosts"), f.fixture.port);
            let ssh = git_cli::git_ssh_command(&shared, f.fixture.port);
            let ssh_root = format!(
                "ssh://traces@{}:{}",
                git_cli::mega2_reachable_host(),
                f.fixture.port
            );
            f.fixture
                .git(&["init", "--object-format=sha1", "trb14-source"]);
            let body = b"TRB14-ORIGINAL-BLOB";
            fs::write(shared.join("trb14-source/payload.bin"), body).expect("original blob");
            f.fixture.git(&["-C", "trb14-source", "add", "payload.bin"]);
            f.fixture.git(&[
                "-C",
                "trb14-source",
                "-c",
                "user.name=TRB14",
                "-c",
                "user.email=trb14@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "original",
            ]);
            let blob = f
                .fixture
                .git_text(&["-C", "trb14-source", "rev-parse", "HEAD:payload.bin"]);
            let first_url = format!("{ssh_root}{locator}");
            let first = git_cli::git_cli_ssh(
                &shared,
                &ssh,
                &[
                    "-C",
                    "trb14-source",
                    "push",
                    "--no-thin",
                    &first_url,
                    "HEAD:refs/libra/traces",
                ],
            );
            git_cli::assert_git_success(&first, "TRB14 SSH first push");
            let stream = trace_stream::Entity::find()
                .filter(trace_stream::Column::PrincipalId.eq(owner.clone()))
                .filter(trace_stream::Column::SourceRepoId.eq("trb14-reader"))
                .one(&db)
                .await
                .expect("stream query")
                .expect("first push created the scope");
            wait_for_trace_indexed(&db, &stream.id).await;
            let scope_path = format!("/.traces/by-scope/{}.git", stream.id);
            let http_scope = git_cli::mega2_http_url(f.http_port, &scope_path);
            let ssh_scope = format!("{ssh_root}{scope_path}");
            fs::write(shared.join("trb14-source/second.bin"), b"TRB14-SECOND-BLOB")
                .expect("second blob");
            f.fixture.git(&["-C", "trb14-source", "add", "second.bin"]);
            f.fixture.git(&[
                "-C",
                "trb14-source",
                "-c",
                "user.name=TRB14",
                "-c",
                "user.email=trb14@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "append",
            ]);
            let second_tip = f
                .fixture
                .git_text(&["-C", "trb14-source", "rev-parse", "HEAD"]);
            let http_push = git_cli::git_cli_as_user(
                &shared,
                SCOPE_WRITER,
                &token,
                &[
                    "-C",
                    "trb14-source",
                    "push",
                    "--no-thin",
                    &http_scope,
                    "HEAD:refs/libra/traces",
                ],
            );
            git_cli::assert_git_success(&http_push, "TRB14 HTTP closure push");
            let appended = trace_stream::Entity::find_by_id(&stream.id)
                .one(&db)
                .await
                .expect("appended stream")
                .expect("scope");
            assert_eq!(appended.tip_oid.as_deref(), Some(second_tip.as_str()));
            wait_for_trace_indexed(&db, &stream.id).await;
            f.fixture
                .git(&["init", "--object-format=sha1", "trb14-http-download"]);
            let http_fetch = git_cli::git_cli_as_user(
                &shared,
                SCOPE_WRITER,
                &token,
                &[
                    "-C",
                    "trb14-http-download",
                    "fetch",
                    &http_scope,
                    "refs/libra/traces:refs/remotes/origin/traces",
                ],
            );
            git_cli::assert_git_success(&http_fetch, "TRB14 HTTP fetch");
            assert_eq!(
                f.fixture
                    .git(&["-C", "trb14-http-download", "cat-file", "blob", &blob]),
                body
            );
            f.fixture
                .git(&["init", "--object-format=sha1", "trb14-ssh-download"]);
            let ssh_fetch = git_cli::git_cli_ssh(
                &shared,
                &ssh,
                &[
                    "-C",
                    "trb14-ssh-download",
                    "-c",
                    "protocol.version=0",
                    "fetch",
                    &ssh_scope,
                    "refs/libra/traces:refs/remotes/origin/traces",
                ],
            );
            git_cli::assert_git_success(&ssh_fetch, "TRB14 SSH fetch");
            assert_eq!(
                f.fixture
                    .git(&["-C", "trb14-ssh-download", "cat-file", "blob", &blob]),
                body
            );
            fs::write(shared.join("trb14-source/third.bin"), b"TRB14-THIRD-BLOB")
                .expect("third blob");
            f.fixture.git(&["-C", "trb14-source", "add", "third.bin"]);
            f.fixture.git(&[
                "-C",
                "trb14-source",
                "-c",
                "user.name=TRB14",
                "-c",
                "user.email=trb14@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "ssh append",
            ]);
            let third_tip = f
                .fixture
                .git_text(&["-C", "trb14-source", "rev-parse", "HEAD"]);
            let ssh_push = git_cli::git_cli_ssh(
                &shared,
                &ssh,
                &[
                    "-C",
                    "trb14-source",
                    "push",
                    "--no-thin",
                    &ssh_scope,
                    "HEAD:refs/libra/traces",
                ],
            );
            git_cli::assert_git_success(&ssh_push, "TRB14 SSH closure push");
            let current = trace_stream::Entity::find_by_id(&stream.id)
                .one(&db)
                .await
                .expect("third tip")
                .expect("scope");
            assert_eq!(current.tip_oid.as_deref(), Some(third_tip.as_str()));
            db.execute_unprepared(
                "UPDATE trace_storage_state SET state = 'active' WHERE singleton",
            )
            .await
            .expect("activate");
            f.fixture
                .git(&["init", "--object-format=sha1", "trb14-active-http"]);
            let active_http = git_cli::git_cli_as_user(
                &shared,
                SCOPE_WRITER,
                &token,
                &[
                    "-C",
                    "trb14-active-http",
                    "fetch",
                    &http_scope,
                    "refs/libra/traces:refs/remotes/origin/traces",
                ],
            );
            assert!(
                !active_http.status.success(),
                "active HTTP fetch must fail closed: {}",
                String::from_utf8_lossy(&active_http.stderr)
            );
            let http_text = format!(
                "{}{}",
                String::from_utf8_lossy(&active_http.stdout),
                String::from_utf8_lossy(&active_http.stderr)
            );
            assert!(!http_text.contains("postgres://"), "{http_text}");
            assert!(!http_text.contains("TRB14-ORIGINAL-BLOB"));
            f.fixture
                .git(&["init", "--object-format=sha1", "trb14-active-ssh"]);
            let active_ssh = git_cli::git_cli_ssh(
                &shared,
                &ssh,
                &[
                    "-C",
                    "trb14-active-ssh",
                    "-c",
                    "protocol.version=0",
                    "fetch",
                    &ssh_scope,
                    "refs/libra/traces:refs/remotes/origin/traces",
                ],
            );
            assert!(
                !active_ssh.status.success(),
                "active SSH fetch must fail closed: {}",
                String::from_utf8_lossy(&active_ssh.stderr)
            );
            let ssh_text = format!(
                "{}{}",
                String::from_utf8_lossy(&active_ssh.stdout),
                String::from_utf8_lossy(&active_ssh.stderr)
            );
            assert!(!ssh_text.contains("postgres://"), "{ssh_text}");
            assert!(!ssh_text.contains("TRB14-ORIGINAL-BLOB"));
            fs::write(shared.join("trb14-source/active.bin"), b"TRB14-ACTIVE-BLOB")
                .expect("active blob");
            f.fixture.git(&["-C", "trb14-source", "add", "active.bin"]);
            f.fixture.git(&[
                "-C",
                "trb14-source",
                "-c",
                "user.name=TRB14",
                "-c",
                "user.email=trb14@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "active append",
            ]);
            let active_push = git_cli::git_cli_as_user(
                &shared,
                SCOPE_WRITER,
                &token,
                &[
                    "-C",
                    "trb14-source",
                    "push",
                    "--no-thin",
                    &http_scope,
                    "HEAD:refs/libra/traces",
                ],
            );
            assert!(
                !active_push.status.success(),
                "active publication must fail closed: {}",
                String::from_utf8_lossy(&active_push.stderr)
            );
            let push_text = format!(
                "{}{}",
                String::from_utf8_lossy(&active_push.stdout),
                String::from_utf8_lossy(&active_push.stderr)
            );
            assert!(!push_text.contains("postgres://"), "{push_text}");
            let held = trace_stream::Entity::find_by_id(&stream.id)
                .one(&db)
                .await
                .expect("held stream")
                .expect("scope");
            assert_eq!(held.tip_oid.as_deref(), Some(third_tip.as_str()));
            let state: String = db
                .query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT state AS v FROM trace_storage_state".to_owned(),
                ))
                .await
                .expect("state")
                .expect("state row")
                .try_get("", "v")
                .expect("state text");
            assert_eq!(state, "active");
            let stored = walk_contains(&f.fixture.temp.path().join("objects"), body);
            assert!(
                stored,
                "the original object key remains after active refusal"
            );
            assert!(
                f.fixture
                    .service
                    .0
                    .as_mut()
                    .expect("service")
                    .try_wait()
                    .expect("poll")
                    .is_none(),
                "the binary stays up after the closed reads"
            );
        })
        .catch_unwind()
        .await;
        let cleanup = std::panic::catch_unwind(AssertUnwindSafe(|| {
            if let Some(fixture) = &mut fixture {
                fixture.stop();
            }
        }));
        let closed = db.close().await;
        drop(guard);
        if let Err(panic) = result {
            std::panic::resume_unwind(panic);
        }
        if let Err(panic) = cleanup {
            std::panic::resume_unwind(panic);
        }
        closed.expect("close reader fixture pool");
    }

    fn walk_contains(dir: &Path, needle: &[u8]) -> bool {
        let Ok(entries) = fs::read_dir(dir) else {
            return false;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_dir() {
                if walk_contains(&path, needle) {
                    return true;
                }
            } else if let Ok(bytes) = fs::read(&path)
                && bytes.windows(needle.len()).any(|window| window == needle)
            {
                return true;
            }
        }
        false
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn code_ref_boundary_legacy_advertisement() {
    disabled_http::code_ref_boundary_legacy_advertisement().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn http_git_bootstrap_index_empty() {
    disabled_http::bootstrap_index_readiness("empty").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn http_git_bootstrap_index_wrong_paths() {
    disabled_http::bootstrap_index_readiness("wrong").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn http_git_bootstrap_index_shared_blob_file_paths() {
    disabled_http::bootstrap_index_readiness("shared").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn http_git_sha1_roundtrip() {
    disabled_http::http_git_roundtrip("sha1").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn http_git_sha256_roundtrip() {
    disabled_http::http_git_roundtrip("sha256").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn code_clone_isolation_code_path_objects() {
    disabled_http::code_clone_isolation_code_path_objects().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn code_clone_isolation_exact_pack_matrix() {
    disabled_http::code_clone_isolation_exact_pack_matrix().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn code_clone_isolation_capacity_timeout_and_race() {
    disabled_http::code_clone_ref_budget_answers_413().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn code_clone_ref_budget_answers_413() {
    disabled_http::code_clone_ref_budget_answers_413().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn traces_disabled_http_discovery() {
    disabled_http::run(disabled_http::Endpoint::Discovery).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn traces_disabled_http_upload() {
    disabled_http::run(disabled_http::Endpoint::Upload).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn traces_disabled_http_receive() {
    disabled_http::run(disabled_http::Endpoint::Receive).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn traces_router_mount_follows_the_profile_switch() {
    disabled_http::run_traces_router_mount().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn discovery_wire_http_v0_metadata() {
    disabled_http::http_v0_metadata_discovery_probe().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn discovery_wire_http_sha1() {
    disabled_http::run_metadata_wire_matrix("sha1", false).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn discovery_wire_http_sha256() {
    disabled_http::run_metadata_wire_matrix("sha256", false).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_scoped_token_key_matrix() {
    disabled_http::run_ssh_scoped_token_key_matrix().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_scoped_token_key_roundtrip() {
    disabled_http::run_ssh_scoped_token_key_roundtrip().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn projection_worker_projects_real_push_and_resumes() {
    disabled_http::run_projection_worker().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn rebuild_cli_replays_and_resumes_an_indexed_prefix() {
    disabled_http::run_rebuild_cli().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn fragment_projection_splits_utf8_parts() {
    disabled_http::run_fragment_projection(false).await;
}

async fn no_extension_database() -> (traces_db::TracesDb, sea_orm::DatabaseConnection) {
    let admin_url = std::env::var("MEGA2_IT_DB_ADMIN_URL").expect("MEGA2_IT_DB_ADMIN_URL");
    let name = format!(
        "traces_noext_{}_{}",
        std::process::id(),
        uuid::Uuid::new_v4().simple()
    );
    let admin = sea_orm::Database::connect(admin_url.as_str())
        .await
        .expect("admin");
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("CREATE DATABASE {name} TEMPLATE template0"),
        ))
        .await
        .expect("create unique template0 database");
    // Construct the owned guard immediately after creation so failures during
    // setup still remove only this test's uniquely named database.
    let guard = traces_db::TracesDb {
        admin_url: admin_url.clone(),
        name: name.clone(),
    };
    admin.close().await.expect("close admin");
    let mut parsed = url::Url::parse(&admin_url).expect("admin url");
    parsed.set_path(&name);
    let db = sea_orm::Database::connect(parsed.as_str())
        .await
        .expect("no-extension database");
    mega2_core::traces_migration_ops::apply_migrations(&db, true)
        .await
        .expect("migrations without pg_trgm");
    (guard, db)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn gin_optional_startup_keeps_code_and_traces_without_extension() {
    disabled_http::run_fragment_projection(true).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn trace_typed_reader_paths() {
    disabled_http::trace_typed_reader_paths().await;
}

#[cfg(mega2_test_seam)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn trace_typed_publish_roundtrip() {
    disabled_http::trace_typed_publish_roundtrip().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn trace_typed_projection_and_transcript() {
    disabled_http::trace_typed_projection_and_transcript().await;
}

#[cfg(mega2_test_seam)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn trace_typed_publication_outcomes() {
    use mega2_core::traces_typed_test_ops as ops;

    let (guard, db) = traces_db::TracesDb::migrated().await;
    let principal = Uuid::new_v4().to_string();
    let target = Uuid::new_v4().to_string();
    let stream = Uuid::new_v4().to_string();
    let new_tip = "a".repeat(40);
    db.execute_unprepared(&format!(
        "INSERT INTO trace_principal (id) VALUES ('{principal}');
         INSERT INTO trace_target (id, target_kind, project_path, active)
             VALUES ('{target}', 'native', '/t/{target}', true);
         INSERT INTO trace_stream (id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, tip_oid)
             VALUES ('{stream}', '{principal}', '{target}', 's', '{}', 'sha1', '{new_tip}');
         INSERT INTO trace_ref_update (id, stream_id, ref_sequence, idempotency_key, new_tip, state, attempt_count)
             VALUES ('{}', '{stream}', 1, 'idem-outcome', '{new_tip}', 'indexed', 0)",
        Uuid::new_v4(),
        Uuid::new_v4()
    ))
    .await
    .expect("outcome fixture");

    // The journal names this stream and tip, and the stream tip still equals it.
    assert!(
        ops::journal_visible_after_unknown(&db, &stream, "idem-outcome", &new_tip)
            .await
            .expect("journal check")
    );
    // A missing journal is not a rollback.
    assert!(
        !ops::journal_visible_after_unknown(&db, &stream, "missing", &new_tip)
            .await
            .expect("missing journal")
    );
    // A different new tip does not match.
    assert!(
        !ops::journal_visible_after_unknown(&db, &stream, "idem-outcome", &"b".repeat(40))
            .await
            .expect("different tip")
    );
    // A journal whose tip the stream has not reached is not a commit.
    db.execute_unprepared(&format!(
        "UPDATE trace_stream SET tip_oid = '{}' WHERE id = '{stream}'",
        "c".repeat(40)
    ))
    .await
    .expect("advance tip");
    assert!(
        !ops::journal_visible_after_unknown(&db, &stream, "idem-outcome", &new_tip)
            .await
            .expect("advanced tip")
    );
    db.close().await.expect("close outcome pool");
    drop(guard);
}

#[cfg(mega2_test_seam)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn trace_typed_begin_production() {
    use mega2_core::traces_typed_test_ops as ops;

    let (guard, db) = traces_db::TracesDb::migrated().await;
    ops::prepare_indexes(&db).await.expect("indexes");
    let begun = ops::begin(&db, "it-begin-production")
        .await
        .expect("production begin path");
    assert_eq!(begun.state, "importing");
    let state: String = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT state AS v FROM trace_storage_state".to_owned(),
        ))
        .await
        .expect("state")
        .expect("state row")
        .try_get("", "v")
        .expect("state");
    assert_eq!(state, "importing");
    db.close().await.expect("close begin pool");
    drop(guard);
}

#[cfg(mega2_test_seam)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn trace_typed_index_worker() {
    use mega2_core::traces_typed_test_ops as ops;

    let (guard, db) = traces_db::TracesDb::migrated().await;
    ops::prepare_indexes(&db).await.expect("indexes");
    let store = ops::mock_objects();
    // One pending journal row makes the worker attempt a write.
    db.execute_unprepared("UPDATE trace_storage_state SET state = 'legacy' WHERE singleton")
        .await
        .expect("legacy");
    let principal = Uuid::new_v4().to_string();
    let target = Uuid::new_v4().to_string();
    let stream = Uuid::new_v4().to_string();
    db.execute_unprepared(&format!(
        "INSERT INTO trace_principal (id) VALUES ('{principal}');
         INSERT INTO trace_target (id, target_kind, project_path, active)
             VALUES ('{target}', 'native', '/t/{target}', true);
         INSERT INTO trace_stream (id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, tip_oid)
             VALUES ('{stream}', '{principal}', '{target}', 's', '{}', 'sha1', NULL);
         INSERT INTO trace_ref_update (id, stream_id, ref_sequence, idempotency_key, new_tip, state, attempt_count)
             VALUES ('{}', '{stream}', 1, '{}', '{}', 'pending', 0)",
        Uuid::new_v4(),
        Uuid::new_v4(),
        Uuid::new_v4(),
        "a".repeat(40)
    ))
    .await
    .expect("pending journal");
    let set_state = |state: &'static str| {
        let db = db.clone();
        async move {
            db.execute_unprepared(&format!(
                "UPDATE trace_storage_state SET state = '{state}' WHERE singleton"
            ))
            .await
            .expect("state");
        }
    };
    // Maintenance states index nothing, with either mode.
    for state in ["importing", "ready"] {
        set_state(state).await;
        assert_eq!(
            ops::index_once_for_test(&db, &store, true).await.unwrap(),
            0
        );
        assert_eq!(
            ops::index_once_for_test(&db, &store, false).await.unwrap(),
            0
        );
    }
    // Active typed worker runs; LegacyOnly refuses before any projection write.
    set_state("active").await;
    // The typed worker may reject the seeded row's integrity, but it must not
    // stop on a storage-state conflict.
    let typed = ops::index_once_for_test(&db, &store, true).await;
    assert!(
        !typed
            .as_ref()
            .is_err_and(|error| error.to_string().contains("storage_state_conflict")),
        "{typed:?}"
    );
    let legacy = ops::index_once_for_test(&db, &store, false)
        .await
        .expect_err("LegacyOnly active");
    assert!(
        legacy.to_string().contains("storage_state_conflict"),
        "{legacy}"
    );
    db.close().await.expect("close worker pool");
    drop(guard);
}

#[cfg(mega2_test_seam)]
#[test]
fn trace_typed_production_mode_switch() {
    use mega2_core::traces_typed_test_ops as ops;

    let store = ops::mock_objects();
    assert_eq!(
        ops::publisher_production_mode(&store),
        ops::TypedWriteMode::TypedV2
    );
}

#[cfg(mega2_test_seam)]
#[test]
fn trace_typed_publisher_constructor_mode() {
    use mega2_core::traces_typed_test_ops::{self as ops, TypedWriteMode};

    let store = ops::mock_objects();
    assert_eq!(ops::publisher_new_mode(&store), TypedWriteMode::LegacyOnly);
    assert_eq!(
        ops::publisher_explicit_mode(&store, TypedWriteMode::TypedV2),
        TypedWriteMode::TypedV2
    );
    assert_eq!(
        ops::publisher_production_mode(&store),
        TypedWriteMode::TypedV2
    );
}

#[cfg(mega2_test_seam)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn trace_typed_activation_and_fence() {
    use mega2_core::traces_typed_test_ops as ops;
    use sha2::{Digest, Sha256};

    let (guard, db) = traces_db::TracesDb::migrated().await;
    ops::prepare_indexes(&db).await.expect("keyset indexes");
    let begun = ops::begin(&db, "it-activate").await.expect("begin");
    assert_eq!(begun.state, "importing");
    assert_eq!(begun.journal_count, 0);
    assert_eq!(begun.visible_count, 0);

    let store = ops::mock_objects();
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(60);
    let verified = ops::verify(&db, &store, false, deadline)
        .await
        .expect("empty verify");
    assert!(!verified.read_only);
    let ready = ops::ready(&db, &store, deadline).await.expect("ready");
    assert_eq!(ready.state, "ready");

    // No current-W0 recovery record yet: activation stays refused.
    assert!(ops::activate_for_test(&db).await.is_err());

    let evidence = b"continuous-archive: on\nrpo: 5m\nrestore-drill: 2026-12-03\n";
    let digest: [u8; 32] = Sha256::digest(evidence).into();
    ops::record_recovery(
        &db,
        "it-activate",
        evidence,
        &digest,
        &[0x11u8; 32],
        &[0x22u8; 32],
    )
    .await
    .expect("record recovery");

    // Activation requires the admission singleton and fresh samples.
    ops::admission_set_for_test(
        &db, 1_000, "closed", None, 0, 0, "it-data", "it-wal", 3600, 1, 1, 0, 1, 0,
    )
    .await
    .expect("admission");
    db.execute_unprepared(
        "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
         VALUES ('it-data', 10000000000, 1, clock_timestamp(), 'it-data'),
                ('it-wal', 10000000000, 1, clock_timestamp(), 'it-wal')",
    )
    .await
    .expect("volume readings");
    // The fixture enters active only through the maintenance service.
    let active = ops::activate_for_test(&db).await.expect("activate");
    assert_eq!(active.state, "active");
    assert_eq!(active.journal_watermark, begun.journal_watermark);
    assert_eq!(active.journal_count, begun.journal_count);
    assert_eq!(active.visible_count, begun.visible_count);
    let state: String = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT state AS v FROM trace_storage_state".to_owned(),
        ))
        .await
        .expect("state query")
        .expect("state row")
        .try_get("", "v")
        .expect("state");
    assert_eq!(state, "active");

    // The committed journal watermark did not move past the locked W0.
    let stored_count: i64 = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT journal_count AS v FROM trace_storage_state".to_owned(),
        ))
        .await
        .expect("journal count query")
        .expect("journal count row")
        .try_get("", "v")
        .expect("journal count");
    assert!(stored_count <= begun.journal_count);

    // A non-read-only verify on active is refused and leaves the state alone.
    let rejected = ops::verify(&db, &store, false, deadline)
        .await
        .expect_err("active non-read-only verify");
    assert!(
        rejected
            .to_string()
            .contains("non-read-only verify rejects"),
        "{rejected}"
    );

    // Unmarked DML on a fenced table is refused after activation.
    let fenced = db
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "UPDATE trace_stream SET tip_oid = tip_oid".to_owned(),
        ))
        .await
        .expect_err("active fence rejects unmarked write");
    assert!(fenced.to_string().contains("fence"), "{fenced}");

    db.close().await.expect("close activation pool");
    drop(guard);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_git_sha1_roundtrip() {
    disabled_http::ssh_git_roundtrip("sha1").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_git_sha256_roundtrip() {
    disabled_http::ssh_git_roundtrip("sha256").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn discovery_wire_ssh_sha1() {
    disabled_http::run_metadata_wire_matrix("sha1", true).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn discovery_wire_ssh_sha256() {
    disabled_http::run_metadata_wire_matrix("sha256", true).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_scope_auth_reserved_login_rejects_none() {
    disabled_http::reserved_login_rejects_none().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_scope_auth_ordinary_anonymous_cannot_exec_traces() {
    disabled_http::scope_auth(disabled_http::ScopeAuthCase::Anonymous).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_scope_auth_static_namespace_owner_and_paths() {
    disabled_http::scope_auth(disabled_http::ScopeAuthCase::Static).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_scope_auth_mono_rowid_owner_and_project_write() {
    disabled_http::scope_auth(disabled_http::ScopeAuthCase::Mono).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_scope_auth_deleted_key_cannot_exec_on_authenticated_session() {
    disabled_http::scope_auth(disabled_http::ScopeAuthCase::Deleted).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_scope_auth_replaced_same_key_id_cannot_reuse_authenticated_session() {
    disabled_http::scope_auth(disabled_http::ScopeAuthCase::Replaced).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_scope_auth_ambiguous_fingerprint_rejects_same_and_distinct_accounts() {
    disabled_http::scope_auth(disabled_http::ScopeAuthCase::Ambiguous).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ssh_scope_auth_requires_verified_key_not_offered_key() {
    disabled_http::scope_auth(disabled_http::ScopeAuthCase::VerifiedKey).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn traces_disabled_ssh_upload() {
    disabled_http::run_ssh(false).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn traces_disabled_ssh_receive() {
    disabled_http::run_ssh(true).await;
}

async fn gin_operator_database() -> (traces_db::TracesDb, sea_orm::DatabaseConnection, String) {
    let admin_url = std::env::var("MEGA2_IT_DB_ADMIN_URL").expect("MEGA2_IT_DB_ADMIN_URL");
    let name = format!(
        "traces_gin_op_{}_{}",
        std::process::id(),
        Uuid::new_v4().simple()
    );
    let admin = sea_orm::Database::connect(admin_url.as_str())
        .await
        .expect("admin");
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("CREATE DATABASE {name} TEMPLATE template0"),
        ))
        .await
        .expect("create operator test database");
    let guard = traces_db::TracesDb {
        admin_url: admin_url.clone(),
        name: name.clone(),
    };
    let _ = admin.close().await;
    let mut parsed = url::Url::parse(&admin_url).expect("admin url");
    parsed.set_path(&name);
    let db = sea_orm::Database::connect(parsed.as_str())
        .await
        .expect("operator test database");
    mega2_core::traces_migration_ops::apply_migrations(&db, true)
        .await
        .expect("operator migrations");
    for sql in [
        "CREATE SCHEMA IF NOT EXISTS mega2_extensions AUTHORIZATION mega2_traces_ext_owner",
        "CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA mega2_extensions VERSION '1.6'",
    ] {
        db.execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            sql.to_owned(),
        ))
        .await
        .expect("trusted extension in operator database");
    }
    (guard, db, parsed.to_string())
}

fn gin_operator_cli(
    config: &std::path::Path,
    admin_url: &str,
    descriptor: &std::path::Path,
    action: &str,
    timeout: u64,
) -> std::process::Output {
    std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
        .arg("--config")
        .arg(config)
        .args(["traces", "search-index", "--action", action])
        .arg("--descriptor-file")
        .arg(descriptor)
        .arg("--execution-timeout")
        .arg(timeout.to_string())
        .env("MEGA2_TRACES_PG_ADMIN_URL", admin_url)
        .output()
        .expect("run traces search-index")
}

fn gin_operator_config(dir: &tempfile::TempDir) -> PathBuf {
    let path = dir.path().join("config.toml");
    std::fs::copy(
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
        &path,
    )
    .expect("copy operator config");
    path
}

fn gin_receipt(path: &std::path::Path) -> serde_json::Value {
    serde_json::from_slice(&std::fs::read(path).expect("descriptor receipt"))
        .expect("descriptor json")
}

async fn gin_index_row(db: &sea_orm::DatabaseConnection) -> Option<(i64, bool, bool)> {
    db.query_one_raw(Statement::from_string(
        DatabaseBackend::Postgres,
        "SELECT i.oid::bigint AS index_oid, ix.indisvalid AS valid, ix.indisready AS ready
         FROM pg_catalog.pg_index ix
         JOIN pg_catalog.pg_class i ON i.oid = ix.indexrelid
         JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
         WHERE i.relname = 'trace_fragment_ascii_fold_trgm_v1'
           AND n.nspname = current_schema()"
            .to_owned(),
    ))
    .await
    .expect("index row")
    .map(|row| {
        (
            row.try_get("", "index_oid").expect("oid"),
            row.try_get("", "valid").expect("valid"),
            row.try_get("", "ready").expect("ready"),
        )
    })
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn gin_operator_repair_ready_no_index_and_own_invalid() {
    let (_guard, db, admin_url) = gin_operator_database().await;
    let dir = tempfile::tempdir().expect("operator tempdir");
    let config = gin_operator_config(&dir);
    let descriptor = dir.path().join("descriptor.json");

    let inspect = gin_operator_cli(&config, &admin_url, &descriptor, "inspect", 1800);
    assert!(
        inspect.status.success(),
        "inspect no-index: {}",
        String::from_utf8_lossy(&inspect.stderr)
    );
    let receipt = gin_receipt(&descriptor);
    assert_eq!(receipt["index_version"].as_i64(), Some(1));
    assert!(receipt["index_oid"].is_null());
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            std::fs::metadata(&descriptor)
                .expect("descriptor mode")
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
    }

    let repair = gin_operator_cli(&config, &admin_url, &descriptor, "repair", 60);
    assert!(
        repair.status.success(),
        "repair no-index: {}",
        String::from_utf8_lossy(&repair.stderr)
    );
    let first_oid = gin_index_row(&db).await.expect("index after repair");
    assert!(first_oid.1 && first_oid.2, "index must be valid and ready");
    let receipt = gin_receipt(&descriptor);
    assert_eq!(receipt["index_oid"].as_i64(), Some(first_oid.0));

    db.execute_raw(Statement::from_string(
        DatabaseBackend::Postgres,
        "UPDATE pg_catalog.pg_index SET indisvalid = false
         WHERE indexrelid = (
             SELECT i.oid FROM pg_catalog.pg_class i
             JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
             WHERE i.relname = 'trace_fragment_ascii_fold_trgm_v1'
               AND n.nspname = current_schema()
         )"
        .to_owned(),
    ))
    .await
    .expect("make own index invalid");
    let inspect_invalid = gin_operator_cli(&config, &admin_url, &descriptor, "inspect", 1800);
    assert!(inspect_invalid.status.success(), "inspect own invalid");
    let before = gin_receipt(&descriptor);
    assert_eq!(before["index_oid"].as_i64(), Some(first_oid.0));

    let repair_invalid = gin_operator_cli(&config, &admin_url, &descriptor, "repair", 60);
    assert!(
        repair_invalid.status.success(),
        "repair own invalid: {}",
        String::from_utf8_lossy(&repair_invalid.stderr)
    );
    let second_oid = gin_index_row(&db).await.expect("rebuilt index");
    assert!(second_oid.1 && second_oid.2);
    assert_ne!(first_oid.0, second_oid.0, "rebuild must replace the OID");
    let after = gin_receipt(&descriptor);
    assert_eq!(after["index_oid"].as_i64(), Some(second_oid.0));
    let _ = db.close().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn gin_operator_mismatch_refuses_drop_and_preserves_object() {
    let (_guard, db, admin_url) = gin_operator_database().await;
    let dir = tempfile::tempdir().expect("operator tempdir");
    let config = gin_operator_config(&dir);
    let descriptor = dir.path().join("descriptor.json");
    db.execute_raw(Statement::from_string(
        DatabaseBackend::Postgres,
        "CREATE INDEX trace_fragment_ascii_fold_trgm_v1 ON trace_fragment (ascii_fold)".to_owned(),
    ))
    .await
    .expect("mismatched btree index");
    let before = gin_index_row(&db).await.expect("mismatched index exists");

    for action in ["inspect", "repair"] {
        let output = gin_operator_cli(&config, &admin_url, &descriptor, action, 60);
        assert!(
            !output.status.success(),
            "{action} must refuse mismatched index"
        );
        assert!(
            String::from_utf8_lossy(&output.stderr).contains("repair refused")
                || String::from_utf8_lossy(&output.stderr).contains("canonical DDL"),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(!descriptor.exists(), "{action} must not write a receipt");
        let after = gin_index_row(&db).await.expect("mismatched index kept");
        assert_eq!(before.0, after.0, "rejected object must not be dropped");
    }
    let _ = db.close().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn gin_operator_lease_blocks_then_allows_repair() {
    let (_guard, db, admin_url) = gin_operator_database().await;
    let dir = tempfile::tempdir().expect("operator tempdir");
    let config = gin_operator_config(&dir);
    let descriptor = dir.path().join("descriptor.json");

    let mut holder = db
        .get_postgres_connection_pool()
        .acquire()
        .await
        .expect("lease holder");
    holder.close_on_drop();
    let locked: bool = sea_orm::sqlx::query_scalar(
        "SELECT pg_try_advisory_lock(hashtextextended('trace_fragment_ascii_fold_trgm_v1:' || to_regclass('trace_fragment')::oid::text, 0))",
    )
    .fetch_one(&mut *holder)
    .await
    .expect("take shared lease");
    assert!(locked);

    let blocked = gin_operator_cli(&config, &admin_url, &descriptor, "repair", 60);
    assert!(!blocked.status.success(), "busy lease must not build");
    assert!(
        gin_index_row(&db).await.is_none(),
        "no index while lease is busy"
    );
    assert!(!descriptor.exists());

    let released: bool = sea_orm::sqlx::query_scalar(
        "SELECT pg_advisory_unlock(hashtextextended('trace_fragment_ascii_fold_trgm_v1:' || to_regclass('trace_fragment')::oid::text, 0))",
    )
    .fetch_one(&mut *holder)
    .await
    .expect("release lease");
    assert!(released);
    drop(holder);

    let repaired = gin_operator_cli(&config, &admin_url, &descriptor, "repair", 60);
    assert!(
        repaired.status.success(),
        "repair after lease release: {}",
        String::from_utf8_lossy(&repaired.stderr)
    );
    let index = gin_index_row(&db).await.expect("index after release");
    assert!(index.1 && index.2);
    let owner: String = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT pg_catalog.pg_get_userbyid(i.relowner) AS owner
             FROM pg_catalog.pg_class i
             JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
             WHERE i.relname = 'trace_fragment_ascii_fold_trgm_v1'
               AND n.nspname = current_schema()"
                .to_owned(),
        ))
        .await
        .expect("index owner")
        .expect("owner row")
        .try_get("", "owner")
        .expect("owner");
    assert!(!owner.is_empty());
    let _ = db.close().await;
}

/// MTR-18 VER-1: the real HTTP transcript read stays inside the fixed byte
/// budget, never cuts a UTF-8 character, and continues with its cursor.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn traces_snapshot_transcript_transcript_api_reads_the_fixed_scope_within_the_byte_budget() {
    disabled_http::with_navigation_snapshot(
        disabled_http::NavigationCase::Transcript,
        check_transcript_navigation,
    )
    .await;
}

async fn check_transcript_navigation(runtime: disabled_http::NavigationClient) {
    let stream = &runtime.stream;
    let sessions = format!("/api/v1/traces/streams/{stream}/sessions");
    let rows = runtime.items(&sessions).await;
    assert_eq!(rows[0]["session_key"], disabled_http::NAV_SESSION);
    let session = rows[0]["session_id"].as_str().expect("returned session id");
    let checkpoints = runtime
        .items(&format!("{sessions}/{session}/checkpoints"))
        .await;
    assert_eq!(checkpoints.len(), 1);
    let checkpoint = checkpoints[0]["checkpoint_id"]
        .as_str()
        .expect("returned checkpoint id");
    let body = disabled_http::NAV_BODY;
    let base = format!("{sessions}/{session}/checkpoints/{checkpoint}/transcript");
    let (status, text) = runtime.get(&base).await;
    assert_eq!(status, 200, "transcript status: {text}");
    let json: serde_json::Value = serde_json::from_str(&text).expect("transcript JSON");
    assert_eq!(json["text"], body);
    assert_eq!(json["byte_start"], 0);
    assert_eq!(json["byte_end"], body.len());
    assert_eq!(
        json["content_digest"],
        hex::encode(<sha2::Sha256 as sha2::Digest>::digest(body.as_bytes()))
    );
    assert_eq!(json["truncated"], false);
    assert!(json["next_cursor"].is_null(), "{text}");
    assert_eq!(json["checkpoint_id"], checkpoint);

    let (status, text) = runtime.get(&format!("{base}?max_bytes=7")).await;
    assert_eq!(status, 200, "transcript budget status: {text}");
    let json: serde_json::Value = serde_json::from_str(&text).expect("transcript budget JSON");
    assert_eq!(json["truncated"], true);
    let first = json["text"].as_str().expect("budgeted text").to_owned();
    assert_eq!(first, "第一");
    assert!(first.len() < 7, "the budget must be respected: {first:?}");
    assert!(body.starts_with(first.as_str()), "{first:?}");
    let cursor = json["next_cursor"]
        .as_str()
        .expect("transcript next cursor")
        .to_owned();

    let (status, text) = runtime
        .get(&format!("{base}?max_bytes=7&cursor={cursor}"))
        .await;
    assert_eq!(status, 200, "transcript cursor status: {text}");
    let json: serde_json::Value = serde_json::from_str(&text).expect("transcript cursor JSON");
    let second = json["text"].as_str().expect("continued text").to_owned();
    assert_eq!(json["truncated"], true);
    assert_eq!(json["byte_start"], first.len());
    assert!(!second.is_empty());
    assert!(
        body.starts_with(&format!("{first}{second}")),
        "the continuation must resume after the first page: {first:?} {second:?}"
    );

    let (status, text) = runtime.get(&format!("{base}?max_bytes=131073")).await;
    assert_eq!(status, 400, "transcript over-budget status: {text}");
    assert!(text.contains("invalid_parameter"), "{text}");

    let (status, text) = runtime
        .get(&format!(
            "{sessions}/{session}/checkpoints/{}/transcript",
            uuid::Uuid::new_v4()
        ))
        .await;
    assert_eq!(status, 404, "unknown checkpoint transcript status: {text}");
    assert!(text.contains("unknown_scope"), "{text}");
}

/// MTR-90 VER-1: the real HTTP checkpoint list and detail honour the fixed
/// metadata page budget and the target read decision.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn traces_snapshot_checkpoints_checkpoint_navigation_list_and_detail_follow_the_fixed_page_budget()
 {
    disabled_http::with_navigation_snapshot(
        disabled_http::NavigationCase::Checkpoints,
        |runtime| async move {
            let stream = &runtime.stream;
            let sessions = format!("/api/v1/traces/streams/{stream}/sessions");
            let rows = runtime.items(&sessions).await;
            assert_eq!(rows[0]["session_key"], disabled_http::NAV_SESSION);
            let session = rows[0]["session_id"].as_str().expect("returned session id");
            assert_eq!(rows.len(), 2);
            assert_eq!(rows[0]["checkpoint_count"], 210);
            assert_eq!(rows[1]["checkpoint_count"], 1);
            let other = rows[1]["session_id"].as_str().unwrap();
            let other_base = format!("{sessions}/{other}/checkpoints");
            let others = runtime.items(&other_base).await;
            assert_eq!(others.len(), 1);
            assert_eq!(others[0]["checkpoint_key"], "aa0000b");
            let base = format!("/api/v1/traces/streams/{stream}/sessions/{session}/checkpoints");
            let (status, body) = runtime.get(&base).await;
            assert_eq!(status, 200, "checkpoints list status: {body}");
            let json: serde_json::Value =
                serde_json::from_str(&body).expect("checkpoints list JSON");
            let items = json["items"].as_array().expect("checkpoints items");
            assert_eq!(
                items.len(),
                50,
                "omitting limit must use the protocol default of 50"
            );
            let first_id = items[0]["checkpoint_id"].as_str().unwrap().to_owned();
            for (index, item) in items.iter().enumerate() {
                assert_eq!(item["checkpoint_key"], format!("aa{index:04}"));
                assert_eq!(item["session_id"], session);
            }
            assert_eq!(items[0]["code_link"], disabled_http::NAV_CODE);
            let first_key = items[0]["checkpoint_key"]
                .as_str()
                .expect("first checkpoint key")
                .to_owned();
            let cursor = json["next_cursor"]
                .as_str()
                .expect("checkpoints next cursor")
                .to_owned();

            let (status, body) = runtime.get(&format!("{base}?limit=200")).await;
            assert_eq!(status, 200, "checkpoints limit=200 status: {body}");
            let json: serde_json::Value =
                serde_json::from_str(&body).expect("checkpoints limit=200 JSON");
            assert_eq!(
                json["items"].as_array().expect("checkpoints items").len(),
                200,
                "limit=200 must be accepted"
            );

            let (status, body) = runtime.get(&format!("{base}?limit=201")).await;
            assert_eq!(status, 400, "checkpoints limit=201 status: {body}");
            assert!(body.contains("invalid_parameter"), "{body}");

            let (status, body) = runtime
                .get(&format!("{base}?limit=50&cursor={cursor}"))
                .await;
            assert_eq!(status, 200, "checkpoints cursor status: {body}");
            let json: serde_json::Value =
                serde_json::from_str(&body).expect("checkpoints cursor JSON");
            let items = json["items"].as_array().expect("checkpoints cursor items");
            assert_eq!(items.len(), 50, "the cursor page keeps the default budget");
            assert_ne!(
                items[0]["checkpoint_key"]
                    .as_str()
                    .expect("cursor page checkpoint key"),
                first_key.as_str(),
                "the cursor page must continue after the first page"
            );

            assert_eq!(items[0]["checkpoint_key"], "aa0050");
            let (status, body) = runtime.get(&format!("{other_base}?cursor={cursor}")).await;
            assert_eq!(status, 400, "{body}");
            assert!(body.contains("invalid_cursor"), "{body}");
            let (status, body) = runtime.get(&format!("{other_base}/{first_id}")).await;
            assert_eq!(status, 404, "{body}");
            assert!(body.contains("unknown_scope"), "{body}");
            let (status, body) = runtime.get(&format!("{base}/{first_id}")).await;
            assert_eq!(status, 200, "checkpoint detail status: {body}");
            let json: serde_json::Value =
                serde_json::from_str(&body).expect("checkpoint detail JSON");
            assert_eq!(json["checkpoint_key"], "aa0000");
            assert_eq!(json["checkpoint_id"], first_id);
            assert_eq!(json["code_link"], disabled_http::NAV_CODE);
            assert_eq!(json["byte_start"], 0);
            assert_eq!(json["byte_end"], disabled_http::NAV_BODY.len());
            assert_eq!(json["session_id"], session);

            let (status, body) = runtime
                .get(&format!("{base}/{}", uuid::Uuid::new_v4()))
                .await;
            assert_eq!(status, 404, "unknown checkpoint status: {body}");
            assert!(body.contains("unknown_scope"), "{body}");

            let (status, body) = runtime
                .get(&format!(
                    "/api/v1/traces/streams/{stream}/sessions/{}/checkpoints",
                    uuid::Uuid::new_v4()
                ))
                .await;
            assert_eq!(status, 404, "unknown session status: {body}");
            assert!(body.contains("unknown_scope"), "{body}");
        },
    )
    .await;
}

/// MTR-17 VER-1: the real HTTP sessions list and detail honour the fixed
/// metadata page budget and the target read decision.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn traces_snapshot_sessions_session_navigation_list_and_detail_follow_the_fixed_page_budget()
{
    disabled_http::with_navigation_snapshot(
        disabled_http::NavigationCase::Sessions,
        |runtime| async move {
            let stream = &runtime.stream;
            let (status, body) = runtime
                .get(&format!("/api/v1/traces/streams/{stream}/sessions"))
                .await;
            assert_eq!(status, 200, "sessions list status: {body}");
            let json: serde_json::Value = serde_json::from_str(&body).expect("sessions list JSON");
            let items = json["items"].as_array().expect("sessions items");
            assert_eq!(
                items.len(),
                50,
                "omitting limit must use the protocol default of 50"
            );
            let first_id = items[0]["session_id"].as_str().unwrap().to_owned();
            assert_eq!(items[0]["session_key"], disabled_http::NAV_SESSION);
            assert_eq!(items[0]["checkpoint_count"], 1);
            let first_session_key = items[0]["session_key"]
                .as_str()
                .expect("first session key")
                .to_owned();
            let cursor = json["next_cursor"]
                .as_str()
                .expect("sessions next cursor")
                .to_owned();

            let (status, body) = runtime
                .get(&format!(
                    "/api/v1/traces/streams/{stream}/sessions?limit=200"
                ))
                .await;
            assert_eq!(status, 200, "sessions limit=200 status: {body}");
            let json: serde_json::Value =
                serde_json::from_str(&body).expect("sessions limit=200 JSON");
            assert_eq!(
                json["items"].as_array().expect("sessions items").len(),
                200,
                "limit=200 must be accepted"
            );

            let (status, body) = runtime
                .get(&format!(
                    "/api/v1/traces/streams/{stream}/sessions?limit=201"
                ))
                .await;
            assert_eq!(status, 400, "sessions limit=201 status: {body}");
            assert!(body.contains("invalid_parameter"), "{body}");

            let (status, body) = runtime
                .get(&format!(
                    "/api/v1/traces/streams/{stream}/sessions?limit=50&cursor={cursor}"
                ))
                .await;
            assert_eq!(status, 200, "sessions cursor status: {body}");
            let json: serde_json::Value =
                serde_json::from_str(&body).expect("sessions cursor JSON");
            let items = json["items"].as_array().expect("sessions cursor items");
            assert_eq!(items.len(), 50, "the cursor page keeps the default budget");
            assert_ne!(
                items[0]["session_key"]
                    .as_str()
                    .expect("cursor page session key"),
                first_session_key.as_str(),
                "the cursor page must continue after the first page"
            );

            let (status, body) = runtime
                .get(&format!(
                    "/api/v1/traces/streams/{stream}/sessions/{first_id}"
                ))
                .await;
            assert_eq!(status, 200, "session detail status: {body}");
            let json: serde_json::Value = serde_json::from_str(&body).expect("session detail JSON");
            assert_eq!(json["session_key"], disabled_http::NAV_SESSION);
            assert_eq!(json["session_id"], first_id);
            assert_eq!(json["code_link"], disabled_http::NAV_CODE);
            let filtered = runtime
                .items(&format!(
                    "/api/v1/traces/streams/{stream}/sessions?session={}&code_commit={}",
                    disabled_http::NAV_SESSION,
                    disabled_http::NAV_CODE
                ))
                .await;
            assert_eq!(filtered.len(), 1);
            assert_eq!(filtered[0]["session_id"], first_id);
            assert!(json["code_link"].is_string(), "{body}");

            let (status, body) = runtime
                .get(&format!(
                    "/api/v1/traces/streams/{stream}/sessions/session-missing"
                ))
                .await;
            assert_eq!(status, 404, "unknown session status: {body}");
            assert!(body.contains("unknown_scope"), "{body}");

            let (status, body) = runtime
                .get(&format!(
                    "/api/v1/traces/streams/{}/sessions",
                    uuid::Uuid::new_v4()
                ))
                .await;
            assert_eq!(status, 404, "unknown stream status: {body}");
            assert!(body.contains("unknown_scope"), "{body}");
        },
    )
    .await;
}

/// MTR-89 VER-1: the real HTTP capabilities response carries the same fixed
/// limits DTO that the public protocol constants define.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn capability_limits_http_live_matches_the_public_protocol_constants() {
    use mega2_core::config::TracesProtocolLimits;

    let runtime = traces_runtime::TracesRuntime::start().await;
    let (status, body) = runtime.get("/api/v1/traces/capabilities").await;
    assert_eq!(status, 200, "capabilities status: {body}");
    let json: serde_json::Value = serde_json::from_str(&body).expect("capabilities JSON");
    assert_eq!(json["protocol"], "libra-traces/v1");
    assert_eq!(json["server_id"], "11111111-1111-4111-8111-111111111111");
    assert_eq!(json["git_transports"], serde_json::json!(["http", "ssh"]));
    assert_eq!(
        json["object_formats"],
        serde_json::json!(["sha1", "sha256"])
    );

    let limits = &json["limits"];
    let expected = [
        ("max_object_bytes", TracesProtocolLimits::MAX_OBJECT_BYTES),
        (
            "max_metadata_bytes",
            TracesProtocolLimits::MAX_METADATA_BYTES,
        ),
        (
            "max_manifest_bytes",
            TracesProtocolLimits::MAX_MANIFEST_BYTES,
        ),
        ("max_pack_bytes", TracesProtocolLimits::MAX_PACK_BYTES),
        ("max_decoded_bytes", TracesProtocolLimits::MAX_DECODED_BYTES),
        ("max_objects", TracesProtocolLimits::MAX_OBJECTS),
        ("max_new_commits", TracesProtocolLimits::MAX_NEW_COMMITS),
        ("max_delta_depth", TracesProtocolLimits::MAX_DELTA_DEPTH),
        ("max_tree_depth", TracesProtocolLimits::MAX_TREE_DEPTH),
        (
            "ingest_timeout_seconds",
            TracesProtocolLimits::INGEST_TIMEOUT_SECONDS,
        ),
        (
            "metadata_limit_default",
            TracesProtocolLimits::METADATA_LIMIT_DEFAULT,
        ),
        (
            "search_limit_default",
            TracesProtocolLimits::SEARCH_LIMIT_DEFAULT,
        ),
        (
            "text_bytes_default",
            TracesProtocolLimits::TEXT_BYTES_DEFAULT,
        ),
        (
            "metadata_limit_max",
            TracesProtocolLimits::METADATA_LIMIT_MAX,
        ),
        ("search_limit_max", TracesProtocolLimits::SEARCH_LIMIT_MAX),
        ("text_bytes_max", TracesProtocolLimits::TEXT_BYTES_MAX),
        ("query_bytes_min", TracesProtocolLimits::QUERY_BYTES_MIN),
        ("query_bytes_max", TracesProtocolLimits::QUERY_BYTES_MAX),
        (
            "response_bytes_max",
            TracesProtocolLimits::RESPONSE_BYTES_MAX,
        ),
        (
            "candidate_fragments_max",
            TracesProtocolLimits::CANDIDATE_FRAGMENTS_MAX,
        ),
        ("scan_bytes_max", TracesProtocolLimits::SCAN_BYTES_MAX),
        ("query_timeout_ms", TracesProtocolLimits::QUERY_TIMEOUT_MS),
    ];
    assert_eq!(expected.len(), 22);
    for (name, value) in expected {
        assert_eq!(
            limits[name],
            serde_json::json!(value),
            "capabilities limit {name} does not match the protocol constant"
        );
    }
    assert_eq!(limits.as_object().expect("limits object").len(), 22);
}

/// MTR-89 VER-2: the runtime OpenAPI document resolves the capabilities
/// response to the same typed limits component.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn capability_limits_openapi_live_resolves_the_typed_component() {
    let runtime = traces_runtime::TracesRuntime::start().await;
    let (status, body) = runtime.get("/api/openapi.json").await;
    assert_eq!(status, 200, "openapi status: {body}");
    let document: serde_json::Value = serde_json::from_str(&body).expect("openapi JSON");

    let capabilities_path = document["paths"]["/api/v1/traces/capabilities"]["get"]
        .as_object()
        .expect("capabilities GET operation")
        .clone();
    let content = capabilities_path["responses"]["200"]["content"]
        .as_object()
        .expect("capabilities 200 content")
        .clone();
    let application_json = content
        .get("application/json")
        .expect("capabilities application/json content");
    let schema_ref = application_json["schema"]["$ref"]
        .as_str()
        .expect("capabilities schema reference")
        .to_owned();
    assert!(
        schema_ref.contains("TracesCapabilities"),
        "capabilities schema reference is not the typed component: {schema_ref}"
    );

    let components = document["components"]["schemas"]
        .as_object()
        .expect("openapi components schemas");
    let capabilities_name = schema_ref
        .rsplit('/')
        .next()
        .expect("schema component name");
    let capabilities = components
        .get(capabilities_name)
        .unwrap_or_else(|| panic!("missing capabilities component {capabilities_name}"))
        .clone();
    let properties = capabilities["properties"]
        .as_object()
        .expect("capabilities properties")
        .clone();
    let limits_ref = properties["limits"]["$ref"]
        .as_str()
        .unwrap_or_else(|| {
            panic!(
                "capabilities limits is not a component reference: {}",
                properties["limits"]
            )
        })
        .to_owned();
    assert!(
        limits_ref.contains("TracesCapabilityLimits"),
        "capabilities limits reference is not the typed component: {limits_ref}"
    );

    let limits_name = limits_ref
        .rsplit('/')
        .next()
        .expect("limits component name");
    let limits = components
        .get(limits_name)
        .unwrap_or_else(|| panic!("missing limits component {limits_name}"))
        .clone();
    let limit_properties = limits["properties"]
        .as_object()
        .expect("limits properties")
        .clone();
    let required = limits["required"]
        .as_array()
        .expect("limits required list")
        .clone();
    let expected = [
        "max_object_bytes",
        "max_metadata_bytes",
        "max_manifest_bytes",
        "max_pack_bytes",
        "max_decoded_bytes",
        "max_objects",
        "max_new_commits",
        "max_delta_depth",
        "max_tree_depth",
        "ingest_timeout_seconds",
        "metadata_limit_default",
        "search_limit_default",
        "text_bytes_default",
        "metadata_limit_max",
        "search_limit_max",
        "text_bytes_max",
        "query_bytes_min",
        "query_bytes_max",
        "response_bytes_max",
        "candidate_fragments_max",
        "scan_bytes_max",
        "query_timeout_ms",
    ];
    assert_eq!(expected.len(), 22);
    for name in expected {
        assert!(
            limit_properties.contains_key(name),
            "runtime OpenAPI limits schema is missing {name}"
        );
        assert!(
            required.iter().any(|value| value == name),
            "runtime OpenAPI limits schema does not require {name}"
        );
    }
    assert_eq!(limit_properties.len(), 22);
}

/// MTR-54 VER-1: the live capabilities response reports the readiness
/// projection. The CJK capability is measured from the deployed locale, and
/// the mounted search surface follows the process index state.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn capability_readiness_projects_the_measured_locale_capability() {
    let runtime = traces_runtime::TracesRuntime::start().await;
    let (status, mut body) = runtime.get("/api/v1/traces/capabilities").await;
    assert_eq!(status, 200, "capabilities status: {body}");
    let mut json: serde_json::Value = serde_json::from_str(&body).expect("capabilities JSON");

    // The readiness flags are booleans, never a readiness string.
    for name in [
        "search_ready",
        "cjk_index_supported",
        "bounded_scan_supported",
    ] {
        assert!(json[name].is_boolean(), "{name} is not a boolean: {body}");
    }

    // The route is mounted and the fixture installs the reviewed extension,
    // so the background catalog pass must reach Ready. Poll instead of
    // sampling the startup race.
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    loop {
        if json["search_ready"] == serde_json::json!(true) {
            assert_eq!(
                json["bounded_scan_supported"],
                serde_json::json!(true),
                "a ready search surface must advertise its bounded scan: {body}"
            );
            assert!(
                json.get("search_unavailable_reason").is_none(),
                "a ready search surface must not carry an unavailable reason: {body}"
            );
            break;
        }
        assert_eq!(json["search_ready"], serde_json::json!(false));
        assert_eq!(
            json["bounded_scan_supported"],
            serde_json::json!(false),
            "an unavailable search surface must not advertise its bounded scan: {body}"
        );
        assert!(
            json["search_unavailable_reason"].is_string(),
            "an unavailable search surface must carry a stable reason: {body}"
        );
        assert!(
            std::time::Instant::now() < deadline,
            "the process index did not become ready within 30s: {body}"
        );
        tokio::time::sleep(std::time::Duration::from_millis(200)).await;
        let (status, next_body) = runtime.get("/api/v1/traces/capabilities").await;
        assert_eq!(status, 200, "capabilities status: {next_body}");
        body = next_body;
        json = serde_json::from_str(&body).expect("capabilities JSON");
    }

    // The CJK capability matches what the live locale actually extracts. The
    // probe needs the extension, so a database without it reports false.
    let expected_cjk: bool = {
        use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};
        match runtime
            .db()
            .query_all_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT cardinality(mega2_extensions.show_trgm($1)) > 0 AS has_cjk_trigram",
                ["中文測".into()],
            ))
            .await
        {
            Ok(rows) => rows
                .first()
                .and_then(|row| row.try_get::<bool>("", "has_cjk_trigram").ok())
                .unwrap_or(false),
            // The extension is missing in this database, so no CJK trigram can
            // be extracted from it.
            Err(_) => false,
        }
    };
    assert_eq!(
        json["cjk_index_supported"],
        serde_json::json!(expected_cjk),
        "the CJK capability must match the live locale: {body}"
    );

    // The version fields are declared accurately.
    assert_eq!(json["api_version"], serde_json::json!("v1"));
    assert_eq!(json["schema_version"], serde_json::json!(1));
    assert_eq!(json["index_version"], serde_json::json!(1));
}

/// MTR-20 VER-1: the mounted search route returns one representative
/// evidence per hit, counts repeated evidence, and reports its coverage.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn search_api_returns_representative_evidence_and_a_coverage_report() {
    use sea_orm::{ConnectionTrait, Statement};

    let runtime = traces_runtime::TracesRuntime::start().await;
    let db = runtime.db();
    let owner = uuid::Uuid::new_v4().to_string();
    let target = uuid::Uuid::new_v4().to_string();
    let stream = uuid::Uuid::new_v4().to_string();
    let epoch = uuid::Uuid::new_v4().to_string();
    let session = uuid::Uuid::new_v4().to_string();
    let checkpoint = uuid::Uuid::new_v4().to_string();
    let resource = uuid::Uuid::new_v4().to_string();
    let fragment = uuid::Uuid::new_v4().to_string();
    for statement in [
        format!("INSERT INTO trace_principal (id) VALUES ('{owner}')"),
        format!(
            "INSERT INTO trace_credential_binding (id, principal_id, namespace, credential_id) VALUES ('{}', '{owner}', 'static_push_token', 'mtr89')",
            uuid::Uuid::new_v4()
        ),
        format!(
            "INSERT INTO trace_target (id, target_kind, project_path, active) VALUES ('{target}', 'native', '/project/search-api', true)"
        ),
        format!(
            "INSERT INTO trace_stream (id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, tip_oid) VALUES ('{stream}', '{owner}', '{target}', 'search-api-source', '{epoch}', 'sha1', NULL)"
        ),
        format!(
            "INSERT INTO trace_session (id, stream_id, session_key) VALUES ('{session}', '{stream}', 'search-session')"
        ),
        format!(
            "INSERT INTO trace_checkpoint (id, stream_id, checkpoint_key, original_tree) VALUES ('{checkpoint}', '{stream}', 'search-session', '{}')",
            "a".repeat(40)
        ),
        format!(
            "INSERT INTO trace_resource (id, stream_id, checkpoint_id, ordinal, byte_start, byte_end) VALUES ('{resource}', '{stream}', '{checkpoint}', 0, 0, 20)"
        ),
        format!(
            "INSERT INTO trace_fragment (id, stream_id, content_digest, index_version, body, ascii_fold) VALUES ('{fragment}', '{stream}', '{}', 1, 'the needle is here', 'the needle is here')",
            uuid::Uuid::new_v4()
        ),
        format!(
            "INSERT INTO trace_fragment_membership (id, fragment_id, stream_id, checkpoint_id, resource_id, byte_start) VALUES ('{}', '{fragment}', '{stream}', '{checkpoint}', '{resource}', 0)",
            uuid::Uuid::new_v4()
        ),
    ] {
        db.execute_raw(Statement::from_string(
            sea_orm::DatabaseBackend::Postgres,
            statement,
        ))
        .await
        .expect("seed traces search fixture");
    }
    db.execute_unprepared(&format!(
        "INSERT INTO trace_snapshot_head(stream_id,generation,indexed_seq) VALUES ('{stream}',1,1);
         INSERT INTO trace_snapshot_session VALUES ('{stream}','actual-session','{session}');
         INSERT INTO trace_ref_update(id,stream_id,ref_sequence,idempotency_key,new_tip,state,attempt_count)
           VALUES ('{stream}','{stream}',1,'test','abc','indexed',1);
         INSERT INTO trace_snapshot(stream_id,generation,checkpoint_id,first_seq,session_id,agent_kind,redacted,status,resource_id,byte_len,content_digest)
           VALUES ('{stream}',1,'{checkpoint}',1,'{session}','sample',true,'complete','{resource}',20,repeat('a',64))"
    )).await.expect("publish current generation");
    db.execute_raw(Statement::from_string(
        sea_orm::DatabaseBackend::Postgres,
        "CREATE INDEX IF NOT EXISTS trace_fragment_ascii_fold_trgm_v1 ON public.trace_fragment USING gin (ascii_fold mega2_extensions.gin_trgm_ops)",
    ))
    .await
    .expect("build the canonical search index");

    // Installing the index does not synchronously update the background
    // catalog reader. The real HTTP server must advertise readiness first.
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    loop {
        let (status, body) = runtime.get("/api/v1/traces/capabilities").await;
        assert_eq!(status, 200);
        if serde_json::from_str::<serde_json::Value>(&body).unwrap()["search_ready"] == true {
            break;
        }
        assert!(std::time::Instant::now() < deadline, "search not ready");
        tokio::time::sleep(std::time::Duration::from_millis(250)).await;
    }

    let (status, body) = runtime
        .get(&format!("/api/v1/traces/streams/{stream}/search?q=needle"))
        .await;
    assert_eq!(status, 200, "search status: {body}");
    let json: serde_json::Value = serde_json::from_str(&body).expect("search JSON");
    assert_eq!(json["schema_version"], 1);
    let items = json["items"].as_array().expect("search items");
    assert_eq!(items.len(), 1, "one hit for the seeded fragment: {body}");
    let hit = &items[0];
    assert!(hit["content_digest"].is_string(), "{body}");
    assert_eq!(hit["checkpoint_id"], checkpoint, "{body}");
    assert_eq!(hit["resource_id"], resource, "{body}");
    assert_eq!(hit["session_id"], session, "{body}");
    assert_eq!(hit["occurrence_count"], 1, "{body}");
    assert_eq!(hit["byte_start"], 0);
    assert_eq!(hit["byte_end"], 18);
    // The hit carries one representative evidence, not a list of origins.
    assert!(hit["occurrences"].is_null(), "{body}");

    // The page reports the coverage of the query it read.
    assert!(json["coverage"]["coverage_complete"].is_boolean(), "{body}");
    assert!(json["coverage"]["scan_complete"].is_boolean(), "{body}");
    assert!(json["coverage"]["index_complete"].is_boolean(), "{body}");
    assert_eq!(json["snapshot"]["accepted_seq"], 1, "{body}");
    assert_eq!(json["snapshot"]["indexed_seq"], 1, "{body}");
    assert_eq!(json["snapshot"]["index_version"], 1, "{body}");

    // A member retained by the old generation must not appear in the new one.
    db.execute_unprepared(&format!(
        "UPDATE trace_snapshot_head SET generation=2 WHERE stream_id='{stream}'"
    ))
    .await
    .unwrap();
    let (status, body) = runtime
        .get(&format!("/api/v1/traces/streams/{stream}/search?q=needle"))
        .await;
    assert_eq!(status, 200);
    let after: serde_json::Value = serde_json::from_str(&body).unwrap();
    assert_eq!(after["items"], serde_json::json!([]));

    // An empty query is rejected, and the error is valid JSON.
    let (status, body) = runtime
        .get(&format!("/api/v1/traces/streams/{stream}/search?q="))
        .await;
    assert_eq!(status, 400, "empty query status: {body}");
    assert!(body.contains("invalid_parameter"), "{body}");
    let _: serde_json::Value = serde_json::from_str(&body).expect("error JSON");

    // The runtime OpenAPI document carries the new search schema.
    let (status, body) = runtime.get("/api/openapi.json").await;
    assert_eq!(status, 200, "openapi status: {body}");
    let document: serde_json::Value = serde_json::from_str(&body).expect("openapi JSON");
    let search_path = document["paths"]["/api/v1/traces/streams/{stream_id}/search"]["get"]
        .as_object()
        .expect("search GET operation");
    assert!(search_path.contains_key("responses"), "{search_path:?}");
    let components = document["components"]["schemas"]
        .as_object()
        .expect("openapi components schemas");
    assert!(
        components.contains_key("SearchPage"),
        "the runtime OpenAPI is missing the search schema"
    );
}

/// Offline selector for the traces interop HTTP driver (MTR-58).
///
/// These cases never reach a live service: they only start the audited shell
/// driver with a controlled environment and assert its argument parsing, the
/// missing-fixture failure path, and the cleanup guard.
mod interop_http {
    use std::{
        fs,
        path::{Path, PathBuf},
        process::{Command, Output},
    };

    fn repo_root() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).to_path_buf()
    }

    fn driver(case: Option<&str>, interop: bool) -> Output {
        let mut command = Command::new("bash");
        command
            .env_clear()
            .current_dir(repo_root())
            .arg("scripts/traces_interop_smoke.sh");
        for key in ["PATH", "HOME", "TMPDIR"] {
            if let Some(value) = std::env::var_os(key) {
                command.env(key, value);
            }
        }
        if interop {
            command.env("MEGA2_TRACES_INTEROP", "1");
        }
        if let Some(case) = case {
            command.args(["--case", case]);
        }
        command.output().expect("run the interop driver")
    }

    fn stdout(output: &Output) -> String {
        String::from_utf8_lossy(&output.stdout).into_owned()
    }

    #[test]
    fn interop_http_lists_cases() {
        let output = Command::new("bash")
            .current_dir(repo_root())
            .args(["scripts/traces_interop_smoke.sh", "--list-cases"])
            .output()
            .expect("list interop cases");
        assert!(output.status.success());
        let cases = stdout(&output);
        assert_eq!(
            cases.lines().collect::<Vec<_>>(),
            vec!["http", "ssh", "agent", "history", "ref-reject"]
        );
    }

    #[test]
    fn interop_http_requires_a_case_and_the_switch() {
        let missing = driver(None, true);
        assert_eq!(missing.status.code(), Some(2), "missing --case");
        let off = driver(Some("http"), false);
        assert_eq!(off.status.code(), Some(2), "switch off");
        assert!(String::from_utf8_lossy(&off.stderr).contains("MEGA2_TRACES_INTEROP=1"));
        let unknown = driver(Some("nope"), true);
        assert_eq!(unknown.status.code(), Some(2), "unknown case");
    }

    #[test]
    fn interop_http_missing_fixture_fails_the_run() {
        let output = driver(Some("http"), true);
        assert_eq!(output.status.code(), Some(1), "missing fixture must fail");
        assert!(
            stdout(&output).contains("FAIL: fixture"),
            "missing fixture output: {}",
            stdout(&output)
        );
    }

    #[test]
    fn interop_http_cleanup_guard_removes_owned_workdir() {
        let root = tempfile::tempdir().expect("interop workdir parent");
        let fixture = root.path().join("fixture");
        fs::create_dir_all(fixture.join("agent-repo")).expect("prepared repo dir");
        fs::write(fixture.join("token"), "synthetic").expect("token file");
        let libra_stub = fixture.join("libra-stub");
        fs::write(&libra_stub, "#!/bin/sh\nexit 1\n").expect("libra stub");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&libra_stub, fs::Permissions::from_mode(0o700)).expect("exec bit");
        }
        let mut command = Command::new("bash");
        command
            .env_clear()
            .current_dir(repo_root())
            .args(["scripts/traces_interop_smoke.sh", "--case", "http"])
            .env("MEGA2_TRACES_INTEROP", "1")
            .env("MEGA2_TRACES_INTEROP_HTTP_URL", "http://127.0.0.1:9")
            .env("MEGA2_TRACES_INTEROP_TARGET", "/project/interop")
            .env("MEGA2_TRACES_INTEROP_TOKEN_FILE", fixture.join("token"))
            .env("LIBRA_BIN", fixture.join("libra-stub"))
            .env(
                "MEGA2_TRACES_INTEROP_AGENT_REPO",
                fixture.join("agent-repo"),
            )
            .env(
                "MEGA2_TRACES_INTEROP_SCOPE",
                "3f1d2c4b-5a6e-4f70-8a9b-0c1d2e3f4a5b",
            )
            .env(
                "MEGA2_TRACES_INTEROP_FOREIGN_WANT",
                "0123456789abcdef0123456789abcdef01234567",
            );
        for key in ["PATH", "HOME", "TMPDIR"] {
            if let Some(value) = std::env::var_os(key) {
                command.env(key, value);
            }
        }
        let output = command.output().expect("run the interop driver");
        assert_eq!(output.status.code(), Some(1), "unreachable fixture fails");
        let text = stdout(&output);
        assert!(
            text.contains("traces interop http summary:"),
            "summary missing: {text}"
        );
        let workdir = text
            .lines()
            .find_map(|line| line.strip_prefix("traces interop workdir: "))
            .expect("driver prints its owned workdir");
        assert!(
            !Path::new(workdir).exists(),
            "the cleanup guard must remove the owned workdir {workdir}"
        );
    }
}

/// Offline selector for the traces interop SSH driver (MTR-59).
///
/// Never reaches a live service: it starts the audited shell driver with a
/// controlled environment and asserts argument parsing, the missing-fixture
/// failure and the cleanup guard.
mod interop_ssh {
    use std::{
        fs,
        path::{Path, PathBuf},
        process::{Command, Output},
    };

    fn repo_root() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).to_path_buf()
    }

    fn driver(case: Option<&str>, interop: bool) -> Output {
        let mut command = Command::new("bash");
        command
            .env_clear()
            .current_dir(repo_root())
            .arg("scripts/traces_interop_smoke.sh");
        for key in ["PATH", "HOME", "TMPDIR"] {
            if let Some(value) = std::env::var_os(key) {
                command.env(key, value);
            }
        }
        if interop {
            command.env("MEGA2_TRACES_INTEROP", "1");
        }
        if let Some(case) = case {
            command.args(["--case", case]);
        }
        command.output().expect("run the interop driver")
    }

    #[test]
    fn interop_ssh_requires_a_case_and_the_switch() {
        assert_eq!(driver(None, true).status.code(), Some(2), "missing --case");
        let off = driver(Some("ssh"), false);
        assert_eq!(off.status.code(), Some(2), "switch off");
        assert!(String::from_utf8_lossy(&off.stderr).contains("MEGA2_TRACES_INTEROP=1"));
        assert_eq!(
            driver(Some("nope"), true).status.code(),
            Some(2),
            "unknown case"
        );
    }

    #[test]
    fn interop_ssh_missing_fixture_fails_the_run() {
        let output = driver(Some("ssh"), true);
        assert_eq!(output.status.code(), Some(1), "missing fixture must fail");
        let text = String::from_utf8_lossy(&output.stdout);
        assert!(
            text.contains("FAIL: fixture"),
            "missing fixture output: {text}"
        );
    }

    #[test]
    fn interop_ssh_cleanup_guard_removes_owned_workdir() {
        let root = tempfile::tempdir().expect("interop workdir parent");
        let fixture = root.path().join("fixture");
        fs::create_dir_all(fixture.join("agent-repo")).expect("prepared repo dir");
        let wrapper = fixture.join("sshwrap");
        fs::write(&wrapper, "#!/bin/sh\nexit 1\n").expect("wrapper");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&wrapper, fs::Permissions::from_mode(0o700)).expect("exec bit");
        }
        let output = Command::new("bash")
            .env_clear()
            .current_dir(repo_root())
            .args(["scripts/traces_interop_smoke.sh", "--case", "ssh"])
            .env("MEGA2_TRACES_INTEROP", "1")
            .env(
                "MEGA2_TRACES_INTEROP_SSH_URL",
                "ssh://git@127.0.0.1:9/project/interop.git",
            )
            .env("MEGA2_TRACES_INTEROP_TARGET", "/project/interop")
            .env(
                "MEGA2_TRACES_INTEROP_AGENT_REPO",
                fixture.join("agent-repo"),
            )
            .env(
                "MEGA2_TRACES_INTEROP_SCOPE",
                "3f1d2c4b-5a6e-4f70-8a9b-0c1d2e3f4a5b",
            )
            .env(
                "MEGA2_TRACES_INTEROP_FOREIGN_WANT",
                "0123456789abcdef0123456789abcdef01234567",
            )
            .env("LIBRA_SSH_COMMAND", &wrapper)
            .env("LIBRA_BIN", &wrapper)
            .output()
            .expect("run the ssh interop driver");
        assert_eq!(output.status.code(), Some(1), "unreachable fixture fails");
        let text = String::from_utf8_lossy(&output.stdout);
        assert!(
            text.contains("traces interop ssh summary:"),
            "summary missing: {text}"
        );
        let workdir = text
            .lines()
            .find_map(|line| line.strip_prefix("traces interop workdir: "))
            .expect("driver prints its owned workdir");
        assert!(
            !Path::new(workdir).exists(),
            "the cleanup guard must remove the owned workdir {workdir}"
        );
    }
}

/// Offline selector for the traces interop agent driver (MTR-60).
///
/// Starts the audited shell driver with a controlled environment and asserts
/// argument parsing, the missing-fixture failure and the cleanup guard; it
/// never reaches a live service or the Libra checkout.
mod interop_agent {
    use std::{
        fs,
        path::{Path, PathBuf},
        process::{Command, Output},
    };

    fn repo_root() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).to_path_buf()
    }

    fn driver(case: Option<&str>, interop: bool) -> Output {
        let mut command = Command::new("bash");
        command
            .env_clear()
            .current_dir(repo_root())
            .arg("scripts/traces_interop_smoke.sh");
        for key in ["PATH", "HOME", "TMPDIR"] {
            if let Some(value) = std::env::var_os(key) {
                command.env(key, value);
            }
        }
        if interop {
            command.env("MEGA2_TRACES_INTEROP", "1");
        }
        if let Some(case) = case {
            command.args(["--case", case]);
        }
        command.output().expect("run the interop driver")
    }

    #[test]
    fn interop_agent_requires_a_case_and_the_switch() {
        assert_eq!(driver(None, true).status.code(), Some(2), "missing --case");
        let off = driver(Some("agent"), false);
        assert_eq!(off.status.code(), Some(2), "switch off");
        assert!(String::from_utf8_lossy(&off.stderr).contains("MEGA2_TRACES_INTEROP=1"));
        assert_eq!(
            driver(Some("nope"), true).status.code(),
            Some(2),
            "unknown case"
        );
    }

    #[test]
    fn interop_agent_missing_fixture_fails_the_run() {
        let output = driver(Some("agent"), true);
        assert_eq!(output.status.code(), Some(1), "missing fixture must fail");
        let text = String::from_utf8_lossy(&output.stdout);
        assert!(
            text.contains("FAIL: fixture"),
            "missing fixture output: {text}"
        );
    }

    #[test]
    fn interop_agent_cleanup_guard_removes_owned_workdir() {
        let root = tempfile::tempdir().expect("interop workdir parent");
        let fixture = root.path().join("fixture");
        fs::create_dir_all(fixture.join("libra-repo")).expect("fixture dir");
        fs::write(fixture.join("token"), "synthetic").expect("token file");
        let libra_stub = fixture.join("libra-stub");
        fs::write(&libra_stub, "#!/bin/sh\nexit 1\n").expect("libra stub");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&libra_stub, fs::Permissions::from_mode(0o700)).expect("exec bit");
        }
        let output = Command::new("bash")
            .env_clear()
            .current_dir(repo_root())
            .args(["scripts/traces_interop_smoke.sh", "--case", "agent"])
            .env("MEGA2_TRACES_INTEROP", "1")
            .env("MEGA2_TRACES_INTEROP_HTTP_URL", "http://127.0.0.1:9")
            .env("MEGA2_TRACES_INTEROP_TARGET", "/project/interop")
            .env("MEGA2_TRACES_INTEROP_TOKEN_FILE", fixture.join("token"))
            .env(
                "MEGA2_TRACES_INTEROP_SEARCH_STREAM",
                "597b9eb7-61f4-432a-a814-21b58d1a2157",
            )
            .env("MEGA2_TRACES_INTEROP_QUERY", "connection timeout")
            .env("LIBRA_REPO", fixture.join("libra-repo"))
            .env("LIBRA_BIN", &libra_stub)
            .output()
            .expect("run the agent interop driver");
        assert_eq!(output.status.code(), Some(1), "unreachable fixture fails");
        let text = String::from_utf8_lossy(&output.stdout);
        assert!(
            text.contains("traces interop agent summary:"),
            "summary missing: {text}"
        );
        let workdir = text
            .lines()
            .find_map(|line| line.strip_prefix("traces interop workdir: "))
            .expect("driver prints its owned workdir");
        assert!(
            !Path::new(workdir).exists(),
            "the cleanup guard must remove the owned workdir {workdir}"
        );
    }
}

/// Offline selector for the traces interop history driver (MTR-68).
///
/// Starts the audited shell driver with a controlled environment and asserts
/// argument parsing, the missing-fixture failure and the cleanup guard; the
/// four live selectors run only through `--case history`.
mod interop_history {
    use std::{
        fs,
        path::{Path, PathBuf},
        process::{Command, Output},
    };

    fn repo_root() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).to_path_buf()
    }

    fn driver(case: Option<&str>, interop: bool) -> Output {
        let mut command = Command::new("bash");
        command
            .env_clear()
            .current_dir(repo_root())
            .arg("scripts/traces_interop_smoke.sh");
        for key in ["PATH", "HOME", "TMPDIR"] {
            if let Some(value) = std::env::var_os(key) {
                command.env(key, value);
            }
        }
        if interop {
            command.env("MEGA2_TRACES_INTEROP", "1");
        }
        if let Some(case) = case {
            command.args(["--case", case]);
        }
        command.output().expect("run the interop driver")
    }

    #[test]
    fn interop_history_requires_a_case_and_the_switch() {
        assert_eq!(driver(None, true).status.code(), Some(2), "missing --case");
        let off = driver(Some("history"), false);
        assert_eq!(off.status.code(), Some(2), "switch off");
        assert!(String::from_utf8_lossy(&off.stderr).contains("MEGA2_TRACES_INTEROP=1"));
        assert_eq!(
            driver(Some("nope"), true).status.code(),
            Some(2),
            "unknown case"
        );
    }

    #[test]
    fn interop_history_missing_fixture_fails_the_run() {
        let output = driver(Some("history"), true);
        assert_eq!(output.status.code(), Some(1), "missing fixture must fail");
        let text = String::from_utf8_lossy(&output.stdout);
        assert!(
            text.contains("FAIL: fixture"),
            "missing fixture output: {text}"
        );
    }

    #[test]
    fn interop_history_cleanup_guard_removes_owned_workdir() {
        let root = tempfile::tempdir().expect("interop workdir parent");
        let libra_repo = root.path().join("libra-repo");
        fs::create_dir_all(&libra_repo).expect("libra repo dir");
        fs::write(libra_repo.join(".env.test"), "export RUST_MIN_STACK=1\n").expect("env.test");
        fs::write(
            libra_repo.join(".env.live-test"),
            "export LIBRA_TRACES_LIVE_ENABLED=0\n",
        )
        .expect("env.live-test");
        let output = Command::new("bash")
            .env_clear()
            .current_dir(repo_root())
            .args(["scripts/traces_interop_smoke.sh", "--case", "history"])
            .env("MEGA2_TRACES_INTEROP", "1")
            .env("LIBRA_REPO", &libra_repo)
            .output()
            .expect("run the history interop driver");
        assert_eq!(
            output.status.code(),
            Some(1),
            "a failing selector fails the run"
        );
        let text = String::from_utf8_lossy(&output.stdout);
        assert!(
            text.contains("traces interop history summary:"),
            "summary missing: {text}"
        );
        let workdir = text
            .lines()
            .find_map(|line| line.strip_prefix("traces interop workdir: "))
            .expect("driver prints its owned workdir");
        assert!(
            !Path::new(workdir).exists(),
            "the cleanup guard must remove the owned workdir {workdir}"
        );
    }
}

/// MTR-23 schema-only gate: the purge journal, its inventory items and the
/// writer fence are created with a barrier trigger on every legacy Capture
/// table. The case only observes catalog state and the fence behavior.
#[tokio::test]
async fn purge_schema_journal_items_and_fence_contract() {
    let (guard, db) = traces_db::TracesDb::migrated().await;
    let tables = [
        ("trace_legacy_purge", Some("trace_legacy_purge_id_uuid")),
        (
            "trace_legacy_purge_item",
            Some("trace_legacy_purge_item_natural_key"),
        ),
        (
            "trace_legacy_writer_fence",
            Some("trace_legacy_writer_fence_released"),
        ),
    ];
    for (table, constraint) in tables {
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT to_regclass($1) IS NOT NULL AS present",
                [format!("public.{table}").into()],
            ))
            .await
            .expect("table lookup")
            .expect("table row");
        assert!(
            row.try_get::<bool>("", "present").unwrap(),
            "{table} missing"
        );
        if let Some(constraint) = constraint {
            let row = db
                .query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT count(*) AS n FROM pg_constraint WHERE conname = $1",
                    [constraint.into()],
                ))
                .await
                .expect("constraint lookup")
                .expect("constraint row");
            assert_eq!(row.try_get::<i64>("", "n").unwrap(), 1, "{constraint}");
        }
    }
    for table in [
        "agent_capture_session",
        "agent_capture_event",
        "agent_capture_source_stream",
        "agent_capture_checkpoint",
        "agent_capture_file_op",
        "agent_capture_blob",
        "agent_capture_blob_ref",
        "agent_capture_ingest_receipt",
        "agent_capture_stream_blob",
        "agent_capture_access_audit",
        "agent_capture_tombstone",
        "agent_capture_deletion_ledger",
    ] {
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT count(*) AS n FROM pg_trigger WHERE tgname = $1 AND NOT tgisinternal",
                [format!("{table}_legacy_write_fence").into()],
            ))
            .await
            .expect("trigger lookup")
            .expect("trigger row");
        assert_eq!(row.try_get::<i64>("", "n").unwrap(), 1, "{table} barrier");
    }
    let closed = db.close().await;
    drop(closed);
    drop(guard);
}
/// MTR-33 black-box fence gate: the real `traces purge-legacy-capture
/// --action fence` CLI persists the persistent fence, repeats idempotently and
/// refuses an unauthorized manifest without writing a fence row.
#[tokio::test]
async fn purge_fence_cli_activates_and_rejects() {
    use sea_orm::ConnectionTrait;
    let (guard, db) = traces_db::TracesDb::migrated().await;
    db.execute_unprepared(
        "INSERT INTO agent_capture_session
         (deployment_id, tenant_id, repo_id, producer_id, client_session_id, session_kind, completeness)
         VALUES ('deploy-m33', 'tenant-m33', 'repo', 'producer', 'fence-session', 'external_capture', 'complete')",
    )
    .await
    .expect("legacy session");
    let journal = "33333333-3333-4333-8333-333333333333";
    db.execute_unprepared(&format!(
        "INSERT INTO trace_legacy_purge
         (id, backend_fingerprint, storage_location, deployment_id, manifest_digest, state)
         VALUES ('{journal}', 'local:/srv/mega2/objects', 'local:/srv/mega2/objects', 'deploy-m33', 'sha256:manifest', 'frozen')"
    ))
    .await
    .expect("journal");

    let temp = tempfile::tempdir().expect("fixture dir");
    let database_url = std::env::var("MEGA_DATABASE__DB_URL")
        .unwrap_or_else(|_| "postgres://mega2:mega2_test_password@127.0.0.1:15432/mega2".into());
    let name: String = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT current_database() AS name",
        ))
        .await
        .expect("database name")
        .expect("database row")
        .try_get("", "name")
        .expect("name");
    let mut url = url::Url::parse(&database_url).expect("database url");
    url.set_path(&name);
    let config = temp.path().join("config.toml");
    let sample = std::fs::read_to_string(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
    )
    .expect("sample config");
    let sample = sample.replace(
        "db_url = \"postgres://localhost:5432/mono\"",
        &format!("db_url = \"{}\"", url.as_str()),
    );
    let sample = sample.replace(
        "base_dir = \"/tmp/.mono\"",
        &format!("base_dir = \"{}\"", temp.path().display()),
    );
    std::fs::write(&config, sample).expect("config");
    // The CLI refuses a config that was not explicitly named.
    let invalid_manifest = temp.path().join("invalid.json");
    std::fs::write(
        &invalid_manifest,
        r#"{"bucket_scope": "mega2-legacy/", "owners": [], "orphan_prefixes": []}"#,
    )
    .expect("invalid manifest");
    let run = |manifest: &std::path::Path| {
        std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
            .arg("--config")
            .arg(&config)
            .args([
                "traces",
                "purge-legacy-capture",
                "--action",
                "fence",
                "--journal",
                journal,
                "--maintenance-manifest",
            ])
            .arg(manifest)
            .env("MEGA_DATABASE__DB_URL", url.as_str())
            .env("MEGA_BASE_DIR", temp.path().join("base"))
            .env("MEGA_CACHE_DIR", temp.path().join("cache"))
            .output()
            .expect("run purge CLI")
    };
    let refused = run(&invalid_manifest);
    assert!(
        !refused.status.success(),
        "an unauthorized manifest must fail"
    );
    assert!(
        String::from_utf8_lossy(&refused.stderr).contains("whole-database preflight failed"),
        "{}",
        String::from_utf8_lossy(&refused.stderr)
    );
    let rows: i64 = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT count(*) AS n FROM trace_legacy_writer_fence",
        ))
        .await
        .expect("fence count")
        .expect("fence row")
        .try_get("", "n")
        .unwrap();
    assert_eq!(rows, 0, "no fence row for an invalid activation");

    let manifest = temp.path().join("manifest.json");
    std::fs::write(
        &manifest,
        r#"{
            "bucket_scope": "mega2-legacy/",
            "owners": [{"owner": "owner-a", "deployment_id": "deploy-m33", "tenant_id": "tenant-m33", "receipt_id": "receipt-a", "complete": true}],
            "orphan_prefixes": []
        }"#,
    )
    .expect("manifest");
    let activated = run(&manifest);
    assert!(
        activated.status.success(),
        "activation failed: {}",
        String::from_utf8_lossy(&activated.stderr)
    );
    let stdout = String::from_utf8_lossy(&activated.stdout);
    assert!(stdout.contains("activated"), "{stdout}");
    let again = run(&manifest);
    assert!(again.status.success(), "idempotent activation");
    assert!(
        String::from_utf8_lossy(&again.stdout).contains("already-active"),
        "{}",
        String::from_utf8_lossy(&again.stdout)
    );
    let persisted: i64 = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT count(*) AS n FROM trace_legacy_writer_fence WHERE active",
        ))
        .await
        .expect("active fence count")
        .expect("active fence row")
        .try_get("", "n")
        .unwrap();
    assert_eq!(persisted, 1, "one persistent active fence");

    // The barrier is the trigger, proved with a role that holds an explicit
    // DML grant. The guard restores the pre-test grants afterwards.
    let role = format!("mega2_m33_probe_{}", std::process::id());
    db.execute_unprepared(&format!("DROP ROLE IF EXISTS {role}"))
        .await
        .ok();
    db.execute_unprepared(&format!("CREATE ROLE {role} NOLOGIN"))
        .await
        .expect("probe role");
    db.execute_unprepared(&format!(
        "GRANT INSERT, UPDATE, DELETE, SELECT ON agent_capture_session TO {role}"
    ))
    .await
    .expect("probe grants");
    use sea_orm::TransactionTrait;
    for statement in [
        "INSERT INTO agent_capture_session
         (deployment_id, tenant_id, repo_id, producer_id, client_session_id, session_kind)
         VALUES ('d', 't', 'r', 'p', 'fenced-insert', 'external_capture')".to_owned(),
        "UPDATE agent_capture_session SET completeness = 'empty' WHERE client_session_id = 'fence-session'".to_owned(),
        "DELETE FROM agent_capture_session WHERE client_session_id = 'fence-session'".to_owned(),
    ] {
        // Each probe uses its own transaction: the barrier aborts the current
        // transaction, which must not hide the next probe's result.
        let txn = db.begin().await.expect("probe txn");
        txn.execute_unprepared(&format!("SET LOCAL ROLE {role}"))
            .await
            .expect("set role");
        let error = txn
            .execute_unprepared(&statement)
            .await
            .expect_err("the barrier must reject the write");
        assert!(
            error.to_string().contains("fenced"),
            "unexpected barrier error: {error}"
        );
        txn.rollback().await.ok();
    }
    db.execute_unprepared(&format!("REVOKE ALL ON agent_capture_session FROM {role}"))
        .await
        .expect("restore grants");
    db.execute_unprepared(&format!("DROP ROLE IF EXISTS {role}"))
        .await
        .expect("drop probe role");
    let closed = db.close().await;
    drop(closed);
    drop(guard);
}

#[test]
fn legacy_prepare_cli_requires_action_and_input() {
    for args in [
        vec!["traces", "prepare-legacy-capture"],
        vec!["traces", "prepare-legacy-capture", "--action", "freeze"],
        vec![
            "traces",
            "prepare-legacy-capture",
            "--action",
            "drop",
            "--input",
            "/nonexistent",
        ],
    ] {
        let output = std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
            .args(args)
            .output()
            .expect("preparation argument check");
        assert!(!output.status.success(), "invalid preparation must fail");
        assert!(
            String::from_utf8_lossy(&output.stderr).contains("error:"),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
}

#[tokio::test]
async fn legacy_prepare_cli_freezes_and_preflights_without_migrating() {
    let (guard, db) = traces_db::TracesDb::migrated().await;
    let fixture = CredentialCliFixture::new(&db).await;
    db.execute_unprepared(
        "INSERT INTO agent_capture_session
         (deployment_id, tenant_id, repo_id, producer_id, client_session_id, session_kind, completeness)
         VALUES ('prepare-deploy', 'prepare-tenant', 'repo', 'producer', 'session', 'external_capture', 'complete')",
    ).await.expect("legacy session");
    let input = fixture.root.path().join("maintenance.json");
    let objects = fixture.root.path().join("objects");
    let manifest = serde_json::json!({
        "deployment_id": "prepare-deploy", "backend_kind": "local",
        "storage_location": objects,
        "historical_locations": [format!("local:{}", objects.display())],
        "scopes": [{"deployment_id": "prepare-deploy", "tenant_id": "prepare-tenant"}],
        "operator": {"identity": "fixture-owner", "statement_digest": "sha256:synthetic"},
        "bucket_scope": "agent/prepare-deploy/",
        "owners": [{"owner": "fixture-owner", "deployment_id": "prepare-deploy", "tenant_id": "prepare-tenant", "receipt_id": "synthetic-owner-receipt", "complete": true}]
    });
    std::fs::write(&input, serde_json::to_vec(&manifest).unwrap()).unwrap();
    let run = |action: &str, named: bool| {
        let mut command = fixture.command(
            &[
                "traces",
                "prepare-legacy-capture",
                "--action",
                action,
                "--input",
                input.to_str().unwrap(),
            ],
            named,
        );
        command
            .env("MEGA_OBJECT_STORAGE__STORAGE_TYPE", "local")
            .env("MEGA_OBJECT_STORAGE__LOCAL__ROOT_DIR", &objects);
        CredentialProcess::spawn(command, fixture.root.path()).finish()
    };
    let implicit = run("freeze", false);
    assert!(!implicit.status.success(), "unnamed config must fail");
    let count = |sql: &str| Statement::from_string(DatabaseBackend::Postgres, sql);
    let row = db
        .query_one_raw(count("SELECT count(*) AS n FROM trace_legacy_purge"))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(row.try_get::<i64>("", "n").unwrap(), 0);
    let frozen = run("freeze", true);
    assert!(
        frozen.status.success(),
        "{}",
        String::from_utf8_lossy(&frozen.stderr)
    );
    let row = db
        .query_one_raw(count("SELECT id, manifest_digest FROM trace_legacy_purge"))
        .await
        .unwrap()
        .unwrap();
    let journal: String = row.try_get("", "id").unwrap();
    Uuid::parse_str(&journal).expect("actual journal UUID");
    let digest: String = row.try_get("", "manifest_digest").unwrap();
    let stdout = String::from_utf8_lossy(&frozen.stdout);
    assert!(
        stdout.contains(&format!("freeze journal={journal} digest={digest}")),
        "{stdout}"
    );
    let preflight = run("preflight", true);
    assert!(
        preflight.status.success(),
        "{}",
        String::from_utf8_lossy(&preflight.stderr)
    );
    assert!(String::from_utf8_lossy(&preflight.stdout).contains("scopes=1 owners=1"));
    let mut unauthorized = manifest.clone();
    unauthorized["owners"] = serde_json::json!([]);
    std::fs::write(&input, serde_json::to_vec(&unauthorized).unwrap()).unwrap();
    let refused = run("preflight", true);
    assert!(!refused.status.success(), "unclaimed scope must fail");
    std::fs::remove_file(&input).unwrap();
    let missing = run("freeze", true);
    assert!(!missing.status.success(), "missing file must fail");
    std::fs::write(&input, serde_json::to_vec(&manifest).unwrap()).unwrap();
    db.execute_unprepared(
        "DELETE FROM seaql_migrations WHERE version = (SELECT max(version) FROM seaql_migrations)",
    )
    .await
    .unwrap();
    let before = db
        .query_one_raw(count("SELECT count(*) AS n FROM seaql_migrations"))
        .await
        .unwrap()
        .unwrap()
        .try_get::<i64>("", "n")
        .unwrap();
    let outdated = run("freeze", true);
    assert!(!outdated.status.success(), "old schema must fail");
    assert!(String::from_utf8_lossy(&outdated.stderr).contains("never migrates"));
    let after = db
        .query_one_raw(count("SELECT count(*) AS n FROM seaql_migrations"))
        .await
        .unwrap()
        .unwrap()
        .try_get::<i64>("", "n")
        .unwrap();
    assert_eq!(before, after, "preparation must not apply migrations");
    let row = db
        .query_one_raw(count("SELECT count(*) AS n FROM trace_legacy_purge"))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(
        row.try_get::<i64>("", "n").unwrap(),
        1,
        "failed paths must not create journals"
    );
    db.close().await.unwrap();
    drop(guard);
}

#[tokio::test]
async fn legacy_prepare_cli_transfers_roles_and_revokes_dml() {
    let (guard, db) = traces_db::TracesDb::migrated().await;
    let fixture = CredentialCliFixture::new(&db).await;
    let suffix = Uuid::new_v4().simple().to_string();
    let app = format!("prepare_app_{suffix}");
    let maintenance = format!("prepare_maint_{suffix}");
    for role in [&app, &maintenance] {
        db.execute_unprepared(&format!("CREATE ROLE {role} NOLOGIN"))
            .await
            .unwrap();
    }
    let input = fixture.root.path().join("roles.json");
    std::fs::write(
        &input,
        serde_json::to_vec(&serde_json::json!({
            "app_role": app, "maintenance_role": maintenance,
        }))
        .unwrap(),
    )
    .unwrap();
    let run = |action: &str| {
        fixture.run(
            &[
                "traces",
                "prepare-legacy-capture",
                "--action",
                action,
                "--input",
                input.to_str().unwrap(),
            ],
            true,
        )
    };
    let prepared = run("prepare-roles");
    assert!(
        prepared.status.success(),
        "{}",
        String::from_utf8_lossy(&prepared.stderr)
    );
    assert!(String::from_utf8_lossy(&prepared.stdout).contains(
        "tables=12 barrier=true app_plain=true cannot_alter=true cannot_disable_trigger=true"
    ));
    let tables = db.query_all_raw(Statement::from_string(DatabaseBackend::Postgres,
        "SELECT tablename, tableowner FROM pg_tables WHERE schemaname = 'public' AND tablename LIKE 'agent_capture_%' ORDER BY tablename"))
        .await.unwrap();
    assert_eq!(tables.len(), 12);
    for row in &tables {
        assert_eq!(
            row.try_get::<String>("", "tableowner").unwrap(),
            maintenance
        );
    }
    db.execute_unprepared(&format!(
        "GRANT INSERT, UPDATE, DELETE ON agent_capture_session TO {app}, PUBLIC"
    ))
    .await
    .unwrap();
    let revoked = run("revoke-dml");
    assert!(
        revoked.status.success(),
        "{}",
        String::from_utf8_lossy(&revoked.stderr)
    );
    assert!(String::from_utf8_lossy(&revoked.stdout).contains("tables=12 insert=true update=true delete=true public_insert=true public_update=true public_delete=true"));
    for row in &tables {
        let table: String = row.try_get("", "tablename").unwrap();
        for privilege in ["INSERT", "UPDATE", "DELETE"] {
            let row = db
                .query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT has_table_privilege($1, $2, $3) AS allowed",
                    [app.clone().into(), table.clone().into(), privilege.into()],
                ))
                .await
                .unwrap()
                .unwrap();
            assert!(
                !row.try_get::<bool>("", "allowed").unwrap(),
                "{table} {privilege}"
            );
        }
        db.execute_unprepared(&format!("ALTER TABLE {table} OWNER TO CURRENT_USER"))
            .await
            .unwrap();
    }
    db.execute_unprepared("ALTER FUNCTION trace_legacy_write_fence() OWNER TO CURRENT_USER")
        .await
        .unwrap();
    for role in [&app, &maintenance] {
        db.execute_unprepared(&format!("DROP ROLE {role}"))
            .await
            .unwrap();
    }
    db.close().await.unwrap();
    drop(guard);
}

/// Offline selector for the deployment perimeter probe (MTR-46).
///
/// Argument parsing, the missing-fixture failure and the cleanup guard only;
/// the real probes need the named deployment maintainer and never run here.
mod purge_perimeter {
    use std::{
        path::{Path, PathBuf},
        process::Command,
    };

    fn script() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).join("scripts/traces_legacy_fence_probe.sh")
    }

    fn run(args: &[&str], envs: &[(&str, &str)]) -> std::process::Output {
        let mut command = Command::new("bash");
        command.env_clear().arg(script()).args(args);
        for key in ["PATH", "HOME", "TMPDIR"] {
            if let Some(value) = std::env::var_os(key) {
                command.env(key, value);
            }
        }
        for (key, value) in envs {
            command.env(key, value);
        }
        command.output().expect("run the perimeter probe")
    }

    #[test]
    fn purge_perimeter_requires_arguments() {
        let missing = run(&[], &[]);
        assert_eq!(missing.status.code(), Some(2), "missing arguments");
        let bad_journal = run(
            &[
                "--maintenance-manifest",
                "/dev/null",
                "--old-image",
                "sha256:old",
                "--journal",
                "not-a-uuid",
            ],
            &[],
        );
        assert_eq!(bad_journal.status.code(), Some(2), "invalid journal");
    }

    #[test]
    fn purge_perimeter_missing_fixture_fails() {
        let manifest = tempfile::NamedTempFile::new().expect("manifest");
        let output = run(
            &[
                "--maintenance-manifest",
                manifest.path().to_str().expect("path"),
                "--old-image",
                "sha256:old",
                "--journal",
                "66666666-6666-4666-8666-666666666666",
            ],
            &[],
        );
        assert_eq!(output.status.code(), Some(1), "missing fixture must fail");
        let text = String::from_utf8_lossy(&output.stdout);
        assert!(
            text.contains("FAIL: fixture"),
            "missing fixture output: {text}"
        );
    }

    #[test]
    fn purge_perimeter_unreachable_fixture_counts_each_probe() {
        let manifest = tempfile::NamedTempFile::new().expect("manifest");
        let token = tempfile::NamedTempFile::new().expect("token");
        std::fs::write(token.path(), "synthetic").expect("token");
        let output = run(
            &[
                "--maintenance-manifest",
                manifest.path().to_str().expect("path"),
                "--old-image",
                "sha256:old",
                "--journal",
                "66666666-6666-4666-8666-666666666666",
            ],
            &[
                // A closed port: both probes run and are refused, which is the
                // expected outcome only for a reachable deployment. Here they
                // must be counted, never skipped.
                (
                    "MEGA2_TRACES_PROBE_DB_URL",
                    "postgres://probe:probe@127.0.0.1:9/probe",
                ),
                (
                    "MEGA2_TRACES_PROBE_OBJECT_PUT_URL",
                    "http://127.0.0.1:9/legacy",
                ),
                (
                    "MEGA2_TRACES_PROBE_OBJECT_TOKEN_FILE",
                    token.path().to_str().expect("path"),
                ),
            ],
        );
        let text = String::from_utf8_lossy(&output.stdout);
        assert!(
            text.contains("traces legacy fence probe: executed=2"),
            "each probe must be counted: {text}"
        );
    }
}

/// MTR-24 inventory gate: the real CLI enumerates only the frozen prefixes of a
/// Local backend, writes one journal item per object, refuses a backend whose
/// native version capability is unknown, and requires the journal's active
/// fence.
#[tokio::test]
async fn purge_inventory_cli_freezes_the_local_prefixes() {
    use sea_orm::ConnectionTrait;
    let (guard, db) = traces_db::TracesDb::migrated().await;
    let temp = tempfile::tempdir().expect("fixture dir");
    let root = temp.path().join("objects");
    for path in [
        "agent/raw/aa",
        "agent/redacted/bb",
        "agent/staging/cc",
        "agent/trusted/old",
        "other/outside",
    ] {
        let full = root.join(path);
        std::fs::create_dir_all(full.parent().expect("parent")).expect("dirs");
        std::fs::write(full, b"sentinel").expect("object");
    }
    let journal = "77777777-7777-4777-8777-777777777777";
    db.execute_unprepared(&format!(
        "INSERT INTO trace_legacy_purge
         (id, backend_fingerprint, storage_location, deployment_id, manifest_digest, state)
         VALUES ('{journal}', 'local:{}', '{}', 'deploy-inv', 'sha256:manifest', 'frozen')",
        root.display(),
        root.display()
    ))
    .await
    .expect("journal");
    db.execute_unprepared(&format!(
        "INSERT INTO trace_legacy_writer_fence (id, purge_id, deployment_id, active)
         VALUES ('88888888-8888-4888-8888-888888888888', '{journal}', 'deploy-inv', TRUE)"
    ))
    .await
    .expect("fence");

    let database_url = std::env::var("MEGA_DATABASE__DB_URL")
        .unwrap_or_else(|_| "postgres://mega2:mega2_test_password@127.0.0.1:15432/mega2".into());
    let name: String = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT current_database() AS name",
        ))
        .await
        .expect("database name")
        .expect("database row")
        .try_get("", "name")
        .expect("name");
    let mut url = url::Url::parse(&database_url).expect("database url");
    url.set_path(&name);
    let config = temp.path().join("config.toml");
    let sample = std::fs::read_to_string(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
    )
    .expect("sample config");
    let sample = sample
        .replace(
            "db_url = \"postgres://localhost:5432/mono\"",
            &format!("db_url = \"{}\"", url.as_str()),
        )
        .replace(
            "base_dir = \"/tmp/.mono\"",
            &format!("base_dir = \"{}\"", temp.path().display()),
        )
        .replace(
            "root_dir = \"${base_dir}/objects\"",
            &format!("root_dir = \"{}\"", root.display()),
        );
    std::fs::write(&config, sample).expect("config");
    let manifest = temp.path().join("manifest.json");
    std::fs::write(
        &manifest,
        format!(
            r#"{{
                "bucket_scope": "mega2-legacy/",
                "deployment_id": "deploy-inv",
                "backend_kind": "local",
                "storage_location": "{}",
                "historical_locations": ["local:{}"],
                "scopes": [],
                "operator": {{"identity": "operator@example.invalid", "statement_digest": "sha256:statement"}},
                "trusted_prefixes": ["agent/trusted/"]
            }}"#,
            root.display(),
            root.display()
        ),
    )
    .expect("manifest");
    let run = |journal: &str, manifest: &std::path::Path| {
        std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
            .arg("--config")
            .arg(&config)
            .args([
                "traces",
                "purge-legacy-capture",
                "--action",
                "inventory",
                "--journal",
                journal,
                "--maintenance-manifest",
            ])
            .arg(manifest)
            .env("MEGA_DATABASE__DB_URL", url.as_str())
            .env("MEGA_OBJECT_STORAGE__STORAGE_TYPE", "local")
            .env("MEGA_OBJECT_STORAGE__LOCAL__ROOT_DIR", &root)
            .env("MEGA_BASE_DIR", temp.path().join("base"))
            .env("MEGA_CACHE_DIR", temp.path().join("cache"))
            .output()
            .expect("run inventory CLI")
    };

    let refused = run("99999999-9999-4999-8999-999999999999", &manifest);
    assert!(!refused.status.success(), "a missing journal must fail");

    // AC-1: the maintenance connection never applies a migration.
    let applied_before: i64 = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT count(*) AS n FROM seaql_migrations",
        ))
        .await
        .expect("migration count")
        .expect("migration row")
        .try_get("", "n")
        .expect("count");
    let first = run(journal, &manifest);
    assert!(
        first.status.success(),
        "inventory failed: {}",
        String::from_utf8_lossy(&first.stderr)
    );
    let applied_after: i64 = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT count(*) AS n FROM seaql_migrations",
        ))
        .await
        .expect("migration count")
        .expect("migration row")
        .try_get("", "n")
        .expect("count");
    assert_eq!(applied_before, applied_after, "inventory must not migrate");
    let stdout = String::from_utf8_lossy(&first.stdout);
    assert!(stdout.contains("items=4"), "{stdout}");
    assert!(stdout.contains("agent/raw/"), "{stdout}");
    let rows = db
        .query_all_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!(
                "SELECT object_key FROM trace_legacy_purge_item WHERE purge_id = '{journal}' ORDER BY object_key"
            ),
        ))
        .await
        .expect("items");
    let keys: Vec<String> = rows
        .iter()
        .map(|row| row.try_get::<String>("", "object_key").expect("key"))
        .collect();
    assert_eq!(
        keys,
        vec![
            "agent/raw/aa".to_owned(),
            "agent/redacted/bb".to_owned(),
            "agent/staging/cc".to_owned(),
            "agent/trusted/old".to_owned(),
        ],
        "outside prefixes must not be inventoried"
    );
    // Re-running the inventory is idempotent.
    let again = run(journal, &manifest);
    assert!(again.status.success());
    assert!(String::from_utf8_lossy(&again.stdout).contains("items=0"));

    // A cloud backend needs the native version inventory and must block.
    db.execute_unprepared(&format!(
        "UPDATE trace_legacy_purge SET backend_fingerprint = 's3:bucket' WHERE id = '{journal}'"
    ))
    .await
    .expect("backend");
    let blocked = run(journal, &manifest);
    assert!(!blocked.status.success(), "s3 inventory must block");
    assert!(
        String::from_utf8_lossy(&blocked.stderr).contains("native version"),
        "{}",
        String::from_utf8_lossy(&blocked.stderr)
    );

    // Without the journal's active fence there is no inventory.
    db.execute_unprepared(&format!(
        "UPDATE trace_legacy_purge SET backend_fingerprint = 'local:{}' WHERE id = '{journal}'",
        root.display()
    ))
    .await
    .expect("backend restore");
    db.execute_unprepared(&format!(
        "UPDATE trace_legacy_writer_fence SET active = FALSE, released_at = now() WHERE purge_id = '{journal}'"
    ))
    .await
    .expect("release fence");
    let unfenced = run(journal, &manifest);
    assert!(
        !unfenced.status.success(),
        "inventory needs the active fence"
    );
    let closed = db.close().await;
    drop(closed);
    drop(guard);
}

/// MTR-25 deletion gate: the real CLI deletes only the frozen inventory,
/// resumes from a partially deleted journal, leaves unauthorized prefixes and
/// the new traces namespace untouched, and never drops the legacy tables.
#[tokio::test]
async fn purge_delete_cli_resumes_and_rescans() {
    use sea_orm::ConnectionTrait;
    let (guard, db) = traces_db::TracesDb::migrated().await;
    let temp = tempfile::tempdir().expect("fixture dir");
    let root = temp.path().join("objects");
    for path in [
        "agent/raw/aa",
        "agent/redacted/bb",
        "agent/staging/cc",
        "other/keep",
        "traces/v1/keep",
    ] {
        let full = root.join(path);
        std::fs::create_dir_all(full.parent().expect("parent")).expect("dirs");
        std::fs::write(full, b"sentinel").expect("object");
    }
    let journal = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
    db.execute_unprepared(&format!(
        "INSERT INTO trace_legacy_purge
         (id, backend_fingerprint, storage_location, deployment_id, manifest_digest, state)
         VALUES ('{journal}', 'local:{}', '{}', 'deploy-del', 'sha256:manifest', 'frozen')",
        root.display(),
        root.display()
    ))
    .await
    .expect("journal");
    db.execute_unprepared(&format!(
        "INSERT INTO trace_legacy_writer_fence (id, purge_id, deployment_id, active)
         VALUES ('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', '{journal}', 'deploy-del', TRUE)"
    ))
    .await
    .expect("fence");
    let manifest = temp.path().join("manifest.json");
    std::fs::write(
        &manifest,
        format!(
            r#"{{
                "bucket_scope": "mega2-legacy/",
                "deployment_id": "deploy-del",
                "backend_kind": "local",
                "storage_location": "{}",
                "historical_locations": ["local:{}"],
                "scopes": [],
                "owners": [{{"owner": "owner-a", "deployment_id": "deploy-del", "tenant_id": "tenant-a", "receipt_id": "receipt-a", "complete": true}}],
                "operator": {{"identity": "operator@example.invalid", "statement_digest": "sha256:statement"}}
            }}"#,
            root.display(),
            root.display()
        ),
    )
    .expect("manifest");
    let database_url = std::env::var("MEGA_DATABASE__DB_URL")
        .unwrap_or_else(|_| "postgres://mega2:mega2_test_password@127.0.0.1:15432/mega2".into());
    let name: String = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT current_database() AS name",
        ))
        .await
        .expect("database name")
        .expect("database row")
        .try_get("", "name")
        .expect("name");
    let mut url = url::Url::parse(&database_url).expect("database url");
    url.set_path(&name);
    let config = temp.path().join("config.toml");
    let sample = std::fs::read_to_string(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
    )
    .expect("sample config");
    let sample = sample
        .replace(
            "db_url = \"postgres://localhost:5432/mono\"",
            &format!("db_url = \"{}\"", url.as_str()),
        )
        .replace(
            "base_dir = \"/tmp/.mono\"",
            &format!("base_dir = \"{}\"", temp.path().display()),
        )
        .replace(
            "root_dir = \"${base_dir}/objects\"",
            &format!("root_dir = \"{}\"", root.display()),
        );
    std::fs::write(&config, sample).expect("config");
    let run = |action: &str| {
        std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
            .arg("--config")
            .arg(&config)
            .args([
                "traces",
                "purge-legacy-capture",
                "--action",
                action,
                "--journal",
                journal,
                "--maintenance-manifest",
            ])
            .arg(&manifest)
            .env("MEGA_DATABASE__DB_URL", url.as_str())
            .env("MEGA_OBJECT_STORAGE__STORAGE_TYPE", "local")
            .env("MEGA_OBJECT_STORAGE__LOCAL__ROOT_DIR", &root)
            .env("MEGA_BASE_DIR", temp.path().join("base"))
            .env("MEGA_CACHE_DIR", temp.path().join("cache"))
            .output()
            .expect("run purge CLI")
    };
    let inventory = run("inventory");
    assert!(
        inventory.status.success(),
        "inventory: {}",
        String::from_utf8_lossy(&inventory.stderr)
    );
    // Simulate a crash after the first object: its file is gone and the item is
    // already marked. The next run must resume with the remaining two.
    let keys: Vec<String> = db
        .query_all_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!(
                "SELECT object_key FROM trace_legacy_purge_item WHERE purge_id = '{journal}' ORDER BY object_key"
            ),
        ))
        .await
        .expect("items")
        .iter()
        .map(|row| row.try_get::<String>("", "object_key").expect("key"))
        .collect();
    assert_eq!(keys.len(), 3, "{keys:?}");
    std::fs::remove_file(root.join(&keys[0])).expect("remove first");
    db.execute_unprepared(&format!(
        "UPDATE trace_legacy_purge_item SET deleted_at = now()
         WHERE purge_id = '{journal}' AND object_key = '{}'",
        keys[0]
    ))
    .await
    .expect("mark first");

    let deleted = run("delete");
    assert!(
        deleted.status.success(),
        "delete: {}",
        String::from_utf8_lossy(&deleted.stderr)
    );
    let stdout = String::from_utf8_lossy(&deleted.stdout);
    assert!(stdout.contains("deleted=2"), "{stdout}");
    assert!(stdout.contains("already=1"), "{stdout}");
    assert!(stdout.contains("remaining=0"), "{stdout}");
    assert!(stdout.contains("rescan_empty=true"), "{stdout}");
    assert!(stdout.contains("owner-a"), "{stdout}");
    for key in &keys {
        assert!(!root.join(key).exists(), "{key} must be gone");
    }
    assert!(root.join("other/keep").exists(), "shared prefix untouched");
    assert!(root.join("traces/v1/keep").exists(), "new traces untouched");
    // AC-8: the legacy table still exists after the delete step.
    let present: bool = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT to_regclass('agent_capture_session') IS NOT NULL AS present",
        ))
        .await
        .expect("table lookup")
        .expect("table row")
        .try_get("", "present")
        .expect("present");
    assert!(present, "the delete step must not drop the legacy tables");
    // A second delete is a no-op rescan.
    let again = run("delete");
    assert!(again.status.success());
    assert!(String::from_utf8_lossy(&again.stdout).contains("deleted=0"));
    // Without the active fence the step refuses to run.
    db.execute_unprepared(&format!(
        "UPDATE trace_legacy_writer_fence SET active = FALSE, released_at = now() WHERE purge_id = '{journal}'"
    ))
    .await
    .expect("release fence");
    let unfenced = run("delete");
    assert!(!unfenced.status.success(), "delete needs the active fence");
    let closed = db.close().await;
    drop(closed);
    drop(guard);
}

/// MTR-32 guarded DROP gate: the real CLI drops the 12 legacy tables only with
/// a verified receipt, records the independent maintenance ledger once, is
/// idempotent, and refuses a stale receipt while keeping the tables.
#[tokio::test]
async fn legacy_drop_guard_cli_consumes_a_verified_receipt() {
    use sea_orm::ConnectionTrait;
    let (guard, db) = traces_db::TracesDb::migrated().await;
    let temp = tempfile::tempdir().expect("fixture dir");
    let root = temp.path().join("objects");
    std::fs::create_dir_all(&root).expect("root");
    let journal = "51515151-5151-4151-8151-515151515151";
    let fence = "61616161-6161-4161-8161-616161616161";
    db.execute_unprepared(
        "INSERT INTO agent_capture_session
         (deployment_id, tenant_id, repo_id, producer_id, client_session_id, session_kind, completeness)
         VALUES ('deploy-drop', 'tenant-drop', 'repo', 'producer', 'drop-guard', 'external_capture', 'complete')",
    )
    .await
    .expect("session");
    db.execute_unprepared(&format!(
        "INSERT INTO trace_legacy_purge
         (id, backend_fingerprint, storage_location, deployment_id, manifest_digest, state)
         VALUES ('{journal}', 'local:{}', '{}', 'deploy-drop', 'sha256:manifest', 'frozen')",
        root.display(),
        root.display()
    ))
    .await
    .expect("journal");
    db.execute_unprepared(&format!(
        "INSERT INTO trace_legacy_purge_item (id, purge_id, scope, object_key, deleted_at)
         VALUES ('71717171-7171-4171-8171-717171717171', '{journal}', 'deploy-drop', 'agent/raw/aa', now())"
    ))
    .await
    .expect("item");
    db.execute_unprepared(&format!(
        "INSERT INTO trace_legacy_writer_fence (id, purge_id, deployment_id, active)
         VALUES ('{fence}', '{journal}', 'deploy-drop', TRUE)"
    ))
    .await
    .expect("fence");
    let database_url = std::env::var("MEGA_DATABASE__DB_URL")
        .unwrap_or_else(|_| "postgres://mega2:mega2_test_password@127.0.0.1:15432/mega2".into());
    let name: String = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT current_database() AS name",
        ))
        .await
        .expect("database name")
        .expect("database row")
        .try_get("", "name")
        .expect("name");
    let mut url = url::Url::parse(&database_url).expect("database url");
    url.set_path(&name);
    let config = temp.path().join("config.toml");
    let sample = std::fs::read_to_string(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
    )
    .expect("sample config");
    let sample = sample
        .replace(
            "db_url = \"postgres://localhost:5432/mono\"",
            &format!("db_url = \"{}\"", url.as_str()),
        )
        .replace(
            "base_dir = \"/tmp/.mono\"",
            &format!("base_dir = \"{}\"", temp.path().display()),
        )
        .replace(
            "root_dir = \"${base_dir}/objects\"",
            &format!("root_dir = \"{}\"", root.display()),
        );
    std::fs::write(&config, sample).expect("config");
    let manifest = temp.path().join("manifest.json");
    std::fs::write(
        &manifest,
        format!(
            r#"{{"bucket_scope":"mega2-legacy/","deployment_id":"deploy-drop","backend_kind":"local","storage_location":"{}","historical_locations":["local:{}"],"owners":[{{"owner":"owner-a","deployment_id":"deploy-drop","tenant_id":"tenant-drop","receipt_id":"receipt-a","complete":true}}],"orphan_prefixes":[]}}"#,
            root.display(),
            root.display()
        ),
    )
    .expect("manifest");
    let run = || {
        std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
            .arg("--config")
            .arg(&config)
            .args([
                "traces",
                "purge-legacy-capture",
                "--action",
                "drop",
                "--journal",
                journal,
                "--maintenance-manifest",
            ])
            .arg(&manifest)
            .env("MEGA_DATABASE__DB_URL", url.as_str())
            .env("MEGA_OBJECT_STORAGE__STORAGE_TYPE", "local")
            .env("MEGA_OBJECT_STORAGE__LOCAL__ROOT_DIR", &root)
            .env("MEGA_BASE_DIR", temp.path().join("base"))
            .env("MEGA_CACHE_DIR", temp.path().join("cache"))
            .output()
            .expect("run drop CLI")
    };
    let first = run();
    assert!(
        first.status.success(),
        "drop: {}",
        String::from_utf8_lossy(&first.stderr)
    );
    assert!(String::from_utf8_lossy(&first.stdout).contains("dropped=true"));
    for table in [
        "agent_capture_session",
        "agent_capture_blob",
        "agent_capture_deletion_ledger",
    ] {
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT to_regclass($1) IS NOT NULL AS present",
                [table.into()],
            ))
            .await
            .expect("table lookup")
            .expect("table row");
        assert!(
            !row.try_get::<bool>("", "present").unwrap(),
            "{table} survived"
        );
    }
    let again = run();
    assert!(again.status.success());
    assert!(String::from_utf8_lossy(&again.stdout).contains("already_applied=true"));
    let ledger: i64 = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT count(*) AS n FROM traces_maintenance_schema_migrations",
        ))
        .await
        .expect("ledger")
        .expect("ledger row")
        .try_get("", "n")
        .unwrap();
    assert_eq!(ledger, 1, "one maintenance ledger row");
    let closed = db.close().await;
    drop(closed);
    drop(guard);
}

/// MTR-26 retirement gate: against the real binary service, the 12 legacy
/// `/api/v1/agent-capture` paths are unmounted in every method, the runtime
/// OpenAPI no longer lists them, and the new traces GET surface stays mounted.
#[tokio::test]
async fn legacy_http_removed_paths_and_openapi() {
    let runtime = traces_runtime::TracesRuntime::start().await;
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(10))
        .build()
        .expect("client");
    let paths = [
        ("GET", "/api/v1/agent-capture/discovery"),
        (
            "PUT",
            "/api/v1/agent-capture/repos/third-part%2Fmega/sessions/retire",
        ),
        ("POST", "/api/v1/agent-capture/sessions/1/blobs/staging"),
        (
            "POST",
            "/api/v1/agent-capture/sessions/1/blobs/lease/finalize",
        ),
        ("POST", "/api/v1/agent-capture/sessions/1/events:batch"),
        ("POST", "/api/v1/agent-capture/sessions/1/file-ops:batch"),
        ("POST", "/api/v1/agent-capture/sessions/1/checkpoints"),
        (
            "GET",
            "/api/v1/agent-capture/repos/third-part%2Fmega/sessions",
        ),
        ("GET", "/api/v1/agent-capture/sessions/1"),
        ("GET", "/api/v1/agent-capture/sessions/1/checkpoints"),
        ("GET", "/api/v1/agent-capture/sessions/1/transcript"),
        ("GET", "/api/v1/agent-capture/sessions/1/file-ops"),
    ];
    for (method, path) in paths {
        let url = format!("{}{path}", runtime.base_url());
        let request = match method {
            "GET" => client.get(url),
            "PUT" => client.put(url),
            _ => client.post(url),
        };
        let response = request
            .header("Authorization", "Bearer synthetic")
            .header("Content-Type", "application/json")
            .body("{}")
            .send()
            .await
            .expect("legacy request");
        assert_eq!(
            response.status().as_u16(),
            404,
            "{method} {path} must be retired"
        );
    }
    let (status, body) = runtime.get("/api/openapi.json").await;
    assert_eq!(status, 200, "{body}");
    let document: serde_json::Value = serde_json::from_str(&body).expect("openapi json");
    let openapi_paths = document["paths"].as_object().expect("openapi paths");
    assert!(
        openapi_paths
            .keys()
            .all(|path| !path.contains("/api/v1/agent-capture")),
        "the legacy capture paths are still documented"
    );
    let schemas = document["components"]["schemas"]
        .as_object()
        .expect("openapi schemas");
    assert!(
        schemas.keys().all(|name| !name.contains("AgentCapture")),
        "the legacy capture DTOs are still documented"
    );
    // AC-3: the new traces GET surface is still mounted.
    let (status, body) = runtime.get("/api/v1/traces/capabilities").await;
    assert_eq!(
        status, 200,
        "traces capabilities must stay mounted: {status} {body}"
    );
    assert!(body.contains("libra-traces/v1"), "{body}");
    assert!(
        openapi_paths
            .keys()
            .any(|path| path == "/api/v1/traces/capabilities"),
        "the traces capabilities route is missing from OpenAPI"
    );
}

/// MTR-26 stage scanner: no retired HTTP-surface symbol survives outside the
/// stage allowlist, and no legacy capture path is mounted or documented.
#[test]
fn legacy_retirement_stage_26() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let hits = traces_retirement_inventory::scan_stage_26(root).expect("retirement scan");
    assert!(
        hits.is_empty(),
        "non-allowlisted legacy capture symbols: {hits:?}"
    );
    // The DTO module and the router file are gone.
    assert!(!root.join("src/api_model/agent_capture.rs").exists());
    assert!(!root.join("src/api/router/agent_capture_router.rs").exists());
}

/// MTR-28 runtime retirement: the real binary starts without the legacy Capture
/// service/storage/auth modules, the maintenance CLI still answers, and the
/// stage scanner finds no non-allowlisted reference to the removed runtime.
#[tokio::test]
async fn legacy_runtime_removed_smoke() {
    // The real service boots with traces enabled and without the legacy
    // Capture runtime linked in.
    let runtime = traces_runtime::TracesRuntime::start().await;
    let (status, _body) = runtime.get("/api/openapi.json").await;
    assert_eq!(status, 200, "the real binary still serves OpenAPI");
    // The maintenance CLI still accepts its typed legacy locator commands.
    let help = std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
        .args(["traces", "purge-legacy-capture", "--help"])
        .output()
        .expect("run help");
    assert!(
        help.status.success(),
        "maintenance CLI help failed: {}",
        String::from_utf8_lossy(&help.stderr)
    );
    let text = String::from_utf8_lossy(&help.stdout);
    for flag in ["--action", "--journal", "--maintenance-manifest"] {
        assert!(text.contains(flag), "missing {flag} in help: {text}");
    }
}

/// MTR-28 stage scanner: no removed runtime module or symbol survives outside
/// the scanner's own pattern table.
#[test]
fn legacy_retirement_stage_28() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let hits = traces_retirement_inventory::scan_stage_28(root).expect("stage 28 scan");
    assert!(
        hits.is_empty(),
        "non-allowlisted legacy runtime symbols: {hits:?}"
    );
    for removed in [
        "src/jupiter/service/agent_capture_service.rs",
        "src/jupiter/storage/agent_capture_storage.rs",
        "src/ceres/agent_capture",
    ] {
        assert!(!root.join(removed).exists(), "{removed} must be gone");
    }
}

/// MTR-27 config retirement: a raw TOML file carrying `[agent_capture]` is
/// rejected with the removal guidance, the removed environment override is
/// rejected too, and the shipped samples no longer carry the section or its
/// Capture event/filter names.
#[test]
fn legacy_config_events_removed_loader_rejects() {
    let temp = tempfile::tempdir().expect("temp dir");
    let config = temp.path().join("removed.toml");
    std::fs::write(
        &config,
        "[agent_capture]\nenabled = false\ntenant_id = \"default\"\n",
    )
    .expect("config");
    let rejected = std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
        .arg("--config")
        .arg(&config)
        .args(["config", "validate"])
        .output()
        .expect("run config validate");
    assert!(!rejected.status.success(), "the removed section must fail");
    let stderr = String::from_utf8_lossy(&rejected.stderr);
    assert!(
        stderr.contains("[agent_capture] section was removed"),
        "{stderr}"
    );
    assert!(stderr.contains("/api/v1/traces"), "{stderr}");

    // The removed environment override is rejected on the same load path.
    let good = temp.path().join("good.toml");
    let sample = std::fs::read_to_string(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
    )
    .expect("sample");
    std::fs::write(&good, sample).expect("good config");
    let env_rejected = std::process::Command::new(env!("CARGO_BIN_EXE_mega2"))
        .arg("--config")
        .arg(&good)
        .args(["config", "validate"])
        .env("MEGA_AGENT_CAPTURE__ENABLED", "true")
        .output()
        .expect("run env validate");
    assert!(!env_rejected.status.success(), "the env override must fail");
    assert!(String::from_utf8_lossy(&env_rejected.stderr).contains("MEGA_AGENT_CAPTURE__"));

    // The three shipped samples no longer carry the removed section or its
    // Capture event/filter names.
    for name in [
        "config/config.toml",
        "config/config-review.toml",
        "config/config-storage-only.toml",
    ] {
        let text =
            std::fs::read_to_string(std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join(name))
                .expect("sample");
        for forbidden in [
            "[agent_capture]",
            "agent_capture.ingest_tokens",
            "agent_capture.events.committed",
            "agent_capture.checkpoint.committed",
            "agent_tenants",
            "agent_repo_paths",
        ] {
            assert!(!text.contains(forbidden), "{name} still has {forbidden}");
        }
    }
}

/// MTR-27 stage scanner: no removed legacy config symbol survives outside the
/// removal guard and the retirement assertions.
#[test]
fn legacy_retirement_stage_27() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let hits = traces_retirement_inventory::scan_stage_27(root).expect("stage 27 scan");
    assert!(
        hits.is_empty(),
        "non-allowlisted legacy config symbols: {hits:?}"
    );
    let model = std::fs::read_to_string(root.join("src/config/model.rs")).expect("model");
    assert!(!model.contains("AgentCaptureConfig"));
}

/// MTR-57 stage scanner: the removed Capture event kinds and target filters
/// survive only in the retirement assertions that prove they are gone.
#[test]
fn legacy_retirement_stage_57() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let hits = traces_retirement_inventory::scan_stage_57(root).expect("stage 57 scan");
    assert!(
        hits.is_empty(),
        "non-allowlisted legacy event symbols: {hits:?}"
    );
}

/// MTR-35 namespace gate: the legacy `agent` object namespace is gone from the
/// public object-storage surface, the remaining namespaces keep their stable
/// strings and sharding, and the maintenance locator still addresses `agent/`
/// prefixes literally.
#[test]
fn legacy_namespace_removed_public_surface() {
    use mega2_core::orbit_api::object_storage::{ObjectKey, ObjectNamespace};
    for (namespace, name, sharded) in [
        (ObjectNamespace::Git, "git", "git/ab/cd/ef/g"),
        (ObjectNamespace::Lfs, "lfs", "lfs/ab/cd/ef/g"),
        (
            ObjectNamespace::Media,
            "media",
            "media/fastcdc-v2020-32k/scope",
        ),
        (
            ObjectNamespace::Traces,
            "traces",
            "traces/v1/11111111-1111-4111-8111-111111111111/objects/sha1/ab",
        ),
    ] {
        assert_eq!(namespace.to_string(), name);
        let key = match namespace {
            ObjectNamespace::Git | ObjectNamespace::Lfs => "abcdefg",
            ObjectNamespace::Media => "fastcdc-v2020-32k/scope",
            _ => "v1/11111111-1111-4111-8111-111111111111/objects/sha1/ab",
        };
        let path = ObjectKey {
            namespace,
            key: key.to_owned(),
        }
        .default_sharding();
        assert_eq!(path, sharded);
        assert!(!path.starts_with("agent/"), "{path}");
    }
    // AC-3: the maintenance locator still uses literal `agent/` prefixes.
    let source = std::fs::read_to_string(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("src/jupiter/service/trace_legacy_inventory.rs"),
    )
    .expect("inventory source");
    assert!(source.contains("agent/raw/"), "maintenance locator lost");
}

/// MTR-35 stage scanner: no source still names `ObjectNamespace::Agent`.
#[test]
fn legacy_retirement_stage_35() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let hits = traces_retirement_inventory::scan_stage_35(root).expect("stage 35 scan");
    assert!(
        hits.is_empty(),
        "non-allowlisted legacy namespace symbols: {hits:?}"
    );
}

/// MTR-31 entity retirement: the 11 legacy Capture entity modules are gone,
/// the historic add migration is SQL-only and still builds the 12 legacy
/// tables from scratch (a historical upgrade), and SeaORM/SQL can still read
/// them through the public seam.
#[tokio::test]
async fn legacy_entities_removed_migration_still_upgrades() {
    use sea_orm::{ConnectionTrait, Statement};
    let (guard, db) = traces_db::TracesDb::migrated().await;
    let tables = [
        "agent_capture_session",
        "agent_capture_event",
        "agent_capture_source_stream",
        "agent_capture_checkpoint",
        "agent_capture_file_op",
        "agent_capture_blob",
        "agent_capture_blob_ref",
        "agent_capture_ingest_receipt",
        "agent_capture_stream_blob",
        "agent_capture_access_audit",
        "agent_capture_tombstone",
        "agent_capture_deletion_ledger",
    ];
    for table in tables {
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT to_regclass($1) IS NOT NULL AS present",
                [table.into()],
            ))
            .await
            .expect("table lookup")
            .expect("table row");
        assert!(
            row.try_get::<bool>("", "present").unwrap(),
            "the historic add migration must still create {table}"
        );
    }
    // AC-1/AC-2: no legacy entity module or file remains.
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    for module in [
        "agent_capture_session",
        "agent_capture_event",
        "agent_capture_source_stream",
        "agent_capture_checkpoint",
        "agent_capture_file_op",
        "agent_capture_blob",
        "agent_capture_blob_ref",
        "agent_capture_ingest_receipt",
        "agent_capture_access_audit",
        "agent_capture_tombstone",
        "agent_capture_deletion_ledger",
    ] {
        assert!(
            !root.join(format!("src/callisto/{module}.rs")).exists(),
            "{module}.rs must be gone"
        );
    }
    // AC-3: no entity is assumed for `agent_capture_stream_blob`; the table is
    // only written through explicit SQL.
    assert!(
        !root
            .join("src/callisto/agent_capture_stream_blob.rs")
            .exists()
    );
    // AC-4: the historic migration stays SQL-only (no entity import).
    let migration = std::fs::read_to_string(
        root.join("src/jupiter/migration/m20260913_000100_add_agent_capture_tables.rs"),
    )
    .expect("migration source");
    assert!(!migration.contains("callisto::agent_capture"));
    assert!(migration.contains("CREATE TABLE IF NOT EXISTS agent_capture_session"));
    let closed = db.close().await;
    drop(closed);
    drop(guard);
}

/// MTR-31 stage scanner: no removed entity module or re-export survives.
#[test]
fn legacy_retirement_stage_31() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let hits = traces_retirement_inventory::scan_stage_31(root).expect("stage 31 scan");
    assert!(
        hits.is_empty(),
        "non-allowlisted legacy entity symbols: {hits:?}"
    );
}

/// TRB-13: activation fence rejects unmarked writes once storage leaves legacy,
/// and active accepts only a transaction-local typed-v2 mark.
#[tokio::test]
async fn trace_typed_activation_ddl() {
    let (guard, db) = traces_db::TracesDb::migrated().await;
    let fenced = [
        "trace_stream",
        "trace_object",
        "trace_ref_update",
        "trace_checkpoint",
        "trace_session",
        "trace_resource",
        "trace_code_link",
        "trace_fragment",
        "trace_fragment_membership",
    ];
    for table in fenced {
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT pg_get_triggerdef(t.oid) AS def,
                        ((t.tgtype & 1) = 0 AND (t.tgtype & 2) <> 0) AS statement_before
                 FROM pg_trigger t
                 JOIN pg_class c ON c.oid = t.tgrelid
                 JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = current_schema()
                   AND c.relname = $1
                   AND t.tgname = $2
                   AND NOT t.tgisinternal",
                [
                    table.into(),
                    format!("trace_typed_activation_fence_{table}").into(),
                ],
            ))
            .await
            .expect("trigger lookup")
            .expect("activation trigger");
        let def: String = row.try_get("", "def").expect("trigger def");
        assert!(
            row.try_get::<bool>("", "statement_before").expect("tgtype"),
            "{table} fence is a statement-level BEFORE trigger: {def}"
        );
        assert!(def.contains("BEFORE"), "{def}");
        assert!(def.contains("FOR EACH STATEMENT"), "{def}");
    }
    let ingest = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT count(*)::bigint AS v
             FROM pg_trigger t
             JOIN pg_class c ON c.oid = t.tgrelid
             JOIN pg_proc p ON p.oid = t.tgfoid
             WHERE c.relname = 'trace_ingest_attempt'
               AND p.proname = 'trace_typed_activation_fence'
               AND NOT t.tgisinternal",
        ))
        .await
        .expect("ingest trigger lookup")
        .expect("count");
    assert_eq!(ingest.try_get::<i64>("", "v").expect("count"), 0);

    let principal = Uuid::new_v4().to_string();
    let target = Uuid::new_v4().to_string();
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_principal (id, created_at) VALUES ($1, now())",
        [principal.clone().into()],
    ))
    .await
    .expect("principal");
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_target
         (id, target_kind, project_path, active, created_at)
         VALUES ($1, 'native', $2, true, now())",
        [target.clone().into(), format!("/team/{target}").into()],
    ))
    .await
    .expect("target");
    let stream = Uuid::new_v4().to_string();
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_stream
         (id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, created_at)
         VALUES ($1, $2, $3, 'source-opaque', $4, 'sha1', now())",
        [
            stream.clone().into(),
            principal.into(),
            target.into(),
            Uuid::new_v4().to_string().into(),
        ],
    ))
    .await
    .expect("legacy unmarked publish DML");
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_checkpoint
         (id, stream_id, checkpoint_key, original_tree, created_at)
         VALUES ($1, $2, 'legacy-worker', 'tree-legacy', now())",
        [Uuid::new_v4().to_string().into(), stream.clone().into()],
    ))
    .await
    .expect("legacy unmarked worker DML");

    async fn set_state(db: &sea_orm::DatabaseConnection, state: &str) {
        db.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE trace_storage_state SET state = $1 WHERE singleton",
            [state.into()],
        ))
        .await
        .unwrap_or_else(|_| panic!("set state {state}"));
    }
    async fn publish_unmarked(
        db: &sea_orm::DatabaseConnection,
        stream: &str,
        oid: &str,
    ) -> Result<(), sea_orm::DbErr> {
        db.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO trace_object
             (id, stream_id, hash_kind, oid, visible, created_at)
             VALUES ($1, $2, 'sha1', $3, true, now())",
            [Uuid::new_v4().to_string().into(), stream.into(), oid.into()],
        ))
        .await
        .map(|_| ())
    }
    async fn worker_unmarked(
        db: &sea_orm::DatabaseConnection,
        stream: &str,
        key: &str,
    ) -> Result<(), sea_orm::DbErr> {
        db.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO trace_checkpoint
             (id, stream_id, checkpoint_key, original_tree, created_at)
             VALUES ($1, $2, $3, 'tree', now())",
            [Uuid::new_v4().to_string().into(), stream.into(), key.into()],
        ))
        .await
        .map(|_| ())
    }
    async fn expect_rejected(result: Result<(), sea_orm::DbErr>, label: &str) {
        let error = result.expect_err(label);
        assert!(
            error
                .to_string()
                .contains("typed activation fence rejected"),
            "{label}: {error}"
        );
    }

    for state in ["importing", "ready", "active"] {
        set_state(&db, state).await;
        expect_rejected(
            publish_unmarked(&db, &stream, &format!("{state}-pub-unmarked-oid-pad-pad")).await,
            &format!("{state} unmarked publish"),
        )
        .await;
        expect_rejected(
            worker_unmarked(&db, &stream, &format!("{state}-worker-unmarked")).await,
            &format!("{state} unmarked worker"),
        )
        .await;
    }

    set_state(&db, "importing").await;
    let txn = db.begin().await.expect("begin marked importing");
    txn.execute_unprepared("SELECT pg_catalog.set_config('mega2.typed_write', 'typed-v2', true)")
        .await
        .expect("mark");
    let marked_importing = txn
        .execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO trace_object
             (id, stream_id, hash_kind, oid, visible, created_at)
             VALUES ($1, $2, 'sha1', 'marked-importing-oid-pad-pad-pad', true, now())",
            [Uuid::new_v4().to_string().into(), stream.clone().into()],
        ))
        .await;
    expect_rejected(marked_importing.map(|_| ()), "importing marked publish").await;
    txn.rollback().await.expect("rollback marked importing");

    set_state(&db, "active").await;
    let txn = db.begin().await.expect("begin marked active");
    txn.execute_unprepared("SELECT pg_catalog.set_config('mega2.typed_write', 'typed-v2', true)")
        .await
        .expect("mark");
    txn.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_object
         (id, stream_id, hash_kind, oid, visible, created_at)
         VALUES ($1, $2, 'sha1', 'marked-active-publish-oid-pad', true, now())",
        [Uuid::new_v4().to_string().into(), stream.clone().into()],
    ))
    .await
    .expect("active marked publish");
    txn.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_checkpoint
         (id, stream_id, checkpoint_key, original_tree, created_at)
         VALUES ($1, $2, 'active-marked-worker', 'tree-active', now())",
        [Uuid::new_v4().to_string().into(), stream.clone().into()],
    ))
    .await
    .expect("active marked worker");
    txn.commit().await.expect("commit marked active");

    let objects = tempfile::tempdir().expect("object bytes");
    let body = b"old-process-object-bytes";
    let object_path = objects.path().join("v1-final-key");
    std::fs::write(&object_path, body).expect("store old object bytes");
    let hidden_oid = "rejected-visible-oid-pad-pad-pad-pad";
    expect_rejected(
        publish_unmarked(&db, &stream, hidden_oid).await,
        "active unmarked membership",
    )
    .await;
    assert_eq!(
        std::fs::read(&object_path).expect("read object bytes"),
        body,
        "the fence trigger does not delete object-storage bytes"
    );
    let visible = db
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT count(*)::bigint AS v
             FROM trace_object
             WHERE stream_id = $1 AND oid = $2 AND visible",
            [stream.into(), hidden_oid.into()],
        ))
        .await
        .expect("visible lookup")
        .expect("visible row");
    assert_eq!(
        visible.try_get::<i64>("", "v").expect("visible count"),
        0,
        "rejected bytes do not become visible"
    );

    db.close().await.expect("close database");
    drop(guard);
}

fn activation_sqlstate(err: &sea_orm::DbErr) -> Option<String> {
    match err {
        sea_orm::DbErr::Exec(sea_orm::RuntimeErr::SqlxError(error))
        | sea_orm::DbErr::Query(sea_orm::RuntimeErr::SqlxError(error)) => error
            .as_database_error()
            .and_then(|db| db.code().map(|code| code.to_string())),
        _ => None,
    }
}

/// TRB-38: fenced DML accepts only READ COMMITTED, including while legacy.
#[tokio::test]
async fn trace_typed_fence_hardening() {
    let (guard, db) = traces_db::TracesDb::migrated().await;
    let principal = Uuid::new_v4().to_string();
    let target = Uuid::new_v4().to_string();
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_principal (id, created_at) VALUES ($1, now())",
        [principal.clone().into()],
    ))
    .await
    .expect("principal");
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_target
         (id, target_kind, project_path, active, created_at)
         VALUES ($1, 'native', $2, true, now())",
        [target.clone().into(), format!("/team/{target}").into()],
    ))
    .await
    .expect("target");
    let stream = Uuid::new_v4().to_string();
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_stream
         (id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, created_at)
         VALUES ($1, $2, $3, 'source-opaque', $4, 'sha1', now())",
        [
            stream.clone().into(),
            principal.into(),
            target.into(),
            Uuid::new_v4().to_string().into(),
        ],
    ))
    .await
    .expect("legacy read committed publish write");
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_object
         (id, stream_id, hash_kind, oid, visible, created_at)
         VALUES ($1, $2, 'sha1', 'legacy-read-committed-oid-pad', true, now())",
        [Uuid::new_v4().to_string().into(), stream.clone().into()],
    ))
    .await
    .expect("legacy read committed object write");

    async fn set_state(db: &sea_orm::DatabaseConnection, state: &str) {
        db.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE trace_storage_state SET state = $1 WHERE singleton",
            [state.into()],
        ))
        .await
        .unwrap_or_else(|_| panic!("set state {state}"));
    }

    for state in ["legacy", "importing", "ready", "active"] {
        set_state(&db, state).await;
        let txn = db.begin().await.expect("begin repeatable read");
        txn.execute_unprepared("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            .await
            .expect("set repeatable read");
        let rejected = txn
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO trace_object
                 (id, stream_id, hash_kind, oid, visible, created_at)
                 VALUES ($1, $2, 'sha1', $3, true, now())",
                [
                    Uuid::new_v4().to_string().into(),
                    stream.clone().into(),
                    format!("{state}-repeatable-read-oid-pad").into(),
                ],
            ))
            .await
            .expect_err("non-read-committed fenced DML");
        assert_eq!(
            activation_sqlstate(&rejected).as_deref(),
            Some("MX501"),
            "{state} isolation rejection: {rejected}"
        );
        txn.rollback().await.expect("rollback isolation rejection");
    }

    set_state(&db, "active").await;
    let txn = db.begin().await.expect("begin read-only snapshot");
    txn.execute_unprepared("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        .await
        .expect("set read-only snapshot");
    let visible = txn
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT count(*)::bigint AS v FROM trace_object WHERE stream_id = $1",
            [stream.clone().into()],
        ))
        .await
        .expect("read-only snapshot query")
        .expect("read-only snapshot row");
    assert_eq!(visible.try_get::<i64>("", "v").expect("count"), 1);
    txn.commit().await.expect("commit read-only snapshot");

    for state in ["importing", "ready"] {
        set_state(&db, state).await;
        let rejected = db
            .execute_unprepared("TRUNCATE trace_session")
            .await
            .expect_err("maintenance truncate");
        assert_eq!(
            activation_sqlstate(&rejected).as_deref(),
            Some("MX501"),
            "{state} truncate: {rejected}"
        );
    }

    db.close().await.expect("close database");
    drop(guard);
}

/// TRB-32: publisher and worker fence SQLSTATE MX501 is storage_state_conflict 409.
#[tokio::test]
async fn trace_typed_storage_state_conflict() {
    let (guard, db) = traces_db::TracesDb::migrated().await;
    let principal = Uuid::new_v4().to_string();
    let target = Uuid::new_v4().to_string();
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_principal (id, created_at) VALUES ($1, now())",
        [principal.clone().into()],
    ))
    .await
    .expect("principal");
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_target
         (id, target_kind, project_path, active, created_at)
         VALUES ($1, 'native', $2, true, now())",
        [target.clone().into(), format!("/team/{target}").into()],
    ))
    .await
    .expect("target");
    let stream = Uuid::new_v4().to_string();
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_stream
         (id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, created_at)
         VALUES ($1, $2, $3, 'source-opaque', $4, 'sha1', now())",
        [
            stream.clone().into(),
            principal.into(),
            target.into(),
            Uuid::new_v4().to_string().into(),
        ],
    ))
    .await
    .expect("legacy read committed publish write");
    let journal = Uuid::new_v4().to_string();
    db.execute_raw(Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "INSERT INTO trace_ref_update
         (id, stream_id, ref_sequence, idempotency_key, new_tip, state, attempt_count, created_at)
         VALUES ($1, $2, 1, $3, 'legacy-tip', 'pending', 0, now())",
        [
            journal.clone().into(),
            stream.clone().into(),
            Uuid::new_v4().to_string().into(),
        ],
    ))
    .await
    .expect("legacy worker journal");

    fn assert_conflict(err: sea_orm::DbErr, leaked: &str) {
        assert_eq!(activation_sqlstate(&err).as_deref(), Some("MX501"), "{err}");
        let mapped = mega2_core::MegaError::from(err).map_storage_state_conflict();
        match mapped {
            mega2_core::MegaError::Traces(traces) => {
                assert_eq!(traces.code(), "storage_state_conflict");
                assert_eq!(traces.http_status().as_u16(), 409);
                assert_eq!(traces.public_message(), "storage_state_conflict");
                assert_eq!(traces.to_string(), traces.public_message());
                assert!(!traces.to_string().contains("query_timeout"));
                assert!(!traces.to_string().contains("MX501"));
                assert!(!traces.to_string().contains(leaked), "{}", traces);
            }
            other => panic!("storage conflict folded: {other}"),
        }
    }

    db.execute_unprepared("UPDATE trace_storage_state SET state = 'importing' WHERE singleton")
        .await
        .expect("importing");
    let hidden = "secret-transcript-publisher-oid";
    let publish = db
        .execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO trace_object
             (id, stream_id, hash_kind, oid, visible, created_at)
             VALUES ($1, $2, 'sha1', $3, true, now())",
            [
                Uuid::new_v4().to_string().into(),
                stream.clone().into(),
                hidden.into(),
            ],
        ))
        .await
        .expect_err("importing publisher write");
    assert_conflict(publish, hidden);
    let claim = db
        .execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE trace_ref_update
             SET state = 'claimed', attempt_count = attempt_count + 1
             WHERE id = $1 AND state = 'pending'",
            [journal.clone().into()],
        ))
        .await
        .expect_err("importing worker claim");
    assert_conflict(claim, "trace_ref_update");
    let project = db
        .execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO trace_checkpoint
             (id, stream_id, checkpoint_key, original_tree, created_at)
             VALUES ($1, $2, 'secret-transcript-worker', 'tree', now())",
            [Uuid::new_v4().to_string().into(), stream.clone().into()],
        ))
        .await
        .expect_err("importing worker projection");
    assert_conflict(project, "secret-transcript-worker");

    let unchanged =
        mega2_core::MegaError::Db(sea_orm::DbErr::Custom("secret transcript line".into()))
            .map_storage_state_conflict();
    assert!(
        matches!(unchanged, mega2_core::MegaError::Db(_)),
        "unrelated storage error folded: {unchanged}"
    );
    assert!(!matches!(unchanged, mega2_core::MegaError::Traces(_)));

    let still_pending = db
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT state FROM trace_ref_update WHERE id = $1",
            [journal.into()],
        ))
        .await
        .expect("journal")
        .expect("journal row");
    assert_eq!(
        still_pending.try_get::<String>("", "state").expect("state"),
        "pending"
    );
    let visible = db
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT count(*)::bigint AS v FROM trace_object WHERE oid = $1",
            [hidden.into()],
        ))
        .await
        .expect("visible")
        .expect("visible row");
    assert_eq!(visible.try_get::<i64>("", "v").expect("count"), 0);

    db.execute_unprepared("UPDATE trace_storage_state SET state = 'legacy' WHERE singleton")
        .await
        .expect("legacy");
    let txn = db.begin().await.expect("begin repeatable read");
    txn.execute_unprepared("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        .await
        .expect("set repeatable read");
    let isolated = txn
        .execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO trace_object
             (id, stream_id, hash_kind, oid, visible, created_at)
             VALUES ($1, $2, 'sha1', 'legacy-repeatable-read-oid', true, now())",
            [Uuid::new_v4().to_string().into(), stream.into()],
        ))
        .await
        .expect_err("isolation guard");
    txn.rollback().await.expect("rollback");
    assert_conflict(isolated, "repeatable");

    let definition = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT pg_get_functiondef('trace_typed_activation_fence()'::regprocedure) AS def",
        ))
        .await
        .expect("function def")
        .expect("function row");
    let def: String = definition.try_get("", "def").expect("def");
    let isolation = def.find("transaction_isolation").expect("isolation guard");
    let state_read = def.find("trace_storage_state").expect("state read");
    assert!(isolation < state_read, "isolation guard still runs first");
    assert!(def.contains("MX501"));
    assert!(def.contains("read committed"));

    db.close().await.expect("close database");
    drop(guard);
}

#[cfg(mega2_test_seam)]
mod typed_offline_import {
    use std::time::{Duration, Instant};

    use mega2_core::traces_typed_test_ops::{
        self, ImportCapacityLimits, ImportPageStop, ImportStop,
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, DatabaseConnection, Statement};
    use uuid::Uuid;

    use super::traces_db::TracesDb;

    fn open_limits(wal: i64, orphan: i64) -> ImportCapacityLimits {
        ImportCapacityLimits {
            wal_increment_limit: wal,
            archive_delay_limit: i64::MAX,
            data_probe_id: "probe-offline".to_owned(),
            data_free_floor: 0,
            sample_max_age_seconds: i64::MAX,
            orphan_threshold: orphan,
        }
    }

    async fn exec(db: &DatabaseConnection, sql: &str) {
        db.execute_unprepared(sql).await.expect("statement");
    }

    async fn count(db: &DatabaseConnection, sql: &str) -> i64 {
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                sql.to_owned(),
            ))
            .await
            .expect("count")
            .expect("count row");
        row.try_get("", "v").expect("v")
    }

    async fn membership(db: &DatabaseConnection) -> Vec<String> {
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

    async fn ensure_stream(db: &DatabaseConnection) -> String {
        let stream = Uuid::new_v4().to_string();
        let principal = Uuid::new_v4().to_string();
        let target = Uuid::new_v4().to_string();
        let epoch = Uuid::new_v4().to_string();
        exec(
            db,
            &format!("INSERT INTO trace_principal (id) VALUES ('{principal}')"),
        )
        .await;
        exec(
            db,
            &format!(
                "INSERT INTO trace_target (id, target_kind, project_path, active) \
                 VALUES ('{target}', 'native', '/team/{target}', true)"
            ),
        )
        .await;
        exec(
            db,
            &format!(
                "INSERT INTO trace_stream (
                    id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, tip_oid
                 ) VALUES (
                    '{stream}', '{principal}', '{target}', 'source', '{epoch}', 'sha1', NULL
                 )"
            ),
        )
        .await;
        stream
    }

    async fn sample(db: &DatabaseConnection) {
        exec(
            db,
            "DELETE FROM mega2_volume_reading WHERE probe_id = 'probe-offline'; \
             INSERT INTO mega2_volume_reading \
                 (probe_id, free_bytes, used_bytes, sampled_at, volume_id) \
             VALUES ('probe-offline', 1000000000, 1, clock_timestamp(), 'probe-offline')",
        )
        .await;
    }

    async fn legacy_again(db: &DatabaseConnection) {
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

    async fn remember(db: &DatabaseConnection, stream: &str, oid: &str, visible: bool) {
        exec(
            db,
            &format!(
                "INSERT INTO trace_object (id, stream_id, hash_kind, oid, visible) \
                 VALUES ('{}', '{stream}', 'sha1', '{oid}', {visible})",
                Uuid::new_v4()
            ),
        )
        .await;
    }

    async fn put_member(
        db: &DatabaseConnection,
        store: &mega2_core::orbit_api::factory::MegaObjectStorageWrapper,
        stream: &str,
        object_type: &str,
        payload: &[u8],
        visible: bool,
    ) -> String {
        let oid = traces_typed_test_ops::historical_oid("sha1", object_type, payload).expect("oid");
        traces_typed_test_ops::put_historical(store, stream, "sha1", &oid, payload)
            .await
            .expect("put");
        remember(db, stream, &oid, visible).await;
        oid
    }

    async fn typed_count(db: &DatabaseConnection) -> i64 {
        count(db, "SELECT count(*)::bigint AS v FROM trace_git_object").await
    }

    async fn cursor_count(db: &DatabaseConnection) -> i64 {
        count(
            db,
            "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor",
        )
        .await
    }

    #[tokio::test]
    async fn trace_typed_offline_migration() {
        let (guard, db) = TracesDb::migrated().await;
        traces_typed_test_ops::prepare_indexes(&db)
            .await
            .expect("indexes");
        let stream = ensure_stream(&db).await;
        let store = traces_typed_test_ops::mock_objects();
        let commit = put_member(&db, &store, &stream, "commit", b"commit-body\n", true).await;
        let tree = put_member(&db, &store, &stream, "tree", b"tree-body", true).await;
        for index in 0..127 {
            let payload = format!("blob-{index:04}");
            put_member(&db, &store, &stream, "blob", payload.as_bytes(), true).await;
        }
        let hidden = put_member(&db, &store, &stream, "blob", b"hidden-body", false).await;
        let original = membership(&db).await;
        sample(&db).await;
        let begun = traces_typed_test_ops::begin(&db, "maint-offline")
            .await
            .expect("begin");
        assert_eq!(begun.state, "importing");
        assert_eq!(begun.visible_count, 129);
        let deadline = Instant::now() + Duration::from_secs(180);
        let first = traces_typed_test_ops::import(&db, &store, &open_limits(0, i64::MAX), deadline)
            .await
            .expect("first import");
        assert_eq!(first.committed_objects, 128, "{first:?}");
        match first.stop {
            Some(ImportStop::Capacity(ImportPageStop::WalIncrement { limit, increment })) => {
                assert_eq!(limit, 0);
                assert!(increment > 0, "increment {increment}");
            }
            other => panic!("expected wal stop, got {other:?}"),
        }
        assert_eq!(typed_count(&db).await, 128);
        assert_eq!(cursor_count(&db).await, 128);
        assert_eq!(membership(&db).await, original);

        let resumed =
            traces_typed_test_ops::import(&db, &store, &open_limits(0, i64::MAX), deadline)
                .await
                .expect("resume");
        assert_eq!(resumed.stop, None, "{resumed:?}");
        assert_eq!(resumed.committed_objects, 1);
        assert_eq!(typed_count(&db).await, 129);
        assert_eq!(cursor_count(&db).await, 129);

        let repeated =
            traces_typed_test_ops::import(&db, &store, &open_limits(0, i64::MAX), deadline)
                .await
                .expect("repeat");
        assert_eq!(repeated.committed_objects, 0);
        assert_eq!(repeated.stop, None);
        assert_eq!(typed_count(&db).await, 129);
        assert_eq!(
            count(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM trace_git_object \
                     WHERE oid = '{commit}' AND object_type = 'commit'"
                ),
            )
            .await,
            1
        );
        assert_eq!(
            count(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM trace_git_object \
                     WHERE oid = '{tree}' AND object_type = 'tree'"
                ),
            )
            .await,
            1
        );
        assert_eq!(
            count(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM trace_git_object WHERE oid = '{hidden}'"
                ),
            )
            .await,
            0
        );
        assert_eq!(membership(&db).await, original);

        legacy_again(&db).await;
        let corrupt_oid =
            traces_typed_test_ops::historical_oid("sha1", "blob", b"real-bytes").expect("oid");
        traces_typed_test_ops::put_historical(
            &store,
            &stream,
            "sha1",
            &corrupt_oid,
            b"other-bytes",
        )
        .await
        .expect("corrupt bytes");
        remember(&db, &stream, &corrupt_oid, true).await;
        sample(&db).await;
        traces_typed_test_ops::begin(&db, "maint-offline-corrupt")
            .await
            .expect("begin corrupt");
        let corrupt =
            traces_typed_test_ops::import(&db, &store, &open_limits(i64::MAX, i64::MAX), deadline)
                .await
                .expect("corrupt stop");
        assert_eq!(corrupt.committed_objects, 0, "{corrupt:?}");
        assert_eq!(corrupt.stop, Some(ImportStop::Corrupt));
        assert_eq!(typed_count(&db).await, 129);
        assert_eq!(cursor_count(&db).await, 129);

        legacy_again(&db).await;
        exec(
            &db,
            &format!("DELETE FROM trace_object WHERE oid = '{corrupt_oid}'"),
        )
        .await;
        let tag_payload =
            b"object abc\ntype commit\ntag sample\ntagger Test <t@example.test> 0 +0000\n\ntag\n";
        let tag_oid =
            traces_typed_test_ops::historical_oid("sha1", "tag", tag_payload).expect("tag oid");
        traces_typed_test_ops::put_historical(&store, &stream, "sha1", &tag_oid, tag_payload)
            .await
            .expect("tag bytes");
        remember(&db, &stream, &tag_oid, true).await;
        sample(&db).await;
        traces_typed_test_ops::begin(&db, "maint-offline-tag")
            .await
            .expect("begin tag");
        let tag =
            traces_typed_test_ops::import(&db, &store, &open_limits(i64::MAX, i64::MAX), deadline)
                .await
                .expect("tag stop");
        assert_eq!(tag.committed_objects, 0, "{tag:?}");
        assert_eq!(tag.stop, Some(ImportStop::Tag));
        assert_eq!(typed_count(&db).await, 129);
        assert_eq!(cursor_count(&db).await, 129);

        legacy_again(&db).await;
        exec(
            &db,
            &format!("DELETE FROM trace_object WHERE oid = '{tag_oid}'"),
        )
        .await;
        let missing_oid =
            traces_typed_test_ops::historical_oid("sha1", "blob", b"absent-body").expect("oid");
        remember(&db, &stream, &missing_oid, true).await;
        sample(&db).await;
        traces_typed_test_ops::begin(&db, "maint-offline-missing")
            .await
            .expect("begin missing");
        let missing =
            traces_typed_test_ops::import(&db, &store, &open_limits(i64::MAX, i64::MAX), deadline)
                .await
                .expect("missing stop");
        assert_eq!(missing.committed_objects, 0, "{missing:?}");
        assert_eq!(missing.stop, Some(ImportStop::MissingObject));
        assert_eq!(typed_count(&db).await, 129);
        assert_eq!(cursor_count(&db).await, 129);
        let rendered = format!("{missing:?}");
        assert!(!rendered.contains("postgres://"), "{rendered}");
        legacy_again(&db).await;
        exec(
            &db,
            &format!("DELETE FROM trace_object WHERE oid = '{missing_oid}'"),
        )
        .await;
        assert_eq!(membership(&db).await, original);

        db.close().await.expect("close database");
        drop(guard);
    }

    #[tokio::test]
    async fn trace_typed_import_capacity_pause() {
        let (guard, db) = TracesDb::migrated().await;
        traces_typed_test_ops::prepare_indexes(&db)
            .await
            .expect("indexes");
        let stream = ensure_stream(&db).await;
        let store = traces_typed_test_ops::mock_objects();
        put_member(&db, &store, &stream, "blob", b"capacity-body", true).await;
        let original = membership(&db).await;
        let begun = traces_typed_test_ops::begin(&db, "maint-capacity")
            .await
            .expect("begin");
        assert_eq!(begun.state, "importing");
        let limits = ImportCapacityLimits {
            wal_increment_limit: i64::MAX,
            archive_delay_limit: i64::MAX,
            data_probe_id: "probe-capacity-missing".to_owned(),
            data_free_floor: 0,
            sample_max_age_seconds: i64::MAX,
            orphan_threshold: i64::MAX,
        };
        let paused = traces_typed_test_ops::import(
            &db,
            &store,
            &limits,
            Instant::now() + Duration::from_secs(60),
        )
        .await
        .expect("capacity pause");
        assert_eq!(paused.committed_objects, 0, "{paused:?}");
        assert_eq!(
            paused.stop,
            Some(ImportStop::Capacity(ImportPageStop::ProbeFailed))
        );
        assert_eq!(typed_count(&db).await, 0);
        assert_eq!(cursor_count(&db).await, 0);
        assert_eq!(membership(&db).await, original);
        let rendered = format!("{paused:?}");
        assert!(!rendered.contains("postgres://"), "{rendered}");
        db.close().await.expect("close database");
        drop(guard);
    }

    async fn storage_state(db: &DatabaseConnection) -> String {
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT state AS v FROM trace_storage_state".to_owned(),
            ))
            .await
            .expect("state")
            .expect("state row");
        row.try_get("", "v").expect("state")
    }

    #[tokio::test]
    async fn trace_typed_verify_history() {
        let (guard, db) = TracesDb::migrated().await;
        traces_typed_test_ops::prepare_indexes(&db)
            .await
            .expect("indexes");
        let stream = ensure_stream(&db).await;
        let store = traces_typed_test_ops::mock_objects();
        let commit = put_member(&db, &store, &stream, "commit", b"commit-body\n", true).await;
        let tree = put_member(&db, &store, &stream, "tree", b"tree-body", true).await;
        for index in 0..127 {
            let payload = format!("blob-{index:04}");
            put_member(&db, &store, &stream, "blob", payload.as_bytes(), true).await;
        }
        put_member(&db, &store, &stream, "blob", b"hidden-body", false).await;
        let original = membership(&db).await;
        sample(&db).await;
        let begun = traces_typed_test_ops::begin(&db, "maint-verify")
            .await
            .expect("begin");
        assert_eq!(begun.state, "importing");
        assert_eq!(begun.visible_count, 129);
        let deadline = Instant::now() + Duration::from_secs(180);
        let imported =
            traces_typed_test_ops::import(&db, &store, &open_limits(i64::MAX, i64::MAX), deadline)
                .await
                .expect("import");
        assert_eq!(imported.stop, None, "{imported:?}");
        assert_eq!(imported.committed_objects, 129);
        assert_eq!(typed_count(&db).await, 129);
        let verified = traces_typed_test_ops::verify(&db, &store, false, deadline)
            .await
            .expect("verify");
        assert_eq!(verified.visible_count, 129);
        assert_eq!(verified.visible_watermark, begun.visible_watermark);
        assert!(!verified.read_only);
        assert_eq!(storage_state(&db).await, "importing");
        assert_eq!(membership(&db).await, original);
        assert_eq!(
            count(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM trace_git_object \
                     WHERE oid = '{commit}' AND object_type = 'commit' \
                     AND raw_bytes = convert_to('commit-body\n', 'UTF8')"
                ),
            )
            .await,
            1
        );
        assert_eq!(
            count(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM trace_git_object \
                     WHERE oid = '{tree}' AND object_type = 'tree' \
                     AND raw_bytes = convert_to('tree-body', 'UTF8')"
                ),
            )
            .await,
            1
        );
        let readonly = traces_typed_test_ops::verify(&db, &store, true, deadline)
            .await
            .expect("read-only");
        assert!(readonly.read_only);
        assert_eq!(readonly.visible_count, 129);
        assert_eq!(storage_state(&db).await, "importing");
        assert_eq!(membership(&db).await, original);

        legacy_again(&db).await;
        let good = b"same-len-a";
        let wrong = b"same-len-b";
        assert_eq!(good.len(), wrong.len());
        let oid = traces_typed_test_ops::historical_oid("sha1", "blob", good).expect("oid");
        traces_typed_test_ops::put_historical(&store, &stream, "sha1", &oid, wrong)
            .await
            .expect("put wrong body");
        remember(&db, &stream, &oid, true).await;
        exec(
            &db,
            &format!(
                "INSERT INTO trace_git_object \
                     (stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes) \
                 VALUES ('{stream}', 'sha1', '{oid}', 'blob', {}, NULL)",
                good.len()
            ),
        )
        .await;
        let begun_bad = traces_typed_test_ops::begin(&db, "maint-verify-bad")
            .await
            .expect("begin bad");
        assert_eq!(begun_bad.state, "importing");
        assert_eq!(begun_bad.visible_count, 130);
        let failed = traces_typed_test_ops::verify(&db, &store, false, deadline)
            .await
            .expect_err("same-length wrong blob");
        let failed_text = failed.to_string();
        assert!(
            failed_text.contains("object identity failed"),
            "{failed_text}"
        );
        assert!(!failed_text.contains("postgres://"), "{failed_text}");
        assert_eq!(storage_state(&db).await, "importing");
        let failed_ro = traces_typed_test_ops::verify(&db, &store, true, deadline)
            .await
            .expect_err("read-only same-length wrong blob");
        assert!(failed_ro.to_string().contains("object identity failed"));
        assert_eq!(storage_state(&db).await, "importing");
        assert_eq!(typed_count(&db).await, 130);

        db.close().await.expect("close database");
        drop(guard);
    }

    #[tokio::test]
    async fn trace_typed_ready_gate() {
        let (guard, db) = TracesDb::migrated().await;
        traces_typed_test_ops::prepare_indexes(&db)
            .await
            .expect("indexes");
        let store = traces_typed_test_ops::mock_objects();
        let deadline = Instant::now() + Duration::from_secs(180);
        let early = traces_typed_test_ops::ready(&db, &store, deadline)
            .await
            .expect_err("legacy ready");
        let early_text = early.to_string();
        assert!(
            early_text.contains("storage state is not importing"),
            "{early_text}"
        );
        assert!(!early_text.contains("postgres://"), "{early_text}");
        assert_eq!(storage_state(&db).await, "legacy");

        let stream = ensure_stream(&db).await;
        let commit = put_member(&db, &store, &stream, "commit", b"ready-commit\n", true).await;
        let blob = put_member(&db, &store, &stream, "blob", b"ready-blob", true).await;
        put_member(&db, &store, &stream, "blob", b"ready-hidden", false).await;
        let original = membership(&db).await;
        sample(&db).await;
        let begun = traces_typed_test_ops::begin(&db, "maint-ready")
            .await
            .expect("begin");
        assert_eq!(begun.state, "importing");
        assert_eq!(begun.visible_count, 2);
        let imported =
            traces_typed_test_ops::import(&db, &store, &open_limits(i64::MAX, i64::MAX), deadline)
                .await
                .expect("import");
        assert_eq!(imported.stop, None, "{imported:?}");
        assert_eq!(imported.committed_objects, 2);
        let compared = traces_typed_test_ops::verify(&db, &store, true, deadline)
            .await
            .expect("compare");
        assert_eq!(storage_state(&db).await, "importing");
        let ready = traces_typed_test_ops::ready(&db, &store, deadline)
            .await
            .expect("ready");
        assert_eq!(ready.state, "ready");
        assert_eq!(ready.journal_watermark, begun.journal_watermark);
        assert_eq!(ready.journal_count, begun.journal_count);
        assert_eq!(ready.visible_watermark, compared.visible_watermark);
        assert_eq!(ready.visible_count, compared.visible_count);
        assert_eq!(ready.visible_count, begun.visible_count);
        assert_eq!(storage_state(&db).await, "ready");
        assert_eq!(membership(&db).await, original);
        assert_eq!(typed_count(&db).await, 2);
        assert_eq!(
            count(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM trace_git_object \
                     WHERE oid = '{commit}' AND object_type = 'commit' \
                     AND raw_bytes = convert_to('ready-commit\n', 'UTF8')"
                ),
            )
            .await,
            1
        );
        assert_eq!(
            count(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM trace_git_object \
                     WHERE oid = '{blob}' AND object_type = 'blob' AND raw_bytes IS NULL \
                     AND size_bytes = {}",
                    b"ready-blob".len()
                ),
            )
            .await,
            1
        );
        let rejected = traces_typed_test_ops::verify(&db, &store, false, deadline)
            .await
            .expect_err("non-read-only on ready");
        let rejected_text = rejected.to_string();
        assert!(
            rejected_text.contains("non-read-only verify rejects this storage state"),
            "{rejected_text}"
        );
        assert!(!rejected_text.contains("postgres://"), "{rejected_text}");
        assert_eq!(storage_state(&db).await, "ready");
        let readonly = traces_typed_test_ops::verify(&db, &store, true, deadline)
            .await
            .expect("read-only on ready");
        assert!(readonly.read_only);
        assert_eq!(readonly.visible_count, 2);
        assert_eq!(readonly.visible_watermark, ready.visible_watermark);
        assert_eq!(storage_state(&db).await, "ready");
        let second = traces_typed_test_ops::ready(&db, &store, deadline)
            .await
            .expect_err("second ready");
        assert!(
            second
                .to_string()
                .contains("non-read-only verify rejects this storage state"),
            "{second}"
        );
        assert_eq!(storage_state(&db).await, "ready");

        db.close().await.expect("close database");
        drop(guard);
    }
}

#[tokio::test]
async fn traces_snapshot_schema() {
    let (guard, db) = traces_db::TracesDb::migrated().await;
    let stream = published_stream(&db).await;
    let other = published_stream(&db).await;
    let checkpoint = Uuid::new_v4();
    let session = Uuid::new_v4();
    let update = Uuid::new_v4();
    db.execute_unprepared(&format!(
        "INSERT INTO trace_snapshot_head(stream_id,generation) VALUES ('{stream}',1);
         INSERT INTO trace_checkpoint(id,stream_id,checkpoint_key,original_tree) VALUES ('{checkpoint}','{stream}','aa01','abc');
         INSERT INTO trace_snapshot_session VALUES ('{stream}','key','{session}');
         INSERT INTO trace_ref_update(id,stream_id,ref_sequence,idempotency_key,new_tip,state,attempt_count)
           VALUES ('{update}','{stream}',1,'test','abc','indexed',1);"
    )).await.unwrap();
    let insert = |id: &str| {
        format!(
        "INSERT INTO trace_snapshot(stream_id,generation,checkpoint_id,first_seq,session_id,agent_kind,redacted,status)
         VALUES ('{id}',1,'{checkpoint}',1,'{session}','example',false,'missing')"
    )
    };
    db.execute_unprepared(&insert(&stream)).await.unwrap();
    assert!(db.execute_unprepared(&insert(&other)).await.is_err());
    assert!(db.execute_unprepared(&insert(&stream)).await.is_err());
    db.execute_unprepared(&format!(
        "INSERT INTO trace_snapshot_part VALUES
          ('{stream}',1,'{checkpoint}',0,repeat('a',40),0,5),
          ('{stream}',1,'{checkpoint}',1,repeat('a',40),5,10)"
    ))
    .await
    .unwrap();
    mega2_core::traces_migration_ops::apply_migrations(&db, false)
        .await
        .unwrap();
    let count = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT count(*) AS n FROM trace_snapshot_part".to_string(),
        ))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(count.try_get::<i64>("", "n").unwrap(), 2);
    for state in ["importing", "ready", "active"] {
        db.execute_unprepared(&format!("UPDATE trace_storage_state SET state='{state}'"))
            .await
            .unwrap();
        assert!(
            db.execute_unprepared("DELETE FROM trace_snapshot_part")
                .await
                .is_err()
        );
    }
    db.close().await.unwrap();
    drop(guard);
}
