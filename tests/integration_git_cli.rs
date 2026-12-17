// Process-level black-box Git CLI integration tests (IT-03 / IT-10 / IT-12).
//
// Starts a real `service http` via `CARGO_BIN_EXE_mega2`, drives the fixed
// compose `git-cli` runner over HTTP smart protocol, and asserts clone→push→
// re-clone working-tree round-trips with per-case DB/port/workdir isolation.
// Monorepo product rules (`docs/monorepo.md`): only public branch is `main`;
// client branch pushes land on `refs/cl/*` (no new public heads); Git-client
// tag push is rejected (tags via Web `/tags` API only).
// IT-10 adds auth-boundary cases (`integration_git_cli_auth_*`).
// IT-12 adds failpath cases (`integration_git_cli_failpath_*`).
// Credential injection lives in `common/git_cli.rs` (shared via `#[path]` with
// the `integration_git_lfs` / `integration_git_ssh` targets since GM-05/GM-06).
// This target does not modify `integration_vault.rs`.

mod common;
#[path = "common/git_cli.rs"]
mod git_cli;

#[path = "common/snowflake.rs"]
pub mod snowflake;

use std::{
    collections::BTreeMap,
    fs,
    io::{Read, Write},
    path::{Path, PathBuf},
    process::{Child, Command, ExitStatus, Stdio},
    sync::atomic::{AtomicUsize, Ordering},
    thread::{self, sleep},
    time::{Duration, Instant},
};

use sea_orm::{ConnectionTrait, Database, DatabaseBackend, Statement};
use sha2::Digest;
use tempfile::TempDir;

const DEFAULT_POSTGRES_URL: &str = "postgres://mega2:mega2_test_password@127.0.0.1:15432/mega2";

static CASE_COUNTER: AtomicUsize = AtomicUsize::new(0);

const ZERO_SHA1: &str = "0000000000000000000000000000000000000000";

struct TestDatabase {
    admin_url: String,
    db_name: String,
    db_url: String,
}

impl TestDatabase {
    fn create() -> Self {
        let admin_url = integration_postgres_url();
        let db_name = format!(
            "mega2_git_{}_{}",
            std::process::id(),
            uuid::Uuid::new_v4().simple()
        );
        let db_url = database_url_for_name(&admin_url, &db_name);

        with_runtime(async {
            let db = Database::connect(admin_url.as_str()).await.unwrap_or_else(|_| {
                panic!(
                    "integration PostgreSQL is not available; run `docker compose -p mega2-it -f docker/docker-compose.test.yml up -d --wait` first"
                )
            });
            execute_postgres(&db, format!("CREATE DATABASE {db_name}")).await;
        });

        Self {
            admin_url,
            db_name,
            db_url,
        }
    }
}

impl Drop for TestDatabase {
    fn drop(&mut self) {
        let admin_url = self.admin_url.clone();
        let db_name = self.db_name.clone();
        with_runtime(async move {
            let Ok(db) = Database::connect(admin_url.as_str()).await else {
                return;
            };
            let terminate_sql = format!(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{db_name}'"
            );
            let _ = db
                .execute_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    terminate_sql,
                ))
                .await;
            let _ = db
                .execute_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    format!("DROP DATABASE IF EXISTS {db_name}"),
                ))
                .await;
        });
    }
}

struct GitCliEnv {
    temp_dir: TempDir,
    database: TestDatabase,
    admitted: std::sync::OnceLock<String>,
    full_config_path: PathBuf,
    base_dir: PathBuf,
    cache_dir: PathBuf,
    object_root: PathBuf,
    case_dir: PathBuf,
}

impl GitCliEnv {
    fn new() -> Self {
        Self::with_config_append("")
    }

    fn with_git_anonymous_access(anonymous_access: bool) -> Self {
        Self::with_config_append(&format!("\n[git]\nanonymous_access = {anonymous_access}\n"))
    }

    fn with_config_append(append: &str) -> Self {
        git_cli::require_git_cli_runner();

        let work_root = git_cli::git_cli_workdir();
        fs::create_dir_all(&work_root).unwrap_or_else(|err| {
            panic!("create shared git workdir {}: {err}", work_root.display())
        });

        let case_name = format!(
            "case-{}-{}",
            std::process::id(),
            CASE_COUNTER.fetch_add(1, Ordering::Relaxed)
        );
        let case_dir = work_root.join(&case_name);
        // Case dirs are retained after the test so IT-10 VER can scan
        // `.git/config` under the shared work root; VER/operators wipe the root.
        if case_dir.exists() {
            fs::remove_dir_all(&case_dir).expect("clean stale case dir");
        }
        fs::create_dir_all(&case_dir).expect("create case dir");

        let temp_dir = tempfile::tempdir().expect("temp dir");
        let database = TestDatabase::create();
        let full_config_path = temp_dir.path().join("config.toml");
        let base_dir = temp_dir.path().join("base");
        let cache_dir = temp_dir.path().join("cache");
        let object_root = temp_dir.path().join("objects");

        common::write_full_config_with_append(&full_config_path, append);
        git_cli::write_git_askpass(&case_dir.join("git-askpass.sh"));

        Self {
            temp_dir,
            database,
            admitted: std::sync::OnceLock::new(),
            full_config_path,
            base_dir,
            cache_dir,
            object_root,
            case_dir,
        }
    }

    fn full_config_command(&self) -> Command {
        self.command_with_config(&self.full_config_path)
    }

    fn command_with_config(&self, config_path: &Path) -> Command {
        let mut command = isolated_command(self.temp_dir.path(), &self.base_dir, &self.cache_dir);
        command.arg("--config").arg(config_path);
        command
            .env("MEGA_DATABASE__DB_TYPE", "postgres")
            .env("MEGA_DATABASE__DB_PATH", "")
            .env("MEGA_DATABASE__DB_URL", &self.database.db_url)
            .env("MEGA_DATABASE__MAX_CONNECTION", "4")
            .env("MEGA_DATABASE__MIN_CONNECTION", "1")
            .env("MEGA_DATABASE__ACQUIRE_TIMEOUT", "60")
            .env("MEGA_DATABASE__CONNECT_TIMEOUT", "60")
            .env("MEGA_DATABASE__SQLX_LOGGING", "false")
            .env("MEGA_LOG__PRINT_STD", "false")
            .env("MEGA_LOG__WITH_ANSI", "false")
            .env("MEGA_REDIS__URL", integration_redis_url())
            .env("MEGA_OBJECT_STORAGE__STORAGE_TYPE", "local")
            .env("MEGA_OBJECT_STORAGE__LOCAL__ROOT_DIR", &self.object_root);
        command
    }
}

struct ServiceProcess {
    child: Child,
    reaped: bool,
}

impl ServiceProcess {
    fn spawn(mut command: Command) -> Self {
        let child = command.spawn().expect("spawn mega2 service");
        // Own the Child before the fallible evidence write so Drop reaps on panic.
        let service = Self {
            child,
            reaped: false,
        };
        git_cli::record_service_pid(service.child.id());
        service
    }

    fn wait_until_openapi_ready(
        &mut self,
        port: u16,
        timeout: Duration,
        stdout_path: &Path,
        stderr_path: &Path,
    ) {
        let client = reqwest::blocking::Client::builder()
            .timeout(Duration::from_secs(5))
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .expect("build HTTP readiness client");
        let url = format!("http://127.0.0.1:{port}/api/openapi.json");
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(status) = self.child.try_wait().expect("poll service") {
                self.reaped = true;
                panic!(
                    "service exited before OpenAPI was ready on port {port} (status {status})\nstdout:\n{}\nstderr:\n{}",
                    read_log(stdout_path),
                    read_log(stderr_path),
                );
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                panic!(
                    "service OpenAPI not ready on port {port} within {timeout:?}\nstdout:\n{}\nstderr:\n{}",
                    read_log(stdout_path),
                    read_log(stderr_path),
                );
            }
            if let Ok(response) = client
                .get(&url)
                .timeout(remaining.min(Duration::from_secs(5)))
                .send()
                && response.status() == reqwest::StatusCode::OK
                && Instant::now() <= deadline
            {
                return;
            }
            sleep(
                deadline
                    .saturating_duration_since(Instant::now())
                    .min(Duration::from_millis(200)),
            );
        }
    }

    fn wait_for_exit(&mut self, timeout: Duration) -> Option<ExitStatus> {
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(status) = self.child.try_wait().expect("poll service") {
                self.reaped = true;
                return Some(status);
            }
            if Instant::now() >= deadline {
                return None;
            }
            sleep(Duration::from_millis(200));
        }
    }

    fn shutdown_via_sigint(&mut self, timeout: Duration) -> ExitStatus {
        let pid = self.child.id() as libc::pid_t;
        // SAFETY: SIGINT to a child we own; CLI installs a ctrl-c handler.
        unsafe {
            libc::kill(pid, libc::SIGINT);
        }
        self.wait_for_exit(timeout).unwrap_or_else(|| {
            let _ = self.child.kill();
            let _ = self.child.wait();
            self.reaped = true;
            panic!("service did not exit within {timeout:?} after shutdown signal");
        })
    }

    fn pid(&self) -> u32 {
        self.child.id()
    }

    fn assert_alive(&mut self) {
        if let Some(status) = self.child.try_wait().expect("poll service") {
            panic!("service exited unexpectedly with {status}");
        }
    }
}

impl Drop for ServiceProcess {
    fn drop(&mut self) {
        if !self.reaped {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}

fn boot_service_http(env: &GitCliEnv) -> (ServiceProcess, u16, PathBuf, PathBuf) {
    boot_service_http_with_enforcement(env, None)
}

/// Boot `service http` under an explicit `MEGA_CEDAR__ENFORCEMENT` (UN-16 e2e:
/// the grant/revoke immediate-effect case runs under `enforce`).
fn boot_service_http_with_enforcement(
    env: &GitCliEnv,
    enforcement: Option<&str>,
) -> (ServiceProcess, u16, PathBuf, PathBuf) {
    boot_service_http_with_enforcement_and_session(env, enforcement, None)
}

/// As above, but optionally points the service's browser-session lookup at a
/// stub website (UN-24: privileged API calls now need a real subject).
fn boot_service_http_with_enforcement_and_session(
    env: &GitCliEnv,
    enforcement: Option<&str>,
    session_stub_port: Option<u16>,
) -> (ServiceProcess, u16, PathBuf, PathBuf) {
    boot_service_http_with_env(env, enforcement, session_stub_port, &[])
}

fn boot_service_http_with_env(
    env: &GitCliEnv,
    enforcement: Option<&str>,
    session_stub_port: Option<u16>,
    extra_env: &[(&str, &str)],
) -> (ServiceProcess, u16, PathBuf, PathBuf) {
    env.admitted.get_or_init(|| {
        with_runtime(snowflake::prepare(
            &env.database.db_name,
            &env.database.db_url,
        ))
    });
    let port = reserve_free_port();
    git_cli::record_allocated_port(port);
    let stdout_path = env.temp_dir.path().join("service.out");
    let stderr_path = env.temp_dir.path().join("service.err");

    let mut command = env.full_config_command();
    command.env("MEGA_LOG__PRINT_STD", "true");
    if let Some(enforcement) = enforcement {
        command.env("MEGA_CEDAR__ENFORCEMENT", enforcement);
    }
    if let Some(stub_port) = session_stub_port {
        command.env(
            "MEGA_OAUTH__WEBSITE_API_BASE_URL",
            format!("http://127.0.0.1:{stub_port}"),
        );
    }
    for (key, value) in extra_env {
        command.env(key, value);
    }
    git_cli::apply_mega2_public_http_base_env(&mut command, port);
    command.args([
        "service",
        "http",
        "--host",
        git_cli::service_listen_host(),
        "-p",
        &port.to_string(),
    ]);
    command
        .stdout(Stdio::from(create_log_file(&stdout_path)))
        .stderr(Stdio::from(create_log_file(&stderr_path)));

    let mut service = ServiceProcess::spawn(command);
    service.wait_until_openapi_ready(port, Duration::from_secs(180), &stdout_path, &stderr_path);
    (service, port, stdout_path, stderr_path)
}

/// Cookie value the session stub accepts; its content is irrelevant because the
/// stub answers every request the same way.
const SESSION_COOKIE_VALUE: &str = "it-un16-session";

/// Minimal stand-in for the website's Better Auth `get-session` endpoint.
///
/// `POST /api/v1/cl/{link}/merge` requires an authenticated and authorized
/// subject (BRH-08). The service resolves browser sessions by asking the
/// website; this stub answers with the subject whose CL is being merged.
/// Returns the port it listens on.
fn spawn_website_session_stub(username: &str) -> u16 {
    spawn_website_session_stub_for(&[(SESSION_COOKIE_VALUE, username)])
}

/// Cookie-value → username stub, so one service can be driven as different
/// subjects. UN-19 needs that: the same CL has to be offered to an admin and to
/// a non-admin, and only one of them may merge it.
fn spawn_website_session_stub_for(sessions: &[(&str, &str)]) -> u16 {
    let listener = git_cli::bind_ephemeral_listener();
    let port = listener.local_addr().expect("stub addr").port();
    let sessions: Vec<(String, String)> = sessions
        .iter()
        .map(|(cookie, user)| ((*cookie).to_owned(), (*user).to_owned()))
        .collect();
    thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            // Read just enough to reach the end of the request head.
            let mut buf = [0u8; 4096];
            let read = stream.read(&mut buf).unwrap_or(0);
            let head = String::from_utf8_lossy(&buf[..read]).to_string();

            // Match the cookie *value* exactly rather than by substring, so
            // one session value cannot be mistaken for another that contains it.
            let presented = head
                .lines()
                .find(|line| line.to_ascii_lowercase().starts_with("cookie:"))
                .and_then(|line| line.split_once(':'))
                .map(|(_, value)| value.trim().to_owned())
                .unwrap_or_default();
            let username = presented
                .split(';')
                .filter_map(|pair| pair.trim().split_once('='))
                .find_map(|(_, value)| {
                    sessions
                        .iter()
                        .find(|(cookie, _)| cookie == value)
                        .map(|(_, user)| user.clone())
                });

            let response = match username {
                Some(username) => {
                    let body = format!(
                        r#"{{"session":{{"id":"it-session","userId":"{username}"}},"user":{{"id":"{username}","name":"{username}","email":"{username}@example.invalid"}}}}"#
                    );
                    format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    )
                }
                // An unknown cookie is simply not a session.
                None => "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}".to_owned(),
            };
            let _ = stream.write_all(response.as_bytes());
            let _ = stream.flush();
        }
    });
    port
}

/// Merge a CL through `POST /cl/{link}/merge`, carrying the stub session so
/// the call is authenticated and authorized (BRH-08). Returns the HTTP status code.
fn merge_cl_via_api(port: u16, cl_link: &str) -> u16 {
    merge_cl_via_api_as(port, cl_link, SESSION_COOKIE_VALUE)
}

/// Same call, carrying the cookie that maps to `session_value` in the stub.
fn merge_cl_via_api_as(port: u16, cl_link: &str, session_value: &str) -> u16 {
    let url = format!("http://127.0.0.1:{port}/api/v1/cl/{cl_link}/merge");
    let mut command = Command::new("curl");
    command.args([
        "-sS",
        "-X",
        "POST",
        "-H",
        &format!("Cookie: better-auth.session_token={session_value}"),
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "--max-time",
        "30",
        &url,
    ]);
    let output = command.output().expect("curl merge");
    assert!(
        output.status.success(),
        "curl merge failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8_lossy(&output.stdout)
        .trim()
        .parse()
        .unwrap_or_else(|_| panic!("bad http code from curl merge: {:?}", output.stdout))
}

#[test]
fn integration_git_cli_http_round_trip() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();

    let token = git_cli::resolve_seed_token();
    let fixture_payload = format!(
        "mega2 it-03 fixture pid={} case={}\n",
        std::process::id(),
        env.case_dir.display()
    );
    let fixture_rel = Path::new("it-03-fixture.txt");
    let fixture_host = env.case_dir.join("fixture").join(fixture_rel);
    fs::create_dir_all(fixture_host.parent().expect("fixture parent")).expect("mkdir fixture");
    fs::write(&fixture_host, &fixture_payload).expect("write fixture");

    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);

    // Migrations + access_token table exist only after service bootstrap.
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let clone1 = env.case_dir.join("clone1");
    let clone1_name = "clone1";
    fs::create_dir_all(&clone1).expect("mkdir clone1");

    let output = git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, clone1_name]);
    git_cli::assert_git_success(&output, "initial HTTP clone");

    // init_monorepo seeds a deterministic worktree (converter::init_trees). Assert
    // the complete known fixture set — not just a few markers — so upload-pack
    // corruption of Buck/Cedar files cannot silently become the round-trip baseline.
    let initial_tree = snapshot_workdir(&clone1);
    let expected_initial = expected_init_monorepo_fixture();
    assert_eq!(
        initial_tree, expected_initial,
        "initial HTTP clone must match the complete seeded monorepo fixture byte-for-byte"
    );

    let branch = format!("it-03-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone1_name, "checkout", "-b", &branch],
        ),
        "create branch",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone1_name, "config", "user.name", "IT Git CLI"],
        ),
        "git user.name",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &[
                "-C",
                clone1_name,
                "config",
                "user.email",
                "it-git-cli@example.invalid",
            ],
        ),
        "git user.email",
    );

    fs::copy(&fixture_host, clone1.join(fixture_rel)).expect("copy fixture into clone1");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone1_name, "add", fixture_rel.to_str().unwrap()],
        ),
        "git add fixture",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone1_name, "commit", "-m", "it-03 fixture"],
        ),
        "git commit",
    );

    let fixture_key = path_bytes(fixture_rel);
    let fixture_bytes = fixture_payload.as_bytes().to_vec();

    let pre_push_tree = snapshot_workdir(&clone1);
    assert_eq!(
        pre_push_tree.get(&fixture_key),
        Some(&fixture_bytes),
        "pre-push working tree must contain the preset fixture bytes"
    );

    let before_refs = ls_remote_cl_refs(&env.case_dir, &token, &remote_url);
    let before_heads = ls_remote_refs(&env.case_dir, &token, &remote_url, "refs/heads/*");

    let refspec = format!("HEAD:refs/heads/{branch}");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &[
                "-C",
                clone1_name,
                "-c",
                "pack.window=0",
                "-c",
                "pack.depth=0",
                "push",
                "origin",
                &refspec,
            ],
        ),
        "authenticated HTTP push",
    );

    let after_refs = ls_remote_cl_refs(&env.case_dir, &token, &remote_url);
    let after_heads = ls_remote_refs(&env.case_dir, &token, &remote_url, "refs/heads/*");
    assert_eq!(
        before_heads, after_heads,
        "Monorepo push must not create/alter public refs/heads/* (docs/monorepo.md §1)"
    );
    assert!(
        !after_heads
            .iter()
            .any(|r| r == &format!("refs/heads/{branch}")),
        "public branch refs/heads/{branch} must not exist after Monorepo CL push",
        branch = branch
    );
    let cl_ref = after_refs
        .into_iter()
        .find(|r| !before_refs.contains(r))
        .unwrap_or_else(|| panic!("expected a new refs/cl/* after branch push"));

    let clone2_name = "clone2";
    let clone2 = env.case_dir.join(clone2_name);
    // Post-push default-tip clone must still succeed (upload-pack advertisement).
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["clone", &remote_url, "clone2-default"],
        ),
        "post-push HTTP re-clone of default tip",
    );
    let default_tip_tree = snapshot_workdir(&env.case_dir.join("clone2-default"));
    assert_eq!(
        default_tip_tree, initial_tree,
        "post-push default tip must remain the seeded monorepo tree (unchanged by branch push)"
    );
    assert!(
        !default_tip_tree.contains_key(&fixture_key),
        "default tip must not yet contain the branch-only fixture (lives on refs/cl/*)"
    );
    // Monorepo branch push lands on refs/cl/*; directed fetch of that tip is how
    // we recover the pushed tree (same pattern as scripts/git_protocol_smoke.sh LFS).
    fs::create_dir_all(&clone2).expect("mkdir clone2");
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["-C", clone2_name, "init"]),
        "init verify worktree",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone2_name, "remote", "add", "origin", &remote_url],
        ),
        "add origin for CL tip fetch",
    );
    let fetch_refspec = format!("{cl_ref}:refs/heads/verify");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone2_name, "fetch", "origin", &fetch_refspec],
        ),
        "fetch pushed CL tip",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone2_name, "checkout", "verify"],
        ),
        "checkout pushed CL tip",
    );

    let post_clone_tree = snapshot_workdir(&clone2);
    assert_eq!(
        post_clone_tree.get(&fixture_key),
        Some(&fixture_bytes),
        "HTTP clone of self-built remote tip must match preset fixture bytes"
    );
    assert_eq!(
        post_clone_tree, pre_push_tree,
        "re-clone working tree must match the pre-push working tree byte-for-byte"
    );

    // Remote URL for the fetch must remain credential-free.
    let remote_get = git_cli::git_cli(
        &env.case_dir,
        &token,
        &["-C", clone2_name, "remote", "get-url", "origin"],
    );
    git_cli::assert_git_success(&remote_get, "remote get-url");
    let remote_printed = String::from_utf8_lossy(&remote_get.stdout);
    assert!(
        !remote_printed.contains(&token),
        "token must not appear in remote URL: {remote_printed}"
    );
    assert!(
        remote_printed.contains(&format!("{}:{port}/", git_cli::mega2_reachable_host())),
        "unexpected remote URL: {remote_printed}"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );

    eprintln!(
        "integration_git_cli ok; mega2 binary={}",
        env!("CARGO_BIN_EXE_mega2")
    );
}

/// Host-side git for TP-14 e2e. The compose git-cli runner reaches the host via
/// `host.docker.internal`; on this Linux bridge that path can be firewalled.
/// The product assertions (clone /project/foo, parent merge, pull) are the same.
fn descendant_host_git(env: &GitCliEnv, token: &str, git_args: &[&str]) -> std::process::Output {
    git_cli::write_git_askpass(&env.case_dir.join("git-askpass.sh"));
    let isolated_home = env.case_dir.join("git-home");
    fs::create_dir_all(&isolated_home).expect("git home");
    let null_config = PathBuf::from("/dev/null");
    let mut command = Command::new("git");
    command
        .current_dir(&env.case_dir)
        .env_remove("GIT_DIR")
        .env_remove("GIT_WORK_TREE")
        .env("HOME", &isolated_home)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", &null_config)
        .env("GIT_CONFIG_SYSTEM", &null_config)
        .env(git_cli::GIT_ASKPASS_ENV, token)
        .env("GIT_ASKPASS", env.case_dir.join("git-askpass.sh"))
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_CONFIG_COUNT", "3")
        .env("GIT_CONFIG_KEY_0", "credential.username")
        .env("GIT_CONFIG_VALUE_0", git_cli::DEFAULT_GIT_AUTH_USER)
        .env("GIT_CONFIG_KEY_1", "credential.helper")
        .env("GIT_CONFIG_VALUE_1", "")
        .env("GIT_CONFIG_KEY_2", "core.autocrlf")
        .env("GIT_CONFIG_VALUE_2", "false")
        .args(git_args);
    let output = command.output().expect("host git");
    git_cli::assert_git_success(&output, &format!("git {}", git_args.join(" ")));
    output
}

#[test]
fn integration_git_cli_descendant_ref_continuation_after_parent_merge() {
    // TP-14: clone /project/foo, local commit, merge at /project, then pull.
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let session_stub_port = spawn_website_session_stub(git_cli::DEFAULT_GIT_AUTH_USER);
    let (mut service, port, _stdout_path, stderr_path) =
        boot_service_http_with_enforcement_and_session(&env, None, Some(session_stub_port));
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let root_url = git_cli::mega2_host_http_url(port, "/");
    descendant_host_git(&env, &token, &["clone", &root_url, "seed"]);
    for (key, value) in [
        ("user.name", "IT Git CLI"),
        ("user.email", "it-git-cli@example.invalid"),
    ] {
        descendant_host_git(&env, &token, &["-C", "seed", "config", key, value]);
    }
    let seed = env.case_dir.join("seed");
    fs::create_dir_all(seed.join("project/foo")).expect("mkdir project/foo");
    fs::write(seed.join("project/foo/from-a.txt"), b"a-base\n").expect("write foo file");
    descendant_host_git(
        &env,
        &token,
        &["-C", "seed", "add", "project/foo/from-a.txt"],
    );
    descendant_host_git(
        &env,
        &token,
        &["-C", "seed", "commit", "-m", "tp14 seed project/foo"],
    );
    descendant_host_git(
        &env,
        &token,
        &[
            "-C",
            "seed",
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            "HEAD:refs/heads/tp14-seed",
        ],
    );
    let seed_cl = latest_cl_link_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER);
    assert_eq!(
        merge_cl_via_api(port, &seed_cl),
        200,
        "seed merge must succeed; stderr:\n{}",
        read_log(&stderr_path)
    );

    let foo_url = git_cli::mega2_host_http_url(port, "/project/foo");
    descendant_host_git(&env, &token, &["clone", &foo_url, "clone-foo"]);
    descendant_host_git(
        &env,
        &token,
        &["-C", "clone-foo", "config", "user.name", "IT Git CLI"],
    );
    descendant_host_git(
        &env,
        &token,
        &[
            "-C",
            "clone-foo",
            "config",
            "user.email",
            "it-git-cli@example.invalid",
        ],
    );
    fs::write(
        env.case_dir.join("clone-foo").join("local.txt"),
        b"a-local\n",
    )
    .expect("write local commit");
    descendant_host_git(&env, &token, &["-C", "clone-foo", "add", "local.txt"]);
    descendant_host_git(
        &env,
        &token,
        &["-C", "clone-foo", "commit", "-m", "tp14 local on foo"],
    );

    let project_url = git_cli::mega2_host_http_url(port, "/project");
    descendant_host_git(&env, &token, &["clone", &project_url, "clone-project"]);
    descendant_host_git(
        &env,
        &token,
        &["-C", "clone-project", "config", "user.name", "IT Git CLI"],
    );
    descendant_host_git(
        &env,
        &token,
        &[
            "-C",
            "clone-project",
            "config",
            "user.email",
            "it-git-cli@example.invalid",
        ],
    );
    fs::write(
        env.case_dir.join("clone-project").join("from-b.txt"),
        b"b-sibling\n",
    )
    .expect("write sibling");
    descendant_host_git(&env, &token, &["-C", "clone-project", "add", "from-b.txt"]);
    descendant_host_git(
        &env,
        &token,
        &["-C", "clone-project", "commit", "-m", "tp14 parent push"],
    );
    descendant_host_git(
        &env,
        &token,
        &[
            "-C",
            "clone-project",
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            "HEAD:refs/heads/tp14-parent",
        ],
    );
    let parent_cl = latest_cl_link_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER);
    assert_eq!(
        merge_cl_via_api(port, &parent_cl),
        200,
        "parent merge must succeed; stderr:\n{}",
        read_log(&stderr_path)
    );

    let foo_row = ref_commit_tree(&env.database.db_url, "/project/foo", "refs/heads/main");
    assert!(
        foo_row.is_some(),
        "main@/project/foo must survive parent merge"
    );

    descendant_host_git(
        &env,
        &token,
        &["-C", "clone-foo", "pull", "--no-rebase", "origin", "main"],
    );
    descendant_host_git(
        &env,
        &token,
        &[
            "-C",
            "clone-foo",
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            "HEAD:refs/heads/tp14-continue",
        ],
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_http_pull_cl_ref_round_trip() {
    // ADR-GM-02 / plan-20260803 GM-02: literal `git pull` of refs/cl/* must
    // update a dedicated local branch to the sender tree; default main stays seed.
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let case_id = format!(
        "gm02-{}-{}",
        std::process::id(),
        CASE_COUNTER.fetch_add(1, Ordering::Relaxed)
    );
    let fixture_payload = format!(
        "mega2 gm-02 pull fixture pid={} case={}\n",
        std::process::id(),
        env.case_dir.display()
    );
    let fixture_rel = Path::new("gm-02-pull-fixture.txt");
    let fixture_host = env.case_dir.join("fixture").join(fixture_rel);
    fs::create_dir_all(fixture_host.parent().expect("fixture parent")).expect("mkdir fixture");
    fs::write(&fixture_host, &fixture_payload).expect("write fixture");

    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let sender_name = "pull-sender";
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, sender_name]),
        "clone sender worktree",
    );
    let sender = env.case_dir.join(sender_name);
    let seed_tree = snapshot_workdir(&sender);
    let expected_seed = expected_init_monorepo_fixture();
    assert_eq!(
        seed_tree, expected_seed,
        "sender clone must match seeded monorepo fixture before pull case mutates a CL tip"
    );

    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", sender_name, "checkout", "-b", &case_id],
        ),
        "create sender branch",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", sender_name, "config", "user.name", "IT Git CLI"],
        ),
        "git user.name",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &[
                "-C",
                sender_name,
                "config",
                "user.email",
                "it-git-cli@example.invalid",
            ],
        ),
        "git user.email",
    );
    fs::copy(&fixture_host, sender.join(fixture_rel)).expect("copy fixture into sender");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", sender_name, "add", fixture_rel.to_str().unwrap()],
        ),
        "git add pull fixture",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", sender_name, "commit", "-m", "gm-02 pull fixture"],
        ),
        "git commit pull fixture",
    );
    let sender_tree = snapshot_workdir(&sender);
    let fixture_key = path_bytes(fixture_rel);
    let fixture_bytes = fixture_payload.as_bytes().to_vec();
    assert_eq!(
        sender_tree.get(&fixture_key),
        Some(&fixture_bytes),
        "sender tree must contain the pull fixture bytes"
    );

    let before_cl = ls_remote_cl_refs(&env.case_dir, &token, &remote_url);
    let refspec = format!("HEAD:refs/heads/{case_id}");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &[
                "-C",
                sender_name,
                "-c",
                "pack.window=0",
                "-c",
                "pack.depth=0",
                "push",
                "origin",
                &refspec,
            ],
        ),
        "push sender tip to create refs/cl/*",
    );
    let after_cl = ls_remote_cl_refs(&env.case_dir, &token, &remote_url);
    let cl_ref = after_cl
        .into_iter()
        .find(|r| !before_cl.contains(r))
        .unwrap_or_else(|| panic!("expected new refs/cl/* after push for case {case_id}"));
    assert!(
        cl_ref.starts_with("refs/cl/"),
        "expected refs/cl/* tip, got {cl_ref}"
    );

    let puller_name = "pull-receiver";
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, puller_name]),
        "clone default tip for literal pull",
    );
    let puller = env.case_dir.join(puller_name);
    let puller_main_before = snapshot_workdir(&puller);
    assert_eq!(
        puller_main_before, expected_seed,
        "pull receiver default main must equal seed tree before literal pull"
    );

    let local_branch = format!("pulled-{case_id}");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", puller_name, "checkout", "-b", &local_branch],
        ),
        "create local branch for literal pull",
    );
    // Literal `git pull origin <refs/cl/…>` (ADR-GM-02). Not fetch+checkout.
    // Force protocol v0: v2 ref-prefix from default heads-only remote.fetch can
    // omit refs/cl/* and yield HTTP 400 / "expected 'acknowledgments'".
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &[
                "-C",
                puller_name,
                "-c",
                "protocol.version=0",
                "pull",
                "--ff-only",
                "origin",
                &cl_ref,
            ],
        ),
        "literal git pull of refs/cl tip into local branch",
    );

    let pulled_tree = snapshot_workdir(&puller);
    assert_eq!(
        pulled_tree.get(&fixture_key),
        Some(&fixture_bytes),
        "literal pull worktree must contain sender fixture bytes"
    );
    assert_eq!(
        pulled_tree, sender_tree,
        "literal pull worktree must match sender snapshot byte-for-byte"
    );

    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", puller_name, "checkout", "main"],
        ),
        "return to default main after pull",
    );
    let puller_main_after = snapshot_workdir(&puller);
    assert_eq!(
        puller_main_after, expected_seed,
        "default main must remain the seed tree after literal CL pull"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_auth_anonymous_disabled_rejects_clone() {
    // plan-20260803 GM-03: per-case `[git] anonymous_access = false` must reject
    // unauthenticated clone while the same service still accepts token clone.
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::with_git_anonymous_access(false);
    let config_text = fs::read_to_string(&env.full_config_path).expect("read per-case config");
    assert!(
        config_text.contains("[git]"),
        "per-case config must contain [git] override:\n{config_text}"
    );
    assert!(
        config_text
            .lines()
            .any(|l| l.trim() == "anonymous_access = false"),
        "per-case config must set anonymous_access = false:\n{config_text}"
    );

    let token = git_cli::resolve_seed_token();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let anon_clone = git_cli::git_cli_no_auth(
        &env.case_dir,
        &["clone", &remote_url, "anon-disabled-clone"],
    );
    assert!(
        !anon_clone.status.success(),
        "anonymous clone must fail when anonymous_access=false; status={:?}\nstdout:\n{}\nstderr:\n{}",
        anon_clone.status,
        String::from_utf8_lossy(&anon_clone.stdout),
        String::from_utf8_lossy(&anon_clone.stderr)
    );
    let anon_err = format!(
        "{}{}",
        String::from_utf8_lossy(&anon_clone.stdout),
        String::from_utf8_lossy(&anon_clone.stderr)
    )
    .to_ascii_lowercase();
    assert!(
        anon_err.contains("authentication")
            || anon_err.contains("401")
            || anon_err.contains("unauthorized")
            || anon_err.contains("auth"),
        "anonymous failure must look like an auth rejection, got:\n{anon_err}"
    );

    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["clone", &remote_url, "token-enabled-clone"],
        ),
        "token clone must succeed on same service with anonymous_access=false",
    );
    let token_tree = snapshot_workdir(&env.case_dir.join("token-enabled-clone"));
    assert_eq!(
        token_tree,
        expected_init_monorepo_fixture(),
        "authenticated clone must still receive the seeded monorepo tree"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_http_rejects_git_client_tag_push() {
    // docs/monorepo.md §2 — Monorepo tags are Web/API only.
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let clone_name = "tag-reject-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, clone_name]),
        "clone before tag reject",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "config", "user.name", "IT Git CLI"],
        ),
        "git user.name",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &[
                "-C",
                clone_name,
                "config",
                "user.email",
                "it-git-cli@example.invalid",
            ],
        ),
        "git user.email",
    );

    let tag = format!("it-tag-reject-{}", std::process::id());
    let tag_file = format!("{tag}.txt");
    fs::write(
        env.case_dir.join(clone_name).join(&tag_file),
        b"tag reject\n",
    )
    .expect("write tag fixture");
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["-C", clone_name, "add", &tag_file]),
        "git add tag fixture",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "commit", "-m", "tag reject fixture"],
        ),
        "git commit tag fixture",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["-C", clone_name, "tag", &tag]),
        "git tag local",
    );

    let push = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &format!("refs/tags/{tag}"),
        ],
    );
    let combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&push.stdout),
        String::from_utf8_lossy(&push.stderr)
    );
    assert!(
        !push.status.success(),
        "Monorepo must reject Git-client tag push; status={:?}\n{combined}",
        push.status
    );
    assert!(
        combined.contains("tag pushes are not supported"),
        "tag-only ng must happen before persist; got:\n{combined}"
    );
    let remote_tags = ls_remote_refs(
        &env.case_dir,
        &token,
        &remote_url,
        &format!("refs/tags/{tag}"),
    );
    assert!(
        remote_tags.is_empty(),
        "rejected tag push must not leave refs/tags/{tag} on remote: {remote_tags:?}",
        tag = tag,
        remote_tags = remote_tags
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_http_packless_missing_commit_is_ng() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let missing = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let ref_name = format!("refs/heads/fc08-missing-{}", std::process::id());
    let report = post_packless_receive_pack(port, &token, ZERO_SHA1, missing, &ref_name);
    assert!(
        report.contains("target object") && report.contains(missing),
        "pack-less missing commit must ng with target-object reason; got:\n{report}"
    );
    assert!(
        cl_rows_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER).is_empty(),
        "pack-less missing commit must not persist a CL"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_http_packless_existing_commit_skips_unpack() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let head = git_stdout(&env.case_dir, &token, &["ls-remote", &remote_url, "HEAD"])
        .split_whitespace()
        .next()
        .unwrap_or_else(|| panic!("ls-remote HEAD produced no sha"))
        .to_string();
    let ref_name = format!("refs/heads/fc08-packless-{}", std::process::id());
    let report = post_packless_receive_pack(port, &token, ZERO_SHA1, &head, &ref_name);
    assert!(
        report.contains("unpack ok") && report.contains(&format!("ok {ref_name}")),
        "pack-less existing commit must skip unpack and report ok; got:\n{report}"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_auth_push_without_token_returns_401_challenge() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);

    // Challenge probe: no Authorization header → 401 + WWW-Authenticate.
    let headers = git_cli::probe_receive_pack_challenge(port);
    assert!(
        headers.lines().next().is_some_and(|l| l.contains("401")),
        "expected HTTP 401 for unauthenticated receive-pack info/refs, got:\n{headers}"
    );
    assert!(
        headers.to_ascii_lowercase().contains("www-authenticate:"),
        "expected WWW-Authenticate challenge header, got:\n{headers}"
    );

    // Real client path: anonymous clone (upload-pack) then unauthenticated push fails.
    let remote_url = git_cli::mega2_http_repo_url(port);
    let clone_name = "auth-unauthed-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli_no_auth(&env.case_dir, &["clone", &remote_url, clone_name]),
        "anonymous HTTP clone before unauthenticated push",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_no_auth(
            &env.case_dir,
            &["-C", clone_name, "config", "user.name", "IT Auth"],
        ),
        "user.name",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_no_auth(
            &env.case_dir,
            &[
                "-C",
                clone_name,
                "config",
                "user.email",
                "it-auth@example.invalid",
            ],
        ),
        "user.email",
    );
    let branch = format!("it-10-unauth-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli_no_auth(
            &env.case_dir,
            &["-C", clone_name, "checkout", "-b", &branch],
        ),
        "create unauth branch",
    );
    fs::write(
        env.case_dir.join(clone_name).join("it-10-unauth.txt"),
        b"unauthenticated push must fail\n",
    )
    .expect("write unauth file");
    git_cli::assert_git_success(
        &git_cli::git_cli_no_auth(
            &env.case_dir,
            &["-C", clone_name, "add", "it-10-unauth.txt"],
        ),
        "git add",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_no_auth(
            &env.case_dir,
            &["-C", clone_name, "commit", "-m", "it-10 unauth"],
        ),
        "git commit",
    );

    let push = git_cli::git_cli_no_auth(
        &env.case_dir,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &format!("HEAD:refs/heads/{branch}"),
        ],
    );
    let combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&push.stdout),
        String::from_utf8_lossy(&push.stderr)
    );
    assert!(
        !push.status.success(),
        "unauthenticated push must fail with non-zero exit (status={:?} code={:?}):\n{combined}",
        push.status,
        push.status.code()
    );
    assert!(
        combined.contains("401")
            || combined.to_ascii_lowercase().contains("authentication")
            || combined.to_ascii_lowercase().contains("unauthorized"),
        "unauthenticated push stderr/stdout must mention auth failure, got:\n{combined}"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

fn probe_receive_pack_headers(port: u16, repo_path: &str, bearer: Option<&str>) -> String {
    let suffix = "/info/refs?service=git-receive-pack";
    let path = if repo_path == "/" {
        suffix.to_string()
    } else {
        format!("{}{suffix}", repo_path.trim_end_matches('/'))
    };
    let url = format!("http://127.0.0.1:{port}{path}");
    let mut command = Command::new("curl");
    command.args(["-sS", "-D", "-", "-o", "/dev/null", "--max-time", "15"]);
    if let Some(token) = bearer {
        command
            .arg("-H")
            .arg(format!("Authorization: Bearer {token}"));
    }
    command.arg(&url);
    let output = command
        .output()
        .unwrap_or_else(|err| panic!("curl receive-pack probe failed to spawn: {err}"));
    assert!(
        output.status.success(),
        "curl probe failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8_lossy(&output.stdout).into_owned()
}

fn pkt_line(payload: &str) -> Vec<u8> {
    let mut out = format!("{:04x}", payload.len() + 4).into_bytes();
    out.extend_from_slice(payload.as_bytes());
    out
}

fn post_packless_receive_pack(
    port: u16,
    token: &str,
    old_id: &str,
    new_id: &str,
    ref_name: &str,
) -> String {
    post_packless_receive_pack_at(port, "/", token, old_id, new_id, ref_name)
}

fn post_packless_receive_pack_at(
    port: u16,
    repo_path: &str,
    token: &str,
    old_id: &str,
    new_id: &str,
    ref_name: &str,
) -> String {
    post_packless_receive_pack_commands(port, repo_path, token, &[(old_id, new_id, ref_name)])
}

/// A packless receive-pack with several `(old_id, new_id, ref)` commands.
fn post_packless_receive_pack_commands(
    port: u16,
    repo_path: &str,
    token: &str,
    commands: &[(&str, &str, &str)],
) -> String {
    let mut body = Vec::new();
    for (i, (old_id, new_id, ref_name)) in commands.iter().enumerate() {
        let mut line = format!("{old_id} {new_id} {ref_name}");
        if i == 0 {
            line.push('\0');
            line.push_str("report-status");
        }
        line.push('\n');
        body.extend_from_slice(&pkt_line(&line));
    }
    body.extend_from_slice(b"0000");

    let url = format!(
        "http://127.0.0.1:{port}{}/git-receive-pack",
        repo_path.trim_end_matches('/')
    );
    let mut child = Command::new("curl")
        .args([
            "-sS",
            "--max-time",
            "30",
            "-H",
            "Content-Type: application/x-git-receive-pack-request",
            "-H",
            &format!("Authorization: Bearer {token}"),
            "--data-binary",
            "@-",
            &url,
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap_or_else(|err| panic!("spawn curl receive-pack: {err}"));
    {
        let stdin = child.stdin.as_mut().expect("curl stdin");
        stdin
            .write_all(&body)
            .unwrap_or_else(|err| panic!("write receive-pack body: {err}"));
    }
    let output = child
        .wait_with_output()
        .unwrap_or_else(|err| panic!("curl receive-pack: {err}"));
    assert!(
        output.status.success(),
        "curl receive-pack failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8_lossy(&output.stdout).into_owned()
}

#[test]
fn integration_git_cli_push_auth_token_rejects_without_token_and_out_of_path() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let token_dir = tempfile::tempdir().expect("token dir");
    let token_path = token_dir.path().join("ci.token");
    let token = format!("tp19-ci-{}", std::process::id());
    fs::write(&token_path, format!("{token}\n")).expect("write file-mounted token");
    let append = format!(
        r#"
[git]
push_auth = "token"
ssh_receive_pack = false
[[git.push_tokens]]
name = "ci"
token = "${{file:{}}}"
paths = ["/project/foo"]
"#,
        token_path.display()
    );
    let env = GitCliEnv::with_config_append(&append);
    let (mut service, port, _stdout_path, stderr_path) =
        boot_service_http_with_env(&env, None, None, &[("MEGA_MONOREPO__PUSH_POLICY", "trunk")]);

    let unauth = probe_receive_pack_headers(port, "/", None);
    assert!(
        unauth.lines().next().is_some_and(|l| l.contains("401")),
        "push_auth=token must 401 without a token, got:\n{unauth}"
    );
    assert!(
        unauth.to_ascii_lowercase().contains("www-authenticate:"),
        "401 must include WWW-Authenticate, got:\n{unauth}"
    );

    let sibling = probe_receive_pack_headers(port, "/project/foobar", Some(&token));
    assert!(
        sibling.lines().next().is_some_and(|l| l.contains("403")),
        "token authorized for /project/foo must not authorize /project/foobar, got:\n{sibling}"
    );

    let allowed = probe_receive_pack_headers(port, "/project/foo", Some(&token));
    let status_line = allowed.lines().next().unwrap_or_default();
    assert!(
        !status_line.contains("401") && !status_line.contains("403"),
        "token must pass auth for /project/foo, got:\n{allowed}"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
    drop(token_dir);
}

fn trunk_subpath_url(port: u16, path: &str) -> String {
    format!(
        "{}/",
        git_cli::mega2_host_http_url(port, path).trim_end_matches('/')
    )
}

fn trunk_boot_env() -> [(&'static str, &'static str); 3] {
    [
        ("MEGA_MONOREPO__PUSH_POLICY", "trunk"),
        ("MEGA_GIT__PUSH_AUTH", "none"),
        ("MEGA_GIT__SSH_RECEIVE_PACK", "false"),
    ]
}

/// Host-side git for TP-17 e2e. The compose git-cli runner reaches the host via
/// `host.docker.internal`; on this Linux bridge that path is firewalled (same
/// as `descendant_host_git`).
fn trunk_host_git(case_dir: &Path, git_args: &[&str]) -> std::process::Output {
    let isolated_home = case_dir.join("git-home-trunk");
    fs::create_dir_all(&isolated_home).expect("trunk git home");
    let null_config = PathBuf::from("/dev/null");
    let mut command = Command::new("git");
    command
        .current_dir(case_dir)
        .env_remove("GIT_DIR")
        .env_remove("GIT_WORK_TREE")
        .env("HOME", &isolated_home)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", &null_config)
        .env("GIT_CONFIG_SYSTEM", &null_config)
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_ASKPASS", "true")
        .env("GIT_CONFIG_COUNT", "5")
        .env("GIT_CONFIG_KEY_0", "credential.helper")
        .env("GIT_CONFIG_VALUE_0", "")
        .env("GIT_CONFIG_KEY_1", "core.autocrlf")
        .env("GIT_CONFIG_VALUE_1", "false")
        .env("GIT_CONFIG_KEY_2", "http.version")
        .env("GIT_CONFIG_VALUE_2", "HTTP/1.1")
        .env("GIT_CONFIG_KEY_3", "pack.window")
        .env("GIT_CONFIG_VALUE_3", "0")
        .env("GIT_CONFIG_KEY_4", "pack.depth")
        .env("GIT_CONFIG_VALUE_4", "0")
        .args(git_args);
    command.output().expect("host git")
}

fn git_ok_no_auth(case_dir: &Path, args: &[&str]) {
    git_cli::assert_git_success(
        &trunk_host_git(case_dir, args),
        &format!("git {}", args.join(" ")),
    );
}

fn git_stdout_no_auth(case_dir: &Path, args: &[&str]) -> String {
    let output = trunk_host_git(case_dir, args);
    git_cli::assert_git_success(&output, &format!("git {}", args.join(" ")));
    String::from_utf8_lossy(&output.stdout).trim().to_string()
}

fn trunk_push(case_dir: &Path, repo: &str) -> std::process::Output {
    trunk_host_git(
        case_dir,
        &[
            "-C",
            repo,
            "push",
            "--no-thin",
            "origin",
            "HEAD:refs/heads/main",
        ],
    )
}

fn configure_git_identity_no_auth(case_dir: &Path, clone: &str) {
    git_ok_no_auth(case_dir, &["-C", clone, "config", "user.name", "IT Trunk"]);
    git_ok_no_auth(
        case_dir,
        &[
            "-C",
            clone,
            "config",
            "user.email",
            "it-trunk@example.invalid",
        ],
    );
}

fn probe_upload_pack_body(port: u16, repo_path: &str) -> (String, String) {
    let suffix = "/info/refs?service=git-upload-pack";
    let path = if repo_path == "/" {
        suffix.to_string()
    } else {
        format!("{}{suffix}", repo_path.trim_end_matches('/'))
    };
    let url = format!("http://127.0.0.1:{port}{path}");
    let headers_path = std::env::temp_dir().join(format!("tp17-headers-{port}"));
    let output = Command::new("curl")
        .args([
            "-sS",
            "-D",
            headers_path.to_str().expect("utf8"),
            "--max-time",
            "15",
        ])
        .arg(&url)
        .output()
        .unwrap_or_else(|err| panic!("curl upload-pack probe failed to spawn: {err}"));
    assert!(
        output.status.success(),
        "curl upload-pack probe failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let headers = fs::read_to_string(&headers_path).unwrap_or_default();
    let _ = fs::remove_file(&headers_path);
    let body = String::from_utf8_lossy(&output.stdout).into_owned();
    (headers, body)
}

fn assert_upload_pack_advertises_main(port: u16, repo_path: &str) {
    let (headers, body) = probe_upload_pack_body(port, repo_path);
    assert!(
        headers.lines().next().is_some_and(|l| l.contains("200")),
        "trunk {repo_path} upload-pack must 200, got:\n{headers}\nbody:\n{body:?}"
    );
    assert!(
        body.contains("refs/heads/main") || body.contains("refs/heads/master"),
        "trunk {repo_path} advertise must list main, headers:\n{headers}\nbody:\n{body:?}"
    );
}

/// Create `foo/` under `/project` so `/project/foo` can be cloned (B0 rejects `/`).
fn seed_project_foo(case_dir: &Path, port: u16) {
    assert_upload_pack_advertises_main(port, "/");
    assert_upload_pack_advertises_main(port, "/project");
    let project_url = trunk_subpath_url(port, "/project");
    git_ok_no_auth(case_dir, &["clone", &project_url, "project-seed"]);
    configure_git_identity_no_auth(case_dir, "project-seed");
    let foo_file = case_dir.join("project-seed").join("foo").join("seed.txt");
    fs::create_dir_all(foo_file.parent().expect("foo parent")).expect("mkdir foo");
    fs::write(&foo_file, "seed\n").expect("write foo/seed.txt");
    git_ok_no_auth(case_dir, &["-C", "project-seed", "add", "foo/seed.txt"]);
    git_ok_no_auth(
        case_dir,
        &["-C", "project-seed", "commit", "-m", "seed /project/foo"],
    );
    git_ok_no_auth(
        case_dir,
        &[
            "-C",
            "project-seed",
            "push",
            "--no-thin",
            "origin",
            "HEAD:refs/heads/main",
        ],
    );
}

fn ls_remote_main(case_dir: &Path, remote_url: &str) -> String {
    let output = trunk_host_git(case_dir, &["ls-remote", remote_url, "refs/heads/main"]);
    git_cli::assert_git_success(&output, "ls-remote refs/heads/main");
    String::from_utf8_lossy(&output.stdout)
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().next())
        .unwrap_or("")
        .to_string()
}

fn push_queue_requesters(db_url: &str) -> Vec<Option<String>> {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB for push_queue: {err}"));
        let rows = db
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT requester FROM push_queue WHERE kind::text = 'push' ORDER BY id"
                    .to_string(),
            ))
            .await
            .unwrap_or_else(|err| panic!("query push_queue requesters: {err}"));
        rows.iter()
            .map(|row| row.try_get("", "requester").ok())
            .collect()
    })
}

fn count_cl_artifacts(db_url: &str) -> (i64, i64) {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB for CL count: {err}"));
        let cl = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT COUNT(*)::bigint AS n FROM mega_cl".to_string(),
            ))
            .await
            .expect("count mega_cl")
            .expect("mega_cl count row");
        let refs = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT COUNT(*)::bigint AS n FROM mega_refs WHERE is_cl".to_string(),
            ))
            .await
            .expect("count mega_refs")
            .expect("mega_refs count row");
        (
            cl.try_get("", "n").expect("n"),
            refs.try_get("", "n").expect("n"),
        )
    })
}

#[test]
fn integration_git_cli_trunk_n1_identity_three_ff_and_no_cl_refs() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    run_trunk_n1_identity(&trunk_boot_env(), |_, _| {}, |_, _| {});
}

fn run_trunk_n1_identity<F, G>(extra: &[(&str, &str)], after_seed: F, before_shutdown: G)
where
    F: FnOnce(&GitCliEnv, u16),
    G: FnOnce(&GitCliEnv, u16),
{
    let env = GitCliEnv::new();
    let (mut service, port, _stdout_path, stderr_path) =
        boot_service_http_with_env(&env, None, None, extra);

    seed_project_foo(&env.case_dir, port);
    after_seed(&env, port);
    let foo_url = trunk_subpath_url(port, "/project/foo");
    git_ok_no_auth(&env.case_dir, &["clone", &foo_url, "foo"]);
    configure_git_identity_no_auth(&env.case_dir, "foo");

    for round in 1..=3 {
        let rel = format!("round-{round}.txt");
        fs::write(
            env.case_dir.join("foo").join(&rel),
            format!("trunk n1 round {round}\n"),
        )
        .expect("write round file");
        git_ok_no_auth(&env.case_dir, &["-C", "foo", "add", &rel]);
        git_ok_no_auth(
            &env.case_dir,
            &["-C", "foo", "commit", "-m", &format!("n1 round {round}")],
        );
        let pretty = git_stdout_no_auth(&env.case_dir, &["-C", "foo", "cat-file", "-p", "HEAD"]);
        let head = git_stdout_no_auth(&env.case_dir, &["-C", "foo", "rev-parse", "HEAD"]);
        git_cli::assert_git_success(&trunk_push(&env.case_dir, "foo"), "n1 trunk push");
        let remote = ls_remote_main(&env.case_dir, &foo_url);
        assert_eq!(
            remote, head,
            "round {round}: ls-remote main@/project/foo must equal the client commit"
        );
        git_ok_no_auth(&env.case_dir, &["-C", "foo", "fetch", "origin"]);
        git_ok_no_auth(
            &env.case_dir,
            &["-C", "foo", "reset", "--hard", "origin/main"],
        );
        let after = git_stdout_no_auth(&env.case_dir, &["-C", "foo", "rev-parse", "HEAD"]);
        assert_eq!(after, head, "round {round}: fetch+reset is a no-op");
        let pretty_after =
            git_stdout_no_auth(&env.case_dir, &["-C", "foo", "cat-file", "-p", "HEAD"]);
        assert_eq!(
            pretty_after, pretty,
            "round {round}: author/time/message identical"
        );
    }

    let (cls, cl_refs) = count_cl_artifacts(&env.database.db_url);
    assert_eq!(cls, 0, "trunk pushes must not create mega_cl rows");
    assert_eq!(cl_refs, 0, "trunk pushes must not create refs/cl/*");
    let advertised = trunk_host_git(&env.case_dir, &["ls-remote", &foo_url, "refs/cl/*"]);
    git_cli::assert_git_success(&advertised, "ls-remote refs/cl/*");
    assert!(
        String::from_utf8_lossy(&advertised.stdout)
            .trim()
            .is_empty(),
        "trunk must not advertise CL refs:\n{}",
        String::from_utf8_lossy(&advertised.stdout)
    );
    let requesters = push_queue_requesters(&env.database.db_url);
    assert!(
        requesters.iter().any(|r| r.is_none()),
        "push_auth=none must record NULL requester: {requesters:?}"
    );

    before_shutdown(&env, port);
    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_view_push_driven_projection_rows() {
    assert!(
        !git_cli::git_cli_skip_requested(),
        "MEGA2_IT_SKIP_GIT_CLI must be unset/0 for push-driven view projection"
    );

    let env = GitCliEnv::new();
    let mut extra = trunk_boot_env().to_vec();
    extra.extend([
        ("MEGA_VIEWS__ENABLED", "true"),
        ("MEGA_VIEWS__WORKER_INTERVAL_SECS", "3600"),
    ]);
    let (mut service, port, _stdout_path, stderr_path) =
        boot_service_http_with_env(&env, None, None, &extra);

    seed_project_foo(&env.case_dir, port);
    let foo_url = trunk_subpath_url(port, "/project/foo");
    git_ok_no_auth(&env.case_dir, &["clone", &foo_url, "foo-view"]);
    configure_git_identity_no_auth(&env.case_dir, "foo-view");

    // Create the excluded subtree before registering the active filter. The
    // later warmup push gives the worker another signal to project this root.
    let excluded = env.case_dir.join("foo-view").join("gen").join("seed.txt");
    fs::create_dir_all(excluded.parent().expect("gen parent")).expect("mkdir gen");
    fs::write(&excluded, "excluded seed\n").expect("write excluded seed");
    git_ok_no_auth(&env.case_dir, &["-C", "foo-view", "add", "gen/seed.txt"]);
    git_ok_no_auth(
        &env.case_dir,
        &["-C", "foo-view", "commit", "-m", "seed excluded subtree"],
    );
    git_cli::assert_git_success(&trunk_push(&env.case_dir, "foo-view"), "excluded seed push");

    insert_active_view_filter(
        &env.database.db_url,
        1,
        ":/project/foo:exclude[::gen/]",
        "d4ac1c179b443ca088dfc86eebbd11190ee8930675d22b390538832c749b9c1c",
    );

    let project_url = trunk_subpath_url(port, "/project");
    git_ok_no_auth(&env.case_dir, &["clone", &project_url, "project-view"]);
    configure_git_identity_no_auth(&env.case_dir, "project-view");
    let bar_seed = env
        .case_dir
        .join("project-view")
        .join("bar")
        .join("seed.txt");
    fs::create_dir_all(bar_seed.parent().expect("bar parent")).expect("mkdir bar");
    fs::write(&bar_seed, "bar seed\n").expect("write bar seed");
    git_ok_no_auth(
        &env.case_dir,
        &["-C", "project-view", "add", "bar/seed.txt"],
    );
    git_ok_no_auth(
        &env.case_dir,
        &[
            "-C",
            "project-view",
            "commit",
            "-m",
            "warm view from sibling path",
        ],
    );
    git_cli::assert_git_success(
        &trunk_push(&env.case_dir, "project-view"),
        "view warmup trunk push",
    );
    let m0 = wait_for_view_projection(&env.database.db_url, 1, true);

    fs::write(
        env.case_dir.join("foo-view").join("x.txt"),
        "first projected change\n",
    )
    .expect("write first projected change");
    git_ok_no_auth(&env.case_dir, &["-C", "foo-view", "add", "x.txt"]);
    git_ok_no_auth(
        &env.case_dir,
        &["-C", "foo-view", "commit", "-m", "first projected change"],
    );
    git_cli::assert_git_success(&trunk_push(&env.case_dir, "foo-view"), "first trunk push");
    assert_eq!(
        wait_for_view_projection(&env.database.db_url, 1, false),
        m0 + 1,
        "a filtered N=1 source change must add one view map row"
    );

    for round in 1..=3 {
        fs::write(
            env.case_dir.join("foo-view").join("y.txt"),
            format!("batch {round}\n"),
        )
        .expect("write batch change");
        git_ok_no_auth(&env.case_dir, &["-C", "foo-view", "add", "y.txt"]);
        git_ok_no_auth(
            &env.case_dir,
            &["-C", "foo-view", "commit", "-m", &format!("batch {round}")],
        );
    }
    git_cli::assert_git_success(&trunk_push(&env.case_dir, "foo-view"), "batched trunk push");
    assert_eq!(
        wait_for_view_projection(&env.database.db_url, 1, false),
        m0 + 2,
        "a filtered N>1 squash must add one view map row"
    );
    git_ok_no_auth(&env.case_dir, &["-C", "foo-view", "fetch", "origin"]);
    git_ok_no_auth(
        &env.case_dir,
        &["-C", "foo-view", "reset", "--hard", "origin/main"],
    );
    assert_eq!(
        git_stdout_no_auth(&env.case_dir, &["-C", "foo-view", "rev-parse", "HEAD"]),
        ref_commit_tree(&env.database.db_url, "/project/foo", "refs/heads/main")
            .expect("project/foo ref after squash")
            .0,
        "the source clone must align to the materialized subpath ref"
    );

    let bar_url = trunk_subpath_url(port, "/project/bar");
    git_ok_no_auth(&env.case_dir, &["clone", &bar_url, "bar-view"]);
    configure_git_identity_no_auth(&env.case_dir, "bar-view");
    fs::write(
        env.case_dir.join("bar-view").join("outside.txt"),
        "outside\n",
    )
    .expect("write outside change");
    git_ok_no_auth(&env.case_dir, &["-C", "bar-view", "add", "outside.txt"]);
    git_ok_no_auth(
        &env.case_dir,
        &["-C", "bar-view", "commit", "-m", "outside view source path"],
    );
    git_cli::assert_git_success(&trunk_push(&env.case_dir, "bar-view"), "outside path push");
    assert_eq!(
        wait_for_view_projection(&env.database.db_url, 1, false),
        m0 + 2
    );

    fs::write(
        env.case_dir.join("foo-view").join("gen").join("seed.txt"),
        "excluded update\n",
    )
    .expect("write excluded update");
    git_ok_no_auth(&env.case_dir, &["-C", "foo-view", "add", "gen/seed.txt"]);
    git_ok_no_auth(
        &env.case_dir,
        &["-C", "foo-view", "commit", "-m", "excluded update"],
    );
    git_cli::assert_git_success(&trunk_push(&env.case_dir, "foo-view"), "excluded path push");
    assert_eq!(
        wait_for_view_projection(&env.database.db_url, 1, false),
        m0 + 2
    );

    let root_before_empty = root_chain_count(&env.database.db_url);
    git_ok_no_auth(
        &env.case_dir,
        &[
            "-C",
            "foo-view",
            "commit",
            "--allow-empty",
            "-m",
            "net zero",
        ],
    );
    git_cli::assert_git_success(
        &trunk_push(&env.case_dir, "foo-view"),
        "net-zero trunk push",
    );
    assert_eq!(
        wait_for_view_projection(&env.database.db_url, 1, false),
        m0 + 2
    );
    assert_eq!(
        root_chain_count(&env.database.db_url),
        root_before_empty,
        "a net-zero push must not advance the root chain"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_view_enabled_trunk_path_regression() {
    assert!(
        !git_cli::git_cli_skip_requested(),
        "MEGA2_IT_SKIP_GIT_CLI must be unset/0 for view-enabled trunk regressions"
    );
    let mut extra = trunk_boot_env().to_vec();
    extra.extend([
        ("MEGA_VIEWS__ENABLED", "true"),
        ("MEGA_VIEWS__WORKER_INTERVAL_SECS", "1"),
    ]);
    run_trunk_n1_identity(
        &extra,
        |env, _| insert_view_enabled_trunk_filter(env),
        assert_view_enabled_trunk_state,
    );
    run_trunk_n_gt1_squash(
        &extra,
        |env, _| insert_view_enabled_trunk_filter(env),
        assert_view_enabled_trunk_state,
    );
}

fn insert_view_enabled_trunk_filter(env: &GitCliEnv) {
    insert_active_view_filter(
        &env.database.db_url,
        1,
        ":/project/foo",
        "8fc638cef18f06b23a788f7eb21c085cb4b7aa40974f29010e2e7e60f045834f",
    );
}

fn assert_view_enabled_trunk_state(env: &GitCliEnv, port: u16) {
    assert!(wait_for_view_projection(&env.database.db_url, 1, true) > 0);
    let root_url = trunk_subpath_url(port, "/");
    git_ok_no_auth(&env.case_dir, &["clone", &root_url, "view-root-verify"]);
    let root_project_tree = git_stdout_no_auth(
        &env.case_dir,
        &["-C", "view-root-verify", "rev-parse", "HEAD:project/foo"],
    );
    assert_eq!(
        ref_commit_tree(&env.database.db_url, "/project/foo", "refs/heads/main")
            .expect("project/foo ref after view-enabled trunk run")
            .1,
        root_project_tree,
        "I3: the materialized path ref tree must equal its root-tree resolution"
    );
}

/// Regression: a push whose pack exceeds the client's http.postBuffer makes
/// git send a flush-only probe request before the real (chunked) request.
/// The probe must get an empty 200 result, not a 400 — otherwise every push
/// over ~1 MiB dies client-side with "RPC failed; HTTP 400".
#[test]
fn integration_git_cli_trunk_large_pack_over_postbuffer_round_trip() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let extra = trunk_boot_env();
    let (mut service, port, _stdout_path, stderr_path) =
        boot_service_http_with_env(&env, None, None, &extra);

    seed_project_foo(&env.case_dir, port);
    let foo_url = trunk_subpath_url(port, "/project/foo");
    git_ok_no_auth(&env.case_dir, &["clone", &foo_url, "foo-big"]);
    configure_git_identity_no_auth(&env.case_dir, "foo-big");

    // 2 MiB of incompressible bytes: the pack stays above the 1 MiB default
    // http.postBuffer, forcing the probe + chunked request path.
    let mut state: u64 = 0x853c49e6748fea9b;
    let big: Vec<u8> = (0..2 * 1024 * 1024)
        .map(|_| {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            (state >> 32) as u8
        })
        .collect();
    fs::write(env.case_dir.join("foo-big").join("big.bin"), &big).expect("write big.bin");
    git_ok_no_auth(&env.case_dir, &["-C", "foo-big", "add", "big.bin"]);
    git_ok_no_auth(
        &env.case_dir,
        &["-C", "foo-big", "commit", "-m", "add 2 MiB binary"],
    );
    let head = git_stdout_no_auth(&env.case_dir, &["-C", "foo-big", "rev-parse", "HEAD"]);

    git_ok_no_auth(
        &env.case_dir,
        &[
            "-C",
            "foo-big",
            "-c",
            "http.postBuffer=1048576",
            "push",
            "origin",
            "HEAD:refs/heads/main",
        ],
    );
    let remote = ls_remote_main(&env.case_dir, &foo_url);
    assert_eq!(
        remote, head,
        "large-pack push over the probe/chunked path must land on main"
    );

    // Read back from a fresh clone: the 2 MiB blob must survive the round trip.
    git_ok_no_auth(&env.case_dir, &["clone", &foo_url, "foo-big-verify"]);
    let read_back =
        fs::read(env.case_dir.join("foo-big-verify").join("big.bin")).expect("read back big.bin");
    assert_eq!(read_back, big, "big.bin content mismatch after clone");

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_trunk_n_gt1_squash_sideband_and_nff_align() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    run_trunk_n_gt1_squash(&trunk_boot_env(), |_, _| {}, |_, _| {});
}

fn run_trunk_n_gt1_squash<F, G>(extra: &[(&str, &str)], after_seed: F, before_shutdown: G)
where
    F: FnOnce(&GitCliEnv, u16),
    G: FnOnce(&GitCliEnv, u16),
{
    let env = GitCliEnv::new();
    let (mut service, port, _stdout_path, stderr_path) =
        boot_service_http_with_env(&env, None, None, extra);

    seed_project_foo(&env.case_dir, port);
    after_seed(&env, port);
    let foo_url = trunk_subpath_url(port, "/project/foo");
    git_ok_no_auth(&env.case_dir, &["clone", &foo_url, "foo-batch"]);
    configure_git_identity_no_auth(&env.case_dir, "foo-batch");
    let pre_push = ls_remote_main(&env.case_dir, &foo_url);

    for i in 1..=3 {
        let rel = format!("batch-{i}.txt");
        fs::write(
            env.case_dir.join("foo-batch").join(&rel),
            format!("batch {i}\n"),
        )
        .expect("write batch file");
        git_ok_no_auth(&env.case_dir, &["-C", "foo-batch", "add", &rel]);
        git_ok_no_auth(
            &env.case_dir,
            &["-C", "foo-batch", "commit", "-m", &format!("batch {i}")],
        );
    }
    let tip = git_stdout_no_auth(&env.case_dir, &["-C", "foo-batch", "rev-parse", "HEAD"]);
    let tip_tree = git_stdout_no_auth(
        &env.case_dir,
        &["-C", "foo-batch", "rev-parse", "HEAD^{tree}"],
    );
    let push = trunk_push(&env.case_dir, "foo-batch");
    git_cli::assert_git_success(&push, "3-commit trunk push");
    let remote_out = format!(
        "{}{}",
        String::from_utf8_lossy(&push.stdout),
        String::from_utf8_lossy(&push.stderr)
    );
    let landed = ls_remote_main(&env.case_dir, &foo_url);
    assert_ne!(landed, tip, "N>1 must squash, not keep the client tip");
    assert!(
        remote_out.contains(&landed),
        "sideband must name the squash id {landed}:\n{remote_out}"
    );
    assert!(
        remote_out.contains("git fetch && git reset --hard origin/main"),
        "ADR-TP-18 squash notice missing:\n{remote_out}"
    );

    git_ok_no_auth(
        &env.case_dir,
        &[
            "-C",
            "foo-batch",
            "commit",
            "--allow-empty",
            "-m",
            "unaligned",
        ],
    );
    // After squash, advertise is a new SHA the client does not have, so Git
    // refuses with "fetch first" unless forced. --force still sends the update;
    // B3 must reject it as non-fast-forward (ADR-TP-18).
    let repush = trunk_host_git(
        &env.case_dir,
        &[
            "-C",
            "foo-batch",
            "push",
            "--no-thin",
            "--force",
            "origin",
            "HEAD:refs/heads/main",
        ],
    );
    assert!(
        !repush.status.success(),
        "unaligned re-push must be rejected"
    );
    let nff = format!(
        "{}{}",
        String::from_utf8_lossy(&repush.stdout),
        String::from_utf8_lossy(&repush.stderr)
    );
    assert!(
        nff.contains("non-fast-forward") || nff.contains("push chain is broken"),
        "unaligned re-push must be rejected as NFF or broken chain:\n{nff}"
    );
    assert!(
        nff.contains("git fetch && git reset --hard origin/main"),
        "NFF must include the align command:\n{nff}"
    );
    assert!(
        !nff.contains("MONO_PATH_"),
        "an NFF on an existing path is not a path-policy rejection:\n{nff}"
    );

    git_ok_no_auth(&env.case_dir, &["-C", "foo-batch", "fetch", "origin"]);
    let origin_tree = git_stdout_no_auth(
        &env.case_dir,
        &["-C", "foo-batch", "rev-parse", "origin/main^{tree}"],
    );
    assert_eq!(origin_tree, tip_tree, "squash tree equals client tip tree");
    let origin_parent = git_stdout_no_auth(
        &env.case_dir,
        &["-C", "foo-batch", "rev-parse", "origin/main^"],
    );
    assert_eq!(origin_parent, pre_push, "squash parent is the pre-push tip");

    before_shutdown(&env, port);
    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

/// Armored `gpgsig` continuation lines of the crafted client signature
/// (plan-20260923 FU-01). The signature is fake: these tests exercise message
/// framing, not signature verification.
const FU01_CLIENT_ARMOR: [&str; 4] = [
    "",
    "wsBcBAABCAAQBQJqs4Y2AAoJEL3O4XUlXQv8ziAIALYndD",
    "=fu01",
    "-----END PGP SIGNATURE-----",
];

/// Create a commit on top of `repo`'s HEAD whose raw bytes carry a multi-line
/// armored `gpgsig` header, point `main` at it, and return its id.
fn craft_signed_commit(case_dir: &Path, repo: &str, subject: &str) -> String {
    git_ok_no_auth(case_dir, &["-C", repo, "add", "-A"]);
    let tree = git_stdout_no_auth(case_dir, &["-C", repo, "write-tree"]);
    let parent = git_stdout_no_auth(case_dir, &["-C", repo, "rev-parse", "HEAD"]);
    let mut raw = format!(
        "tree {tree}\nparent {parent}\n\
         author IT Signed <it-signed@example.invalid> 1790000000 +0000\n\
         committer IT Signed <it-signed@example.invalid> 1790000000 +0000\n\
         gpgsig -----BEGIN PGP SIGNATURE-----\n"
    );
    for line in FU01_CLIENT_ARMOR {
        raw.push(' ');
        raw.push_str(line);
        raw.push('\n');
    }
    raw.push_str(&format!("\n{subject}\n\nsigned body\n"));
    let raw_path = case_dir.join(format!("{repo}-signed-commit.txt"));
    fs::write(&raw_path, raw).expect("write crafted commit");
    let raw_arg = raw_path.to_str().expect("utf8 path");
    let id = git_stdout_no_auth(
        case_dir,
        &["-C", repo, "hash-object", "-t", "commit", "-w", raw_arg],
    );
    git_ok_no_auth(case_dir, &["-C", repo, "reset", "--hard", &id]);
    id
}

/// Clone `url` and assert that its tip is a Mega2-synthesized layer commit
/// whose message is the signed tip's body: exactly one (server) `gpgsig`
/// header, no armor in the body, the expected subject, and strict fsck.
fn assert_layer_commit_body_clean(case_dir: &Path, url: &str, clone: &str, subject: &str) {
    git_ok_no_auth(case_dir, &["clone", url, clone]);
    let raw = git_stdout_no_auth(case_dir, &["-C", clone, "cat-file", "-p", "HEAD"]);
    let (headers, body) = raw
        .split_once("\n\n")
        .unwrap_or_else(|| panic!("{url}: layer commit has no header/body separator:\n{raw}"));
    let gpgsig_headers = headers.lines().filter(|l| l.starts_with("gpgsig ")).count();
    assert_eq!(
        gpgsig_headers, 1,
        "{url}: layer commit must carry exactly one (server) gpgsig header:\n{raw}"
    );
    assert!(
        !headers.contains(FU01_CLIENT_ARMOR[1]),
        "{url}: the client gpgsig must not be copied into the layer headers:\n{raw}"
    );
    assert!(
        !body.contains("-----BEGIN PGP SIGNATURE-----") && !body.contains("gpgsig"),
        "{url}: client signature leaked into the layer body:\n{raw}"
    );
    let shown = git_stdout_no_auth(case_dir, &["-C", clone, "log", "-1", "--format=%s"]);
    assert_eq!(shown, subject, "{url}: layer subject");
    git_ok_no_auth(case_dir, &["-C", clone, "fsck", "--strict"]);
}

/// Assert the pushed path P kept the client commit byte-for-byte.
fn assert_client_commit_landed_verbatim(case_dir: &Path, url: &str, clone: &str, id: &str) {
    assert_eq!(
        ls_remote_main(case_dir, url),
        id,
        "{url}: main must be the client tip"
    );
    git_ok_no_auth(case_dir, &["clone", url, clone]);
    let raw = git_stdout_no_auth(case_dir, &["-C", clone, "cat-file", "-p", "HEAD"]);
    assert!(
        raw.contains(FU01_CLIENT_ARMOR[1]),
        "{url}: client gpgsig header must be preserved:\n{raw}"
    );
}

/// plan-20260923 FU-01 / issue #28 subpath control: a signed commit pushed to
/// `/project/foo` lands verbatim, and the ancestor layers `/project` and `/`
/// that Mega2 synthesizes show the real subject, not `gpgsig -----BEGIN…`.
#[test]
fn signed_push_subpath_control() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (mut service, port, _stdout_path, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());

    seed_project_foo(&env.case_dir, port);
    let foo_url = trunk_subpath_url(port, "/project/foo");
    git_ok_no_auth(&env.case_dir, &["clone", &foo_url, "foo-signed"]);
    configure_git_identity_no_auth(&env.case_dir, "foo-signed");
    fs::write(
        env.case_dir.join("foo-signed").join("signed.txt"),
        "signed\n",
    )
    .expect("write signed.txt");
    let subject = "feat: signed subpath subject";
    let id = craft_signed_commit(&env.case_dir, "foo-signed", subject);
    git_cli::assert_git_success(
        &trunk_push(&env.case_dir, "foo-signed"),
        "signed subpath push",
    );

    assert_client_commit_landed_verbatim(&env.case_dir, &foo_url, "foo-verify", &id);
    assert_layer_commit_body_clean(
        &env.case_dir,
        &trunk_subpath_url(port, "/project"),
        "project-layer",
        subject,
    );
    assert_layer_commit_body_clean(
        &env.case_dir,
        &trunk_subpath_url(port, "/"),
        "root-layer",
        subject,
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

/// plan-20260923 FU-01 / issue #28 first-level root control: the same shape
/// pushed to `/project` lands verbatim and only the `/` layer is synthesized.
#[test]
fn signed_push_first_level_root_control() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (mut service, port, _stdout_path, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());

    assert_upload_pack_advertises_main(port, "/project");
    let project_url = trunk_subpath_url(port, "/project");
    git_ok_no_auth(&env.case_dir, &["clone", &project_url, "project-signed"]);
    configure_git_identity_no_auth(&env.case_dir, "project-signed");
    fs::write(
        env.case_dir.join("project-signed").join("root-signed.txt"),
        "root signed\n",
    )
    .expect("write root-signed.txt");
    let subject = "feat: signed first-level subject";
    let id = craft_signed_commit(&env.case_dir, "project-signed", subject);
    git_cli::assert_git_success(
        &trunk_push(&env.case_dir, "project-signed"),
        "signed first-level push",
    );

    assert_client_commit_landed_verbatim(&env.case_dir, &project_url, "project-verify", &id);
    assert_layer_commit_body_clean(
        &env.case_dir,
        &trunk_subpath_url(port, "/"),
        "root-layer",
        subject,
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_trunk_requester_token_name() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let token_dir = tempfile::tempdir().expect("token dir");
    let token_path = token_dir.path().join("ci.token");
    let token = format!("tp17-ci-{}", std::process::id());
    fs::write(&token_path, format!("{token}\n")).expect("write file-mounted token");
    let append = format!(
        r#"
[git]
push_auth = "token"
ssh_receive_pack = false
[[git.push_tokens]]
name = "ci"
token = "${{file:{}}}"
paths = ["/project"]
"#,
        token_path.display()
    );
    let env = GitCliEnv::with_config_append(&append);
    let (mut service, port, _stdout_path, stderr_path) =
        boot_service_http_with_env(&env, None, None, &[("MEGA_MONOREPO__PUSH_POLICY", "trunk")]);

    let project_url = trunk_subpath_url(port, "/project");
    descendant_host_git(&env, &token, &["clone", &project_url, "project-seed"]);
    descendant_host_git(
        &env,
        &token,
        &["-C", "project-seed", "config", "user.name", "Not The Token"],
    );
    descendant_host_git(
        &env,
        &token,
        &[
            "-C",
            "project-seed",
            "config",
            "user.email",
            "author@example.invalid",
        ],
    );
    let foo_file = env
        .case_dir
        .join("project-seed")
        .join("foo")
        .join("seed.txt");
    fs::create_dir_all(foo_file.parent().expect("foo parent")).expect("mkdir foo");
    fs::write(&foo_file, "seed\n").expect("write foo/seed.txt");
    descendant_host_git(&env, &token, &["-C", "project-seed", "add", "foo/seed.txt"]);
    descendant_host_git(
        &env,
        &token,
        &["-C", "project-seed", "commit", "-m", "seed /project/foo"],
    );
    descendant_host_git(
        &env,
        &token,
        &[
            "-C",
            "project-seed",
            "push",
            "--no-thin",
            "origin",
            "HEAD:refs/heads/main",
        ],
    );

    let foo_url = trunk_subpath_url(port, "/project/foo");
    descendant_host_git(&env, &token, &["clone", &foo_url, "foo"]);
    descendant_host_git(
        &env,
        &token,
        &["-C", "foo", "config", "user.name", "Not The Token"],
    );
    descendant_host_git(
        &env,
        &token,
        &[
            "-C",
            "foo",
            "config",
            "user.email",
            "author@example.invalid",
        ],
    );
    fs::write(env.case_dir.join("foo").join("n1.txt"), "n1\n").expect("write n1");
    descendant_host_git(&env, &token, &["-C", "foo", "add", "n1.txt"]);
    descendant_host_git(
        &env,
        &token,
        &["-C", "foo", "commit", "-m", "n1 from mismatched author"],
    );
    descendant_host_git(
        &env,
        &token,
        &[
            "-C",
            "foo",
            "push",
            "--no-thin",
            "origin",
            "HEAD:refs/heads/main",
        ],
    );
    let requesters = push_queue_requesters(&env.database.db_url);
    assert!(
        requesters.iter().all(|r| r.as_deref() == Some("ci")),
        "token mode must record token name, not commit author: {requesters:?}"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
    drop(token_dir);
}

#[test]
fn integration_git_cli_auth_token_never_leaks() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let clone_name = "auth-leak-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, clone_name]),
        "authenticated clone for leak audit",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "config", "user.name", "IT Leak"],
        ),
        "user.name",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &[
                "-C",
                clone_name,
                "config",
                "user.email",
                "it-leak@example.invalid",
            ],
        ),
        "user.email",
    );
    let branch = format!("it-10-leak-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "checkout", "-b", &branch],
        ),
        "create leak-audit branch",
    );
    fs::write(
        env.case_dir.join(clone_name).join("it-10-leak.txt"),
        b"token must stay out of remotes and workdir files\n",
    )
    .expect("write leak fixture");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "add", "it-10-leak.txt"],
        ),
        "git add",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "commit", "-m", "it-10 leak audit"],
        ),
        "git commit",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &[
                "-C",
                clone_name,
                "-c",
                "pack.window=0",
                "-c",
                "pack.depth=0",
                "push",
                "origin",
                &format!("HEAD:refs/heads/{branch}"),
            ],
        ),
        "authenticated push for leak audit",
    );

    let remote_get = git_cli::git_cli(
        &env.case_dir,
        &token,
        &["-C", clone_name, "remote", "get-url", "origin"],
    );
    git_cli::assert_git_success(&remote_get, "remote get-url");
    let remote_printed = String::from_utf8_lossy(&remote_get.stdout);
    assert!(
        !remote_printed.contains(&token),
        "token must not appear in remote URL: {remote_printed}"
    );

    // Scan every .git/config under this case dir (VER also scans the workdir root).
    let mut configs = Vec::new();
    collect_git_configs(&env.case_dir, &mut configs);
    assert!(
        !configs.is_empty(),
        "expected at least one .git/config under {}",
        env.case_dir.display()
    );
    for cfg in &configs {
        let text = fs::read_to_string(cfg).unwrap_or_else(|err| {
            panic!("read {}: {err}", cfg.display());
        });
        assert!(
            !text.contains(&token),
            "token leaked into {}",
            cfg.display()
        );
    }

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_authz_revoke_grant_immediate_effect() {
    // UN-16: 撤权/授权即时生效 e2e. The shared authz snapshot is rebuilt from
    // main's `/.mega_cedar.json` via `notify_authz_changed` after a merge
    // funnel commit (`apply_update_result`). Under `enforce`, a non-admin push
    // is denied; after the admin merges a grant change, the same push is
    // allowed; after the admin merges a revoke change, it is denied again —
    // all without a service restart (the snapshot is swapped in-process).
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let admin_token = git_cli::resolve_seed_token();
    let user_token = format!(
        "it-git-token-{}-{}",
        std::process::id(),
        CASE_COUNTER.fetch_add(1, Ordering::Relaxed)
    );

    // The ACL-change merges below go through `POST /api/v1/cl/{link}/merge`
    // (BRH-08 removed the legacy anonymous merge route). The stub lets this
    // test present the admin's session for those calls; the pushes it asserts
    // on stay anonymous-to-the-website (they authenticate with a git token).
    let session_stub_port = spawn_website_session_stub("benjamin_747");
    let (mut service, port, stdout_path, stderr_path) =
        boot_service_http_with_enforcement_and_session(
            &env,
            Some("enforce"),
            Some(session_stub_port),
        );

    // Migrations + access_token table exist only after service bootstrap.
    git_cli::seed_access_token(&env.database.db_url, "benjamin_747", &admin_token);
    git_cli::seed_access_token(
        &env.database.db_url,
        git_cli::DEFAULT_GIT_AUTH_USER,
        &user_token,
    );

    let remote_url = git_cli::mega2_http_repo_url(port);

    // --- baseline: non-admin push denied under enforce ---
    let clone_name = "un16-clone";
    let unauth_clone = git_cli::git_cli(
        &env.case_dir,
        &user_token,
        &["clone", &remote_url, "un16-denied-clone"],
    );
    assert!(
        !unauth_clone.status.success(),
        "non-admin clone must be denied under enforce; status={:?}\nstdout:\n{}\nstderr:\n{}",
        unauth_clone.status,
        String::from_utf8_lossy(&unauth_clone.stdout),
        String::from_utf8_lossy(&unauth_clone.stderr)
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &["clone", &remote_url, clone_name],
        ),
        "clone baseline as admin",
    );
    let clone = env.case_dir.join(clone_name);
    let baseline_branch = format!("un16-baseline-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &user_token,
            &["-C", clone_name, "checkout", "-b", &baseline_branch],
        ),
        "create baseline branch",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &user_token,
            &["-C", clone_name, "config", "user.name", "IT Git CLI"],
        ),
        "git user.name",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &user_token,
            &[
                "-C",
                clone_name,
                "config",
                "user.email",
                "it-git-cli@example.invalid",
            ],
        ),
        "git user.email",
    );
    fs::write(
        clone.join("un16-baseline.txt"),
        b"baseline push must fail\n",
    )
    .expect("write marker");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &user_token,
            &["-C", clone_name, "add", "un16-baseline.txt"],
        ),
        "git add baseline marker",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &user_token,
            &["-C", clone_name, "commit", "-m", "un16 baseline"],
        ),
        "git commit baseline marker",
    );
    let baseline_push = git_cli::git_cli(
        &env.case_dir,
        &user_token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &format!("HEAD:refs/heads/{baseline_branch}"),
        ],
    );
    assert!(
        !baseline_push.status.success(),
        "non-admin push must be denied under enforce; status={:?}\nstdout:\n{}\nstderr:\n{}",
        baseline_push.status,
        String::from_utf8_lossy(&baseline_push.stdout),
        String::from_utf8_lossy(&baseline_push.stderr)
    );

    // --- grant: admin merges a change adding it-git-cli as admin ---
    let admin_clone = "un16-admin-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &["clone", &remote_url, admin_clone],
        ),
        "clone as admin",
    );
    let admin_dir = env.case_dir.join(admin_clone);
    let grant_json = authz_json_with_admins(&["benjamin_747", git_cli::DEFAULT_GIT_AUTH_USER]);
    fs::write(admin_dir.join(".mega_cedar.json"), &grant_json).expect("write grant authz json");
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &["-C", admin_clone, "config", "user.name", "Admin"],
        ),
        "admin git user.name",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &[
                "-C",
                admin_clone,
                "config",
                "user.email",
                "admin@example.invalid",
            ],
        ),
        "admin git user.email",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &["-C", admin_clone, "add", ".mega_cedar.json"],
        ),
        "admin git add authz json",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &[
                "-C",
                admin_clone,
                "commit",
                "-m",
                "un16 grant it-git-cli admin",
            ],
        ),
        "admin git commit grant",
    );
    let grant_branch = format!("un16-grant-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &[
                "-C",
                admin_clone,
                "-c",
                "pack.window=0",
                "-c",
                "pack.depth=0",
                "push",
                "origin",
                &format!("HEAD:refs/heads/{grant_branch}"),
            ],
        ),
        "admin push grant change",
    );
    let grant_cl_link = latest_cl_link_for_user(&env.database.db_url, "benjamin_747");
    let merge_status = merge_cl_via_api(port, &grant_cl_link);
    assert_eq!(merge_status, 200, "grant merge must succeed");

    // --- grant takes effect immediately: non-admin push now allowed ---
    // Fetch the merged main first so the pushed commit's parent is known to the
    // server (a stale clone would otherwise send the parent commit too, which
    // the single-commit-per-push Monorepo rule rejects).
    let fetch_grant = git_cli::git_cli(
        &env.case_dir,
        &user_token,
        &["-C", clone_name, "fetch", "origin"],
    );
    assert!(
        fetch_grant.status.success(),
        "fetch new main after grant merge failed; status={:?}\nstdout:\n{}\nstderr:\n{}\nservice.out:\n{}\nservice.err:\n{}",
        fetch_grant.status,
        String::from_utf8_lossy(&fetch_grant.stdout),
        String::from_utf8_lossy(&fetch_grant.stderr),
        read_log(&stdout_path),
        read_log(&stderr_path),
    );
    let granted_branch = format!("un16-granted-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &user_token,
            &[
                "-C",
                clone_name,
                "checkout",
                "-b",
                &granted_branch,
                "origin/main",
            ],
        ),
        "checkout granted branch from origin/main",
    );
    fs::write(
        clone.join("un16-granted.txt"),
        b"granted push must succeed\n",
    )
    .expect("write granted marker");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &user_token,
            &["-C", clone_name, "add", "un16-granted.txt"],
        ),
        "git add granted marker",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &user_token,
            &["-C", clone_name, "commit", "-m", "un16 granted push"],
        ),
        "git commit granted marker",
    );
    let granted_push = git_cli::git_cli(
        &env.case_dir,
        &user_token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &format!("HEAD:refs/heads/{granted_branch}"),
        ],
    );
    assert!(
        granted_push.status.success(),
        "granted push must succeed after merge; status={:?}\nstdout:\n{}\nstderr:\n{}\nservice.out:\n{}\nservice.err:\n{}",
        granted_push.status,
        String::from_utf8_lossy(&granted_push.stdout),
        String::from_utf8_lossy(&granted_push.stderr),
        read_log(&stdout_path),
        read_log(&stderr_path),
    );

    // --- revoke: admin merges a change removing it-git-cli from admin ---
    let admin_clone2 = "un16-admin-clone2";
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &["clone", &remote_url, admin_clone2],
        ),
        "clone as admin (revoke)",
    );
    let admin_dir2 = env.case_dir.join(admin_clone2);
    let revoke_json = authz_json_with_admins(&["benjamin_747"]);
    fs::write(admin_dir2.join(".mega_cedar.json"), &revoke_json).expect("write revoke authz json");
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &["-C", admin_clone2, "config", "user.name", "Admin"],
        ),
        "admin2 git user.name",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &[
                "-C",
                admin_clone2,
                "config",
                "user.email",
                "admin@example.invalid",
            ],
        ),
        "admin2 git user.email",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &["-C", admin_clone2, "add", ".mega_cedar.json"],
        ),
        "admin2 git add authz json",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &[
                "-C",
                admin_clone2,
                "commit",
                "-m",
                "un16 revoke it-git-cli admin",
            ],
        ),
        "admin2 git commit revoke",
    );
    let revoke_branch = format!("un16-revoke-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &[
                "-C",
                admin_clone2,
                "-c",
                "pack.window=0",
                "-c",
                "pack.depth=0",
                "push",
                "origin",
                &format!("HEAD:refs/heads/{revoke_branch}"),
            ],
        ),
        "admin push revoke change",
    );
    let revoke_cl_link = latest_cl_link_for_user(&env.database.db_url, "benjamin_747");
    let merge_status = merge_cl_via_api(port, &revoke_cl_link);
    assert_eq!(merge_status, 200, "revoke merge must succeed");

    // --- revoke takes effect immediately: non-admin fetch and push denied ---
    let revoked_fetch = git_cli::git_cli(
        &env.case_dir,
        &user_token,
        &["-C", clone_name, "fetch", "origin"],
    );
    assert!(
        !revoked_fetch.status.success(),
        "revoked fetch must be denied after merge; status={:?}\nstdout:\n{}\nstderr:\n{}",
        revoked_fetch.status,
        String::from_utf8_lossy(&revoked_fetch.stdout),
        String::from_utf8_lossy(&revoked_fetch.stderr)
    );
    // Fetch the merged main as admin before testing the revoked push.
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &["-C", clone_name, "fetch", "origin"],
        ),
        "fetch new main as admin after revoke merge",
    );
    let revoked_branch = format!("un16-revoked-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &user_token,
            &[
                "-C",
                clone_name,
                "checkout",
                "-b",
                &revoked_branch,
                "origin/main",
            ],
        ),
        "checkout revoked branch from origin/main",
    );
    fs::write(
        clone.join("un16-revoked.txt"),
        b"revoked push must be denied\n",
    )
    .expect("write revoked marker");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &user_token,
            &["-C", clone_name, "add", "un16-revoked.txt"],
        ),
        "git add revoked marker",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &user_token,
            &["-C", clone_name, "commit", "-m", "un16 revoked push"],
        ),
        "git commit revoked marker",
    );
    let revoked_push = git_cli::git_cli(
        &env.case_dir,
        &user_token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &format!("HEAD:refs/heads/{revoked_branch}"),
        ],
    );
    assert!(
        !revoked_push.status.success(),
        "revoked push must be denied after merge; status={:?}\nstdout:\n{}\nstderr:\n{}",
        revoked_push.status,
        String::from_utf8_lossy(&revoked_push.stdout),
        String::from_utf8_lossy(&revoked_push.stderr)
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_acl_change_requires_admin_to_merge() {
    // UN-19: editing `/.mega_cedar.json` is how permissions are granted, so a
    // maintainer being able to merge such a change would be a self-promotion
    // path. Under `enforce` only an admin may merge it — end to end, through
    // the real merge entry point.
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let admin_token = git_cli::resolve_seed_token();

    // One service, two subjects: the cookie decides which one the request is.
    const ADMIN_SESSION: &str = "un19-admin-session";
    const MAINTAINER_SESSION: &str = "un19-maintainer-session";
    let session_stub_port = spawn_website_session_stub_for(&[
        (ADMIN_SESSION, "benjamin_747"),
        (MAINTAINER_SESSION, git_cli::DEFAULT_GIT_AUTH_USER),
    ]);
    let (mut service, port, _stdout_path, stderr_path) =
        boot_service_http_with_enforcement_and_session(
            &env,
            Some("enforce"),
            Some(session_stub_port),
        );

    git_cli::seed_access_token(&env.database.db_url, "benjamin_747", &admin_token);
    let remote_url = git_cli::mega2_http_repo_url(port);

    // The admin pushes a CL that grants the maintainer the maintainer role —
    // exactly the kind of change that must not be self-mergeable.
    let admin_clone = "un19-admin-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &["clone", &remote_url, admin_clone],
        ),
        "clone as admin",
    );
    let admin_dir = env.case_dir.join(admin_clone);
    // Must differ from what init seeded, or there is no change to merge.
    fs::write(
        admin_dir.join(".mega_cedar.json"),
        authz_json_with_admins(&["benjamin_747", "un19-extra-admin"]),
    )
    .expect("write acl change");
    for (key, value) in [
        ("user.name", "Admin"),
        ("user.email", "admin@example.invalid"),
    ] {
        git_cli::assert_git_success(
            &git_cli::git_cli_as_user(
                &env.case_dir,
                "benjamin_747",
                &admin_token,
                &["-C", admin_clone, "config", key, value],
            ),
            "admin git config",
        );
    }
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &["-C", admin_clone, "add", ".mega_cedar.json"],
        ),
        "admin git add acl",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &["-C", admin_clone, "commit", "-m", "un19 acl change"],
        ),
        "admin git commit acl",
    );
    let branch = format!("un19-acl-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli_as_user(
            &env.case_dir,
            "benjamin_747",
            &admin_token,
            &[
                "-C",
                admin_clone,
                "-c",
                "pack.window=0",
                "-c",
                "pack.depth=0",
                "push",
                "origin",
                &format!("HEAD:refs/heads/{branch}"),
            ],
        ),
        "admin push acl change",
    );
    let cl_link = latest_cl_link_for_user(&env.database.db_url, "benjamin_747");

    // A non-admin may not merge it, even though the CL itself is ordinary.
    let refused = merge_cl_via_api_as(port, &cl_link, MAINTAINER_SESSION);
    assert_eq!(
        refused, 403,
        "a non-admin merging an ACL change must be refused (403), not merely fail: \
         503 would mean the check could not run, which is a different outcome"
    );

    // The admin may.
    let allowed = merge_cl_via_api_as(port, &cl_link, ADMIN_SESSION);
    assert_eq!(
        allowed,
        200,
        "an admin merging the same CL must succeed; service.err:\n{}",
        read_log(&stderr_path)
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
    drop(service);
    drop(env);
}

#[test]
fn integration_git_cli_rejects_main_branch_delete() {
    // UN-16: receive-pack Delete branch rejects deleting the main branch ref
    // (`refs/heads/main`). The shared authz snapshot is keyed on main's
    // `/.mega_cedar.json`; deleting main would leave the snapshot without a
    // source of truth. The error must be actionable for git clients. This is a
    // deliberate safety closure (not an enforcement gate), so it holds under
    // the default `off` enforcement too.
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();

    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let clone_name = "un16-main-delete-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, clone_name]),
        "clone for main-delete rejection",
    );

    let delete = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            ":refs/heads/main",
        ],
    );
    assert!(
        !delete.status.success(),
        "deleting the main branch ref must be rejected; status={:?}\nstdout:\n{}\nstderr:\n{}",
        delete.status,
        String::from_utf8_lossy(&delete.stdout),
        String::from_utf8_lossy(&delete.stderr)
    );
    let stderr = String::from_utf8_lossy(&delete.stderr);
    assert!(
        stderr.contains("refusing to delete the main branch ref"),
        "main-delete rejection must be actionable for git clients; stderr:\n{stderr}"
    );
    assert!(
        stderr.contains("refs/heads/main"),
        "main-delete rejection must name the main ref; stderr:\n{stderr}"
    );

    // The main ref must still be present after the rejected delete.
    let heads = ls_remote_refs(&env.case_dir, &token, &remote_url, "refs/heads/main");
    assert!(
        heads.iter().any(|r| r == "refs/heads/main"),
        "main ref must survive the rejected delete; heads={heads:?}"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_multicommit_chain_push_acceptance() {
    // plan-20260827 MC-06: a 3-commit linear chain push is admitted end to end
    // — exactly one CL with from = fork point / to = chain tip, CL ref fields
    // sourced from the tip, files introduced/renamed by non-first commits
    // indexed in mega_blob.file_path, and the merge advances refs/heads/main by
    // exactly one new single-parent commit (ADR-MC-01).
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let session_stub_port = spawn_website_session_stub(git_cli::DEFAULT_GIT_AUTH_USER);
    let (mut service, port, _stdout_path, stderr_path) =
        boot_service_http_with_enforcement_and_session(&env, None, Some(session_stub_port));
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let clone_name = "mc06-chain-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, clone_name]),
        "clone for multicommit chain push",
    );
    for (key, value) in [
        ("user.name", "IT Git CLI"),
        ("user.email", "it-git-cli@example.invalid"),
    ] {
        git_cli::assert_git_success(
            &git_cli::git_cli(
                &env.case_dir,
                &token,
                &["-C", clone_name, "config", key, value],
            ),
            "git config identity",
        );
    }
    let base_head = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "origin/main"],
    );
    let branch = format!("mc06-chain-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "checkout", "-b", &branch],
        ),
        "create chain branch",
    );

    // c1 adds a root file, c2 adds a file in a new subdirectory, c3 renames the
    // c1 file — the c2/c3 changes are the non-first-commit indexing surface.
    let clone = env.case_dir.join(clone_name);
    fs::write(clone.join("mc06-fileA.txt"), b"mc06 chain file A\n").expect("write file A");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "add", "mc06-fileA.txt"],
        ),
        "git add file A",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "commit", "-m", "mc06 c1 add fileA"],
        ),
        "commit c1",
    );
    fs::create_dir_all(clone.join("mc06-dir")).expect("mkdir mc06-dir");
    fs::write(
        clone.join("mc06-dir/mc06-fileB.txt"),
        b"mc06 chain file B\n",
    )
    .expect("write file B");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "add", "mc06-dir/mc06-fileB.txt"],
        ),
        "git add file B",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "commit", "-m", "mc06 c2 add fileB"],
        ),
        "commit c2",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &[
                "-C",
                clone_name,
                "mv",
                "mc06-fileA.txt",
                "mc06-fileA-renamed.txt",
            ],
        ),
        "git mv file A",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "commit", "-m", "mc06 c3 rename fileA"],
        ),
        "commit c3",
    );

    let c1 = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD~2"],
    );
    let c2 = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD~1"],
    );
    let c3 = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD"],
    );
    let c3_tree = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD^{tree}"],
    );
    let blob_b = git_stdout(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "rev-parse",
            "HEAD:mc06-dir/mc06-fileB.txt",
        ],
    );
    let blob_a = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD:mc06-fileA-renamed.txt"],
    );
    let pre_push_tree = snapshot_workdir(&clone);

    let refspec = format!("HEAD:refs/heads/{branch}");
    let push = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &refspec,
        ],
    );
    git_cli::assert_git_success(&push, "3-commit chain push must be admitted (MC-06)");

    // AC: exactly one CL for (path, user); from = fork point, to = chain tip.
    let cls = cl_rows_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER);
    assert_eq!(
        cls.len(),
        1,
        "a chain push must create exactly one CL: {cls:?}"
    );
    let cl = &cls[0];
    assert_eq!(
        cl.from_hash, base_head,
        "CL from_hash must be the chain base (fork point)"
    );
    assert_eq!(cl.to_hash, c3, "CL to_hash must be the chain tip");
    assert_eq!(cl.status, "open", "CL must be open before merge");

    // CL ref fields must be sourced from the same tip commit. The push-side CL
    // ref is discovered by `is_cl`: its name is generated independently of the
    // CL row's link (pre-existing behavior, not MC-06 scope).
    let cl_refs = cl_ref_rows(&env.database.db_url);
    assert_eq!(
        cl_refs.len(),
        1,
        "exactly one refs/cl/* must exist after the chain push: {cl_refs:?}"
    );
    let (_cl_ref_name, ref_commit, ref_tree) = &cl_refs[0];
    assert_eq!(
        ref_commit, &c3,
        "CL ref ref_commit_hash must be the chain tip"
    );
    assert_eq!(
        ref_tree, &c3_tree,
        "CL ref ref_tree_hash must be the chain tip tree"
    );

    // AC: files added/renamed by non-first commits are indexed (the post-push
    // tip-tree walk covers the whole chain). Paths are rooted (`/…`) after
    // ADR-TP-11 (`blob_paths` / `mega_blob.file_path` display fallback).
    assert_eq!(
        blob_file_paths(&env.database.db_url, &blob_b),
        vec!["/mc06-dir/mc06-fileB.txt".to_string()],
        "blob added in c2 must be indexed at its path"
    );
    assert_eq!(
        blob_file_paths(&env.database.db_url, &blob_a),
        vec!["/mc06-fileA-renamed.txt".to_string()],
        "blob renamed in c3 must be indexed at the renamed path"
    );

    // Codex R1 P1-2 (positive path): the accepted chain's commits are bound to
    // the authenticated pusher — post-finalize, chain-scoped (not pack-scoped).
    let bindings = commit_auth_rows(&env.database.db_url);
    for sha in [&c1, &c2, &c3] {
        assert!(
            bindings
                .iter()
                .any(|(s, u)| s == sha && u.as_deref() == Some(git_cli::DEFAULT_GIT_AUTH_USER)),
            "accepted chain commit {sha} must be bound to the pusher: {bindings:?}"
        );
    }

    // Codex R3 P1: an idempotent re-push of the same tip is an ADR-MC-05 no-op
    // (the CL ref tip is advertised, so the client sends an empty pack) and
    // must not rewrite any `commit_auths` field — Monorepo owns binding via its
    // pipeline, the protocol layer's generic tip upsert is disabled for it.
    let auth_snapshot_before = commit_auth_snapshot(&env.database.db_url);
    let cl_refs_before = cl_ref_rows(&env.database.db_url);
    let repush = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &refspec,
        ],
    );
    git_cli::assert_git_success(&repush, "idempotent empty-pack re-push must succeed");
    let repush_text = format!(
        "{}\n{}",
        String::from_utf8_lossy(&repush.stdout),
        String::from_utf8_lossy(&repush.stderr)
    );
    assert!(
        repush_text.contains("no change list was created or updated"),
        "the no-op re-push must carry the ADR-MC-05 remote notice; got:\n{repush_text}"
    );
    assert_eq!(
        commit_auth_snapshot(&env.database.db_url),
        auth_snapshot_before,
        "an idempotent re-push must leave every commit_auths field byte-identical"
    );
    assert_eq!(
        cl_ref_rows(&env.database.db_url),
        cl_refs_before,
        "an idempotent re-push must not move any CL ref"
    );
    assert_eq!(
        cl_rows_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER).len(),
        1,
        "an idempotent re-push must not create a second CL"
    );

    // AC (ADR-MC-01): merging the CL moves refs/heads/main to exactly one new
    // single-parent commit — never a fast-forward to the user's chain tip.
    //
    // GAP-07 coupling: the strict `parents == [pre-merge main head]` shape
    // below currently rests on an accident of the CL ref naming divergence —
    // the push-side CL ref name (L1, from `fetch_or_new_cl_link`) differs from
    // the CL row's link (L2, from `create_new_cl`), and this CL only ever saw
    // one push, so `refs/cl/<L2>` is absent from the merge's ref candidate set
    // and `process_ref_updates` falls through to main's head. Once GAP-07 is
    // fixed (same-source link), the merge parent becomes the chain tip and
    // this assertion must be re-reviewed together with ADR-MC-01.
    let merge_status = merge_cl_via_api(port, &cl.link);
    assert_eq!(merge_status, 200, "chain CL merge must succeed");
    let (main_commit, main_tree) = ref_commit_tree(&env.database.db_url, "/", "refs/heads/main")
        .expect("main ref must exist after merge");
    assert!(
        main_commit != c1 && main_commit != c2 && main_commit != c3,
        "main must advance to a server-synthesized commit, not a chain commit: {main_commit}"
    );
    assert_eq!(
        main_tree, c3_tree,
        "root CL merge adopts the chain tip tree (aggregate diff)"
    );
    let parents = commit_parents(&env.database.db_url, &main_commit);
    assert_eq!(
        parents,
        vec![base_head.clone()],
        "the merge commit must be single-parented on the pre-merge main head \
         (ADR-MC-01: the pushed chain never lands on trunk; GAP-07 coupling: \
         this shape depends on the CL ref name differing from the CL link — \
         re-review with ADR-MC-01 when GAP-07 is fixed): {parents:?}"
    );
    let cl_after = cl_rows_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER);
    assert_eq!(cl_after.len(), 1, "still exactly one CL after merge");
    assert_eq!(cl_after[0].status, "merged", "CL must be merged");

    // End-to-end aggregate proof: a fresh clone of main matches the pre-push
    // working tree byte-for-byte.
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["clone", &remote_url, "mc06-verify-clone"],
        ),
        "post-merge clone of main",
    );
    let merged_tree = snapshot_workdir(&env.case_dir.join("mc06-verify-clone"));
    assert_eq!(
        merged_tree, pre_push_tree,
        "post-merge main worktree must equal the pushed 3-commit working tree"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_multicommit_two_commit_chain_acceptance() {
    // plan-20260827 MC-06: the lower boundary of the opened range — a 2-commit
    // chain push is admitted and lands as one CL with from = base / to = tip.
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let clone_name = "mc06-two-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, clone_name]),
        "clone for two-commit chain push",
    );
    for (key, value) in [
        ("user.name", "IT Git CLI"),
        ("user.email", "it-git-cli@example.invalid"),
    ] {
        git_cli::assert_git_success(
            &git_cli::git_cli(
                &env.case_dir,
                &token,
                &["-C", clone_name, "config", key, value],
            ),
            "git config identity",
        );
    }
    let base_head = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "origin/main"],
    );
    let branch = format!("mc06-two-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "checkout", "-b", &branch],
        ),
        "create two-commit branch",
    );

    let clone = env.case_dir.join(clone_name);
    fs::write(clone.join("mc06-two-1.txt"), b"mc06 two-commit c1\n").expect("write c1 file");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "add", "mc06-two-1.txt"],
        ),
        "git add c1 file",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "commit", "-m", "mc06 two c1"],
        ),
        "commit c1",
    );
    fs::write(clone.join("mc06-two-2.txt"), b"mc06 two-commit c2\n").expect("write c2 file");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "add", "mc06-two-2.txt"],
        ),
        "git add c2 file",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "commit", "-m", "mc06 two c2"],
        ),
        "commit c2",
    );
    let tip = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD"],
    );
    let tip_tree = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD^{tree}"],
    );

    let refspec = format!("HEAD:refs/heads/{branch}");
    let push = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &refspec,
        ],
    );
    git_cli::assert_git_success(&push, "2-commit chain push must be admitted (MC-06)");

    let cls = cl_rows_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER);
    assert_eq!(
        cls.len(),
        1,
        "a 2-commit push must create exactly one CL: {cls:?}"
    );
    let cl = &cls[0];
    assert_eq!(
        cl.from_hash, base_head,
        "CL from_hash must be the chain base"
    );
    assert_eq!(cl.to_hash, tip, "CL to_hash must be the chain tip");

    let cl_refs = cl_ref_rows(&env.database.db_url);
    assert_eq!(
        cl_refs.len(),
        1,
        "exactly one refs/cl/* must exist after the 2-commit push: {cl_refs:?}"
    );
    let (_cl_ref_name, ref_commit, ref_tree) = &cl_refs[0];
    assert_eq!(
        ref_commit, &tip,
        "CL ref ref_commit_hash must be the chain tip"
    );
    assert_eq!(
        ref_tree, &tip_tree,
        "CL ref ref_tree_hash must be the chain tip tree"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_multicommit_multi_branch_mixed_status() {
    // plan-20260901 FC-08: extra non-delete branch commands are ng'd; the first
    // surviving branch may still finalize. The overall git push fails.
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let clone_name = "mc06-multibranch-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, clone_name]),
        "clone for multi-branch rejection",
    );
    for (key, value) in [
        ("user.name", "IT Git CLI"),
        ("user.email", "it-git-cli@example.invalid"),
    ] {
        git_cli::assert_git_success(
            &git_cli::git_cli(
                &env.case_dir,
                &token,
                &["-C", clone_name, "config", key, value],
            ),
            "git config identity",
        );
    }
    let branch = format!("mc06-mb-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "checkout", "-b", &branch],
        ),
        "create multi-branch source branch",
    );
    let clone = env.case_dir.join(clone_name);
    fs::write(clone.join("mc06-mb.txt"), b"mc06 multi-branch rejection\n").expect("write mb file");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "add", "mc06-mb.txt"],
        ),
        "git add mb file",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "commit", "-m", "mc06 multi-branch"],
        ),
        "git commit mb file",
    );
    let pushed_commit = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD"],
    );

    let before_cl = ls_remote_cl_refs(&env.case_dir, &token, &remote_url);
    let push = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &format!("HEAD:refs/heads/{branch}-a"),
            &format!("HEAD:refs/heads/{branch}-b"),
        ],
    );
    assert!(
        !push.status.success(),
        "a two-branch receive-pack must fail overall because the extra branch is ng; status={:?}\nstdout:\n{}\nstderr:\n{}",
        push.status,
        String::from_utf8_lossy(&push.stdout),
        String::from_utf8_lossy(&push.stderr)
    );
    let combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&push.stdout),
        String::from_utf8_lossy(&push.stderr)
    );
    assert!(
        combined.contains("at most one branch update"),
        "extra branch ng must state the v1 constraint; got:\n{combined}"
    );

    // Mixed status: the first surviving branch still creates a CL.
    let after_cl = ls_remote_cl_refs(&env.case_dir, &token, &remote_url);
    assert!(
        after_cl.len() > before_cl.len(),
        "the first branch of a mixed-status push must still create a CL ref; before={before_cl:?} after={after_cl:?}"
    );
    let cls = cl_rows_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER);
    assert_eq!(
        cls.len(),
        1,
        "exactly one CL for the surviving branch; got {cls:?}"
    );
    assert_eq!(cls[0].to_hash, pushed_commit);
    assert!(
        commit_auth_rows(&env.database.db_url)
            .iter()
            .any(|(s, _)| s == &pushed_commit),
        "the surviving branch must bind its tip"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_multicommit_mixed_delete_and_update_accepted() {
    // plan-20260827 MC-06 / ADR-MC-04 (Codex R1 P2): delete commands do not
    // count towards the one-branch-update limit — one receive-pack carrying a
    // delete plus a legitimate update is accepted; a delete-only push still
    // skips unpack entirely.
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let clone_name = "mc06-mixed-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, clone_name]),
        "clone for mixed delete+update case",
    );
    for (key, value) in [
        ("user.name", "IT Git CLI"),
        ("user.email", "it-git-cli@example.invalid"),
    ] {
        git_cli::assert_git_success(
            &git_cli::git_cli(
                &env.case_dir,
                &token,
                &["-C", clone_name, "config", key, value],
            ),
            "git config identity",
        );
    }
    let base_head = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "origin/main"],
    );
    let branch = format!("mc06-mixed-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "checkout", "-b", &branch],
        ),
        "create mixed-case branch",
    );
    let clone = env.case_dir.join(clone_name);
    fs::write(clone.join("mc06-mixed-1.txt"), b"mc06 mixed c1\n").expect("write c1 file");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "add", "mc06-mixed-1.txt"],
        ),
        "git add c1 file",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "commit", "-m", "mc06 mixed c1"],
        ),
        "commit c1",
    );
    let c1 = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD"],
    );

    // First push: creates the CL and its canonical `refs/cl/<cl.link>` ref.
    let refspec = format!("HEAD:refs/heads/{branch}");
    let push1 = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &refspec,
        ],
    );
    git_cli::assert_git_success(&push1, "first push creates the CL");
    let cl_refs = cl_ref_rows(&env.database.db_url);
    assert_eq!(cl_refs.len(), 1, "exactly one CL ref after the first push");
    let first_ref = cl_refs[0].0.clone();
    let first_tree = cl_refs[0].2.clone();
    assert_eq!(cl_refs[0].1, c1, "first CL ref must point at c1");

    // Seed a distinct stale CL ref to delete alongside the active branch
    // update (now that the active CL persists its canonical `refs/cl/<link>`
    // atomically, deleting that same ref while updating the same CL would
    // immediately recreate it at c2).
    let stale_ref = "refs/cl/MC06STALE";
    insert_cl_ref(&env.database.db_url, stale_ref, &c1, &first_tree);

    // c2 on top of c1.
    fs::write(clone.join("mc06-mixed-2.txt"), b"mc06 mixed c2\n").expect("write c2 file");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "add", "mc06-mixed-2.txt"],
        ),
        "git add c2 file",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "commit", "-m", "mc06 mixed c2"],
        ),
        "commit c2",
    );
    let c2 = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD"],
    );

    // ONE receive-pack: delete the stale CL ref + push the c2 update. The
    // delete must not trip the ADR-MC-04 multi-branch refusal.
    let mixed = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &format!(":{stale_ref}"),
            &refspec,
        ],
    );
    git_cli::assert_git_success(
        &mixed,
        "a receive-pack with one delete plus one update must be accepted",
    );

    // The delete took effect; the update advanced the CL and its canonical ref.
    let cl_refs = cl_ref_rows(&env.database.db_url);
    assert_eq!(
        cl_refs.len(),
        1,
        "exactly one CL ref after the mixed push: {cl_refs:?}"
    );
    assert_ne!(
        cl_refs[0].0, stale_ref,
        "the deleted CL ref must be gone: {cl_refs:?}"
    );
    assert_eq!(
        cl_refs[0].0, first_ref,
        "the active CL must retain its canonical refs/cl/<link>: {cl_refs:?}"
    );
    assert_eq!(cl_refs[0].1, c2, "the CL ref must advance to c2");
    let cls = cl_rows_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER);
    assert_eq!(cls.len(), 1, "still exactly one CL");
    assert_eq!(
        cls[0].from_hash, base_head,
        "CL from_hash stays frozen at the fork point"
    );
    assert_eq!(cls[0].to_hash, c2, "CL to_hash advances to c2");
    let remote_cls = ls_remote_cl_refs(&env.case_dir, &token, &remote_url);
    assert!(
        !remote_cls.iter().any(|r| r == stale_ref),
        "deleted CL ref must not be advertised: {remote_cls:?}"
    );
    assert!(
        remote_cls.iter().any(|r| r == &cl_refs[0].0),
        "the advanced CL ref must be advertised: {remote_cls:?}"
    );

    // Delete-only regression: skips unpack entirely and removes the ref.
    let second_ref = cl_refs[0].0.clone();
    let delete_only = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "push",
            "origin",
            &format!(":{second_ref}"),
        ],
    );
    git_cli::assert_git_success(&delete_only, "delete-only push must succeed");
    assert!(
        cl_ref_rows(&env.database.db_url).is_empty(),
        "delete-only push must remove the CL ref row"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_stale_delete_does_not_remove_updated_ref() {
    // plan-20260901 FC-09: a delete whose advertised old id no longer matches
    // must not remove a ref that moved after discovery.
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let clone_name = "fc09-cas-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, clone_name]),
        "clone for CAS delete",
    );
    for (key, value) in [
        ("user.name", "IT Git CLI"),
        ("user.email", "it-git-cli@example.invalid"),
    ] {
        git_cli::assert_git_success(
            &git_cli::git_cli(
                &env.case_dir,
                &token,
                &["-C", clone_name, "config", key, value],
            ),
            "git config identity",
        );
    }
    let branch = format!("fc09-cas-{}", std::process::id());
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "checkout", "-b", &branch],
        ),
        "create CAS source branch",
    );
    let clone = env.case_dir.join(clone_name);
    fs::write(clone.join("fc09-c1.txt"), b"fc09 c1\n").expect("write c1");
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "add", "fc09-c1.txt"],
        ),
        "git add c1",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &["-C", clone_name, "commit", "-m", "fc09 c1"],
        ),
        "commit c1",
    );
    let c1 = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD"],
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            &token,
            &[
                "-C",
                clone_name,
                "-c",
                "pack.window=0",
                "-c",
                "pack.depth=0",
                "push",
                "origin",
                &format!("HEAD:refs/heads/{branch}"),
            ],
        ),
        "first push opens the CL",
    );
    let cl_refs = cl_ref_rows(&env.database.db_url);
    assert_eq!(
        cl_refs.len(),
        1,
        "exactly one CL ref after the first push: {cl_refs:?}"
    );
    let cl_name = cl_refs[0].0.clone();
    assert_eq!(cl_refs[0].1, c1);

    // Simulate a racing writer that moved the same mega_refs row after the
    // client discovered c1. A second `HEAD:refs/heads/<branch>` push would
    // open a new CL rather than mutate this row.
    let moved = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    update_cl_ref_commit(&env.database.db_url, &cl_name, moved);
    let after_update = cl_ref_rows(&env.database.db_url);
    assert_eq!(after_update.len(), 1);
    assert_eq!(after_update[0].1, moved);

    let report = post_packless_receive_pack(port, &token, &c1, ZERO_SHA1, &cl_name);
    assert!(
        report.contains("moved since advertisement") || report.contains("ng "),
        "stale delete must ng; got:\n{report}"
    );
    let still = cl_ref_rows(&env.database.db_url);
    assert_eq!(still.len(), 1, "CAS miss must leave the updated CL ref");
    assert_eq!(
        still[0].1, moved,
        "updated tip {moved} must survive stale delete of {c1}"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_multicommit_cumulative_limit_rejected() {
    // plan-20260827 MC-06 / ADR-MC-07: the 250 bound applies to the CL's
    // cumulative (from_hash → to_hash) range. A 200-commit push opens the CL;
    // a follow-up 100-commit push is a legal increment on its own but crosses
    // the cumulative limit and must be rejected at push time, leaving the CL
    // and its ref untouched.
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let token = git_cli::resolve_seed_token();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    git_cli::seed_access_token(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER, &token);

    let remote_url = git_cli::mega2_http_repo_url(port);
    let clone_name = "mc06-cumulative-clone";
    git_cli::assert_git_success(
        &git_cli::git_cli(&env.case_dir, &token, &["clone", &remote_url, clone_name]),
        "clone for cumulative limit case",
    );
    for (key, value) in [
        ("user.name", "IT Git CLI"),
        ("user.email", "it-git-cli@example.invalid"),
    ] {
        git_cli::assert_git_success(
            &git_cli::git_cli(
                &env.case_dir,
                &token,
                &["-C", clone_name, "config", key, value],
            ),
            "git config identity",
        );
    }
    let base_head = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "origin/main"],
    );
    // All commits share the seed tree: the chain exercises commit-count limits
    // without packing 300 trees/blobs.
    let seed_tree = git_stdout(
        &env.case_dir,
        &token,
        &["-C", clone_name, "rev-parse", "HEAD^{tree}"],
    );
    let mut parent = base_head.clone();
    for i in 1..=200 {
        parent = git_stdout(
            &env.case_dir,
            &token,
            &[
                "-C",
                clone_name,
                "commit-tree",
                &seed_tree,
                "-p",
                &parent,
                "-m",
                &format!("mc06 cumulative {i}"),
            ],
        );
    }
    let tip200 = parent.clone();
    let branch = format!("mc06-cumulative-{}", std::process::id());

    let push200 = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &format!("{tip200}:refs/heads/{branch}"),
        ],
    );
    git_cli::assert_git_success(&push200, "the 200-commit push must pass the 250 bound");

    let cls = cl_rows_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER);
    assert_eq!(
        cls.len(),
        1,
        "the 200-commit push must create exactly one CL: {cls:?}"
    );
    let cl = &cls[0];
    assert_eq!(
        cl.from_hash, base_head,
        "CL from_hash must be the fork point"
    );
    assert_eq!(cl.to_hash, tip200, "CL to_hash must be the first push tip");
    let cl_refs = cl_ref_rows(&env.database.db_url);
    assert_eq!(
        cl_refs.len(),
        1,
        "exactly one refs/cl/* must exist after the 200-commit push: {cl_refs:?}"
    );

    // Second push: another 100 commits on top of the first tip — the increment
    // is legal, the cumulative range (300 > 250) is not.
    let mut mid_commit = String::new();
    for i in 201..=300 {
        parent = git_stdout(
            &env.case_dir,
            &token,
            &[
                "-C",
                clone_name,
                "commit-tree",
                &seed_tree,
                "-p",
                &parent,
                "-m",
                &format!("mc06 cumulative {i}"),
            ],
        );
        if i == 250 {
            mid_commit = parent.clone();
        }
    }
    let tip300 = parent.clone();
    let push300 = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &format!("{tip300}:refs/heads/{branch}"),
        ],
    );
    assert!(
        !push300.status.success(),
        "the 200+100 cumulative overflow push must be rejected; status={:?}\nstdout:\n{}\nstderr:\n{}",
        push300.status,
        String::from_utf8_lossy(&push300.stdout),
        String::from_utf8_lossy(&push300.stderr)
    );
    let combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&push300.stdout),
        String::from_utf8_lossy(&push300.stderr)
    );
    assert!(
        combined.contains("cumulative limit"),
        "cumulative rejection must name the limit; got:\n{combined}"
    );
    assert!(
        combined.contains("merge the current CL first or open a new CL"),
        "cumulative rejection must be actionable; got:\n{combined}"
    );

    // The rejected push must not move the CL or its ref.
    let cls_after = cl_rows_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER);
    assert_eq!(
        cls_after.len(),
        1,
        "the rejected push must not create a second CL"
    );
    assert_eq!(
        cls_after[0].to_hash, tip200,
        "the rejected push must not advance the CL to_hash"
    );
    let cl_refs_after = cl_ref_rows(&env.database.db_url);
    assert_eq!(
        cl_refs_after.len(),
        1,
        "the rejected push must not create a second CL ref: {cl_refs_after:?}"
    );
    assert_eq!(
        cl_refs_after[0].1, tip200,
        "the rejected push must not move the CL ref"
    );

    // Codex R1 P1-2 / R2: bindings follow acceptance — the accepted first
    // chain's commits are bound, the rejected second chain's are not.
    let bindings = commit_auth_rows(&env.database.db_url);
    assert!(
        bindings
            .iter()
            .any(|(s, u)| s == &tip200 && u.as_deref() == Some(git_cli::DEFAULT_GIT_AUTH_USER)),
        "the accepted 200-commit tip must be bound to the pusher"
    );
    for sha in [&mid_commit, &tip300] {
        assert!(
            !bindings.iter().any(|(s, _)| s == sha),
            "rejected chain commit {sha} must not be bound"
        );
    }

    // Codex R2 P1-1 (sticky rejection): a verbatim retry of the rejected push
    // re-carries the same 100 commits — all already stored from the rejected
    // attempt, so nothing is newly introduced — and must be rejected
    // identically, leaving CL, ref and bindings untouched.
    let push_retry = git_cli::git_cli(
        &env.case_dir,
        &token,
        &[
            "-C",
            clone_name,
            "-c",
            "pack.window=0",
            "-c",
            "pack.depth=0",
            "push",
            "origin",
            &format!("{tip300}:refs/heads/{branch}"),
        ],
    );
    assert!(
        !push_retry.status.success(),
        "a verbatim retry of the rejected push must be rejected (sticky); status={:?}\nstdout:\n{}\nstderr:\n{}",
        push_retry.status,
        String::from_utf8_lossy(&push_retry.stdout),
        String::from_utf8_lossy(&push_retry.stderr)
    );
    // Codex R3 P2: the retry must fail with the *byte-identical* server
    // diagnostic — not merely another message that mentions the limit.
    let first_rejection = remote_rejected_lines(&push300);
    let retry_rejection = remote_rejected_lines(&push_retry);
    assert!(
        !first_rejection.is_empty(),
        "the first rejection must carry a server diagnostic line; stderr:\n{}",
        String::from_utf8_lossy(&push300.stderr)
    );
    assert_eq!(
        first_rejection, retry_rejection,
        "a verbatim retry must fail with the byte-identical server diagnostic"
    );
    let cls_retry = cl_rows_for_user(&env.database.db_url, git_cli::DEFAULT_GIT_AUTH_USER);
    assert_eq!(cls_retry.len(), 1, "the retry must not create a second CL");
    assert_eq!(
        cls_retry[0].to_hash, tip200,
        "the retry must not advance the CL"
    );
    let cl_refs_retry = cl_ref_rows(&env.database.db_url);
    assert_eq!(cl_refs_retry.len(), 1, "the retry must not add a CL ref");
    assert_eq!(
        cl_refs_retry[0].1, tip200,
        "the retry must not move the CL ref"
    );
    assert_eq!(
        commit_auth_rows(&env.database.db_url),
        bindings,
        "the retry must not change commit_auths"
    );

    let status = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        status.success(),
        "service did not shut down cleanly: {status}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

fn collect_git_configs(root: &Path, out: &mut Vec<PathBuf>) {
    let entries = match fs::read_dir(root) {
        Ok(entries) => entries,
        Err(_) => return,
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.is_dir() {
            if path.file_name().is_some_and(|n| n == ".git") {
                let cfg = path.join("config");
                if cfg.is_file() {
                    out.push(cfg);
                }
            } else {
                collect_git_configs(&path, out);
            }
        }
    }
}

#[test]
fn integration_git_cli_failpath_clone_missing_repo_keeps_service_alive() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }

    let env = GitCliEnv::new();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);

    // Legacy-disallowed root repo: parse_git_protocol_path rejects it before any
    // empty-repo advertisement (monorepo otherwise serves arbitrary paths as empty).
    let missing_url = git_cli::mega2_http_url(port, "/third-party.git/");
    let clone_dir = "failpath-missing";

    let first = git_cli::git_cli_no_auth(&env.case_dir, &["clone", &missing_url, clone_dir]);
    // Remove any partial clone dir so the second attempt is byte-identical input.
    let _ = fs::remove_dir_all(env.case_dir.join(clone_dir));
    let second = git_cli::git_cli_no_auth(&env.case_dir, &["clone", &missing_url, clone_dir]);

    assert!(
        !first.status.success(),
        "clone of disallowed/missing repo must fail (status={:?} code={:?})\nstdout:\n{}\nstderr:\n{}",
        first.status,
        first.status.code(),
        String::from_utf8_lossy(&first.stdout),
        String::from_utf8_lossy(&first.stderr)
    );
    assert!(
        !second.status.success(),
        "repeat clone of disallowed/missing repo must fail (status={:?})",
        second.status
    );

    let msg1 = format!(
        "{}\n{}",
        String::from_utf8_lossy(&first.stdout),
        String::from_utf8_lossy(&first.stderr)
    );
    let msg2 = format!(
        "{}\n{}",
        String::from_utf8_lossy(&second.stdout),
        String::from_utf8_lossy(&second.stderr)
    );
    assert_eq!(
        normalize_git_cli_error(&msg1),
        normalize_git_cli_error(&msg2),
        "missing-repo clone error must be stable across identical inputs\nfirst:\n{msg1}\nsecond:\n{msg2}"
    );
    // Fixed substring from the real git client against the 400 rejection.
    const STABLE_ERR: &str = "The requested URL returned error: 400";
    assert!(
        msg1.contains(STABLE_ERR),
        "missing-repo clone error must contain `{STABLE_ERR}`, got:\n{msg1}"
    );

    // Liveness probe before teardown (VER reads MEGA2_IT_LIVENESS_FILE).
    service.assert_alive();
    let status = http_status(port, "/api/openapi.json");
    assert_eq!(
        status, 200,
        "service must still answer HTTP 200 after missing-repo clone failure"
    );
    let pid = service.pid();
    git_cli::append_evidence_line(
        "MEGA2_IT_LIVENESS_FILE",
        &format!("status={status} pid={pid}"),
    );
    // PID must still be alive at evidence time.
    service.assert_alive();

    let exit = service.shutdown_via_sigint(Duration::from_secs(60));
    assert!(
        exit.success(),
        "service did not shut down cleanly: {exit}\nstderr:\n{}",
        read_log(&stderr_path),
    );
}

#[test]
fn integration_git_cli_v2_missing_path_empty() {
    assert_ne!(
        std::env::var("MEGA2_IT_SKIP_GIT_CLI").ok().as_deref(),
        Some("1"),
        "HP-16 requires the Git CLI runner; MEGA2_IT_SKIP_GIT_CLI=1 is not permitted"
    );
    git_cli::require_git_cli_runner();

    let env = GitCliEnv::new();
    let (mut service, port, _stdout_path, stderr_path) = boot_service_http(&env);
    let request_url =
        git_cli::mega2_host_http_url(port, "/project/hp16-missing.git/git-upload-pack");
    let repo_url = git_cli::mega2_http_url(port, "/project/hp16-missing.git/");
    let response_path = env.temp_dir.path().join("hp16-ls-refs-response");

    let curl = Command::new("curl")
        .args([
            "-sS",
            "--max-time",
            "30",
            "-X",
            "POST",
            "-H",
            "Git-Protocol: version=2",
            "-H",
            "Content-Type: application/x-git-upload-pack-request",
            "--data-binary",
            "0014command=ls-refs\n0001000csymrefs\n0000",
            "-o",
            response_path.to_str().expect("UTF-8 response path"),
            "-w",
            "%{http_code}",
            &request_url,
        ])
        .output()
        .expect("run v2 ls-refs curl");
    let curl_status = String::from_utf8_lossy(&curl.stdout).trim().to_owned();
    let curl_body = fs::read(&response_path).unwrap_or_default();
    let step1 = curl.status.success() && curl_status == "200" && curl_body == b"0000";

    let ls_remote = git_cli::git_cli_no_auth(
        &env.case_dir,
        &["-c", "protocol.version=2", "ls-remote", &repo_url],
    );
    let step2 = ls_remote.status.success() && ls_remote.stdout.is_empty();

    let clone_dir = "hp16-empty";
    let clone = git_cli::git_cli_no_auth(
        &env.case_dir,
        &["-c", "protocol.version=2", "clone", &repo_url, clone_dir],
    );
    let for_each_ref = git_cli::git_cli_no_auth(&env.case_dir, &["-C", clone_dir, "for-each-ref"]);
    let clone_stderr = String::from_utf8_lossy(&clone.stderr);
    let step3 = clone.status.success()
        && clone_stderr.contains("You appear to have cloned an empty repository")
        && for_each_ref.status.success()
        && for_each_ref.stdout.is_empty();

    let shutdown = service.shutdown_via_sigint(Duration::from_secs(60));

    assert!(
        step1 && step2 && step3 && shutdown.success(),
        "hp16 step1={}\nhttp_status={curl_status:?} curl_exit={:?} response={:?} curl_stderr={}\n\
         hp16 step2={}\nls_remote_exit={:?} stdout={:?} stderr={}\n\
         hp16 step3={}\nclone_exit={:?} clone_stderr={} for_each_ref_exit={:?} for_each_ref_stdout={:?} for_each_ref_stderr={}\n\
         service_shutdown_exit={:?} service_stderr={}",
        if step1 { "PASS" } else { "FAIL" },
        curl.status.code(),
        String::from_utf8_lossy(&curl_body),
        String::from_utf8_lossy(&curl.stderr),
        if step2 { "PASS" } else { "FAIL" },
        ls_remote.status.code(),
        String::from_utf8_lossy(&ls_remote.stdout),
        String::from_utf8_lossy(&ls_remote.stderr),
        if step3 { "PASS" } else { "FAIL" },
        clone.status.code(),
        clone_stderr,
        for_each_ref.status.code(),
        String::from_utf8_lossy(&for_each_ref.stdout),
        String::from_utf8_lossy(&for_each_ref.stderr),
        shutdown.code(),
        read_log(&stderr_path),
    );
}

fn normalize_git_cli_error(combined: &str) -> String {
    combined
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .collect::<Vec<_>>()
        .join("\n")
}

fn http_status(port: u16, path: &str) -> u16 {
    let url = git_cli::mega2_host_http_url(port, path);
    let mut command = Command::new("curl");
    command.args([
        "-sS",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "--max-time",
        "15",
        &url,
    ]);
    let output = command.output().expect("curl liveness probe");
    assert!(
        output.status.success(),
        "curl liveness failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8_lossy(&output.stdout)
        .trim()
        .parse()
        .unwrap_or_else(|_| panic!("bad http code from curl: {:?}", output.stdout))
}

fn ls_remote_cl_refs(case_dir: &Path, token: &str, remote_url: &str) -> Vec<String> {
    ls_remote_refs(case_dir, token, remote_url, "refs/cl/*")
}

fn ls_remote_refs(case_dir: &Path, token: &str, remote_url: &str, pattern: &str) -> Vec<String> {
    let output = git_cli::git_cli(case_dir, token, &["ls-remote", remote_url, pattern]);
    git_cli::assert_git_success(&output, &format!("ls-remote {pattern}"));
    String::from_utf8_lossy(&output.stdout)
        .lines()
        .filter_map(|line| line.split_whitespace().nth(1).map(str::to_string))
        .collect()
}

fn snapshot_workdir(root: &Path) -> BTreeMap<Vec<u8>, Vec<u8>> {
    let mut out = BTreeMap::new();
    snapshot_workdir_rec(root, root, &mut out);
    out
}

fn snapshot_workdir_rec(root: &Path, dir: &Path, out: &mut BTreeMap<Vec<u8>, Vec<u8>>) {
    for entry in fs::read_dir(dir).unwrap_or_else(|err| panic!("read_dir {}: {err}", dir.display()))
    {
        let entry = entry.expect("dir entry");
        let path = entry.path();
        let name = entry.file_name();
        if name == ".git" {
            continue;
        }
        if path.is_dir() {
            snapshot_workdir_rec(root, &path, out);
            continue;
        }
        let rel = path.strip_prefix(root).expect("path under root");
        let rel_key = path_bytes(rel);
        let bytes = fs::read(&path).unwrap_or_else(|err| panic!("read {}: {err}", path.display()));
        out.insert(rel_key, bytes);
    }
}

fn path_bytes(path: &Path) -> Vec<u8> {
    // Linux-only harness: compare path bytes without lossy Windows mapping.
    use std::os::unix::ffi::OsStrExt;
    path.as_os_str().as_bytes().to_vec()
}

/// Complete expected worktree for `MegaModelConverter::init` against the review sample
/// `config/config-review.toml` monorepo settings (`admin = ["benjamin_747"]`, the eight
/// `root_dirs`). Kept in sync with `src/jupiter/utils/converter.rs::init_trees`.
fn expected_init_monorepo_fixture() -> BTreeMap<Vec<u8>, Vec<u8>> {
    let mut out = BTreeMap::new();
    for dir in [
        "third-party",
        "project",
        "doc",
        "artifact",
        "release",
        "model",
        "data",
        "toolchains",
    ] {
        out.insert(
            path_bytes(Path::new(&format!("{dir}/.gitkeep"))),
            format!("Placeholder file for /{dir} directory").into_bytes(),
        );
    }
    out.insert(path_bytes(Path::new(".buckroot")), Vec::new());
    out.insert(
        path_bytes(Path::new(".buckconfig")),
        expected_buckconfig_bytes(),
    );
    out.insert(
        path_bytes(Path::new("toolchains/BUCK")),
        br#"load("@prelude//toolchains:demo.bzl", "system_demo_toolchains")

# All the default toolchains, suitable for a quick demo or early prototyping.
# Most real projects should copy/paste the implementation to configure them.
system_demo_toolchains()
"#
        .to_vec(),
    );
    out.insert(
        path_bytes(Path::new(".mega_cedar.json")),
        expected_mega_cedar_json_bytes(),
    );
    out
}

fn expected_buckconfig_bytes() -> Vec<u8> {
    let cells = [
        "  root = .",
        "  prelude = prelude",
        "  toolchains = toolchains",
        "  buckal = toolchains/buckal-bundles",
        "  none = none",
    ]
    .join("\n");
    format!(
        r#"[cells]
{cells}

[cell_aliases]
  config = prelude
  ovr_config = prelude
  fbcode = none
  fbsource = none
  fbcode_macros = none
  buck = none

# Uses a copy of the prelude bundled with the buck2 binary. You can alternatively delete this
# section and vendor a copy of the prelude to the `prelude` directory of your project.
[external_cells]
  prelude = bundled

[parser]
  target_platform_detector_spec = target:root//...->prelude//platforms:default \
    target:prelude//...->prelude//platforms:default \
    target:toolchains//...->prelude//platforms:default

[build]
  execution_platforms = prelude//platforms:default
  default_target_platforms = prelude//platforms:default
"#
    )
    .into_bytes()
}

fn expected_mega_cedar_json_bytes() -> Vec<u8> {
    // Mirrors `contract::policy::entitystore::generate_entity(["benjamin_747"], "/")`.
    let json = serde_json::json!({
        "users": {
            "User::\"benjamin_747\"": {
                "euid": "User::\"benjamin_747\"",
                "parents": ["UserGroup::\"admin\""]
            }
        },
        "repos": {
            "Repository::\"/\"": {
                "euid": "Repository::\"/\"",
                "is_private": true,
                "admins": "UserGroup::\"admin\"",
                "maintainers": "UserGroup::\"matainer\"",
                "readers": "UserGroup::\"reader\"",
                "parents": []
            }
        },
        "user_groups": {
            "UserGroup::\"admin\"": {
                "euid": "UserGroup::\"admin\"",
                "parents": ["UserGroup::\"matainer\""]
            },
            "UserGroup::\"matainer\"": {
                "euid": "UserGroup::\"matainer\"",
                "parents": ["UserGroup::\"reader\""]
            },
            "UserGroup::\"reader\"": {
                "euid": "UserGroup::\"reader\"",
                "parents": []
            }
        },
        "changelists": {},
        "issues": {}
    });
    serde_json::to_string_pretty(&json)
        .expect("serialize expected cedar entity")
        .into_bytes()
}

/// Generate `/.mega_cedar.json` content granting the given users admin
/// membership (mirrors `contract::policy::entitystore::generate_entity`).
fn authz_json_with_admins(admins: &[&str]) -> Vec<u8> {
    let mut users = serde_json::Map::new();
    for admin in admins {
        let key = format!("User::\"{admin}\"");
        users.insert(
            key.clone(),
            serde_json::json!({
                "euid": key,
                "parents": ["UserGroup::\"admin\""]
            }),
        );
    }
    let json = serde_json::json!({
        "users": users,
        "repos": {
            "Repository::\"/\"": {
                "euid": "Repository::\"/\"",
                "is_private": true,
                "admins": "UserGroup::\"admin\"",
                "maintainers": "UserGroup::\"matainer\"",
                "readers": "UserGroup::\"reader\"",
                "parents": []
            }
        },
        "user_groups": {
            "UserGroup::\"admin\"": {
                "euid": "UserGroup::\"admin\"",
                "parents": ["UserGroup::\"matainer\""]
            },
            "UserGroup::\"matainer\"": {
                "euid": "UserGroup::\"matainer\"",
                "parents": ["UserGroup::\"reader\""]
            },
            "UserGroup::\"reader\"": {
                "euid": "UserGroup::\"reader\"",
                "parents": []
            }
        },
        "changelists": {},
        "issues": {}
    });
    serde_json::to_vec_pretty(&json).expect("serialize authz json")
}

/// Query the most recently created CL link for a username (UN-16 e2e: the
/// admin's push creates a CL; the merge API needs its link).
fn latest_cl_link_for_user(db_url: &str, username: &str) -> String {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB for CL link: {err}"));
        let username_sql = username.replace('\'', "''");
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "SELECT link FROM mega_cl WHERE username = '{username_sql}' \
                     ORDER BY id DESC LIMIT 1"
                ),
            ))
            .await
            .expect("query latest CL link")
            .expect("CL row exists for admin push");
        row.try_get("", "link").expect("link column")
    })
}

/// Run a git command expected to succeed and return its trimmed stdout.
fn git_stdout(case_dir: &Path, token: &str, git_args: &[&str]) -> String {
    let output = git_cli::git_cli(case_dir, token, git_args);
    git_cli::assert_git_success(&output, &format!("git {}", git_args.join(" ")));
    String::from_utf8_lossy(&output.stdout).trim().to_string()
}

/// One `mega_cl` row as the MC-06 assertions need it.
#[derive(Debug)]
struct ClRow {
    link: String,
    from_hash: String,
    to_hash: String,
    status: String,
}

/// All CL rows of a user on the root repo path, in creation order (MC-06 e2e:
/// chain pushes must create/update exactly one CL).
fn cl_rows_for_user(db_url: &str, username: &str) -> Vec<ClRow> {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB for CL rows: {err}"));
        let username_sql = username.replace('\'', "''");
        let rows = db
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "SELECT link, from_hash, to_hash, status::text AS status FROM mega_cl \
                     WHERE username = '{username_sql}' AND path = '/' ORDER BY id"
                ),
            ))
            .await
            .unwrap_or_else(|err| panic!("query CL rows: {err}"));
        rows.iter()
            .map(|row| ClRow {
                link: row.try_get("", "link").expect("link column"),
                from_hash: row.try_get("", "from_hash").expect("from_hash column"),
                to_hash: row.try_get("", "to_hash").expect("to_hash column"),
                status: row.try_get("", "status").expect("status column"),
            })
            .collect()
    })
}

/// All `refs/cl/*` rows on the root repo path as `(ref_name, ref_commit_hash,
/// ref_tree_hash)`, in name order (MC-06 e2e). Located by `is_cl` rather than
/// by CL link: the push-side CL ref name is generated independently of the CL
/// row's link (pre-existing behavior — see `fetch_or_new_cl_link` vs
/// `create_new_cl`), so the two cannot be joined by name.
fn insert_cl_ref(db_url: &str, ref_name: &str, commit: &str, tree: &str) {
    let ref_sql = ref_name.replace('\'', "''");
    let commit_sql = commit.replace('\'', "''");
    let tree_sql = tree.replace('\'', "''");
    let id = 9_000_000_000_001_i64 + i64::from(std::process::id());
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB to insert CL ref: {err}"));
        execute_postgres(
            &db,
            format!(
                "INSERT INTO mega_refs (id, path, ref_name, ref_commit_hash, ref_tree_hash, created_at, updated_at, is_cl) \
                 VALUES ({id}, '/', '{ref_sql}', '{commit_sql}', '{tree_sql}', NOW(), NOW(), true)"
            ),
        )
        .await;
    });
}

fn update_cl_ref_commit(db_url: &str, ref_name: &str, commit: &str) {
    let ref_sql = ref_name.replace('\'', "''");
    let commit_sql = commit.replace('\'', "''");
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB to move CL ref: {err}"));
        execute_postgres(
            &db,
            format!(
                "UPDATE mega_refs SET ref_commit_hash = '{commit_sql}' \
                 WHERE path = '/' AND is_cl AND ref_name = '{ref_sql}'"
            ),
        )
        .await;
    });
}

fn cl_ref_rows(db_url: &str) -> Vec<(String, String, String)> {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB for CL ref rows: {err}"));
        let rows = db
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT ref_name, ref_commit_hash, ref_tree_hash FROM mega_refs \
                 WHERE path = '/' AND is_cl ORDER BY ref_name"
                    .to_string(),
            ))
            .await
            .unwrap_or_else(|err| panic!("query CL ref rows: {err}"));
        rows.iter()
            .map(|row| {
                (
                    row.try_get("", "ref_name").expect("ref_name column"),
                    row.try_get("", "ref_commit_hash")
                        .expect("ref_commit_hash column"),
                    row.try_get("", "ref_tree_hash")
                        .expect("ref_tree_hash column"),
                )
            })
            .collect()
    })
}

/// All `commit_auths` rows as `(commit_sha, matched_username)`, ordered by sha
/// (Codex R1 P1-2 e2e pins: accepted chains bind their commits post-finalize;
/// rejected pushes leave the table untouched).
fn commit_auth_rows(db_url: &str) -> Vec<(String, Option<String>)> {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB for commit_auths: {err}"));
        let rows = db
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT commit_sha, matched_username FROM commit_auths ORDER BY commit_sha"
                    .to_string(),
            ))
            .await
            .unwrap_or_else(|err| panic!("query commit_auths: {err}"));
        rows.iter()
            .map(|row| {
                (
                    row.try_get("", "commit_sha").expect("commit_sha column"),
                    row.try_get("", "matched_username")
                        .expect("matched_username column"),
                )
            })
            .collect()
    })
}

/// Full-row snapshot of `commit_auths`, each row formatted with every column
/// and ordered by id (Codex R3 P1: an empty-pack idempotent re-push must leave
/// every field — `matched_at` included — byte-identical).
fn commit_auth_snapshot(db_url: &str) -> Vec<String> {
    with_runtime(async {
        let db = Database::connect(db_url).await.unwrap_or_else(|err| {
            panic!("connect integration DB for commit_auths snapshot: {err}")
        });
        let rows = db
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT id, commit_sha, matched_username, is_anonymous, \
                 matched_at::text AS matched_txt, created_at::text AS created_txt \
                 FROM commit_auths ORDER BY id"
                    .to_string(),
            ))
            .await
            .unwrap_or_else(|err| panic!("snapshot commit_auths: {err}"));
        rows.iter()
            .map(|row| {
                let id: String = row.try_get("", "id").expect("id column");
                let sha: String = row.try_get("", "commit_sha").expect("commit_sha column");
                let user: Option<String> = row
                    .try_get("", "matched_username")
                    .expect("matched_username column");
                let anon: bool = row
                    .try_get("", "is_anonymous")
                    .expect("is_anonymous column");
                let matched: Option<String> = row.try_get("", "matched_txt").expect("matched_txt");
                let created: Option<String> = row.try_get("", "created_txt").expect("created_txt");
                format!("{id}|{sha}|{user:?}|{anon}|{matched:?}|{created:?}")
            })
            .collect()
    })
}

/// The server's per-ref rejection lines from a failed push
/// (`! [remote rejected] <ref> (<reason>)` on stderr) — Codex R3 P2: a
/// verbatim retry must carry the byte-identical server diagnostic.
fn remote_rejected_lines(output: &std::process::Output) -> Vec<String> {
    String::from_utf8_lossy(&output.stderr)
        .lines()
        .filter(|line| line.contains("[remote rejected]"))
        .map(str::to_string)
        .collect()
}

/// Create the active filter used by the push-driven worker smoke.
fn insert_active_view_filter(
    db_url: &str,
    id: i64,
    canonical_spec: &str,
    expected_filter_id: &str,
) {
    let actual_filter_id = hex::encode(sha2::Sha256::digest(
        format!("mega-view-filter/v1\n{canonical_spec}").as_bytes(),
    ));
    assert_eq!(
        actual_filter_id, expected_filter_id,
        "filter id golden vector"
    );
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB for view filter: {err}"));
        db.execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!(
                "INSERT INTO mega_view_filter (id, filter_id, canonical_spec, algo_version, object_format, src_paths, push_enabled, projected_seq, ready_seq, warming_since, last_access_at, created_at) VALUES ({id}, '{actual_filter_id}', '{canonical_spec}', 1, 'sha1', '[\"/project/foo\"]'::jsonb, true, 0, NULL, now(), NULL, now())"
            ),
        ))
        .await
        .unwrap_or_else(|err| panic!("insert active view filter: {err}"));
    });
}

/// Wait for a C-segment signal to let the worker project the current root tip.
/// `ready_seq` records the first covered root, so later advances deliberately
/// preserve it; only warmup needs to require an initial ready value.
fn wait_for_view_projection(db_url: &str, filter_id: i64, require_ready: bool) -> i64 {
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        let snapshot = with_runtime(async {
            let db = Database::connect(db_url)
                .await
                .unwrap_or_else(|err| panic!("connect integration DB for view status: {err}"));
            let row = db
                .query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    format!(
                        "SELECT filter.projected_seq, filter.ready_seq, COALESCE((SELECT MAX(seq) FROM mega_view_root_chain), 0) AS tip, (SELECT commit_id FROM mega_view_root_chain ORDER BY seq DESC LIMIT 1) AS tail_commit, (SELECT ref_commit_hash FROM mega_refs WHERE path = '/' AND ref_name = 'refs/heads/main' AND NOT is_cl LIMIT 1) AS main_commit, (SELECT COUNT(*)::bigint FROM mega_view_commit_map WHERE filter_pk = {filter_id}) AS map_count FROM mega_view_filter filter WHERE filter.id = {filter_id}"
                    ),
                ))
                .await
                .unwrap_or_else(|err| panic!("query view projection status: {err}"))
                .unwrap_or_else(|| panic!("view filter {filter_id} missing"));
            (
                row.try_get::<i64>("", "projected_seq")
                    .expect("projected_seq"),
                row.try_get::<Option<i64>>("", "ready_seq")
                    .expect("ready_seq"),
                row.try_get::<i64>("", "tip").expect("tip"),
                row.try_get::<Option<String>>("", "tail_commit")
                    .expect("tail_commit"),
                row.try_get::<Option<String>>("", "main_commit")
                    .expect("main_commit"),
                row.try_get::<i64>("", "map_count").expect("map_count"),
            )
        });
        if snapshot.0 == snapshot.2
            && snapshot.3 == snapshot.4
            && (!require_ready || snapshot.1.is_some())
        {
            return snapshot.5;
        }
        assert!(
            Instant::now() < deadline,
            "view filter {filter_id} did not catch up before deadline: projected={}, ready={:?}, tip={}, tail={:?}, main={:?}, maps={}",
            snapshot.0,
            snapshot.1,
            snapshot.2,
            snapshot.3,
            snapshot.4,
            snapshot.5,
        );
        sleep(Duration::from_millis(100));
    }
}

fn root_chain_count(db_url: &str) -> i64 {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB for root count: {err}"));
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT COUNT(*)::bigint AS count FROM mega_view_root_chain".to_owned(),
            ))
            .await
            .unwrap_or_else(|err| panic!("count root chain: {err}"))
            .expect("root chain count row");
        row.try_get("", "count").expect("root chain count")
    })
}

/// `(ref_commit_hash, ref_tree_hash)` of one `mega_refs` row, if it exists.
fn ref_commit_tree(db_url: &str, path: &str, ref_name: &str) -> Option<(String, String)> {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB for ref row: {err}"));
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "SELECT ref_commit_hash, ref_tree_hash FROM mega_refs \
                     WHERE path = '{path}' AND ref_name = '{ref_name}'"
                ),
            ))
            .await
            .unwrap_or_else(|err| panic!("query ref row {ref_name}: {err}"));
        row.map(|row| {
            (
                row.try_get("", "ref_commit_hash").expect("ref_commit_hash"),
                row.try_get("", "ref_tree_hash").expect("ref_tree_hash"),
            )
        })
    })
}

/// Distinct `file_path` values stored for a blob id (MC-06 e2e: files
/// introduced or renamed by non-first chain commits must be indexed).
fn blob_file_paths(db_url: &str, blob_id: &str) -> Vec<String> {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB for blob rows: {err}"));
        let rows = db
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("SELECT DISTINCT file_path FROM mega_blob WHERE blob_id = '{blob_id}'"),
            ))
            .await
            .unwrap_or_else(|err| panic!("query blob file_path for {blob_id}: {err}"));
        rows.iter()
            .map(|row| row.try_get("", "file_path").expect("file_path column"))
            .collect()
    })
}

/// Parsed `parents_id` of a `mega_commit` row (MC-06 e2e: the merge commit on
/// `refs/heads/main` must be single-parent, ADR-MC-01).
fn commit_parents(db_url: &str, commit_id: &str) -> Vec<String> {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB for commit row: {err}"));
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("SELECT parents_id::text AS parents FROM mega_commit WHERE commit_id = '{commit_id}'"),
            ))
            .await
            .unwrap_or_else(|err| panic!("query commit parents for {commit_id}: {err}"))
            .unwrap_or_else(|| panic!("mega_commit row {commit_id} must exist"));
        let parents: String = row.try_get("", "parents").expect("parents column");
        serde_json::from_str(&parents)
            .unwrap_or_else(|err| panic!("parse parents_id of {commit_id}: {err}"))
    })
}

fn isolated_command(current_dir: &Path, base_dir: &Path, cache_dir: &Path) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_mega2"));
    command
        .current_dir(current_dir)
        .env_clear()
        .env("MEGA_BASE_DIR", base_dir)
        .env("MEGA_CACHE_DIR", cache_dir)
        .env("RUST_BACKTRACE", "0");
    if let Some(path) = std::env::var_os("PATH") {
        command.env("PATH", path);
    }
    if let Some(ld_library_path) = std::env::var_os("LD_LIBRARY_PATH") {
        command.env("LD_LIBRARY_PATH", ld_library_path);
    }
    command
}

fn integration_postgres_url() -> String {
    std::env::var("MEGA_DATABASE__DB_URL").unwrap_or_else(|_| DEFAULT_POSTGRES_URL.to_string())
}

fn integration_redis_url() -> String {
    snowflake::redis_url()
}

fn database_url_for_name(admin_url: &str, db_name: &str) -> String {
    let mut url = url::Url::parse(admin_url).unwrap_or_else(|_| {
        panic!("MEGA_DATABASE__DB_URL must be a valid PostgreSQL URL for integration tests")
    });
    url.set_path(db_name);
    url.to_string()
}

async fn execute_postgres(db: &sea_orm::DatabaseConnection, sql: String) {
    db.execute_raw(Statement::from_string(DatabaseBackend::Postgres, sql))
        .await
        .unwrap_or_else(|_| panic!("failed to prepare integration PostgreSQL database"));
}

fn with_runtime<T>(future: impl std::future::Future<Output = T>) -> T {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("tokio runtime")
        .block_on(future)
}

fn reserve_free_port() -> u16 {
    git_cli::reserve_ephemeral_port()
}

fn create_log_file(path: &Path) -> fs::File {
    fs::File::create(path).expect("create service log file")
}

fn read_log(path: &Path) -> String {
    let mut file = match fs::File::open(path) {
        Ok(file) => file,
        Err(_) => return String::new(),
    };
    let mut buf = String::new();
    let _ = file.read_to_string(&mut buf);
    buf
}

// ---------------------------------------------------------------------------
// plan-20260923 FU-08: `mega2 path provision` — the thin CLI client of
// `POST /api/v1/path/provision`, run as the real binary without `--config`;
// the token comes only from MEGA2_TOKEN (ADR-FU-05 item 4).
// ---------------------------------------------------------------------------

const FU08_TOKEN: &str = "fu08-cli-token-value";

fn fu08_cli(env: &GitCliEnv, port: u16, path: &str, token: Option<&str>) -> std::process::Output {
    let mut command = isolated_command(env.temp_dir.path(), &env.base_dir, &env.cache_dir);
    command.args([
        "path",
        "provision",
        "--server",
        &format!("http://{}:{port}", git_cli::HOST_LOOPBACK),
        path,
    ]);
    if let Some(token) = token {
        command.env("MEGA2_TOKEN", token);
    }
    command.output().expect("run mega2 path provision")
}

fn fu08_stdout(output: &std::process::Output) -> String {
    String::from_utf8_lossy(&output.stdout).trim().to_owned()
}

fn fu08_stderr(output: &std::process::Output) -> String {
    String::from_utf8_lossy(&output.stderr).trim().to_owned()
}

fn fu08_trunk_none() -> (GitCliEnv, ServiceProcess, u16) {
    let env = GitCliEnv::new();
    let (service, port, _stdout, _stderr) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    (env, service, port)
}

#[test]
fn path_provision_cli_created() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let (env, mut service, port) = fu08_trunk_none();
    let output = fu08_cli(&env, port, "/project/fu08-created", None);
    assert!(output.status.success(), "{}", fu08_stderr(&output));
    let line = fu08_stdout(&output);
    assert!(
        line.starts_with("created /project/fu08-created (") && line.ends_with(')'),
        "{line}"
    );

    // The command reads no config: a missing MEGA_CONFIG and an empty base
    // dir are fine, and nothing (no default etc/config.toml) is created there.
    let fresh = tempfile::tempdir().expect("fresh base dir");
    let base = fresh.path().join("base");
    let cache = fresh.path().join("cache");
    let output = isolated_command(fresh.path(), &base, &cache)
        .env("MEGA_CONFIG", fresh.path().join("nonexistent/config.toml"))
        .args([
            "path",
            "provision",
            "--server",
            &format!("http://{}:{port}", git_cli::HOST_LOOPBACK),
            "/project/fu08-created",
        ])
        .output()
        .expect("run mega2 path provision without config");
    assert!(output.status.success(), "{}", fu08_stderr(&output));
    assert_eq!(fu08_stdout(&output), "already exists /project/fu08-created");
    assert!(!base.exists(), "no base dir content may be created");
    assert!(!fresh.path().join("nonexistent").exists());
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success()
    );
}

#[test]
fn path_provision_cli_exists() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let (env, mut service, port) = fu08_trunk_none();
    let first = fu08_cli(&env, port, "/project/fu08-exists", None);
    assert!(first.status.success(), "{}", fu08_stderr(&first));
    let second = fu08_cli(&env, port, "/project/fu08-exists", None);
    assert!(second.status.success(), "{}", fu08_stderr(&second));
    assert_eq!(fu08_stdout(&second), "already exists /project/fu08-exists");
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success()
    );
}

#[test]
fn path_provision_cli_rejects() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let (env, mut service, port) = fu08_trunk_none();
    let output = fu08_cli(&env, port, "/vendor/fu08", None);
    assert_eq!(output.status.code(), Some(1), "{}", fu08_stderr(&output));
    assert!(
        fu08_stderr(&output).starts_with("MONO_PATH_NOT_ALLOWED: "),
        "{}",
        fu08_stderr(&output)
    );
    assert!(fu08_stdout(&output).is_empty());
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success()
    );
}

#[test]
fn path_provision_cli_token_env_only() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::with_config_append(&format!(
        r#"
[git]
push_auth = "token"
ssh_receive_pack = false
[[git.push_tokens]]
name = "fu08"
token = "{FU08_TOKEN}"
"#
    ));
    let (mut service, port, _stdout, _stderr) =
        boot_service_http_with_env(&env, None, None, &[("MEGA_MONOREPO__PUSH_POLICY", "trunk")]);
    let denied = fu08_cli(&env, port, "/project/fu08-token", None);
    assert_eq!(denied.status.code(), Some(1), "{}", fu08_stderr(&denied));
    assert!(
        fu08_stderr(&denied).contains("authentication required"),
        "{}",
        fu08_stderr(&denied)
    );
    let wrong = fu08_cli(&env, port, "/project/fu08-token", Some("not-the-token"));
    assert_eq!(wrong.status.code(), Some(1), "{}", fu08_stderr(&wrong));
    let allowed = fu08_cli(&env, port, "/project/fu08-token", Some(FU08_TOKEN));
    assert!(allowed.status.success(), "{}", fu08_stderr(&allowed));
    assert!(fu08_stdout(&allowed).starts_with("created /project/fu08-token ("));
    for output in [&denied, &wrong, &allowed] {
        let all = format!("{}{}", fu08_stdout(output), fu08_stderr(output));
        assert!(!all.contains(FU08_TOKEN), "token must not be echoed: {all}");
        assert!(
            !all.contains("not-the-token"),
            "token must not be echoed: {all}"
        );
    }
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success()
    );
}

#[test]
fn path_provision_cli_then_two_pushes() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let (env, mut service, port) = fu08_trunk_none();
    let case_dir = env.case_dir.as_path();
    let path = "/project/fu08/journey";
    let output = fu08_cli(&env, port, path, None);
    assert!(output.status.success(), "{}", fu08_stderr(&output));

    let url = trunk_subpath_url(port, path);
    git_ok_no_auth(case_dir, &["clone", &url, "fu08-journey"]);
    configure_git_identity_no_auth(case_dir, "fu08-journey");
    for (n, subject) in [(1, "fu08 first push"), (2, "fu08 second push")] {
        fs::write(
            case_dir.join("fu08-journey").join(format!("file{n}.txt")),
            format!("{n}\n"),
        )
        .expect("write journey file");
        git_ok_no_auth(case_dir, &["-C", "fu08-journey", "add", "."]);
        git_ok_no_auth(case_dir, &["-C", "fu08-journey", "commit", "-m", subject]);
        let pushed = trunk_push(case_dir, "fu08-journey");
        git_cli::assert_git_success(&pushed, subject);
    }

    git_ok_no_auth(case_dir, &["clone", &url, "fu08-journey-reclone"]);
    let subjects = git_stdout_no_auth(
        case_dir,
        &["-C", "fu08-journey-reclone", "log", "--format=%s"],
    );
    let lines: Vec<&str> = subjects.lines().collect();
    assert_eq!(
        &lines[..2],
        ["fu08 second push", "fu08 first push"],
        "{subjects}"
    );
    let files = git_stdout_no_auth(case_dir, &["-C", "fu08-journey-reclone", "ls-files"]);
    for file in ["file1.txt", "file2.txt", ".gitkeep"] {
        assert!(files.lines().any(|f| f == file), "{file} in {files}");
    }
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success()
    );
}

// ---------------------------------------------------------------------------
// plan-20260923 FU-09: retrying an orphan push gets the first-push rejection
// again (ADR-FU-07), instead of drifting to a chain-topology error.
// ---------------------------------------------------------------------------

/// The `(reason)` of the `! [remote rejected]` line of a failed push.
fn fu09_rejection_reason(output: &std::process::Output) -> String {
    let stderr = String::from_utf8_lossy(&output.stderr);
    stderr
        .lines()
        .find(|line| line.contains("[remote rejected]"))
        .and_then(|line| line.split_once('(').map(|(_, rest)| rest))
        .map(|rest| rest.trim_end().trim_end_matches(')').to_owned())
        .unwrap_or_else(|| panic!("no remote rejection in:\n{stderr}"))
}

#[test]
fn orphan_retry_same_rejection() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (mut service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    git_ok_no_auth(case_dir, &["init", "-b", "main", "fu09-orphan"]);
    configure_git_identity_no_auth(case_dir, "fu09-orphan");
    fs::write(case_dir.join("fu09-orphan").join("orphan.txt"), "orphan\n").expect("write");
    git_ok_no_auth(case_dir, &["-C", "fu09-orphan", "add", "orphan.txt"]);
    git_ok_no_auth(
        case_dir,
        &["-C", "fu09-orphan", "commit", "-m", "fu09 orphan"],
    );
    let url = trunk_subpath_url(port, "/project/fu09");

    let mut reasons = Vec::new();
    for attempt in 0..2 {
        let output = trunk_host_git(
            case_dir,
            &[
                "-C",
                "fu09-orphan",
                "push",
                "--no-thin",
                &url,
                "HEAD:refs/heads/main",
            ],
        );
        assert!(
            !output.status.success(),
            "attempt {attempt} must be rejected"
        );
        reasons.push(fu09_rejection_reason(&output));
    }
    assert_eq!(
        reasons[0], reasons[1],
        "retry must repeat the first rejection"
    );
    // FU-10: on trunk an orphan chain under an allowed root is a path that
    // has not been provisioned yet.
    assert!(
        reasons[0].starts_with("MONO_PATH_UNINITIALIZED: \"/project/fu09\""),
        "{reasons:?}"
    );
    for reason in &reasons {
        assert!(
            !reason.contains("is not on the first-parent chain"),
            "{reason}"
        );
        assert!(!reason.contains("push chain is broken"), "{reason}");
    }
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "shutdown failed\n{}",
        read_log(&stderr_path)
    );
}

// ---------------------------------------------------------------------------
// plan-20260923 FU-13: a mounted ImportRepo takes further pushes (ordinary Git
// semantics: fast-forward, --force, new branches); branch commands of one push
// land or fail together, tags stand alone.
// ---------------------------------------------------------------------------

fn fu13_commit(case_dir: &Path, repo: &str, content: &str, message: &str) -> String {
    fs::write(case_dir.join(repo).join("file.txt"), content).expect("write");
    git_ok_no_auth(case_dir, &["-C", repo, "add", "file.txt"]);
    git_ok_no_auth(case_dir, &["-C", repo, "commit", "-m", message]);
    git_stdout_no_auth(case_dir, &["-C", repo, "rev-parse", "HEAD"])
}

fn fu13_push(case_dir: &Path, repo: &str, url: &str, refspecs: &[&str]) -> std::process::Output {
    let mut args = vec!["-C", repo, "push", "--no-thin", url];
    args.extend_from_slice(refspecs);
    trunk_host_git(case_dir, &args)
}

fn fu13_ls_remote(case_dir: &Path, url: &str) -> Vec<(String, String)> {
    let output = trunk_host_git(case_dir, &["ls-remote", url]);
    git_cli::assert_git_success(&output, "ls-remote");
    String::from_utf8_lossy(&output.stdout)
        .lines()
        .filter_map(|line| line.split_once('\t'))
        .map(|(id, name)| (name.to_owned(), id.to_owned()))
        .collect()
}

fn fu13_remote_ref(case_dir: &Path, url: &str, name: &str) -> Option<String> {
    fu13_ls_remote(case_dir, url)
        .into_iter()
        .find(|(ref_name, _)| ref_name == name)
        .map(|(_, id)| id)
}

#[test]
fn import_repo_incremental_updates() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    let url = trunk_subpath_url(port, "/third-party/fu13-inc");
    git_ok_no_auth(case_dir, &["init", "-b", "main", "fu13-inc"]);
    configure_git_identity_no_auth(case_dir, "fu13-inc");
    fu13_commit(case_dir, "fu13-inc", "v1\n", "v1");
    let first = fu13_push(case_dir, "fu13-inc", &url, &["HEAD:refs/heads/main"]);
    git_cli::assert_git_success(&first, "first ImportRepo push");

    // The second fast-forward push used to fail at the mount step (E7).
    let v2 = fu13_commit(case_dir, "fu13-inc", "v2\n", "v2");
    let second = fu13_push(case_dir, "fu13-inc", &url, &["HEAD:refs/heads/main"]);
    git_cli::assert_git_success(&second, "second ImportRepo push");
    assert_eq!(fu13_remote_ref(case_dir, &url, "refs/heads/main"), Some(v2));
    git_ok_no_auth(case_dir, &["clone", &url, "fu13-inc-clone"]);
    let content =
        fs::read_to_string(case_dir.join("fu13-inc-clone").join("file.txt")).expect("read clone");
    assert_eq!(content, "v2\n");

    let feature = fu13_push(case_dir, "fu13-inc", &url, &["HEAD:refs/heads/feature"]);
    git_cli::assert_git_success(&feature, "new branch push");
    let heads: Vec<String> = fu13_ls_remote(case_dir, &url)
        .into_iter()
        .map(|(name, _)| name)
        .filter(|name| name.starts_with("refs/heads/"))
        .collect();
    assert!(heads.contains(&"refs/heads/main".to_owned()), "{heads:?}");
    assert!(
        heads.contains(&"refs/heads/feature".to_owned()),
        "{heads:?}"
    );
    fu10_shutdown(service, &stderr_path);
}

fn layer3_http_boot() -> (GitCliEnv, ServiceProcess, u16, PathBuf) {
    let env = GitCliEnv::with_config_append(
        "\n[git]\nanonymous_access = true\npush_auth = \"token\"\nssh_receive_pack = false\n[[git.push_tokens]]\nname = \"hp20\"\ntoken = \"hp20-local-token\"\npaths = [\"/\"]\n",
    );
    let extra = [
        ("MEGA_MONOREPO__PUSH_POLICY", "trunk"),
        ("MEGA_GIT__PUSH_AUTH", "token"),
        ("MEGA_GIT__ANONYMOUS_ACCESS", "true"),
        ("MEGA_GIT__SSH_RECEIVE_PACK", "false"),
        ("MEGA_VIEWS__ENABLED", "true"),
        ("MEGA_VIEWS__WORKER_INTERVAL_SECS", "3600"),
        ("MEGA_VIEWS__MAX_CONCURRENT_COLD_STARTS", "1"),
    ];
    let (service, port, _, err) = boot_service_http_with_env(&env, Some("off"), None, &extra);
    (env, service, port, err)
}

fn hp22_http_boot() -> (GitCliEnv, ServiceProcess, u16, PathBuf) {
    assert!(!git_cli::git_cli_skip_requested());
    git_cli::require_git_cli_runner();
    let env = GitCliEnv::new();
    let mut extra = trunk_boot_env().to_vec();
    extra.extend([
        ("MEGA_VIEWS__ENABLED", "true"),
        ("MEGA_VIEWS__ALLOW_ANONYMOUS_REGISTER", "true"),
    ]);
    let (service, port, _, err) = boot_service_http_with_env(&env, Some("off"), None, &extra);
    (env, service, port, err)
}

fn hp23_host_git_input(case_dir: &Path, repo: &str, args: &[&str], input: &[u8]) -> String {
    let mut child = Command::new("git")
        .current_dir(case_dir)
        .args(["-C", repo])
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child.stdin.take().unwrap().write_all(input).unwrap();
    let output = child.wait_with_output().unwrap();
    git_cli::assert_git_success(&output, "HP-23 fixture git");
    String::from_utf8(output.stdout).unwrap().trim().to_owned()
}

fn hp23_http_fixture(
    case_dir: &Path,
    port: u16,
    db_url: &str,
) -> (String, Vec<(String, String)>, String, String) {
    git_ok_no_auth(
        case_dir,
        &["clone", &trunk_subpath_url(port, "/project"), "hp23-source"],
    );
    configure_git_identity_no_auth(case_dir, "hp23-source");
    for name in ["mode", "gbk", "ok", "miss/d"] {
        let file = if name == "miss/d" {
            "hp23-only-in-miss-d.txt"
        } else {
            "good.txt"
        };
        let path = case_dir
            .join("hp23-source")
            .join(format!("hp23-{name}"))
            .join(file);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, name).unwrap();
    }
    git_ok_no_auth(
        case_dir,
        &[
            "-C",
            "hp23-source",
            "add",
            "hp23-mode",
            "hp23-gbk",
            "hp23-ok",
            "hp23-miss",
        ],
    );
    git_ok_no_auth(case_dir, &["-C", "hp23-source", "commit", "-m", "HP23 R1"]);
    git_cli::assert_git_success(&trunk_push(case_dir, "hp23-source"), "HP-23 R1 push");
    let blob = git_stdout_no_auth(
        case_dir,
        &["-C", "hp23-source", "rev-parse", "HEAD:hp23-mode/good.txt"],
    );
    let mode_input = format!("100664 blob {blob}\tmode.txt\n");
    let mode_tree =
        hp23_host_git_input(case_dir, "hp23-source", &["mktree"], mode_input.as_bytes());
    let gbk_input = format!("100644 blob {blob}\t\"\\304\\343\\272\\303.txt\"\n");
    let gbk_tree = hp23_host_git_input(case_dir, "hp23-source", &["mktree"], gbk_input.as_bytes());
    let ok_tree = git_stdout_no_auth(
        case_dir,
        &["-C", "hp23-source", "rev-parse", "HEAD:hp23-ok"],
    );
    let miss_tree = git_stdout_no_auth(
        case_dir,
        &["-C", "hp23-source", "rev-parse", "HEAD:hp23-miss"],
    );
    let prior_root = git_stdout_no_auth(case_dir, &["-C", "hp23-source", "ls-tree", "HEAD"]);
    let root_input = prior_root
        .lines()
        .map(|line| {
            let name = line.rsplit_once('\t').unwrap().1;
            let replacement = match name {
                "hp23-mode" => Some(&mode_tree),
                "hp23-gbk" => Some(&gbk_tree),
                "hp23-ok" => Some(&ok_tree),
                "hp23-miss" => Some(&miss_tree),
                _ => None,
            };
            replacement.map_or_else(
                || format!("{line}\n"),
                |id| format!("040000 tree {id}\t{name}\n"),
            )
        })
        .collect::<String>();
    let root_tree =
        hp23_host_git_input(case_dir, "hp23-source", &["mktree"], root_input.as_bytes());
    let parent = git_stdout_no_auth(case_dir, &["-C", "hp23-source", "rev-parse", "HEAD"]);
    let r2 = hp23_host_git_input(
        case_dir,
        "hp23-source",
        &["commit-tree", &root_tree, "-p", &parent, "-m", "HP23 R2"],
        b"",
    );
    git_ok_no_auth(
        case_dir,
        &["-C", "hp23-source", "update-ref", "refs/heads/main", &r2],
    );
    git_cli::assert_git_success(&trunk_push(case_dir, "hp23-source"), "HP-23 R2 push");
    let rows = with_runtime(async {
        let db = Database::connect(db_url).await.unwrap();
        let mut rows = Vec::new();
        for id in [&mode_tree, &gbk_tree] {
            let row = db
                .query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    format!("SELECT sub_trees FROM mega_tree WHERE tree_id = '{id}'"),
                ))
                .await
                .unwrap()
                .expect("L0 tree row");
            let bytes: Vec<u8> = row.try_get("", "sub_trees").unwrap();
            let actual = git_internal::hash::ObjectHash::from_type_and_data_for_kind(
                git_internal::hash::HashKind::Sha1,
                git_internal::internal::object::types::ObjectType::Tree,
                &bytes,
            )
            .unwrap();
            assert_ne!(actual.to_string(), *id, "L0 fixture must be noncanonical");
            rows.push(id.to_owned());
        }
        rows
    });
    let mut views = Vec::new();
    for (name, spec) in [
        ("mode", ":/project/hp23-mode"),
        ("gbk", ":/project/hp23-gbk:prefix=p"),
        ("ok", ":/project/hp23-ok"),
        ("miss", ":/project/hp23-miss"),
    ] {
        let id = hp22_register(port, &format!("hp23-{name}"), spec);
        hp22_wait_lag_zero(port, &id);
        views.push((name.to_owned(), id));
    }
    assert_eq!(rows, vec![mode_tree.clone(), gbk_tree.clone()]);
    (r2, views, mode_tree, gbk_tree)
}

#[test]
fn integration_git_cli_view_precheck_not_our_ref() {
    let (env, mut service, port, err) = hp22_http_boot();
    let (root_tip, views, _, _) = hp23_http_fixture(&env.case_dir, port, &env.database.db_url);
    let ok = &views.iter().find(|(name, _)| name == "ok").unwrap().1;
    let url = git_cli::mega2_http_url(port, &format!("/.filter/{ok}.git"));
    git_cli::assert_git_success(
        &git_cli::git_cli_no_auth(&env.case_dir, &["init", "hp23-fetch"]),
        "HP-23 init fetch client",
    );
    let output = git_cli::git_cli_no_auth(
        &env.case_dir,
        &[
            "-C",
            "hp23-fetch",
            "-c",
            "protocol.version=2",
            "fetch",
            &url,
            &root_tip,
        ],
    );
    assert!(!output.status.success(), "{output:?}");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains(&format!(
            "remote error: upload-pack: not our ref {root_tip}"
        )),
        "{stderr}"
    );
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "{}",
        read_log(&err)
    );
}

#[test]
fn integration_git_cli_view_precheck_l0_clone() {
    let (env, mut service, port, err) = hp22_http_boot();
    let (_, views, mode_tree, gbk_tree) =
        hp23_http_fixture(&env.case_dir, port, &env.database.db_url);
    for (name, id) in &views {
        if name == "miss" {
            continue;
        }
        let url = git_cli::mega2_http_url(port, &format!("/.filter/{id}.git"));
        for version in ["0", "2"] {
            let clone = format!("hp23-{name}-v{version}");
            let output = git_cli::git_cli_no_auth(
                &env.case_dir,
                &[
                    "-c",
                    &format!("protocol.version={version}"),
                    "clone",
                    &url,
                    &clone,
                ],
            );
            let stderr = String::from_utf8_lossy(&output.stderr);
            if name == "ok" {
                git_cli::assert_git_success(&output, "HP-23 control clone");
            } else {
                assert!(!output.status.success(), "{output:?}");
                let tree_id = if name == "mode" {
                    &mode_tree
                } else {
                    &gbk_tree
                };
                assert!(
                    stderr.contains("remote error:") && stderr.contains(tree_id),
                    "{stderr}"
                );
                assert!(
                    stderr.contains("tree ")
                        && stderr.contains("does not match its stored entries"),
                    "{stderr}"
                );
                assert!(
                    !stderr.contains("did not send all necessary objects"),
                    "{stderr}"
                );
            }
        }
    }
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "{}",
        read_log(&err)
    );
}

fn hp22_register(port: u16, name: &str, spec: &str) -> String {
    let response = reqwest::blocking::Client::builder()
        .no_proxy()
        .build()
        .unwrap()
        .post(git_cli::mega2_host_http_url(
            port,
            "/api/v1/views?wait=true",
        ))
        .json(&serde_json::json!({"name": name, "filter_spec": spec}))
        .send()
        .unwrap();
    let status = response.status();
    let body: serde_json::Value = response.json().unwrap();
    assert!(status.is_success(), "register {spec}: {status} {body}");
    assert_eq!(body["data"]["ready"], true, "{body}");
    body["data"]["filter_id"].as_str().unwrap().to_owned()
}

fn hp22_wait_lag_zero(port: u16, filter_id: &str) {
    let client = reqwest::blocking::Client::builder()
        .no_proxy()
        .build()
        .unwrap();
    let path = format!("/api/v1/views/{filter_id}");
    let deadline = Instant::now() + Duration::from_secs(60);
    loop {
        let response = client
            .get(git_cli::mega2_host_http_url(port, &path))
            .send()
            .unwrap();
        if response.status().is_success() {
            let body: serde_json::Value = response.json().unwrap();
            if body["data"]["lag_commits"] == 0 {
                return;
            }
        }
        assert!(
            Instant::now() < deadline,
            "view {filter_id} did not catch up"
        );
        sleep(Duration::from_millis(250));
    }
}

fn hp22_source_commit(case_dir: &Path, relative_path: &str, message: &str) {
    let path = case_dir.join("hp22-source").join(relative_path);
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(&path, b"contents1\n").unwrap();
    git_ok_no_auth(case_dir, &["-C", "hp22-source", "add", relative_path]);
    git_ok_no_auth(case_dir, &["-C", "hp22-source", "commit", "-m", message]);
    git_cli::assert_git_success(&trunk_push(case_dir, "hp22-source"), "HP-22 trunk push");
}

fn hp22_fetch_with_trace(case_dir: &Path, clone: &str, v0: bool) {
    let old = git_cli::git_cli_no_auth(case_dir, &["-C", clone, "rev-parse", "origin/main"]);
    git_cli::assert_git_success(&old, "HP-22 old view tip");
    let old = String::from_utf8(old.stdout).unwrap().trim().to_owned();
    let project = git_cli::compose_project();
    let discovered = Command::new("docker")
        .args([
            "ps",
            "-q",
            "--filter",
            &format!("label=com.docker.compose.project={project}"),
            "--filter",
            "label=com.docker.compose.service=git-cli",
            "--filter",
            "status=running",
        ])
        .output()
        .unwrap();
    assert!(discovered.status.success(), "{discovered:?}");
    let container = String::from_utf8(discovered.stdout).unwrap();
    let container = container.trim();
    assert!(!container.is_empty() && !container.contains('\n'));
    let relative = case_dir.strip_prefix(git_cli::git_cli_workdir()).unwrap();
    let workdir = format!("/work/{}", relative.display());
    let mut command = Command::new("timeout");
    command.args([
        "-k",
        "5",
        "105",
        "docker",
        "exec",
        "-w",
        &workdir,
        "-e",
        "GIT_TRACE_PACKET=1",
        "-e",
        "GIT_TERMINAL_PROMPT=0",
        "-e",
        "GIT_ASKPASS=true",
        "-e",
        "GIT_CONFIG_COUNT=1",
        "-e",
        "GIT_CONFIG_KEY_0=credential.helper",
        "-e",
        "GIT_CONFIG_VALUE_0=",
        container,
        "git",
        "-C",
        clone,
    ]);
    if v0 {
        command.args(["-c", "protocol.version=0"]);
    }
    let output = command.arg("fetch").output().unwrap();
    git_cli::assert_git_success(&output, "HP-22 traced fetch");
    let trace = String::from_utf8_lossy(&output.stderr);
    assert!(
        trace.lines().any(|line| line.contains("> have ")),
        "fetch must send have: {trace}"
    );
    let range = format!("{old}..origin/main");
    let advanced =
        git_cli::git_cli_no_auth(case_dir, &["-C", clone, "rev-list", "--count", &range]);
    git_cli::assert_git_success(&advanced, "HP-22 view tip advancement");
    assert_eq!(advanced.stdout, b"1\n");
}

fn hp22_assert_view_clone(case_dir: &Path, port: u16, filter_id: &str, case: &str) {
    let path = if case == "prefix" {
        "/.view/hp22-prefix@1.git".to_owned()
    } else {
        format!("/.filter/{filter_id}.git")
    };
    let url = git_cli::mega2_http_url(port, &path);
    let log_expected =
        fs::read_to_string(format!("tests/fixtures/views/josh_proxy/{case}.log")).unwrap();
    let tree_expected =
        fs::read_to_string(format!("tests/fixtures/views/josh_proxy/{case}.tree")).unwrap();
    for (label, v0) in [("v0", true), ("v2", false)] {
        let clone = format!("hp22-{case}-{label}");
        let mut args = Vec::new();
        if v0 {
            args.extend(["-c", "protocol.version=0"]);
        }
        args.extend(["clone", &url, &clone]);
        git_cli::assert_git_success(
            &git_cli::git_cli_no_auth(case_dir, &args),
            "HP-22 view clone",
        );
        let log =
            git_cli::git_cli_no_auth(case_dir, &["-C", &clone, "log", "--graph", "--pretty=%s"]);
        git_cli::assert_git_success(&log, "HP-22 view log");
        assert_eq!(log.stdout, log_expected.as_bytes());
        let tree = git_cli::git_cli_no_auth(
            case_dir,
            &["-C", &clone, "ls-tree", "-r", "--name-only", "HEAD"],
        );
        git_cli::assert_git_success(&tree, "HP-22 view tree");
        assert_eq!(tree.stdout, tree_expected.as_bytes());
        git_cli::assert_git_success(
            &git_cli::git_cli_no_auth(case_dir, &["-C", &clone, "fsck", "--strict"]),
            "HP-22 view fsck",
        );
    }
}

#[test]
fn integration_git_cli_view_pack_http_josh_proxy() {
    let (env, mut service, port, err) = hp22_http_boot();
    let case_dir = env.case_dir.as_path();
    git_ok_no_auth(
        case_dir,
        &["clone", &trunk_subpath_url(port, "/project"), "hp22-source"],
    );
    configure_git_identity_no_auth(case_dir, "hp22-source");
    for (case, first) in [
        ("subtree", "sub1/file1"),
        ("subsubtree", "sub1/subsub/file1"),
        ("prefix", "sub1/file1"),
    ] {
        hp22_source_commit(case_dir, &format!("hp22-{case}/{first}"), "add file1");
        hp22_source_commit(case_dir, &format!("hp22-{case}/sub2/file2"), "add file2");
        let spec = match case {
            "subtree" => ":/project/hp22-subtree/sub1",
            "subsubtree" => ":/project/hp22-subsubtree/sub1/subsub",
            _ => ":/project/hp22-prefix:prefix=pre",
        };
        let filter_id = hp22_register(port, &format!("hp22-{case}"), spec);
        hp22_wait_lag_zero(port, &filter_id);
        hp22_assert_view_clone(case_dir, port, &filter_id, case);
        let third = if case == "subsubtree" {
            "sub1/subsub/file3"
        } else {
            "sub1/file3"
        };
        hp22_source_commit(case_dir, &format!("hp22-{case}/{third}"), "add file3");
        hp22_wait_lag_zero(port, &filter_id);
        let expected_log =
            fs::read(format!("tests/fixtures/views/josh_proxy/{case}.fetch.log")).unwrap();
        let expected_tree =
            fs::read(format!("tests/fixtures/views/josh_proxy/{case}.fetch.tree")).unwrap();
        for (label, v0) in [("v0", true), ("v2", false)] {
            let clone = format!("hp22-{case}-{label}");
            let mut args = vec!["-C", clone.as_str()];
            if v0 {
                args.extend(["-c", "protocol.version=0"]);
            }
            args.push("fetch");
            git_cli::assert_git_success(
                &git_cli::git_cli_no_auth(case_dir, &args),
                "HP-22 Josh fetch",
            );
            git_cli::assert_git_success(
                &git_cli::git_cli_no_auth(
                    case_dir,
                    &["-C", &clone, "merge", "--ff-only", "@{upstream}"],
                ),
                "HP-22 Josh fast forward",
            );
            let log = git_cli::git_cli_no_auth(
                case_dir,
                &["-C", &clone, "log", "--graph", "--pretty=%s"],
            );
            git_cli::assert_git_success(&log, "HP-22 Josh fetched log");
            assert_eq!(log.stdout, expected_log);
            let tree = git_cli::git_cli_no_auth(
                case_dir,
                &["-C", &clone, "ls-tree", "-r", "--name-only", "HEAD"],
            );
            git_cli::assert_git_success(&tree, "HP-22 Josh fetched tree");
            assert_eq!(tree.stdout, expected_tree);
            git_cli::assert_git_success(
                &git_cli::git_cli_no_auth(case_dir, &["-C", &clone, "fsck", "--strict"]),
                "HP-22 Josh fetched fsck",
            );
        }
    }
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "{}",
        read_log(&err)
    );
}

#[test]
fn integration_git_cli_view_pack_http_fetch_after_trunk_push() {
    let (env, mut service, port, err) = hp22_http_boot();
    let case_dir = env.case_dir.as_path();
    git_ok_no_auth(
        case_dir,
        &["clone", &trunk_subpath_url(port, "/project"), "hp22-source"],
    );
    configure_git_identity_no_auth(case_dir, "hp22-source");
    hp22_source_commit(case_dir, "hp22-fetch/file1", "add file1");
    let id = hp22_register(port, "hp22-fetch", ":/project/hp22-fetch");
    hp22_wait_lag_zero(port, &id);
    let url = git_cli::mega2_http_url(port, &format!("/.filter/{id}.git"));
    for (clone, v0) in [("hp22-fetch-v0", true), ("hp22-fetch-v2", false)] {
        let mut args = Vec::new();
        if v0 {
            args.extend(["-c", "protocol.version=0"]);
        }
        args.extend(["clone", &url, clone]);
        git_cli::assert_git_success(
            &git_cli::git_cli_no_auth(case_dir, &args),
            "HP-22 initial clone",
        );
    }
    git_ok_no_auth(
        case_dir,
        &[
            "clone",
            &git_cli::mega2_host_http_url(port, "/project/hp22-fetch.git"),
            "hp22-subpath",
        ],
    );
    configure_git_identity_no_auth(case_dir, "hp22-subpath");
    fs::write(case_dir.join("hp22-subpath/file2"), b"contents2\n").unwrap();
    git_ok_no_auth(case_dir, &["-C", "hp22-subpath", "add", "file2"]);
    git_ok_no_auth(
        case_dir,
        &["-C", "hp22-subpath", "commit", "-m", "add file2"],
    );
    git_cli::assert_git_success(
        &trunk_push(case_dir, "hp22-subpath"),
        "HP-22 N=1 subpath push",
    );
    hp22_wait_lag_zero(port, &id);
    for (clone, v0) in [("hp22-fetch-v0", true), ("hp22-fetch-v2", false)] {
        hp22_fetch_with_trace(case_dir, clone, v0);
        git_cli::assert_git_success(
            &git_cli::git_cli_no_auth(
                case_dir,
                &["-C", clone, "merge", "--ff-only", "@{upstream}"],
            ),
            "HP-22 fast forward",
        );
        let tree = git_cli::git_cli_no_auth(
            case_dir,
            &["-C", clone, "ls-tree", "-r", "--name-only", "HEAD"],
        );
        git_cli::assert_git_success(&tree, "HP-22 fetched tree");
        assert_eq!(tree.stdout, b"file1\nfile2\n");
    }
    for file in ["file3", "file4"] {
        let path = case_dir.join("hp22-subpath").join(file);
        fs::write(path, format!("{file}\n")).unwrap();
        git_ok_no_auth(case_dir, &["-C", "hp22-subpath", "add", file]);
        git_ok_no_auth(
            case_dir,
            &["-C", "hp22-subpath", "commit", "-m", &format!("add {file}")],
        );
    }
    git_cli::assert_git_success(
        &trunk_push(case_dir, "hp22-subpath"),
        "HP-22 N>1 trunk push",
    );
    hp22_wait_lag_zero(port, &id);
    for (clone, v0) in [("hp22-fetch-v0", true), ("hp22-fetch-v2", false)] {
        hp22_fetch_with_trace(case_dir, clone, v0);
    }
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "{}",
        read_log(&err)
    );
}

#[test]
fn integration_git_cli_view_pack_http_clone_ready_empty() {
    let (_env, mut service, port, err) = hp22_http_boot();
    let id = hp22_register(port, "hp22-empty", ":/project/hp22-absent");
    hp22_wait_lag_zero(port, &id);
    let path = format!("/.filter/{id}.git");
    let response = reqwest::blocking::Client::builder()
        .no_proxy()
        .build()
        .unwrap()
        .post(git_cli::mega2_host_http_url(
            port,
            &format!("{path}/git-upload-pack"),
        ))
        .header("Git-Protocol", "version=2")
        .header("Content-Type", "application/x-git-upload-pack-request")
        .body("0014command=ls-refs\n0001000csymrefs\n0000")
        .send()
        .unwrap();
    assert_eq!(response.status(), reqwest::StatusCode::OK);
    assert_eq!(response.bytes().unwrap().as_ref(), b"0000");
    let url = git_cli::mega2_http_url(port, &path);
    let env = _env;
    for (clone, v0) in [("hp22-empty-v0", true), ("hp22-empty-v2", false)] {
        let mut args = Vec::new();
        if v0 {
            args.extend(["-c", "protocol.version=0"]);
        }
        args.extend(["clone", &url, clone]);
        let result = git_cli::git_cli_no_auth(&env.case_dir, &args);
        git_cli::assert_git_success(&result, "HP-22 empty view clone");
        assert!(
            String::from_utf8_lossy(&result.stderr)
                .contains("You appear to have cloned an empty repository")
        );
        let refs = git_cli::git_cli_no_auth(&env.case_dir, &["-C", clone, "for-each-ref"]);
        git_cli::assert_git_success(&refs, "HP-22 empty view refs");
        assert!(refs.stdout.is_empty());
    }
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "{}",
        read_log(&err)
    );
}

#[test]
fn integration_git_cli_view_pack_http_clone_depth_filter_400() {
    let (env, mut service, port, err) = hp22_http_boot();
    let case_dir = env.case_dir.as_path();
    git_ok_no_auth(
        case_dir,
        &["clone", &trunk_subpath_url(port, "/project"), "hp22-source"],
    );
    configure_git_identity_no_auth(case_dir, "hp22-source");
    hp22_source_commit(case_dir, "hp22-depth/seed.txt", "seed depth");
    let id = hp22_register(port, "hp22-depth", ":/project/hp22-depth");
    hp22_wait_lag_zero(port, &id);
    let url = git_cli::mega2_http_url(port, &format!("/.filter/{id}.git"));
    for (name, options) in [
        (
            "v0-depth",
            vec!["-c", "protocol.version=0", "clone", "--depth", "1"],
        ),
        ("v2-depth", vec!["clone", "--depth", "1"]),
        ("v2-filter", vec!["clone", "--filter=blob:none"]),
    ] {
        let mut args = options;
        args.extend([url.as_str(), name]);
        let result = git_cli::git_cli_no_auth(case_dir, &args);
        assert!(!result.status.success(), "{result:?}");
        assert!(
            String::from_utf8_lossy(&result.stderr).contains("RPC failed; HTTP 400"),
            "{result:?}"
        );
    }
    for (name, v0) in [("v0-control", true), ("v2-control", false)] {
        let mut args = Vec::new();
        if v0 {
            args.extend(["-c", "protocol.version=0"]);
        }
        args.extend(["clone", &url, name]);
        git_cli::assert_git_success(
            &git_cli::git_cli_no_auth(case_dir, &args),
            "HP-22 control clone",
        );
    }
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "{}",
        read_log(&err)
    );
}

#[test]
fn integration_git_cli_view_pack_http_clone_gitlink() {
    let (env, mut service, port, err) = hp22_http_boot();
    let case_dir = env.case_dir.as_path();
    git_ok_no_auth(
        case_dir,
        &["clone", &trunk_subpath_url(port, "/project"), "hp22-source"],
    );
    configure_git_identity_no_auth(case_dir, "hp22-source");
    let gitlink = "1".repeat(40);
    git_ok_no_auth(
        case_dir,
        &[
            "-C",
            "hp22-source",
            "update-index",
            "--add",
            "--cacheinfo",
            &format!("160000,{gitlink},hp22-gitlink/submodule"),
        ],
    );
    let tree = git_stdout_no_auth(case_dir, &["-C", "hp22-source", "write-tree"]);
    let parent = git_stdout_no_auth(case_dir, &["-C", "hp22-source", "rev-parse", "HEAD"]);
    let commit = git_stdout_no_auth(
        case_dir,
        &[
            "-C",
            "hp22-source",
            "commit-tree",
            &tree,
            "-p",
            &parent,
            "-m",
            "add gitlink",
        ],
    );
    git_ok_no_auth(
        case_dir,
        &[
            "-C",
            "hp22-source",
            "push",
            "--no-thin",
            "origin",
            &format!("{commit}:refs/heads/main"),
        ],
    );
    let id = hp22_register(port, "hp22-gitlink", ":/project/hp22-gitlink");
    hp22_wait_lag_zero(port, &id);
    let url = git_cli::mega2_http_url(port, &format!("/.filter/{id}.git"));
    for (clone, v0) in [("hp22-gitlink-v0", true), ("hp22-gitlink-v2", false)] {
        let mut args = Vec::new();
        if v0 {
            args.extend(["-c", "protocol.version=0"]);
        }
        args.extend(["clone", &url, clone]);
        git_cli::assert_git_success(
            &git_cli::git_cli_no_auth(case_dir, &args),
            "HP-22 gitlink clone",
        );
        let tree = git_cli::git_cli_no_auth(case_dir, &["-C", clone, "ls-tree", "-r", "HEAD"]);
        git_cli::assert_git_success(&tree, "HP-22 gitlink tree");
        assert_eq!(
            tree.stdout,
            format!("160000 commit {gitlink}\tsubmodule\n").as_bytes()
        );
    }
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "{}",
        read_log(&err)
    );
}

fn layer3_http_execute(env: &GitCliEnv, statement: Statement) {
    with_runtime(async {
        let db = Database::connect(&env.database.db_url).await.unwrap();
        db.execute_raw(statement).await.unwrap();
    });
}

fn layer3_http_git(
    case_dir: &Path,
    port: u16,
    path: &str,
    v0: bool,
    symref: bool,
) -> std::process::Output {
    let remote = git_cli::mega2_http_url(port, path);
    let mut args = Vec::new();
    if v0 {
        args.extend(["-c", "protocol.version=0"]);
    }
    args.push("ls-remote");
    if symref {
        args.push("--symref");
    }
    args.push(&remote);
    git_cli::git_cli_no_auth(case_dir, &args)
}

fn layer3_http_seed_project(env: &GitCliEnv, port: u16) {
    let remote = git_cli::mega2_http_url(port, "/project");
    git_cli::assert_git_success(
        &git_cli::git_cli_no_auth(&env.case_dir, &["clone", &remote, "hp20-project"]),
        "HP-20 clone project",
    );
    fs::write(env.case_dir.join("hp20-project/hp20.txt"), b"hp20\n").unwrap();
    git_cli::assert_git_success(
        &git_cli::git_cli_no_auth(&env.case_dir, &["-C", "hp20-project", "add", "hp20.txt"]),
        "HP-20 add file",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli_no_auth(
            &env.case_dir,
            &[
                "-c",
                "user.name=HP20",
                "-c",
                "user.email=hp20@example.invalid",
                "-C",
                "hp20-project",
                "commit",
                "-m",
                "HP-20 source commit",
            ],
        ),
        "HP-20 commit",
    );
    git_cli::assert_git_success(
        &git_cli::git_cli(
            &env.case_dir,
            "hp20-local-token",
            &[
                "-C",
                "hp20-project",
                "push",
                "--no-thin",
                "origin",
                "HEAD:refs/heads/main",
            ],
        ),
        "HP-20 trunk push",
    );
}

fn layer3_http_register(port: u16, name: &str, spec: &str) -> String {
    let response = reqwest::blocking::Client::builder()
        .no_proxy()
        .build()
        .unwrap()
        .post(format!("http://127.0.0.1:{port}/api/v1/views?wait=true"))
        .bearer_auth("hp20-local-token")
        .json(&serde_json::json!({"name": name, "filter_spec": spec}))
        .send()
        .unwrap();
    let status = response.status();
    let body: serde_json::Value = response.json().unwrap();
    assert!(status.is_success(), "register {spec}: {status} {body}");
    assert_eq!(body["data"]["ready"], true, "{body}");
    body["data"]["filter_id"].as_str().unwrap().to_owned()
}

fn layer3_http_tip(env: &GitCliEnv, filter_id: &str) -> String {
    with_runtime(async {
        let db = Database::connect(&env.database.db_url).await.unwrap();
        let row = db.query_one_raw(Statement::from_sql_and_values(DatabaseBackend::Postgres,
            "SELECT m.view_commit FROM mega_view_commit_map m JOIN mega_view_filter f ON f.id = m.filter_pk \
             WHERE f.filter_id = $1 AND m.seq_from <= f.projected_seq ORDER BY m.seq_from DESC LIMIT 1",
            [sea_orm::Value::from(filter_id.to_owned())])).await.unwrap().unwrap();
        row.try_get::<String>("", "view_commit").unwrap()
    })
}

fn layer3_http_state(env: &GitCliEnv, filter_id: &str) -> (Option<i64>, i64, bool) {
    with_runtime(async {
        let db = Database::connect(&env.database.db_url).await.unwrap();
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT ready_seq, projected_seq, warming_since IS NOT NULL AS warming \
             FROM mega_view_filter WHERE filter_id = $1",
                [sea_orm::Value::from(filter_id.to_owned())],
            ))
            .await
            .unwrap()
            .unwrap();
        (
            row.try_get("", "ready_seq").unwrap(),
            row.try_get("", "projected_seq").unwrap(),
            row.try_get("", "warming").unwrap(),
        )
    })
}

fn layer3_http_wait_idle(env: &GitCliEnv, filter_ids: &[&str]) {
    let deadline = Instant::now() + Duration::from_secs(30);
    let mut previous = None;
    loop {
        let current: Vec<_> = filter_ids
            .iter()
            .map(|id| layer3_http_state(env, id))
            .collect();
        if current.iter().all(|state| state.0.is_some()) && previous.as_ref() == Some(&current) {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "view worker did not settle: {current:?}"
        );
        previous = Some(current);
        sleep(Duration::from_millis(500));
    }
}

#[test]
fn integration_git_cli_view_layer3_http_unknown() {
    assert!(!git_cli::git_cli_skip_requested());
    let (env, mut service, port, err) = layer3_http_boot();
    for path in [
        "/.view/missing.git".to_owned(),
        format!("/.filter/{}.git", "a".repeat(64)),
    ] {
        for v0 in [true, false] {
            let output = layer3_http_git(&env.case_dir, port, &path, v0, false);
            assert!(!output.status.success(), "{output:?}");
            assert!(
                String::from_utf8_lossy(&output.stderr).contains("not found"),
                "{output:?}"
            );
        }
    }
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "{}",
        read_log(&err)
    );
}

#[test]
fn integration_git_cli_view_layer3_http_unready() {
    assert!(!git_cli::git_cli_skip_requested());
    let (env, mut service, port, err) = layer3_http_boot();
    layer3_http_seed_project(&env, port);
    let cold = layer3_http_register(port, "cold", ":/project");
    let recycled = layer3_http_register(port, "recycled", ":/project:prefix=recycled");
    let ready = layer3_http_register(port, "ready", ":/project:prefix=ready");
    layer3_http_wait_idle(&env, &[&cold, &recycled, &ready]);
    layer3_http_execute(
        &env,
        Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE mega_view_filter SET ready_seq = NULL, warming_since = now() WHERE filter_id = $1",
            [sea_orm::Value::from(cold.clone())],
        ),
    );
    layer3_http_execute(
        &env,
        Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "DELETE FROM mega_view_object_ref WHERE filter_pk = (SELECT id FROM mega_view_filter WHERE filter_id = $1)",
            [sea_orm::Value::from(recycled.clone())],
        ),
    );
    layer3_http_execute(
        &env,
        Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "DELETE FROM mega_view_commit_map WHERE filter_pk = (SELECT id FROM mega_view_filter WHERE filter_id = $1)",
            [sea_orm::Value::from(recycled.clone())],
        ),
    );
    layer3_http_execute(
        &env,
        Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE mega_view_filter SET ready_seq = NULL, warming_since = NULL, projected_seq = 0 WHERE filter_id = $1",
            [sea_orm::Value::from(recycled.clone())],
        ),
    );
    for name in ["cold", "recycled"] {
        for v0 in [true, false] {
            let output = layer3_http_git(
                &env.case_dir,
                port,
                &format!("/.view/{name}.git"),
                v0,
                false,
            );
            assert!(!output.status.success(), "{output:?}");
            assert!(
                String::from_utf8_lossy(&output.stderr).contains("returned error: 503"),
                "{output:?}"
            );
        }
    }
    layer3_http_execute(
        &env,
        Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO mega_view_root_chain_scan (pos, commit_id, tree_id, parent_count, first_parent) \
         SELECT COALESCE(MAX(pos), 0) + 1, $1, \
         (SELECT ref_tree_hash FROM mega_refs WHERE path = '/' AND ref_name = 'refs/heads/main'), \
         2, NULL FROM mega_view_root_chain_scan",
            [sea_orm::Value::from("e".repeat(40))],
        ),
    );
    for v0 in [true, false] {
        let output = layer3_http_git(&env.case_dir, port, "/.view/ready.git", v0, false);
        assert!(!output.status.success(), "{output:?}");
        assert!(
            String::from_utf8_lossy(&output.stderr).contains("returned error: 503"),
            "{output:?}"
        );
    }
    assert_eq!(layer3_http_state(&env, &cold).0, None);
    assert!(!layer3_http_state(&env, &recycled).2);
    layer3_http_execute(
        &env,
        Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "DELETE FROM mega_view_root_chain_scan WHERE commit_id = $1",
            [sea_orm::Value::from("e".repeat(40))],
        ),
    );
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "{}",
        read_log(&err)
    );
}

#[test]
fn integration_git_cli_view_layer3_http_ls_remote() {
    assert!(!git_cli::git_cli_skip_requested());
    let (env, mut service, port, err) = layer3_http_boot();
    layer3_http_seed_project(&env, port);
    let id1 = layer3_http_register(port, "two", ":/project");
    let id2 = layer3_http_register(port, "two", ":/project:prefix=p");
    let tip1 = layer3_http_tip(&env, &id1);
    let tip2 = layer3_http_tip(&env, &id2);
    assert_ne!(tip1, tip2);
    for (path, tip) in [
        ("/.view/two.git".to_owned(), &tip2),
        ("/.view/two@1.git".to_owned(), &tip1),
        (format!("/.filter/{id1}.git"), &tip1),
    ] {
        for v0 in [true, false] {
            let output = layer3_http_git(&env.case_dir, port, &path, v0, false);
            assert!(output.status.success(), "{output:?}");
            let stdout = String::from_utf8(output.stdout).unwrap();
            assert!(stdout.contains(&format!("{tip}\tHEAD\n")), "{stdout}");
            assert!(
                stdout.contains(&format!("{tip}\trefs/heads/main\n")),
                "{stdout}"
            );
        }
    }
    let output = layer3_http_git(&env.case_dir, port, "/.view/two.git", false, true);
    assert!(output.status.success(), "{output:?}");
    assert!(
        String::from_utf8_lossy(&output.stdout).contains("ref: refs/heads/main\tHEAD"),
        "{output:?}"
    );
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "{}",
        read_log(&err)
    );
}

#[test]
fn import_repo_ref_cas_force_non_ff() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    let url = trunk_subpath_url(port, "/third-party/fu13-force");
    git_ok_no_auth(case_dir, &["init", "-b", "main", "fu13-force"]);
    configure_git_identity_no_auth(case_dir, "fu13-force");
    fu13_commit(case_dir, "fu13-force", "a\n", "a");
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu13-force", &url, &["HEAD:refs/heads/main"]),
        "push a",
    );
    fu13_commit(case_dir, "fu13-force", "b\n", "b");
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu13-force", &url, &["HEAD:refs/heads/main"]),
        "push b",
    );
    // Rewrite history: drop b, commit c on a. Plain Git accepts --force.
    git_ok_no_auth(case_dir, &["-C", "fu13-force", "reset", "--hard", "HEAD~1"]);
    let c = fu13_commit(case_dir, "fu13-force", "c\n", "c");
    git_cli::assert_git_success(
        &fu13_push(
            case_dir,
            "fu13-force",
            &url,
            &["--force", "HEAD:refs/heads/main"],
        ),
        "force push c",
    );
    assert_eq!(fu13_remote_ref(case_dir, &url, "refs/heads/main"), Some(c));
    fu10_shutdown(service, &stderr_path);
}

#[test]
fn import_repo_repeated_transition_applies() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    let url = trunk_subpath_url(port, "/third-party/fu13-repeat");
    git_ok_no_auth(case_dir, &["init", "-b", "main", "fu13-repeat"]);
    configure_git_identity_no_auth(case_dir, "fu13-repeat");
    let a = fu13_commit(case_dir, "fu13-repeat", "a\n", "a");
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu13-repeat", &url, &["HEAD:refs/heads/main"]),
        "push a",
    );
    let b = fu13_commit(case_dir, "fu13-repeat", "b\n", "b");
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu13-repeat", &url, &["HEAD:refs/heads/main"]),
        "push a→b",
    );
    git_cli::assert_git_success(
        &fu13_push(
            case_dir,
            "fu13-repeat",
            &url,
            &["--force", &format!("{a}:refs/heads/main")],
        ),
        "force back to a",
    );
    // The same a→b transition again must move the ref, not replay the old row.
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu13-repeat", &url, &["HEAD:refs/heads/main"]),
        "push a→b again",
    );
    assert_eq!(
        fu13_remote_ref(case_dir, &url, "refs/heads/main"),
        Some(b.clone())
    );

    // Create, delete and re-create a branch at the same commit.
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu13-repeat", &url, &["HEAD:refs/heads/feature"]),
        "create feature",
    );
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu13-repeat", &url, &[":refs/heads/feature"]),
        "delete feature",
    );
    assert_eq!(fu13_remote_ref(case_dir, &url, "refs/heads/feature"), None);
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu13-repeat", &url, &["HEAD:refs/heads/feature"]),
        "re-create feature",
    );
    assert_eq!(
        fu13_remote_ref(case_dir, &url, "refs/heads/feature"),
        Some(b)
    );
    fu10_shutdown(service, &stderr_path);
}

#[test]
fn import_repo_branch_batch_atomic_tag_independent() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    let path = "/third-party/fu13-batch";
    let url = trunk_subpath_url(port, path);
    git_ok_no_auth(case_dir, &["init", "-b", "main", "fu13-batch"]);
    configure_git_identity_no_auth(case_dir, "fu13-batch");
    let a = fu13_commit(case_dir, "fu13-batch", "a\n", "a");
    git_cli::assert_git_success(
        &fu13_push(
            case_dir,
            "fu13-batch",
            &url,
            &["HEAD:refs/heads/main", "HEAD:refs/heads/dev"],
        ),
        "push main and dev",
    );
    // Make commit b known to the server on a side branch.
    let b = fu13_commit(case_dir, "fu13-batch", "b\n", "b");
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu13-batch", &url, &["HEAD:refs/heads/side"]),
        "push side",
    );

    // One receive-pack: main a→b (fresh), dev <stale>→b, tag v1 created.
    let stale = "3".repeat(40);
    let report = post_packless_receive_pack_commands(
        port,
        path,
        "unused",
        &[
            (a.as_str(), b.as_str(), "refs/heads/main"),
            (stale.as_str(), b.as_str(), "refs/heads/dev"),
            (
                "0000000000000000000000000000000000000000",
                a.as_str(),
                "refs/tags/v1",
            ),
        ],
    );
    assert!(
        report.contains("ng refs/heads/main IMPORT_REPO_STALE_REF: \"refs/heads/dev\""),
        "{report}"
    );
    assert!(
        report.contains("ng refs/heads/dev IMPORT_REPO_STALE_REF: \"refs/heads/dev\""),
        "{report}"
    );
    assert!(report.contains("ok refs/tags/v1"), "{report}");
    assert_eq!(
        fu13_remote_ref(case_dir, &url, "refs/heads/main"),
        Some(a.clone())
    );
    assert_eq!(
        fu13_remote_ref(case_dir, &url, "refs/heads/dev"),
        Some(a.clone())
    );
    assert_eq!(fu13_remote_ref(case_dir, &url, "refs/tags/v1"), Some(a));
    fu10_shutdown(service, &stderr_path);
}

// ---------------------------------------------------------------------------
// plan-20260923 FU-10: trunk first-push path policy (ADR-FU-03, ADR-FU-04):
// creating a path outside `root_dirs` is MONO_PATH_NOT_ALLOWED whatever the
// history; an orphan chain under an allowed root is MONO_PATH_UNINITIALIZED;
// a fork-type creation under an allowed root keeps the B3 create semantics.
// ---------------------------------------------------------------------------

/// A one-commit repository whose commit has no parent.
fn fu10_orphan_repo(case_dir: &Path, name: &str) {
    git_ok_no_auth(case_dir, &["init", "-b", "main", name]);
    configure_git_identity_no_auth(case_dir, name);
    fs::write(case_dir.join(name).join("orphan.txt"), format!("{name}\n")).expect("write");
    git_ok_no_auth(case_dir, &["-C", name, "add", "orphan.txt"]);
    git_ok_no_auth(case_dir, &["-C", name, "commit", "-m", name]);
}

/// Push `repo`'s HEAD to `url` twice (first push and verbatim retry); both
/// must be rejected with the same reason, which is returned.
fn fu10_rejected_twice(case_dir: &Path, repo: &str, url: &str) -> String {
    let mut reasons = Vec::new();
    for attempt in 0..2 {
        let output = trunk_host_git(
            case_dir,
            &["-C", repo, "push", "--no-thin", url, "HEAD:refs/heads/main"],
        );
        assert!(
            !output.status.success(),
            "attempt {attempt} to {url} must be rejected"
        );
        reasons.push(fu09_rejection_reason(&output));
    }
    assert_eq!(
        reasons[0], reasons[1],
        "retry must repeat the first rejection"
    );
    reasons.swap_remove(0)
}

fn fu10_shutdown(mut service: ServiceProcess, stderr_path: &Path) {
    assert!(
        service
            .shutdown_via_sigint(Duration::from_secs(60))
            .success(),
        "shutdown failed\n{}",
        read_log(stderr_path)
    );
}

#[test]
fn path_policy_outside_roots_not_allowed() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    fu10_orphan_repo(case_dir, "fu10-outside");
    let reason = fu10_rejected_twice(
        case_dir,
        "fu10-outside",
        &trunk_subpath_url(port, "/outside/fu10"),
    );
    assert!(
        reason.starts_with("MONO_PATH_NOT_ALLOWED: cannot create \"/outside/fu10\""),
        "{reason}"
    );
    for root in ["/project", "/third-party"] {
        assert!(reason.contains(root), "roots must be listed: {reason}");
    }
    fu10_shutdown(service, &stderr_path);
}

#[test]
fn path_policy_uninitialized_child() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    fu10_orphan_repo(case_dir, "fu10-child");
    // The remote URL carries a trailing slash (Libra's default form); the
    // client drops it when it builds the receive-pack URL, so the canonical
    // path is classified.
    let url = trunk_subpath_url(port, "/project/fu10-new");
    assert!(url.ends_with('/'), "{url}");
    let reason = fu10_rejected_twice(case_dir, "fu10-child", &url);
    assert!(
        reason.starts_with("MONO_PATH_UNINITIALIZED: \"/project/fu10-new\""),
        "{reason}"
    );
    assert!(
        reason.contains("mega2 path provision --server <url> /project/fu10-new"),
        "{reason}"
    );
    assert!(reason.contains("POST /api/v1/path/provision"), "{reason}");
    fu10_shutdown(service, &stderr_path);
}

#[test]
fn path_policy_custom_root_dirs() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let mut extra = trunk_boot_env().to_vec();
    extra.push(("MEGA_MONOREPO__ROOT_DIRS", "apps,third-party"));
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &extra);
    let case_dir = env.case_dir.as_path();
    fu10_orphan_repo(case_dir, "fu10-custom");
    let apps = fu10_rejected_twice(
        case_dir,
        "fu10-custom",
        &trunk_subpath_url(port, "/apps/fu10"),
    );
    assert!(
        apps.starts_with("MONO_PATH_UNINITIALIZED: \"/apps/fu10\""),
        "{apps}"
    );
    let project = fu10_rejected_twice(
        case_dir,
        "fu10-custom",
        &trunk_subpath_url(port, "/project/fu10"),
    );
    assert!(
        project.starts_with("MONO_PATH_NOT_ALLOWED: cannot create \"/project/fu10\""),
        "{project}"
    );
    assert!(
        project.contains("(/apps, /third-party)"),
        "only the configured roots are listed: {project}"
    );
    fu10_shutdown(service, &stderr_path);
}

/// Clone `/project` into `name` and add one commit: a fork-type history for
/// any new path (its parent is a known commit).
fn fu10_fork_clone(case_dir: &Path, port: u16, name: &str) {
    git_ok_no_auth(
        case_dir,
        &["clone", &trunk_subpath_url(port, "/project"), name],
    );
    configure_git_identity_no_auth(case_dir, name);
    fs::write(case_dir.join(name).join("fu10-fork.txt"), "fork\n").expect("write");
    git_ok_no_auth(case_dir, &["-C", name, "add", "fu10-fork.txt"]);
    git_ok_no_auth(case_dir, &["-C", name, "commit", "-m", "fu10 fork"]);
}

#[test]
fn path_policy_fork_creation_valid_root_lands() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    fu10_fork_clone(case_dir, port, "fu10-fork");
    let tip = git_stdout_no_auth(case_dir, &["-C", "fu10-fork", "rev-parse", "HEAD"]);
    let url = trunk_subpath_url(port, "/project/fu10-fork");
    let push = trunk_host_git(
        case_dir,
        &[
            "-C",
            "fu10-fork",
            "push",
            "--no-thin",
            &url,
            "HEAD:refs/heads/main",
        ],
    );
    git_cli::assert_git_success(&push, "fork-type creation under /project");
    assert_eq!(ls_remote_main(case_dir, &url), tip);
    fu10_shutdown(service, &stderr_path);
}

#[test]
fn path_policy_fork_creation_outside_roots_rejected() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    fu10_fork_clone(case_dir, port, "fu10-fork-out");
    let root_url = trunk_subpath_url(port, "/");
    let root_before = ls_remote_main(case_dir, &root_url);
    let url = trunk_subpath_url(port, "/outside/fu10-fork");
    let reason = fu10_rejected_twice(case_dir, "fu10-fork-out", &url);
    assert!(
        reason.starts_with("MONO_PATH_NOT_ALLOWED: cannot create \"/outside/fu10-fork\""),
        "{reason}"
    );
    assert_eq!(ls_remote_main(case_dir, &root_url), root_before);
    assert_eq!(
        ls_remote_main(case_dir, &url),
        "",
        "no ref at the rejected path"
    );
    fu10_shutdown(service, &stderr_path);
}

#[test]
fn path_policy_raw_nonzero_old_id_unresolved_root_rejected() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    let root_url = trunk_subpath_url(port, "/");
    // A known first-parent step (seed commit on /project and its parent), so
    // the chain is valid and only the missing path can refuse the update.
    seed_project_foo(case_dir, port);
    let tip = git_stdout_no_auth(case_dir, &["-C", "project-seed", "rev-parse", "HEAD"]);
    let base = git_stdout_no_auth(case_dir, &["-C", "project-seed", "rev-parse", "HEAD^"]);
    let root_before = ls_remote_main(case_dir, &root_url);
    // A hand-built receive-pack with a known, non-zero old_id: Git would never
    // send one for a path that advertises no refs.
    let report = post_packless_receive_pack_at(
        port,
        "/outside/fu10-raw",
        "unused",
        &base,
        &tip,
        "refs/heads/main",
    );
    assert!(
        report.contains("ng refs/heads/main"),
        "raw non-zero old_id push must be rejected:\n{report}"
    );
    // The B3 guard ADR-FU-04 item 5 relies on, not some other refusal.
    assert!(report.contains("cannot update missing path"), "{report}");
    assert_eq!(ls_remote_main(case_dir, &root_url), root_before);
    assert_eq!(
        ls_remote_main(case_dir, &trunk_subpath_url(port, "/outside/fu10-raw")),
        ""
    );
    fu10_shutdown(service, &stderr_path);
}

// ---------------------------------------------------------------------------
// plan-20260923 FU-15: a legacy alias `git_repo.repo_path` is rewritten to its
// canonical form at startup, so the canonical URL keeps serving the same
// repo_id instead of splitting the identity.
// ---------------------------------------------------------------------------

fn fu15_exec(db_url: &str, sql: &str) -> u64 {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB: {err}"));
        db.execute_unprepared(sql)
            .await
            .unwrap_or_else(|err| panic!("{sql}: {err}"))
            .rows_affected()
    })
}

fn fu15_repo_rows(db_url: &str) -> Vec<(i64, String)> {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect integration DB: {err}"));
        db.query_all_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT id, repo_path FROM git_repo ORDER BY id".to_owned(),
        ))
        .await
        .unwrap_or_else(|err| panic!("query git_repo: {err}"))
        .iter()
        .map(|row| {
            (
                row.try_get("", "id").unwrap(),
                row.try_get("", "repo_path").unwrap(),
            )
        })
        .collect()
    })
}

#[test]
fn import_repo_alias_row_served_after_migration() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let db_url = env.database.db_url.clone();
    let path = "/third-party/fu15-alias";
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    git_ok_no_auth(case_dir, &["init", "-b", "main", "fu15-alias"]);
    configure_git_identity_no_auth(case_dir, "fu15-alias");
    fu13_commit(case_dir, "fu15-alias", "v1\n", "v1");
    git_cli::assert_git_success(
        &fu13_push(
            case_dir,
            "fu15-alias",
            &trunk_subpath_url(port, path),
            &["HEAD:refs/heads/main"],
        ),
        "first push",
    );
    let rows = fu15_repo_rows(&db_url);
    let [(repo_id, stored)] = rows.as_slice() else {
        panic!("one git_repo row expected: {rows:?}");
    };
    let repo_id = *repo_id;
    assert_eq!(stored, path);
    fu10_shutdown(service, &stderr_path);

    // A database from before TP-08: the row carries an alias spelling that no
    // request resolves to, and the FU-15 migration has not run yet.
    assert_eq!(
        fu15_exec(
            &db_url,
            &format!(
                "UPDATE git_repo SET repo_path = '/third-party//fu15-alias/' WHERE id = {repo_id}"
            ),
        ),
        1
    );
    assert_eq!(
        fu15_exec(
            &db_url,
            "DELETE FROM seaql_migrations \
             WHERE version = 'm20260923_000200_canonicalize_import_repo_paths'",
        ),
        1
    );
    // Such a row predates the FU-13 mount record as well.
    assert_eq!(
        fu15_exec(
            &db_url,
            &format!(
                "DELETE FROM audit_logs WHERE target_id = {repo_id} \
                 AND metadata->>'kind' = 'import_repo.attach'"
            ),
        ),
        1
    );

    let mut boot_env = trunk_boot_env().to_vec();
    boot_env.push(("MEGA_LOG__WITH_ANSI", "false"));
    let (service, port, stdout_path, stderr_path) =
        boot_service_http_with_env(&env, None, None, &boot_env);
    let log = read_log(&stdout_path);
    assert!(
        log.lines()
            .any(|line| line.contains("canonicalized ImportRepo alias paths")
                && line.contains("rewritten=1")
                && line.contains("collisions=0")),
        "the startup migration reports its rewrite:\n{log}"
    );
    assert_eq!(fu15_repo_rows(&db_url), vec![(repo_id, path.to_owned())]);

    let url = trunk_subpath_url(port, path);
    git_ok_no_auth(case_dir, &["clone", &url, "fu15-clone"]);
    assert_eq!(
        fs::read_to_string(case_dir.join("fu15-clone").join("file.txt")).expect("read clone"),
        "v1\n"
    );
    let v2 = fu13_commit(case_dir, "fu15-alias", "v2\n", "v2");
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu15-alias", &url, &["HEAD:refs/heads/main"]),
        "push after migration",
    );
    git_ok_no_auth(case_dir, &["-C", "fu15-clone", "fetch", "origin"]);
    assert_eq!(
        git_stdout_no_auth(case_dir, &["-C", "fu15-clone", "rev-parse", "origin/main"]),
        v2
    );
    // An alias spelling of the URL reaches the same repository through the
    // protocol's TP-08 canonicalization.
    assert_eq!(
        fu13_remote_ref(
            case_dir,
            &trunk_subpath_url(port, "/third-party//fu15-alias"),
            "refs/heads/main"
        ),
        Some(v2)
    );
    assert_eq!(
        fu15_repo_rows(&db_url),
        vec![(repo_id, path.to_owned())],
        "clone, push, fetch and ls-remote used the same repo_id; no second row"
    );
    // The push after the migration recorded the mount at the canonical path
    // (legacy backfill), which later cleanup relies on.
    with_runtime(async {
        let db = Database::connect(db_url.as_str()).await.unwrap();
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "SELECT count(*) AS n FROM audit_logs WHERE target_id = {repo_id} \
                     AND metadata->>'kind' = 'import_repo.attach' \
                     AND metadata->>'path' = '{path}'"
                ),
            ))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(row.try_get::<i64>("", "n").unwrap(), 1);
    });
    fu10_shutdown(service, &stderr_path);
}

// ---------------------------------------------------------------------------
// plan-20260923 FU-16: the atomic detach primitive removes an ImportRepo, and
// the service then answers 404 for it. Driven through the service-layer test
// hook because both product entries — POST /api/v1/import-repo/remove (FU-20)
// and `mega2 import-repo remove` (FU-21) — always sweep after detaching.
// ---------------------------------------------------------------------------

#[test]
fn import_repo_detach_then_clone_404() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    let path = "/third-party/fu16-detach";
    let url = trunk_subpath_url(port, path);
    git_ok_no_auth(case_dir, &["init", "-b", "main", "fu16-detach"]);
    configure_git_identity_no_auth(case_dir, "fu16-detach");
    fu13_commit(case_dir, "fu16-detach", "v1\n", "v1");
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu16-detach", &url, &["HEAD:refs/heads/main"]),
        "push",
    );
    git_ok_no_auth(case_dir, &["clone", &url, "fu16-before"]);

    // The same database, Redis and object store as the service.
    let mut config =
        mega2_core::config::Config::new(env.full_config_path.to_str().expect("utf-8 config path"))
            .expect("load config");
    config.database.db_type = "postgres".to_owned();
    config.database.db_url = env.database.db_url.clone();
    config.redis.url = integration_redis_url();
    config.object_storage.storage_type =
        mega2_core::orbit_api::factory::ObjectStorageBackend::Local;
    config.object_storage.local.root_dir = env.object_root.to_string_lossy().into_owned();
    config.monorepo.push_policy = mega2_core::config::PushPolicy::Trunk;
    let cleanup_id = with_runtime(async {
        let db = Database::connect(&env.database.db_url).await.unwrap();
        snowflake::admit(&db, &env.database.db_name, &env.database.db_url).await;
        mega2_core::import_repo_ops::detach_for_integration_test(config, path).await
    })
    .expect("detach")
    .expect("a cleanup id");
    assert!(cleanup_id > 0);

    let (headers, body) = probe_upload_pack_body(port, path);
    assert!(headers.starts_with("HTTP/1.1 404"), "{headers}");
    assert!(body.contains("Repository not found."), "{body}");
    let clone = trunk_host_git(case_dir, &["clone", &url, "fu16-after"]);
    assert!(
        !clone.status.success(),
        "clone after detach must fail: {}",
        String::from_utf8_lossy(&clone.stderr)
    );
    fu10_shutdown(service, &stderr_path);
}

/// plan-20260923 FU-18 (ADR-FU-08 item 7): the import directory itself is not
/// an ImportRepo. Advertisement, upload-pack, a pack-less receive-pack and a
/// real push at `/third-party` are refused with `IMPORT_REPO_PATH_INVALID`
/// before any lookup or registration; a push to a two-level leaf below it still
/// works and only adds that leaf's directories under the import root.
#[test]
fn import_root_push_rejected() {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return;
    }
    let env = GitCliEnv::new();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let case_dir = env.case_dir.as_path();
    let db = env.database.db_url.clone();
    let root_url = trunk_subpath_url(port, "/");
    let root_main = fu13_remote_ref(case_dir, &root_url, "refs/heads/main");
    let names = |clone: &str, tree: &str| -> std::collections::BTreeSet<String> {
        git_stdout_no_auth(case_dir, &["-C", clone, "ls-tree", "--name-only", tree])
            .lines()
            .map(str::to_owned)
            .collect()
    };
    git_ok_no_auth(case_dir, &["clone", &root_url, "fu18-root-before"]);
    let top_before = names("fu18-root-before", "HEAD");
    let import_before = names("fu18-root-before", "HEAD:third-party");

    let headers = probe_receive_pack_headers(port, "/third-party", None);
    assert!(headers.starts_with("HTTP/1.1 400"), "{headers}");
    let (headers, body) = probe_upload_pack_body(port, "/third-party");
    assert!(headers.starts_with("HTTP/1.1 400"), "{headers}");
    assert!(body.contains("IMPORT_REPO_PATH_INVALID"), "{body}");
    let body = post_packless_receive_pack_commands(
        port,
        "/third-party",
        "unused",
        &[(ZERO_SHA1, &"1".repeat(40), "refs/heads/main")],
    );
    assert!(body.contains("IMPORT_REPO_PATH_INVALID"), "{body}");
    git_ok_no_auth(case_dir, &["init", "-b", "main", "fu18-root"]);
    configure_git_identity_no_auth(case_dir, "fu18-root");
    fu13_commit(case_dir, "fu18-root", "root\n", "root");
    let push = fu13_push(
        case_dir,
        "fu18-root",
        &trunk_subpath_url(port, "/third-party"),
        &["HEAD:refs/heads/main"],
    );
    assert!(
        !push.status.success(),
        "a push to the import root must fail"
    );
    let stderr = String::from_utf8_lossy(&push.stderr);
    assert!(stderr.contains("400"), "{stderr}");
    // Nothing registered, stored or mounted.
    assert!(
        fu15_repo_rows(&db)
            .iter()
            .all(|(_, path)| path != "/third-party" && path != "/third-party/"),
        "{:?}",
        fu15_repo_rows(&db)
    );
    assert_eq!(fu15_exec(&db, "SELECT 1 FROM import_refs"), 0);
    for table in ["git_commit", "git_tree", "git_blob", "git_tag"] {
        assert_eq!(
            fu15_exec(&db, &format!("SELECT 1 FROM {table}")),
            0,
            "{table}"
        );
    }
    assert_eq!(
        fu13_remote_ref(case_dir, &root_url, "refs/heads/main"),
        root_main
    );

    // A two-level leaf below the import root is an ImportRepo as before.
    let leaf_url = trunk_subpath_url(port, "/third-party/fu18-owner/fu18-repo");
    git_ok_no_auth(case_dir, &["init", "-b", "main", "fu18-leaf"]);
    configure_git_identity_no_auth(case_dir, "fu18-leaf");
    fu13_commit(case_dir, "fu18-leaf", "leaf\n", "leaf");
    git_cli::assert_git_success(
        &fu13_push(case_dir, "fu18-leaf", &leaf_url, &["HEAD:refs/heads/main"]),
        "leaf push",
    );
    git_ok_no_auth(case_dir, &["clone", &leaf_url, "fu18-leaf-clone"]);
    git_ok_no_auth(case_dir, &["clone", &root_url, "fu18-root-after"]);
    assert_eq!(names("fu18-root-after", "HEAD"), top_before);
    let mut import_expected = import_before;
    import_expected.insert("fu18-owner".to_owned());
    assert_eq!(
        names("fu18-root-after", "HEAD:third-party"),
        import_expected
    );
    assert_eq!(
        names("fu18-root-after", "HEAD:third-party/fu18-owner"),
        ["fu18-repo".to_owned()].into_iter().collect()
    );
    fu10_shutdown(service, &stderr_path);
}

// ---------------------------------------------------------------------------
// plan-20260923 FU-21: `mega2 import-repo remove` (ADR-FU-11). The CLI runs as
// a child of this test with the case service's database, Redis, object root,
// base dir and cache dir. Every run asserts that the vault key file under the
// base dir is untouched. All SQL below uses bound parameters.
// ---------------------------------------------------------------------------

const FU21_UNREACHABLE: [(&str, &str); 2] = [
    (
        "MEGA_DATABASE__DB_URL",
        "postgres://fu21:fu21@127.0.0.1:1/none",
    ),
    ("MEGA_REDIS__URL", "redis://127.0.0.1:1"),
];

#[derive(Debug)]
struct Fu21Output {
    code: i32,
    stdout: String,
    stderr: String,
}

#[derive(Debug, PartialEq, Eq)]
struct Fu21VaultKey {
    bytes: Vec<u8>,
    ino: u64,
    mode: u32,
    mtime: (i64, i64),
    ctime: (i64, i64),
    entries: std::collections::BTreeSet<String>,
}

fn fu21_vault_key(env: &GitCliEnv) -> Option<Fu21VaultKey> {
    use std::os::unix::fs::MetadataExt;
    let dir = env.base_dir.join("vault");
    let path = dir.join("core_key.json");
    let meta = fs::metadata(&path).ok()?;
    let entries = fs::read_dir(&dir)
        .ok()?
        .filter_map(Result::ok)
        .map(|entry| entry.file_name().to_string_lossy().into_owned())
        .collect();
    Some(Fu21VaultKey {
        bytes: fs::read(&path).ok()?,
        ino: meta.ino(),
        mode: meta.mode(),
        mtime: (meta.mtime(), meta.mtime_nsec()),
        ctime: (meta.ctime(), meta.ctime_nsec()),
        entries,
    })
}

/// Wait until the key file's ctime is older than the timestamp resolution a
/// rewrite would need to show.
fn fu21_settle_vault_key(env: &GitCliEnv) {
    let Some(key) = fu21_vault_key(env) else {
        return;
    };
    let changed = Duration::new(key.ctime.0.max(0) as u64, key.ctime.1.max(0) as u32);
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("clock");
    let settle = Duration::from_millis(1100);
    if let Some(age) = now.checked_sub(changed)
        && age < settle
    {
        sleep(settle - age);
    }
}

fn fu21_command(
    env: &GitCliEnv,
    trunk: bool,
    extra_env: &[(&str, &str)],
    args: &[&str],
) -> Command {
    let mut command = env.full_config_command();
    if trunk {
        command.envs(trunk_boot_env());
    }
    command.envs(extra_env.iter().copied());
    command.args(["import-repo", "remove"]).args(args);
    command
}

/// Run a child to completion with a 300 s watchdog.
fn fu21_run(mut command: Command) -> Fu21Output {
    let dir = tempfile::tempdir().expect("output dir");
    let out = dir.path().join("stdout");
    let err = dir.path().join("stderr");
    command
        .stdin(Stdio::null())
        .stdout(Stdio::from(create_log_file(&out)))
        .stderr(Stdio::from(create_log_file(&err)));
    let mut child = command.spawn().expect("spawn mega2");
    fu21_wait(&mut child, &out, &err, Duration::from_secs(300))
}

fn fu21_wait(child: &mut Child, out: &Path, err: &Path, timeout: Duration) -> Fu21Output {
    let deadline = Instant::now() + timeout;
    let status = loop {
        if let Some(status) = child.try_wait().expect("poll mega2") {
            break status;
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            panic!(
                "mega2 did not exit within {timeout:?}\nstdout:\n{}\nstderr:\n{}",
                read_log(out),
                read_log(err)
            );
        }
        sleep(Duration::from_millis(100));
    };
    Fu21Output {
        code: status.code().unwrap_or(-1),
        stdout: read_log(out),
        stderr: read_log(err),
    }
}

fn fu21_cli_with(
    env: &GitCliEnv,
    trunk: bool,
    extra_env: &[(&str, &str)],
    args: &[&str],
) -> Fu21Output {
    fu21_settle_vault_key(env);
    let before = fu21_vault_key(env);
    let output = fu21_run(fu21_command(env, trunk, extra_env, args));
    assert_eq!(
        fu21_vault_key(env),
        before,
        "mega2 import-repo remove must not write, rewrite or chmod the vault key file"
    );
    output
}

fn fu21_cli(env: &GitCliEnv, args: &[&str]) -> Fu21Output {
    fu21_cli_with(env, true, &[], args)
}

/// A CLI child that is interrupted by the test.
struct Fu21Child {
    child: Child,
    out: PathBuf,
    err: PathBuf,
    _dir: TempDir,
    before: Option<Fu21VaultKey>,
}

fn fu21_spawn(env: &GitCliEnv, args: &[&str]) -> Fu21Child {
    fu21_settle_vault_key(env);
    let before = fu21_vault_key(env);
    let dir = tempfile::tempdir().expect("output dir");
    let out = dir.path().join("stdout");
    let err = dir.path().join("stderr");
    let mut command = fu21_command(env, true, &[], args);
    command
        .stdin(Stdio::null())
        .stdout(Stdio::from(create_log_file(&out)))
        .stderr(Stdio::from(create_log_file(&err)));
    Fu21Child {
        child: command.spawn().expect("spawn mega2"),
        out,
        err,
        _dir: dir,
        before,
    }
}

impl Drop for Fu21Child {
    /// A panicking case must not leave the CLI running; a reaped child keeps
    /// its status, so this is a no-op after `wait`.
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

impl Fu21Child {
    fn sigint(&self) {
        // SAFETY: plain kill(2) on the pid of a child this test spawned.
        let rc = unsafe { libc::kill(self.child.id() as i32, libc::SIGINT) };
        assert_eq!(rc, 0, "kill -INT");
    }

    fn wait(mut self, env: &GitCliEnv, timeout: Duration) -> Fu21Output {
        let output = fu21_wait(&mut self.child, &self.out, &self.err, timeout);
        assert_eq!(
            fu21_vault_key(env),
            self.before,
            "mega2 import-repo remove must not write, rewrite or chmod the vault key file"
        );
        output
    }
}

/// A transaction held by the test on its own runtime and connection.
struct Fu21Hold {
    rt: tokio::runtime::Runtime,
    txn: Option<sea_orm::DatabaseTransaction>,
    _db: sea_orm::DatabaseConnection,
}

impl Fu21Hold {
    fn hold(db_url: &str, sql: &str, values: Vec<sea_orm::Value>) -> Self {
        use sea_orm::TransactionTrait;
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("hold runtime");
        let (db, txn) = rt.block_on(async {
            let db = Database::connect(db_url).await.expect("hold connect");
            let txn = db.begin().await.expect("hold begin");
            txn.execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                sql,
                values,
            ))
            .await
            .unwrap_or_else(|err| panic!("{sql}: {err}"));
            (db, txn)
        });
        Self {
            rt,
            txn: Some(txn),
            _db: db,
        }
    }

    fn release(mut self) {
        if let Some(txn) = self.txn.take() {
            self.rt.block_on(txn.rollback()).expect("hold rollback");
        }
    }
}

impl Drop for Fu21Hold {
    /// On a panic the transaction is rolled back on its own runtime, not
    /// dropped outside one.
    fn drop(&mut self) {
        if let Some(txn) = self.txn.take() {
            let _ = self.rt.block_on(txn.rollback());
        }
    }
}

fn fu21_scalar(db_url: &str, sql: &str, values: Vec<sea_orm::Value>) -> Option<i64> {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect: {err}"));
        db.query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            sql,
            values,
        ))
        .await
        .unwrap_or_else(|err| panic!("{sql}: {err}"))
        .and_then(|row| row.try_get::<Option<i64>>("", "n").expect("column n"))
    })
}

fn fu21_count(db_url: &str, sql: &str, values: Vec<sea_orm::Value>) -> i64 {
    fu21_scalar(db_url, sql, values).unwrap_or(0)
}

fn fu21_exec(db_url: &str, sql: &str, values: Vec<sea_orm::Value>) {
    with_runtime(async {
        let db = Database::connect(db_url)
            .await
            .unwrap_or_else(|err| panic!("connect: {err}"));
        db.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            sql,
            values,
        ))
        .await
        .unwrap_or_else(|err| panic!("{sql}: {err}"));
    })
}

fn fu21_repo_id(db_url: &str, path: &str) -> Option<i64> {
    fu21_scalar(
        db_url,
        "SELECT id AS n FROM git_repo WHERE repo_path = $1",
        vec![path.into()],
    )
}

/// A `git_repo` row with no refs, objects or mount (B3's row-only detach).
fn fu21_insert_repo_row(db_url: &str, path: &str) -> i64 {
    let name = path.rsplit('/').next().unwrap_or(path).to_owned();
    fu21_scalar(
        db_url,
        "INSERT INTO git_repo (id, repo_path, repo_name, created_at, updated_at) \
         SELECT COALESCE(MAX(id), 0) + 1, $1, $2, now(), now() FROM git_repo RETURNING id AS n",
        vec![path.into(), name.into()],
    )
    .expect("inserted git_repo id")
}

/// `(path, repo_id, state, requester, rows_deleted.git_blob)` of a ledger row.
fn fu21_ledger(db_url: &str, id: i64) -> Option<(String, i64, String, String, i64)> {
    with_runtime(async {
        let db = Database::connect(db_url).await.expect("connect");
        db.query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT path, repo_id, state, requester, \
             COALESCE((rows_deleted->>'git_blob')::bigint, 0) AS blobs \
             FROM import_repo_cleanups WHERE id = $1",
            vec![id.into()],
        ))
        .await
        .expect("ledger query")
        .map(|row| {
            (
                row.try_get("", "path").expect("path"),
                row.try_get("", "repo_id").expect("repo_id"),
                row.try_get("", "state").expect("state"),
                row.try_get("", "requester").expect("requester"),
                row.try_get("", "blobs").expect("blobs"),
            )
        })
    })
}

fn fu21_ledger_for_repo(db_url: &str, repo_id: i64) -> Option<i64> {
    fu21_scalar(
        db_url,
        "SELECT id AS n FROM import_repo_cleanups WHERE repo_id = $1 ORDER BY id DESC LIMIT 1",
        vec![repo_id.into()],
    )
}

fn fu21_audit_rows(db_url: &str, cleanup_id: i64, phase: &str, requester: &str) -> i64 {
    fu21_count(
        db_url,
        "SELECT COUNT(*)::bigint AS n FROM audit_logs \
         WHERE metadata->>'kind' = 'import_repo.remove' AND metadata->>'cleanup_id' = $1 \
         AND metadata->>'phase' = $2 AND metadata->>'requester' = $3",
        vec![
            cleanup_id.to_string().into(),
            phase.into(),
            requester.into(),
        ],
    )
}

fn fu21_detach_rows(db_url: &str) -> i64 {
    fu21_count(
        db_url,
        "SELECT COUNT(*)::bigint AS n FROM push_queue WHERE payload->>'op' = $1",
        vec!["detach".into()],
    )
}

fn fu21_queue_rows(db_url: &str) -> i64 {
    fu21_count(
        db_url,
        "SELECT COUNT(*)::bigint AS n FROM push_queue",
        vec![],
    )
}

fn fu21_object_rows(db_url: &str, repo_id: i64) -> i64 {
    fu21_count(
        db_url,
        "SELECT ((SELECT COUNT(*) FROM git_commit WHERE repo_id = $1) \
         + (SELECT COUNT(*) FROM git_tree WHERE repo_id = $1) \
         + (SELECT COUNT(*) FROM git_blob WHERE repo_id = $1) \
         + (SELECT COUNT(*) FROM git_tag WHERE repo_id = $1))::bigint AS n",
        vec![repo_id.into()],
    )
}

fn fu21_blob_rows(db_url: &str, repo_id: i64) -> i64 {
    fu21_count(
        db_url,
        "SELECT COUNT(*)::bigint AS n FROM git_blob WHERE repo_id = $1",
        vec![repo_id.into()],
    )
}

fn fu21_public_tables(db_url: &str) -> i64 {
    fu21_count(
        db_url,
        "SELECT COUNT(*)::bigint AS n FROM pg_tables WHERE schemaname = $1",
        vec!["public".into()],
    )
}

/// `count` more `git_blob` rows for `repo_id`, then fresh planner statistics.
fn fu21_seed_blobs(db_url: &str, repo_id: i64, count: i64) {
    fu21_exec(
        db_url,
        "INSERT INTO git_blob (id, repo_id, blob_id, name, size, created_at, pack_id, file_path, pack_offset, is_delta_in_pack) \
         SELECT m.base + g, $1, 'f' || lpad(g::text, 39, '0'), NULL, 0, now(), '', '', 0, false \
         FROM generate_series(1, $2::bigint) AS g, (SELECT COALESCE(MAX(id), 0) AS base FROM git_blob) AS m",
        vec![repo_id.into(), count.into()],
    );
    fu21_exec(db_url, "ANALYZE git_blob", vec![]);
}

/// Counts of `git_repo`, ledger, `push_queue`, cleanup audit and
/// `import_refs` rows.
fn fu21_snapshot(db_url: &str) -> [i64; 5] {
    [
        "SELECT COUNT(*)::bigint AS n FROM git_repo",
        "SELECT COUNT(*)::bigint AS n FROM import_repo_cleanups",
        "SELECT COUNT(*)::bigint AS n FROM push_queue",
        "SELECT COUNT(*)::bigint AS n FROM audit_logs WHERE metadata->>'kind' = 'import_repo.remove'",
        "SELECT COUNT(*)::bigint AS n FROM import_refs",
    ]
    .map(|sql| fu21_count(db_url, sql, vec![]))
}

fn fu21_wait_count(
    db_url: &str,
    sql: &str,
    values: Vec<sea_orm::Value>,
    at_least: i64,
    timeout: Duration,
) -> bool {
    let deadline = Instant::now() + timeout;
    loop {
        if fu21_count(db_url, sql, values.clone()) >= at_least {
            return true;
        }
        if Instant::now() >= deadline {
            return false;
        }
        sleep(Duration::from_millis(100));
    }
}

/// A statement starting with `prefix` waits on a lock.
fn fu21_wait_statement_lock(db_url: &str, prefix: &str, timeout: Duration) -> bool {
    fu21_wait_count(
        db_url,
        "SELECT COUNT(*)::bigint AS n FROM pg_stat_activity \
         WHERE wait_event_type = 'Lock' AND datname = current_database() AND query LIKE $1",
        vec![format!("{prefix}%").into()],
        1,
        timeout,
    )
}

/// At least `n` sessions wait for the monorepo write lock.
fn fu21_wait_advisory_waiters(db_url: &str, n: i64, timeout: Duration) -> bool {
    fu21_wait_count(
        db_url,
        "SELECT COUNT(*)::bigint AS n FROM pg_locks \
         WHERE locktype = 'advisory' AND NOT granted AND classid::bigint = $1 \
         AND objid::bigint = $2 \
         AND database = (SELECT oid FROM pg_database WHERE datname = current_database())",
        vec![1_297_043_024_i64.into(), 1_229_867_349_i64.into()],
        n,
        timeout,
    )
}

fn fu21_push(env: &GitCliEnv, port: u16, name: &str) -> i64 {
    let case_dir = env.case_dir.as_path();
    let path = format!("/third-party/{name}");
    git_ok_no_auth(case_dir, &["init", "-b", "main", name]);
    configure_git_identity_no_auth(case_dir, name);
    fu13_commit(case_dir, name, "v1\n", "v1");
    fu21_repush(env, port, name);
    fu21_repo_id(&env.database.db_url, &path).expect("pushed repository")
}

/// Push the local repository `name` again (after its removal).
fn fu21_repush(env: &GitCliEnv, port: u16, name: &str) -> i64 {
    let path = format!("/third-party/{name}");
    let url = trunk_subpath_url(port, &path);
    git_cli::assert_git_success(
        &fu13_push(
            env.case_dir.as_path(),
            name,
            &url,
            &["HEAD:refs/heads/main"],
        ),
        "push",
    );
    fu21_repo_id(&env.database.db_url, &path).expect("pushed repository")
}

fn fu21_clone_ok(env: &GitCliEnv, port: u16, path: &str, dir: &str) -> bool {
    trunk_host_git(
        env.case_dir.as_path(),
        &["clone", &trunk_subpath_url(port, path), dir],
    )
    .status
    .success()
}

fn fu21_assert_gone(env: &GitCliEnv, port: u16, path: &str, dir: &str) {
    let (headers, body) = probe_upload_pack_body(port, path);
    assert!(headers.starts_with("HTTP/1.1 404"), "{path}: {headers}");
    assert!(body.contains("Repository not found."), "{body}");
    assert!(
        !fu21_clone_ok(env, port, path, dir),
        "{path} must not clone"
    );
    assert_eq!(fu21_repo_id(&env.database.db_url, path), None);
}

/// The FU-16 hook: detach without the sweep, recorded as `anonymous`.
fn fu21_hook_detach(env: &GitCliEnv, path: &str) -> i64 {
    let mut config =
        mega2_core::config::Config::new(env.full_config_path.to_str().expect("utf-8 config path"))
            .expect("load config");
    config.database.db_type = "postgres".to_owned();
    config.database.db_url = env.database.db_url.clone();
    config.redis.url = integration_redis_url();
    config.object_storage.storage_type =
        mega2_core::orbit_api::factory::ObjectStorageBackend::Local;
    config.object_storage.local.root_dir = env.object_root.to_string_lossy().into_owned();
    config.monorepo.push_policy = mega2_core::config::PushPolicy::Trunk;
    with_runtime(async {
        let db = Database::connect(&env.database.db_url).await.unwrap();
        snowflake::admit(&db, &env.database.db_name, &env.database.db_url).await;
        mega2_core::import_repo_ops::detach_for_integration_test(config, path).await
    })
    .expect("detach")
    .expect("a cleanup id")
}

/// Removes the case's directory under the shared Git work root when the case
/// ends, panics included (ER-13).
struct Fu21CaseDir(PathBuf);

impl Drop for Fu21CaseDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn fu21_env() -> (GitCliEnv, Fu21CaseDir) {
    let env = GitCliEnv::new();
    let case = Fu21CaseDir(env.case_dir.clone());
    (env, case)
}

fn fu21_skip() -> bool {
    if git_cli::git_cli_skip_requested() {
        eprintln!("SKIP: MEGA2_IT_SKIP_GIT_CLI=1");
        return true;
    }
    false
}

#[test]
fn import_repo_remove_cli_requires_yes() {
    if fu21_skip() {
        return;
    }
    let (env, _case) = fu21_env();
    let db = env.database.db_url.clone();
    let scratch = env.temp_dir.path().join("fu21-scratch");
    fs::create_dir_all(&scratch).expect("scratch");
    let scratch_base = scratch.join("base");
    let scratch_cache = scratch.join("cache");
    let scratch_cmd = |cwd: &Path| {
        let mut command = isolated_command(cwd, &scratch_base, &scratch_cache);
        command.env("MEGA_LOG__PRINT_STD", "true");
        command
    };

    // (a) and (b): clap refuses before any config is read.
    let a = fu21_cli(&env, &["--path", "/third-party/fu21-yes"]);
    let mut b_cmd = scratch_cmd(&scratch);
    b_cmd
        .arg("--config")
        .arg(scratch.join("missing.toml"))
        .args(["import-repo", "remove", "--path", "/third-party/x"]);
    let b = fu21_run(b_cmd);
    for output in [&a, &b] {
        assert_eq!(output.code, 2, "{output:?}");
        assert!(output.stdout.is_empty(), "{output:?}");
        assert!(
            output
                .stderr
                .starts_with("error: the following required arguments were not provided:"),
            "{output:?}"
        );
        assert!(
            output.stderr.lines().any(|line| line.trim() == "--yes"),
            "{output:?}"
        );
    }
    assert!(!b.stderr.contains("does not exist"), "{b:?}");

    // (c) no config source at all: nothing is generated.
    let mut c_cmd = scratch_cmd(&scratch);
    c_cmd.args(["import-repo", "remove", "--path", "/third-party/x", "--yes"]);
    let c = fu21_run(c_cmd);
    assert_eq!(c.code, 1, "{c:?}");
    assert!(c.stderr.contains("no config file was found"), "{c:?}");

    // (d) a config found in the working directory is not a named config.
    let cwdcase = scratch.join("cwdcase");
    fs::create_dir_all(cwdcase.join("config")).expect("cwd config dir");
    fs::copy(&env.full_config_path, cwdcase.join("config/config.toml")).expect("copy config");
    let mut d_cmd = scratch_cmd(&cwdcase);
    d_cmd
        .env("MEGA_DATABASE__DB_URL", &db)
        .env("MEGA_REDIS__URL", integration_redis_url())
        .envs(trunk_boot_env())
        .args(["import-repo", "remove", "--path", "/third-party/x", "--yes"]);
    let d = fu21_run(d_cmd);
    assert_eq!(d.code, 1, "{d:?}");
    assert_eq!(
        d.stderr,
        "import-repo remove: refusing a config that was not named (source: cwd); pass --config \
         <path> or set MEGA_CONFIG\n"
    );

    // (e) a database this build has not migrated: refused, never migrated.
    let e = fu21_cli(&env, &["--path", "/third-party/fu21-yes", "--yes"]);
    assert_eq!(e.code, 1, "{e:?}");
    assert!(
        e.stderr
            .starts_with("import-repo remove: the database schema is behind this mega2 build ("),
        "{e:?}"
    );
    assert_eq!(fu21_public_tables(&db), 0, "the CLI must never migrate");
    assert!(!env.base_dir.join("etc").exists());
    assert!(!env.base_dir.join("vault").exists());
    assert!(!scratch_base.join("etc").exists());
    assert!(!scratch_base.join("vault").exists());

    // (f) a live repository and no --yes: nothing happens.
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let repo = fu21_push(&env, port, "fu21-yes");
    let before = fu21_snapshot(&db);
    let f = fu21_cli(&env, &["--path", "/third-party/fu21-yes"]);
    assert_eq!(f.code, 2, "{f:?}");
    assert_eq!(fu21_snapshot(&db), before);
    assert_eq!(fu21_repo_id(&db, "/third-party/fu21-yes"), Some(repo));
    assert!(fu21_clone_ok(
        &env,
        port,
        "/third-party/fu21-yes",
        "fu21-yes-clone"
    ));
    fu10_shutdown(service, &stderr_path);

    // (g) the CLI never seeds: with the service stopped and the queue_control
    // row gone, an absent run leaves it gone.
    fu21_exec(&db, "DELETE FROM queue_control", vec![]);
    let g = fu21_cli(&env, &["--path", "/third-party/fu21-none", "--yes"]);
    assert_eq!(g.code, 0, "{g:?}");
    assert_eq!(g.stdout, "absent /third-party/fu21-none\n");
    assert_eq!(
        fu21_count(
            &db,
            "SELECT COUNT(*)::bigint AS n FROM queue_control",
            vec![]
        ),
        0,
        "the CLI must never seed queue_control"
    );
}

#[test]
fn import_repo_remove_cli_invalid_path() {
    if fu21_skip() {
        return;
    }
    let (env, _case) = fu21_env();
    let db = env.database.db_url.clone();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    fu21_push(&env, port, "fu21-inv");
    let before = fu21_snapshot(&db);

    for path in [
        "/third-party",
        "/project/fu21-inv",
        "/third-party/fu21-inv/",
        "/third-party//fu21-inv",
        "/third-party/./fu21-inv",
        "/third-party/x/../fu21-inv",
        "third-party/fu21-inv",
        "/third-party\\fu21-inv",
        " /third-party/fu21-inv",
        "/third-party/fu21-inv ",
        "",
    ] {
        let output = fu21_cli_with(&env, true, &FU21_UNREACHABLE, &["--path", path, "--yes"]);
        assert_eq!(output.code, 1, "{path:?}: {output:?}");
        assert!(output.stdout.is_empty(), "{path:?}: {output:?}");
        assert_eq!(output.stderr.lines().count(), 1, "{path:?}: {output:?}");
        assert!(
            output.stderr.starts_with("IMPORT_REPO_PATH_INVALID: "),
            "{path:?}: {output:?}"
        );
        let expected = match path {
            "/third-party" => Some(
                "IMPORT_REPO_PATH_INVALID: \"/third-party\": the ImportRepo directory itself is \
                 not an ImportRepo; push to a path below it",
            ),
            "/project/fu21-inv" => Some(
                "IMPORT_REPO_PATH_INVALID: \"/project/fu21-inv\": an ImportRepo path must lie \
                 strictly below \"/third-party\"",
            ),
            "/third-party/fu21-inv/" => Some(
                "IMPORT_REPO_PATH_INVALID: \"/third-party/fu21-inv/\": path must be canonical \
                 (did you mean \"/third-party/fu21-inv\"?)",
            ),
            _ => None,
        };
        if let Some(expected) = expected {
            assert_eq!(output.stderr, format!("{expected}\n"));
        }
    }

    let valid = ["--path", "/third-party/fu21-inv", "--yes"];
    let review = fu21_cli_with(&env, false, &FU21_UNREACHABLE, &valid);
    let redis_ref: Vec<(&str, &str)> = FU21_UNREACHABLE
        .iter()
        .copied()
        .filter(|(key, _)| *key != "MEGA_REDIS__URL")
        .chain([(
            "MEGA_REDIS__URL",
            "vault://secret/config/it/redis/url#value",
        )])
        .collect();
    let redis = fu21_cli_with(&env, true, &redis_ref, &valid);
    let mut s3_env = FU21_UNREACHABLE.to_vec();
    s3_env.extend([
        ("MEGA_OBJECT_STORAGE__STORAGE_TYPE", "s3compatible"),
        (
            "MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID",
            "vault://secret/config/it/object_storage/access_key_id#value",
        ),
        ("MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY", "fu21-literal"),
        ("MEGA_OBJECT_STORAGE__S3__REGION", "us-east-1"),
        ("MEGA_OBJECT_STORAGE__S3__BUCKET", "fu21"),
        (
            "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL",
            "http://127.0.0.1:1",
        ),
    ]);
    let s3 = fu21_cli_with(&env, true, &s3_env, &valid);
    for (output, expected) in [
        (
            &review,
            "import-repo remove: ImportRepo cleanup needs a storage-only deployment \
             (git.push_auth = \"token\" or \"none\")",
        ),
        (
            &redis,
            "import-repo remove: redis.url is a vault:// SecretRef and this command never opens \
             the vault; supply a literal value for this run (MEGA_REDIS__URL)",
        ),
        (
            &s3,
            "import-repo remove: object_storage.s3 credentials are vault:// SecretRefs and this \
             command never opens the vault; supply literal values for this run \
             (MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID, MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY)",
        ),
    ] {
        assert_eq!(output.code, 1, "{output:?}");
        assert!(output.stdout.is_empty(), "{output:?}");
        assert_eq!(output.stderr, format!("{expected}\n"));
    }

    let real = fu21_cli(&env, &["--path", "/third-party", "--yes"]);
    assert_eq!(real.code, 1, "{real:?}");
    assert!(
        real.stderr
            .starts_with("IMPORT_REPO_PATH_INVALID: \"/third-party\": the ImportRepo directory"),
        "{real:?}"
    );
    assert_eq!(fu21_snapshot(&db), before);
    assert!(fu21_clone_ok(
        &env,
        port,
        "/third-party/fu21-inv",
        "fu21-inv-clone"
    ));
    fu10_shutdown(service, &stderr_path);
}

#[test]
fn import_repo_remove_cli_removes() {
    if fu21_skip() {
        return;
    }
    let (env, _case) = fu21_env();
    let db = env.database.db_url.clone();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let path = "/third-party/fu21-rm";
    let r1 = fu21_push(&env, port, "fu21-rm");
    fu21_seed_blobs(&db, r1, 100_500);
    assert_eq!(fu21_blob_rows(&db, r1), 100_501);

    // A parent with a registered child is refused until the child is gone.
    let parent = "/third-party/fu21-par";
    let child = "/third-party/fu21-par/c";
    fu21_insert_repo_row(&db, parent);
    fu21_insert_repo_row(&db, child);
    let counts = (
        fu21_detach_rows(&db),
        fu21_count(
            &db,
            "SELECT COUNT(*)::bigint AS n FROM import_repo_cleanups",
            vec![],
        ),
    );
    let refused = fu21_cli(&env, &["--path", parent, "--yes"]);
    assert_eq!(refused.code, 1, "{refused:?}");
    assert!(refused.stdout.is_empty(), "{refused:?}");
    assert_eq!(
        refused.stderr,
        "IMPORT_REPO_HAS_CHILDREN: \"/third-party/fu21-par\" contains other ImportRepos; remove \
         them first\n"
    );
    assert_eq!(
        (
            fu21_detach_rows(&db),
            fu21_count(
                &db,
                "SELECT COUNT(*)::bigint AS n FROM import_repo_cleanups",
                vec![]
            )
        ),
        counts
    );
    for target in [child, parent] {
        let id = fu21_repo_id(&db, target).expect("row");
        let output = fu21_cli(&env, &["--path", target, "--yes"]);
        assert_eq!(output.code, 0, "{output:?}");
        let cleanup = fu21_ledger_for_repo(&db, id).expect("ledger row");
        assert_eq!(
            output.stdout,
            format!("removed {target} (repo_id={id}, cleanup_id={cleanup})\n")
        );
    }

    // The populated repository: several rounds in one process.
    let output = fu21_cli(&env, &["--path", path, "--yes"]);
    assert_eq!(output.code, 0, "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");
    let c1 = fu21_ledger_for_repo(&db, r1).expect("ledger row");
    assert_eq!(
        output.stdout,
        format!("removed {path} (repo_id={r1}, cleanup_id={c1})\n")
    );
    assert_eq!(
        fu21_ledger(&db, c1),
        Some((
            path.to_owned(),
            r1,
            "swept".to_owned(),
            "operator-cli".to_owned(),
            100_501
        ))
    );
    fu21_assert_gone(&env, port, path, "fu21-rm-after");
    assert_eq!(fu21_object_rows(&db, r1), 0);
    assert_eq!(
        fu21_count(
            &db,
            "SELECT COUNT(*)::bigint AS n FROM import_refs WHERE repo_id = $1",
            vec![r1.into()]
        ),
        0
    );
    assert_eq!(
        fu21_count(
            &db,
            "SELECT COUNT(*)::bigint AS n FROM push_queue WHERE id = $1 AND requester = $2",
            vec![c1.into(), "operator-cli".into()]
        ),
        1
    );
    assert_eq!(fu21_audit_rows(&db, c1, "detached", "operator-cli"), 1);
    assert_eq!(fu21_audit_rows(&db, c1, "swept", "operator-cli"), 1);
    assert_eq!(
        fu21_count(
            &db,
            "SELECT COUNT(*)::bigint AS n FROM audit_logs WHERE metadata->>'kind' = \
             'import_repo.remove' AND metadata->>'cleanup_id' = $1 AND metadata->>'requester' <> $2",
            vec![c1.to_string().into(), "operator-cli".into()]
        ),
        0
    );

    // Pushing again imports a new repository.
    let r2 = fu21_repush(&env, port, "fu21-rm");
    assert_ne!(r2, r1);
    assert!(fu21_clone_ok(&env, port, path, "fu21-rm-again"));

    // A paused queue refuses the detach, an untyped failure before anything
    // is recorded: exit 1 with the error, no outcome line, nothing written.
    let before = fu21_snapshot(&db);
    fu21_exec(
        &db,
        "UPDATE queue_control SET paused = $1 WHERE id = 1",
        vec![true.into()],
    );
    let paused = fu21_cli(&env, &["--path", path, "--yes"]);
    fu21_exec(
        &db,
        "UPDATE queue_control SET paused = $1 WHERE id = 1",
        vec![false.into()],
    );
    assert_eq!(paused.code, 1, "{paused:?}");
    assert!(paused.stdout.is_empty(), "{paused:?}");
    assert!(paused.stderr.contains("push_queue is paused"), "{paused:?}");
    assert!(!paused.stderr.contains("cleanup"), "{paused:?}");
    assert_eq!(fu21_snapshot(&db), before);
    assert_eq!(fu21_repo_id(&db, path), Some(r2));
    assert!(fu21_clone_ok(&env, port, path, "fu21-rm-paused"));
    fu10_shutdown(service, &stderr_path);
}

#[test]
fn import_repo_remove_cli_absent() {
    if fu21_skip() {
        return;
    }
    let (env, _case) = fu21_env();
    let db = env.database.db_url.clone();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let never = "/third-party/fu21-never";

    let before = fu21_snapshot(&db);
    let output = fu21_cli(&env, &["--path", never, "--yes"]);
    assert_eq!(output.code, 0, "{output:?}");
    assert_eq!(output.stdout, format!("absent {never}\n"));
    assert!(output.stderr.is_empty(), "{output:?}");
    assert_eq!(fu21_snapshot(&db), before);

    // With logs on stdout the outcome is still the last line.
    let output = fu21_cli_with(
        &env,
        true,
        &[("MEGA_LOG__PRINT_STD", "true"), ("MEGA_LOG__LEVEL", "info")],
        &["--path", never, "--yes"],
    );
    assert_eq!(output.code, 0, "{output:?}");
    assert!(output.stdout.lines().count() >= 2, "{output:?}");
    assert_eq!(
        output.stdout.lines().last(),
        Some(format!("absent {never}").as_str())
    );

    // Control characters are escaped on stdout.
    let output = fu21_cli(
        &env,
        &["--path", "/third-party/fu21-a\tb\u{1b}[2J", "--yes"],
    );
    assert_eq!(output.code, 0, "{output:?}");
    assert_eq!(output.stdout, "absent /third-party/fu21-a\\tb\\u{1b}[2J\n");
    assert!(
        output
            .stdout
            .trim_end_matches('\n')
            .chars()
            .all(|c| !c.is_control()),
        "{output:?}"
    );
    assert_eq!(fu21_snapshot(&db), before);

    // Drain: an anonymous detach left R1's rows; R2 was imported since.
    let path = "/third-party/fu21-drain";
    let r1 = fu21_push(&env, port, "fu21-drain");
    fu21_seed_blobs(&db, r1, 100_500);
    let c1 = fu21_hook_detach(&env, path);
    let r2 = fu21_repush(&env, port, "fu21-drain");
    assert_ne!(r2, r1);
    let output = fu21_cli(&env, &["--path", path, "--yes"]);
    assert_eq!(output.code, 0, "{output:?}");
    let c2 = fu21_ledger_for_repo(&db, r2).expect("ledger row for R2");
    assert_eq!(
        output.stdout,
        format!("removed {path} (repo_id={r2}, cleanup_id={c2})\n")
    );
    assert_eq!(
        fu21_ledger(&db, c1),
        Some((
            path.to_owned(),
            r1,
            "swept".to_owned(),
            "anonymous".to_owned(),
            100_501
        ))
    );
    let (_, _, state, requester, _) = fu21_ledger(&db, c2).expect("C2");
    assert_eq!(
        (state.as_str(), requester.as_str()),
        ("swept", "operator-cli")
    );
    assert_eq!(fu21_audit_rows(&db, c1, "detached", "anonymous"), 1);
    assert_eq!(fu21_audit_rows(&db, c1, "swept", "operator-cli"), 1);
    assert_eq!(fu21_detach_rows(&db), 2);
    assert_eq!(fu21_object_rows(&db, r1), 0);
    assert_eq!(fu21_object_rows(&db, r2), 0);
    assert_eq!(fu21_repo_id(&db, path), None);

    // Drained: a repeat writes nothing.
    let drained = fu21_snapshot(&db);
    let output = fu21_cli(&env, &["--path", path, "--yes"]);
    assert_eq!(output.code, 0, "{output:?}");
    assert_eq!(output.stdout, format!("absent {path}\n"));
    assert_eq!(fu21_snapshot(&db), drained);

    // The drain runs while a re-import is live: anonymous detaches left R3,
    // R4 and R5, and R6 is imported. Continuing C3 drains the others from the
    // ledger and never detaches R6.
    let r3 = fu21_repush(&env, port, "fu21-drain");
    let c3 = fu21_hook_detach(&env, path);
    let r4 = fu21_repush(&env, port, "fu21-drain");
    let c4 = fu21_hook_detach(&env, path);
    let r5 = fu21_repush(&env, port, "fu21-drain");
    let c5 = fu21_hook_detach(&env, path);
    let r6 = fu21_repush(&env, port, "fu21-drain");
    let n6 = fu21_object_rows(&db, r6);
    assert!(n6 > 0);
    let queue = fu21_queue_rows(&db);
    let detaches = fu21_detach_rows(&db);
    let state = |id: i64| fu21_ledger(&db, id).map(|row| row.2);

    // --max-rounds also stops the drain, naming the row it would continue.
    let c3_arg = c3.to_string();
    let one = fu21_cli(
        &env,
        &[
            "--path",
            path,
            "--yes",
            "--cleanup-id",
            &c3_arg,
            "--max-rounds",
            "1",
        ],
    );
    assert_eq!(one.code, 3, "{one:?}");
    assert_eq!(
        one.stdout,
        format!("pending {path} (repo_id={r4}, cleanup_id={c4})\n")
    );
    assert_eq!(
        one.stderr,
        format!(
            "import-repo remove: cleanup {c4} is not finished after 1 rounds; resume with \
             --cleanup-id {c4}\n"
        )
    );
    assert_eq!(state(c3).as_deref(), Some("swept"));
    assert_eq!(state(c4).as_deref(), Some("detached"));
    assert_eq!(state(c5).as_deref(), Some("detached"));

    let c4_arg = c4.to_string();
    let rest = fu21_cli(&env, &["--path", path, "--yes", "--cleanup-id", &c4_arg]);
    assert_eq!(rest.code, 0, "{rest:?}");
    assert_eq!(
        rest.stdout,
        format!("removed {path} (repo_id={r4}, cleanup_id={c4})\n")
    );
    for (repo, id) in [(r3, c3), (r4, c4), (r5, c5)] {
        let (_, row_repo, state, requester, _) = fu21_ledger(&db, id).expect("ledger row");
        assert_eq!(
            (row_repo, state.as_str(), requester.as_str()),
            (repo, "swept", "anonymous")
        );
        assert_eq!(fu21_audit_rows(&db, id, "swept", "operator-cli"), 1);
        assert_eq!(fu21_object_rows(&db, repo), 0);
    }
    assert_eq!(fu21_repo_id(&db, path), Some(r6));
    assert_eq!(fu21_ledger_for_repo(&db, r6), None);
    assert_eq!(fu21_object_rows(&db, r6), n6);
    assert_eq!(fu21_queue_rows(&db), queue);
    assert_eq!(fu21_detach_rows(&db), detaches);
    assert!(fu21_clone_ok(&env, port, path, "fu21-drain-r6"));
    fu10_shutdown(service, &stderr_path);
}

#[test]
fn import_repo_remove_cli_pending() {
    if fu21_skip() {
        return;
    }
    let (env, _case) = fu21_env();
    let db = env.database.db_url.clone();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let path = "/third-party/fu21-pend";
    let r1 = fu21_push(&env, port, "fu21-pend");
    fu21_seed_blobs(&db, r1, 200_500);
    let b0 = fu21_blob_rows(&db, r1);
    assert_eq!(b0, 200_501);

    // Run A: one round, then exit 3 with the handle.
    let a = fu21_cli(&env, &["--path", path, "--yes", "--max-rounds", "1"]);
    let c1 = fu21_ledger_for_repo(&db, r1).expect("ledger row");
    assert_eq!(a.code, 3, "{a:?}");
    assert_eq!(
        a.stdout,
        format!("pending {path} (repo_id={r1}, cleanup_id={c1})\n")
    );
    assert_eq!(
        a.stderr,
        format!(
            "import-repo remove: cleanup {c1} is not finished after 1 rounds; resume with \
             --cleanup-id {c1}\n"
        )
    );
    let pending = Some((
        path.to_owned(),
        r1,
        "detached".to_owned(),
        "operator-cli".to_owned(),
        98_000,
    ));
    assert_eq!(fu21_ledger(&db, c1), pending);
    assert_eq!(fu21_blob_rows(&db, r1), b0 - 98_000);
    assert_eq!(fu21_repo_id(&db, path), None);
    let (headers, _) = probe_upload_pack_body(port, path);
    assert!(headers.starts_with("HTTP/1.1 404"), "{headers}");
    assert_eq!(fu21_detach_rows(&db), 1);

    // Runs C and D while C1 is still detached: refused, nothing changes.
    let unknown = fu21_count(
        &db,
        "SELECT (COALESCE(MAX(id), 0) + 1000000)::bigint AS n FROM push_queue",
        vec![],
    );
    let other = "/third-party/fu21-other";
    for (target, id) in [(path, unknown), (other, c1)] {
        let output = fu21_cli(
            &env,
            &["--path", target, "--yes", "--cleanup-id", &id.to_string()],
        );
        assert_eq!(output.code, 1, "{output:?}");
        assert!(output.stdout.is_empty(), "{output:?}");
        assert_eq!(
            output.stderr,
            format!("IMPORT_REPO_CLEANUP_NOT_FOUND: no cleanup \"{id}\" for \"{target}\"\n")
        );
        assert_eq!(fu21_ledger(&db, c1), pending);
        assert_eq!(fu21_blob_rows(&db, r1), b0 - 98_000);
    }

    // A re-import; the continuation finishes C1 and leaves R2 alone.
    let r2 = fu21_repush(&env, port, "fu21-pend");
    assert!(fu21_clone_ok(&env, port, path, "fu21-pend-r2"));
    let n2 = fu21_object_rows(&db, r2);
    let queue = fu21_queue_rows(&db);
    let b = fu21_cli(
        &env,
        &["--path", path, "--yes", "--cleanup-id", &c1.to_string()],
    );
    assert_eq!(b.code, 0, "{b:?}");
    assert_eq!(
        b.stdout,
        format!("removed {path} (repo_id={r1}, cleanup_id={c1})\n")
    );
    let (_, _, state, _, blobs) = fu21_ledger(&db, c1).expect("C1");
    assert_eq!((state.as_str(), blobs), ("swept", 200_501));
    assert_eq!(fu21_repo_id(&db, path), Some(r2));
    assert_eq!(fu21_object_rows(&db, r2), n2);
    assert!(fu21_clone_ok(&env, port, path, "fu21-pend-r2-again"));
    assert_eq!(fu21_queue_rows(&db), queue);
    assert_eq!(fu21_audit_rows(&db, c1, "swept", "operator-cli"), 1);
    fu10_shutdown(service, &stderr_path);
}

#[test]
fn import_repo_remove_cli_interrupted() {
    if fu21_skip() {
        return;
    }
    let (env, _case) = fu21_env();
    let db = env.database.db_url.clone();
    let (service, port, _stdout, stderr_path) =
        boot_service_http_with_env(&env, None, None, &trunk_boot_env());
    let path = "/third-party/fu21-int";
    let r1 = fu21_push(&env, port, "fu21-int");

    // Phase B: the detach has committed and the sweep is frozen on git_tree.
    let hold = Fu21Hold::hold(
        &db,
        "SELECT id FROM git_tree WHERE repo_id = $1 FOR UPDATE",
        vec![r1.into()],
    );
    let child = fu21_spawn(&env, &["--path", path, "--yes"]);
    assert!(
        fu21_wait_statement_lock(&db, "DELETE FROM git_tree", Duration::from_secs(60)),
        "the sweep never reached git_tree"
    );
    child.sigint();
    sleep(Duration::from_secs(2));
    hold.release();
    let b = child.wait(&env, Duration::from_secs(30));
    let c1 = fu21_ledger_for_repo(&db, r1).expect("ledger row");
    assert_eq!(b.code, 130, "{b:?}");
    assert_eq!(
        b.stdout,
        format!("interrupted {path} (repo_id={r1}, cleanup_id={c1})\n")
    );
    assert!(
        b.stderr.contains(&format!("resume with --cleanup-id {c1}")),
        "{b:?}"
    );
    assert_eq!(fu21_repo_id(&db, path), None);
    assert_eq!(
        fu21_ledger(&db, c1).map(|row| row.2),
        Some("detached".to_owned())
    );
    let (headers, _) = probe_upload_pack_body(port, path);
    assert!(headers.starts_with("HTTP/1.1 404"), "{headers}");

    // Phase A: the detach is blocked before its commit.
    let r2 = fu21_repush(&env, port, "fu21-int");
    let hold = Fu21Hold::hold(
        &db,
        "SELECT pg_advisory_xact_lock($1, $2)",
        vec![1_297_043_024_i32.into(), 1_229_867_349_i32.into()],
    );
    let child = fu21_spawn(&env, &["--path", path, "--yes"]);
    assert!(
        fu21_wait_advisory_waiters(&db, 1, Duration::from_secs(60)),
        "the detach never waited for the write lock"
    );
    child.sigint();
    let _ = fu21_wait_advisory_waiters(&db, 2, Duration::from_secs(5));
    hold.release();
    let a = child.wait(&env, Duration::from_secs(30));
    assert_eq!(a.code, 130, "{a:?}");
    assert_eq!(a.stdout, format!("interrupted {path}\n"));
    assert!(
        a.stderr
            .contains("interrupted before a cleanup was recorded"),
        "{a:?}"
    );
    assert_eq!(fu21_repo_id(&db, path), Some(r2));
    assert_eq!(fu21_ledger_for_repo(&db, r2), None);
    assert!(fu21_clone_ok(&env, port, path, "fu21-int-r2"));

    // Resume C1 (R2 stays live), then remove R2.
    let resumed = fu21_cli(
        &env,
        &["--path", path, "--yes", "--cleanup-id", &c1.to_string()],
    );
    assert_eq!(resumed.code, 0, "{resumed:?}");
    assert_eq!(
        resumed.stdout,
        format!("removed {path} (repo_id={r1}, cleanup_id={c1})\n")
    );
    assert_eq!(fu21_repo_id(&db, path), Some(r2));
    assert_eq!(
        fu21_ledger(&db, c1).map(|row| row.2),
        Some("swept".to_owned())
    );
    assert_eq!(fu21_object_rows(&db, r1), 0);
    let queue_idle = fu21_wait_count(
        &db,
        "SELECT (COUNT(*) = 0)::int::bigint AS n FROM push_queue WHERE status IN ('Queued', 'Running')",
        vec![],
        1,
        Duration::from_secs(30),
    );
    assert!(
        queue_idle,
        "the service reaper did not settle the orphaned queue row"
    );
    let last = fu21_cli(&env, &["--path", path, "--yes"]);
    assert_eq!(last.code, 0, "{last:?}");
    let c2 = fu21_ledger_for_repo(&db, r2).expect("ledger row for R2");
    assert_eq!(
        last.stdout,
        format!("removed {path} (repo_id={r2}, cleanup_id={c2})\n")
    );
    assert_eq!(fu21_repo_id(&db, path), None);
    fu10_shutdown(service, &stderr_path);
}

#[test]
fn github_sync_b3_pre_snapshot() {
    use std::sync::{Arc, Mutex};

    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig, PushPolicy, testing::isolated_config},
        github_sync::b3_it::{
            ClaimOutcome, EnqueueOutcome, EnqueueRequest, ExecuteOutcome, ExecuteRequest,
            GitObjectCache, GithubSyncB3Observer, GithubSyncBindingSnapshot, MEGA_BRANCH_NAME,
            PushExecContext, PushPayload, PushQueueKindEnum, Storage, VaultCore, apply_migrations,
            mock_object_storage, push_operation_id,
        },
        mega_refs,
    };
    use sea_orm::Database;

    let db = TestDatabase::create();
    let temp = TempDir::new().expect("tempdir");

    with_runtime(async {
        let mut config = isolated_config(temp.path().join("config"));
        config.database.db_url = db.db_url.clone();
        config.database.db_type = "postgres".to_string();
        config.redis.url = integration_redis_url();
        config.monorepo.push_policy = PushPolicy::Trunk;
        config.github_sync = GithubSyncConfig {
            enabled: true,
            ssh_host: "ssh.github.com:443".into(),
            ssh_user: "git".into(),
            ssh_host_key:
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
                    .into(),
            ssh_key_ref: "vault://github_sync/deploy-key".into(),
            bindings: vec![
                GithubSyncBinding {
                    id: "bind-p".into(),
                    path: "/projects/ox10".into(),
                    remote: "example/ox10".into(),
                },
                GithubSyncBinding {
                    id: "bind-missing".into(),
                    path: "/projects/not-created".into(),
                    remote: "example/not-created".into(),
                },
            ],
            ..GithubSyncConfig::default()
        };

        let conn = Database::connect(&db.db_url)
            .await
            .expect("connect test db");
        apply_migrations(&conn, false)
            .await
            .expect("apply migrations");
        snowflake::admit(&conn, &db.db_name, &db.db_url).await;

        let config_arc = Arc::new(config);
        let storage = Storage::new(Arc::clone(&config_arc), mock_object_storage())
            .await
            .expect("init storage");
        let vault_core = VaultCore::config(
            storage.vault_storage(),
            temp.path().join("ox10_vault_core_key.json"),
        )
        .await
        .expect("init vault");
        let storage = storage.with_vault(vault_core);

        // Seed root `/` and `/projects/ox10` initial native main ref.
        let b1 = Blob::from_content_with_kind(HashKind::Sha1, "v1").unwrap();
        let t_p1 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            b1.id,
            "a.txt".into(),
        )])
        .unwrap();
        let t_projects = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Tree,
            t_p1.id,
            "ox10".into(),
        )])
        .unwrap();
        let t_root = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Tree,
            t_projects.id,
            "projects".into(),
        )])
        .unwrap();
        let c_root =
            Commit::from_tree_id_with_kind(HashKind::Sha1, t_root.id, vec![], "root").unwrap();
        let c_p1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t_p1.id, vec![], "p1").unwrap();

        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_trees(
                vec![t_p1.clone(), t_projects.clone(), t_root.clone()],
                c_root.id,
                None,
            )
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c_root.clone(), c_p1.clone()], None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_refs(
                mega_refs::Model {
                    id: 1,
                    path: "/".to_string(),
                    ref_name: MEGA_BRANCH_NAME.to_string(),
                    ref_commit_hash: c_root.id.to_string(),
                    ref_tree_hash: t_root.id.to_string(),
                    created_at: chrono::Utc::now().naive_utc(),
                    updated_at: chrono::Utc::now().naive_utc(),
                    is_cl: false,
                },
                None,
            )
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_refs(
                mega_refs::Model {
                    id: 2,
                    path: "/projects/ox10".to_string(),
                    ref_name: MEGA_BRANCH_NAME.to_string(),
                    ref_commit_hash: c_p1.id.to_string(),
                    ref_tree_hash: t_p1.id.to_string(),
                    created_at: chrono::Utc::now().naive_utc(),
                    updated_at: chrono::Utc::now().naive_utc(),
                    is_cl: false,
                },
                None,
            )
            .await
            .unwrap();

        // Prepare new commit on `/projects/ox10` (n=1 push).
        let b2 = Blob::from_content_with_kind(HashKind::Sha1, "v2").unwrap();
        let t_p2 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            b2.id,
            "a.txt".into(),
        )])
        .unwrap();
        let c_p2 =
            Commit::from_tree_id_with_kind(HashKind::Sha1, t_p2.id, vec![c_p1.id], "p2").unwrap();
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b2.data.clone()))
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_trees(vec![t_p2.clone()], c_p2.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c_p2.clone()], None)
            .await
            .unwrap();

        // Attach pre-snapshot observer before B3 execution.
        let observed: Arc<Mutex<Vec<GithubSyncBindingSnapshot>>> = Arc::new(Mutex::new(Vec::new()));
        let observed_hook = Arc::clone(&observed);
        storage
            .push_queue_service
            .set_github_sync_b3_observer(Some(Arc::new(GithubSyncB3Observer {
                on_pre_snapshot: Some(Arc::new(move |snap| {
                    observed_hook.lock().unwrap().push(snap.clone());
                })),
                ..Default::default()
            })));

        let old_id = c_p1.id.to_string();
        let new_id = c_p2.id.to_string();
        let payload = PushPayload {
            n: 1,
            commits: vec![new_id.clone()],
            fork_base: Some(old_id.clone()),
        };
        let EnqueueOutcome::Inserted { id } = storage
            .push_queue_service
            .enqueue(EnqueueRequest {
                kind: PushQueueKindEnum::Push,
                operation_id: push_operation_id(&old_id, &new_id),
                path: "/projects/ox10".to_string(),
                old_id: old_id.clone(),
                new_id: new_id.clone(),
                payload: payload.to_json(),
                requester: Some("ox10-tester".to_string()),
                ref_name: Some(MEGA_BRANCH_NAME.to_string()),
                is_delete: false,
            })
            .await
            .expect("enqueue push")
        else {
            panic!("expected Inserted");
        };
        assert_eq!(
            storage
                .push_queue_service
                .storage()
                .claim_for_execution(id)
                .await
                .unwrap(),
            ClaimOutcome::Claimed
        );

        let redis_conn = ::redis::aio::ConnectionManager::new_lazy_with_config(
            ::redis::Client::open(integration_redis_url()).expect("redis client"),
            ::redis::aio::ConnectionManagerConfig::new(),
        )
        .expect("redis connection manager");
        let ctx = PushExecContext {
            storage: storage.clone(),
            git_object_cache: Arc::new(GitObjectCache {
                connection: redis_conn,
                prefix: String::new(),
            }),
            pre_apply_enter_barrier: None,
            pre_apply_release_barrier: None,
        };
        let outcome = storage
            .push_queue_service
            .execute_b3(
                ExecuteRequest {
                    id,
                    ..Default::default()
                },
                None,
                None,
                Some(&ctx),
            )
            .await
            .expect("execute_b3");
        assert!(
            matches!(outcome, ExecuteOutcome::Done { .. }),
            "{outcome:?}"
        );

        // Verify pre-snapshot ran exactly once BEFORE apply_push_in_txn.
        let snaps = observed.lock().unwrap().clone();
        assert_eq!(
            snaps.len(),
            1,
            "B3 round must freeze & sample pre-snapshot once"
        );
        assert_eq!(
            snaps[0].oids_by_path.get("/projects/ox10"),
            Some(&Some(old_id.clone())),
            "pre-snapshot must capture pre-apply OID before apply_push_in_txn"
        );
        assert_eq!(
            snaps[0].oids_by_path.get("/projects/not-created"),
            Some(&None),
            "missing native main must stay None"
        );

        // Confirm DB moved to `new_id` after apply (proving snapshot was pre-apply).
        let after = storage
            .mono_storage()
            .get_main_ref("/projects/ox10")
            .await
            .unwrap()
            .expect("ref after B3");
        assert_eq!(after.ref_commit_hash, new_id);
    });
}

#[test]
fn github_sync_b3_snapshot() {
    use std::sync::{Arc, Mutex};

    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig, PushPolicy, testing::isolated_config},
        github_sync::b3_it::{
            ClaimOutcome, EnqueueOutcome, EnqueueRequest, ExecuteOutcome, ExecuteRequest,
            GitObjectCache, GithubSyncB3Observer, GithubSyncBindingSnapshot, MEGA_BRANCH_NAME,
            PushExecContext, PushPayload, PushQueueKindEnum, Storage, VaultCore, apply_migrations,
            mock_object_storage, push_operation_id,
        },
        mega_refs,
    };
    use sea_orm::Database;

    let db = TestDatabase::create();
    let temp = TempDir::new().expect("tempdir");

    with_runtime(async {
        let mut config = isolated_config(temp.path().join("config"));
        config.database.db_url = db.db_url.clone();
        config.database.db_type = "postgres".to_string();
        config.redis.url = integration_redis_url();
        config.monorepo.push_policy = PushPolicy::Trunk;
        config.github_sync = GithubSyncConfig {
            enabled: true,
            ssh_host: "ssh.github.com:443".into(),
            ssh_user: "git".into(),
            ssh_host_key:
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
                    .into(),
            ssh_key_ref: "vault://github_sync/deploy-key".into(),
            bindings: vec![
                GithubSyncBinding {
                    id: "bind-anc".into(),
                    path: "/projects".into(),
                    remote: "example/projects".into(),
                },
                GithubSyncBinding {
                    id: "bind-p".into(),
                    path: "/projects/ox183".into(),
                    remote: "example/ox183".into(),
                },
                GithubSyncBinding {
                    id: "bind-desc".into(),
                    path: "/projects/ox183/sub".into(),
                    remote: "example/ox183-sub".into(),
                },
            ],
            ..GithubSyncConfig::default()
        };

        let conn = Database::connect(&db.db_url)
            .await
            .expect("connect test db");
        apply_migrations(&conn, false)
            .await
            .expect("apply migrations");
        snowflake::admit(&conn, &db.db_name, &db.db_url).await;

        let config_arc = Arc::new(config);
        let storage = Storage::new(Arc::clone(&config_arc), mock_object_storage())
            .await
            .expect("init storage");
        let vault_core = VaultCore::config(
            storage.vault_storage(),
            temp.path().join("ox183_vault_core_key.json"),
        )
        .await
        .expect("init vault");
        let storage = storage.with_vault(vault_core);

        let b1 = Blob::from_content_with_kind(HashKind::Sha1, "sub-v1").unwrap();
        let t_sub1 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            b1.id,
            "s.txt".into(),
        )])
        .unwrap();
        let t_p1 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Tree,
            t_sub1.id,
            "sub".into(),
        )])
        .unwrap();
        let t_proj1 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Tree,
            t_p1.id,
            "ox183".into(),
        )])
        .unwrap();
        let t_root1 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Tree,
            t_proj1.id,
            "projects".into(),
        )])
        .unwrap();

        let c_root1 =
            Commit::from_tree_id_with_kind(HashKind::Sha1, t_root1.id, vec![], "root").unwrap();
        let c_proj1 =
            Commit::from_tree_id_with_kind(HashKind::Sha1, t_proj1.id, vec![], "proj").unwrap();
        let c_p1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t_p1.id, vec![], "p1").unwrap();
        let c_sub1 =
            Commit::from_tree_id_with_kind(HashKind::Sha1, t_sub1.id, vec![], "sub1").unwrap();

        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_trees(
                vec![
                    t_sub1.clone(),
                    t_p1.clone(),
                    t_proj1.clone(),
                    t_root1.clone(),
                ],
                c_root1.id,
                None,
            )
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(
                vec![
                    c_root1.clone(),
                    c_proj1.clone(),
                    c_p1.clone(),
                    c_sub1.clone(),
                ],
                None,
            )
            .await
            .unwrap();

        for (idx, (p, c, t)) in [
            ("/", &c_root1, &t_root1),
            ("/projects", &c_proj1, &t_proj1),
            ("/projects/ox183", &c_p1, &t_p1),
            ("/projects/ox183/sub", &c_sub1, &t_sub1),
        ]
        .into_iter()
        .enumerate()
        {
            storage
                .mono_storage()
                .save_refs(
                    mega_refs::Model {
                        id: (idx + 1) as i64,
                        path: p.to_string(),
                        ref_name: MEGA_BRANCH_NAME.to_string(),
                        ref_commit_hash: c.id.to_string(),
                        ref_tree_hash: t.id.to_string(),
                        created_at: chrono::Utc::now().naive_utc(),
                        updated_at: chrono::Utc::now().naive_utc(),
                        is_cl: false,
                    },
                    None,
                )
                .await
                .unwrap();
        }

        // Push to `/projects/ox183` modifying `sub/s.txt`.
        let b2 = Blob::from_content_with_kind(HashKind::Sha1, "sub-v2").unwrap();
        let t_sub2 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            b2.id,
            "s.txt".into(),
        )])
        .unwrap();
        let t_p2 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Tree,
            t_sub2.id,
            "sub".into(),
        )])
        .unwrap();
        let c_p2 =
            Commit::from_tree_id_with_kind(HashKind::Sha1, t_p2.id, vec![c_p1.id], "p2").unwrap();
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b2.data.clone()))
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_trees(vec![t_sub2.clone(), t_p2.clone()], c_p2.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c_p2.clone()], None)
            .await
            .unwrap();

        let events: Arc<Mutex<Vec<(&'static str, GithubSyncBindingSnapshot)>>> =
            Arc::new(Mutex::new(Vec::new()));
        let ev_pre = Arc::clone(&events);
        let ev_post = Arc::clone(&events);
        storage
            .push_queue_service
            .set_github_sync_b3_observer(Some(Arc::new(GithubSyncB3Observer {
                on_pre_snapshot: Some(Arc::new(move |s| {
                    ev_pre.lock().unwrap().push(("pre", s.clone()));
                })),
                on_post_snapshot: Some(Arc::new(move |s| {
                    ev_post.lock().unwrap().push(("post", s.clone()));
                })),
                ..Default::default()
            })));

        let old_id = c_p1.id.to_string();
        let new_id = c_p2.id.to_string();
        let payload = PushPayload {
            n: 1,
            commits: vec![new_id.clone()],
            fork_base: Some(old_id.clone()),
        };
        let EnqueueOutcome::Inserted { id } = storage
            .push_queue_service
            .enqueue(EnqueueRequest {
                kind: PushQueueKindEnum::Push,
                operation_id: push_operation_id(&old_id, &new_id),
                path: "/projects/ox183".to_string(),
                old_id: old_id.clone(),
                new_id: new_id.clone(),
                payload: payload.to_json(),
                requester: Some("ox183-tester".to_string()),
                ref_name: Some(MEGA_BRANCH_NAME.to_string()),
                is_delete: false,
            })
            .await
            .expect("enqueue")
        else {
            panic!("expected Inserted");
        };
        assert_eq!(
            storage
                .push_queue_service
                .storage()
                .claim_for_execution(id)
                .await
                .unwrap(),
            ClaimOutcome::Claimed
        );

        let redis_conn = ::redis::aio::ConnectionManager::new_lazy_with_config(
            ::redis::Client::open(integration_redis_url()).expect("redis client"),
            ::redis::aio::ConnectionManagerConfig::new(),
        )
        .expect("redis conn");
        let ctx = PushExecContext {
            storage: storage.clone(),
            git_object_cache: Arc::new(GitObjectCache {
                connection: redis_conn,
                prefix: String::new(),
            }),
            pre_apply_enter_barrier: None,
            pre_apply_release_barrier: None,
        };
        let outcome = storage
            .push_queue_service
            .execute_b3(
                ExecuteRequest {
                    id,
                    ..Default::default()
                },
                None,
                None,
                Some(&ctx),
            )
            .await
            .expect("execute_b3");
        assert!(
            matches!(outcome, ExecuteOutcome::Done { .. }),
            "{outcome:?}"
        );

        let recorded = events.lock().unwrap();
        assert_eq!(recorded.len(), 2);
        assert_eq!(recorded[0].0, "pre");
        assert_eq!(recorded[1].0, "post");
        assert_eq!(recorded[0].1.bindings, recorded[1].1.bindings);

        let pre = &recorded[0].1.oids_by_path;
        let post = &recorded[1].1.oids_by_path;
        assert_eq!(pre.get("/projects/ox183"), Some(&Some(old_id)));
        assert_eq!(post.get("/projects/ox183"), Some(&Some(new_id.clone())));
        assert_ne!(pre.get("/projects"), post.get("/projects"));
        assert_ne!(
            pre.get("/projects/ox183/sub"),
            post.get("/projects/ox183/sub")
        );
    });
}

#[test]
fn github_sync_b3_outbox_atomicity() {
    use std::sync::Arc;

    use git_internal::{
        hash::{HashKind, ObjectHash},
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig, PushPolicy, testing::isolated_config},
        github_sync::b3_it::{
            ClaimOutcome, EnqueueOutcome, EnqueueRequest, ExecuteOutcome, ExecuteRequest,
            GitObjectCache, GithubSyncOutboxEntity, MEGA_BRANCH_NAME, OutboxEventKind,
            OutboxRowCandidate, PushExecContext, PushPayload, PushQueueKindEnum, Storage,
            VaultCore, apply_migrations, compute_binding_config_identity, mock_object_storage,
        },
        mega_refs,
    };
    use sea_orm::{ConnectionTrait, Database, DbBackend, EntityTrait, Statement};

    let db = TestDatabase::create();
    let temp = TempDir::new().expect("tempdir");

    with_runtime(async {
        let mut config = isolated_config(temp.path().join("config"));
        config.database.db_url = db.db_url.clone();
        config.database.db_type = "postgres".to_string();
        config.redis.url = integration_redis_url();
        config.monorepo.push_policy = PushPolicy::Trunk;
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            ssh_host: "ssh.github.com:443".into(),
            ssh_user: "git".into(),
            ssh_host_key:
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
                    .into(),
            ssh_key_ref: "vault://github_sync/deploy-key".into(),
            bindings: vec![
                GithubSyncBinding {
                    id: "bind-anc".into(),
                    path: "/projects".into(),
                    remote: "example/projects".into(),
                },
                GithubSyncBinding {
                    id: "bind-p".into(),
                    path: "/projects/ox35".into(),
                    remote: "example/ox35".into(),
                },
                GithubSyncBinding {
                    id: "bind-keep".into(),
                    path: "/projects/ox35/keep".into(),
                    remote: "example/ox35-keep".into(),
                },
                GithubSyncBinding {
                    id: "bind-drop".into(),
                    path: "/projects/ox35/drop".into(),
                    remote: "example/ox35-drop".into(),
                },
            ],
            ..GithubSyncConfig::default()
        };
        config.github_sync = sync_cfg.clone();

        let conn = Database::connect(&db.db_url)
            .await
            .expect("connect test db");
        apply_migrations(&conn, false)
            .await
            .expect("apply migrations");
        snowflake::admit(&conn, &db.db_name, &db.db_url).await;

        let config_arc = Arc::new(config);
        let storage = Storage::new(Arc::clone(&config_arc), mock_object_storage())
            .await
            .expect("init storage");
        let vault_core = VaultCore::config(
            storage.vault_storage(),
            temp.path().join("ox35_vault_core_key.json"),
        )
        .await
        .expect("vault core");
        let storage = storage.with_vault(vault_core);

        // Seed `/projects/ox35/{keep,drop}` tree & native main refs.
        let b_keep1 = Blob::from_content_with_kind(HashKind::Sha1, "keep-v1\n").unwrap();
        let b_drop1 = Blob::from_content_with_kind(HashKind::Sha1, "drop-v1\n").unwrap();
        let t_keep1 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            b_keep1.id,
            "k.txt".into(),
        )])
        .unwrap();
        let t_drop1 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            b_drop1.id,
            "d.txt".into(),
        )])
        .unwrap();
        let t_p1 = Tree::from_tree_items(vec![
            TreeItem::new(TreeItemMode::Tree, t_drop1.id, "drop".into()),
            TreeItem::new(TreeItemMode::Tree, t_keep1.id, "keep".into()),
        ])
        .unwrap();
        let t_proj1 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Tree,
            t_p1.id,
            "ox35".into(),
        )])
        .unwrap();
        let t_root1 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Tree,
            t_proj1.id,
            "projects".into(),
        )])
        .unwrap();

        let c_root1 =
            Commit::from_tree_id_with_kind(HashKind::Sha1, t_root1.id, vec![], "root1").unwrap();
        let c_proj1 =
            Commit::from_tree_id_with_kind(HashKind::Sha1, t_proj1.id, vec![], "proj1").unwrap();
        let c_p1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t_p1.id, vec![], "p1").unwrap();
        let c_keep1 =
            Commit::from_tree_id_with_kind(HashKind::Sha1, t_keep1.id, vec![], "keep1").unwrap();
        let c_drop1 =
            Commit::from_tree_id_with_kind(HashKind::Sha1, t_drop1.id, vec![], "drop1").unwrap();

        for b in [&b_keep1, &b_drop1] {
            storage
                .git_service
                .save_object_from_raw(bytes::Bytes::from(b.data.clone()))
                .await
                .unwrap();
        }
        storage
            .mono_storage()
            .save_mega_trees(
                vec![
                    t_keep1.clone(),
                    t_drop1.clone(),
                    t_p1.clone(),
                    t_proj1.clone(),
                    t_root1.clone(),
                ],
                c_root1.id,
                None,
            )
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(
                vec![
                    c_root1.clone(),
                    c_proj1.clone(),
                    c_p1.clone(),
                    c_keep1.clone(),
                    c_drop1.clone(),
                ],
                None,
            )
            .await
            .unwrap();
        for (idx, (p, c, t)) in [
            ("/", &c_root1, &t_root1),
            ("/projects", &c_proj1, &t_proj1),
            ("/projects/ox35", &c_p1, &t_p1),
            ("/projects/ox35/keep", &c_keep1, &t_keep1),
            ("/projects/ox35/drop", &c_drop1, &t_drop1),
        ]
        .into_iter()
        .enumerate()
        {
            storage
                .mono_storage()
                .save_refs(
                    mega_refs::Model {
                        id: (idx + 1) as i64,
                        path: p.to_string(),
                        ref_name: MEGA_BRANCH_NAME.to_string(),
                        ref_commit_hash: c.id.to_string(),
                        ref_tree_hash: t.id.to_string(),
                        created_at: chrono::Utc::now().naive_utc(),
                        updated_at: chrono::Utc::now().naive_utc(),
                        is_cl: false,
                    },
                    None,
                )
                .await
                .unwrap();
        }

        // Prepare push updating `keep/` and removing `drop/`.
        let b_keep2 = Blob::from_content_with_kind(HashKind::Sha1, "keep-v2\n").unwrap();
        let t_keep2 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            b_keep2.id,
            "k.txt".into(),
        )])
        .unwrap();
        let t_p2 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Tree,
            t_keep2.id,
            "keep".into(),
        )])
        .unwrap();
        let c_p2 =
            Commit::from_tree_id_with_kind(HashKind::Sha1, t_p2.id, vec![c_p1.id], "p2").unwrap();
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b_keep2.data.clone()))
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_trees(vec![t_keep2.clone(), t_p2.clone()], c_p2.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c_p2.clone()], None)
            .await
            .unwrap();

        let old_id = c_p1.id.to_string();
        let new_id = c_p2.id.to_string();
        let payload = PushPayload {
            n: 1,
            commits: vec![new_id.clone()],
            fork_base: Some(old_id.clone()),
        };

        let redis_conn = ::redis::aio::ConnectionManager::new_lazy_with_config(
            ::redis::Client::open(integration_redis_url()).expect("redis client"),
            ::redis::aio::ConnectionManagerConfig::new(),
        )
        .expect("redis conn");
        let ctx = PushExecContext {
            storage: storage.clone(),
            git_object_cache: Arc::new(GitObjectCache {
                connection: redis_conn,
                prefix: String::new(),
            }),
            pre_apply_enter_barrier: None,
            pre_apply_release_barrier: None,
        };

        // Phase 1: Inject an outbox INSERT failure on the 2nd binding (`bind-p`) after
        // `bind-anc` was already inserted inside the same B3 transaction. Verify atomic
        // rollback of ALL ref writes, queue Done status, and earlier outbox rows.
        for sql in [
            r#"
            CREATE OR REPLACE FUNCTION ox35_fail_outbox_insert() RETURNS trigger AS $$
            BEGIN
                IF NEW.binding_id = 'bind-p' THEN
                    RAISE EXCEPTION 'ox35 injected outbox insert failure';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
            "#,
            r#"
            CREATE TRIGGER trg_ox35_fail_outbox_insert
                BEFORE INSERT ON github_sync_outbox
                FOR EACH ROW EXECUTE FUNCTION ox35_fail_outbox_insert()
            "#,
        ] {
            conn.execute_raw(Statement::from_string(DbBackend::Postgres, sql.to_owned()))
                .await
                .expect("install outbox failure trigger");
        }

        let EnqueueOutcome::Inserted { id: fail_id } = storage
            .push_queue_service
            .enqueue(EnqueueRequest {
                kind: PushQueueKindEnum::Push,
                operation_id: "ox35-it-fail".into(),
                path: "/projects/ox35".into(),
                old_id: old_id.clone(),
                new_id: new_id.clone(),
                payload: payload.to_json(),
                requester: Some("ox35-tester".into()),
                ref_name: Some(MEGA_BRANCH_NAME.into()),
                is_delete: false,
            })
            .await
            .expect("enqueue fail_id")
        else {
            panic!("expected Inserted");
        };
        assert_eq!(
            storage
                .push_queue_service
                .storage()
                .claim_for_execution(fail_id)
                .await
                .unwrap(),
            ClaimOutcome::Claimed
        );

        let fail_out = storage
            .push_queue_service
            .execute_b3(
                ExecuteRequest {
                    id: fail_id,
                    ..Default::default()
                },
                None,
                None,
                Some(&ctx),
            )
            .await
            .expect("execute_b3 fail_id");
        assert!(
            matches!(
                fail_out,
                ExecuteOutcome::Failed { ref message, .. }
                    if message.contains("ox35 injected outbox insert failure")
            ),
            "expected outbox insert failure outcome: {fail_out:?}"
        );

        // Verify ALL ref writes rolled back.
        assert_eq!(
            storage
                .mono_storage()
                .get_main_ref("/projects")
                .await
                .unwrap()
                .unwrap()
                .ref_commit_hash,
            c_proj1.id.to_string()
        );
        assert_eq!(
            storage
                .mono_storage()
                .get_main_ref("/projects/ox35")
                .await
                .unwrap()
                .unwrap()
                .ref_commit_hash,
            old_id
        );
        assert_eq!(
            storage
                .mono_storage()
                .get_main_ref("/projects/ox35/keep")
                .await
                .unwrap()
                .unwrap()
                .ref_commit_hash,
            c_keep1.id.to_string()
        );
        assert_eq!(
            storage
                .mono_storage()
                .get_main_ref("/projects/ox35/drop")
                .await
                .unwrap()
                .unwrap()
                .ref_commit_hash,
            c_drop1.id.to_string()
        );
        // Verify queue row is Failed (not Done).
        let fail_status: String = conn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT status::text AS status FROM push_queue WHERE id = $1",
                [fail_id.into()],
            ))
            .await
            .unwrap()
            .unwrap()
            .try_get("", "status")
            .unwrap();
        assert_eq!(fail_status, "Failed");
        // Verify 0 outbox rows committed (even `bind-anc` rolled back).
        let outbox_rows_after_fail = GithubSyncOutboxEntity::find().all(&conn).await.unwrap();
        assert!(
            outbox_rows_after_fail.is_empty(),
            "outbox insert failure must roll back all outbox rows: {outbox_rows_after_fail:?}"
        );

        // Phase 2: Drop the failure trigger and execute the push cleanly.
        conn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            "DROP TRIGGER trg_ox35_fail_outbox_insert ON github_sync_outbox".to_owned(),
        ))
        .await
        .expect("drop failure trigger");

        let EnqueueOutcome::Inserted { id: ok_id } = storage
            .push_queue_service
            .enqueue(EnqueueRequest {
                kind: PushQueueKindEnum::Push,
                operation_id: "ox35-it-ok".into(),
                path: "/projects/ox35".into(),
                old_id: old_id.clone(),
                new_id: new_id.clone(),
                payload: payload.to_json(),
                requester: Some("ox35-tester".into()),
                ref_name: Some(MEGA_BRANCH_NAME.into()),
                is_delete: false,
            })
            .await
            .expect("enqueue ok_id")
        else {
            panic!("expected Inserted");
        };
        assert_eq!(
            storage
                .push_queue_service
                .storage()
                .claim_for_execution(ok_id)
                .await
                .unwrap(),
            ClaimOutcome::Claimed
        );
        let ok_out = storage
            .push_queue_service
            .execute_b3(
                ExecuteRequest {
                    id: ok_id,
                    ..Default::default()
                },
                None,
                None,
                Some(&ctx),
            )
            .await
            .expect("execute_b3 ok_id");
        assert!(matches!(ok_out, ExecuteOutcome::Done { .. }), "{ok_out:?}");

        let committed = GithubSyncOutboxEntity::find().all(&conn).await.unwrap();
        assert_eq!(committed.len(), 4, "expected 4 committed outbox rows");
        let zero_sha1 = ObjectHash::zero_for_kind(HashKind::Sha1).to_string();

        let post_proj = storage
            .mono_storage()
            .get_main_ref("/projects")
            .await
            .unwrap()
            .unwrap()
            .ref_commit_hash;
        let post_keep = storage
            .mono_storage()
            .get_main_ref("/projects/ox35/keep")
            .await
            .unwrap()
            .unwrap()
            .ref_commit_hash;
        assert!(
            storage
                .mono_storage()
                .get_main_ref("/projects/ox35/drop")
                .await
                .unwrap()
                .is_none()
        );

        for model in &committed {
            assert_eq!(model.queue_id, ok_id);
            let ev = OutboxRowCandidate::from_model(model).expect("decode outbox row");
            let binding = sync_cfg
                .bindings
                .iter()
                .find(|b| b.id == model.binding_id)
                .expect("binding exists");
            assert_eq!(ev.identity.path, binding.path);
            assert_eq!(ev.identity.remote, binding.remote);
            assert_eq!(
                ev.identity.config_identity,
                compute_binding_config_identity(&sync_cfg, binding)
            );
            match model.binding_id.as_str() {
                "bind-anc" => {
                    assert_eq!(ev.kind, OutboxEventKind::Upsert);
                    assert_eq!(ev.old_oid, c_proj1.id.to_string());
                    assert_eq!(ev.new_oid, post_proj);
                }
                "bind-p" => {
                    assert_eq!(ev.kind, OutboxEventKind::Upsert);
                    assert_eq!(ev.old_oid, old_id);
                    assert_eq!(ev.new_oid, new_id);
                }
                "bind-keep" => {
                    assert_eq!(ev.kind, OutboxEventKind::Advance);
                    assert_eq!(ev.old_oid, c_keep1.id.to_string());
                    assert_eq!(ev.new_oid, post_keep);
                }
                "bind-drop" => {
                    assert_eq!(ev.kind, OutboxEventKind::Delete);
                    assert_eq!(ev.old_oid, c_drop1.id.to_string());
                    assert_eq!(ev.new_oid, zero_sha1);
                }
                other => panic!("unexpected binding_id {other}"),
            }
        }
    });
}
