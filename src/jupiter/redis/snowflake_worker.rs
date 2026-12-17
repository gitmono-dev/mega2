use std::{
    sync::{Arc, Mutex},
    time::{Duration, Instant, SystemTime},
};

use redis::{Script, aio::ConnectionManager};
use tokio::time::{sleep, timeout};
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::{
    common::errors::MegaError,
    jupiter::utils::id_generator::{
        self, DYNAMIC_WORKER_ID_MAX, DYNAMIC_WORKER_ID_MIN, STATIC_WORKER_ID_MAX,
        STATIC_WORKER_ID_MIN, unavailable,
    },
};

const SLOT_KEY_PREFIX: &str = "mega2:snowflake:worker:";
const SLOT_TTL_MS: u64 = 30_000;
const VALID_FOR: Duration = Duration::from_millis(SLOT_TTL_MS - 5_000);

#[derive(Clone, Copy)]
struct Clock {
    mono: Instant,
    wall: SystemTime,
}

impl Clock {
    fn now() -> Self {
        Self {
            mono: Instant::now(),
            wall: SystemTime::now(),
        }
    }

    fn deadline(self) -> Result<Self, MegaError> {
        Ok(Self {
            mono: self.mono.checked_add(VALID_FOR).ok_or_else(unavailable)?,
            wall: self.wall.checked_add(VALID_FOR).ok_or_else(unavailable)?,
        })
    }

    fn before(self, deadline: Self) -> bool {
        self.mono < deadline.mono && self.wall < deadline.wall
    }
}

enum Fence {
    Active(Clock),
    Poisoned,
}

impl Fence {
    fn confirm(&mut self, attempt: Clock, reply: Clock) -> Result<(), MegaError> {
        if let Self::Active(current) = self
            && let Ok(next) = attempt.deadline()
            && reply.before(*current)
            && reply.before(next)
        {
            *current = next;
            return Ok(());
        }
        *self = Self::Poisoned;
        Err(unavailable())
    }
}

pub(crate) struct WorkerLease {
    worker_id: u32,
    token: String,
    fence: Mutex<Fence>,
}

impl WorkerLease {
    pub(crate) fn id(&self) -> u32 {
        self.worker_id
    }

    pub(crate) fn with_active<T>(&self, issue: impl FnOnce() -> T) -> Result<T, MegaError> {
        let state = self.fence.lock().map_err(|_| unavailable())?;
        match &*state {
            Fence::Active(_) => Ok(issue()),
            Fence::Poisoned => Err(unavailable()),
        }
    }

    fn poison(&self) {
        if let Ok(mut fence) = self.fence.lock() {
            *fence = Fence::Poisoned;
        }
    }

    async fn renew(&self, conn: &mut ConnectionManager) -> Result<(), MegaError> {
        let key = format!("{SLOT_KEY_PREFIX}{}", self.worker_id);
        let attempt = Clock::now();
        let refreshed = timeout(
            VALID_FOR,
            refresh_owned_slot(conn, &key, &self.token, SLOT_TTL_MS),
        )
        .await;
        let mut fence = self.fence.lock().map_err(|_| unavailable())?;
        if matches!(refreshed, Ok(Ok(true))) {
            fence.confirm(attempt, Clock::now())
        } else {
            *fence = Fence::Poisoned;
            Err(unavailable())
        }
    }
}

async fn claim(
    connection: &ConnectionManager,
    requested: Option<u32>,
) -> Result<Arc<WorkerLease>, MegaError> {
    let slots = match requested {
        None => DYNAMIC_WORKER_ID_MIN..=DYNAMIC_WORKER_ID_MAX,
        Some(id @ STATIC_WORKER_ID_MIN..=STATIC_WORKER_ID_MAX) => id..=id,
        Some(_) => return Err(unavailable()),
    };
    let mut conn = connection.clone();
    let token = format!("v2:{}", Uuid::new_v4());
    for worker_id in slots {
        let mut cmd = redis::cmd("SET");
        cmd.arg(format!("{SLOT_KEY_PREFIX}{worker_id}"))
            .arg(&token)
            .arg("NX")
            .arg("PX")
            .arg(SLOT_TTL_MS);
        let attempt = Clock::now();
        let result = timeout(VALID_FOR, cmd.query_async::<Option<String>>(&mut conn)).await;
        match result {
            Ok(Ok(None)) => continue,
            Ok(Ok(Some(status))) if status == "OK" => {
                let deadline = attempt.deadline()?;
                if !Clock::now().before(deadline) {
                    return Err(unavailable());
                }
                return Ok(Arc::new(WorkerLease {
                    worker_id,
                    token,
                    fence: Mutex::new(Fence::Active(deadline)),
                }));
            }
            _ => return Err(unavailable()),
        }
    }
    Err(MegaError::Other(
        "No available Snowflake worker slot".into(),
    ))
}

struct Refresher(Arc<WorkerLease>);

impl Drop for Refresher {
    fn drop(&mut self) {
        self.0.poison();
    }
}

pub(super) async fn start(
    mut conn: ConnectionManager,
    shutdown: CancellationToken,
) -> Result<(), MegaError> {
    let requested = id_generator::requested_worker_id()?;
    let lease = tokio::select! {
        biased;
        _=shutdown.cancelled()=>return Err(unavailable()),
        result=claim(&conn,requested)=>result?,
    };
    id_generator::activate(lease.clone())?;
    let worker_id = lease.worker_id;
    tracing::info!(worker_id, "Snowflake worker lease acquired");
    let refresher = Refresher(lease);
    tokio::spawn(async move {
        let lease = &refresher.0;
        loop {
            sleep(Duration::from_millis(SLOT_TTL_MS / 2)).await;
            if lease.renew(&mut conn).await.is_err() {
                tracing::error!(worker_id, "Snowflake worker lease lost");
                break;
            }
        }
    });
    Ok(())
}

async fn refresh_owned_slot(
    conn: &mut ConnectionManager,
    key: &str,
    token: &str,
    ttl_ms: u64,
) -> Result<bool, redis::RedisError> {
    let script = Script::new(
        r#"
        if redis.call("GET", KEYS[1]) == ARGV[1] then
            return redis.call("PEXPIRE", KEYS[1], ARGV[2])
        else
            return 0
        end
        "#,
    );
    let ok: i32 = script
        .key(key)
        .arg(token)
        .arg(ttl_ms)
        .invoke_async(conn)
        .await?;
    Ok(ok == 1)
}

#[cfg(test)]
pub(crate) mod tests {
    use std::process::Command;

    use redis::AsyncCommands;

    use super::*;

    pub(crate) struct PrivateRedis {
        id: String,
        pub(crate) url: String,
    }

    impl PrivateRedis {
        pub(crate) fn start() -> Self {
            let output = Command::new("docker")
                .args([
                    "run",
                    "-d",
                    "--rm",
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
            assert!(output.status.success(), "private Redis failed to start");
            let id = String::from_utf8(output.stdout).unwrap().trim().to_owned();
            assert!(id.len() == 64 && id.bytes().all(|b| b.is_ascii_hexdigit()));
            let mut server = Self {
                id,
                url: String::new(),
            };
            let port = Command::new("docker")
                .args(["port", &server.id, "6379/tcp"])
                .output()
                .unwrap();
            assert!(port.status.success());
            let addr = String::from_utf8(port.stdout).unwrap();
            let addr = addr.trim().parse::<std::net::SocketAddr>().unwrap();
            assert!(addr.ip().is_loopback());
            server.url = format!("redis://{addr}");
            let client = redis::Client::open(server.url.as_str()).unwrap();
            for _ in 0..200 {
                if let Ok(mut conn) = client.get_connection_with_timeout(Duration::from_millis(250))
                    && matches!(
                        redis::cmd("PING").query::<String>(&mut conn).as_deref(),
                        Ok("PONG")
                    )
                {
                    return server;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            panic!("private Redis never answered PONG")
        }

        async fn connection(&self) -> ConnectionManager {
            let client = redis::Client::open(self.url.as_str()).unwrap();
            ConnectionManager::new(client).await.unwrap()
        }
    }

    impl Drop for PrivateRedis {
        fn drop(&mut self) {
            let removed = Command::new("docker")
                .args(["rm", "-fv", &self.id])
                .output();
            if !std::thread::panicking() {
                assert!(
                    removed.unwrap().status.success(),
                    "private Redis cleanup failed"
                );
            }
        }
    }

    #[tokio::test]
    async fn k8s_readiness_dynamic_pool_exhausted_fail_closed() {
        let server = PrivateRedis::start();
        let mut conn = server.connection().await;
        let mut fill = redis::cmd("MSET");
        for id in 0..47 {
            fill.arg(format!("{SLOT_KEY_PREFIX}{id}")).arg("occupied");
        }
        fill.query_async::<()>(&mut conn).await.unwrap();
        let lease = claim(&conn, None).await.unwrap();
        assert_eq!(lease.id(), 47);
        assert!(claim(&conn, None).await.is_err());
        assert_eq!(
            redis::cmd("DBSIZE")
                .query_async::<usize>(&mut conn)
                .await
                .unwrap(),
            48
        );
        assert!(
            !conn
                .exists::<_, bool>(format!("{SLOT_KEY_PREFIX}48"))
                .await
                .unwrap()
        );
    }

    #[tokio::test]
    async fn k8s_readiness_duplicate_static_lease_rejected() {
        let server = PrivateRedis::start();
        let mut conn = server.connection().await;
        let lease = claim(&conn, Some(48)).await.unwrap();
        let key = format!("{SLOT_KEY_PREFIX}48");
        let value: String = conn.get(&key).await.unwrap();
        assert_eq!(value, lease.token);
        assert!(Uuid::parse_str(value.strip_prefix("v2:").unwrap()).is_ok());
        assert!((1..=30_000).contains(&conn.pttl::<_, i64>(&key).await.unwrap()));
        let other = server.connection().await;
        assert!(claim(&other, Some(48)).await.is_err());
        assert_eq!(conn.get::<_, String>(&key).await.unwrap(), value);
        assert!(lease.renew(&mut conn).await.is_ok());
        let _: () = conn.set(&key, "different").await.unwrap();
        assert!(lease.renew(&mut conn).await.is_err());
        assert!(lease.with_active(|| ()).is_err());
    }

    #[tokio::test]
    async fn k8s_readiness_late_pexpire_poisons_fence() {
        let server = PrivateRedis::start();
        let mut conn = server.connection().await;
        let lease = claim(&conn, None).await.unwrap();
        let key = format!("{SLOT_KEY_PREFIX}{}", lease.id());
        let now = Clock::now();
        let old = now.deadline().unwrap();
        assert_eq!(old.mono.duration_since(now.mono), Duration::from_secs(25));
        assert_eq!(
            old.wall.duration_since(now.wall).unwrap(),
            Duration::from_secs(25)
        );
        let retry = Clock {
            mono: now.mono + Duration::from_secs(15),
            wall: now.wall + Duration::from_secs(15),
        };
        // Redis replies successfully but the result reaches the fence at expiry.
        assert!(
            refresh_owned_slot(&mut conn, &key, &lease.token, SLOT_TTL_MS)
                .await
                .unwrap()
        );
        let mut fence = Fence::Active(old);
        assert!(fence.confirm(retry, old).is_err());
        assert!(matches!(fence, Fence::Poisoned));
        assert!(fence.confirm(now, now).is_err());
        let mut short = Fence::Active(retry.deadline().unwrap());
        assert!(short.confirm(now, old).is_err());
        assert!(matches!(short, Fence::Poisoned));
        let mut valid = Fence::Active(old);
        valid.confirm(retry, retry).unwrap();
        assert!(matches!(valid,Fence::Active(end) if end.mono==retry.deadline().unwrap().mono));
        *lease.fence.lock().unwrap() = Fence::Active(Clock::now());
        assert!(lease.renew(&mut conn).await.is_err());
        assert!(
            lease
                .with_active(|| -> () { panic!("issued after expiry") })
                .is_err()
        );
        assert!(lease.renew(&mut conn).await.is_err());
    }

    #[tokio::test]
    async fn first_claim_wins_exclusive_slot() {
        let server = PrivateRedis::start();
        let conn = server.connection().await;
        let a = claim(&conn, None).await.expect("first claim").id();
        let b = claim(&conn, None).await.expect("second claim").id();
        assert_ne!(a, b);
        assert!(a <= DYNAMIC_WORKER_ID_MAX);
        assert!(b <= DYNAMIC_WORKER_ID_MAX);
    }

    #[tokio::test]
    async fn refresh_fails_for_stolen_token() {
        let server = PrivateRedis::start();
        let mut conn = server.connection().await;
        let key = format!("{SLOT_KEY_PREFIX}steal");
        let owner = "owner-token";
        let _: () = redis::cmd("SET")
            .arg(&key)
            .arg(owner)
            .arg("PX")
            .arg(5_000)
            .query_async(&mut conn)
            .await
            .unwrap();
        assert!(
            refresh_owned_slot(&mut conn, &key, owner, 5_000)
                .await
                .unwrap()
        );
        let _: () = conn.set(&key, "other-token").await.unwrap();
        assert!(
            !refresh_owned_slot(&mut conn, &key, owner, 5_000)
                .await
                .unwrap(),
            "stale owner must not renew a stolen slot"
        );
    }

    #[tokio::test]
    async fn expired_slot_can_be_reclaimed() {
        let server = PrivateRedis::start();
        let mut conn = server.connection().await;
        let key = format!("{SLOT_KEY_PREFIX}0");
        let _: () = redis::cmd("SET")
            .arg(&key)
            .arg("stale")
            .arg("PX")
            .arg(50)
            .query_async(&mut conn)
            .await
            .unwrap();
        sleep(Duration::from_millis(80)).await;
        let claimed = claim(&conn, None)
            .await
            .expect("expired slot is reclaimable")
            .id();
        assert_eq!(claimed, 0);
    }
}
