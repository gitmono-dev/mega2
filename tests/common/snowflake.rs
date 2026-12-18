//! Dedicated Redis and per-database admission for migrated integration fixtures.
use std::{
    net::SocketAddr,
    process::Command,
    sync::OnceLock,
    thread::sleep,
    time::{Duration, Instant},
};

use mega2_core::config::{DbConfig, RedisConfig};
use sea_orm::{ConnectionTrait, Database, DatabaseConnection, DbBackend, Statement};

pub struct IssuerRedis(String);

/// Best-effort teardown for child guards, including unwinding. A forced
/// termination leaves the slot in this test binary's private Redis until TTL.
#[cfg(unix)]
pub fn stop_child(child: &mut std::process::Child) {
    if matches!(child.try_wait(), Ok(None)) {
        // SAFETY: the child is still owned and has not been reaped.
        unsafe { libc::kill(child.id() as libc::pid_t, libc::SIGTERM) };
        let deadline = Instant::now() + Duration::from_secs(10);
        while Instant::now() < deadline && matches!(child.try_wait(), Ok(None)) {
            sleep(Duration::from_millis(50));
        }
    }
    let _ = child.kill();
    let _ = child.wait();
}

impl IssuerRedis {
    pub fn start() -> Self {
        Self::launch(false)
    }

    pub fn ephemeral() -> Self {
        Self::launch(true)
    }

    fn launch(process_only: bool) -> Self {
        let mut docker = Command::new("docker");
        docker.args(["run", "-d", "--rm"]);
        if process_only {
            // No restarts here. Keep test cache writes independent of unrelated
            // Docker disk flushes while retaining Redis AOF and eviction settings.
            docker.args(["--tmpfs", "/data:rw,size=1g"]);
        }
        let result = docker
            .args([
                "--label",
                "mega2.test=snowflake",
                "-p",
                "127.0.0.1::6379",
                "redis:8.10.1-alpine3.23",
                "redis-server",
                "--appendonly",
                "yes",
                "--appendfsync",
                "always",
                "--maxmemory-policy",
                "noeviction",
            ])
            .output()
            .unwrap();
        assert!(result.status.success());
        let id = String::from_utf8(result.stdout).unwrap().trim().to_owned();
        assert!(id.len() == 64 && id.bytes().all(|b| b.is_ascii_hexdigit()));
        Self(id)
    }

    pub fn empty(&self) -> (std::net::SocketAddr, redis::Connection) {
        let (address, mut connection) = self.connect();
        assert_eq!(
            redis::cmd("DBSIZE")
                .query::<usize>(&mut connection)
                .unwrap(),
            0
        );
        (address, connection)
    }

    pub fn restart(&self) -> (SocketAddr, redis::Connection) {
        assert!(
            Command::new("docker")
                .args(["restart", "-t", "5", &self.0])
                .output()
                .unwrap()
                .status
                .success()
        );
        self.connect()
    }

    fn connect(&self) -> (SocketAddr, redis::Connection) {
        let port = Command::new("docker")
            .args(["port", &self.0, "6379/tcp"])
            .output()
            .unwrap();
        assert!(port.status.success());
        let address: std::net::SocketAddr = std::str::from_utf8(&port.stdout)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        assert!(address.ip().is_loopback());
        let client = redis::Client::open(format!("redis://{address}")).unwrap();
        let start = Instant::now();
        let connection = loop {
            if let Ok(mut conn) = client.get_connection_with_timeout(Duration::from_secs(1)) {
                conn.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
                if matches!(
                    redis::cmd("PING").query::<String>(&mut conn).as_deref(),
                    Ok("PONG")
                ) {
                    break conn;
                }
            }
            assert!(start.elapsed() < Duration::from_secs(20));
            sleep(Duration::from_millis(50));
        };
        (address, connection)
    }

    pub fn seed(&self) -> (SocketAddr, redis::Connection) {
        let (address, mut connection) = self.empty();
        seed_empty_domain(&mut connection);
        (address, connection)
    }
}

pub fn seed_empty_domain(connection: &mut redis::Connection) {
    let info = redis::cmd("INFO")
        .arg("server")
        .query::<String>(&mut *connection)
        .unwrap();
    let run = info
        .lines()
        .find_map(|line| line.strip_prefix("run_id:"))
        .unwrap();
    let mut seed = redis::cmd("HSET");
    seed.arg("mega2:snowflake:hwm:v2")
        .arg("run_id")
        .arg(run)
        .arg("generation")
        .arg(uuid::Uuid::new_v4().to_string());
    for slot in 0..64 {
        seed.arg(slot).arg(0);
    }
    assert_eq!(seed.query::<usize>(&mut *connection).unwrap(), 66);
}

impl Drop for IssuerRedis {
    fn drop(&mut self) {
        let result = Command::new("docker")
            .args(["stop", "-t", "1", &self.0])
            .output();
        if !std::thread::panicking() {
            assert!(result.unwrap().status.success());
        }
    }
}

// A process can serve several fixture databases, but owns just one worker.
// Keep the private server alive until all consumers (including detached work) exit.
static SHARED: OnceLock<(IssuerRedis, SocketAddr, String)> = OnceLock::new();

extern "C" fn stop_shared() {
    if let Some((server, _, _)) = SHARED.get() {
        // A slow docker stop can race the process watchdog. Close the lease
        // first, outside any test runtime or thread-local destructor.
        if let Ok(drain) = std::thread::Builder::new().spawn(|| {
            if let Ok(runtime) = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
            {
                runtime.block_on(mega2_core::snowflake_ops::close_process_worker(0));
            }
        }) {
            let _ = drain.join();
        }
        let _ = Command::new("docker")
            .args(["stop", "-t", "1", &server.0])
            .output();
    }
}

fn shared() -> &'static (IssuerRedis, SocketAddr, String) {
    SHARED.get_or_init(|| {
        let server = IssuerRedis::ephemeral();
        // Parallel fixtures share the domain, never database authorization.
        // Tests of first domain creation own a separate empty server.
        let (address, mut connection) = server.seed();
        let generation = redis::cmd("HGET")
            .arg("mega2:snowflake:hwm:v2")
            .arg("generation")
            .query::<String>(&mut connection)
            .unwrap();
        // SAFETY: static callback, no borrowed state and no unwinding.
        assert_eq!(unsafe { libc::atexit(stop_shared) }, 0);
        (server, address, generation)
    })
}

pub fn redis_url() -> String {
    format!("redis://{}", shared().1)
}

/// Run against the same isolated database and Redis as the subsequent writer.
pub fn confirm(command: &mut Command) {
    assert!(
        command
            .get_envs()
            .any(|(key, value)| key == "MEGA_REDIS__URL"
                && value == Some(std::ffi::OsStr::new(&redis_url())))
    );
    let result = command
        .args(["service", "migrate", "--confirm-snowflake-cutover"])
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .output()
        .expect("run explicit Snowflake cutover");
    assert!(
        result.status.success(),
        "Snowflake cutover failed: {}",
        result.status
    );
    let output = String::from_utf8(result.stdout).unwrap();
    assert!(output.contains("snowflake_db_id=") && output.contains("snowflake_generation="));
}

pub fn connection() -> redis::Connection {
    let conn = redis::Client::open(redis_url())
        .unwrap()
        .get_connection_with_timeout(Duration::from_secs(3))
        .unwrap();
    conn.set_read_timeout(Some(Duration::from_secs(4))).unwrap();
    conn
}

pub fn authorize(digest: &str) {
    grant(&mut connection(), &shared().2, digest);
}

pub fn grant(conn: &mut redis::Connection, generation: &str, digest: &str) {
    let info: String = redis::cmd("INFO").arg("server").query(conn).unwrap();
    let run = info
        .lines()
        .find_map(|line| line.strip_prefix("run_id:"))
        .unwrap();
    let script = r#"
        local h, g, m = KEYS[1], KEYS[2], KEYS[3]
        for i=0,63 do
            local value=redis.call('GET','mega2:snowflake:worker:'..i)
            if value and string.sub(value,1,3) ~= 'v2:' then return 0 end
        end
        if redis.call('EXISTS',h)==0 then
            if redis.call('DBSIZE')~=0 then return 0 end
            redis.call('HSET',h,'run_id',ARGV[1],'generation',ARGV[2])
            for i=0,63 do redis.call('HSET',h,tostring(i),'0') end
        end
        if redis.call('HGET',h,'run_id') ~= ARGV[1] or redis.call('HGET',h,'generation') ~= ARGV[2] then return 0 end
        if redis.call('EXISTS',m,g)==0 then
            redis.call('SET',g,ARGV[2],'NX')
            redis.call('SET',m,'v2','NX')
        end
        if redis.call('GET',m)=='v2' and redis.call('GET',g)==ARGV[2] then return 1 end
        return 0"#;
    let grant = redis::cmd("EVAL")
        .arg(script)
        .arg(3)
        .arg("mega2:snowflake:hwm:v2")
        .arg(format!("mega2:snowflake:generation:{digest}"))
        .arg(format!("mega2:snowflake:allocator_version:{digest}"))
        .arg(run)
        .arg(generation)
        .query::<i32>(conn)
        .unwrap();
    assert_eq!(grant, 1);
}

pub async fn identify(db: &DatabaseConnection, name: &str, url: &str, migrate: bool) -> String {
    assert!(
        ["mega2_git_", "mega2_gs_", "mega2_k8s_"]
            .iter()
            .any(|prefix| name.starts_with(prefix))
    );
    let suffix = name.rsplit_once('_').unwrap().1;
    assert_eq!(uuid::Uuid::parse_str(suffix).unwrap().get_version_num(), 4);
    let parsed = url::Url::parse(url).unwrap();
    assert!(parsed.path() == format!("/{name}"));
    let row = db
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT current_database()::text,current_schema()::text",
        ))
        .await
        .unwrap()
        .unwrap();
    assert!(row.try_get_by_index::<String>(0).unwrap() == name);
    assert_eq!(row.try_get_by_index::<String>(1).unwrap(), "public");
    if migrate {
        mega2_core::traces_migration_ops::apply_migrations(db, false)
            .await
            .unwrap();
    }
    let cfg = DbConfig {
        db_url: url.to_owned(),
        ..DbConfig::default()
    };
    let digest = mega2_core::snowflake_ops::snowflake_db_id(db, &cfg)
        .await
        .unwrap();
    assert!(
        digest.len() == 64
            && digest
                .bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    );
    digest
}

pub async fn prepare(name: &str, url: &str) -> String {
    let db = Database::connect(url).await.unwrap();
    let digest = identify(&db, name, url, true).await;
    db.close().await.unwrap();
    authorize(&digest);
    digest
}

pub async fn admit(db: &DatabaseConnection, name: &str, url: &str) {
    let digest = identify(db, name, url, false).await;
    authorize(&digest);
    let config = DbConfig {
        db_url: url.to_owned(),
        ..DbConfig::default()
    };
    let redis = RedisConfig { url: redis_url() };
    mega2_core::snowflake_ops::admit_existing_database(
        db,
        &config,
        &redis,
        &tokio_util::sync::CancellationToken::new(),
    )
    .await
    .unwrap();
}
