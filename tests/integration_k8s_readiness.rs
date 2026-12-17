//! Unix lifecycle checks against the real CLI and HTTP service.
#![cfg(unix)]

mod common;

use std::{
    io::ErrorKind,
    net::{TcpListener, TcpStream},
    os::unix::process::ExitStatusExt,
    path::Path,
    process::{Child, Command, ExitStatus, Stdio},
    thread::sleep,
    time::{Duration, Instant},
};

use sea_orm::{ConnectionTrait, Database, DatabaseBackend, Statement, TransactionTrait};
use url::Url;

struct Process(Child);

impl Process {
    fn start(root: &Path, db_url: &str, args: &[&str]) -> Self {
        let child = Command::new(env!("CARGO_BIN_EXE_mega2"))
            .env_clear()
            .env("PATH", std::env::var_os("PATH").unwrap_or_default())
            .env("MEGA_BASE_DIR", root.join("base"))
            .env("MEGA_CACHE_DIR", root.join("cache"))
            .env("MEGA_DATABASE__DB_TYPE", "postgres")
            .env("MEGA_DATABASE__DB_URL", db_url)
            .env("MEGA_DATABASE__CONNECT_TIMEOUT", "60")
            .env("MEGA_DATABASE__ACQUIRE_TIMEOUT", "60")
            .env("MEGA_DATABASE__MAX_CONNECTION", "4")
            .env("MEGA_DATABASE__MIN_CONNECTION", "1")
            .env("MEGA_REDIS__URL", std::env::var("MEGA_REDIS__URL").unwrap())
            .env("MEGA_OBJECT_STORAGE__STORAGE_TYPE", "local")
            .env("MEGA_OBJECT_STORAGE__LOCAL__ROOT_DIR", root.join("objects"))
            .env("MEGA_CEDAR__ENFORCEMENT", "off")
            .env("MEGA_MONOREPO__PUSH_POLICY", "trunk")
            .env("MEGA_MONOREPO__OBJECT_FORMAT", "sha1")
            .env("MEGA_VIEWS__ENABLED", "true")
            .env("MEGA_GIT__PUSH_AUTH", "none")
            .env("MEGA_GIT__SSH_RECEIVE_PACK", "false")
            .current_dir(root)
            .arg("--config")
            .arg(root.join("config.toml"))
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        Self(child)
    }

    fn wait_for<T>(&mut self, mut ready: impl FnMut() -> Option<T>) -> T {
        let start = Instant::now();
        loop {
            assert_eq!(self.0.try_wait().unwrap(), None, "early process exit");
            if let Some(result) = ready() {
                return result;
            }
            assert!(
                start.elapsed() < Duration::from_secs(120),
                "startup timed out"
            );
            sleep(Duration::from_millis(50));
        }
    }

    fn signal(&mut self, signal: i32) -> ExitStatus {
        let pid = libc::pid_t::try_from(self.0.id()).unwrap();
        // SAFETY: only signal our own, unreaped child.
        assert_eq!(unsafe { libc::kill(pid, signal) }, 0);
        let start = Instant::now();
        loop {
            if let Some(status) = self.0.try_wait().unwrap() {
                return status;
            }
            assert!(
                start.elapsed() < Duration::from_secs(20),
                "shutdown timed out"
            );
            sleep(Duration::from_millis(50));
        }
    }
}

impl Drop for Process {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

struct DatabaseGuard {
    name: String,
    admin: sea_orm::DatabaseConnection,
    runtime: tokio::runtime::Runtime,
}

impl DatabaseGuard {
    fn create(url: &str) -> Self {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let admin = runtime.block_on(Database::connect(url)).unwrap();
        let name = format!("mega2_k8s_{}", uuid::Uuid::new_v4().simple());
        let sql =
            Statement::from_string(DatabaseBackend::Postgres, format!("CREATE DATABASE {name}"));
        runtime.block_on(admin.execute_raw(sql)).unwrap();
        Self {
            name,
            admin,
            runtime,
        }
    }
}

impl Drop for DatabaseGuard {
    fn drop(&mut self) {
        let sql = Statement::from_string(
            DatabaseBackend::Postgres,
            format!("DROP DATABASE {} WITH (FORCE)", self.name),
        );
        let dropped = self.runtime.block_on(self.admin.execute_raw(sql));
        if !std::thread::panicking() {
            dropped.unwrap();
        }
    }
}

fn blocked_startup(
    database: &DatabaseGuard,
    url: &Url,
    root: &Path,
    args: &[&str],
    lock: &str,
    relation: &str,
) {
    let runtime = &database.runtime;
    let db = runtime.block_on(Database::connect(url.as_str())).unwrap();
    let txn = runtime.block_on(db.begin()).unwrap();
    runtime
        .block_on(txn.execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            lock.to_owned(),
        )))
        .unwrap();
    let mut child = Process::start(root, url.as_str(), args);
    child.wait_for(|| {
        // Refresh pg_stat_activity inside the same transaction that owns the lock.
        runtime.block_on(async {
            txn.execute_raw(Statement::from_string(DatabaseBackend::Postgres, "SELECT pg_stat_clear_snapshot()".to_owned())).await.unwrap();
            let row = txn.query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT 1 AS waiting FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() AND wait_event_type = 'Lock' AND pg_backend_pid() = ANY(pg_blocking_pids(pid)) AND query ILIKE $1",
                [format!("%{relation}%").into()],
            )).await.unwrap();
            row.map(|_| ())
        })
    });
    assert_eq!(
        child.signal(libc::SIGTERM).code(),
        Some(1),
        "{args:?} waiting on {relation}"
    );
    runtime.block_on(txn.rollback()).unwrap();
    runtime.block_on(db.close()).unwrap();
}

#[test]
fn k8s_readiness_sigterm_exit_143() {
    let mut url = Url::parse(&std::env::var("MEGA_DATABASE__DB_URL").unwrap()).unwrap();
    let root = tempfile::tempdir().unwrap();
    common::write_full_config(&root.path().join("config.toml"));

    // Accept the initial connection but never complete the PostgreSQL handshake.
    // This observes initialization without depending on a scheduling delay.
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let mut stalled = url.clone();
    stalled.set_host(Some("127.0.0.1")).unwrap();
    stalled
        .set_port(Some(listener.local_addr().unwrap().port()))
        .unwrap();
    let remove = &[
        "import-repo",
        "remove",
        "--path",
        "/third-party/acme/lib",
        "--yes",
    ][..];
    for (args, signal, expected) in [
        (remove, libc::SIGINT, 130),
        (remove, libc::SIGTERM, 143),
        (&["service", "init", "--yes"][..], libc::SIGHUP, 0),
        (&["service", "http", "-p", "0"][..], libc::SIGHUP, 0),
        (&["service", "init", "--yes"][..], libc::SIGTERM, 143),
        (&["service", "init", "--yes"][..], libc::SIGINT, 130),
        (
            &["service", "http", "--host", "127.0.0.1", "-p", "0"][..],
            libc::SIGTERM,
            1,
        ),
    ] {
        let mut child = Process::start(root.path(), stalled.as_str(), args);
        let _connection = child.wait_for(|| match listener.accept() {
            Ok((stream, _)) => Some(stream),
            Err(e) if e.kind() == ErrorKind::WouldBlock => None,
            Err(e) => panic!("accept failed: {e}"),
        });
        let status = child.signal(signal);
        if signal == libc::SIGHUP {
            assert_eq!(status.signal(), Some(libc::SIGHUP));
        } else {
            assert_eq!(status.code(), Some(expected), "{args:?}");
        }
    }

    let database = DatabaseGuard::create(url.as_str());
    url.set_path(&database.name);
    let addr = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    let mut child = Process::start(
        root.path(),
        url.as_str(),
        &[
            "service",
            "http",
            "--host",
            "127.0.0.1",
            "-p",
            &addr.port().to_string(),
        ],
    );
    let endpoint = format!("http://{addr}/api/openapi.json");
    let client = reqwest::blocking::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    child.wait_for(|| {
        client
            .get(&endpoint)
            .send()
            .ok()
            .filter(|reply| reply.status().is_success())
    });
    assert!(child.signal(libc::SIGTERM).success());
    assert_eq!(
        TcpStream::connect(addr).unwrap_err().kind(),
        ErrorKind::ConnectionRefused
    );

    let queue_lock = "SELECT id FROM queue_control WHERE id = 1 FOR UPDATE";
    for args in [
        &["service", "http", "-p", "0"][..],
        &["service", "multi", "http", "-p", "0"][..],
    ] {
        blocked_startup(
            &database,
            &url,
            root.path(),
            args,
            queue_lock,
            "queue_control",
        );
    }
    // A SHARE lock permits Vault reads, but holds back the first SSH host-key write.
    blocked_startup(
        &database,
        &url,
        root.path(),
        &["service", "ssh", "--ssh-port", "0"],
        "LOCK TABLE vault IN SHARE MODE",
        "vault",
    );
    for multi in [false, true] {
        let ssh = TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap();
        let http_port = addr.port().to_string();
        let mut args = if multi {
            vec!["service", "multi", "http", "ssh", "-p", &http_port]
        } else {
            vec!["service", "ssh"]
        };
        let port = ssh.port().to_string();
        args.extend(["--host", "127.0.0.1", "--ssh-port", &port]);
        let mut child = Process::start(root.path(), url.as_str(), &args);
        if multi {
            child.wait_for(|| {
                client
                    .get(&endpoint)
                    .send()
                    .ok()
                    .filter(|reply| reply.status().is_success())
            });
        }
        child.wait_for(|| TcpStream::connect(ssh).ok());
        assert!(child.signal(libc::SIGTERM).success(), "{args:?}");
        assert_eq!(
            TcpStream::connect(ssh).unwrap_err().kind(),
            ErrorKind::ConnectionRefused
        );
    }
}
