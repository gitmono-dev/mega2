use std::{
    sync::{Arc, Mutex, OnceLock, TryLockError},
    time::{Duration, Instant, SystemTime},
};

use redis::{Client, ConnectionAddr, aio::MultiplexedConnection};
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

    fn renewal_budget(self, deadline: Self) -> Duration {
        RENEW_LIMIT
            .min(deadline.mono.saturating_duration_since(self.mono))
            .min(deadline.wall.duration_since(self.wall).unwrap_or_default())
    }

    fn before(self, deadline: Self) -> bool {
        self.mono < deadline.mono && self.wall < deadline.wall
    }
}

enum Fence {
    Active(Clock),
    Poisoned,
    Closing { code: i32, deadline: Clock },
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

const HWM: &str = "mega2:snowflake:hwm:v2";
pub(crate) const EPOCH_MS: u64 = 1_582_136_402_000;
const SHIFT: u8 = id_generator::WORKER_ID_BIT_LEN + id_generator::SEQ_BIT_LEN;
const MAX_TICK: u64 = (i64::MAX >> SHIFT) as u64;
const MAX_ADVANCE: u64 = 1000;
const COST_LIMIT: u32 = 897;
const IO_TIMEOUT: Duration = Duration::from_secs(4);
const REFRESH: Duration = Duration::from_millis(SLOT_TTL_MS / 2);
// At the normal refresh point we have ten seconds of confirmed ownership left.
// Keep two seconds in reserve. A late wake-up can only shorten this budget.
const RENEW_LIMIT: Duration = VALID_FOR
    .saturating_sub(REFRESH)
    .saturating_sub(Duration::from_secs(2));

fn tick(wall: SystemTime) -> Result<u64, MegaError> {
    wall.duration_since(SystemTime::UNIX_EPOCH)
        .ok()
        .and_then(|elapsed| u64::try_from(elapsed.as_millis()).ok())
        .and_then(|ms| ms.checked_sub(EPOCH_MS))
        .filter(|ms| *ms <= MAX_TICK)
        .ok_or_else(unavailable)
}

#[derive(PartialEq, Eq)]
struct Domain {
    host: String,
    port: u16,
    db: i64,
}

fn domain(client: &Client) -> Result<Domain, MegaError> {
    let info = client.get_connection_info();
    let (host, port) = match info.addr() {
        ConnectionAddr::Tcp(host, port) | ConnectionAddr::TcpTls { host, port, .. } => {
            (host, *port)
        }
        _ => return Err(unavailable()),
    };
    Ok(Domain {
        host: host.to_ascii_lowercase(),
        port,
        db: info.redis_settings().db(),
    })
}

// One non-reconnecting socket per operation. Never run the script on a
// replacement socket using INFO from a previous server.
struct Session {
    conn: MultiplexedConnection,
    run_id: String,
    generation: String,
}

impl Session {
    async fn connect(client: &Client) -> Result<(MultiplexedConnection, String), MegaError> {
        Self::connect_with_budget(client, IO_TIMEOUT).await
    }

    async fn connect_with_budget(
        client: &Client,
        budget: Duration,
    ) -> Result<(MultiplexedConnection, String), MegaError> {
        // AOF always can exceed the driver's default 500 ms response timeout.
        // The caller caps the entire operation, including this handshake.
        let options = redis::AsyncConnectionConfig::new()
            .set_connection_timeout(Some(budget))
            .set_response_timeout(Some(budget));
        let mut conn = client
            .get_multiplexed_async_connection_with_config(&options)
            .await
            .map_err(|_| unavailable())?;
        let info = redis::cmd("INFO")
            .arg("server")
            .query_async::<String>(&mut conn)
            .await
            .map_err(|_| unavailable())?;
        let run_id = info
            .lines()
            .find_map(|line| line.strip_prefix("run_id:"))
            .filter(|id| id.len() == 40 && id.bytes().all(|b| b.is_ascii_hexdigit()))
            .ok_or_else(unavailable)?
            .to_owned();
        Ok((conn, run_id))
    }

    async fn open_for(client: &Client, db_id: Option<&str>) -> Result<Self, MegaError> {
        Self::open_with_budget(client, db_id, IO_TIMEOUT).await
    }

    async fn open_with_budget(
        client: &Client,
        db_id: Option<&str>,
        budget: Duration,
    ) -> Result<Self, MegaError> {
        let (mut conn, run_id) = Self::connect_with_budget(client, budget).await?;
        // Report a missing per-database marker even on an empty Redis.
        // The allocation script repeats both checks atomically with the claim.
        let mut metadata = redis::pipe();
        metadata.cmd("HGET").arg(HWM).arg("generation");
        if let Some(id) = db_id {
            metadata.cmd("GET").arg(marker(id));
        }
        let mut fields = metadata
            .query_async::<Vec<Option<String>>>(&mut conn)
            .await
            .map_err(|e| admission_error(db_id, e))?;
        if let Some(id) = db_id
            && fields.pop().flatten().as_deref() != Some("v2")
        {
            return Err(denied(id, "marker_missing"));
        }
        let generation = fields
            .pop()
            .flatten()
            .ok_or_else(|| db_id.map_or_else(unavailable, |id| denied(id, "metadata_missing")))?;
        if !Uuid::parse_str(&generation)
            .is_ok_and(|id| !id.is_nil() && id.to_string() == generation)
        {
            return Err(unavailable());
        }
        Ok(Self {
            conn,
            run_id,
            generation,
        })
    }

    fn command(&self, op: &str, token: &str) -> redis::Cmd {
        self.command_for(op, token, None)
    }

    fn command_for(&self, op: &str, token: &str, db_id: Option<&str>) -> redis::Cmd {
        let mut cmd = redis::cmd("EVAL");
        cmd.arg(ALLOCATE);
        if let Some(id) = db_id {
            cmd.arg(3).arg(HWM).arg(marker(id)).arg(binding(id));
        } else {
            cmd.arg(1).arg(HWM);
        }
        cmd.arg(&self.run_id)
            .arg(&self.generation)
            .arg(MAX_TICK)
            .arg(SLOT_KEY_PREFIX)
            .arg(op)
            .arg(token)
            .arg(SLOT_TTL_MS);
        cmd
    }
}

fn marker(id: &str) -> String {
    format!("mega2:snowflake:allocator_version:{id}")
}

fn binding(id: &str) -> String {
    format!("mega2:snowflake:generation:{id}")
}

pub(super) fn history_bound_required() -> MegaError {
    MegaError::Other("snowflake_history_bound_required".to_owned())
}

fn registration_command(run_id: &str, id: &str, generation: Uuid) -> redis::Cmd {
    let mut cmd = redis::cmd("EVAL");
    cmd.arg(REGISTER)
        .arg(3)
        .arg(HWM)
        .arg(marker(id))
        .arg(binding(id))
        .arg(run_id)
        .arg(generation.to_string())
        .arg(MAX_TICK)
        .arg(SLOT_KEY_PREFIX);
    cmd
}

pub(super) async fn restore_through(
    url: &str,
    id: &str,
    through: u64,
    clock: impl FnOnce() -> SystemTime,
) -> Result<Uuid, MegaError> {
    let client = registration_client(url, id)?;
    timeout(IO_TIMEOUT, async {
        let (mut conn, run_id) = Session::connect(&client).await?;
        if through > MAX_TICK || tick(clock())? <= through {
            return Err(MegaError::Other("snowflake_recovery_app_clock".to_owned()));
        }
        let generation: String = registration_command(&run_id, id, Uuid::new_v4())
            .arg("restore")
            .arg(through)
            .arg(EPOCH_MS)
            .query_async(&mut conn)
            .await
            .map_err(|err| match err.code() {
                Some("SNOWFLAKE_CLOCK") => {
                    MegaError::Other("snowflake_recovery_redis_clock".to_owned())
                }
                Some("SNOWFLAKE_BUSY") => MegaError::Other("snowflake_recovery_busy".to_owned()),
                Some("SNOWFLAKE_BOUND") => MegaError::Other("snowflake_recovery_bound".to_owned()),
                _ => unavailable(),
            })?;
        Uuid::parse_str(&generation).map_err(|_| unavailable())
    })
    .await
    .map_err(|_| unavailable())?
}

pub(super) async fn join_generation(
    url: &str,
    id: &str,
    through: u64,
    generation: Uuid,
) -> Result<Uuid, MegaError> {
    let client = registration_client(url, id)?;
    timeout(IO_TIMEOUT, async {
        let (mut conn, run_id) = Session::connect(&client).await?;
        let joined: String = registration_command(&run_id, id, generation)
            .arg("join")
            .arg(through)
            .query_async(&mut conn)
            .await
            .map_err(|err| match err.code() {
                Some("SNOWFLAKE_JOIN") => MegaError::Other("snowflake_join_rejected".to_owned()),
                _ => unavailable(),
            })?;
        if joined != generation.to_string() {
            return Err(unavailable());
        }
        Ok(generation)
    })
    .await
    .map_err(|_| unavailable())?
}

async fn registration(
    conn: &mut MultiplexedConnection,
    run_id: &str,
    id: &str,
    mode: &str,
) -> Result<String, MegaError> {
    let mut cmd = registration_command(run_id, id, Uuid::new_v4());
    cmd.arg(mode);
    timeout(IO_TIMEOUT, cmd.query_async(conn))
        .await
        .map_err(|_| unavailable())?
        .map_err(|e| match (mode, e.code()) {
            ("auto", _) => admission_error(Some(id), e),
            (_, Some("SNOWFLAKE_LEGACY")) => MegaError::Other(
                "legacy_lease: stop legacy writers and wait for their leases to expire".to_owned(),
            ),
            (_, Some("SNOWFLAKE_GENERATION" | "SNOWFLAKE_METADATA" | "WRONGTYPE")) => {
                history_bound_required()
            }
            _ => unavailable(),
        })
}

fn registration_client(url: &str, id: &str) -> Result<Client, MegaError> {
    if id.len() != 64
        || !id
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    {
        return Err(unavailable());
    }
    Client::open(url).map_err(|_| unavailable())
}

pub(super) async fn register_empty(
    url: &str,
    id: &str,
    confirm: Option<&sea_orm::DatabaseConnection>,
) -> Result<Uuid, MegaError> {
    let client = registration_client(url, id)?;
    let budget = if confirm.is_some() {
        IO_TIMEOUT * 5
    } else {
        IO_TIMEOUT
    };
    timeout(budget, register_with_client(&client, id, confirm))
        .await
        .map_err(|_| unavailable())?
}

async fn register_with_client(
    client: &Client,
    id: &str,
    confirm: Option<&sea_orm::DatabaseConnection>,
) -> Result<Uuid, MegaError> {
    let (mut conn, run_id) = timeout(IO_TIMEOUT, Session::connect(client))
        .await
        .map_err(|_| unavailable())??;
    let inspection;
    let mode = if let Some(db) = confirm {
        inspection = registration(&mut conn, &run_id, id, "inspect").await?;
        let Some(expected) = inspection.strip_prefix("unbound:") else {
            return Uuid::parse_str(&inspection).map_err(|_| history_bound_required());
        };
        if timeout(IO_TIMEOUT * 2, super::has_business_data(db))
            .await
            .map_err(|_| history_bound_required())?
            .map_err(|_| history_bound_required())?
        {
            return Err(history_bound_required());
        }
        expected
    } else {
        "auto"
    };
    let generation = registration(&mut conn, &run_id, id, mode).await?;
    Uuid::parse_str(&generation).map_err(|_| unavailable())
}

// Redis scripts do not roll back errors. Validate the whole domain before
// creating either the high-water hash or the database-specific binding.
const REGISTER: &str = r#"
local h, marker, binding = KEYS[1], KEYS[2], KEYS[3]
local run, generation, limit, prefix = ARGV[1], ARGV[2], tonumber(ARGV[3]), ARGV[4]
local function uuid(s)
    return s and #s == 36 and s ~= '00000000-0000-0000-0000-000000000000'
        and string.match(s, '^[a-f0-9]+%-[a-f0-9]+%-[a-f0-9]+%-[a-f0-9]+%-[a-f0-9]+$')
        and string.sub(s,9,9) == '-' and string.sub(s,14,14) == '-'
        and string.sub(s,19,19) == '-' and string.sub(s,24,24) == '-'
end
local function valid_tick(value)
    return value and #value <= 15 and string.match(value, '^%d+$') and tonumber(value) <= limit
end
if ARGV[5] == 'join' then
    local through = ARGV[6]
    if not uuid(generation) or not valid_tick(through) or redis.call('PTTL', h) ~= -1 or
        redis.call('HGET', h, 'run_id') ~= run or
        redis.call('HGET', h, 'generation') ~= generation or
        redis.call('HGET', h, 'join_generation') ~= generation or
        redis.call('HGET', h, 'recovery_through') ~= through then
        return redis.error_reply('SNOWFLAKE_JOIN rejected')
    end
    for i=0,63 do
        if redis.call('EXISTS', prefix..i) == 1 or redis.call('HGET', h, tostring(i)) ~= through then
            return redis.error_reply('SNOWFLAKE_JOIN rejected')
        end
    end
    redis.call('MSET', binding, generation, marker, 'v2')
    return generation
end
if ARGV[5] == 'restore' then
    local through = tonumber(ARGV[6])
    local now = redis.call('TIME')
    local tick = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000) - tonumber(ARGV[7])
    if not valid_tick(ARGV[6]) or tick <= through or tick > limit then
        return redis.error_reply('SNOWFLAKE_CLOCK rejected')
    end
    if not uuid(generation) or redis.call('HGET', h, 'generation') == generation then
        return redis.error_reply('SNOWFLAKE_GENERATION rejected')
    end
    local fields = {'run_id', run, 'generation', generation,
        'join_generation', generation, 'recovery_through', ARGV[6]}
    for i=0,63 do
        if redis.call('EXISTS', prefix..i) == 1 then
            return redis.error_reply('SNOWFLAKE_BUSY rejected')
        end
        local value = redis.call('HGET', h, tostring(i))
        if value and (not valid_tick(value) or tonumber(value) > through) then
            return redis.error_reply('SNOWFLAKE_BOUND rejected')
        end
        fields[#fields+1] = tostring(i)
        fields[#fields+1] = ARGV[6]
    end
    local persist = redis.call('PTTL', h) >= 0
    if not redis.acl_check_cmd('HSET', h, unpack(fields)) or
        (persist and not redis.acl_check_cmd('PERSIST', h)) or
        not redis.acl_check_cmd('MSET', binding, generation, marker, 'v2') then
        return redis.error_reply('SNOWFLAKE_ACCESS rejected')
    end
    redis.call('HSET', h, unpack(fields))
    if persist then redis.call('PERSIST', h) end
    redis.call('MSET', binding, generation, marker, 'v2')
    return generation
end
local existing = redis.call('EXISTS', h) == 1
local version, bound = redis.call('GET', marker), redis.call('GET', binding)
if existing then
    generation = redis.call('HGET', h, 'generation')
    if not uuid(generation) or redis.call('HGET', h, 'run_id') ~= run or redis.call('PTTL', h) ~= -1 then
        return redis.error_reply('SNOWFLAKE_GENERATION rejected')
    end
end
if version or bound then
    if not existing or version ~= 'v2' or bound ~= generation or
        redis.call('PTTL', marker) ~= -1 or redis.call('PTTL', binding) ~= -1 then
        return redis.error_reply('SNOWFLAKE_GENERATION rejected')
    end
end
local fields = {'run_id', run, 'generation', generation}
for i=0,63 do
    local owner = redis.call('GET', prefix..i)
    if owner then
        if string.sub(owner,1,3) ~= 'v2:' then
            return redis.error_reply('SNOWFLAKE_LEGACY rejected')
        end
        if not existing or not uuid(string.sub(owner,4)) or redis.call('PTTL', prefix..i) <= 0 then
            return redis.error_reply('SNOWFLAKE_GENERATION rejected')
        end
    end
    if existing then
        local value = redis.call('HGET', h, tostring(i))
        if not valid_tick(value) then
            return redis.error_reply('SNOWFLAKE_METADATA rejected')
        end
    else
        fields[#fields+1] = tostring(i)
        fields[#fields+1] = '0'
    end
end
local state = existing and generation or 'new'
if ARGV[5] == 'inspect' then
    if version then return generation end
    return 'unbound:'..state
end
if ARGV[5] ~= 'auto' and ARGV[5] ~= state then
    return redis.error_reply('SNOWFLAKE_GENERATION rejected')
end
if not existing then redis.call('HSET', h, unpack(fields)) end
if not version then redis.call('MSET', binding, generation, marker, 'v2') end
return generation
"#;

fn denied(id: &str, reason: &str) -> MegaError {
    let expected = marker(id);
    tracing::error!(snowflake_db_id = %id, reason = %reason, expected_key = %expected, "Snowflake admission denied");
    let action = match reason {
        "marker_missing" | "generation_mismatch" | "legacy_lease" => {
            "Verify service migrate --confirm-snowflake-cutover before starting writers"
        }
        _ => "Check Redis availability and allocator metadata before restarting writers",
    };
    MegaError::Other(format!(
        "Snowflake admission denied ({reason}), expected {expected}. {action}"
    ))
}

fn admission_error(id: Option<&str>, error: redis::RedisError) -> MegaError {
    match (id, error.code()) {
        (Some(id), Some("SNOWFLAKE_MARKER")) => denied(id, "marker_missing"),
        (Some(id), Some("SNOWFLAKE_LEGACY")) => denied(id, "legacy_lease"),
        (Some(id), Some("SNOWFLAKE_GENERATION")) => denied(id, "generation_mismatch"),
        (Some(id), _) => denied(id, "allocator_unavailable"),
        _ => unavailable(),
    }
}

// Pass all millisecond values as decimal strings. Lua numbers represent the
// full 49-bit range exactly, but implicit formatting may use scientific notation.
const ALLOCATE: &str = r#"
local h, limit, prefix, op, token = KEYS[1], tonumber(ARGV[3]), ARGV[4], ARGV[5], ARGV[6]
if KEYS[2] then
    if redis.call('GET',KEYS[2]) ~= 'v2' then return redis.error_reply('SNOWFLAKE_MARKER rejected') end
    if redis.call('GET',KEYS[3]) ~= ARGV[2] then return redis.error_reply('SNOWFLAKE_GENERATION rejected') end
end
if redis.call('HGET', h, 'run_id') ~= ARGV[1] or redis.call('HGET', h, 'generation') ~= ARGV[2] then
    return redis.error_reply('SNOWFLAKE_GENERATION rejected')
end
local slots = {}
for i=0,63 do
    if KEYS[2] then
        local owner = redis.call('GET',prefix..i)
        if owner and string.sub(owner,1,3) ~= 'v2:' then
            return redis.error_reply('SNOWFLAKE_LEGACY rejected')
        end
    end
    local v = redis.call('HGET', h, tostring(i))
    if not v or #v > 15 or not string.match(v, '^%d+$') or tonumber(v) > limit then
        return redis.error_reply('snowflake_metadata')
    end
    slots[i] = tonumber(v)
end
local id = tonumber(ARGV[8])
if op == 'claim' then
    local now, upper = tonumber(ARGV[10]), ARGV[11]
    if id == tonumber(ARGV[9]) and redis.call('EXISTS', prefix..id) == 1 then
        return {-2,0,0}
    end
    for i=id,tonumber(ARGV[9]) do
        if now > slots[i] and redis.call('SET', prefix..i, token, 'NX', 'PX', ARGV[7]) then
            redis.call('HSET', h, tostring(i), upper)
            redis.call('HDEL', h, 'join_generation')
            return {i,slots[i],tonumber(upper)}
        end
    end
    return {-1,0,0}
end
local key = prefix..id
if redis.call('GET', key) ~= token or redis.call('PTTL', key) <= 0 then
    return redis.error_reply('snowflake_owner')
end
if op == 'verify' then return slots[id] end
if slots[id] ~= tonumber(ARGV[9]) then return redis.error_reply('snowflake_window') end
local high = tonumber(ARGV[10])
if op == 'renew' and high >= slots[id] then
    redis.call('HSET', h, tostring(id), ARGV[10])
    return redis.call('PEXPIRE', key, ARGV[7])
end
if op == 'release' and high <= slots[id] then
    redis.call('HSET', h, tostring(id), ARGV[10])
    return redis.call('DEL', key)
end
return redis.error_reply('snowflake_invalid_operation')
"#;

struct State {
    fence: Fence,
    last_wall: SystemTime,
    lower: u64,
    upper: u64,
    last: Option<(u64, u8)>,
    cost: u32,
    wait_for_reset: bool,
    renewing: bool,
}

impl State {
    fn sample(&mut self, now: Clock) -> Result<u64, MegaError> {
        if !matches!(self.fence, Fence::Active(deadline) if now.before(deadline)) {
            if matches!(self.fence, Fence::Active(_)) {
                self.fence = Fence::Poisoned;
            }
            return Err(unavailable());
        }
        if now.wall >= self.last_wall
            && let Ok(ms) = tick(now.wall)
        {
            self.last_wall = now.wall;
            return Ok(ms);
        }
        self.fence = Fence::Poisoned;
        Err(unavailable())
    }

    fn high(&self) -> u64 {
        self.last.map_or(self.lower, |v| v.0)
    }

    fn issue(
        &mut self,
        worker: u32,
        clock: &mut impl FnMut() -> Clock,
        next: &mut impl FnMut() -> i64,
    ) -> Result<Option<i64>, MegaError> {
        let now = self.sample(clock())?;
        let previous = self.high();
        // A one-tick increment could be another borrowed millisecond even if
        // wall time caught up. Only a two-tick jump proves an internal reset.
        self.wait_for_reset |= self.cost >= COST_LIMIT || previous + 1 > now + 900;
        if self.wait_for_reset && now < previous + 2 {
            return Ok(None);
        }
        let id = next();
        let wall = self.sample(clock())?;
        let logical = (id >> SHIFT) as u64;
        let slot = (id >> id_generator::SEQ_BIT_LEN) as u32 & id_generator::MAX_WORKER_ID;
        let seq = id as u8;
        if slot != worker
            || seq < 5
            || logical <= self.lower
            || logical > self.upper
            || logical > wall + MAX_ADVANCE
            || self.last.is_some_and(|last| (logical, seq) <= last)
            || (self.wait_for_reset && logical < previous + 2)
        {
            self.fence = Fence::Poisoned;
            return Err(unavailable());
        }
        if self.last.is_some() {
            match logical - previous {
                0 => {}
                1 => self.cost += 1,
                _ => self.cost = 0,
            }
        }
        self.wait_for_reset = false;
        self.last = Some((logical, seq));
        Ok(Some(id))
    }
}

#[derive(Clone, Copy)]
enum Stop {
    Lost,
    Closing { code: i32, until: Instant },
}

pub(crate) struct WorkerLease {
    stop: OnceLock<Stop>,
    shutdowns: Mutex<Vec<CancellationToken>>,
    worker_id: u32,
    token: String,
    domain: Domain,
    generation: String,
    run_id: String,
    state: Mutex<State>,
    closing: CancellationToken,
    finished: CancellationToken,
}

impl WorkerLease {
    pub(crate) fn id(&self) -> u32 {
        self.worker_id
    }

    fn lock(&self) -> Result<std::sync::MutexGuard<'_, State>, MegaError> {
        self.state.lock().map_err(|_| unavailable())
    }

    fn register(&self, shutdown: &CancellationToken) -> Result<(), MegaError> {
        let mut tokens = self.shutdowns.lock().map_err(|_| unavailable())?;
        if self.stop.get().is_some() || shutdown.is_cancelled() {
            return Err(unavailable());
        }
        tokens.retain(|token| !token.is_cancelled());
        tokens.push(shutdown.clone());
        Ok(())
    }

    pub(crate) fn refusal_code(&self) -> i32 {
        match self.stop.get_or_init(|| Stop::Lost) {
            Stop::Closing { code, until } => {
                // Legacy producers exit the process on refusal. Let the independent
                // lease thread finish the release within the original budget.
                while !self.finished.is_cancelled() && Instant::now() < *until {
                    std::thread::sleep(Duration::from_millis(1));
                }
                *code
            }
            Stop::Lost => {
                if let Ok(mut tokens) = self.shutdowns.lock() {
                    let pending = std::mem::take(&mut *tokens);
                    drop(tokens);
                    for token in pending {
                        token.cancel();
                    }
                }
                1
            }
        }
    }

    // Never wait for Redis, the Tokio executor or the generator mutex here.
    fn supervise(&self, mut deadline: Clock) {
        loop {
            if self.stop.get().is_some() {
                break;
            }
            match self.state.try_lock() {
                Ok(mut state) => {
                    if state.sample(Clock::now()).is_err() {
                        break;
                    }
                    if let Fence::Active(current) = state.fence {
                        deadline = current;
                    }
                }
                Err(TryLockError::WouldBlock) if Clock::now().before(deadline) => {}
                Err(_) => break,
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        if matches!(self.stop.get_or_init(|| Stop::Lost), Stop::Closing { .. }) {
            return;
        }
        self.refusal_code();
        // Leave a short interval for cancellation and probe responses, inside the 5s margin.
        std::thread::sleep(Duration::from_millis(750));
        std::process::exit(1)
    }

    pub(crate) fn healthy(&self) -> bool {
        if self.stop.get().is_some() {
            return false;
        }
        match self.state.try_lock() {
            Ok(mut state) => state.sample(Clock::now()).is_ok(),
            Err(TryLockError::WouldBlock) => self.stop.get().is_none(),
            Err(_) => false,
        }
    }

    pub(crate) fn with_active<T>(&self, issue: impl FnOnce() -> T) -> Result<T, MegaError> {
        let mut state = self.lock()?;
        if self.stop.get().is_some() {
            return Err(unavailable());
        }
        state.sample(Clock::now())?;
        Ok(issue())
    }

    pub(crate) fn issue(&self, mut next: impl FnMut() -> i64) -> Result<i64, MegaError> {
        let start = Instant::now();
        loop {
            {
                let mut state = self.lock()?;
                if self.stop.get().is_some() {
                    return Err(unavailable());
                }
                if let Some(id) = state.issue(self.worker_id, &mut Clock::now, &mut next)? {
                    if self.stop.get().is_some() {
                        return Err(unavailable());
                    }
                    // The process can also be suspended during tuple validation.
                    state.sample(Clock::now())?;
                    return Ok(id);
                }
            }
            if start.elapsed() >= Duration::from_secs(2) {
                self.poison();
                return Err(unavailable());
            }
            std::thread::sleep(Duration::from_millis(1));
        }
    }

    pub(crate) fn poison(&self) {
        if let Ok(mut state) = self.lock()
            && matches!(state.fence, Fence::Active(_))
        {
            state.fence = Fence::Poisoned;
        }
    }

    async fn session(&self, client: &Client, budget: Duration) -> Result<Session, MegaError> {
        if self.domain != domain(client)? {
            return Err(unavailable());
        }
        let session = Session::open_with_budget(client, None, budget).await?;
        if self.generation != session.generation || self.run_id != session.run_id {
            return Err(unavailable());
        }
        Ok(session)
    }

    async fn verify(&self, client: &Client, db_id: Option<&str>) -> Result<(), MegaError> {
        let prior = self.lock()?.upper;
        let mut session = self.session(client, IO_TIMEOUT).await?;
        let high = session
            .command_for("verify", &self.token, db_id)
            .arg(self.id())
            .query_async::<u64>(&mut session.conn)
            .await
            .map_err(|err| admission_error(db_id, err))?;
        let mut state = self.lock()?;
        state.sample(Clock::now())?;
        if high < prior || (!state.renewing && high != prior && high != state.upper) {
            return Err(unavailable());
        }
        Ok(())
    }

    async fn renew_once(
        &self,
        client: &Client,
        budget: Duration,
        phase: &mut &'static str,
    ) -> Result<(), MegaError> {
        let mut session = self.session(client, budget).await?;
        *phase = "fence";
        let (attempt, upper, prior) = {
            let mut state = self.lock()?;
            let attempt = Clock::now();
            let now = state.sample(attempt)?;
            if state.renewing {
                return Err(unavailable());
            }
            state.renewing = true;
            (attempt, reserve_until(now)?, state.upper)
        };
        *phase = "renew";
        let ok = session
            .command("renew", &self.token)
            .arg(self.id())
            .arg(prior)
            .arg(upper)
            .query_async::<i32>(&mut session.conn)
            .await
            .map_err(|_| unavailable())?;
        if ok != 1 {
            return Err(unavailable());
        }
        *phase = "confirm";
        let mut state = self.lock()?;
        let reply = Clock::now();
        state.sample(reply)?;
        state.fence.confirm(attempt, reply)?;
        state.upper = upper;
        state.renewing = false;
        Ok(())
    }

    async fn renew(&self, client: &Client) -> Result<(), MegaError> {
        let (start, budget) = {
            let mut state = self.lock()?;
            let now = Clock::now();
            state.sample(now)?;
            let Fence::Active(deadline) = state.fence else {
                return Err(unavailable());
            };
            (now.mono, now.renewal_budget(deadline))
        };
        // One budget covers the handshake, metadata and a single EVAL. Never
        // retry an ambiguous write or extend the fence before confirmation.
        let mut phase = "session";
        let result = tokio::time::timeout_at(
            (start + budget).into(),
            self.renew_once(client, budget, &mut phase),
        )
        .await;
        let elapsed = start.elapsed();
        if matches!(result, Ok(Ok(()))) {
            if elapsed >= IO_TIMEOUT {
                tracing::warn!(
                    worker_id = self.id(),
                    elapsed_ms = elapsed.as_millis() as u64,
                    budget_ms = budget.as_millis() as u64,
                    "Snowflake renewal delayed"
                );
            }
            return Ok(());
        }
        self.poison();
        if !self.closing.is_cancelled() {
            tracing::error!(
                worker_id = self.id(),
                phase,
                elapsed_ms = elapsed.as_millis() as u64,
                budget_ms = budget.as_millis() as u64,
                timed_out = result.is_err(),
                "Snowflake worker lease lost"
            );
        }
        Err(unavailable())
    }

    fn close(&self, code: i32) -> Result<(), MegaError> {
        self.close_locked(
            &mut *self.lock()?,
            code,
            Instant::now() + Duration::from_secs(1),
        )
    }

    fn close_locked(&self, state: &mut State, code: i32, until: Instant) -> Result<(), MegaError> {
        if let Fence::Active(deadline) = state.fence {
            state.sample(Clock::now())?;
            self.stop
                .set(Stop::Closing { code, until })
                .map_err(|_| unavailable())?;
            state.fence = Fence::Closing { code, deadline };
            self.closing.cancel();
        }
        if matches!(state.fence, Fence::Closing { .. }) {
            Ok(())
        } else {
            Err(unavailable())
        }
    }

    async fn release(&self, client: &Client) -> Result<(), MegaError> {
        let mut session = self.session(client, IO_TIMEOUT).await?;
        let (prior, high) = loop {
            {
                let mut state = self.lock()?;
                let Fence::Closing { deadline, .. } = state.fence else {
                    return Err(unavailable());
                };
                let now = Clock::now();
                // An outstanding renewal may have extended the window remotely.
                if state.renewing || !now.before(deadline) || now.wall < state.last_wall {
                    return Err(unavailable());
                }
                state.last_wall = now.wall;
                if tick(now.wall)? > state.high() {
                    break (state.upper, state.high());
                }
            }
            sleep(Duration::from_millis(1)).await;
        };
        let deleted = session
            .command("release", &self.token)
            .arg(self.id())
            .arg(prior)
            .arg(high)
            .query_async::<i32>(&mut session.conn)
            .await
            .map_err(|_| unavailable())?;
        if deleted != 1 {
            return Err(unavailable());
        }
        Ok(())
    }
}

fn reserve_until(now: u64) -> Result<u64, MegaError> {
    let high = now + SLOT_TTL_MS + MAX_ADVANCE;
    if high > MAX_TICK {
        Err(unavailable())
    } else {
        Ok(high)
    }
}

#[cfg(test)]
async fn claim(client: &Client, requested: Option<u32>) -> Result<Arc<WorkerLease>, MegaError> {
    claim_for(client, requested, None).await
}

async fn claim_for(
    client: &Client,
    requested: Option<u32>,
    db_id: Option<&str>,
) -> Result<Arc<WorkerLease>, MegaError> {
    let budget = if requested.is_some() {
        Duration::from_secs(1)
    } else {
        IO_TIMEOUT
    };
    timeout(budget, claim_in_domain(client, requested, db_id))
        .await
        .map_err(|_| {
            MegaError::Other("No available Snowflake worker slot within admission deadline".into())
        })?
}

async fn claim_in_domain(
    client: &Client,
    requested: Option<u32>,
    db_id: Option<&str>,
) -> Result<Arc<WorkerLease>, MegaError> {
    let domain = domain(client)?;
    let (first, last) = match requested {
        None => (DYNAMIC_WORKER_ID_MIN, DYNAMIC_WORKER_ID_MAX),
        Some(id @ STATIC_WORKER_ID_MIN..=STATIC_WORKER_ID_MAX) => (id, id),
        _ => return Err(unavailable()),
    };
    let token = format!("v2:{}", Uuid::new_v4());
    let mut session = Session::open_for(client, db_id).await?;
    loop {
        let attempt = Clock::now();
        let now = tick(attempt.wall)?;
        let upper = reserve_until(now)?;
        let (id, lower, confirmed) = session
            .command_for("claim", &token, db_id)
            .arg(first)
            .arg(last)
            .arg(now)
            .arg(upper)
            .query_async::<(i32, u64, u64)>(&mut session.conn)
            .await
            .map_err(|err| admission_error(db_id, err))?;
        let deadline = attempt.deadline()?;
        let reply = Clock::now();
        if !reply.before(deadline) || reply.wall < attempt.wall {
            return Err(unavailable());
        }
        if id >= 0 {
            let worker_id = id as u32;
            if !(first..=last).contains(&worker_id) || lower >= now || confirmed != upper {
                return Err(unavailable());
            }
            return Ok(Arc::new(WorkerLease {
                stop: OnceLock::new(),
                shutdowns: Mutex::new(Vec::new()),
                worker_id,
                token,
                domain,
                generation: session.generation,
                run_id: session.run_id,
                state: Mutex::new(State {
                    fence: Fence::Active(deadline),
                    last_wall: reply.wall,
                    lower,
                    upper,
                    last: None,
                    cost: 0,
                    wait_for_reset: false,
                    renewing: false,
                }),
                closing: CancellationToken::new(),
                finished: CancellationToken::new(),
            }));
        }
        if id == -2 {
            return Err(MegaError::Other(
                "No available Snowflake worker slot: fixed ID occupied".into(),
            ));
        }
        if requested.is_none() {
            return Err(MegaError::Other(
                "No available Snowflake worker slot".into(),
            ));
        }
        sleep(Duration::from_millis(10)).await;
        let next = Session::open_for(client, db_id).await?;
        if session.run_id != next.run_id || session.generation != next.generation {
            return Err(unavailable());
        }
        session = next;
    }
}

struct Refresher(Arc<WorkerLease>);

impl Drop for Refresher {
    fn drop(&mut self) {
        self.0.poison();
        self.0.finished.cancel();
    }
}

impl Refresher {
    async fn run(self, client: Client) {
        let lease = &self.0;
        loop {
            let refresh_at = match lease.lock().as_deref().map(|s| &s.fence) {
                Ok(Fence::Active(deadline)) => deadline.mono - (VALID_FOR - REFRESH),
                Ok(Fence::Closing { .. }) => break,
                _ => return,
            };
            tokio::select! {
                biased;
                _ = lease.closing.cancelled() => break,
                _ = tokio::time::sleep_until(refresh_at.into()) => {}
            }
            if lease.renew(&client).await.is_err() {
                return;
            }
        }
        let Some(Stop::Closing { until, .. }) = lease.stop.get() else {
            return;
        };
        if !matches!(
            tokio::time::timeout_at((*until).into(), lease.release(&client)).await,
            Ok(Ok(()))
        ) {
            tracing::warn!(worker_id = lease.id(), "Snowflake reservation retained");
        }
    }
}

pub(super) async fn start(
    url: &str,
    id: &str,
    shutdown: &CancellationToken,
) -> Result<(), MegaError> {
    let client = Client::open(url).map_err(|_| unavailable())?;
    let requested = id_generator::requested_worker_id()?;
    start_worker_for(client, requested, shutdown, Some(id.to_owned())).await?;
    tracing::info!(snowflake_db_id = %id, "Snowflake admission granted");
    Ok(())
}

#[cfg(test)]
async fn start_worker(
    client: Client,
    requested: Option<u32>,
    shutdown: &CancellationToken,
) -> Result<(), MegaError> {
    start_worker_for(client, requested, shutdown, None).await
}

static INIT: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
static COMMAND_EXIT: OnceLock<(i32, Instant)> = OnceLock::new();

async fn start_worker_for(
    client: Client,
    requested: Option<u32>,
    shutdown: &CancellationToken,
    db_id: Option<String>,
) -> Result<(), MegaError> {
    let guard = INIT.lock().await;
    if shutdown.is_cancelled() || COMMAND_EXIT.get().is_some() {
        return Err(unavailable());
    }
    if let Ok(lease) = id_generator::active() {
        if requested.is_some_and(|id| id != lease.id())
            || requested.is_none() && lease.id() > DYNAMIC_WORKER_ID_MAX
        {
            return Err(unavailable());
        }
        if domain(&client)? != lease.domain {
            return Err(unavailable());
        }
        if let Err(error) = timeout(IO_TIMEOUT, lease.verify(&client, db_id.as_deref()))
            .await
            .unwrap_or_else(|_| Err(unavailable()))
        {
            lease.poison();
            return Err(error);
        }
        return lease.register(shutdown);
    }
    let (send, ready) = tokio::sync::oneshot::channel();
    let shutdown = shutdown.clone();
    std::thread::Builder::new()
        .name("snowflake-lease".into())
        .spawn(move || {
            let init = || {
                let runtime = tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                    .map_err(|_| unavailable())?;
                let lease = runtime.block_on(claim_for(&client, requested, db_id.as_deref()))?;
                // Cancellation can win after Redis has granted the slot, before
                // publication. Keep INIT until this private lease is retired.
                if send.is_closed() || lease.register(&shutdown).is_err() {
                    lease.close(1)?;
                    runtime.block_on(Refresher(lease).run(client.clone()));
                    return Err(unavailable());
                }
                id_generator::activate(lease.clone())?;
                let monitor = lease.clone();
                let Fence::Active(deadline) = lease.lock()?.fence else {
                    return Err(unavailable());
                };
                std::thread::Builder::new()
                    .name("snowflake-watchdog".into())
                    .spawn(move || monitor.supervise(deadline))
                    .map_err(|_| {
                        lease.poison();
                        unavailable()
                    })?;
                tracing::info!(worker_id = lease.id(), "Snowflake worker lease acquired");
                Ok((runtime, Refresher(lease)))
            };
            let result = init();
            drop(guard);
            match result {
                Ok((rt, worker)) => {
                    let _ = send.send(Ok(()));
                    rt.block_on(worker.run(client));
                }
                Err(err) => {
                    let _ = send.send(Err(err));
                }
            }
        })
        .map_err(|_| unavailable())?;
    ready.await.map_err(|_| unavailable())?
}

/// Called outside the command and signal runtimes. The first exit request
/// owns the budget even if a signal races the end of the command.
pub(crate) fn close_command_worker(code: i32) -> i32 {
    if INIT.try_lock().is_ok() && id_generator::active().is_err() {
        return code;
    }
    let &(code, limit) =
        COMMAND_EXIT.get_or_init(|| (code, Instant::now() + Duration::from_secs(1)));
    while id_generator::active().is_err() && INIT.try_lock().is_err() && Instant::now() < limit {
        std::thread::sleep(Duration::from_millis(1));
    }
    let Ok(lease) = id_generator::active() else {
        return code;
    };
    loop {
        if let Some(result) = lease.poll_close(code, limit) {
            return result;
        }
        std::thread::sleep(Duration::from_millis(1));
    }
}

pub async fn close_process_worker(code: i32) -> i32 {
    let Ok(lease) = id_generator::active() else {
        return code;
    };
    let limit = Instant::now() + Duration::from_secs(1);
    loop {
        if let Some(result) = lease.poll_close(code, limit) {
            return result;
        }
        sleep(Duration::from_millis(1)).await;
    }
}

impl WorkerLease {
    fn poll_close(&self, code: i32, limit: Instant) -> Option<i32> {
        if self.stop.get().is_none() {
            match self.state.try_lock() {
                Ok(mut state) => {
                    if self.close_locked(&mut state, code, limit).is_err() {
                        drop(state);
                        return Some(self.refusal_code());
                    }
                }
                Err(TryLockError::WouldBlock) if Instant::now() < limit => return None,
                Err(_) => return Some(self.refusal_code()),
            }
        }
        match self.stop.get() {
            Some(Stop::Closing { code, until }) => {
                (self.finished.is_cancelled() || Instant::now() >= *until).then_some(*code)
            }
            _ => Some(self.refusal_code()),
        }
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use std::process::Command;

    use redis::{AsyncCommands, aio::ConnectionManager};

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
            server.refresh_address();
            server
        }

        fn refresh_address(&mut self) {
            let port = Command::new("docker")
                .args(["port", &self.id, "6379/tcp"])
                .output()
                .unwrap();
            assert!(port.status.success());
            let addr = String::from_utf8(port.stdout).unwrap();
            let addr = addr.trim().parse::<std::net::SocketAddr>().unwrap();
            assert!(addr.ip().is_loopback());
            self.url = format!("redis://{addr}");
            let client = redis::Client::open(self.url.as_str()).unwrap();
            for _ in 0..200 {
                if let Ok(mut conn) = client.get_connection_with_timeout(Duration::from_millis(250))
                    && matches!(
                        redis::cmd("PING").query::<String>(&mut conn).as_deref(),
                        Ok("PONG")
                    )
                {
                    return;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            panic!("private Redis never answered PONG")
        }

        fn client(&self) -> Client {
            Client::open(self.url.as_str()).unwrap()
        }

        pub(crate) async fn initialized() -> Self {
            let server = Self::start();
            server.initialize().await;
            server
        }

        async fn initialize(&self) {
            let mut conn = self.connection().await;
            let info: String = redis::cmd("INFO")
                .arg("server")
                .query_async(&mut conn)
                .await
                .unwrap();
            let run_id = info
                .lines()
                .find_map(|s| s.strip_prefix("run_id:"))
                .unwrap();
            let mut cmd = redis::cmd("HSET");
            cmd.arg(HWM)
                .arg("run_id")
                .arg(run_id)
                .arg("generation")
                .arg(Uuid::new_v4().to_string());
            for id in 0..64 {
                cmd.arg(id).arg(0);
            }
            assert_eq!(cmd.query_async::<usize>(&mut conn).await.unwrap(), 66);
        }

        async fn connection(&self) -> ConnectionManager {
            let client = redis::Client::open(self.url.as_str()).unwrap();
            let options = redis::aio::ConnectionManagerConfig::new()
                .set_connection_timeout(Some(IO_TIMEOUT))
                .set_response_timeout(Some(IO_TIMEOUT));
            ConnectionManager::new_with_config(client, options)
                .await
                .unwrap()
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

    fn empty_context() -> crate::jupiter::redis::DbSnowflakeContext {
        crate::jupiter::redis::DbSnowflakeContext {
            id: "a".repeat(64),
            was_fresh_before_migrate: true,
            auto_migrate: true,
        }
    }

    async fn domain_fields(
        conn: &mut ConnectionManager,
    ) -> std::collections::BTreeMap<String, String> {
        conn.hgetall(HWM).await.unwrap()
    }

    impl PrivateRedis {
        fn config(&self) -> crate::config::RedisConfig {
            crate::config::RedisConfig {
                url: self.url.clone(),
            }
        }
    }

    async fn assert_restore_denied(
        server: &PrivateRedis,
        through: u64,
        clock: impl FnOnce() -> SystemTime,
        reason: &str,
    ) {
        let mut conn = server.connection().await;
        let id = empty_context().id;
        let keys = [binding(&id), marker(&id)];
        let before = domain_fields(&mut conn).await;
        let old: Vec<Option<String>> = conn.mget(&keys).await.unwrap();
        let err = restore_through(&server.url, &id, through, clock)
            .await
            .unwrap_err();
        assert!(err.to_string().contains(reason), "{err}");
        assert_eq!(domain_fields(&mut conn).await, before);
        assert_eq!(
            conn.mget::<_, Vec<Option<String>>>(&keys).await.unwrap(),
            old
        );
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_restore_app_clock() {
        let server = PrivateRedis::start();
        let clock = || SystemTime::UNIX_EPOCH + Duration::from_millis(EPOCH_MS + 42);
        for bound in [42, 43, u64::MAX] {
            assert_restore_denied(&server, bound, clock, "snowflake_recovery_app_clock").await;
        }
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_restore_redis_clock() {
        let server = PrivateRedis::initialized().await;
        let (seconds, _): (u64, u64) = redis::cmd("TIME")
            .query_async(&mut server.connection().await)
            .await
            .unwrap();
        let future = (seconds + 60) * 1000;
        assert_restore_denied(
            &server,
            future - EPOCH_MS,
            || SystemTime::UNIX_EPOCH + Duration::from_millis(future + 1),
            "snowflake_recovery_redis_clock",
        )
        .await;
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_restore_reserved() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let _: () = conn.hset(HWM, 63, 9001).await.unwrap();
        assert_restore_denied(&server, 9000, SystemTime::now, "snowflake_recovery_bound").await;
        empty_context()
            .restore_through(&server.config(), 9001)
            .await
            .unwrap();
        assert_eq!(conn.hget::<_, _, u64>(HWM, 63).await.unwrap(), 9001);
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_restore_busy() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        for (slot, owner) in [
            (63, format!("v2:{}", Uuid::new_v4())),
            (0, "legacy".to_owned()),
        ] {
            let key = format!("{SLOT_KEY_PREFIX}{slot}");
            let _: () = conn.pset_ex(&key, &owner, SLOT_TTL_MS).await.unwrap();
            assert_restore_denied(&server, 500, SystemTime::now, "snowflake_recovery_busy").await;
            assert_eq!(conn.get::<_, String>(&key).await.unwrap(), owner);
            let _: () = conn.del(&key).await.unwrap();
        }
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_restore_slots() {
        let server = PrivateRedis::start();
        let mut conn = server.connection().await;
        let through = tick(SystemTime::now()).unwrap() - 60_000;
        let db = empty_context();
        let next = db.restore_through(&server.config(), through).await.unwrap();
        let fields = domain_fields(&mut conn).await;
        for i in 0..64 {
            assert_eq!(fields[&i.to_string()], through.to_string());
        }
        let (_, run_id) = Session::connect(&server.client()).await.unwrap();
        assert_eq!(fields["run_id"], run_id);
        assert_eq!(fields["generation"], next.to_string());
        for key in [HWM.to_owned(), marker(&db.id), binding(&db.id)] {
            assert_eq!(conn.pttl::<_, i64>(key).await.unwrap(), -1);
        }
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_restore_rotate() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let before = domain_fields(&mut conn).await;
        let _: () = conn.hset(HWM, "run_id", "old").await.unwrap();
        let _: () = conn.hdel(HWM, "27").await.unwrap();
        let _: () = conn.expire(HWM, 600).await.unwrap();
        let db = empty_context();
        let new = db.restore_through(&server.config(), 300).await.unwrap();
        assert!(!new.is_nil());
        assert_ne!(new.to_string(), before["generation"]);
        assert_eq!(domain_fields(&mut conn).await["27"], "300");
        assert_eq!(conn.pttl::<_, i64>(HWM).await.unwrap(), -1);
        assert_eq!(db.register_empty(&server.url).await.unwrap(), new);
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_restore_binding() {
        let server = PrivateRedis::start();
        let db = empty_context();
        let peer = crate::jupiter::redis::DbSnowflakeContext {
            id: "b".repeat(64),
            ..empty_context()
        };
        let old = peer.register_empty(&server.url).await.unwrap();
        let next = db.restore_through(&server.config(), 500).await.unwrap();
        let mut conn = server.connection().await;
        assert_ne!(old, next);
        assert_eq!(conn.get::<_, String>(marker(&db.id)).await.unwrap(), "v2");
        assert_eq!(
            conn.get::<_, String>(binding(&db.id)).await.unwrap(),
            next.to_string()
        );
        assert_eq!(
            conn.get::<_, String>(binding(&peer.id)).await.unwrap(),
            old.to_string()
        );
        assert!(peer.register_empty(&server.url).await.is_err());
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_restore_unchanged() {
        let server = PrivateRedis::start();
        empty_context().register_empty(&server.url).await.unwrap();
        let mut conn = server.connection().await;
        let _: () = conn.hset(HWM, 62, "malformed").await.unwrap();
        assert_restore_denied(&server, 700, SystemTime::now, "snowflake_recovery_bound").await;
    }

    struct Recovery {
        server: PrivateRedis,
        conn: ConnectionManager,
        generation: Uuid,
        peer: crate::jupiter::redis::DbSnowflakeContext,
    }

    impl Recovery {
        const THROUGH: u64 = 52_123;

        async fn new() -> Self {
            let server = PrivateRedis::start();
            let conn = server.connection().await;
            let peer = crate::jupiter::redis::DbSnowflakeContext {
                id: "b".repeat(64),
                ..empty_context()
            };
            let previous = peer.register_empty(&server.url).await.unwrap();
            let generation = empty_context()
                .restore_through(&server.config(), Self::THROUGH)
                .await
                .unwrap();
            assert_ne!(previous, generation);
            Self {
                server,
                conn,
                generation,
                peer,
            }
        }

        async fn bindings(&mut self) -> Vec<String> {
            let owner = empty_context().id;
            self.conn
                .mget(&[
                    marker(&owner),
                    binding(&owner),
                    marker(&self.peer.id),
                    binding(&self.peer.id),
                ])
                .await
                .unwrap()
        }

        async fn denied(&mut self, through: u64, generation: Uuid) {
            let before = domain_fields(&mut self.conn).await;
            let bindings = self.bindings().await;
            let error = self
                .peer
                .join_generation(&self.server.config(), through, generation)
                .await
                .unwrap_err();
            assert!(error.to_string().contains("snowflake_join_rejected"));
            assert_eq!(domain_fields(&mut self.conn).await, before);
            assert_eq!(self.bindings().await, bindings);
        }
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_join_open() {
        let mut case = Recovery::new().await;
        let fields = domain_fields(&mut case.conn).await;
        assert_eq!(fields["generation"], case.generation.to_string());
        assert_eq!(fields["join_generation"], fields["generation"]);
        assert_eq!(case.conn.pttl::<_, i64>(HWM).await.unwrap(), -1);
        let _: () = case.conn.expire(HWM, 600).await.unwrap();
        case.denied(Recovery::THROUGH, case.generation).await;
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_join_record() {
        let mut case = Recovery::new().await;
        let fields = domain_fields(&mut case.conn).await;
        assert_eq!(fields["recovery_through"], Recovery::THROUGH.to_string());
        for i in 0..64 {
            assert_eq!(fields[&i.to_string()], fields["recovery_through"]);
        }
        let client = case.server.client();
        let lease = claim_for(&client, None, Some(&empty_context().id))
            .await
            .unwrap();
        lease.close(0).unwrap();
        lease.release(&client).await.unwrap();
        let after = domain_fields(&mut case.conn).await;
        assert!(!after.contains_key("join_generation"));
        assert_eq!(after["recovery_through"], fields["recovery_through"]);
        case.denied(Recovery::THROUGH, case.generation).await;
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_join_generation() {
        let mut case = Recovery::new().await;
        let other = Uuid::new_v4();
        case.denied(Recovery::THROUGH, other).await;
        let _: () = case
            .conn
            .hset(HWM, "join_generation", other.to_string())
            .await
            .unwrap();
        case.denied(Recovery::THROUGH, case.generation).await;
        case.denied(Recovery::THROUGH, other).await;
        let _: () = case.conn.hdel(HWM, "join_generation").await.unwrap();
        case.denied(Recovery::THROUGH, case.generation).await;
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_join_bound() {
        let mut case = Recovery::new().await;
        for through in [Recovery::THROUGH - 1, Recovery::THROUGH + 1, u64::MAX] {
            case.denied(through, case.generation).await;
        }
        let _: () = case
            .conn
            .hset(HWM, "recovery_through", Recovery::THROUGH + 1)
            .await
            .unwrap();
        case.denied(Recovery::THROUGH, case.generation).await;
        let _: () = case.conn.hdel(HWM, "recovery_through").await.unwrap();
        case.denied(Recovery::THROUGH, case.generation).await;
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_join_leases() {
        let mut case = Recovery::new().await;
        let slot = format!("{SLOT_KEY_PREFIX}63");
        let owner = format!("v2:{}", Uuid::new_v4());
        let _: () = case.conn.pset_ex(&slot, &owner, SLOT_TTL_MS).await.unwrap();
        case.denied(Recovery::THROUGH, case.generation).await;
        assert_eq!(case.conn.get::<_, String>(&slot).await.unwrap(), owner);
        let _: () = case.conn.set(&slot, "legacy").await.unwrap();
        case.denied(Recovery::THROUGH, case.generation).await;
        assert_eq!(case.conn.get::<_, String>(&slot).await.unwrap(), "legacy");
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_join_extended() {
        let mut case = Recovery::new().await;
        for value in ["52124", "52122", "malformed"] {
            let _: () = case.conn.hset(HWM, 63, value).await.unwrap();
            case.denied(Recovery::THROUGH, case.generation).await;
        }
        let _: () = case.conn.hdel(HWM, "63").await.unwrap();
        case.denied(Recovery::THROUGH, case.generation).await;
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_join_shared() {
        let mut case = Recovery::new().await;
        let fields = domain_fields(&mut case.conn).await;
        let mut expected = case.bindings().await;
        assert_ne!(expected[3], case.generation.to_string());
        expected[3] = case.generation.to_string();
        for _ in 0..2 {
            let joined = case
                .peer
                .join_generation(&case.server.config(), Recovery::THROUGH, case.generation)
                .await
                .unwrap();
            assert_eq!(joined, case.generation);
            assert_eq!(case.bindings().await, expected);
            assert_eq!(domain_fields(&mut case.conn).await, fields);
        }
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_join_instance() {
        let mut case = Recovery::new().await;
        let _: () = case.conn.hset(HWM, "run_id", "0".repeat(40)).await.unwrap();
        case.denied(Recovery::THROUGH, case.generation).await;
    }

    struct Cutover {
        db: sea_orm::DatabaseConnection,
        config: crate::config::RedisConfig,
        conn: ConnectionManager,
        server: PrivateRedis,
    }

    impl Cutover {
        async fn new() -> Self {
            let dir = tempfile::tempdir().unwrap();
            let db = crate::jupiter::tests::migrated_trace_test_db(dir.path()).await;
            let server = PrivateRedis::start();
            let config = crate::config::RedisConfig {
                url: server.url.clone(),
            };
            Self {
                db,
                config,
                conn: server.connection().await,
                server,
            }
        }

        async fn confirm(&self) -> Result<Uuid, MegaError> {
            empty_context()
                .confirm_cutover(&self.db, &self.config)
                .await
        }

        async fn execute(&self, sql: &'static str) {
            sea_orm::sqlx::query(sql)
                .execute(self.db.get_postgres_connection_pool())
                .await
                .unwrap();
        }

        async fn add_repo(&self) {
            self.execute(
                "INSERT INTO git_repo (id, repo_path, repo_name, created_at, updated_at)
                VALUES (1, '/x', 'x', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            )
            .await;
        }

        async fn requires_history(&self) {
            let error = self.confirm().await.unwrap_err();
            assert!(
                error
                    .to_string()
                    .contains("snowflake_history_bound_required"),
                "{error}"
            );
        }

        async fn assert_unbound(&mut self) {
            let db = empty_context();
            assert!(!self.conn.exists::<_, bool>(marker(&db.id)).await.unwrap());
            assert!(!self.conn.exists::<_, bool>(binding(&db.id)).await.unwrap());
        }
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_confirm_empty() {
        let mut case = Cutover::new().await;
        let tables: Vec<String> = sea_orm::sqlx::query_scalar(
            "SELECT tablename::text FROM pg_catalog.pg_tables WHERE schemaname = current_schema()",
        )
        .fetch_all(case.db.get_postgres_connection_pool())
        .await
        .unwrap();
        let mut inventory = super::super::BUSINESS_TABLES
            .split_ascii_whitespace()
            .collect::<Vec<_>>();
        inventory.extend([
            "mst2_metadata_namespace",
            "mst2_metadata_storage_scope",
            "mst2_qualified_family_policy",
            "notification_event_types",
            "queue_control",
            "seaql_migrations",
            "trace_storage_state",
            "vault",
            "vault_create_once",
        ]);
        inventory.sort_unstable();
        let mut actual = tables;
        actual.sort_unstable();
        assert_eq!(inventory, actual);
        let seeds: Vec<i64> = sea_orm::sqlx::query_scalar(
            "SELECT ARRAY[
                (SELECT count(*) FROM mst2_metadata_namespace),
                (SELECT count(*) FROM mst2_metadata_storage_scope),
                (SELECT count(*) FROM mst2_qualified_family_policy),
                (SELECT count(*) FROM notification_event_types),
                (SELECT count(*) FROM queue_control),
                (SELECT count(*) FROM trace_storage_state),
                (SELECT count(*) FROM vault),
                (SELECT count(*) FROM vault_create_once),
                (SELECT count(*) FROM seaql_migrations)
            ]",
        )
        .fetch_one(case.db.get_postgres_connection_pool())
        .await
        .unwrap();
        assert_eq!(&seeds[..8], &[2, 1, 1, 3, 1, 1, 0, 0]);
        assert!(seeds[8] > 0);
        let generation = case.confirm().await.unwrap().to_string();
        let id = empty_context().id;
        assert_eq!(
            case.conn.get::<_, String>(binding(&id)).await.unwrap(),
            generation
        );
        assert_eq!(case.conn.get::<_, String>(marker(&id)).await.unwrap(), "v2");
        let fields = domain_fields(&mut case.conn).await;
        assert_eq!(fields.len(), 66);
        assert_eq!(fields["run_id"].len(), 40);
        for slot in 0..64 {
            assert_eq!(fields[&slot.to_string()], "0");
        }
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_confirm_legacy() {
        let mut case = Cutover::new().await;
        let key = format!("{SLOT_KEY_PREFIX}48");
        let _: () = case.conn.set(&key, "old").await.unwrap();
        assert!(
            case.confirm()
                .await
                .unwrap_err()
                .to_string()
                .contains("legacy_lease")
        );
        assert_eq!(case.conn.get::<_, String>(&key).await.unwrap(), "old");
        assert!(!case.conn.exists::<_, bool>(HWM).await.unwrap());
        case.assert_unbound().await;
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_confirm_lease_authorization_history() {
        let mut case = Cutover::new().await;
        case.execute(
            "INSERT INTO mst2_lease_authorization (lease_id, authorization_epoch)
             VALUES ('lease-history', '1')",
        )
        .await;
        case.requires_history().await;
        assert!(!case.conn.exists::<_, bool>(HWM).await.unwrap());
        case.assert_unbound().await;
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_confirm_history() {
        let mut case = Cutover::new().await;
        case.add_repo().await;
        case.requires_history().await;
        assert!(!case.conn.exists::<_, bool>(HWM).await.unwrap());
        case.assert_unbound().await;
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_confirm_query_error() {
        let mut case = Cutover::new().await;
        case.execute("ALTER TABLE mega_commit RENAME TO missing_commit")
            .await;
        case.requires_history().await;
        assert!(!case.conn.exists::<_, bool>(HWM).await.unwrap());
        case.assert_unbound().await;
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_confirm_damaged() {
        let mut case = Cutover::new().await;
        let generation = case.confirm().await.unwrap().to_string();
        let _: () = case.conn.hdel(HWM, 63).await.unwrap();
        let before = domain_fields(&mut case.conn).await;
        case.requires_history().await;
        assert_eq!(domain_fields(&mut case.conn).await, before);
        let id = empty_context().id;
        assert_eq!(
            case.conn.get::<_, String>(binding(&id)).await.unwrap(),
            generation
        );
        assert_eq!(case.conn.get::<_, String>(marker(&id)).await.unwrap(), "v2");
        let (mut socket, run_id) = Session::connect(&case.server.client()).await.unwrap();
        drop(case.server);
        let error = registration(&mut socket, &run_id, &id, "inspect")
            .await
            .unwrap_err();
        assert_eq!(error.to_string(), unavailable().to_string());
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_confirm_healthy() {
        let mut case = Cutover::new().await;
        let generation = case.confirm().await.unwrap();
        case.add_repo().await;
        let key = format!("{SLOT_KEY_PREFIX}48");
        let token = format!("v2:{}", Uuid::new_v4());
        let _: () = case.conn.pset_ex(&key, &token, SLOT_TTL_MS).await.unwrap();
        let _: () = case.conn.hset(HWM, 48, MAX_TICK).await.unwrap();
        let before = domain_fields(&mut case.conn).await;
        assert_eq!(case.confirm().await.unwrap(), generation);
        assert_eq!(domain_fields(&mut case.conn).await, before);
        assert_eq!(case.conn.get::<_, String>(&key).await.unwrap(), token);
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_confirm_generation() {
        let mut case = Cutover::new().await;
        case.server.initialize().await;
        let before = domain_fields(&mut case.conn).await;
        let generation = case.confirm().await.unwrap().to_string();
        let id = empty_context().id;
        assert_eq!(before["generation"], generation);
        assert_eq!(
            case.conn.get::<_, String>(binding(&id)).await.unwrap(),
            generation
        );
        assert_eq!(case.conn.get::<_, String>(marker(&id)).await.unwrap(), "v2");
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_confirm_unchanged() {
        let mut case = Cutover::new().await;
        case.server.initialize().await;
        let _: () = case.conn.hset(HWM, 2, 1234).await.unwrap();
        let before = domain_fields(&mut case.conn).await;
        case.add_repo().await;
        case.requires_history().await;
        case.assert_unbound().await;
        assert_eq!(domain_fields(&mut case.conn).await, before);
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_register_zero() {
        let server = PrivateRedis::start();
        let generation = empty_context().register_empty(&server.url).await.unwrap();
        assert!(!generation.is_nil());
        let mut conn = server.connection().await;
        let fields = domain_fields(&mut conn).await;
        assert_eq!(fields.len(), 66);
        for slot in 0..64 {
            assert_eq!(fields[&slot.to_string()], "0");
        }
        assert_eq!(conn.ttl::<_, i64>(HWM).await.unwrap(), -1);
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_register_binding() {
        let server = PrivateRedis::start();
        let db = empty_context();
        let generation = db.register_empty(&server.url).await.unwrap();
        let mut conn = server.connection().await;
        let session = Session::open_for(&server.client(), Some(&db.id))
            .await
            .unwrap();
        let fields = domain_fields(&mut conn).await;
        assert_eq!(session.run_id, fields["run_id"]);
        assert_eq!(generation.to_string(), session.generation);
        assert_eq!(
            conn.get::<_, String>(binding(&db.id)).await.unwrap(),
            session.generation
        );
        assert_eq!(conn.get::<_, String>(marker(&db.id)).await.unwrap(), "v2");
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_register_preserve() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let _: () = conn.hset(HWM, 63, MAX_TICK).await.unwrap();
        let key = format!("{SLOT_KEY_PREFIX}48");
        let token = format!("v2:{}", Uuid::new_v4());
        let _: () = conn.pset_ex(&key, &token, SLOT_TTL_MS).await.unwrap();
        let before = domain_fields(&mut conn).await;
        let db = empty_context();
        let other = crate::jupiter::redis::DbSnowflakeContext {
            id: "b".repeat(64),
            ..empty_context()
        };
        let (first, second) = tokio::join!(
            db.register_empty(&server.url),
            other.register_empty(&server.url)
        );
        let generation = first.unwrap();
        assert_eq!(generation, second.unwrap());
        assert_eq!(generation.to_string(), before["generation"]);
        assert_eq!(db.register_empty(&server.url).await.unwrap(), generation);
        assert_eq!(conn.get::<_, String>(&key).await.unwrap(), token);
        assert_eq!(domain_fields(&mut conn).await, before);
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_register_legacy() {
        let server = PrivateRedis::start();
        let mut conn = server.connection().await;
        let key = format!("{SLOT_KEY_PREFIX}63");
        let _: () = conn.set(&key, "old").await.unwrap();
        let error = empty_context()
            .register_empty(&server.url)
            .await
            .unwrap_err();
        assert!(error.to_string().contains("legacy_lease"));
        assert!(!conn.exists::<_, bool>(HWM).await.unwrap());
        assert_eq!(conn.get::<_, String>(&key).await.unwrap(), "old");
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_register_damaged() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let db = empty_context();
        let _: () = conn.hdel(HWM, 63).await.unwrap();
        assert!(db.register_empty(&server.url).await.is_err());
        for invalid in [
            "-1".to_owned(),
            "1e4".to_owned(),
            (MAX_TICK + 1).to_string(),
        ] {
            let _: () = conn.hset(HWM, 63, invalid).await.unwrap();
            assert!(db.register_empty(&server.url).await.is_err());
        }
        let _: () = conn.hset(HWM, 63, 0).await.unwrap();
        let _: () = conn
            .hset(HWM, "generation", Uuid::nil().to_string())
            .await
            .unwrap();
        assert!(db.register_empty(&server.url).await.is_err());
        assert!(!conn.exists::<_, bool>(marker(&db.id)).await.unwrap());
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_register_snapshot() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let _: () = conn.hset(HWM, "run_id", "0".repeat(40)).await.unwrap();
        let before = domain_fields(&mut conn).await;
        let db = empty_context();
        let err = db.register_empty(&server.url).await.unwrap_err();
        assert!(err.to_string().contains("generation_mismatch"));
        assert_eq!(domain_fields(&mut conn).await, before);
        assert!(!conn.exists::<_, bool>(binding(&db.id)).await.unwrap());
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_register_orphan() {
        let server = PrivateRedis::start();
        let mut conn = server.connection().await;
        let db = empty_context();
        let key = format!("{SLOT_KEY_PREFIX}0");
        let _: () = conn
            .pset_ex(&key, format!("v2:{}", Uuid::new_v4()), SLOT_TTL_MS)
            .await
            .unwrap();
        assert!(db.register_empty(&server.url).await.is_err());
        let _: () = conn.del(&key).await.unwrap();
        let _: () = conn.set(marker(&db.id), "v2").await.unwrap();
        assert!(db.register_empty(&server.url).await.is_err());
        assert!(!conn.exists::<_, bool>(HWM).await.unwrap());
        assert!(!conn.exists::<_, bool>(binding(&db.id)).await.unwrap());
    }

    #[tokio::test]
    async fn k8s_readiness_snowflake_register_unchanged() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let db = empty_context();
        let _: () = conn.hset(HWM, 0, 1234).await.unwrap();
        let before = domain_fields(&mut conn).await;
        let stale = Uuid::new_v4().to_string();
        let _: () = conn.set(binding(&db.id), &stale).await.unwrap();
        assert!(db.register_empty(&server.url).await.is_err());
        assert!(!conn.exists::<_, bool>(marker(&db.id)).await.unwrap());
        let _: () = conn.set(marker(&db.id), "v2").await.unwrap();
        assert!(db.register_empty(&server.url).await.is_err());
        assert_eq!(domain_fields(&mut conn).await, before);
        assert_eq!(conn.get::<_, String>(marker(&db.id)).await.unwrap(), "v2");
        assert_eq!(conn.get::<_, String>(binding(&db.id)).await.unwrap(), stale);
    }

    #[tokio::test]
    async fn k8s_readiness_rejects_legacy_unprefixed_lease() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let id = "a".repeat(64);
        let generation: String = conn.hget(HWM, "generation").await.unwrap();
        conn.set::<_, _, ()>(marker(&id), "v2").await.unwrap();
        conn.set::<_, _, ()>(format!("mega2:snowflake:generation:{id}"), generation)
            .await
            .unwrap();
        for slot in 0..64 {
            let key = format!("{SLOT_KEY_PREFIX}{slot}");
            conn.set::<_, _, ()>(&key, "legacy").await.unwrap();
            let error = claim_for(&server.client(), None, Some(&id))
                .await
                .err()
                .unwrap();
            assert!(error.to_string().contains("legacy_lease"), "{error}");
            assert_eq!(
                redis::cmd("DBSIZE")
                    .query_async::<usize>(&mut conn)
                    .await
                    .unwrap(),
                4
            );
            conn.del::<_, ()>(&key).await.unwrap();
        }
        assert_eq!(
            claim_for(&server.client(), None, Some(&id))
                .await
                .unwrap()
                .id(),
            0
        );
    }

    #[tokio::test]
    async fn k8s_readiness_dynamic_pool_exhausted_fail_closed() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let mut fill = redis::cmd("MSET");
        for id in 0..47 {
            fill.arg(format!("{SLOT_KEY_PREFIX}{id}")).arg("occupied");
        }
        fill.query_async::<()>(&mut conn).await.unwrap();
        // Delay this private server's write beyond the default driver timeout.
        let paused = redis::cmd("CLIENT")
            .arg("PAUSE")
            .arg(780)
            .arg("WRITE")
            .query_async::<String>(&mut conn)
            .await
            .unwrap();
        assert_eq!(paused, "OK");
        let lease = claim(&server.client(), None).await.unwrap();
        assert_eq!(lease.id(), 47);
        assert!(claim(&server.client(), None).await.is_err());
        assert_eq!(
            redis::cmd("DBSIZE")
                .query_async::<usize>(&mut conn)
                .await
                .unwrap(),
            48 + 1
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
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let lease = claim(&server.client(), Some(48)).await.unwrap();
        let key = format!("{SLOT_KEY_PREFIX}48");
        let value: String = conn.get(&key).await.unwrap();
        assert_eq!(value, lease.token);
        assert!(Uuid::parse_str(value.strip_prefix("v2:").unwrap()).is_ok());
        assert!((1..=30_000).contains(&conn.pttl::<_, i64>(&key).await.unwrap()));
        let other = server.client();
        assert!(claim(&other, Some(48)).await.is_err());
        assert_eq!(conn.get::<_, String>(&key).await.unwrap(), value);
        assert!(lease.renew(&server.client()).await.is_ok());
        let _: () = conn.set(&key, "different").await.unwrap();
        assert!(lease.renew(&server.client()).await.is_err());
        assert!(lease.with_active(|| ()).is_err());
    }

    #[test]
    fn renewal_is_bounded_by_both_clocks() {
        let now = Clock::now();
        let end = now.deadline().unwrap();
        let mut wake = Clock {
            mono: now.mono + REFRESH,
            wall: now.wall + REFRESH,
        };
        assert_eq!(wake.renewal_budget(end), Duration::from_secs(8));
        wake.wall = end.wall - Duration::from_secs(3);
        assert_eq!(wake.renewal_budget(end), Duration::from_secs(3));
        wake.mono = end.mono - Duration::from_millis(250);
        assert_eq!(wake.renewal_budget(end), Duration::from_millis(250));
        wake.wall = end.wall;
        assert!(wake.renewal_budget(end).is_zero());
        wake.wall = now.wall;
        wake.mono = end.mono;
        assert!(wake.renewal_budget(end).is_zero());
    }

    #[tokio::test]
    async fn k8s_readiness_slow_renewal_keeps_confirmed_owner() {
        let server = PrivateRedis::initialized().await;
        let client = server.client();
        let lease = claim(&client, Some(48)).await.unwrap();
        let mut conn = server.connection().await;
        let key = format!("{SLOT_KEY_PREFIX}48");
        let prior = lease.lock().unwrap().upper;
        sleep(Duration::from_millis(20)).await;
        redis::cmd("CLIENT")
            .arg("PAUSE")
            .arg(4800)
            .arg("WRITE")
            .query_async::<String>(&mut conn)
            .await
            .unwrap();
        let start = Instant::now();
        lease.renew(&client).await.unwrap();
        assert!(start.elapsed() >= IO_TIMEOUT);
        assert!(lease.healthy());
        let upper = lease.lock().unwrap().upper;
        assert!(upper > prior);
        assert_eq!(conn.hget::<_, _, u64>(HWM, "48").await.unwrap(), upper);
        assert!(conn.get::<_, String>(&key).await.unwrap() == lease.token);
        assert!(conn.pttl::<_, i64>(&key).await.unwrap() > 0);
    }

    #[tokio::test]
    async fn k8s_readiness_late_pexpire_poisons_fence() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let lease = claim(&server.client(), None).await.unwrap();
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
            lease.renew(&server.client()).await.is_ok()
                && conn.pttl::<_, i64>(&key).await.unwrap() > 0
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
        lease.state.lock().unwrap().fence = Fence::Active(Clock::now());
        assert!(lease.renew(&server.client()).await.is_err());
        assert!(
            lease
                .with_active(|| -> () { panic!("issued after expiry") })
                .is_err()
        );
        assert!(lease.renew(&server.client()).await.is_err());
    }

    #[tokio::test]
    async fn first_claim_wins_exclusive_slot() {
        let server = PrivateRedis::initialized().await;
        let a = claim(&server.client(), None)
            .await
            .expect("first claim")
            .id();
        let b = claim(&server.client(), None)
            .await
            .expect("second claim")
            .id();
        assert_ne!(a, b);
        assert!(a <= DYNAMIC_WORKER_ID_MAX);
        assert!(b <= DYNAMIC_WORKER_ID_MAX);
    }

    #[tokio::test]
    async fn refresh_fails_for_stolen_token() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let lease = claim(&server.client(), Some(55)).await.unwrap();
        let key = format!("{SLOT_KEY_PREFIX}55");
        lease.renew(&server.client()).await.unwrap();
        let _: () = conn.set(&key, "other-token").await.unwrap();
        assert!(
            lease.renew(&server.client()).await.is_err(),
            "stale owner must not renew a stolen slot"
        );
        assert_eq!(conn.pttl::<_, i64>(&key).await.unwrap(), -1);
        assert_eq!(conn.get::<_, String>(&key).await.unwrap(), "other-token");
    }

    #[tokio::test]
    async fn expired_slot_can_be_reclaimed() {
        let server = PrivateRedis::initialized().await;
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
        let claimed = claim(&server.client(), None)
            .await
            .expect("expired slot is reclaimable")
            .id();
        assert_eq!(claimed, 0);
    }

    fn isolated(test: &str) -> bool {
        if std::env::var("MEGA2_TEST_LEASE").as_deref() == Ok(test) {
            return true;
        }
        let child = Command::new(std::env::current_exe().unwrap())
            .args([
                &format!("{}::{test}", module_path!().split_once("::").unwrap().1),
                "--exact",
            ])
            .env("MEGA2_TEST_LEASE", test)
            .env_remove(id_generator::ENV_WORKER_ID)
            .output()
            .unwrap();
        let stdout = String::from_utf8_lossy(&child.stdout);
        assert!(
            child.status.success() && stdout.contains("1 passed;"),
            "{stdout}"
        );
        false
    }

    fn runtime() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
    }

    // Only for a single-test subprocess. Never replace a live process generator.
    pub(crate) async fn install_expired_worker(client: &Client) {
        assert!(id_generator::active().is_err());
        let lease = claim(client, None).await.unwrap();
        id_generator::activate(lease.clone()).unwrap();
        assert_eq!(
            (id_generator::try_next_id().unwrap() >> 8) & 63,
            i64::from(lease.id())
        );
        lease.lock().unwrap().fence = Fence::Active(Clock::now());
    }

    pub(crate) async fn assert_post_issue_fence() {
        let server = PrivateRedis::initialized().await;
        for mono in [true, false] {
            let lease = claim(&server.client(), None).await.unwrap();
            let mut state = lease.lock().unwrap();
            let now = Clock::now();
            let deadline = now.deadline().unwrap();
            state.fence = Fence::Active(deadline);
            let mut after = now;
            if mono {
                after.mono = deadline.mono;
            } else {
                after.wall = deadline.wall;
            }
            let mut samples = [now, after].into_iter();
            let mut generated = 0;
            let result = state.issue(lease.id(), &mut || samples.next().unwrap(), &mut || {
                generated += 1;
                encoded(tick(now.wall).unwrap(), lease.id(), 5)
            });
            assert!(result.is_err() && samples.next().is_none());
            assert_eq!(generated, 1);
            assert!(state.last.is_none() && matches!(state.fence, Fence::Poisoned));
            assert!(state.sample(now).is_err());
        }
    }

    pub(crate) async fn start_test_issuer(address: &str) -> CancellationToken {
        let addr: std::net::SocketAddr = address.parse().unwrap();
        assert!(addr.ip().is_loopback());
        let shutdown = CancellationToken::new();
        start_worker(
            Client::open(format!("redis://{addr}")).unwrap(),
            None,
            &shutdown,
        )
        .await
        .unwrap();
        shutdown
    }

    pub(crate) fn assert_discarded() {
        let state = id_generator::active().unwrap().lock().unwrap();
        assert!(matches!(state.fence, Fence::Poisoned));
    }

    pub(crate) async fn assert_pre_issue_fence() {
        let server = PrivateRedis::initialized().await;
        for failure in ["poisoned", "mono", "wall"] {
            let lease = claim(&server.client(), None).await.unwrap();
            let mut deadline = Clock::now().deadline().unwrap();
            let now = Clock::now();
            match failure {
                "poisoned" => lease.poison(),
                "mono" => {
                    deadline.mono = now.mono;
                    lease.lock().unwrap().fence = Fence::Active(deadline);
                }
                _ => {
                    deadline.wall = now.wall;
                    lease.lock().unwrap().fence = Fence::Active(deadline);
                }
            }
            for _ in 0..2 {
                assert!(
                    lease
                        .issue(|| panic!("entered generator after {failure}"))
                        .is_err()
                );
                assert!(matches!(lease.lock().unwrap().fence, Fence::Poisoned));
            }
        }
    }

    pub(crate) async fn probe_worker() -> (PrivateRedis, Arc<WorkerLease>) {
        let server = PrivateRedis::initialized().await;
        let lease = claim(&server.client(), None).await.unwrap();
        id_generator::activate(lease.clone()).unwrap();
        (server, lease)
    }

    async fn watchdog_control(client: &Client) -> MultiplexedConnection {
        // Allow the private AOF-always server the same response budget as the worker.
        let options = redis::AsyncConnectionConfig::new().set_response_timeout(Some(IO_TIMEOUT));
        client
            .get_multiplexed_async_connection_with_config(&options)
            .await
            .unwrap()
    }

    #[tokio::test]
    async fn k8s_readiness_watchdog_control_write() {
        let server = PrivateRedis::initialized().await;
        let mut fixture = server.connection().await;
        let key = format!("{SLOT_KEY_PREFIX}0");
        fixture
            .pset_ex::<_, _, ()>(&key, "original", SLOT_TTL_MS)
            .await
            .unwrap();
        let expires: i64 = fixture.pexpire_time(&key).await.unwrap();
        assert!(expires > 0);

        let mut conn = watchdog_control(&server.client()).await;
        let (paused, replaced): (String, String) = redis::pipe()
            .cmd("CLIENT")
            .arg("PAUSE")
            .arg(780)
            .arg("WRITE")
            .cmd("SET")
            .arg(&key)
            .arg("replacement")
            .arg("XX")
            .arg("KEEPTTL")
            .query_async(&mut conn)
            .await
            .expect("control SET");
        assert_eq!(paused, "OK");
        assert_eq!(replaced, "OK");
        assert_eq!(fixture.get::<_, String>(&key).await.unwrap(), "replacement");
        assert_eq!(fixture.pexpire_time::<_, i64>(&key).await.unwrap(), expires);
    }

    #[tokio::test]
    async fn k8s_readiness_lease_watchdog_exit() {
        const MODE: &str = "MEGA2_TEST_WATCHDOG";
        const ADDR: &str = "MEGA2_TEST_WATCHDOG_ADDR";
        const REPORT: &str = "MEGA2_TEST_WATCHDOG_REPORT";
        if let Ok(mode) = std::env::var(MODE) {
            let addr = std::env::var(ADDR)
                .unwrap()
                .parse::<std::net::SocketAddr>()
                .unwrap();
            assert!(addr.ip().is_loopback());
            let client = Client::open(format!("redis://{addr}")).unwrap();
            let shutdown = CancellationToken::new();
            if matches!(mode.as_str(), "idle" | "locked") {
                let lease = claim(&client, None).await.unwrap();
                lease.register(&shutdown).unwrap();
                let deadline = Clock::now();
                let mut state = lease.lock().unwrap();
                state.fence = Fence::Active(deadline);
                let monitor = lease.clone();
                if mode == "idle" {
                    drop(state);
                }
                std::thread::spawn(move || monitor.supervise(deadline));
                while !shutdown.is_cancelled() {
                    std::thread::sleep(Duration::from_millis(5));
                }
                std::fs::write(std::env::var_os(REPORT).unwrap(), "cancelled").unwrap();
                std::thread::sleep(Duration::from_secs(3));
                panic!("deadline watchdog did not exit");
            }
            let second = CancellationToken::new();
            start_worker(client.clone(), None, &shutdown).await.unwrap();
            start_worker(client.clone(), None, &second).await.unwrap();
            let id = id_generator::try_next_id().unwrap();
            let mut conn = watchdog_control(&client).await;
            let report = std::env::var_os(REPORT).unwrap();
            assert_eq!((id >> 8) & 63, 0);
            if mode == "producer" {
                redis::cmd("CLIENT")
                    .arg("PAUSE")
                    .arg(200)
                    .arg("ALL")
                    .query_async::<()>(&mut conn)
                    .await
                    .unwrap();
                let lease = id_generator::active().unwrap();
                std::thread::spawn(|| close_command_worker(143));
                lease.closing.cancelled().await;
                assert!(!lease.finished.is_cancelled());
                std::fs::write(report, "closing").unwrap();
                let _id = id_generator::next_id_fenced();
                panic!("legacy producer issued while closing");
            }
            if mode == "lost" {
                redis::cmd("SET")
                    .arg(format!("{SLOT_KEY_PREFIX}0"))
                    .arg("replacement")
                    .arg("XX")
                    .arg("KEEPTTL")
                    .query_async::<String>(&mut conn)
                    .await
                    .unwrap();
                timeout(Duration::from_secs(23), async {
                    shutdown.cancelled().await;
                    second.cancelled().await;
                })
                .await
                .unwrap();
                assert!(id_generator::try_next_id().is_err());
                assert_eq!(close_process_worker(0).await, 1);
                std::fs::write(report, "cancelled").unwrap();
                // Even a stopped application executor cannot suppress the process watchdog.
                std::thread::sleep(Duration::from_secs(4));
                panic!("watchdog did not exit");
            }
            let pause = mode == "slow";
            if pause {
                redis::cmd("CLIENT")
                    .arg("PAUSE")
                    .arg(2500)
                    .arg("WRITE")
                    .query_async::<String>(&mut conn)
                    .await
                    .unwrap();
            }
            let expected = if pause { 143 } else { 0 };
            let started = Instant::now();
            assert_eq!(close_process_worker(expected).await, expected);
            assert_eq!(close_process_worker(1).await, expected);
            assert!(started.elapsed() < Duration::from_millis(1300));
            if pause {
                assert!(started.elapsed() >= Duration::from_millis(900));
            }
            assert!(id_generator::try_next_id().is_err());
            sleep(Duration::from_millis(900)).await;
            assert!(!shutdown.is_cancelled() && !second.is_cancelled());
            std::fs::write(report, "closed").unwrap();
            let _id = id_generator::next_id_fenced();
            panic!("late legacy producer obtained an ID");
        }

        for (mode, code) in [
            ("lost", 1),
            ("normal", 0),
            ("slow", 143),
            ("producer", 143),
            ("idle", 1),
            ("locked", 1),
        ] {
            let server = PrivateRedis::initialized().await;
            let home = tempfile::tempdir().unwrap();
            let report = home.path().join("status");
            let started = Instant::now();
            let output = timeout(
                Duration::from_secs(29),
                tokio::process::Command::new(std::env::current_exe().unwrap())
                    .args([std::thread::current().name().unwrap(), "--exact"])
                    .env(MODE, mode)
                    .env(ADDR, server.url.strip_prefix("redis://").unwrap())
                    .env(REPORT, &report)
                    .kill_on_drop(true)
                    .output(),
            )
            .await
            .unwrap()
            .unwrap();
            assert_eq!(
                output.status.code(),
                Some(code),
                "{mode} {}",
                String::from_utf8_lossy(&output.stdout)
            );
            let mut conn = server.connection().await;
            let key = format!("{SLOT_KEY_PREFIX}0");
            if matches!(mode, "idle" | "locked") {
                assert!(conn.pttl::<_, i64>(&key).await.unwrap() > 0);
                assert_eq!(std::fs::read_to_string(report).unwrap(), "cancelled");
            } else if mode == "producer" {
                assert_eq!(std::fs::read_to_string(report).unwrap(), "closing");
                assert!(!conn.exists::<_, bool>(&key).await.unwrap());
            } else if mode == "lost" {
                assert!(started.elapsed() < Duration::from_millis(SLOT_TTL_MS));
                assert!(conn.pttl::<_, i64>(&key).await.unwrap() > 0);
                assert_eq!(conn.get::<_, String>(&key).await.unwrap(), "replacement");
                assert_eq!(std::fs::read_to_string(report).unwrap(), "cancelled");
            } else {
                assert_eq!(std::fs::read_to_string(report).unwrap(), "closed");
                assert_eq!(conn.exists::<_, bool>(&key).await.unwrap(), mode == "slow");
            }
        }
    }

    #[tokio::test]
    async fn cancelled_admission_releases_unpublished_slot() {
        if !isolated("cancelled_admission_releases_unpublished_slot") {
            return;
        }
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        redis::cmd("CLIENT")
            .arg("PAUSE")
            .arg(200)
            .arg("WRITE")
            .query_async::<()>(&mut conn)
            .await
            .unwrap();
        let token = CancellationToken::new();
        let mut start = Box::pin(start_worker(server.client(), Some(48), &token));
        assert!(futures::poll!(&mut start).is_pending());
        assert!(INIT.try_lock().is_err());
        drop(start);
        assert_eq!(
            tokio::task::spawn_blocking(|| close_command_worker(130))
                .await
                .unwrap(),
            130
        );
        assert!(INIT.try_lock().is_ok());
        assert!(id_generator::active().is_err());
        let stats = redis::cmd("INFO")
            .arg("commandstats")
            .query_async::<String>(&mut conn)
            .await
            .unwrap();
        assert!(
            stats
                .lines()
                .any(|s| s.starts_with("cmdstat_eval:calls=2,"))
        );
        assert!(
            !conn
                .exists::<_, bool>(format!("{SLOT_KEY_PREFIX}48"))
                .await
                .unwrap()
        );
        assert_eq!(conn.hget::<_, _, u64>(HWM, 48).await.unwrap(), 0);
    }

    #[tokio::test]
    async fn expired_process_worker_cannot_issue() {
        if !isolated("expired_process_worker_cannot_issue") {
            return;
        }
        let server = PrivateRedis::initialized().await;
        install_expired_worker(&server.client()).await;
        assert!(id_generator::try_next_id().is_err());
        let lease = id_generator::active().unwrap();
        assert!(matches!(lease.lock().unwrap().fence, Fence::Poisoned));
        assert!(lease.close(0).is_err());
        assert!(lease.release(&server.client()).await.is_err());
        let mut conn = server.connection().await;
        assert_eq!(
            conn.hget::<_, _, u64>(HWM, lease.id()).await.unwrap(),
            lease.lock().unwrap().upper
        );
    }

    pub(crate) async fn bootstrap_lease(
        id: &str,
    ) -> Result<(PrivateRedis, Arc<WorkerLease>), MegaError> {
        let server = PrivateRedis::initialized().await;
        grant(&server, id).await;
        let lease = claim_for(&server.client(), None, Some(id)).await?;
        Ok((server, lease))
    }

    async fn grant(server: &PrivateRedis, id: &str) {
        let mut conn = server.connection().await;
        let generation: String = conn.hget(HWM, "generation").await.unwrap();
        redis::pipe()
            .atomic()
            .set(marker(id), "v2")
            .set(format!("mega2:snowflake:generation:{id}"), generation)
            .query_async::<()>(&mut conn)
            .await
            .unwrap();
    }

    #[tokio::test]
    async fn k8s_readiness_cross_db_single_worker() {
        if !isolated("k8s_readiness_cross_db_single_worker") {
            return;
        }
        let server = PrivateRedis::start();
        let shutdown = CancellationToken::new();
        assert!(
            start(&server.url, &"0".repeat(64), &shutdown)
                .await
                .is_err()
        );
        server.initialize().await;
        let dir = tempfile::tempdir().unwrap();
        let (a, _a) = crate::jupiter::tests::test_db_config(dir.path()).await;
        let (b, _b) = crate::jupiter::tests::test_db_config(dir.path()).await;
        assert!(a.db_url != b.db_url);
        let server = &server;
        let shutdown = &shutdown;
        let acquire = |db: crate::config::DbConfig| async move {
            let database = crate::jupiter::storage::init::database_connection(&db)
                .await
                .unwrap();
            let digest = crate::jupiter::redis::snowflake_db_id(&database, &db)
                .await
                .unwrap();
            grant(server, &digest).await;
            start(&server.url, &digest, shutdown).await.unwrap();
            let id = id_generator::try_next_id().unwrap();
            ((id >> 8) & 63, id)
        };
        let (first, second) = tokio::join!(acquire(a), acquire(b));
        assert_eq!(first.0, second.0);
        assert_ne!(first.1, second.1);
        let mut conn = server.connection().await;
        assert_eq!(
            redis::cmd("DBSIZE")
                .query_async::<usize>(&mut conn)
                .await
                .unwrap(),
            2 + 2 * 2 // HWM, one worker, two markers and two generations
        );
        close_process_worker(0).await;
        assert!(id_generator::try_next_id().is_err());
    }

    #[tokio::test]
    async fn k8s_readiness_allocator_namespace_conflict() {
        if !isolated("k8s_readiness_allocator_namespace_conflict") {
            return;
        }
        let a = PrivateRedis::initialized().await;
        let b = PrivateRedis::initialized().await;
        let stop = CancellationToken::new();
        start_worker(a.client(), Some(55), &stop).await.unwrap();
        start_worker(
            Client::open(format!("{}/0", a.url)).unwrap(),
            Some(55),
            &stop,
        )
        .await
        .unwrap();
        assert!(start_worker(b.client(), Some(55), &stop).await.is_err());
        assert!(
            start_worker(
                Client::open(format!("{}/1", a.url)).unwrap(),
                Some(55),
                &stop
            )
            .await
            .is_err()
        );
        assert!(start_worker(a.client(), Some(56), &stop).await.is_err());
        assert!(start_worker(a.client(), None, &stop).await.is_err());
        assert_eq!((id_generator::try_next_id().unwrap() >> 8) & 63, 55);
        close_process_worker(0).await;
    }

    #[test]
    fn k8s_readiness_lease_survives_runtime_drop() {
        if !isolated("k8s_readiness_lease_survives_runtime_drop") {
            return;
        }
        let server = runtime().block_on(PrivateRedis::initialized());
        let db = "a".repeat(64);
        runtime().block_on(grant(&server, &db));
        for _ in 0..2 {
            let token = CancellationToken::new();
            runtime().block_on(start(&server.url, &db, &token)).unwrap();
            token.cancel();
        }
        let lease = id_generator::active().unwrap();
        let mut conn = server.client().get_connection().unwrap();
        let key = format!("{SLOT_KEY_PREFIX}{}", lease.id());
        let prior = lease.lock().unwrap().upper;
        let end = Instant::now() + Duration::from_secs(21);
        while lease.lock().unwrap().upper == prior {
            assert!(Instant::now() < end);
            std::thread::sleep(Duration::from_millis(100));
        }
        assert_eq!(
            redis::cmd("GET")
                .arg(&key)
                .query::<String>(&mut conn)
                .unwrap(),
            lease.token
        );
        assert!(
            redis::cmd("PTTL")
                .arg(&key)
                .query::<u64>(&mut conn)
                .unwrap()
                > 20_000
        );
        let _id = id_generator::try_next_id().unwrap();
        runtime().block_on(close_process_worker(0));
        assert!(
            !redis::cmd("EXISTS")
                .arg(&key)
                .query::<bool>(&mut conn)
                .unwrap()
        );
    }

    #[tokio::test]
    async fn k8s_readiness_invalid_hwm_refused() {
        let mut server = PrivateRedis::start();
        let client = server.client();
        let mut conn = server.connection().await;
        assert!(claim(&client, None).await.is_err());
        let _: () = conn.set(HWM, "wrong-type").await.unwrap();
        assert!(claim(&client, None).await.is_err());
        let _: () = conn.del(HWM).await.unwrap();
        server.initialize().await;
        let _: () = conn.hdel(HWM, 63).await.unwrap();
        assert!(claim(&client, None).await.is_err());
        for bad in ["", "-1", "0.1", "1a", "1e2", "562949953421312"] {
            let _: () = conn.hset(HWM, 63, bad).await.unwrap();
            assert!(claim(&client, None).await.is_err());
        }
        let _: () = conn.hset(HWM, 63, "0").await.unwrap();
        let _: () = conn.hset(HWM, "generation", "invalid").await.unwrap();
        assert!(claim(&client, None).await.is_err());
        let _: () = conn
            .hset(HWM, "generation", Uuid::new_v4().to_string())
            .await
            .unwrap();
        let lease = claim(&client, None).await.unwrap();
        let _: () = conn
            .hset(HWM, "generation", Uuid::new_v4().to_string())
            .await
            .unwrap();
        assert!(lease.renew(&client).await.is_err());
        assert!(lease.issue(|| panic!()).is_err());

        let prior = claim(&client, None).await.unwrap();
        let output = Command::new("docker")
            .args(["restart", &server.id])
            .output()
            .unwrap();
        assert!(output.status.success());
        // Docker can assign a new loopback port on restart.
        drop(conn);
        server.refresh_address();
        let client = server.client();
        let session = Session::open_for(&client, None).await.unwrap();
        assert_eq!(session.generation, prior.generation);
        assert_ne!(session.run_id, prior.run_id);
        let mut restored = server.connection().await;
        assert_eq!(
            restored.hget::<_, _, String>(HWM, "run_id").await.unwrap(),
            prior.run_id
        );
        assert!(
            restored
                .exists::<_, bool>(format!("{SLOT_KEY_PREFIX}{}", prior.id()))
                .await
                .unwrap()
        );
        assert!(claim(&client, None).await.is_err());
        assert!(prior.renew(&client).await.is_err());
    }

    fn encoded(ms: u64, worker: u32, seq: u8) -> i64 {
        ((ms as i64) << SHIFT) | (i64::from(worker) << 8) | i64::from(seq)
    }

    #[tokio::test]
    async fn k8s_readiness_reserved_window_sequence_overflow() {
        if !isolated("k8s_readiness_reserved_window_sequence_overflow") {
            return;
        }
        let server = PrivateRedis::initialized().await;
        let client = server.client();
        let lease = claim(&client, None).await.unwrap();
        let worker = lease.id();
        let base = Clock::now();
        let t = tick(base.wall).unwrap();
        let at = |elapsed: u64| Clock {
            mono: base.mono + Duration::from_millis(elapsed),
            wall: base.wall + Duration::from_millis(elapsed),
        };
        let fresh = || State {
            fence: Fence::Active(base.deadline().unwrap()),
            last_wall: base.wall,
            lower: t - 1,
            upper: t + 31_000,
            last: None,
            cost: 0,
            wait_for_reset: false,
            renewing: false,
        };
        let mut state = fresh();
        let mut successful = std::collections::HashSet::new();
        for seq in 5..=255 {
            let id = state
                .issue(worker, &mut || base, &mut || encoded(t, worker, seq))
                .unwrap()
                .unwrap();
            assert!(successful.insert(id));
        }
        for delta in 1..=897 {
            let id = state
                .issue(worker, &mut || base, &mut || encoded(t + delta, worker, 5))
                .unwrap()
                .unwrap();
            assert!(successful.insert(id));
        }
        assert_eq!(successful.len(), 251 + 897);
        assert_eq!(state.cost, 897);
        for elapsed in [200, 897, 898] {
            assert_eq!(
                state
                    .issue(worker, &mut || at(elapsed), &mut || panic!("blocked call"))
                    .unwrap(),
                None
            );
            assert_eq!(state.cost, 897);
        }
        assert!(
            state
                .issue(worker, &mut || at(899), &mut || encoded(t + 899, worker, 5))
                .unwrap()
                .is_some()
        );
        assert_eq!(state.cost, 0);
        for delta in [898, 897, 896, 895, 894, 899, 900] {
            assert!(
                state
                    .issue(worker, &mut || at(delta), &mut || panic!("clock reversal"))
                    .is_err()
            );
        }
        assert_eq!(state.high(), t + 899);
        let mut rollback = fresh();
        let mut samples = [at(1), base].into_iter();
        assert!(
            rollback
                .issue(worker, &mut || samples.next().unwrap(), &mut || encoded(
                    t + 1,
                    worker,
                    5
                ))
                .is_err()
        );
        assert!(matches!(rollback.fence, Fence::Poisoned));
        for bad in [
            encoded(t, worker, 5),
            encoded(t, worker + 1, 6),
            encoded(t + 1001, worker, 6),
            encoded(t - 1, worker, 6),
        ] {
            let mut state = fresh();
            state.last = Some((t, 5));
            assert!(state.issue(worker, &mut || base, &mut || bad).is_err());
            assert!(matches!(state.fence, Fence::Poisoned));
        }
        let mut state = fresh();
        state.upper = t;
        assert!(
            state
                .issue(worker, &mut || base, &mut || encoded(t + 1, worker, 5))
                .is_err()
        );
        let mut state = fresh();
        state.last = Some((t, 5));
        state.cost = COST_LIMIT;
        assert!(
            state
                .issue(worker, &mut || at(2), &mut || encoded(t + 1, worker, 5))
                .is_err()
        );
        assert!(matches!(state.fence, Fence::Poisoned));
        assert_eq!(state.high(), t);

        let mut advance = fresh();
        advance.last = Some((t + 900, 5));
        for delta in [0, 1, 899, 900, 901] {
            assert_eq!(
                advance
                    .issue(worker, &mut || at(delta), &mut || panic!(
                        "insufficient advance"
                    ))
                    .unwrap(),
                None
            );
        }
        assert!(
            advance
                .issue(worker, &mut || at(902), &mut || encoded(t + 902, worker, 5))
                .unwrap()
                .is_some()
        );
        assert_eq!(advance.cost, 0);

        // Leave the generator waiting outside the mutex while renewing and closing.
        {
            let mut state = lease.lock().unwrap();
            state.cost = COST_LIMIT;
            state.last = Some((tick(SystemTime::now()).unwrap() + 850, 5));
        }
        let waiter = lease.clone();
        let blocked =
            std::thread::spawn(move || waiter.issue(|| panic!("underlying generator entered")));
        sleep(Duration::from_millis(20)).await;
        assert!(!blocked.is_finished());
        let started = Instant::now();
        lease.renew(&client).await.unwrap();
        lease.close(0).unwrap();
        assert!(blocked.join().unwrap().is_err());
        lease.release(&client).await.unwrap();
        assert!(started.elapsed() < Duration::from_secs(1));
        assert!(lease.issue(|| panic!()).is_err());

        start_worker(client, None, &CancellationToken::new())
            .await
            .unwrap();
        let actual = id_generator::active().unwrap();
        let mut unique = std::collections::HashSet::with_capacity(300_000);
        let mut previous = 0;
        for _ in 0..300_000 {
            let id = id_generator::try_next_id().unwrap();
            assert!(id > previous);
            assert_eq!((id >> 8) as u32 & 63, actual.id());
            assert!(unique.insert(id));
            previous = id;
        }
        assert_eq!(unique.len(), 300_000);
        assert!(actual.lock().unwrap().cost < 900);
        close_process_worker(0).await;
    }

    #[tokio::test]
    async fn k8s_readiness_graceful_release_highwater() {
        let server = PrivateRedis::initialized().await;
        let mut conn = server.connection().await;
        let client = server.client();
        let lease = claim(&client, Some(61)).await.unwrap();
        let ms = tick(SystemTime::now()).unwrap();
        lease.issue(|| encoded(ms, 61, 5)).unwrap();
        lease.issue(|| encoded(ms, 61, 6)).unwrap();
        lease.renew(&client).await.unwrap();
        lease.close(0).unwrap();
        lease.close(1).unwrap();
        assert!(matches!(
            lease.lock().unwrap().fence,
            Fence::Closing { code: 0, .. }
        ));
        assert!(lease.issue(|| panic!()).is_err());
        lease.release(&client).await.unwrap();
        assert_eq!(conn.hget::<_, _, u64>(HWM, 61).await.unwrap(), ms);
        assert!(
            !conn
                .exists::<_, bool>(format!("{SLOT_KEY_PREFIX}61"))
                .await
                .unwrap()
        );
        let next = claim(&client, Some(61)).await.unwrap();
        assert_eq!(next.lock().unwrap().lower, ms);
        next.close(1).unwrap();
        next.release(&client).await.unwrap();
        assert_eq!(conn.hget::<_, _, u64>(HWM, 61).await.unwrap(), ms);
    }

    #[tokio::test]
    async fn k8s_readiness_stale_owner_no_release() {
        let server = PrivateRedis::initialized().await;
        let client = server.client();
        let mut conn = server.connection().await;
        let lease = claim(&client, Some(63)).await.unwrap();
        let key = format!("{SLOT_KEY_PREFIX}63");
        let prior = lease.lock().unwrap().upper;
        lease.close(0).unwrap();
        let newcomer = format!("v2:{}", Uuid::new_v4());
        let _: () = conn.pset_ex(&key, &newcomer, SLOT_TTL_MS).await.unwrap();
        assert!(lease.release(&client).await.is_err());
        assert_eq!(conn.get::<_, String>(&key).await.unwrap(), newcomer);
        assert_eq!(conn.hget::<_, _, u64>(HWM, 63).await.unwrap(), prior);
    }

    #[test]
    fn k8s_readiness_process_crash_clock_skew_takeover() {
        let test = "k8s_readiness_process_crash_clock_skew_takeover";
        if let Ok(port) = std::env::var("MEGA2_TEST_CRASH_PORT") {
            let addr = port.parse::<std::net::SocketAddr>().unwrap();
            assert!(addr.ip().is_loopback());
            let client = Client::open(format!("redis://{addr}")).unwrap();
            runtime()
                .block_on(start_worker(client, Some(53), &CancellationToken::new()))
                .unwrap();
            assert_eq!((id_generator::try_next_id().unwrap() >> 8) & 63, 53);
            std::process::exit(77);
        }
        let rt = runtime();
        let server = rt.block_on(PrivateRedis::initialized());
        let child = Command::new(std::env::current_exe().unwrap())
            .args([
                &format!("{}::{test}", module_path!().split_once("::").unwrap().1),
                "--exact",
            ])
            .env(
                "MEGA2_TEST_CRASH_PORT",
                server.url.strip_prefix("redis://").unwrap(),
            )
            .output()
            .unwrap();
        assert_eq!(child.status.code(), Some(77));
        rt.block_on(async {
            let client = server.client();
            let mut conn = server.connection().await;
            let key = format!("{SLOT_KEY_PREFIX}53");
            let high = conn.hget::<_, _, u64>(HWM, 53).await.unwrap();
            assert!(conn.pttl::<_, i64>(&key).await.unwrap() > 0);
            assert!(claim(&client, Some(53)).await.is_err());
            let deadline = Instant::now() + Duration::from_secs(35);
            while conn.exists::<_, bool>(&key).await.unwrap() {
                assert!(Instant::now() < deadline);
                sleep(Duration::from_millis(30)).await;
            }
            let mut session = Session::open_for(&client, None).await.unwrap();
            for skew in [high - 2_000, high] {
                let result = session
                    .command("claim", "v2:test")
                    .arg(53)
                    .arg(53)
                    .arg(skew)
                    .arg(reserve_until(skew).unwrap())
                    .query_async::<(i32, u64, u64)>(&mut session.conn)
                    .await
                    .unwrap();
                assert_eq!(result, (-1, 0, 0));
            }
            while tick(SystemTime::now()).unwrap() <= high {
                assert!(Instant::now() < deadline);
                sleep(Duration::from_millis(10)).await;
            }
            let owner = claim(&client, Some(53)).await.unwrap();
            assert_eq!(owner.lock().unwrap().lower, high);
            let now = tick(SystemTime::now()).unwrap();
            let id = owner.issue(|| encoded(now, 53, 5)).unwrap();
            assert!((id >> SHIFT) as u64 > high);
        });
    }
}
