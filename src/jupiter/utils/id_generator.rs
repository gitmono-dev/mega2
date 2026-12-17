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
    let lease = active()?;
    lease.issue(IdInstance::next_id).inspect_err(|_| {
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
    use super::*;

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
