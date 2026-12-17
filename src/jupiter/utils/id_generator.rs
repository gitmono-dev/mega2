use std::sync::{Arc, OnceLock};

use idgenerator::{IdGeneratorOptions, IdInstance};

use crate::{common::errors::MegaError, jupiter::redis::snowflake_worker::WorkerLease};

/// Preserve the 6+8 layout (timestamp shift 14) for existing databases.
pub const WORKER_ID_BIT_LEN: u8 = 6;
pub const SEQ_BIT_LEN: u8 = 8;
pub const MAX_WORKER_ID: u32 = (1 << WORKER_ID_BIT_LEN) - 1;
pub const DYNAMIC_WORKER_ID_MIN: u32 = 0;
pub const DYNAMIC_WORKER_ID_MAX: u32 = 47;
pub const STATIC_WORKER_ID_MIN: u32 = DYNAMIC_WORKER_ID_MAX + 1;
pub const STATIC_WORKER_ID_MAX: u32 = MAX_WORKER_ID;
pub const ENV_WORKER_ID: &str = "MEGA_ID_GENERATOR_WORKER_ID";

/// Crate-legal Mega target layout. Not used while old 6+8 writers may still run.
pub const MEGA_TARGET_WORKER_ID_BIT_LEN: u8 = 8;
pub const MEGA_TARGET_SEQ_BIT_LEN: u8 = 8;

static ACTIVE: OnceLock<Arc<WorkerLease>> = OnceLock::new();

fn invalid_worker_id() -> MegaError {
    MegaError::Other("MEGA_ID_GENERATOR_WORKER_ID must be an integer in 48..=63".into())
}

pub(crate) fn requested_worker_id() -> Result<Option<u32>, MegaError> {
    match std::env::var(ENV_WORKER_ID) {
        Ok(value) => parse_worker_id(&value).map(Some),
        Err(std::env::VarError::NotPresent) => Ok(None),
        Err(_) => Err(invalid_worker_id()),
    }
}

fn parse_worker_id(value: &str) -> Result<u32, MegaError> {
    if !value.bytes().all(|b| b.is_ascii_digit()) {
        return Err(invalid_worker_id());
    }
    value
        .parse::<u32>()
        .ok()
        .filter(|id| (STATIC_WORKER_ID_MIN..=STATIC_WORKER_ID_MAX).contains(id))
        .ok_or_else(invalid_worker_id)
}

fn initialize(worker_id: u32) -> Result<(), MegaError> {
    let options = IdGeneratorOptions::new()
        .base_time(crate::jupiter::redis::snowflake_worker::EPOCH_MS as i64)
        .top_over_cost_count(900)
        .worker_id(worker_id)
        .worker_id_bit_len(WORKER_ID_BIT_LEN)
        .seq_bit_len(SEQ_BIT_LEN);
    IdInstance::init(options)
        .map_err(|_| MegaError::Other("Snowflake initialization failed".into()))
}

pub(crate) fn activate(lease: Arc<WorkerLease>) -> Result<(), MegaError> {
    static INIT: std::sync::Mutex<()> = std::sync::Mutex::new(());
    let _guard = INIT.lock().map_err(|_| unavailable())?;
    if ACTIVE.get().is_some() {
        return Err(MegaError::Other(
            "Snowflake worker already initialized".into(),
        ));
    }
    lease.with_active(|| initialize(lease.id()))??;
    ACTIVE.set(lease).map_err(|_| unavailable())
}

pub(crate) fn unavailable() -> MegaError {
    MegaError::Other("Snowflake worker lease unavailable".into())
}

pub(crate) fn active() -> Result<&'static WorkerLease, MegaError> {
    ACTIVE.get().map(Arc::as_ref).ok_or_else(unavailable)
}

fn refuse() -> ! {
    let code = active().map_or(1, WorkerLease::refusal_code);
    std::process::exit(code)
}

pub fn ensure_initialized() {
    #[cfg(test)]
    if ACTIVE.get().is_none() {
        static TEST_INIT: std::sync::Once = std::sync::Once::new();
        TEST_INIT.call_once(|| {
            if initialize(hash_worker_id("isolated-unit-test")).is_err() {
                refuse();
            }
        });
    }
    if (ACTIVE.get().is_some() || !cfg!(test))
        && active().and_then(|lease| lease.with_active(|| ())).is_err()
    {
        refuse();
    }
}

pub fn try_next_id() -> Result<i64, MegaError> {
    #[cfg(test)]
    if ACTIVE.get().is_none() {
        ensure_initialized();
        return Ok(IdInstance::next_id());
    }
    try_next_with(IdInstance::next_id)
}

fn try_next_with(next: impl FnMut() -> i64) -> Result<i64, MegaError> {
    let lease = active()?;
    lease.issue(next).inspect_err(|_| {
        lease.refusal_code();
    })
}

pub fn next_id_fenced() -> i64 {
    try_next_id().unwrap_or_else(|_| refuse())
}

#[cfg(test)]
fn hash_worker_id(identity: &str) -> u32 {
    let mut hash = 0x811c9dc5u32;
    for b in identity.bytes() {
        hash ^= u32::from(b);
        hash = hash.wrapping_mul(0x0100_0193);
    }
    STATIC_WORKER_ID_MIN + hash % (STATIC_WORKER_ID_MAX - STATIC_WORKER_ID_MIN + 1)
}

#[cfg(test)]
mod tests {
    use std::{
        process::Command,
        time::{Duration, Instant, SystemTime},
    };

    use super::*;
    use crate::jupiter::redis::snowflake_worker::{EPOCH_MS, tests as workers};

    #[tokio::test]
    async fn k8s_readiness_pause_across_next_id_discards_id() {
        #[cfg(unix)]
        if let Ok(address) = std::env::var("MEGA2_TEST_PAUSE_ISSUER") {
            let shutdown = workers::start_test_issuer(&address).await;
            assert!(try_next_id().is_ok());
            let result = try_next_with(|| {
                let candidate = IdInstance::next_id();
                // SAFETY: pause only this disposable child, while the issue lock is held.
                assert_eq!(unsafe { libc::raise(libc::SIGSTOP) }, 0);
                candidate
            });
            assert!(result.is_err());
            workers::assert_discarded();
            assert!(try_next_id().is_err());
            tokio::time::timeout(Duration::from_millis(500), shutdown.cancelled())
                .await
                .unwrap();
            std::fs::write("outcome", "generated=1 returned=0 poisoned cancelled").unwrap();
            std::thread::sleep(Duration::from_secs(3));
            panic!("watchdog did not exit");
        }
        workers::assert_post_issue_fence().await;
    }

    fn catch_up(last: i64) {
        let target = SystemTime::UNIX_EPOCH
            + Duration::from_millis(
                EPOCH_MS + (last as u64 >> (WORKER_ID_BIT_LEN + SEQ_BIT_LEN)) + 2,
            );
        if let Ok(delay) = target.duration_since(SystemTime::now()) {
            assert!(delay < Duration::from_secs(2));
            std::thread::sleep(delay);
        }
    }

    fn time_issuance(threads: usize, issue: fn() -> i64) -> u128 {
        const COUNT: usize = 100_000;
        let ready = std::sync::Barrier::new(threads + 1);
        let start = std::sync::Barrier::new(threads + 1);
        let done = std::sync::Barrier::new(threads + 1);
        let (duration, mut values) = std::thread::scope(|scope| {
            let workers: Vec<_> = (0..threads)
                .map(|_| {
                    scope.spawn(|| {
                        let mut ids = Vec::with_capacity(COUNT / threads + 1000);
                        for _ in 0..1000 {
                            ids.push(issue());
                        }
                        catch_up(*ids.last().unwrap());
                        ready.wait();
                        start.wait();
                        for _ in 0..COUNT / threads {
                            ids.push(issue());
                        }
                        done.wait();
                        ids
                    })
                })
                .collect();
            ready.wait();
            let timer = Instant::now();
            start.wait();
            done.wait();
            let elapsed = timer.elapsed();
            let values: Vec<_> = workers
                .into_iter()
                .flat_map(|w| w.join().unwrap())
                .collect();
            (elapsed, values)
        });
        values.sort_unstable();
        values.dedup();
        assert_eq!(values.len(), COUNT + threads * 1000);
        catch_up(*values.last().unwrap());
        duration.as_nanos()
    }

    #[tokio::test]
    async fn k8s_readiness_fence_cost() {
        const MODE: &str = "MEGA2_TEST_FENCE_MODE";
        const THREADS: &str = "MEGA2_TEST_FENCE_THREADS";
        if let Ok(mode) = std::env::var(MODE) {
            let threads = std::env::var(THREADS).unwrap().parse().unwrap();
            assert!(matches!(threads, 1 | 4));
            let elapsed = if mode == "raw" {
                initialize(0).unwrap();
                time_issuance(threads, IdInstance::next_id)
            } else {
                let _shutdown = workers::start_test_issuer(&mode).await;
                assert!(active().is_ok());
                time_issuance(threads, next_id_fenced)
            };
            std::fs::write("elapsed", elapsed.to_string()).unwrap();
            return;
        }

        let redis = workers::PrivateRedis::initialized().await;
        let home = tempfile::tempdir().unwrap();
        let sample = |threads: usize, fenced| {
            let result = Command::new(std::env::current_exe().unwrap())
                .args([std::thread::current().name().unwrap(), "--exact"])
                .current_dir(home.path())
                .env(
                    MODE,
                    if fenced {
                        redis.url.strip_prefix("redis://").unwrap()
                    } else {
                        "raw"
                    },
                )
                .env(THREADS, threads.to_string())
                .output()
                .unwrap();
            assert!(
                result.status.success()
                    && String::from_utf8_lossy(&result.stdout).contains("1 passed;")
            );
            let path = home.path().join("elapsed");
            let ns: i64 = std::fs::read_to_string(&path).unwrap().parse().unwrap();
            std::fs::remove_file(path).unwrap();
            ns
        };
        for threads in [1, 4] {
            let mut deltas = vec![];
            for round in 0..if cfg!(debug_assertions) { 1 } else { 7 } {
                let (raw, fenced) = if round % 2 == 0 {
                    (sample(threads, false), sample(threads, true))
                } else {
                    let fenced = sample(threads, true);
                    (sample(threads, false), fenced)
                };
                eprintln!(
                    "threads={threads} round={round} count=100000 raw_ns={raw} fenced_ns={fenced}"
                );
                deltas.push(fenced - raw);
            }
            if !cfg!(debug_assertions) {
                deltas.sort_unstable();
                eprintln!(
                    "threads={threads} median delta {:.2} ns/ID",
                    deltas[3] as f64 / 100_000.0
                );
                assert!(deltas[3] <= 100_000 * 1000);
            }
        }
    }

    #[tokio::test]
    async fn k8s_readiness_pre_issue_fence() {
        crate::jupiter::redis::snowflake_worker::tests::assert_pre_issue_fence().await;
    }

    #[test]
    fn env_in_range_wins() {
        for id in 48..=63 {
            assert_eq!(parse_worker_id(&id.to_string()).unwrap(), id);
        }
    }

    #[test]
    fn env_out_of_range_cannot_fall_through_to_claimed() {
        let too_big = (MAX_WORKER_ID + 1).to_string();
        assert!(parse_worker_id(&too_big).is_err());
    }

    #[test]
    fn env_invalid_cannot_fall_through_to_hash() {
        for input in ["abc", "", "+48", "-1", "49.0", " 60", "4294967296"] {
            assert!(parse_worker_id(input).is_err());
        }
    }

    #[test]
    fn missing_env_without_claim_only_hashes_in_isolated_tests() {
        assert!(active().is_err());
        let id = hash_worker_id("fixture-pod");
        assert!((STATIC_WORKER_ID_MIN..=MAX_WORKER_ID).contains(&id));
    }

    #[test]
    fn k8s_readiness_hash_worker_45tx8_is_61() {
        assert_eq!(hash_worker_id("mono-engine-5f6d8d7cc9-45tx8"), 61);
    }

    #[test]
    fn k8s_readiness_hash_worker_rknxw_is_50() {
        assert_eq!(hash_worker_id("mono-engine-5f6d8d7cc9-rknxw"), 50);
    }

    #[test]
    fn k8s_readiness_static_id_in_dynamic_range_rejected() {
        for id in DYNAMIC_WORKER_ID_MIN..=DYNAMIC_WORKER_ID_MAX {
            assert!(parse_worker_id(&id.to_string()).is_err());
        }
    }

    #[tokio::test]
    async fn k8s_readiness_standalone_cli_refuses_unleased_static_id() {
        use crate::{
            config::RedisConfig,
            jupiter::redis::{init_connection, snowflake_worker::tests::PrivateRedis},
        };
        let redis = PrivateRedis::start();
        let mut conn = init_connection(&RedisConfig {
            url: redis.url.clone(),
        })
        .await
        .unwrap();
        assert_eq!(
            redis::cmd("PING")
                .query_async::<String>(&mut conn)
                .await
                .unwrap(),
            "PONG"
        );
        assert_eq!(parse_worker_id("48").unwrap(), 48);
        assert!(active().is_err());
        assert_eq!(
            redis::cmd("DBSIZE")
                .query_async::<usize>(&mut conn)
                .await
                .unwrap(),
            0
        );
    }

    #[test]
    fn crate_budget_allows_mega_8_plus_8_target() {
        const {
            assert!(MEGA_TARGET_WORKER_ID_BIT_LEN + MEGA_TARGET_SEQ_BIT_LEN <= 22);
            assert!(MEGA_TARGET_WORKER_ID_BIT_LEN + MEGA_TARGET_SEQ_BIT_LEN == 16);
        };
    }

    #[test]
    fn retained_layout_is_6_plus_8() {
        const {
            assert!(WORKER_ID_BIT_LEN == 6);
            assert!(SEQ_BIT_LEN == 8);
            assert!(WORKER_ID_BIT_LEN + SEQ_BIT_LEN == 14);
            assert!(MAX_WORKER_ID == 63);
        };
    }

    #[test]
    fn hash_is_stable_and_in_range() {
        let a = hash_worker_id("mono-engine-5f6d8d7cc9-45tx8");
        let b = hash_worker_id("mono-engine-5f6d8d7cc9-rknxw");
        assert_eq!(a, hash_worker_id("mono-engine-5f6d8d7cc9-45tx8"));
        assert_ne!(a, b);
        assert!(a <= MAX_WORKER_ID);
        assert!(b <= MAX_WORKER_ID);
    }
}
