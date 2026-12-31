//! Unix lifecycle checks against the real CLI and HTTP service.
#![cfg(unix)]

#[path = "common/snowflake.rs"]
pub mod snowflake;

mod common;

use std::{
    io::ErrorKind,
    net::{TcpListener, TcpStream},
    os::unix::process::ExitStatusExt,
    path::Path,
    process::{Child, Command, ExitStatus, Stdio},
    sync::Arc,
    thread::sleep,
    time::{Duration, Instant},
};

use sea_orm::{ConnectionTrait, Database, DatabaseBackend, Statement, TransactionTrait};
use url::Url;

struct Process(Child);

impl Process {
    fn start(root: &Path, db_url: &str, args: &[&str]) -> Self {
        Self(Self::command(root, db_url, args).spawn().unwrap())
    }

    fn command(root: &Path, db_url: &str, args: &[&str]) -> Command {
        let mut child = Command::new(env!("CARGO_BIN_EXE_mega2"));
        child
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
            .env("MEGA_REDIS__URL", snowflake::redis_url())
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
            .stderr(Stdio::null());
        child
    }

    fn wait_for<T>(&mut self, mut ready: impl FnMut() -> Option<T>) -> T {
        let start = Instant::now();
        loop {
            if let Some(status) = self.0.try_wait().unwrap() {
                use std::io::Read;
                let mut err = String::new();
                if let Some(mut stderr) = self.0.stderr.take() {
                    stderr.read_to_string(&mut err).unwrap();
                }
                panic!(
                    "early process exit: {status}, schema={}, lease={}, timeout={}",
                    err.contains("schema") || err.contains("qualified"),
                    err.contains("Snowflake"),
                    err.contains("timeout") || err.contains("timed out")
                );
            }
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
        snowflake::stop_child(&mut self.0);
    }
}

struct DatabaseGuard {
    runtime_role: Option<String>,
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
            runtime_role: None,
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
        let role = self.runtime_role.as_ref().map(|role| {
            self.runtime
                .block_on(self.admin.execute_unprepared(&format!("DROP ROLE {role}")))
        });
        if !std::thread::panicking() {
            dropped.unwrap();
            role.transpose().unwrap();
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
    database
        .runtime
        .block_on(snowflake::prepare(&database.name, url.as_str()));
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

#[test]
fn k8s_readiness_runtime_ddl_denied() {
    let root = tempfile::tempdir().unwrap();
    common::write_full_config(&root.path().join("config.toml"));
    let mut url = Url::parse(&std::env::var("MEGA_DATABASE__DB_URL").unwrap()).unwrap();
    let mut fixture = DatabaseGuard::create(url.as_str());
    url.set_path(&fixture.name);
    let rt = &fixture.runtime;
    let owner = rt.block_on(Database::connect(url.as_str())).unwrap();
    let execute = |sql: &str| {
        rt.block_on(owner.execute_unprepared(sql)).unwrap();
    };

    let role = format!("runtime_{}", uuid::Uuid::new_v4().simple());
    let password = uuid::Uuid::new_v4().simple().to_string();
    execute(&format!("CREATE ROLE {role} LOGIN PASSWORD '{password}'"));
    fixture.runtime_role = Some(role.clone());
    // Set grants before provisioning: the qualified catalog binds object ACLs.
    execute(&format!(
        "REVOKE CREATE ON SCHEMA public FROM PUBLIC;
         ALTER DEFAULT PRIVILEGES GRANT USAGE ON SCHEMAS TO {role};
         ALTER DEFAULT PRIVILEGES GRANT SELECT,INSERT,UPDATE,DELETE ON TABLES TO {role};
         ALTER DEFAULT PRIVILEGES GRANT USAGE,SELECT ON SEQUENCES TO {role};
         CREATE SCHEMA startup_probe;
         CREATE SEQUENCE startup_probe.attempt;
         CREATE FUNCTION startup_probe.observe() RETURNS event_trigger LANGUAGE plpgsql AS $$
         BEGIN
            IF session_user = '{role}' THEN
                PERFORM nextval('startup_probe.attempt');
            END IF;
         END $$;
         CREATE EVENT TRIGGER observe_startup ON ddl_command_start
            EXECUTE FUNCTION startup_probe.observe()"
    ));
    let mut runtime_url = url.clone();
    runtime_url.set_username(&role).unwrap();
    runtime_url.set_password(Some(&password)).unwrap();
    let restricted = rt
        .block_on(Database::connect(runtime_url.as_str()))
        .unwrap();
    let denied = rt
        .block_on(restricted.execute_unprepared("CREATE TABLE public.forbidden(id int)"))
        .unwrap_err();
    assert!(denied.to_string().contains("permission denied"));
    rt.block_on(restricted.close()).unwrap();
    let attempted = || {
        rt.block_on(owner.query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT is_called FROM startup_probe.attempt",
        )))
        .unwrap()
        .unwrap()
        .try_get::<bool>("", "is_called")
        .unwrap()
    };
    // Sequence increments survive rollback. Prove the observer sees rejected DDL too.
    assert!(attempted());
    execute("SELECT setval('startup_probe.attempt', 1, false)");

    let start = |port: u16| {
        Process(
            Process::command(
                root.path(),
                runtime_url.as_str(),
                &[
                    "service",
                    "http",
                    "--host",
                    "127.0.0.1",
                    "-p",
                    &port.to_string(),
                ],
            )
            .env("MEGA_DATABASE__AUTO_MIGRATE", "false")
            .stderr(Stdio::piped())
            .spawn()
            .unwrap(),
        )
    };
    let reject = |expected: &str| {
        use std::io::Read;
        let mut process = start(0);
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            if let Some(status) = process.0.try_wait().unwrap() {
                assert_eq!(status.code(), Some(1));
                break;
            }
            assert!(
                Instant::now() < deadline,
                "expected startup rejection: {expected}"
            );
            sleep(Duration::from_millis(30));
        }
        let mut stderr = String::new();
        process
            .0
            .stderr
            .take()
            .unwrap()
            .read_to_string(&mut stderr)
            .unwrap();
        assert!(!stderr.contains(&password));
        assert!(
            stderr.contains(expected),
            "expected error containing {expected}"
        );
        assert!(!attempted(), "DDL during startup: {expected}");
    };
    reject("migrations pending");
    // Run the real migrations, stopping before the service registers its family.
    rt.block_on(mega2_core::traces_migration_ops::apply_migrations(
        &owner, false,
    ))
    .unwrap();
    reject("qualified family missing with auto_migrate disabled");
    let digest = rt.block_on(snowflake::identify(
        &owner,
        &fixture.name,
        url.as_str(),
        false,
    ));
    snowflake::authorize(&digest);
    let mut setup = Process::start(root.path(), url.as_str(), &["service", "init", "--yes"]);
    let deadline = Instant::now() + Duration::from_secs(60);
    loop {
        if let Some(status) = setup.0.try_wait().unwrap() {
            assert!(status.success());
            break;
        }
        assert!(Instant::now() < deadline, "owner setup timed out");
        sleep(Duration::from_millis(30));
    }
    execute(&format!("REVOKE ALL ON seaql_migrations FROM {role}"));
    reject("migration history inaccessible");
    execute(&format!("GRANT SELECT ON seaql_migrations TO {role}"));
    execute("ALTER TABLE seaql_migrations RENAME TO hidden_history");
    reject("migrations pending");
    execute("ALTER TABLE hidden_history RENAME TO seaql_migrations;
             CREATE TABLE startup_probe.last AS SELECT * FROM seaql_migrations ORDER BY version DESC LIMIT 1;
             DELETE FROM seaql_migrations WHERE version IN (SELECT version FROM startup_probe.last)");
    reject("migrations pending");
    execute(
        "INSERT INTO seaql_migrations SELECT * FROM startup_probe.last;
             CREATE TABLE startup_probe.seed AS SELECT * FROM queue_control WHERE id = 1;
             DELETE FROM queue_control WHERE id = 1",
    );
    reject("queue_control seed missing");
    execute("INSERT INTO queue_control SELECT * FROM startup_probe.seed");
    let family: String = rt
        .block_on(owner.query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT metadata_schema FROM mst2_metadata_namespace WHERE graph_domain='qualified-v1'",
        )))
        .unwrap()
        .unwrap()
        .try_get("", "metadata_schema")
        .unwrap();
    assert!(family.starts_with("mst2q_") && family[6..].bytes().all(|c| c.is_ascii_hexdigit()));
    execute(&format!("ALTER SCHEMA {family} RENAME TO hidden_family"));
    reject("qualified family registry and physical identity disagree");
    execute(&format!("ALTER SCHEMA hidden_family RENAME TO {family}"));

    let addr = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    let mut ready = start(addr.port());
    let client = reqwest::blocking::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    ready.wait_for(|| {
        client
            .get(format!("http://{addr}/api/openapi.json"))
            .send()
            .ok()
            .filter(|res| res.status().is_success())
    });
    assert!(ready.signal(libc::SIGTERM).success());
    assert!(!attempted());

    rt.block_on(owner.close()).unwrap();
}

#[test]
fn k8s_readiness_service_migrate_sigterm_143() {
    let root = tempfile::tempdir().unwrap();
    common::write_full_config(&root.path().join("config.toml"));
    let mut url = Url::parse(&std::env::var("MEGA_DATABASE__DB_URL").unwrap()).unwrap();
    let fixture = DatabaseGuard::create(url.as_str());
    url.set_path(&fixture.name);
    let rt = &fixture.runtime;
    let db = rt.block_on(Database::connect(url.as_str())).unwrap();
    let redis = TcpListener::bind("127.0.0.1:0").unwrap();
    redis.set_nonblocking(true).unwrap();
    let migrate = || {
        let mut cmd = Process::command(root.path(), url.as_str(), &["service", "migrate"]);
        cmd.env("MEGA_DATABASE__AUTO_MIGRATE", "false")
            .env(
                "MEGA_REDIS__URL",
                format!("redis://{}", redis.local_addr().unwrap()),
            )
            .env(
                "MEGA_VAULT__CORE_KEY_PATH",
                root.path().join("unexpected.key"),
            );
        cmd
    };

    let holder = rt.block_on(db.begin()).unwrap();
    rt.block_on(holder.execute_unprepared("SELECT pg_advisory_xact_lock(1297043025, 1229867350)"))
        .unwrap();
    let mut child = Process(migrate().spawn().unwrap());
    child.wait_for(|| {
        rt.block_on(db.query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT 1 FROM pg_locks WHERE locktype='advisory' AND NOT granted
             AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
             AND classid=1297043025 AND objid=1229867350 AND objsubid=2",
        )))
        .unwrap()
    });
    assert_eq!(child.signal(libc::SIGTERM).code(), Some(143));
    rt.block_on(holder.rollback()).unwrap();
    let verified = |sql: &str| {
        rt.block_on(db.query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            sql.to_owned(),
        )))
        .unwrap()
        .unwrap()
        .try_get::<bool>("", "ok")
        .unwrap()
    };
    assert!(verified(
        "SELECT to_regclass('public.seaql_migrations') IS NULL AS ok"
    ));

    for _ in 0..2 {
        let mut child = Process(migrate().spawn().unwrap());
        let start = Instant::now();
        loop {
            if let Some(status) = child.0.try_wait().unwrap() {
                assert_eq!(status.code(), Some(0));
                break;
            }
            assert!(
                start.elapsed() < Duration::from_secs(120),
                "migration timed out"
            );
            sleep(Duration::from_millis(50));
        }
        assert!(verified(
            "SELECT EXISTS (SELECT 1 FROM seaql_migrations)
            AND EXISTS (SELECT 1 FROM queue_control WHERE id=1)
            AND EXISTS (SELECT 1 FROM mst2_metadata_namespace WHERE graph_domain='qualified-v1')
            AND NOT EXISTS (SELECT 1 FROM vault)
            AND NOT EXISTS (SELECT 1 FROM vault_create_once) AS ok"
        ));
        assert!(!root.path().join("unexpected.key").exists());
        assert!(!root.path().join("base/vault/core_key.json").exists());
        assert_eq!(redis.accept().unwrap_err().kind(), ErrorKind::WouldBlock);
    }
    rt.block_on(db.close()).unwrap();
}

#[test]
fn k8s_readiness_shutdown_budget_slow_drain() {
    use std::io::{BufRead, BufReader, Read, Write};

    let root = tempfile::tempdir().unwrap();
    common::write_full_config_with_append(
        &root.path().join("config.toml"),
        "[storage_events]\nenabled = true\ninstallation_id = \"k8s-drain\"\nshutdown_grace_seconds = 10\n",
    );
    let mut url = Url::parse(&std::env::var("MEGA_DATABASE__DB_URL").unwrap()).unwrap();
    let database = DatabaseGuard::create(url.as_str());
    url.set_path(&database.name);
    database
        .runtime
        .block_on(snowflake::prepare(&database.name, url.as_str()));
    let mut init = Process::start(root.path(), url.as_str(), &["service", "init", "--yes"]);
    let deadline = Instant::now() + Duration::from_secs(60);
    loop {
        if let Some(status) = init.0.try_wait().unwrap() {
            assert!(status.success());
            break;
        }
        assert!(Instant::now() < deadline, "owner setup timed out");
        sleep(Duration::from_millis(30));
    }

    // Hold the first cleanup DELETE through connection draining and worker join.
    let rt = &database.runtime;
    let db = rt.block_on(Database::connect(url.as_str())).unwrap();
    let lock = rt.block_on(db.begin()).unwrap();
    rt.block_on(lock.execute_unprepared("LOCK TABLE buck_session IN SHARE MODE"))
        .unwrap();
    let addr = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    let path = root.path().join("service.log");
    let log = std::fs::File::create(&path).unwrap();
    let mut child = Process(
        Process::command(
            root.path(),
            url.as_str(),
            &[
                "service",
                "multi",
                "http",
                "--host",
                "127.0.0.1",
                "-p",
                &addr.port().to_string(),
                "--shutdown-readiness-delay-secs",
                "3",
            ],
        )
        .env("MEGA_DATABASE__AUTO_MIGRATE", "false")
        .env("MEGA_LOG__PRINT_STD", "true")
        .env("MEGA_LOG__WITH_ANSI", "false")
        .stdout(log.try_clone().unwrap())
        .stderr(log)
        .spawn()
        .unwrap(),
    );

    let client = reqwest::blocking::Client::builder()
        .no_proxy()
        .pool_max_idle_per_host(0)
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    let probe = || client.get(format!("http://{addr}/readyz")).send().ok();
    child.wait_for(|| probe().filter(|r| r.status().is_success()));
    child.wait_for(|| {
        rt.block_on(db.query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT 1 FROM pg_locks WHERE database = (SELECT oid FROM pg_database WHERE datname = current_database())
             AND relation = 'buck_session'::regclass AND mode = 'RowExclusiveLock' AND NOT granted",
        ))).unwrap()
    });

    // 100 Continue proves that the real handler started consuming the still incomplete body.
    let mut socket = TcpStream::connect(addr).unwrap();
    socket
        .set_read_timeout(Some(Duration::from_secs(5)))
        .unwrap();
    socket.write_all(b"POST /api/v1/create-entry HTTP/1.1\r\nHost: localhost\r\nExpect: 100-continue\r\nContent-Type: application/json\r\nContent-Length: 2\r\nConnection: close\r\n\r\n").unwrap();
    let mut reader = BufReader::new(socket);
    let mut line = String::new();
    reader.read_line(&mut line).unwrap();
    assert!(line.starts_with("HTTP/1.1 100 "), "body was not admitted");
    reader.get_mut().write_all(b"{").unwrap();

    let start = Instant::now();
    let pid = libc::pid_t::try_from(child.0.id()).unwrap();
    // SAFETY: only signal our own, unreaped child.
    assert_eq!(unsafe { libc::kill(pid, libc::SIGTERM) }, 0);
    let response = child.wait_for(|| probe().filter(|r| r.status().as_u16() == 503));
    assert_eq!(response.text().unwrap(), r#"{"status":"draining"}"#);
    sleep(Duration::from_secs(1));
    assert_eq!(probe().unwrap().status().as_u16(), 503);
    sleep(Duration::from_secs(6));
    assert!(TcpStream::connect(addr).is_err());

    // Finishing the JSON must still yield the normal missing-fields response.
    reader.get_mut().write_all(b"}").unwrap();
    let mut rest = String::new();
    reader.read_to_string(&mut rest).unwrap();
    assert!(rest.contains("HTTP/1.1 422 "), "in-flight response lost");
    let captured = || std::fs::read_to_string(&path).unwrap();
    child.wait_for(|| {
        captured()
            .contains("HTTP server stopped gracefully")
            .then_some(())
    });
    sleep(Duration::from_secs(5));
    assert!(start.elapsed() > Duration::from_secs(10));
    assert_eq!(child.0.try_wait().unwrap(), None);
    assert!(!captured().contains("storage_events_shutdown_complete"));
    rt.block_on(lock.rollback()).unwrap();
    rt.block_on(db.close()).unwrap();
    let deadline = Instant::now() + Duration::from_secs(15);
    loop {
        if let Some(status) = child.0.try_wait().unwrap() {
            assert!(status.success());
            break;
        }
        assert!(Instant::now() < deadline, "cleanup timed out");
        sleep(Duration::from_millis(50));
    }
    let log = captured();
    let drained = log.find("HTTP server stopped gracefully").unwrap();
    let joined = log.find("Cleanup task stopped successfully").unwrap();
    let receipt = log.find("storage_events_shutdown_complete").unwrap();
    assert!(drained < joined && joined < receipt);
    assert_eq!(log.matches("storage_events_shutdown_complete").count(), 1);
    assert!(!log.contains("child did not stop within the grace"));
    assert!(start.elapsed() < Duration::from_secs(88));
}

// Obtain Cargo's actual test executable. The pause inside the generation
// critical section is deliberately unavailable in production builds.
fn issuer_harness(root: &Path) -> std::path::PathBuf {
    let output = root.join("artifacts");
    let mut build = Process(
        Command::new(env!("CARGO"))
            // The outer test package's metadata invalidates ring's build script.
            .env_remove("CARGO_MANIFEST_DIR")
            .env_remove("CARGO_PKG_NAME")
            .env_remove("CARGO_PKG_VERSION_MAJOR")
            .env_remove("CARGO_PKG_VERSION_MINOR")
            .env_remove("CARGO_PKG_VERSION_PATCH")
            .env_remove("CARGO_PKG_VERSION_PRE")
            .current_dir(env!("CARGO_MANIFEST_DIR"))
            .args([
                "test",
                "-p",
                "mega2",
                "--lib",
                "--no-run",
                "--locked",
                "--offline",
                "--message-format=json",
            ])
            .args(if cfg!(debug_assertions) {
                vec![]
            } else {
                vec!["--release"]
            })
            .stdout(std::fs::File::create(&output).unwrap())
            .spawn()
            .unwrap(),
    );
    let start = Instant::now();
    loop {
        if let Some(status) = build.0.try_wait().unwrap() {
            assert!(
                status.success(),
                "could not build the private issuer harness"
            );
            break;
        }
        assert!(start.elapsed() < Duration::from_secs(1200));
        sleep(Duration::from_millis(100));
    }
    let artifacts = std::fs::read_to_string(output).unwrap();
    let paths: Vec<_> = artifacts
        .lines()
        .filter_map(|line| serde_json::from_str::<serde_json::Value>(line).ok())
        .filter(|v| {
            v["reason"] == "compiler-artifact"
                && v["target"]["name"] == "mega2_core"
                && v["profile"]["test"] == true
        })
        .map(|v| std::path::PathBuf::from(v["executable"].as_str().unwrap()))
        .collect();
    assert_eq!(paths.len(), 1);
    paths.into_iter().next().unwrap()
}

fn wait_for_stop(child: Process) -> Process {
    let pid = libc::pid_t::try_from(child.0.id()).unwrap();
    let start = Instant::now();
    loop {
        let mut state = 0;
        // SAFETY: only inspect our child, with a valid status output pointer.
        let result = unsafe { libc::waitpid(pid, &mut state, libc::WUNTRACED | libc::WNOHANG) };
        if result == pid {
            if !libc::WIFSTOPPED(state) {
                // waitpid already reaped the child. Its PID could be reused.
                std::mem::forget(child);
                panic!("issuer exited before SIGSTOP");
            }
            assert_eq!(libc::WSTOPSIG(state), libc::SIGSTOP);
            break;
        }
        assert_eq!(result, 0);
        assert!(start.elapsed() < Duration::from_secs(20));
        sleep(Duration::from_millis(10));
    }
    child
}

#[test]
fn k8s_readiness_snowflake_pause_leaks_zero() {
    let root = tempfile::tempdir().unwrap();
    let exe = issuer_harness(root.path());
    let server = snowflake::IssuerRedis::start();
    let (address, mut conn) = server.seed();
    const TEST: &str =
        "jupiter::utils::id_generator::tests::k8s_readiness_pause_across_next_id_discards_id";
    let child = Process(
        Command::new(exe)
            .current_dir(root.path())
            .env_clear()
            .env("MEGA2_TEST_PAUSE_ISSUER", address.to_string())
            .args([TEST, "--exact"])
            .spawn()
            .unwrap(),
    );
    let mut child = wait_for_stop(child);
    let mut ttl = || {
        redis::cmd("PTTL")
            .arg("mega2:snowflake:worker:0")
            .query::<i64>(&mut conn)
            .unwrap()
    };
    assert!(ttl() > 25_000);
    sleep(Duration::from_secs(26));
    assert!((1..5000).contains(&ttl()));
    assert_eq!(child.signal(libc::SIGCONT).code(), Some(1));
    assert_eq!(
        std::fs::read_to_string(root.path().join("outcome")).unwrap(),
        "generated=1 returned=0 poisoned cancelled"
    );
    assert!(ttl() > 0);
}

struct AdmissionCase {
    database: DatabaseGuard,
    root: tempfile::TempDir,
    server: Arc<snowflake::IssuerRedis>,
    conn: redis::Connection,
    redis: String,
    url: Url,
    digest: String,
    generation: String,
}

impl AdmissionCase {
    fn new() -> Self {
        Self::with_migrations(true)
    }

    fn with_migrations(migrate: bool) -> Self {
        Self::on_empty_server(migrate, Arc::new(snowflake::IssuerRedis::ephemeral()))
    }

    fn on_empty_server(migrate: bool, server: Arc<snowflake::IssuerRedis>) -> Self {
        let root = tempfile::tempdir().unwrap();
        common::write_full_config(&root.path().join("config.toml"));
        let mut url = Url::parse(&std::env::var("MEGA_DATABASE__DB_URL").unwrap()).unwrap();
        let database = DatabaseGuard::create(url.as_str());
        url.set_path(&database.name);
        let digest = if migrate {
            database.runtime.block_on(async {
                let db = Database::connect(url.as_str()).await.unwrap();
                let digest = snowflake::identify(&db, &database.name, url.as_str(), true).await;
                db.close().await.unwrap();
                digest
            })
        } else {
            String::new()
        };
        let (addr, conn) = server.empty();
        Self {
            database,
            root,
            server,
            conn,
            redis: format!("redis://{addr}"),
            url,
            digest,
            generation: uuid::Uuid::new_v4().to_string(),
        }
    }

    fn digest_for(&self, url: &Url) -> String {
        self.database.runtime.block_on(async {
            let db = Database::connect(self.url.as_str()).await.unwrap();
            let digest = snowflake::identify(&db, &self.database.name, url.as_str(), false).await;
            db.close().await.unwrap();
            digest
        })
    }

    fn windows(&mut self) -> std::collections::BTreeMap<String, String> {
        redis::cmd("HGETALL")
            .arg("mega2:snowflake:hwm:v2")
            .query(&mut self.conn)
            .unwrap()
    }

    fn commits(&self) -> i64 {
        self.database.runtime.block_on(async {
            let db = Database::connect(self.url.as_str()).await.unwrap();
            let row = db
                .query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT count(*) FROM mega_commit",
                ))
                .await
                .unwrap()
                .unwrap();
            db.close().await.unwrap();
            row.try_get_by_index(0).unwrap()
        })
    }

    fn run(&mut self, url: &Url, domain: Option<&str>, reason: Option<&str>) -> String {
        let args = ["service", "init", "--yes", "--commit-time", "1710000000"];
        let mut command = Process::command(self.root.path(), url.as_str(), &args);
        if let Some(value) = domain {
            command.env("MEGA_SNOWFLAKE_DOMAIN", value);
        }
        let windows = self.windows();
        let commits = self.commits();
        let result = command
            .env("MEGA_REDIS__URL", &self.redis)
            .env("MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER", "true")
            .env("MEGA_LOG__PRINT_STD", "true")
            .env("MEGA_LOG__WITH_ANSI", "false")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .output()
            .unwrap();
        let mut log = result.stdout;
        log.extend_from_slice(&result.stderr);
        let output = String::from_utf8_lossy(&log);
        assert!(!output.contains(self.redis.as_str()) && !output.contains(url.as_str()));
        assert!(!output.contains("redis://127.0.0.1:"));
        if let Some(password) = url.password().filter(|s| s.len() >= 6) {
            assert!(!output.contains(password));
        }
        let lines: Vec<_> = output
            .lines()
            .filter(|line| line.contains("snowflake_db_id="))
            .collect();
        assert_eq!(
            lines.len(),
            1,
            "expected exactly one structured database admission event (prior commits={commits}, expected={reason:?}, exit={:?}, redis={}, timeout={}, lease={})",
            result.status.code(),
            output.contains("Redis"),
            output.contains("timed out") || output.contains("timeout"),
            output.contains("Snowflake worker lease acquired")
        );
        let line = lines[0];
        let digest = line
            .split_once("snowflake_db_id=")
            .unwrap()
            .1
            .split_whitespace()
            .next()
            .unwrap();
        assert!(
            digest.len() == 64
                && digest
                    .bytes()
                    .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
        );
        for private in [
            self.database.name.as_str(),
            url.host_str().unwrap(),
            "postgres://",
            "postgresql://",
            "redis://",
            domain.unwrap_or(""),
        ] {
            if !private.is_empty() {
                assert!(!line.contains(private));
            }
        }
        // The fixture username can equal the fixed Redis key prefix. Check
        // the full event payload to reject any extra field or credential.
        let payload = line.split_once("Snowflake admission ").unwrap().1;
        if let Some(reason) = reason {
            assert!(result.status.code().is_some_and(|code| code != 0));
            assert!(
                payload
                    == format!(
                        "denied snowflake_db_id={digest} reason={reason} expected_key=mega2:snowflake:allocator_version:{digest}"
                    )
            );
            assert!(output.contains("service migrate --confirm-snowflake-cutover"));
            assert!(!output.contains("Snowflake worker lease acquired"));
            assert!(self.windows() == windows);
            assert_eq!(self.commits(), commits);
        } else {
            assert!(result.status.success());
            assert!(payload == format!("granted snowflake_db_id={digest}"));
            assert!(self.commits() > 0);
        }
        digest.to_owned()
    }
}

const AUTO_ARGS: &[&str] = &["service", "http", "--host", "127.0.0.1", "-p", "0"];

#[test]
fn k8s_readiness_snowflake_strict_env() {
    let root = tempfile::tempdir().unwrap();
    let config = root.path().join("config.toml");
    common::write_full_config(&config);
    let validate = |typo: Option<&str>| {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_mega2"));
        cmd.env_clear()
            .current_dir(root.path())
            .env("PATH", std::env::var_os("PATH").unwrap_or_default())
            .env("MEGA_BASE_DIR", root.path().join("base"))
            .env("MEGA_CACHE_DIR", root.path().join("cache"))
            .env("MEGA_SNOWFLAKE_DOMAIN", "fixture")
            .env("MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER", "true")
            .arg("--config")
            .arg(&config)
            .args(["config", "validate", "--deny-warnings", "--show-sources"]);
        if let Some(key) = typo {
            cmd.env(key, "true");
        }
        cmd.output().unwrap()
    };
    let valid = validate(None);
    assert!(valid.status.success());
    assert!(String::from_utf8_lossy(&valid.stdout).contains("config valid"));
    for typo in ["MEGA_SNOWFLAKE_DOMAN", "MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVR"] {
        let invalid = validate(Some(typo));
        assert_eq!(invalid.status.code(), Some(1));
        let log = [invalid.stdout, invalid.stderr].concat();
        let text = String::from_utf8_lossy(&log);
        assert!(text.contains(typo));
        assert!(text.contains("config source diagnostics produced 1 warning(s)"));
    }
}

impl AdmissionCase {
    fn new_database() -> Self {
        Self::with_migrations(false)
    }

    fn service_result(&self, mut command: Command, ready: Option<u16>) -> String {
        let log = tempfile::NamedTempFile::new_in(self.root.path()).unwrap();
        let mut service = Process(
            command
                .stdout(log.as_file().try_clone().unwrap())
                .stderr(log.as_file().try_clone().unwrap())
                .spawn()
                .unwrap(),
        );
        if let Some(port) = ready {
            // A TCP handshake can complete before the HTTP router is serving.
            // Require a ready service before testing graceful termination.
            let client = reqwest::blocking::Client::builder()
                .no_proxy()
                .pool_max_idle_per_host(0)
                .timeout(Duration::from_secs(2))
                .build()
                .unwrap();
            let endpoint = format!("http://127.0.0.1:{port}/readyz");
            service.wait_for(|| {
                client
                    .get(&endpoint)
                    .send()
                    .ok()
                    .filter(|response| response.status().is_success())
            });
            let status = service.signal(libc::SIGTERM);
            assert!(status.success(), "HTTP service exited with {status}");
        } else {
            let limit = Instant::now() + Duration::from_secs(75);
            loop {
                if let Some(status) = service.0.try_wait().unwrap() {
                    assert_eq!(status.code(), Some(1));
                    break;
                }
                let bytes = std::fs::read(log.path()).unwrap();
                let text = String::from_utf8_lossy(&bytes);
                assert!(
                    !text.contains("Snowflake admission granted"),
                    "unexpected admission"
                );
                assert!(Instant::now() < limit, "startup refusal timed out");
                sleep(Duration::from_millis(40));
            }
        }
        let output = std::fs::read_to_string(log.path()).unwrap();
        assert!(!output.contains(self.redis.as_str()) && !output.contains(self.url.as_str()));
        output
    }

    fn admitted(&self, explicit: bool) -> String {
        let addr = TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap();
        let mut cmd = self.command(
            &[
                "service",
                "http",
                "--host",
                "127.0.0.1",
                "-p",
                &addr.port().to_string(),
            ],
            true,
        );
        if explicit {
            cmd.env("MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER", "false");
        }
        let output = self.service_result(cmd, Some(addr.port()));
        assert!(output.contains("Snowflake admission granted"));
        output
    }

    fn check_binding(&mut self) -> String {
        use redis::Commands;
        let digest = self.digest_for(&self.url);
        let generation = self.windows()["generation"].clone();
        assert_eq!(
            self.conn
                .get::<_, String>(format!("mega2:snowflake:allocator_version:{digest}"))
                .unwrap(),
            "v2"
        );
        assert_eq!(
            self.conn
                .get::<_, String>(format!("mega2:snowflake:generation:{digest}"))
                .unwrap(),
            generation
        );
        assert!(self.slots().is_empty());
        digest
    }

    fn rejected(&mut self, command: Command, reason: &str) {
        let before = self.windows();
        let output = self.service_result(command, None);
        assert!(output.contains(reason), "expected {reason}");
        assert!(!output.contains("Snowflake fresh database registered"));
        if reason == "marker_missing" {
            assert!(output.contains("--confirm-snowflake-cutover"));
        }
        assert_eq!(self.windows(), before);
        let digest = self.digest_for(&self.url);
        for kind in ["allocator_version", "generation"] {
            assert_eq!(
                redis::cmd("EXISTS")
                    .arg(format!("mega2:snowflake:{kind}:{digest}"))
                    .query::<u32>(&mut self.conn)
                    .unwrap(),
                0
            );
        }
    }
}

#[test]
fn k8s_readiness_snowflake_auto_write_fresh_vs_existing() {
    let mut case = AdmissionCase::new_database();
    let log = case.admitted(false);
    assert_eq!(
        log.matches("Snowflake fresh database registered").count(),
        1
    );
    assert!(log.contains(&case.check_binding()));
    let mut migrated = AdmissionCase::new();
    migrated.rejected(migrated.command(AUTO_ARGS, true), "marker_missing");
    let mut locked = AdmissionCase::new_database();
    let mut cmd = locked.command(AUTO_ARGS, true);
    cmd.env("MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER", "true");
    locked.rejected(cmd, "marker_missing");
    let mut cmd = locked.command(AUTO_ARGS, true);
    cmd.env("MEGA_DATABASE__AUTO_MIGRATE", "false");
    locked.rejected(cmd, "marker_missing");
}

#[test]
fn k8s_readiness_snowflake_db_scope_isolation() {
    let mut first = AdmissionCase::new_database();
    first.admitted(false);
    let digest = first.check_binding();
    let before = first.windows();
    let other = AdmissionCase::new();
    let mut command = other.command(AUTO_ARGS, true);
    command.env("MEGA_REDIS__URL", &first.redis);
    let log = other.service_result(command, None);
    assert!(log.contains("marker_missing") && log.contains(&other.digest));
    assert_ne!(other.digest, digest);
    assert_eq!(first.windows(), before);
    assert_eq!(first.check_binding(), digest);
    assert_eq!(
        redis::cmd("EXISTS")
            .arg(format!(
                "mega2:snowflake:allocator_version:{}",
                other.digest
            ))
            .query::<u32>(&mut first.conn)
            .unwrap(),
        0
    );
}

#[test]
fn k8s_readiness_snowflake_concurrent_bootstrap() {
    let mut case = AdmissionCase::new_database();
    // Stall the first worker before registration, after its migration commits.
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let mut first = Process(
        case.command(AUTO_ARGS, true)
            .env(
                "MEGA_REDIS__URL",
                format!("redis://{}", listener.local_addr().unwrap()),
            )
            .spawn()
            .unwrap(),
    );
    let _waiting = first.wait_for(|| listener.accept().ok());
    let pid = libc::pid_t::try_from(first.0.id()).unwrap();
    // SAFETY: the child remains owned and unreaped.
    assert_eq!(unsafe { libc::kill(pid, libc::SIGSTOP) }, 0);
    let mut first = wait_for_stop(first);
    case.rejected(case.command(AUTO_ARGS, true), "marker_missing");
    assert!(first.0.try_wait().unwrap().is_none());
    assert_eq!(first.signal(libc::SIGKILL).signal(), Some(libc::SIGKILL));
    case.rejected(case.command(AUTO_ARGS, true), "marker_missing");
    assert!(case.windows().is_empty());

    let mut live = AdmissionCase::new_database();
    let mut registrations = 0;
    let mut grants = 0;
    let mut contenders = Vec::new();
    let client = reqwest::blocking::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    let ports = [0, 1].map(|_| TcpListener::bind("127.0.0.1:0").unwrap());
    for port in ports {
        let addr = port.local_addr().unwrap();
        drop(port);
        let log = tempfile::NamedTempFile::new_in(live.root.path()).unwrap();
        let process = Process(
            live.command(
                &[
                    "service",
                    "http",
                    "--host",
                    "127.0.0.1",
                    "-p",
                    &addr.port().to_string(),
                ],
                false,
            )
            .stdout(log.as_file().try_clone().unwrap())
            .stderr(log.as_file().try_clone().unwrap())
            .spawn()
            .unwrap(),
        );
        contenders.push((process, log, addr));
    }
    let limit = Instant::now() + Duration::from_secs(120);
    for (mut child, log, addr) in contenders {
        loop {
            if let Some(status) = child.0.try_wait().unwrap() {
                assert_eq!(status.code(), Some(1));
                assert!(
                    std::fs::read_to_string(log.path())
                        .unwrap()
                        .contains("marker_missing")
                );
                break;
            }
            if client
                .get(format!("http://{addr}/readyz"))
                .send()
                .is_ok_and(|res| res.status().is_success())
            {
                assert!(
                    std::fs::read_to_string(log.path())
                        .unwrap()
                        .contains("Snowflake admission granted")
                );
                grants += 1;
                assert!(child.signal(libc::SIGTERM).success());
                break;
            }
            assert!(
                Instant::now() < limit,
                "concurrent service startup timed out"
            );
            sleep(Duration::from_millis(50));
        }
        registrations += std::fs::read_to_string(log.path())
            .unwrap()
            .matches("Snowflake fresh database registered")
            .count();
    }
    assert_eq!(registrations, 1);
    assert!(grants >= 1);
    let digest = live.check_binding();
    let after = live.admitted(false);

    assert!(!after.contains("Snowflake fresh database registered"));
    assert_eq!(live.check_binding(), digest);
}

#[test]
fn k8s_readiness_snowflake_auto_rejects_damaged_domain() {
    use redis::Commands;
    for (fault, reason) in [
        ("old", "legacy_lease"),
        ("orphan", "generation_mismatch"),
        ("damaged", "allocator_unavailable"),
        ("snapshot", "generation_mismatch"),
    ] {
        let mut case = AdmissionCase::new_database();
        let h = "mega2:snowflake:hwm:v2";
        match fault {
            "damaged" | "snapshot" => {
                snowflake::seed_empty_domain(&mut case.conn);
                if fault == "damaged" {
                    case.conn.hdel::<_, _, ()>(h, 63).unwrap();
                } else {
                    case.conn
                        .hset::<_, _, _, ()>(h, "run_id", "0".repeat(40))
                        .unwrap();
                }
            }
            _ => {
                let token = if fault == "old" {
                    "old".to_owned()
                } else {
                    format!("v2:{}", uuid::Uuid::new_v4())
                };
                case.conn
                    .set_ex::<_, _, ()>(FIXED_SLOT, token, 180)
                    .unwrap();
            }
        }
        case.rejected(case.command(AUTO_ARGS, true), reason);
        case.rejected(case.command(AUTO_ARGS, true), "marker_missing");
    }
}

#[test]
fn k8s_readiness_snowflake_auto_healthy_domain() {
    use redis::Commands;
    let mut case = AdmissionCase::new_database();
    snowflake::seed_empty_domain(&mut case.conn);
    case.conn
        .hset::<_, _, _, ()>("mega2:snowflake:hwm:v2", 63, 333)
        .unwrap();
    let before = case.windows();
    let output = case.admitted(true);
    assert!(output.contains(&case.check_binding()));
    let after = case.windows();
    for (key, value) in before {
        if key != "48" {
            assert_eq!(after[&key], value);
        }
    }
}

#[test]
fn k8s_readiness_snowflake_legacy_cutover_blocks_overlap() {
    use redis::Commands;
    let mut case = AdmissionCase::new();
    let url = case.url.clone();
    let id = case.run(&url, None, Some("marker_missing"));
    assert_eq!(id, case.digest);
    assert!(case.windows().is_empty());
    snowflake::grant(&mut case.conn, &case.generation, &id);
    let marker = format!("mega2:snowflake:allocator_version:{id}");
    case.conn.set::<_, _, ()>(&marker, "v1").unwrap();
    assert_eq!(case.run(&url, None, Some("marker_missing")), id);
    case.conn.set::<_, _, ()>(&marker, "v2").unwrap();
    let slot = "mega2:snowflake:worker:63";
    case.conn.set::<_, _, ()>(slot, "legacy").unwrap();
    assert_eq!(case.run(&url, None, Some("legacy_lease")), id);
    assert_eq!(case.conn.get::<_, String>(slot).unwrap(), "legacy");
    case.conn.del::<_, ()>(slot).unwrap();
    case.conn
        .set::<_, _, ()>(
            format!("mega2:snowflake:generation:{id}"),
            uuid::Uuid::new_v4().to_string(),
        )
        .unwrap();
    assert_eq!(case.run(&url, None, Some("generation_mismatch")), id);
    assert_eq!(case.commits(), 0);
}

#[test]
fn k8s_readiness_snowflake_cloned_catalog_isolation() {
    let mut case = AdmissionCase::new();
    let url = case.url.clone();
    // Share even the OID and migration rows. Only the isolation domain differs.
    assert_eq!(
        case.run(&url, Some(""), Some("marker_missing")),
        case.digest
    );
    let clone = case.run(&url, Some("staging-copy"), Some("marker_missing"));
    let original = case.run(&url, Some("production-original"), Some("marker_missing"));
    assert_ne!(clone, original);
    snowflake::grant(&mut case.conn, &case.generation, &clone);
    assert_eq!(case.run(&url, Some("staging-copy"), None), clone);
    assert_eq!(
        case.run(&url, Some("production-original"), Some("marker_missing")),
        original
    );
}

#[test]
fn k8s_readiness_snowflake_endpoint_mismatch_refusal() {
    let mut case = AdmissionCase::new();
    let url = case.url.clone();
    let mut alias = url.clone();
    alias
        .set_host(Some(if url.host_str() == Some("localhost") {
            "127.0.0.1"
        } else {
            "localhost"
        }))
        .unwrap();
    let other = case.digest_for(&alias);
    assert_ne!(case.digest, other);
    let mut options = url.clone();
    options.set_username("other-account").unwrap();
    options.set_password(None).unwrap();
    options.set_query(Some("application_name=another-client"));
    assert_eq!(case.digest_for(&options), case.digest);
    snowflake::grant(&mut case.conn, &case.generation, &case.digest);
    assert_eq!(case.run(&url, None, None), case.digest);
    let before = case.commits();
    let closed = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    let result = Process::command(
        case.root.path(),
        url.as_str(),
        &["service", "init", "--yes", "--commit-time", "1710000000"],
    )
    .env("MEGA_REDIS__URL", format!("redis://{closed}"))
    .stdout(Stdio::piped())
    .stderr(Stdio::piped())
    .output()
    .unwrap();
    assert!(result.status.code().is_some_and(|code| code != 0));
    let mut log = result.stdout;
    log.extend_from_slice(&result.stderr);
    assert!(String::from_utf8_lossy(&log).contains("failed to connect to Redis"));
    assert_eq!(case.commits(), before);
    assert_eq!(case.run(&url, None, None), case.digest);
    assert_eq!(case.commits(), before);
    assert_eq!(case.run(&alias, None, Some("marker_missing")), other);
}

impl AdmissionCase {
    fn store_redis_secret(&self) {
        use std::io::Write;
        let mut child = Process::command(
            self.root.path(),
            self.url.as_str(),
            &[
                "config",
                "secret",
                "set",
                "redis.url",
                "--vault-path",
                "config/it/redis/url",
                "--field",
                "value",
                "--value-stdin",
            ],
        )
        .stdin(Stdio::piped())
        .spawn()
        .unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(self.redis.as_bytes())
            .unwrap();
        assert!(child.wait().unwrap().success());
    }
}

#[test]
fn k8s_readiness_init_uses_read_only_vault_redis() {
    let mut case = AdmissionCase::new();
    let url = case.url.clone();
    case.store_redis_secret();
    let key = case.root.path().join("base/vault/core_key.json");
    let before = std::fs::read(&key).unwrap();
    let versions =
        |case: &AdmissionCase| {
            case.database.runtime.block_on(async {
                let db = Database::connect(url.as_str()).await.unwrap();
                let row = db.query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT string_agg(id::text || ':' || xmin::text, ',' ORDER BY id) FROM vault",
        )).await.unwrap().unwrap();
                db.close().await.unwrap();
                row.try_get_by_index::<String>(0).unwrap()
            })
        };
    let snapshot = versions(&case);
    case.redis = "vault://secret/config/it/redis/url#value".into();
    assert_eq!(case.run(&url, None, Some("marker_missing")), case.digest);
    assert_eq!(case.commits(), 0);
    snowflake::grant(&mut case.conn, &case.generation, &case.digest);
    assert_eq!(case.run(&url, None, None), case.digest);
    assert!(std::fs::read(&key).unwrap() == before);
    assert!(versions(&case) == snapshot);
}

const REDIS_REF: &str = "vault://secret/config/it/redis/url#value";

impl AdmissionCase {
    fn configure_vault_redis(&self) {
        let file = self.root.path().join("config.toml");
        let mut config: toml::Value =
            toml::from_str(&std::fs::read_to_string(&file).unwrap()).unwrap();
        config["redis"]["url"] = toml::Value::String(REDIS_REF.to_owned());
        std::fs::write(file, toml::to_string(&config).unwrap()).unwrap();
    }

    fn without_override(&self, args: &[&str]) -> Command {
        let mut command = self.command(args, true);
        command.env_remove("MEGA_REDIS__URL");
        command
    }

    fn vault_snapshot(&self) -> (Option<Vec<u8>>, Vec<String>) {
        let key = self.root.path().join("base/vault/core_key.json");
        let bytes = match std::fs::read(key) {
            Ok(data) => Some(data),
            Err(error) if error.kind() == ErrorKind::NotFound => None,
            Err(_) => panic!("cannot inspect Vault key"),
        };
        let db = self.db();
        let versions = self.database.runtime.block_on(async {
            let versions = sea_orm::sqlx::query_scalar::<_, String>(
                "SELECT 'v:' || id::text || ':' || xmin::text FROM vault
                 UNION ALL SELECT 'c:' || xmin::text FROM vault_create_once ORDER BY 1",
            )
            .fetch_all(db.get_postgres_connection_pool())
            .await
            .unwrap();
            db.close().await.unwrap();
            versions
        });
        (bytes, versions)
    }

    fn vault_refusal(&mut self) {
        let output = self.service_result(self.without_override(CONFIRM_ARGS), None);
        for expected in [
            "snowflake_redis_override_required",
            "MEGA_REDIS__URL",
            "same Redis",
            "remove",
        ] {
            assert!(output.contains(expected), "missing override guidance");
        }
        assert_redacted_cutover(&output);
        assert!(!output.contains("snowflake_generation="));
        assert_eq!(
            redis::cmd("DBSIZE").query::<usize>(&mut self.conn).unwrap(),
            0
        );
    }
}

fn assert_redacted_cutover(log: &str) {
    for private in [
        "vault://",
        "config/it/redis",
        "redis://",
        "postgres://",
        "127.0.0.1:",
        "private-sentinel",
    ] {
        assert!(!log.contains(private), "private cutover detail in output");
    }
}

#[test]
fn k8s_readiness_snowflake_cutover_vault_override() {
    let mut case = AdmissionCase::new_database();
    case.store_redis_secret();
    case.configure_vault_redis();
    let before = case.vault_snapshot();
    assert!(before.0.is_some() && !before.1.is_empty());
    case.vault_refusal();
    assert!(case.vault_snapshot() == before);
    let generation = case.confirm();
    assert!(case.vault_snapshot() == before);
    let address = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    let args = [
        "service",
        "http",
        "--host",
        "127.0.0.1",
        "-p",
        &address.port().to_string(),
    ];
    let log = case.service_result(case.without_override(&args), Some(address.port()));
    assert!(log.contains("Snowflake admission granted"));
    case.check_binding();
    assert_eq!(case.windows()["generation"], generation);
    assert_ne!(case.windows()["48"], "0");
}

#[test]
fn k8s_readiness_snowflake_cutover_no_vault() {
    let mut case = AdmissionCase::new_database();
    case.configure_vault_redis();
    let status = case
        .without_override(&["service", "migrate"])
        .status()
        .unwrap();
    assert!(status.success());
    let empty = (None, Vec::new());
    assert!(case.vault_snapshot() == empty);
    case.vault_refusal();
    assert!(case.vault_snapshot() == empty);
    case.confirm();
    assert!(case.vault_snapshot() == empty);
}

#[test]
fn k8s_readiness_snowflake_cutover_error_redaction() {
    let mut case = AdmissionCase::new();
    case.configure_vault_redis();
    case.vault_refusal();
    let mut command = case.command(CONFIRM_ARGS, true);
    command.env("MEGA_REDIS__URL", "redis://:private-sentinel@127.0.0.1:0");
    let log = case.service_result(command, None);
    assert!(log.contains("Snowflake worker lease unavailable"));
    assert_eq!(cutover_failure(&log), "Snowflake worker lease unavailable");
    assert_redacted_cutover(&log);
    let mut command = case.command(CONFIRM_ARGS, true);
    command.env(
        "MEGA_DATABASE__DB_URL",
        "postgres://private-sentinel@127.0.0.1:1/unreachable",
    );
    command
        .env("MEGA_DATABASE__CONNECT_TIMEOUT", "3")
        .env("MEGA_DATABASE__ACQUIRE_TIMEOUT", "3");
    let log = case.service_result(command, None);
    assert!(log.contains("snowflake_migration_failed"));
    assert_eq!(cutover_failure(&log), "snowflake_migration_failed");
    assert_eq!(cutover_failure("private-sentinel"), "unknown");
    assert_redacted_cutover(&log);
    assert!(case.windows().is_empty() && case.slots().is_empty());
}

#[test]
fn k8s_readiness_snowflake_precutover_secret_init() {
    let mut case = AdmissionCase::new_database();
    case.store_redis_secret();
    case.configure_vault_redis();
    assert_eq!(case.commits(), 0);
    let snapshot = case.vault_snapshot();
    case.rejected(case.without_override(INIT_ARGS), "marker_missing");
    assert!(case.vault_snapshot() == snapshot);
    assert_eq!(case.commits(), 0);
    assert!(case.windows().is_empty() && case.slots().is_empty());
}

const CONFIRM_ARGS: &[&str] = &["service", "migrate", "--confirm-snowflake-cutover"];

// Return only known diagnostics. The child may print connection details elsewhere.
fn cutover_failure(stderr: &str) -> &'static str {
    [
        "snowflake_migration_failed",
        "Snowflake database identity unavailable",
        "Snowflake worker lease unavailable",
        "snowflake_recovery_app_clock",
        "snowflake_recovery_redis_clock",
        "snowflake_recovery_busy",
        "snowflake_recovery_bound",
        "snowflake_join_rejected",
        "snowflake_history_bound_required",
        "snowflake_database_close_failed",
    ]
    .into_iter()
    .find(|reason| stderr.contains(reason))
    .unwrap_or("unknown")
}

impl AdmissionCase {
    fn confirm(&mut self) -> String {
        self.receipt(CONFIRM_ARGS)
    }

    fn receipt(&mut self, args: &[&str]) -> String {
        let output = self
            .command(args, true)
            .env("MEGA_LOG__PRINT_STD", "false")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .output()
            .unwrap();
        let receipt = String::from_utf8(output.stdout).unwrap();
        let error = String::from_utf8_lossy(&output.stderr);
        for log in [&receipt[..], &error[..]] {
            assert!(!log.contains(self.redis.as_str()) && !log.contains(self.url.as_str()));
        }
        assert!(
            output.status.success(),
            "cutover failed ({}): {}",
            output.status,
            cutover_failure(&error)
        );
        let digest = self.check_binding();
        let generation = self.windows()["generation"].clone();
        uuid::Uuid::parse_str(&generation).unwrap();
        assert!(
            receipt.lines().any(|line| line
                == format!("snowflake_db_id={digest} snowflake_generation={generation}"))
        );
        generation
    }

    fn assert_commit_time(&self) {
        let db = self.db();
        self.database.runtime.block_on(async {
            let times: Vec<(String, String)> =
                sea_orm::sqlx::query_as("SELECT author, committer FROM mega_commit")
                    .fetch_all(db.get_postgres_connection_pool())
                    .await
                    .unwrap();
            assert!(!times.is_empty());
            for (author, committer) in times {
                for field in [author, committer] {
                    assert_eq!(
                        field.split_ascii_whitespace().rev().nth(1),
                        Some("1710000000")
                    );
                }
            }
            db.close().await.unwrap();
        });
    }
}

#[test]
fn k8s_readiness_snowflake_explicit_cutover() {
    let mut case = AdmissionCase::new_database();
    case.confirm();
    assert_eq!(case.commits(), 0);
    let initial = case.windows();
    assert!((0..64).all(|slot| initial[&slot.to_string()] == "0"));
    case.run_and_check_release(INIT_ARGS, true);
    case.assert_commit_time();

    let mut existing = AdmissionCase::new_database();
    let status = existing
        .command(&["service", "migrate"], false)
        .env("MEGA_REDIS__URL", "redis://127.0.0.1:0")
        .status()
        .unwrap();
    assert!(status.success());
    existing.rejected(existing.command(INIT_ARGS, true), "marker_missing");
    assert!(existing.windows().is_empty() && existing.slots().is_empty());
    assert_eq!(existing.commits(), 0);
    existing.confirm();
    existing.run_and_check_release(INIT_ARGS, true);
    existing.assert_commit_time();
}

#[test]
fn k8s_readiness_snowflake_cutover_rejects_legacy() {
    let mut case = AdmissionCase::new_database();
    case.confirm();
    case.run_and_check_release(INIT_ARGS, true);
    assert!(case.commits() > 0);
    let replacement = snowflake::IssuerRedis::ephemeral();
    let (addr, conn) = replacement.empty();
    case.conn = conn;
    case.redis = format!("redis://{addr}");
    case.rejected(
        case.command(CONFIRM_ARGS, false),
        "snowflake_history_bound_required",
    );
    assert!(case.windows().is_empty() && case.slots().is_empty());
}

#[test]
fn k8s_readiness_snowflake_cutover_healthy_reentry() {
    let mut case = AdmissionCase::new_database();
    let generation = case.confirm();
    case.run_and_check_release(INIT_ARGS, true);
    assert!(case.commits() > 0);
    let before = case.windows();
    assert_eq!(case.confirm(), generation);
    assert_eq!(case.windows(), before);
}

#[test]
fn k8s_readiness_snowflake_cutover_damaged_domain() {
    use redis::Commands;
    let mut case = AdmissionCase::new_database();
    case.confirm();
    let _: () = case.conn.hdel("mega2:snowflake:hwm:v2", "63").unwrap();
    let before = case.windows();
    let log = case.service_result(case.command(CONFIRM_ARGS, false), None);
    assert!(log.contains("snowflake_history_bound_required"));
    assert_eq!(case.windows(), before);
    case.check_binding();
}

const RECOVER_FLAG: &str = "--recover-snowflake-through";
const ID_EPOCH: u64 = 1_582_136_402_000;
const HWM: &str = "mega2:snowflake:hwm:v2";

fn epoch_ms() -> u64 {
    std::time::SystemTime::UNIX_EPOCH
        .elapsed()
        .unwrap()
        .as_millis()
        .try_into()
        .unwrap()
}

impl AdmissionCase {
    fn recovery_args(value: &str) -> [&str; 5] {
        [
            "service",
            "migrate",
            "--confirm-snowflake-cutover",
            RECOVER_FLAG,
            value,
        ]
    }

    fn recover(&mut self, through: u64) -> String {
        let previous = self.windows().get("generation").cloned();
        let generation = self.receipt(&Self::recovery_args(&through.to_string()));
        assert_ne!(previous.as_ref(), Some(&generation));
        let windows = self.windows();
        for slot in 0..64 {
            assert_eq!(windows[&slot.to_string()], (through - ID_EPOCH).to_string());
        }
        generation
    }

    fn reject_recovery(&mut self, through: u64, reason: &str) {
        let before = self.windows();
        let cmd = self.command(&Self::recovery_args(&through.to_string()), true);
        let log = self.service_result(cmd, None);
        assert!(log.contains(reason) && !log.contains("snowflake_generation="));
        assert_eq!(self.windows(), before);
    }

    fn legacy_row(&self, timestamp: u64) {
        // A fixed worker with no Redis lease. Preserve the old 6+8 layout.
        let id = ((timestamp - ID_EPOCH) << 14) | (48 << 8) | 1;
        let db = self.db();
        self.database.runtime.block_on(async {
            assert_eq!(
                db.execute_unprepared(&format!(
                    "INSERT INTO import_repo_cleanups(id,path,repo_id,state,requester)
                 VALUES({id},'/third-party/offline',9001,'detached','test')"
                ))
                .await
                .unwrap()
                .rows_affected(),
                1
            );
            db.close().await.unwrap();
        });
    }

    fn first_issuance(&mut self, through: u64) {
        // A fresh process has no prior worker or ID generator state.
        let output = Command::new(std::env::current_exe().unwrap())
            .env_clear()
            .current_dir(self.root.path())
            .env("MEGA2_TEST_FIRST_AFTER", through.to_string())
            .env("MEGA_DATABASE__DB_URL", self.url.as_str())
            .env("MEGA_REDIS__URL", &self.redis)
            .env("MEGA_ID_GENERATOR_WORKER_ID", "48")
            .args(["--exact", "k8s_readiness_snowflake_init_cutover_recovery"])
            .output()
            .unwrap();
        assert!(output.status.success());
        assert!(String::from_utf8_lossy(&output.stdout).contains("1 passed"));
        assert!(self.windows()["48"].parse::<u64>().unwrap() > through - ID_EPOCH);
        assert!(self.slots().is_empty());
    }
}

#[test]
fn k8s_readiness_snowflake_recovery_flags() {
    let mut case = AdmissionCase::new();
    case.confirm();
    let before = case.windows();
    let max_after = ID_EPOCH + (1 << 49);
    let check = |args: &[&str]| {
        let output = case
            .command(args, false)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .output()
            .unwrap();
        assert!(!output.status.success());
        assert!(String::from_utf8_lossy(&output.stderr).contains(RECOVER_FLAG));
        assert!(!String::from_utf8_lossy(&output.stdout).contains("snowflake_generation="));
    };
    check(&["service", "migrate", RECOVER_FLAG, "1700000000000"]);
    for bad in [
        "+1700000000000",
        "1.5",
        "1e12",
        "abc",
        "18446744073709551616",
        &(ID_EPOCH - 1).to_string(),
        &max_after.to_string(),
        &u64::MAX.to_string(),
    ] {
        check(&AdmissionCase::recovery_args(bad));
    }
    assert_eq!(case.windows(), before);
    case.check_binding();
}

#[test]
fn k8s_readiness_snowflake_recovery_clock() {
    let mut case = AdmissionCase::new();
    case.confirm();
    case.reject_recovery(epoch_ms() + 60_000, "snowflake_recovery_app_clock");
    case.check_binding();
}

#[test]
fn k8s_readiness_snowflake_recovery_upper() {
    use redis::Commands;
    let mut case = AdmissionCase::new();
    case.confirm();
    let bound = epoch_ms() - 500;
    case.conn
        .hset::<_, _, _, ()>(HWM, "63", bound - ID_EPOCH)
        .unwrap();
    case.reject_recovery(bound - 1, "snowflake_recovery_bound");
    case.check_binding();
    case.recover(bound);
    case.first_issuance(bound);
}

#[test]
fn k8s_readiness_snowflake_recovery_leases() {
    use redis::Commands;
    let mut case = AdmissionCase::new();
    case.confirm();
    case.conn.set::<_, _, ()>(FIXED_SLOT, "legacy").unwrap();
    case.reject_recovery(epoch_ms() - 500, "snowflake_recovery_busy");
    assert_eq!(case.conn.get::<_, String>(FIXED_SLOT).unwrap(), "legacy");
    case.conn.del::<_, ()>(FIXED_SLOT).unwrap();
    case.check_binding();
}

#[test]
fn k8s_readiness_snowflake_init_cutover_recovery() {
    if let Ok(bound) = std::env::var("MEGA2_TEST_FIRST_AFTER") {
        use mega2_core::{
            config::{DbConfig, RedisConfig},
            snowflake_ops,
        };
        let config = DbConfig {
            db_url: std::env::var("MEGA_DATABASE__DB_URL").unwrap(),
            ..Default::default()
        };
        let redis = RedisConfig {
            url: std::env::var("MEGA_REDIS__URL").unwrap(),
        };
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(async {
                let db = Database::connect(&config.db_url).await.unwrap();
                snowflake_ops::admit_existing_database(
                    &db,
                    &config,
                    &redis,
                    &tokio_util::sync::CancellationToken::new(),
                )
                .await
                .unwrap();
                let id = mega2_core::entity_ext::generate_id();
                assert!(id > 0 && ((id >> 8) & 63) == 48);
                assert!((id as u64 >> 14) + ID_EPOCH > bound.parse::<u64>().unwrap());
                assert_eq!(snowflake_ops::close_process_worker(0).await, 0);
                db.close().await.unwrap();
            });
        return;
    }
    let mut case = AdmissionCase::new();
    let bound = epoch_ms() - 500;
    case.legacy_row(bound);
    case.rejected(case.command(INIT_ARGS, true), "marker_missing");
    case.rejected(
        case.command(CONFIRM_ARGS, true),
        "snowflake_history_bound_required",
    );
    case.reject_recovery_with_unavailable_redis(bound);
    case.recover(bound);
    case.first_issuance(bound);
    case.run_and_check_release(INIT_ARGS, false);
    case.assert_commit_time();
    let db = case.db();
    case.database.runtime.block_on(async {
        let first: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT min(id) FROM mega_commit",
            ))
            .await
            .unwrap()
            .unwrap()
            .try_get_by_index(0)
            .unwrap();
        assert!(first > 0 && (first as u64 >> 14) + ID_EPOCH > bound);
        db.close().await.unwrap();
    });
    case.admitted(false);
}

#[test]
fn k8s_readiness_snowflake_recovery_upgrade_rollback() {
    use redis::Commands;
    let mut case = AdmissionCase::new();
    let first = case.recover(epoch_ms() - 1000);
    let marker = format!("mega2:snowflake:allocator_version:{}", case.digest);
    assert_eq!(case.conn.del::<_, u32>(marker).unwrap(), 1);
    let bound = epoch_ms() - 500;
    case.legacy_row(bound);
    let before = case.windows();
    for (args, reason) in [
        (INIT_ARGS, "marker_missing"),
        (CONFIRM_ARGS, "snowflake_history_bound_required"),
    ] {
        assert!(
            case.service_result(case.command(args, true), None)
                .contains(reason)
        );
        assert_eq!(case.windows(), before);
    }
    assert_ne!(first, case.recover(bound));
    case.first_issuance(bound);
}

#[test]
fn k8s_readiness_snowflake_recovery_snapshot() {
    use redis::Commands;
    let mut case = AdmissionCase::on_empty_server(true, Arc::new(snowflake::IssuerRedis::start()));
    let prior = case.confirm();
    let old = case.windows();
    let (addr, conn) = case.server.restart();
    case.conn = conn;
    case.redis = format!("redis://{addr}");
    assert_eq!(case.windows(), old);
    case.check_binding();
    for damage in [false, true] {
        if damage {
            case.conn.hdel::<_, _, ()>(HWM, "63").unwrap();
        }
        let before = case.windows();
        assert!(
            case.service_result(case.command(INIT_ARGS, true), None)
                .contains("generation_mismatch")
        );
        assert!(
            case.service_result(case.command(CONFIRM_ARGS, true), None)
                .contains("snowflake_history_bound_required")
        );
        assert_eq!(case.windows(), before);
        assert!(case.slots().is_empty());
    }
    let bound = epoch_ms() - 500;
    assert_ne!(case.recover(bound), prior);
    assert_ne!(case.windows()["run_id"], old["run_id"]);
    case.first_issuance(bound);
}

#[test]
fn k8s_readiness_snowflake_recovery_reentry() {
    use redis::Commands;
    let mut case = AdmissionCase::new();
    let bound = epoch_ms() - 500;
    case.legacy_row(bound);
    let original = case.confirm_after_history_recovery(bound);
    let binding = format!("mega2:snowflake:generation:{}", case.digest);
    case.conn
        .set::<_, _, ()>(binding, uuid::Uuid::new_v4().to_string())
        .unwrap();
    let before = case.windows();
    assert!(
        case.service_result(case.command(INIT_ARGS, true), None)
            .contains("generation_mismatch")
    );
    assert!(
        case.service_result(case.command(CONFIRM_ARGS, true), None)
            .contains("snowflake_history_bound_required")
    );
    assert_eq!(case.windows(), before);
    assert_ne!(case.confirm_after_history_recovery(bound), original);
    case.first_issuance(bound);
    let issued = case.windows();
    assert_eq!(case.confirm(), issued["generation"]);
    assert_eq!(case.windows(), issued);
}

impl AdmissionCase {
    fn confirm_after_history_recovery(&mut self, bound: u64) -> String {
        let restored = self.recover(bound);
        let before = self.windows();
        assert_eq!(self.confirm(), restored);
        assert_eq!(self.windows(), before);
        restored
    }

    fn reject_recovery_with_unavailable_redis(&mut self, bound: u64) {
        let mut cmd = self.command(&Self::recovery_args(&bound.to_string()), true);
        cmd.env("MEGA_REDIS__URL", "redis://127.0.0.1:1");
        let log = self.service_result(cmd, None);
        assert!(log.contains("Snowflake worker lease unavailable"));
        assert!(!log.contains("snowflake_generation="));
        assert!(self.windows().is_empty());
    }
}

const JOIN_FLAG: &str = "--join-snowflake-generation";

struct SharedRecovery {
    owner: AdmissionCase,
    peer: AdmissionCase,
    generation: String,
    bound: u64,
}

impl SharedRecovery {
    fn new() -> Self {
        Self::with_server(snowflake::IssuerRedis::ephemeral())
    }

    fn with_server(server: snowflake::IssuerRedis) -> Self {
        let server = Arc::new(server);
        let mut owner = AdmissionCase::on_empty_server(true, server.clone());
        let peer = AdmissionCase::on_empty_server(true, server);
        assert_ne!(owner.digest, peer.digest);
        assert_eq!(owner.redis, peer.redis);
        let bound = epoch_ms() - 500;
        owner.legacy_row(bound - 1);
        peer.legacy_row(bound);
        let generation = owner.recover(bound);
        let mut case = Self {
            owner,
            peer,
            generation,
            bound,
        };
        assert_eq!(&case.bindings()[2..], &[None, None]);
        case
    }

    fn args<'a>(bound: &'a str, generation: &'a str) -> [&'a str; 7] {
        [
            "service",
            "migrate",
            "--confirm-snowflake-cutover",
            RECOVER_FLAG,
            bound,
            JOIN_FLAG,
            generation,
        ]
    }

    fn bindings(&mut self) -> Vec<Option<String>> {
        use redis::Commands;
        let keys = [&self.owner.digest, &self.peer.digest]
            .into_iter()
            .flat_map(|id| {
                ["allocator_version", "generation"].map(|key| format!("mega2:snowflake:{key}:{id}"))
            })
            .collect::<Vec<_>>();
        self.peer.conn.mget(&keys).unwrap()
    }

    fn refused(&mut self, args: &[&str], reason: &str) {
        let before = self.peer.windows();
        let bindings = self.bindings();
        let output = self
            .peer
            .command(args, true)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .output()
            .unwrap();
        assert!(!output.status.success());
        let text = format!(
            "{}{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(text.contains(reason), "expected {reason}");
        assert!(!text.contains("snowflake_generation="));
        assert!(!text.contains(self.peer.redis.as_str()) && !text.contains(self.peer.url.as_str()));
        assert_eq!(self.peer.windows(), before);
        assert_eq!(self.bindings(), bindings);
    }

    fn denied(&mut self) {
        let generation = self.generation.clone();
        self.refused(
            &Self::args(&self.bound.to_string(), &generation),
            "snowflake_join_rejected",
        );
    }

    fn join(&mut self) {
        let before = self.owner.windows();
        let mut expected = self.bindings();
        expected[2] = Some("v2".to_owned());
        expected[3] = Some(self.generation.clone());
        let receipt = self
            .peer
            .receipt(&Self::args(&self.bound.to_string(), &self.generation));
        assert_eq!(receipt, self.generation);
        assert_eq!(self.owner.windows(), before);
        assert_eq!(self.bindings(), expected);
        assert_eq!(self.owner.check_binding(), self.owner.digest);
    }
}

#[test]
fn k8s_readiness_snowflake_join_flags() {
    let mut case = SharedRecovery::new();
    let generation = case.generation.clone();
    let bound = case.bound.to_string();
    case.refused(
        &[
            "service",
            "migrate",
            RECOVER_FLAG,
            &bound,
            JOIN_FLAG,
            &generation,
        ],
        "--confirm-snowflake-cutover",
    );
    case.refused(
        &[
            "service",
            "migrate",
            "--confirm-snowflake-cutover",
            JOIN_FLAG,
            &generation,
        ],
        RECOVER_FLAG,
    );
}

#[test]
fn k8s_readiness_snowflake_join_generation() {
    use redis::Commands;
    let mut case = SharedRecovery::new();
    let other = uuid::Uuid::new_v4().to_string();
    case.refused(
        &SharedRecovery::args(&case.bound.to_string(), &other),
        "snowflake_join_rejected",
    );
    case.peer
        .conn
        .hset::<_, _, _, ()>(HWM, "join_generation", &other)
        .unwrap();
    case.denied();
    case.peer
        .conn
        .hset::<_, _, _, ()>(HWM, "join_generation", &case.generation)
        .unwrap();
    case.peer
        .conn
        .hset::<_, _, _, ()>(HWM, "generation", &other)
        .unwrap();
    case.denied();
}

#[test]
fn k8s_readiness_snowflake_join_bound() {
    use redis::Commands;
    let mut case = SharedRecovery::new();
    let generation = case.generation.clone();
    for bound in [case.bound - 1, case.bound + 1] {
        case.refused(
            &SharedRecovery::args(&bound.to_string(), &generation),
            "snowflake_join_rejected",
        );
    }
    case.peer
        .conn
        .hset::<_, _, _, ()>(HWM, "recovery_through", case.bound - ID_EPOCH + 1)
        .unwrap();
    case.denied();
    case.peer
        .conn
        .hdel::<_, _, ()>(HWM, "recovery_through")
        .unwrap();
    case.denied();
}

#[test]
fn k8s_readiness_snowflake_join_leases() {
    use redis::Commands;
    let mut case = SharedRecovery::new();
    let token = format!("v2:{}", uuid::Uuid::new_v4());
    case.peer
        .conn
        .set_ex::<_, _, ()>(FIXED_SLOT, &token, 300)
        .unwrap();
    case.denied();
    assert_eq!(case.peer.conn.get::<_, String>(FIXED_SLOT).unwrap(), token);
    case.peer
        .conn
        .set::<_, _, ()>(FIXED_SLOT, "legacy")
        .unwrap();
    case.denied();
    assert_eq!(
        case.peer.conn.get::<_, String>(FIXED_SLOT).unwrap(),
        "legacy"
    );
}

#[test]
fn k8s_readiness_snowflake_join_extended_slot() {
    use redis::Commands;
    let mut case = SharedRecovery::new();
    let tick = case.bound - ID_EPOCH;
    for value in [tick + 1, tick - 1] {
        case.peer.conn.hset::<_, _, _, ()>(HWM, 63, value).unwrap();
        case.denied();
    }
    case.peer.conn.hdel::<_, _, ()>(HWM, "63").unwrap();
    case.denied();
}

#[test]
fn k8s_readiness_snowflake_join_shared_domain() {
    let mut case = SharedRecovery::new();
    case.peer.rejected(
        case.peer.command(CONFIRM_ARGS, true),
        "snowflake_history_bound_required",
    );
    case.join();
    case.join();
    case.peer.first_issuance(case.bound);
    assert_eq!(case.peer.confirm(), case.generation);
    assert_eq!(case.owner.confirm(), case.generation);
    assert!(!case.owner.windows().contains_key("join_generation"));
}

#[test]
fn k8s_readiness_snowflake_join_after_claim() {
    let mut case = SharedRecovery::new();
    case.owner.first_issuance(case.bound);
    let fields = case.peer.windows();
    assert!(!fields.contains_key("join_generation"));
    assert_eq!(
        fields["recovery_through"],
        (case.bound - ID_EPOCH).to_string()
    );
    assert!(case.peer.slots().is_empty());
    case.denied();
    assert_eq!(case.owner.confirm(), case.generation);
    case.denied();
}

#[test]
fn k8s_readiness_snowflake_join_malformed() {
    use redis::Commands;
    // This case restarts Redis and must recover the original AOF.
    let mut case = SharedRecovery::with_server(snowflake::IssuerRedis::start());
    let generation = case.generation.clone();
    let bound = case.bound.to_string();
    for bad in [
        "not-a-uuid",
        "00000000-0000-0000-0000-000000000000",
        "AAAAAAAA-AAAA-4AAA-AAAA-AAAAAAAAAAAA",
        &generation.replace('-', ""),
    ] {
        case.refused(&SharedRecovery::args(&bound, bad), JOIN_FLAG);
    }
    for bad in [
        format!("0{bound}"),
        format!("+{bound}"),
        format!("{bound}.0"),
        "18446744073709551616".into(),
    ] {
        case.refused(&SharedRecovery::args(&bad, &generation), RECOVER_FLAG);
    }
    case.peer.conn.expire::<_, ()>(HWM, 600).unwrap();
    case.denied();
    case.peer.conn.persist::<_, ()>(HWM).unwrap();
    let old = case.peer.windows();
    let (addr, conn) = case.peer.server.restart();
    case.peer.redis = format!("redis://{addr}");
    case.peer.conn = conn;
    assert_eq!(case.peer.windows(), old);
    case.denied();
}

const INIT_ARGS: &[&str] = &["service", "init", "--yes", "--commit-time", "1710000000"];
const REMOVE_ARGS: &[&str] = &[
    "import-repo",
    "remove",
    "--path",
    "/third-party/fenced",
    "--cleanup-id",
    "8001",
    "--yes",
];
const FIXED_SLOT: &str = "mega2:snowflake:worker:48";

impl AdmissionCase {
    fn granted() -> Self {
        let mut case = Self::new();
        case.grant();
        case
    }

    fn grant(&mut self) {
        snowflake::grant(&mut self.conn, &self.generation, &self.digest);
    }

    fn command(&self, args: &[&str], fixed: bool) -> Command {
        let mut cmd = Process::command(self.root.path(), self.url.as_str(), args);
        cmd.env("MEGA_REDIS__URL", &self.redis)
            .env("MEGA_LOG__PRINT_STD", "true")
            .env("MEGA_LOG__WITH_ANSI", "false");
        if fixed {
            cmd.env("MEGA_ID_GENERATOR_WORKER_ID", "48");
        }
        cmd
    }

    fn slots(&mut self) -> Vec<String> {
        redis::cmd("KEYS")
            .arg("mega2:snowflake:worker:*")
            .query(&mut self.conn)
            .unwrap()
    }

    fn run_and_check_release(&mut self, args: &[&str], fixed: bool) {
        let output = self
            .command(args, fixed)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .output()
            .unwrap();
        let mut log = output.stdout;
        log.extend(output.stderr);
        let log = String::from_utf8_lossy(&log);
        assert_eq!(
            output.status.code(),
            Some(0),
            "granted={}, acquired={}, deadline={}, retained={}",
            log.contains("Snowflake admission granted"),
            log.contains("Snowflake worker lease acquired"),
            log.contains("admission deadline"),
            log.contains("reservation retained")
        );
        assert!(
            log.contains("Snowflake worker lease acquired"),
            "missing lease: granted={}, denied={}, deadline={}, timeout={}, Redis={}",
            log.contains("Snowflake admission granted"),
            log.contains("Snowflake admission denied"),
            log.contains("admission deadline"),
            log.contains("timeout") || log.contains("timed out"),
            log.contains("Redis")
        );
        assert!(self.slots().is_empty());
        if fixed {
            assert_ne!(self.windows()["48"], "0");
        }
    }

    fn db(&self) -> sea_orm::DatabaseConnection {
        self.database
            .runtime
            .block_on(Database::connect(self.url.as_str()))
            .unwrap()
    }

    fn detached(&self) {
        // The operator reads the rooted metadata family but never provisions it.
        assert!(
            self.command(&["service", "migrate"], false)
                .status()
                .unwrap()
                .success()
        );
        assert_eq!(self.digest, self.digest_for(&self.url));
        let db = self.db();
        self.database.runtime.block_on(async {
            db.execute_unprepared(
                "INSERT INTO import_repo_cleanups(id,path,repo_id,state,requester)
                 VALUES(8001,'/third-party/fenced',9001,'detached','test');
                 INSERT INTO git_blob (id, repo_id, blob_id, name, size, created_at, pack_id,
                                       file_path, pack_offset, is_delta_in_pack)
                 SELECT 4000+g,9001,'f' || lpad(g::text,39,'0'),NULL,0,now(),'','',0,false
                 FROM generate_series(1,32) AS g",
            )
            .await
            .unwrap();
            db.close().await.unwrap();
        });
    }

    fn assert_detached(&self) {
        let db = self.db();
        self.database.runtime.block_on(async {
            assert!(
                db.query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT 1 FROM import_repo_cleanups WHERE id=8001 AND state='detached'
                 AND swept_at IS NULL AND NOT EXISTS (SELECT 1 FROM audit_logs)
                 AND (SELECT count(*) FROM git_blob WHERE repo_id=9001)=32",
                ))
                .await
                .unwrap()
                .is_some()
            );
            db.close().await.unwrap();
        });
    }

    fn blocked_write(&mut self, args: &[&str], signal: Option<i32>, pause: bool) {
        use std::io::Read;

        // Keep a runtime available for SQLx rollback even on assertion failure.
        let handle = self.database.runtime.handle().clone();
        let _entered = handle.enter();
        let db = self.db();
        let rt = &self.database.runtime;
        if signal.is_none() {
            rt.block_on(db.execute_unprepared(&format!(
                "ALTER DATABASE {} SET lock_timeout = '4s'",
                self.database.name
            )))
            .unwrap();
        }
        let tx = rt.block_on(db.begin()).unwrap();
        let table = if args == INIT_ARGS {
            "mega_commit"
        } else {
            "git_blob"
        };
        rt.block_on(tx.execute_unprepared(&format!("LOCK TABLE {table} IN SHARE MODE")))
            .unwrap();
        let mut child = Process(
            self.command(args, true)
                .stderr(Stdio::piped())
                .spawn()
                .unwrap(),
        );
        child.wait_for(|| {
            rt.block_on(db.query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "SELECT 1 FROM pg_locks WHERE database =
                    (SELECT oid FROM pg_database WHERE datname=current_database())
                    AND relation='{table}'::regclass AND NOT granted"
                ),
            )))
            .unwrap()
        });
        assert_eq!(self.slots(), [FIXED_SLOT]);
        if pause {
            redis::cmd("CLIENT")
                .arg("PAUSE")
                .arg(2500)
                .arg("ALL")
                .query::<()>(&mut self.conn)
                .unwrap();
        }
        let start = Instant::now();
        if let Some(signal) = signal {
            assert_eq!(child.signal(signal).code(), Some(128 + signal));
        } else {
            while child.0.try_wait().unwrap().is_none() {
                assert!(start.elapsed() < Duration::from_secs(20));
                sleep(Duration::from_millis(50));
            }
            assert_eq!(child.0.wait().unwrap().code(), Some(1));
        }
        if pause {
            // Allow for the parent's polling interval and process teardown.
            assert!(start.elapsed() < Duration::from_millis(1500));
        } else {
            assert!(self.slots().is_empty());
        }
        self.database.runtime.block_on(tx.rollback()).unwrap();
        self.database.runtime.block_on(db.close()).unwrap();
        if args == REMOVE_ARGS && signal == Some(libc::SIGINT) {
            let mut err = String::new();
            child
                .0
                .stderr
                .take()
                .unwrap()
                .read_to_string(&mut err)
                .unwrap();
            assert!(err.contains("interrupted; resume with --cleanup-id 8001"));
        }
    }
}

#[test]
fn k8s_readiness_cli_49_exits() {
    let mut case = AdmissionCase::granted();
    for _ in 0..49 {
        case.run_and_check_release(INIT_ARGS, false);
    }
    assert!(case.commits() > 0);
}

#[test]
fn k8s_readiness_static_immediate_reuse() {
    let mut case = AdmissionCase::granted();
    for _ in 0..2 {
        case.run_and_check_release(INIT_ARGS, true);
    }
}

#[test]
fn k8s_readiness_init_then_start() {
    let mut case = AdmissionCase::new_database();
    case.confirm();
    case.run_and_check_release(INIT_ARGS, true);
    let addr = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    let args = [
        "service",
        "http",
        "--host",
        "127.0.0.1",
        "-p",
        &addr.port().to_string(),
    ];
    let mut service = Process(case.command(&args, true).spawn().unwrap());
    let client = reqwest::blocking::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    service.wait_for(|| {
        client
            .get(format!("http://{addr}/readyz"))
            .send()
            .ok()
            .filter(|res| res.status().is_success())
    });
    assert_eq!(case.slots(), [FIXED_SLOT]);
    assert!(service.signal(libc::SIGTERM).success());
    assert!(case.slots().is_empty());
}

#[test]
fn k8s_readiness_error_exit_release() {
    let mut case = AdmissionCase::granted();
    // Fail the write only after observing the acquired lease and blocked INSERT.
    case.blocked_write(INIT_ARGS, None, false);
    assert_eq!(case.commits(), 0);
}

#[test]
fn k8s_readiness_cancel_exit_status() {
    let mut case = AdmissionCase::granted();
    for signal in [libc::SIGINT, libc::SIGTERM] {
        case.blocked_write(INIT_ARGS, Some(signal), false);
        assert_eq!(case.commits(), 0);
    }
    case.detached();
    case.blocked_write(REMOVE_ARGS, Some(libc::SIGTERM), false);
    case.assert_detached();
}

#[test]
fn k8s_readiness_import_resume_after_cancel() {
    let mut case = AdmissionCase::new();
    case.detached();
    for fixed in [false, true] {
        let output = case
            .command(REMOVE_ARGS, fixed)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        let mut log = output.stdout;
        log.extend(output.stderr);
        assert!(String::from_utf8_lossy(&log).contains("marker_missing"));
        assert!(case.slots().is_empty());
        case.assert_detached();
    }
    case.grant();
    case.blocked_write(REMOVE_ARGS, Some(libc::SIGINT), false);
    case.assert_detached();
    case.run_and_check_release(REMOVE_ARGS, true);
}

#[test]
fn k8s_readiness_cleanup_timeout_ttl() {
    let mut case = AdmissionCase::granted();
    case.blocked_write(INIT_ARGS, Some(libc::SIGTERM), true);
    sleep(Duration::from_millis(2600));
    let ttl: i64 = redis::cmd("PTTL")
        .arg(FIXED_SLOT)
        .query(&mut case.conn)
        .unwrap();
    assert!((1..=30_000).contains(&ttl));
    let window = case.windows();
    sleep(Duration::from_millis(ttl as u64 + 100));
    assert!(case.slots().is_empty());
    assert_eq!(case.windows(), window);
}

fn check_json_log(print_std: bool) -> anyhow::Result<()> {
    use std::fs;

    let root = tempfile::tempdir()?;
    let cache = root.path().join("cache");
    let path = root.path().join("config.toml");
    let template = mega2_core::config::template::config_init_template(root.path());
    let config = template.replace("[log]", "[log]\nformat = 'text'");
    let parsed: toml::Value = toml::from_str(&config)?;
    assert_eq!(parsed["log"]["format"].as_str(), Some("text"));
    fs::write(&path, config)?;
    let mut command = Command::new(env!("CARGO_BIN_EXE_mega2"));
    command
        .env_clear()
        .current_dir(root.path())
        .env("MEGA_BASE_DIR", root.path())
        .env("MEGA_CACHE_DIR", &cache)
        .env("MEGA_LOG__WITH_ANSI", "true")
        .env("MEGA_LOG__PRINT_STD", print_std.to_string())
        .env("MEGA_MST2__AUTH_TOKEN", "log-redaction-fixture")
        .arg("--config")
        .arg(&path);
    let rejected = command.env("MEGA_LOG__FORMAT", "invalid-format").output()?;
    assert_eq!(rejected.status.code(), Some(1));
    let error = String::from_utf8(rejected.stderr)?;
    assert!(error.contains("log.format"));
    assert!(!error.contains("invalid-format"));

    let output = command.env("MEGA_LOG__FORMAT", "json").output()?;
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );

    let bytes = if print_std {
        output.stdout
    } else {
        assert!(output.stdout.is_empty());
        let mut bytes = Vec::new();
        for entry in fs::read_dir(cache.join("logs"))? {
            let file = entry?;
            assert!(file.file_name().to_string_lossy().starts_with("mono-logs."));
            bytes.extend(fs::read(file.path())?);
        }
        bytes
    };
    let log = String::from_utf8(bytes)?;
    assert!(log.ends_with('\n'));
    assert!(!log.contains('\x1b') && !log.contains("\\u001b"));
    assert!(!log.contains("log-redaction-fixture"));
    let mut loaded = false;
    for line in log.lines() {
        let event: serde_json::Value = serde_json::from_str(line)?;
        if event["fields"]["message"] == "config loaded" {
            assert_eq!(event["level"], "INFO");
            assert_eq!(event["fields"]["path"], path.to_string_lossy().as_ref());
            loaded = true;
        }
    }
    assert!(loaded);
    Ok(())
}

#[test]
fn k8s_readiness_json_log_stdout() -> anyhow::Result<()> {
    check_json_log(true)
}

#[test]
fn k8s_readiness_json_log_file() -> anyhow::Result<()> {
    check_json_log(false)
}
