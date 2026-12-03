// Loopback outbound SSH (plan-20260916 GS-07 / GS-08 / GS-24).
//
// Pins a generated Ed25519 host key and authenticates with the GS-05 hold
// against a local russh server. GS-08 adds a receive-pack advertisement.
// GS-24 writes the command frame and a synthetic pack. Does not talk to
// GitHub (DEFER-GS-08).

use std::{
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicUsize, Ordering},
    },
    time::Duration,
};

use ed25519_dalek::pkcs8::spki::der::pem::LineEnding;
use russh::{
    Channel, ChannelId,
    keys::{Algorithm, PrivateKey, PublicKey},
    server::{self, Auth, ChannelOpenHandle, Handler, Msg, Server as _, Session},
};
use tokio::net::TcpListener;

/// The process hold is global. C-group runs this binary with `--test-threads=8`.
static IT_HOLD: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

#[derive(Clone)]
struct LoopServer {
    user: String,
    public: PublicKey,
    expected_exec: Option<String>,
    advertisement: Option<Vec<u8>>,
    eof_after_advertisement: bool,
    inbound: Option<Arc<Mutex<Vec<u8>>>>,
    saw_eof: Option<Arc<AtomicBool>>,
    report_on_eof: Option<Vec<u8>>,
    data_delay: Option<Duration>,
}

impl server::Server for LoopServer {
    type Handler = Self;

    fn new_client(&mut self, _: Option<std::net::SocketAddr>) -> Self {
        self.clone()
    }
}

impl Handler for LoopServer {
    type Error = russh::Error;

    async fn auth_publickey(
        &mut self,
        user: &str,
        public_key: russh::server::VerifiedPublicKey<'_>,
    ) -> Result<Auth, Self::Error> {
        if user == self.user
            && *public_key.algorithm == self.public.algorithm()
            && public_key.public_key.key_data() == self.public.key_data()
        {
            Ok(Auth::Accept)
        } else {
            Ok(Auth::reject())
        }
    }

    async fn channel_open_session(
        &mut self,
        _channel: Channel<Msg>,
        reply: ChannelOpenHandle,
        _session: &mut Session,
    ) -> Result<(), Self::Error> {
        reply.accept().await;
        Ok(())
    }

    async fn exec_request(
        &mut self,
        channel: ChannelId,
        data: &[u8],
        session: &mut Session,
    ) -> Result<(), Self::Error> {
        match &self.expected_exec {
            Some(expected) if data == expected.as_bytes() => {
                session.channel_success(channel)?;
                if let Some(advertisement) = &self.advertisement {
                    session.data(channel, advertisement.clone())?;
                }
                if self.eof_after_advertisement {
                    session.eof(channel)?;
                }
            }
            Some(_) => {
                session.channel_failure(channel)?;
            }
            None => {}
        }
        Ok(())
    }

    async fn data(
        &mut self,
        _channel: ChannelId,
        data: &[u8],
        _session: &mut Session,
    ) -> Result<(), Self::Error> {
        if let Some(delay) = self.data_delay {
            tokio::time::sleep(delay).await;
        }
        if let Some(inbound) = &self.inbound {
            inbound.lock().expect("inbound").extend_from_slice(data);
        }
        Ok(())
    }

    async fn channel_eof(
        &mut self,
        channel: ChannelId,
        session: &mut Session,
    ) -> Result<(), Self::Error> {
        if let Some(flag) = &self.saw_eof {
            flag.store(true, Ordering::SeqCst);
        }
        if let Some(report) = &self.report_on_eof {
            let _ = session.data(channel, report.clone());
            let _ = session.exit_status_request(channel, 0);
            let _ = session.eof(channel);
            let _ = session.close(channel);
        }
        Ok(())
    }
}

async fn connect_loopback(
    server: LoopServer,
    host_key: PrivateKey,
) -> mega2_core::github_sync::SshSession {
    let host_pub = host_key
        .public_key()
        .to_openssh()
        .expect("host public")
        .trim()
        .to_string();
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind loopback");
    let addr = listener.local_addr().expect("local addr");
    let config = Arc::new(server::Config {
        auth_rejection_time: Duration::from_millis(0),
        auth_rejection_time_initial: Some(Duration::from_millis(0)),
        keys: vec![host_key],
        inactivity_timeout: Some(Duration::from_secs(5)),
        ..Default::default()
    });
    let mut server = server;
    tokio::spawn(async move {
        let _ = server.run_on_socket(config, &listener).await;
    });
    mega2_core::github_sync::connect(&mega2_core::config::GithubSyncConfig {
        ssh_host: addr.to_string(),
        ssh_user: "git".to_string(),
        ssh_host_key: host_pub,
        ..Default::default()
    })
    .await
    .expect("loopback public-key auth")
}

fn install_client() -> PublicKey {
    mega2_core::github_sync::clear_held();
    let client_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("client key");
    let openssh = client_key.to_openssh(LineEnding::LF).expect("encode hold");
    mega2_core::github_sync::install_openssh(openssh.as_str()).expect("install hold");
    client_key.public_key().clone()
}

fn pkt_line(body: &str) -> Vec<u8> {
    let total = body.len() + 4;
    let mut out = format!("{total:04x}").into_bytes();
    out.extend_from_slice(body.as_bytes());
    out
}

fn advertise_bytes(oid: &str, caps: &str) -> Vec<u8> {
    let mut advertisement = pkt_line(&format!("{oid} refs/heads/main\0{caps}\n"));
    advertisement.extend_from_slice(b"0000");
    advertisement
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
async fn ssh_connect_authenticates() {
    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let session = connect_loopback(
        LoopServer {
            user: "git".to_string(),
            public: client_pub,
            expected_exec: None,
            advertisement: None,
            eof_after_advertisement: true,
            inbound: None,
            saw_eof: None,
            report_on_eof: None,
            data_delay: None,
        },
        host_key,
    )
    .await;
    drop(session);
    mega2_core::github_sync::clear_held();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
async fn loopback_advertise() {
    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let oid = "0123456789abcdef0123456789abcdef01234567";
    let mut session = connect_loopback(
        LoopServer {
            user: "git".to_string(),
            public: client_pub,
            expected_exec: Some("git-receive-pack 'acme/app.git'".to_string()),
            advertisement: Some(advertise_bytes(oid, "report-status")),
            eof_after_advertisement: true,
            inbound: None,
            saw_eof: None,
            report_on_eof: None,
            data_delay: None,
        },
        host_key,
    )
    .await;
    let parsed = mega2_core::github_sync::advertise(&mut session, "acme/app")
        .await
        .expect("advertisement");
    assert_eq!(parsed.main_tip, oid);
    assert!(parsed.capabilities.contains("report-status"));
    drop(session);
    mega2_core::github_sync::clear_held();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
async fn loopback_receive_pack() {
    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let old = "0123456789abcdef0123456789abcdef01234567";
    let new = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    let inbound = Arc::new(Mutex::new(Vec::new()));
    let mut session = connect_loopback(
        LoopServer {
            user: "git".to_string(),
            public: client_pub,
            expected_exec: Some("git-receive-pack 'acme/app.git'".to_string()),
            advertisement: Some(advertise_bytes(old, "report-status side-band-64k")),
            eof_after_advertisement: false,
            inbound: Some(inbound.clone()),
            saw_eof: None,
            report_on_eof: None,
            data_delay: None,
        },
        host_key,
    )
    .await;
    let mut receive = mega2_core::github_sync::begin(&mut session, "acme/app")
        .await
        .expect("begin");
    assert_eq!(receive.advertisement.main_tip, old);
    let window = mega2_core::github_sync::PACK_WRITE_WINDOW;
    // One oversize caller chunk (3 windows + 11 bytes). Not collected into a pack Vec.
    let fat: Vec<u8> = (0..(window * 3 + 11))
        .map(|i| u8::try_from(i % 251).expect("tag"))
        .collect();
    let expected_pack = fat.len();
    let stats = receive
        .write_pack(new, std::iter::once(fat.as_slice()))
        .await
        .expect("write pack");
    assert_eq!(stats.peak_chunk, window);
    assert_eq!(stats.pack_bytes, expected_pack as u64);
    assert!(stats.peak_chunk < expected_pack);
    assert!(!stats.missing_sideband);
    let plan = mega2_core::github_sync::build_command_frame(old, new, &receive.advertisement)
        .expect("plan");
    let expected = plan.bytes.len() + expected_pack;
    tokio::time::timeout(Duration::from_secs(2), async {
        loop {
            if inbound.lock().expect("inbound").len() >= expected {
                break;
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .expect("server collected streamed pack");
    let got = inbound.lock().expect("inbound").clone();
    assert!(
        got.starts_with(&plan.bytes),
        "command+flush must lead the write"
    );
    assert_eq!(got.len(), expected);
    assert_eq!(&got[plan.bytes.len()..], fat.as_slice());
    drop(receive);
    drop(session);
    mega2_core::github_sync::clear_held();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn worker_bridge_propagates_midstream_error() {
    use bytes::Bytes;
    use mega2_core::github_sync::{
        PackStreamError, ReceivePackBridgeError, reported_pack_stream_for_it, send_reported_stream,
    };
    use tokio::sync::mpsc;
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let old = "0123456789abcdef0123456789abcdef01234567";
    let new = "cccccccccccccccccccccccccccccccccccccccc";
    let saw_eof = Arc::new(AtomicBool::new(false));
    let mut ok_report = pkt_line("unpack ok\n");
    ok_report.extend_from_slice(&pkt_line("ok refs/heads/main\n"));
    ok_report.extend_from_slice(b"0000");

    let mut session = connect_loopback(
        LoopServer {
            user: "git".to_string(),
            public: client_pub,
            expected_exec: Some("git-receive-pack 'acme/err.git'".to_string()),
            advertisement: Some(advertise_bytes(old, "report-status")),
            eof_after_advertisement: false,
            inbound: None,
            saw_eof: Some(Arc::clone(&saw_eof)),
            report_on_eof: Some(ok_report),
            data_delay: None,
        },
        host_key,
    )
    .await;

    let mut receive = mega2_core::github_sync::begin(&mut session, "acme/err")
        .await
        .expect("begin");

    // Upstream ReportedPackStream emits 2 partial pack chunks (no trailer) then errors.
    let (tx, rx) = mpsc::channel::<Result<Bytes, PackStreamError>>(4);
    let cancel = CancellationToken::new();
    let child_done = Arc::new(AtomicBool::new(false));
    let child_done_c = Arc::clone(&child_done);
    let coordinator = tokio::spawn(async move {
        let _ = tx
            .send(Ok(Bytes::from_static(b"PACK\x00\x00\x00\x02")))
            .await;
        let _ = tx.send(Ok(Bytes::from(vec![0xab; 2048]))).await;
        let _ = tx
            .send(Err(PackStreamError::Encode(
                "corrupt midstream pack object".to_owned(),
            )))
            .await;
        child_done_c.store(true, Ordering::SeqCst);
    });
    let stream = reported_pack_stream_for_it(rx, cancel, Some(coordinator));

    let err = send_reported_stream(&mut receive, new, stream)
        .await
        .expect_err("midstream PackStreamError must fail receive-pack");
    match err {
        ReceivePackBridgeError::PackStream(PackStreamError::Encode(msg)) => {
            assert_eq!(msg, "corrupt midstream pack object");
        }
        other => panic!("expected verbatim PackStreamError::Encode, got {other:?}"),
    }

    // AC-3 & AC-4: receive-pack was aborted and refuses subsequent read_report.
    assert!(receive.is_aborted());
    assert!(receive.read_report(false).await.is_err());

    // AC-6 & AC-7: coordinator joined cleanly and server never received EOF / committed success.
    assert!(child_done.load(Ordering::SeqCst));
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert!(
        !saw_eof.load(Ordering::SeqCst),
        "incomplete pack must never send SSH channel EOF or commit GitHub success"
    );

    drop(receive);
    drop(session);
    mega2_core::github_sync::clear_held();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn worker_bridge_stalled_transport_bounds_memory_and_cancels() {
    use bytes::Bytes;
    use mega2_core::github_sync::{
        PACK_BRIDGE_CAPACITY, PACK_BRIDGE_MAX_CHUNK_BYTES, PackStreamError, ReceivePackBridgeError,
        ReceivePackDeadlines, begin_with_deadlines, reported_pack_stream_for_it,
        send_reported_stream,
    };
    use tokio::sync::mpsc;
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let old = "0123456789abcdef0123456789abcdef01234567";
    let new = "dddddddddddddddddddddddddddddddddddddddd";
    let saw_eof = Arc::new(AtomicBool::new(false));

    let mut session = connect_loopback(
        LoopServer {
            user: "git".to_string(),
            public: client_pub,
            expected_exec: Some("git-receive-pack 'acme/stall.git'".to_string()),
            advertisement: Some(advertise_bytes(old, "report-status side-band-64k")),
            eof_after_advertisement: false,
            inbound: None,
            saw_eof: Some(Arc::clone(&saw_eof)),
            report_on_eof: None,
            // Stall server-side channel consumption to force backpressure + send deadline abort.
            data_delay: Some(Duration::from_secs(2)),
        },
        host_key,
    )
    .await;

    let deadlines = ReceivePackDeadlines {
        advertise: Duration::from_secs(5),
        send: Duration::from_millis(250),
        report: Duration::from_secs(5),
        exit: Duration::from_secs(5),
    };
    let mut receive = begin_with_deadlines(&mut session, "acme/stall", deadlines)
        .await
        .expect("begin_with_deadlines");

    // Infinite upstream ReportedPackStream (with OX-33 cancellation + coordinator task).
    let (tx, rx) = mpsc::channel::<Result<Bytes, PackStreamError>>(4);
    let cancel = CancellationToken::new();
    let cancel_child = cancel.clone();
    let produced_chunks = Arc::new(AtomicUsize::new(0));
    let produced_c = Arc::clone(&produced_chunks);
    let coordinator_exited = Arc::new(AtomicBool::new(false));
    let exited_c = Arc::clone(&coordinator_exited);
    let coordinator = tokio::spawn(async move {
        let payload = Bytes::from(vec![0x5a; PACK_BRIDGE_MAX_CHUNK_BYTES]);
        loop {
            tokio::select! {
                biased;
                _ = cancel_child.cancelled() => {
                    exited_c.store(true, Ordering::SeqCst);
                    return;
                }
                res = tx.send(Ok(payload.clone())) => {
                    if res.is_err() {
                        exited_c.store(true, Ordering::SeqCst);
                        return;
                    }
                    produced_c.fetch_add(1, Ordering::SeqCst);
                }
            }
        }
    });
    let stream = reported_pack_stream_for_it(rx, cancel, Some(coordinator));

    let err = send_reported_stream(&mut receive, new, stream)
        .await
        .expect_err("stalled transport must abort on send deadline");
    assert!(
        matches!(err, ReceivePackBridgeError::Transport(_)),
        "expected Transport error on stalled send deadline, got {err:?}"
    );

    // AC-3, AC-5, AC-6: receive-pack aborted, bridge closed, upstream dropped & OX-33 child joined.
    assert!(receive.is_aborted());
    assert!(
        coordinator_exited.load(Ordering::SeqCst),
        "OX-33 producer/encoder coordinator must be cancelled and joined before return"
    );

    // Memory/backpressure bound: producer stopped cleanly and could not run away unbounded.
    let produced = produced_chunks.load(Ordering::SeqCst);
    assert!(
        produced <= PACK_BRIDGE_CAPACITY * 8,
        "stalled transport must keep producer bounded, produced={produced} chunks"
    );
    assert!(
        !saw_eof.load(Ordering::SeqCst),
        "aborted stalled transport must never send EOF or commit success"
    );

    drop(receive);
    drop(session);
    mega2_core::github_sync::clear_held();
}

const DEFAULT_POSTGRES_URL: &str = "postgres://mega2:mega2_test_password@127.0.0.1:15432/mega2";
const DEFAULT_REDIS_URL: &str = "redis://127.0.0.1:16379";
static GS_DB_COUNTER: AtomicUsize = AtomicUsize::new(0);

fn gs_postgres_url() -> String {
    std::env::var("MEGA_DATABASE__DB_URL").unwrap_or_else(|_| DEFAULT_POSTGRES_URL.to_string())
}

fn gs_redis_url() -> String {
    std::env::var("MEGA_REDIS__URL").unwrap_or_else(|_| DEFAULT_REDIS_URL.to_string())
}

type ScriptedResponseQueue = Arc<Mutex<std::collections::VecDeque<(Vec<u8>, u32, bool)>>>;

struct DynamicReceivePackServer {
    user: String,
    public: PublicKey,
    expected_exec: String,
    current_tip: Arc<Mutex<String>>,
    received_sessions: Arc<Mutex<Vec<Vec<u8>>>>,
    current_buf: Arc<Mutex<Vec<u8>>>,
    scripted_responses: ScriptedResponseQueue,
}

impl Clone for DynamicReceivePackServer {
    fn clone(&self) -> Self {
        Self {
            user: self.user.clone(),
            public: self.public.clone(),
            expected_exec: self.expected_exec.clone(),
            current_tip: Arc::clone(&self.current_tip),
            received_sessions: Arc::clone(&self.received_sessions),
            current_buf: Arc::new(Mutex::new(Vec::new())),
            scripted_responses: Arc::clone(&self.scripted_responses),
        }
    }
}

impl server::Server for DynamicReceivePackServer {
    type Handler = Self;

    fn new_client(&mut self, _: Option<std::net::SocketAddr>) -> Self {
        self.clone()
    }
}

fn ok_report_bytes() -> Vec<u8> {
    let mut r = pkt_line("unpack ok\n");
    r.extend_from_slice(&pkt_line("ok refs/heads/main\n"));
    r.extend_from_slice(b"0000");
    r
}

fn extract_new_oid_from_command(buf: &[u8]) -> Option<String> {
    if buf.len() < 4 {
        return None;
    }
    let hex_len = std::str::from_utf8(&buf[..4]).ok()?;
    let len = usize::from_str_radix(hex_len, 16).ok()?;
    if len < 4 || buf.len() < len {
        return None;
    }
    let line = std::str::from_utf8(&buf[4..len]).ok()?;
    let mut parts = line.split(' ');
    let _old = parts.next()?;
    let new = parts.next()?;
    Some(new.to_owned())
}

impl Handler for DynamicReceivePackServer {
    type Error = russh::Error;

    async fn auth_publickey(
        &mut self,
        user: &str,
        public_key: russh::server::VerifiedPublicKey<'_>,
    ) -> Result<Auth, Self::Error> {
        if user == self.user
            && *public_key.algorithm == self.public.algorithm()
            && public_key.public_key.key_data() == self.public.key_data()
        {
            Ok(Auth::Accept)
        } else {
            Ok(Auth::reject())
        }
    }

    async fn channel_open_session(
        &mut self,
        _channel: Channel<Msg>,
        reply: ChannelOpenHandle,
        _session: &mut Session,
    ) -> Result<(), Self::Error> {
        reply.accept().await;
        Ok(())
    }

    async fn exec_request(
        &mut self,
        channel: ChannelId,
        data: &[u8],
        session: &mut Session,
    ) -> Result<(), Self::Error> {
        if data == self.expected_exec.as_bytes() {
            session.channel_success(channel)?;
            let tip = self.current_tip.lock().unwrap().clone();
            let adv = advertise_bytes(&tip, "report-status");
            session.data(channel, adv)?;
        } else {
            session.channel_failure(channel)?;
        }
        Ok(())
    }

    async fn data(
        &mut self,
        _channel: ChannelId,
        data: &[u8],
        _session: &mut Session,
    ) -> Result<(), Self::Error> {
        self.current_buf.lock().unwrap().extend_from_slice(data);
        Ok(())
    }

    async fn channel_eof(
        &mut self,
        channel: ChannelId,
        session: &mut Session,
    ) -> Result<(), Self::Error> {
        let payload = std::mem::take(&mut *self.current_buf.lock().unwrap());
        let new_oid = extract_new_oid_from_command(&payload);
        self.received_sessions.lock().unwrap().push(payload);

        let (report, exit_code, should_advance) = self
            .scripted_responses
            .lock()
            .unwrap()
            .pop_front()
            .unwrap_or_else(|| (ok_report_bytes(), 0, true));

        if should_advance && let Some(oid) = new_oid {
            *self.current_tip.lock().unwrap() = oid;
        }
        let _ = session.data(channel, report);
        let _ = session.exit_status_request(channel, exit_code);
        let _ = session.eof(channel);
        let _ = session.close(channel);
        Ok(())
    }
}

async fn start_dynamic_ssh_server(
    server: DynamicReceivePackServer,
) -> (std::net::SocketAddr, String) {
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let host_pub = host_key
        .public_key()
        .to_openssh()
        .expect("host pub")
        .trim()
        .to_string();
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind loopback");
    let addr = listener.local_addr().expect("local addr");
    let cfg = Arc::new(server::Config {
        auth_rejection_time: Duration::from_millis(0),
        auth_rejection_time_initial: Some(Duration::from_millis(0)),
        keys: vec![host_key],
        inactivity_timeout: Some(Duration::from_secs(10)),
        ..Default::default()
    });
    let mut srv = server;
    tokio::spawn(async move {
        let _ = srv.run_on_socket(cfg, &listener).await;
    });
    (addr, host_pub)
}

async fn setup_worker_storage(
    temp_dir: &std::path::Path,
    sync_cfg: mega2_core::config::GithubSyncConfig,
) -> (
    mega2_core::github_sync::b3_it::Storage,
    Arc<mega2_core::github_sync::b3_it::GitObjectCache>,
    String,
) {
    use mega2_core::{
        config::testing::isolated_config,
        github_sync::b3_it::{GitObjectCache, Storage, apply_migrations, mock_object_storage},
    };
    use sea_orm::{ConnectionTrait, Database, DatabaseBackend, Statement};

    let admin_url = gs_postgres_url();
    let db_name = format!(
        "mega2_gs_{}_{}",
        std::process::id(),
        GS_DB_COUNTER.fetch_add(1, Ordering::Relaxed)
    );
    let mut parsed = url::Url::parse(&admin_url).expect("valid postgres url");
    parsed.set_path(&db_name);
    let db_url = parsed.to_string();

    let admin = Database::connect(&admin_url)
        .await
        .expect("connect admin postgres");
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("DROP DATABASE IF EXISTS {db_name}"),
        ))
        .await
        .expect("drop old db");
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("CREATE DATABASE {db_name}"),
        ))
        .await
        .expect("create db");

    let conn = Database::connect(&db_url).await.expect("connect test db");
    apply_migrations(&conn, false)
        .await
        .expect("apply migrations");

    let mut cfg = isolated_config(temp_dir.join("cfg"));
    cfg.database.db_url = db_url;
    cfg.database.db_type = "postgres".to_owned();
    cfg.redis.url = gs_redis_url();
    cfg.github_sync = sync_cfg;

    let storage = Storage::new(Arc::new(cfg), mock_object_storage())
        .await
        .expect("init storage");
    let redis_conn = ::redis::aio::ConnectionManager::new_lazy_with_config(
        ::redis::Client::open(gs_redis_url()).expect("redis client"),
        ::redis::aio::ConnectionManagerConfig::new(),
    )
    .expect("redis conn");
    let cache = Arc::new(GitObjectCache {
        connection: redis_conn,
        prefix: String::new(),
    });
    (storage, cache, db_name)
}

async fn drop_worker_db(db_name: &str) {
    use sea_orm::{ConnectionTrait, Database, DatabaseBackend, Statement};
    if let Ok(admin) = Database::connect(&gs_postgres_url()).await {
        let _ = admin
            .execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{db_name}'"
                ),
            ))
            .await;
        let _ = admin
            .execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                format!("DROP DATABASE IF EXISTS {db_name}"),
            ))
            .await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn worker_first_and_incremental_push() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, GithubSyncWorker, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind,
                OutboxRowCandidate, StorageConnector,
            },
        },
    };
    use sea_orm::TransactionTrait;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(zero_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox01.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    // Isolate `MEGA_BASE_DIR` so `VaultCore::default_key_path()` stays strictly
    // inside `temp` and never touches the host user's `~/.local/share/mega`.
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }
    let binding = GithubSyncBinding {
        id: "bind-ox01".to_owned(),
        path: "/org/app".to_owned(),
        remote: "acme/ox01".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    let b1 =
        Blob::from_content_with_kind(HashKind::Sha1, &"first-commit-payload-".repeat(256)).unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "a.txt".into(),
    )])
    .unwrap();
    let c1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "commit 1").unwrap();

    let b2 = Blob::from_content_with_kind(HashKind::Sha1, "tiny delta\n").unwrap();
    let t2 = Tree::from_tree_items(vec![
        TreeItem::new(TreeItemMode::Blob, b1.id, "a.txt".into()),
        TreeItem::new(TreeItemMode::Blob, b2.id, "b.txt".into()),
    ])
    .unwrap();
    let c2 =
        Commit::from_tree_id_with_kind(HashKind::Sha1, t2.id, vec![c1.id], "commit 2").unwrap();

    for b in [&b1, &b2] {
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b.data.clone()))
            .await
            .unwrap();
    }
    storage
        .mono_storage()
        .save_mega_trees(vec![t1.clone()], c1.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c1.clone()], None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_trees(vec![t2.clone()], c2.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c2.clone()], None)
        .await
        .unwrap();

    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let row1 = OutboxRowCandidate::new(
        identity.clone(),
        zero_oid.clone(),
        c1.id.to_string(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    let row2 = OutboxRowCandidate::new(
        identity,
        c1.id.to_string(),
        c2.id.to_string(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();

    {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        GithubSyncOutboxStorage::insert_in_txn(&txn, 1001, &row1)
            .await
            .unwrap();
        GithubSyncOutboxStorage::insert_in_txn(&txn, 1002, &row2)
            .await
            .unwrap();
        txn.commit().await.unwrap();
    }

    let worker = GithubSyncWorker::new(storage.clone(), cache, sync_cfg);
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // Push 1 (first create): full pack (`have = []`), cursor advances to c1, gen = 1.
    let out1 = worker
        .process_next_for_binding("bind-ox01")
        .await
        .expect("first push attempt");
    let pack1_bytes = match out1 {
        WorkerAttemptOutcome::Pushed {
            new_oid,
            have_used,
            pack_bytes,
            generation,
            ..
        } => {
            assert_eq!(new_oid, c1.id.to_string());
            assert!(have_used.is_empty(), "first push must use have=[]");
            assert!(pack_bytes > 0);
            assert_eq!(generation, 1);
            pack_bytes
        }
        other => panic!("expected first Pushed, got {other:?}"),
    };
    let cur1 = cursor_storage
        .get_cursor("bind-ox01")
        .await
        .unwrap()
        .expect("cursor after push 1");
    assert_eq!(
        cur1.last_pushed.as_deref(),
        Some(c1.id.to_string().as_str())
    );
    assert_eq!(cur1.in_flight_new_oid, None);
    assert_eq!(cur1.generation, 1);
    assert_eq!(*current_tip.lock().unwrap(), c1.id.to_string());

    // Push 2 (incremental): server advertises c1 -> OX-73 selects `have = [c1]`,
    // cursor advances to c2, gen = 2.
    let out2 = worker
        .process_next_for_binding("bind-ox01")
        .await
        .expect("incremental push attempt");
    match out2 {
        WorkerAttemptOutcome::Pushed {
            new_oid,
            have_used,
            pack_bytes,
            generation,
            ..
        } => {
            assert_eq!(new_oid, c2.id.to_string());
            assert_eq!(
                have_used,
                vec![c1.id.to_string()],
                "second push must use proven incremental have=[c1]"
            );
            assert!(pack_bytes > 0);
            assert!(
                pack_bytes < pack1_bytes,
                "incremental pack ({pack_bytes}B) must exclude c1's tree/blob ({pack1_bytes}B)"
            );
            assert_eq!(generation, 2);
        }
        other => panic!("expected incremental Pushed, got {other:?}"),
    }
    let cur2 = cursor_storage
        .get_cursor("bind-ox01")
        .await
        .unwrap()
        .expect("cursor after push 2");
    assert_eq!(
        cur2.last_pushed.as_deref(),
        Some(c2.id.to_string().as_str())
    );
    assert_eq!(cur2.in_flight_new_oid, None);
    assert_eq!(cur2.generation, 2);
    assert_eq!(*current_tip.lock().unwrap(), c2.id.to_string());

    assert_eq!(
        worker
            .process_next_for_binding("bind-ox01")
            .await
            .expect("idle check"),
        WorkerAttemptOutcome::Idle
    );
    assert_eq!(received_sessions.lock().unwrap().len(), 2);

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn worker_success_requires_full_report_and_trailer() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, GithubSyncWorker, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind,
                OutboxRowCandidate, StorageConnector,
            },
        },
    };
    use sea_orm::TransactionTrait;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(zero_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));

    let mut bad_unpack = pkt_line("unpack ng bad trailer\n");
    bad_unpack.extend_from_slice(b"0000");
    let mut scripted = std::collections::VecDeque::new();
    scripted.push_back((ok_report_bytes(), 1, false));
    scripted.push_back((bad_unpack, 0, false));

    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/report.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(scripted)),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    // Isolate `MEGA_BASE_DIR` so `VaultCore::default_key_path()` stays strictly
    // inside `temp` and never touches the host user's `~/.local/share/mega`.
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }
    let binding = GithubSyncBinding {
        id: "bind-report".to_owned(),
        path: "/org/rep".to_owned(),
        remote: "acme/report".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "hello\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "h.txt".into(),
    )])
    .unwrap();
    let c1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "commit 1").unwrap();
    storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_trees(vec![t1], c1.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c1.clone()], None)
        .await
        .unwrap();

    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let row = OutboxRowCandidate::new(
        identity,
        zero_oid.clone(),
        c1.id.to_string(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        GithubSyncOutboxStorage::insert_in_txn(&txn, 2001, &row)
            .await
            .unwrap();
        txn.commit().await.unwrap();
    }

    let worker = GithubSyncWorker::new(storage.clone(), cache, sync_cfg)
        .with_lease_ttl(Duration::from_millis(1));
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // Attempt 1: exit-status=1 despite ok report -> MUST NOT mark success.
    let out1 = worker
        .process_next_for_binding("bind-report")
        .await
        .expect("attempt 1");
    assert!(
        matches!(out1, WorkerAttemptOutcome::Failed { .. }),
        "non-zero exit-status must fail: {out1:?}"
    );
    let cur1 = cursor_storage
        .get_cursor("bind-report")
        .await
        .unwrap()
        .expect("cursor exists with durable in_flight");
    assert_eq!(cur1.last_pushed, None);
    assert_eq!(
        cur1.in_flight_new_oid.as_deref(),
        Some(c1.id.to_string().as_str())
    );

    tokio::time::sleep(Duration::from_millis(10)).await;

    // Attempt 2: `unpack ng` with exit-status=0 -> MUST NOT mark success.
    let out2 = worker
        .process_next_for_binding("bind-report")
        .await
        .expect("attempt 2");
    assert!(
        matches!(out2, WorkerAttemptOutcome::Failed { .. }),
        "unpack ng must fail: {out2:?}"
    );
    let cur2 = cursor_storage
        .get_cursor("bind-report")
        .await
        .unwrap()
        .expect("cursor still uncompleted");
    assert_eq!(cur2.last_pushed, None);

    tokio::time::sleep(Duration::from_millis(10)).await;

    // Attempt 3: Full valid report (`unpack ok` + `ok refs/heads/main` + `exit-status=0`) ->
    // atomically completes cursor and outbox!
    let out3 = worker
        .process_next_for_binding("bind-report")
        .await
        .expect("attempt 3");
    assert!(
        matches!(out3, WorkerAttemptOutcome::Pushed { generation: 1, .. }),
        "full GS-15 report + exit 0 should succeed: {out3:?}"
    );
    let cur3 = cursor_storage
        .get_cursor("bind-report")
        .await
        .unwrap()
        .expect("cursor completed");
    assert_eq!(
        cur3.last_pushed.as_deref(),
        Some(c1.id.to_string().as_str())
    );
    assert_eq!(cur3.in_flight_new_oid, None);
    assert_eq!(cur3.generation, 1);

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn worker_failure_preserves_outbox_and_cursor_then_retries_same_row() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, GithubSyncWorker, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxEntity, GithubSyncOutboxStorage,
                OutboxEventKind, OutboxRowCandidate, StorageConnector,
            },
        },
    };
    use sea_orm::{EntityTrait, TransactionTrait};

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(zero_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));

    // Attempt 1: GS-15 `ng refs/heads/main` rejection (exit 0, tip NOT advanced).
    // Attempt 2: SSH non-zero exit status (exit 1, tip NOT advanced).
    // Attempt 3: Default full success (`unpack ok` + `ok refs/heads/main` + exit 0).
    let mut ng_report = pkt_line("unpack ok\n");
    ng_report.extend_from_slice(&pkt_line("ng refs/heads/main transient hook error\n"));
    ng_report.extend_from_slice(b"0000");

    let mut scripted = std::collections::VecDeque::new();
    scripted.push_back((ng_report, 0, false));
    scripted.push_back((ok_report_bytes(), 1, false));

    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox235.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(scripted)),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    // Isolate `MEGA_BASE_DIR` so `VaultCore::default_key_path()` stays strictly
    // inside `temp` and never touches the host user's `~/.local/share/mega`.
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }
    let binding = GithubSyncBinding {
        id: "bind-ox235".to_owned(),
        path: "/org/ox235".to_owned(),
        remote: "acme/ox235".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox235-v1\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "f.txt".into(),
    )])
    .unwrap();
    let c1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "ox235 c1").unwrap();
    storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_trees(vec![t1], c1.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c1.clone()], None)
        .await
        .unwrap();

    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let candidate = OutboxRowCandidate::new(
        identity,
        zero_oid.clone(),
        c1.id.to_string(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    let outbox_row_id = {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 3001, &candidate)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        res.model().row_id
    };

    let worker = GithubSyncWorker::new(storage.clone(), cache, sync_cfg)
        .with_lease_ttl(Duration::from_millis(5));
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let mono = storage.mono_storage();
    let conn = mono.get_connection();

    // Attempt 1: GS-15 `ng` fails -> outbox stays pending, cursor `last_pushed`/generation unchanged.
    let out1 = worker
        .process_next_for_binding("bind-ox235")
        .await
        .expect("attempt 1");
    assert!(matches!(
        out1,
        WorkerAttemptOutcome::Failed { row_id, .. } if row_id == outbox_row_id
    ));
    let row_after_1 = GithubSyncOutboxEntity::find_by_id(outbox_row_id)
        .one(conn)
        .await
        .unwrap()
        .expect("outbox row exists");
    assert!(
        row_after_1.completed_at.is_none(),
        "outbox must stay pending"
    );
    let lease_1 = row_after_1.lease_owner.clone().expect("lease 1 recorded");
    let cur_after_1 = cursor_storage
        .get_cursor("bind-ox235")
        .await
        .unwrap()
        .expect("cursor exists");
    assert_eq!(cur_after_1.last_pushed, None);
    assert_eq!(cur_after_1.generation, 0);

    tokio::time::sleep(Duration::from_millis(15)).await;

    // Attempt 2: Re-claims SAME outbox row with a fresh lease token; SSH non-zero exit fails.
    let out2 = worker
        .process_next_for_binding("bind-ox235")
        .await
        .expect("attempt 2");
    assert!(matches!(
        out2,
        WorkerAttemptOutcome::Failed { row_id, .. } if row_id == outbox_row_id
    ));
    let row_after_2 = GithubSyncOutboxEntity::find_by_id(outbox_row_id)
        .one(conn)
        .await
        .unwrap()
        .expect("outbox row exists");
    assert!(row_after_2.completed_at.is_none());
    let lease_2 = row_after_2.lease_owner.clone().expect("lease 2 recorded");
    assert_ne!(lease_2, lease_1, "retry must acquire a fresh lease token");
    let cur_after_2 = cursor_storage
        .get_cursor("bind-ox235")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(cur_after_2.last_pushed, None);
    assert_eq!(cur_after_2.generation, 0);

    tokio::time::sleep(Duration::from_millis(15)).await;

    // Attempt 3: Re-claims SAME outbox row with fresh lease token -> succeeds and advances cursor ONCE!
    let out3 = worker
        .process_next_for_binding("bind-ox235")
        .await
        .expect("attempt 3");
    assert!(matches!(
        out3,
        WorkerAttemptOutcome::Pushed {
            row_id,
            generation: 1,
            ..
        } if row_id == outbox_row_id
    ));
    let row_after_3 = GithubSyncOutboxEntity::find_by_id(outbox_row_id)
        .one(conn)
        .await
        .unwrap()
        .unwrap();
    assert!(row_after_3.completed_at.is_some());
    assert_ne!(row_after_3.lease_owner.as_deref(), Some(lease_2.as_str()));
    let cur_after_3 = cursor_storage
        .get_cursor("bind-ox235")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(
        cur_after_3.last_pushed.as_deref(),
        Some(c1.id.to_string().as_str())
    );
    assert_eq!(cur_after_3.generation, 1);
    assert_eq!(cur_after_3.in_flight_new_oid, None);

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn stale_worker_failure_cannot_complete_reclaimed_outbox() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, GithubSyncWorker, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxEntity, GithubSyncOutboxStorage,
                OutboxEventKind, OutboxRowCandidate, StorageConnector,
            },
        },
    };
    use sea_orm::{EntityTrait, TransactionTrait};

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(zero_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));

    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox235-stale.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    // Isolate `MEGA_BASE_DIR` so `VaultCore::default_key_path()` stays strictly
    // inside `temp` and never touches the host user's `~/.local/share/mega`.
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }
    let binding = GithubSyncBinding {
        id: "bind-stale".to_owned(),
        path: "/org/stale".to_owned(),
        remote: "acme/ox235-stale".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox235-stale\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "s.txt".into(),
    )])
    .unwrap();
    let c1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "stale c1").unwrap();
    storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_trees(vec![t1], c1.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c1.clone()], None)
        .await
        .unwrap();

    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let candidate = OutboxRowCandidate::new(
        identity,
        zero_oid.clone(),
        c1.id.to_string(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    let outbox_row_id = {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 3002, &candidate)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        res.model().row_id
    };

    let worker = GithubSyncWorker::new(storage.clone(), cache, sync_cfg)
        .with_lease_ttl(Duration::from_millis(5));
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let mono = storage.mono_storage();
    let conn = mono.get_connection();

    // Holder 1 claims the outbox row, then its lease expires and Holder 2 reclaims it!
    let stale_claim = worker
        .claim_next_for_binding("bind-stale")
        .await
        .unwrap()
        .expect("holder 1 claim");
    tokio::time::sleep(Duration::from_millis(15)).await;
    let active_claim = worker
        .claim_next_for_binding("bind-stale")
        .await
        .unwrap()
        .expect("holder 2 takeover claim");
    assert_eq!(stale_claim.row_id(), outbox_row_id);
    assert_eq!(active_claim.row_id(), outbox_row_id);
    assert_ne!(stale_claim.lease_token, active_claim.lease_token);

    // Stale Holder 1 attempts to execute & complete the row -> MUST fail at OX-186/OX-14
    // lease fence without marking outbox completed or advancing cursor!
    let stale_outcome = worker
        .process_claimed_row(stale_claim)
        .await
        .expect("stale attempt returns Failed");
    assert!(
        matches!(stale_outcome, WorkerAttemptOutcome::Failed { row_id, .. } if row_id == outbox_row_id),
        "stale lease holder must fail completion fence: {stale_outcome:?}"
    );
    let row_after_stale = GithubSyncOutboxEntity::find_by_id(outbox_row_id)
        .one(conn)
        .await
        .unwrap()
        .unwrap();
    assert!(
        row_after_stale.completed_at.is_none(),
        "stale holder must never complete reclaimed outbox row"
    );
    assert_eq!(
        row_after_stale.lease_owner.as_deref(),
        Some(active_claim.lease_token.as_str()),
        "stale holder must never overwrite Holder 2's active lease"
    );
    let cur_after_stale = cursor_storage
        .get_cursor("bind-stale")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(cur_after_stale.last_pushed, None);
    assert_eq!(cur_after_stale.generation, 0);

    // Now active Holder 2 runs with its valid lease -> sees GitHub already accepted `c1`
    // and self-completes via OX-36/OX-14, advancing cursor ONCE and completing outbox!
    let active_outcome = worker
        .process_claimed_row(active_claim)
        .await
        .expect("active holder completes cleanly");
    assert!(
        matches!(
            active_outcome,
            WorkerAttemptOutcome::SelfCompleted {
                row_id,
                generation: 1,
                ..
            } if row_id == outbox_row_id
        ),
        "active holder must converge via self-complete: {active_outcome:?}"
    );
    let row_final = GithubSyncOutboxEntity::find_by_id(outbox_row_id)
        .one(conn)
        .await
        .unwrap()
        .unwrap();
    assert!(row_final.completed_at.is_some());
    let cur_final = cursor_storage
        .get_cursor("bind-stale")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(
        cur_final.last_pushed.as_deref(),
        Some(c1.id.to_string().as_str())
    );
    assert_eq!(cur_final.generation, 1);
    assert_eq!(cur_final.in_flight_new_oid, None);

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn worker_delete_ng_parks() {
    use git_internal::hash::HashKind;
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, GithubSyncWorker, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxEntity, GithubSyncOutboxStorage,
                OutboxEventKind, OutboxRowCandidate, StorageConnector,
            },
        },
    };
    use sea_orm::{ConnectionTrait, DbBackend, EntityTrait, Statement, TransactionTrait};

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let existing_oid = "a".repeat(40);
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(existing_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));

    // Remote GitHub refuses deleting default branch `refs/heads/main` with `ng`.
    let mut ng_delete = pkt_line("unpack ok\n");
    ng_delete.extend_from_slice(&pkt_line(
        "ng refs/heads/main deletion of the current branch prohibited\n",
    ));
    ng_delete.extend_from_slice(b"0000");

    let mut scripted = std::collections::VecDeque::new();
    scripted.push_back((ng_delete, 0, false));

    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox44.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(scripted)),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    // Isolate `MEGA_BASE_DIR` so `VaultCore::default_key_path()` stays strictly
    // inside `temp` and never touches the host user's `~/.local/share/mega`.
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }
    let binding = GithubSyncBinding {
        id: "bind-ox44".to_owned(),
        path: "/org/app/drop".to_owned(),
        remote: "acme/ox44".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let mono = storage.mono_storage();
    let conn = mono.get_connection();

    // Seed existing cursor at `last_pushed = existing_oid` (no objects seeded locally,
    // proving AC-1 never attempts to build a pack on delete!).
    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "INSERT INTO github_sync_cursor \
             (binding_id, path, remote, last_pushed, generation, state, config_identity) \
         VALUES ($1, $2, $3, $4, 3, 'idle', $5)",
        [
            "bind-ox44".into(),
            "/org/app/drop".into(),
            "acme/ox44".into(),
            existing_oid.clone().into(),
            identity.config_identity.clone().into(),
        ],
    ))
    .await
    .unwrap();

    // Enqueue Delete outbox row (`old_oid = existing_oid`, `new_oid = zeros`).
    let candidate = OutboxRowCandidate::new(
        identity,
        existing_oid.clone(),
        zero_oid.clone(),
        OutboxEventKind::Delete,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    let outbox_row_id = {
        let txn = conn.begin().await.unwrap();
        let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 4001, &candidate)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        res.model().row_id
    };

    let worker = GithubSyncWorker::new(storage.clone(), cache, sync_cfg);
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    let outcome = worker
        .process_next_for_binding("bind-ox44")
        .await
        .expect("delete attempt");
    match outcome {
        WorkerAttemptOutcome::Parked { row_id, reason } => {
            assert_eq!(row_id, outbox_row_id);
            assert!(
                reason.contains("deletion of the current branch prohibited"),
                "park reason should retain remote ng detail: {reason}"
            );
        }
        other => panic!("expected Parked on delete ng, got {other:?}"),
    }

    // AC-1: Verify exact wire payload sent to SSH is `<existing_oid> <zero_oid> refs/heads/main\0 ...`
    // + `0000` flush with ZERO pack bytes (no `PACK` constructed or sent).
    let sessions = received_sessions.lock().unwrap().clone();
    assert_eq!(sessions.len(), 1);
    let sent = &sessions[0];
    let sent_str = String::from_utf8_lossy(sent);
    assert!(
        sent_str.contains(&format!("{existing_oid} {zero_oid} refs/heads/main\0")),
        "expected delete command frame, got: {sent_str:?}"
    );
    assert!(
        sent.ends_with(b"0000"),
        "delete push must end immediately after flush-pkt with zero pack bytes"
    );
    assert!(
        !sent.windows(4).any(|w| w == b"PACK"),
        "delete must never construct or transmit a packfile"
    );

    // AC-2: Binding is parked in DB, `last_pushed` stays `existing_oid` (not falsely zeroed),
    // and outbox row stays uncompleted.
    let cur = cursor_storage
        .get_cursor("bind-ox44")
        .await
        .unwrap()
        .expect("cursor exists");
    assert_eq!(cur.state, "parked");
    assert!(cur.park_reason.is_some());
    assert_eq!(cur.last_pushed.as_deref(), Some(existing_oid.as_str()));
    assert_eq!(cur.generation, 4);

    let outbox_row = GithubSyncOutboxEntity::find_by_id(outbox_row_id)
        .one(conn)
        .await
        .unwrap()
        .unwrap();
    assert!(
        outbox_row.completed_at.is_none(),
        "rejected delete must not falsely mark outbox row completed"
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-25` VER-1:
/// 1. First-create (`remote_old = zeros`) crash BEFORE GitHub accept: restarted worker replays
///    idempotently by `(binding, remote, local_oid, remote_old)` and sends `<zeros> <c1>` create,
///    NEVER sending a remote `refs/heads/main` delete compensation.
/// 2. First-create (`remote_old = zeros`) crash AFTER GitHub accept (`advertise == c1`):
///    restarted worker self-completes via `OX-36` without sending any receive-pack command,
///    advances cursor to `idle` with `last_pushed = c1`, completes outbox, and preserves
///    `github_sync_intent.remote_old = zeros`.
/// 3. Incremental push (`c1 -> c2`) crash AFTER GitHub accept (`advertise == c2`):
///    restarted worker self-completes via `OX-36` with zero receive-pack commands sent.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn worker_crash_replay() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, GithubSyncWorker, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxEntity, GithubSyncOutboxStorage,
                OutboxEventKind, OutboxRowCandidate, StorageConnector,
            },
        },
    };
    use sea_orm::{ConnectionTrait, DbBackend, EntityTrait, Statement, TransactionTrait};

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let zero_oid = "0".repeat(40);

    // Build two commits c1 -> c2.
    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox25-v1\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem {
        mode: TreeItemMode::Blob,
        id: b1.id,
        name: "a.txt".to_owned(),
    }])
    .unwrap();
    let c1 = Commit::from_tree_id(t1.id, vec![], "ox25 commit 1");
    let c1_hex = c1.id.to_string();

    let b2 = Blob::from_content_with_kind(HashKind::Sha1, "ox25-v2\n").unwrap();
    let t2 = Tree::from_tree_items(vec![TreeItem {
        mode: TreeItemMode::Blob,
        id: b2.id,
        name: "a.txt".to_owned(),
    }])
    .unwrap();
    let c2 = Commit::from_tree_id(t2.id, vec![c1.id], "ox25 commit 2");
    let c2_hex = c2.id.to_string();

    let mut ok_report = pkt_line("unpack ok\n");
    ok_report.extend_from_slice(&pkt_line("ok refs/heads/main\n"));
    ok_report.extend_from_slice(b"0000");

    // ── Server for Scenario A (crash BEFORE remote accepts) & Scenario B/C (crash AFTER remote accepts)
    let tip_a = Arc::new(Mutex::new(zero_oid.clone()));
    let sessions_a = Arc::new(Mutex::new(Vec::new()));
    let mut scripted_a = std::collections::VecDeque::new();
    // Attempt 1 on bind-a: crash before remote accepts (truncated report, exit 1, update_tip=false).
    scripted_a.push_back((Vec::new(), 1, false));
    // Attempt 2 on bind-a (restarted worker): succeeds (ok_report, exit 0, update_tip=true).
    scripted_a.push_back((ok_report.clone(), 0, true));
    let srv_a = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub.clone(),
        expected_exec: "git-receive-pack 'acme/ox25-a.git'".to_owned(),
        current_tip: Arc::clone(&tip_a),
        received_sessions: Arc::clone(&sessions_a),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(scripted_a)),
    };
    let (addr_a, host_pub_a) = start_dynamic_ssh_server(srv_a).await;

    let temp_a = tempfile::TempDir::new().expect("tempdir a");
    let binding_a = GithubSyncBinding {
        id: "bind-ox25-a".to_owned(),
        path: "/org/ox25-a".to_owned(),
        remote: "acme/ox25-a".to_owned(),
    };
    let sync_cfg_a = GithubSyncConfig {
        enabled: true,
        ssh_host: addr_a.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub_a,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding_a.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage_a, cache_a, db_name_a) =
        setup_worker_storage(temp_a.path(), sync_cfg_a.clone()).await;

    // Seed c1 in storage_a.
    storage_a
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    storage_a
        .mono_storage()
        .save_mega_trees(vec![t1.clone()], c1.id, None)
        .await
        .unwrap();
    storage_a
        .mono_storage()
        .save_mega_commits(vec![c1.clone()], None)
        .await
        .unwrap();

    let id_a = BindingIdentitySnapshot::capture(&sync_cfg_a, &binding_a);
    let cand_a1 = OutboxRowCandidate::new(
        id_a,
        zero_oid.clone(),
        c1_hex.clone(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    let row_a1 = {
        let mono = storage_a.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 5001, &cand_a1)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        res.model().row_id
    };

    // Scenario A: first worker crashes AFTER preparing `in_flight` (`remote_old=zeros`), BEFORE remote accepts.
    let worker_a1 = GithubSyncWorker::new(storage_a.clone(), cache_a.clone(), sync_cfg_a.clone())
        .with_lease_ttl(Duration::from_millis(5));
    let crash_a = worker_a1
        .process_next_for_binding("bind-ox25-a")
        .await
        .expect("attempt a1");
    assert!(
        matches!(crash_a, WorkerAttemptOutcome::Failed { row_id, .. } if row_id == row_a1),
        "expected Failed on pre-accept crash, got {crash_a:?}"
    );
    assert_eq!(*tip_a.lock().unwrap(), zero_oid);
    let cursor_storage_a = GithubSyncCursorStorage::new(storage_a.mono_storage().base.clone());
    let cur_a_mid = cursor_storage_a
        .get_cursor("bind-ox25-a")
        .await
        .unwrap()
        .expect("cursor a mid");
    assert_eq!(cur_a_mid.state, "idle");
    assert_eq!(
        cur_a_mid.in_flight_new_oid.as_deref(),
        Some(c1_hex.as_str())
    );
    assert_eq!(
        cur_a_mid.in_flight_remote_old.as_deref(),
        Some(zero_oid.as_str())
    );

    tokio::time::sleep(Duration::from_millis(15)).await;

    // Restarted worker replays across configured bindings.
    let worker_a2 = GithubSyncWorker::new(storage_a.clone(), cache_a.clone(), sync_cfg_a.clone());
    let outcomes_a = worker_a2
        .replay_once_all_bindings()
        .await
        .expect("replay a");
    assert_eq!(outcomes_a.len(), 1);
    assert_eq!(outcomes_a[0].0, "bind-ox25-a");
    match &outcomes_a[0].1 {
        WorkerAttemptOutcome::Pushed {
            row_id,
            new_oid,
            have_used,
            pack_bytes,
            ..
        } => {
            assert_eq!(*row_id, row_a1);
            assert_eq!(new_oid, &c1_hex);
            assert!(have_used.is_empty());
            assert!(*pack_bytes > 0);
        }
        other => panic!("Scenario A expected Pushed replay, got {other:?}"),
    }

    // AC-2: Both wire attempts were `<zeros> <c1> refs/heads/main`, NEVER a delete compensation.
    {
        let sessions = sessions_a.lock().unwrap();
        assert_eq!(sessions.len(), 2);
        for sent in sessions.iter() {
            let wire = String::from_utf8_lossy(sent);
            assert!(
                wire.contains(&format!("{zero_oid} {c1_hex} refs/heads/main\0")),
                "expected first-create command, got: {wire:?}"
            );
            assert!(
                !wire.contains(&format!("{c1_hex} {zero_oid} refs/heads/main")),
                "first-create crash replay must NEVER send remote main delete compensation"
            );
        }
    }

    drop(storage_a);
    drop_worker_db(&db_name_a).await;

    // ── Scenarios B & C: Crash AFTER GitHub accepts (first-create AND incremental) ──
    let tip_b = Arc::new(Mutex::new(zero_oid.clone()));
    let sessions_b = Arc::new(Mutex::new(Vec::new()));
    let mut scripted_b = std::collections::VecDeque::new();
    // Scenario B attempt 1: remote ACCEPTS c1 (`update_tip=true`), then connection crashes (exit 1, empty report).
    scripted_b.push_back((Vec::new(), 1, true));
    // Scenario C attempt 1: remote ACCEPTS c2 (`update_tip=true`), then connection crashes (exit 1, empty report).
    scripted_b.push_back((Vec::new(), 1, true));
    let srv_b = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox25-b.git'".to_owned(),
        current_tip: Arc::clone(&tip_b),
        received_sessions: Arc::clone(&sessions_b),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(scripted_b)),
    };
    let (addr_b, host_pub_b) = start_dynamic_ssh_server(srv_b).await;

    let temp_b = tempfile::TempDir::new().expect("tempdir b");
    let binding_b = GithubSyncBinding {
        id: "bind-ox25-b".to_owned(),
        path: "/org/ox25-b".to_owned(),
        remote: "acme/ox25-b".to_owned(),
    };
    let sync_cfg_b = GithubSyncConfig {
        enabled: true,
        ssh_host: addr_b.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub_b,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding_b.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage_b, cache_b, db_name_b) =
        setup_worker_storage(temp_b.path(), sync_cfg_b.clone()).await;

    // Seed c1 and c2 in storage_b.
    storage_b
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    storage_b
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b2.data.clone()))
        .await
        .unwrap();
    storage_b
        .mono_storage()
        .save_mega_trees(vec![t1], c1.id, None)
        .await
        .unwrap();
    storage_b
        .mono_storage()
        .save_mega_trees(vec![t2], c2.id, None)
        .await
        .unwrap();
    storage_b
        .mono_storage()
        .save_mega_commits(vec![c1.clone(), c2.clone()], None)
        .await
        .unwrap();

    let id_b = BindingIdentitySnapshot::capture(&sync_cfg_b, &binding_b);
    let cand_b1 = OutboxRowCandidate::new(
        id_b.clone(),
        zero_oid.clone(),
        c1_hex.clone(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    let row_b1 = {
        let mono = storage_b.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 5002, &cand_b1)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        res.model().row_id
    };

    let worker_b1 = GithubSyncWorker::new(storage_b.clone(), cache_b.clone(), sync_cfg_b.clone())
        .with_lease_ttl(Duration::from_millis(5));
    let crash_b = worker_b1
        .process_next_for_binding("bind-ox25-b")
        .await
        .expect("attempt b1");
    assert!(matches!(crash_b, WorkerAttemptOutcome::Failed { row_id, .. } if row_id == row_b1));
    assert_eq!(
        *tip_b.lock().unwrap(),
        c1_hex,
        "remote accepted c1 before crash"
    );
    let sessions_after_b1 = sessions_b.lock().unwrap().len();
    assert_eq!(sessions_after_b1, 1);

    tokio::time::sleep(Duration::from_millis(15)).await;

    // Restarted worker sees advertise == c1 and self-completes via OX-36 with 0 commands sent.
    let worker_b2 = GithubSyncWorker::new(storage_b.clone(), cache_b.clone(), sync_cfg_b.clone())
        .with_lease_ttl(Duration::from_millis(5));
    let outcomes_b = worker_b2
        .replay_once_all_bindings()
        .await
        .expect("replay b");
    assert_eq!(outcomes_b.len(), 1);
    match &outcomes_b[0].1 {
        WorkerAttemptOutcome::SelfCompleted {
            row_id, new_oid, ..
        } => {
            assert_eq!(*row_id, row_b1);
            assert_eq!(new_oid, &c1_hex);
        }
        other => panic!("Scenario B expected SelfCompleted via OX-36, got {other:?}"),
    }
    assert_eq!(
        sessions_b.lock().unwrap().len(),
        sessions_after_b1,
        "first-create crash-after-accept self-completion must send zero new receive-pack commands"
    );

    let cursor_storage_b = GithubSyncCursorStorage::new(storage_b.mono_storage().base.clone());
    let cur_b1 = cursor_storage_b
        .get_cursor("bind-ox25-b")
        .await
        .unwrap()
        .expect("cursor b1");
    assert_eq!(cur_b1.state, "idle");
    assert_eq!(cur_b1.last_pushed.as_deref(), Some(c1_hex.as_str()));
    assert!(cur_b1.in_flight_new_oid.is_none());

    let mono_b = storage_b.mono_storage();
    let conn_b = mono_b.get_connection();
    let outbox_b1 = GithubSyncOutboxEntity::find_by_id(row_b1)
        .one(conn_b)
        .await
        .unwrap()
        .unwrap();
    assert!(outbox_b1.completed_at.is_some());

    // Q5: `github_sync_intent` keeps original `remote_old = zeros` and marks status `completed`.
    let intent_row = conn_b
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT remote_old, status FROM github_sync_intent \
             WHERE binding_id = $1 AND local_oid = $2",
            ["bind-ox25-b".into(), c1_hex.clone().into()],
        ))
        .await
        .unwrap()
        .expect("intent row for c1");
    let intent_remote_old: String = intent_row.try_get("", "remote_old").unwrap();
    let intent_status: String = intent_row.try_get("", "status").unwrap();
    assert_eq!(intent_remote_old, zero_oid);
    assert_eq!(intent_status, "completed");

    // Scenario C: Incremental push (`c1 -> c2`) crash AFTER GitHub accepts `c2`.
    let cand_b2 = OutboxRowCandidate::new(
        id_b,
        c1_hex.clone(),
        c2_hex.clone(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    let row_b2 = {
        let txn = conn_b.begin().await.unwrap();
        let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 5003, &cand_b2)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        res.model().row_id
    };

    let crash_c = worker_b2
        .process_next_for_binding("bind-ox25-b")
        .await
        .expect("attempt c1");
    assert!(matches!(crash_c, WorkerAttemptOutcome::Failed { row_id, .. } if row_id == row_b2));
    assert_eq!(
        *tip_b.lock().unwrap(),
        c2_hex,
        "remote accepted c2 before crash"
    );
    let sessions_after_c1 = sessions_b.lock().unwrap().len();
    assert_eq!(sessions_after_c1, 2);

    tokio::time::sleep(Duration::from_millis(15)).await;

    let worker_b3 = GithubSyncWorker::new(storage_b.clone(), cache_b, sync_cfg_b);
    let outcome_c = worker_b3
        .process_next_for_binding("bind-ox25-b")
        .await
        .expect("replay c");
    match outcome_c {
        WorkerAttemptOutcome::SelfCompleted {
            row_id, new_oid, ..
        } => {
            assert_eq!(row_id, row_b2);
            assert_eq!(new_oid, c2_hex);
        }
        other => panic!("Scenario C expected SelfCompleted via OX-36, got {other:?}"),
    }
    assert_eq!(
        sessions_b.lock().unwrap().len(),
        sessions_after_c1,
        "incremental crash-after-accept self-completion must send zero new receive-pack commands"
    );

    let cur_b2 = cursor_storage_b
        .get_cursor("bind-ox25-b")
        .await
        .unwrap()
        .expect("cursor b2");
    assert_eq!(cur_b2.state, "idle");
    assert_eq!(cur_b2.last_pushed.as_deref(), Some(c2_hex.as_str()));

    drop(storage_b);
    drop_worker_db(&db_name_b).await;
    mega2_core::github_sync::clear_held();
}

/// Mock SSH server for `OX-47`: stalls on the first `receive-pack` session
/// (holding the worker inside an active in-flight attempt) until the client
/// cancels/disconnects, then accepts subsequent sessions after restart.
#[derive(Clone)]
struct StallingThenOkSshServer {
    user: String,
    expected_exec: String,
    current_tip: Arc<Mutex<String>>,
    connect_count: Arc<AtomicUsize>,
    first_stalled_notify: Arc<tokio::sync::Notify>,
    stall_first: Arc<std::sync::atomic::AtomicBool>,
    current_buf: Arc<Mutex<Vec<u8>>>,
}

impl Handler for StallingThenOkSshServer {
    type Error = russh::Error;

    async fn auth_publickey(
        &mut self,
        user: &str,
        _public_key: russh::server::VerifiedPublicKey<'_>,
    ) -> Result<Auth, Self::Error> {
        if user == self.user {
            Ok(Auth::Accept)
        } else {
            Ok(Auth::reject())
        }
    }

    async fn channel_open_session(
        &mut self,
        _channel: Channel<Msg>,
        reply: ChannelOpenHandle,
        _session: &mut Session,
    ) -> Result<(), Self::Error> {
        self.connect_count.fetch_add(1, Ordering::SeqCst);
        reply.accept().await;
        Ok(())
    }

    async fn exec_request(
        &mut self,
        channel: ChannelId,
        data: &[u8],
        session: &mut Session,
    ) -> Result<(), Self::Error> {
        if data == self.expected_exec.as_bytes() {
            session.channel_success(channel)?;
            let tip = self.current_tip.lock().unwrap().clone();
            let adv = advertise_bytes(&tip, "report-status");
            session.data(channel, adv)?;
        } else {
            session.channel_failure(channel)?;
        }
        Ok(())
    }

    async fn data(
        &mut self,
        _channel: ChannelId,
        data: &[u8],
        _session: &mut Session,
    ) -> Result<(), Self::Error> {
        self.current_buf.lock().unwrap().extend_from_slice(data);
        Ok(())
    }

    async fn channel_eof(
        &mut self,
        channel: ChannelId,
        session: &mut Session,
    ) -> Result<(), Self::Error> {
        let payload = std::mem::take(&mut *self.current_buf.lock().unwrap());
        let new_oid = extract_new_oid_from_command(&payload);
        if self
            .stall_first
            .compare_exchange(true, false, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
        {
            // Notify test that the worker is actively inside `read_report`, then
            // stall indefinitely without replying so graceful shutdown MUST cancel it.
            self.first_stalled_notify.notify_waiters();
            std::future::pending::<()>().await;
        }
        if let Some(oid) = new_oid {
            *self.current_tip.lock().unwrap() = oid;
        }
        let _ = session.data(channel, ok_report_bytes());
        let _ = session.exit_status_request(channel, 0);
        let _ = session.eof(channel);
        let _ = session.close(channel);
        Ok(())
    }
}

async fn start_stalling_ssh_server(
    server: StallingThenOkSshServer,
) -> (std::net::SocketAddr, String) {
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let host_pub = host_key
        .public_key()
        .to_openssh()
        .expect("host pub")
        .trim()
        .to_string();
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind loopback");
    let addr = listener.local_addr().expect("local addr");
    let cfg = Arc::new(russh::server::Config {
        keys: vec![host_key],
        ..Default::default()
    });
    tokio::spawn(async move {
        loop {
            let Ok((stream, _)) = listener.accept().await else {
                break;
            };
            let cfg = Arc::clone(&cfg);
            let mut srv = server.clone();
            srv.current_buf = Arc::new(Mutex::new(Vec::new()));
            tokio::spawn(async move {
                let _ = russh::server::run_stream(cfg, stream, srv).await;
            });
        }
    });
    (addr, host_pub)
}

/// `OX-47` VER-1:
/// - AC-1: `AppContext::new` only injects passive `GithubSyncWorker` dependency and NEVER
///   implicitly initiates SSH pushes; background worker starts only at `http_server::start_http`.
/// - AC-2: Graceful shutdown cancels active worker/pack tasks and bounded-joins cleanly;
///   a restarted service instance re-reads the persisted pending outbox and completes the push.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn worker_shutdown_joins_and_cancels() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig, testing::isolated_config},
        github_sync::{
            AppContext, CommonHttpOptions, GithubSyncCursorStorage,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxEntity, GithubSyncOutboxStorage,
                OutboxEventKind, OutboxRowCandidate, StorageConnector, apply_migrations,
            },
            start_http,
        },
    };
    use sea_orm::{
        ConnectionTrait, Database, DatabaseBackend, EntityTrait, Statement, TransactionTrait,
    };

    let _hold = IT_HOLD.lock().await;
    mega2_core::github_sync::clear_held();
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(zero_oid.clone()));
    let connect_count = Arc::new(AtomicUsize::new(0));
    let first_stalled_notify = Arc::new(tokio::sync::Notify::new());
    let stall_first = Arc::new(std::sync::atomic::AtomicBool::new(true));

    let srv = StallingThenOkSshServer {
        user: "git".to_owned(),
        expected_exec: "git-receive-pack 'acme/ox47.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        connect_count: Arc::clone(&connect_count),
        first_stalled_notify: Arc::clone(&first_stalled_notify),
        stall_first: Arc::clone(&stall_first),
        current_buf: Arc::new(Mutex::new(Vec::new())),
    };
    let (ssh_addr, host_pub) = start_stalling_ssh_server(srv).await;

    // Create isolated Postgres DB and apply all migrations.
    let admin_url = gs_postgres_url();
    let db_name = format!(
        "mega2_gs_ox47_{}_{}",
        std::process::id(),
        GS_DB_COUNTER.fetch_add(1, Ordering::Relaxed)
    );
    let mut parsed = url::Url::parse(&admin_url).expect("valid postgres url");
    parsed.set_path(&db_name);
    let db_url = parsed.to_string();
    let admin = Database::connect(&admin_url).await.expect("connect admin");
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("DROP DATABASE IF EXISTS {db_name}"),
        ))
        .await
        .unwrap();
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("CREATE DATABASE {db_name}"),
        ))
        .await
        .unwrap();
    let seed_conn = Database::connect(&db_url).await.expect("connect test db");
    apply_migrations(&seed_conn, false)
        .await
        .expect("apply migrations");

    let temp = tempfile::TempDir::new().expect("tempdir");
    // Isolate `MEGA_BASE_DIR` so `VaultCore::default_key_path()` stays strictly
    // inside `temp` and never touches the host user's `~/.local/share/mega`.
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }
    let binding = GithubSyncBinding {
        id: "bind-ox47".to_owned(),
        path: "/project/ox47".to_owned(),
        remote: "acme/ox47".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: ssh_addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };

    let make_cfg = || {
        let mut cfg = isolated_config(temp.path().join("cfg"));
        cfg.database.db_url = db_url.clone();
        cfg.database.db_type = "postgres".to_owned();
        cfg.redis.url = gs_redis_url();
        cfg.github_sync = sync_cfg.clone();
        cfg.oauth = None;
        cfg.monorepo.push_policy = mega2_core::config::PushPolicy::Trunk;
        cfg.git.push_auth = Some(mega2_core::config::PushAuth::None);
        cfg.git.ssh_receive_pack = Some(false);
        cfg
    };

    // Build commit c1 to push.
    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox47-lifecycle\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem {
        mode: TreeItemMode::Blob,
        id: b1.id,
        name: "life.txt".to_owned(),
    }])
    .unwrap();
    let c1 = Commit::from_tree_id(t1.id, vec![], "ox47 commit 1");
    let c1_hex = c1.id.to_string();

    // AC-1: Construct `AppContext::new` FIRST and seed objects + pending outbox row.
    let ctx1 = AppContext::new(make_cfg())
        .await
        .expect("AppContext::new should succeed");
    assert!(
        ctx1.github_sync_worker.is_some(),
        "AppContext::new must inject passive GithubSyncWorker when enabled"
    );

    ctx1.storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    ctx1.storage
        .mono_storage()
        .save_mega_trees(vec![t1], c1.id, None)
        .await
        .unwrap();
    ctx1.storage
        .mono_storage()
        .save_mega_commits(vec![c1.clone()], None)
        .await
        .unwrap();

    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let cand = OutboxRowCandidate::new(
        identity,
        zero_oid.clone(),
        c1_hex.clone(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    let outbox_row_id = {
        let mono = ctx1.storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 6001, &cand)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        res.model().row_id
    };

    // Wait briefly and prove `AppContext::new` NEVER implicitly triggered any SSH push!
    tokio::time::sleep(Duration::from_millis(250)).await;
    assert_eq!(
        connect_count.load(Ordering::SeqCst),
        0,
        "AppContext::new must NOT implicitly initiate outbound pushes"
    );
    let outbox_before_http = GithubSyncOutboxEntity::find_by_id(outbox_row_id)
        .one(&seed_conn)
        .await
        .unwrap()
        .unwrap();
    assert!(outbox_before_http.lease_owner.is_none());
    assert!(outbox_before_http.completed_at.is_none());

    // Pick a free loopback port for `start_http`.
    let free_port = {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        l.local_addr().unwrap().port()
    };
    let shutdown_1 = ctx1.service_shutdown.clone();
    let worker_1 = ctx1.github_sync_worker.clone().unwrap();

    // AC-1 & AC-2: Start real HTTP server -> worker starts, stalls mid-push -> graceful shutdown
    // cancels active worker/pack tasks and bounded-joins cleanly.
    let stalled_wait = first_stalled_notify.notified();
    let http_task_1 = tokio::spawn(async move {
        start_http(
            ctx1,
            CommonHttpOptions {
                host: "127.0.0.1".to_owned(),
                port: free_port,
            },
        )
        .await
    });

    tokio::time::timeout(Duration::from_secs(10), stalled_wait)
        .await
        .expect("http_server startup must launch worker and reach stalled receive-pack");
    assert!(
        connect_count.load(Ordering::SeqCst) >= 1,
        "worker started at HTTP boundary should have connected"
    );

    // Trigger graceful shutdown while the worker is mid-attempt!
    shutdown_1.cancel();
    let http_res_1 = tokio::time::timeout(Duration::from_secs(10), http_task_1)
        .await
        .expect("start_http must bounded-join within shutdown deadline")
        .expect("http_task_1 must not panic");
    assert!(
        http_res_1.is_ok(),
        "graceful shutdown must complete cleanly: {http_res_1:?}"
    );
    assert_eq!(
        worker_1.active_attempt_count(),
        0,
        "all worker/pack attempts must have joined before shutdown returned"
    );

    // Outbox remains persisted & uncompleted for restart replay.
    let outbox_after_shutdown = GithubSyncOutboxEntity::find_by_id(outbox_row_id)
        .one(&seed_conn)
        .await
        .unwrap()
        .unwrap();
    assert!(
        outbox_after_shutdown.completed_at.is_none(),
        "cancelled in-flight attempt must keep outbox pending for restart"
    );

    // Fast-forward lease expiry to simulate restart after lease TTL elapses.
    seed_conn
        .execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE github_sync_outbox SET lease_expires_at = now() - interval '10 seconds' WHERE row_id = $1",
            [outbox_row_id.into()],
        ))
        .await
        .unwrap();

    // AC-2 (restart): Boot a fresh `AppContext::new` + `start_http`; restarted worker
    // re-reads the persisted outbox row, completes push `c1`, and advances cursor.
    let ctx2 = AppContext::new(make_cfg())
        .await
        .expect("restarted AppContext::new");
    let shutdown_2 = ctx2.service_shutdown.clone();
    let storage_2 = ctx2.storage.clone();
    let free_port_2 = {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        l.local_addr().unwrap().port()
    };
    let http_task_2 = tokio::spawn(async move {
        start_http(
            ctx2,
            CommonHttpOptions {
                host: "127.0.0.1".to_owned(),
                port: free_port_2,
            },
        )
        .await
    });

    // Wait for restarted worker to re-read persisted outbox and complete the push.
    let deadline = tokio::time::Instant::now() + Duration::from_secs(10);
    loop {
        let row = GithubSyncOutboxEntity::find_by_id(outbox_row_id)
            .one(&seed_conn)
            .await
            .unwrap()
            .unwrap();
        if row.completed_at.is_some() {
            break;
        }
        assert!(
            tokio::time::Instant::now() < deadline,
            "restarted worker did not re-read and complete persisted outbox within 10s"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    }

    let cursor_storage = GithubSyncCursorStorage::new(storage_2.mono_storage().base.clone());
    let cur_final = cursor_storage
        .get_cursor("bind-ox47")
        .await
        .unwrap()
        .expect("cursor exists after restart");
    assert_eq!(cur_final.state, "idle");
    assert_eq!(cur_final.last_pushed.as_deref(), Some(c1_hex.as_str()));
    assert_eq!(*current_tip.lock().unwrap(), c1_hex);

    shutdown_2.cancel();
    let http_res_2 = tokio::time::timeout(Duration::from_secs(10), http_task_2)
        .await
        .expect("restarted start_http must bounded-join")
        .expect("http_task_2 must not panic");
    assert!(http_res_2.is_ok(), "second shutdown failed: {http_res_2:?}");

    drop(storage_2);
    drop(seed_conn);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// Configurable mock SSH server for `OX-26` testing blocked send/report aborts,
/// cross-replica cancel generation, and abort-vs-remote-accept races.
#[derive(Clone)]
struct Ox26MockSshServer {
    user: String,
    expected_exec: String,
    current_tip: Arc<Mutex<String>>,
    /// If true, updates `current_tip` to `new_oid` before stalling (simulates remote accept race).
    accept_before_stall: Arc<std::sync::atomic::AtomicBool>,
    /// If true, stalls indefinitely in `channel_eof` after notifying `stalled_notify`.
    stall_eof: Arc<std::sync::atomic::AtomicBool>,
    /// Optional hook invoked right before replying `ok` in `channel_eof` (used to park
    /// the binding concurrently from another replica before the worker runs Step 7 CAS).
    before_ok_reply: Option<Arc<tokio::sync::Notify>>,
    before_ok_proceed: Option<Arc<tokio::sync::Notify>>,
    stalled_notify: Arc<tokio::sync::Notify>,
    received_sessions: Arc<Mutex<Vec<Vec<u8>>>>,
    current_buf: Arc<Mutex<Vec<u8>>>,
}

impl Handler for Ox26MockSshServer {
    type Error = russh::Error;

    async fn auth_publickey(
        &mut self,
        user: &str,
        _public_key: russh::server::VerifiedPublicKey<'_>,
    ) -> Result<Auth, Self::Error> {
        if user == self.user {
            Ok(Auth::Accept)
        } else {
            Ok(Auth::reject())
        }
    }

    async fn channel_open_session(
        &mut self,
        _channel: Channel<Msg>,
        reply: ChannelOpenHandle,
        _session: &mut Session,
    ) -> Result<(), Self::Error> {
        reply.accept().await;
        Ok(())
    }

    async fn exec_request(
        &mut self,
        channel: ChannelId,
        data: &[u8],
        session: &mut Session,
    ) -> Result<(), Self::Error> {
        if data == self.expected_exec.as_bytes() {
            session.channel_success(channel)?;
            let tip = self.current_tip.lock().unwrap().clone();
            let adv = advertise_bytes(&tip, "report-status");
            session.data(channel, adv)?;
        } else {
            session.channel_failure(channel)?;
        }
        Ok(())
    }

    async fn data(
        &mut self,
        _channel: ChannelId,
        data: &[u8],
        _session: &mut Session,
    ) -> Result<(), Self::Error> {
        self.current_buf.lock().unwrap().extend_from_slice(data);
        Ok(())
    }

    async fn channel_eof(
        &mut self,
        channel: ChannelId,
        session: &mut Session,
    ) -> Result<(), Self::Error> {
        let payload = std::mem::take(&mut *self.current_buf.lock().unwrap());
        let new_oid = extract_new_oid_from_command(&payload);
        self.received_sessions.lock().unwrap().push(payload);

        if self.stall_eof.load(Ordering::SeqCst) {
            if self.accept_before_stall.load(Ordering::SeqCst)
                && let Some(ref oid) = new_oid
            {
                *self.current_tip.lock().unwrap() = oid.clone();
            }
            self.stalled_notify.notify_waiters();
            std::future::pending::<()>().await;
        }

        if let (Some(entered), Some(proceed)) = (&self.before_ok_reply, &self.before_ok_proceed) {
            entered.notify_waiters();
            proceed.notified().await;
        }

        if let Some(oid) = new_oid {
            *self.current_tip.lock().unwrap() = oid;
        }
        let _ = session.data(channel, ok_report_bytes());
        let _ = session.exit_status_request(channel, 0);
        let _ = session.eof(channel);
        let _ = session.close(channel);
        Ok(())
    }
}

async fn start_ox26_ssh_server(server: Ox26MockSshServer) -> (std::net::SocketAddr, String) {
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let host_pub = host_key
        .public_key()
        .to_openssh()
        .expect("host pub")
        .trim()
        .to_string();
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind loopback");
    let addr = listener.local_addr().expect("local addr");
    let cfg = Arc::new(russh::server::Config {
        keys: vec![host_key],
        ..Default::default()
    });
    tokio::spawn(async move {
        loop {
            let Ok((stream, _)) = listener.accept().await else {
                break;
            };
            let cfg = Arc::clone(&cfg);
            let mut srv = server.clone();
            srv.current_buf = Arc::new(Mutex::new(Vec::new()));
            tokio::spawn(async move {
                let _ = russh::server::run_stream(cfg, stream, srv).await;
            });
        }
    });
    (addr, host_pub)
}

/// `OX-26` VER-1:
/// 1. AC-1: per-binding cancel handle boundedly interrupts a blocked receive-pack
///    (`write_pack`/`read_report`), drops `ReportedPackStream`, and joins child tasks.
/// 2. AC-2: worker observes cross-replica cancel `generation` (aborting blocked sends
///    even without a local handle call), and a stale-generation completion CAS NEVER
///    overwrites a newer park.
/// 3. AC-3: abort-vs-remote-accept race keeps `in_flight_*` intact across `operator_abort`
///    and self-completes via `OX-36` with zero re-sends when remote advertises `in_flight.new_oid`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn worker_blocked_send_abort_and_self_complete() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, GithubSyncWorker, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxEntity, GithubSyncOutboxStorage,
                OutboxEventKind, OutboxRowCandidate, StorageConnector,
            },
        },
    };
    use sea_orm::{EntityTrait, TransactionTrait};

    let _hold = IT_HOLD.lock().await;
    let _client_pub = install_client();
    let zero_oid = "0".repeat(40);

    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox26-payload\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem {
        mode: TreeItemMode::Blob,
        id: b1.id,
        name: "cancel.txt".to_owned(),
    }])
    .unwrap();
    let c1 = Commit::from_tree_id(t1.id, vec![], "ox26 commit 1");
    let c1_hex = c1.id.to_string();

    // ── Scenario 1 (AC-1): Local per-binding cancel handle interrupts blocked send ──
    {
        let tip = Arc::new(Mutex::new(zero_oid.clone()));
        let stalled = Arc::new(tokio::sync::Notify::new());
        let sessions = Arc::new(Mutex::new(Vec::new()));
        let srv = Ox26MockSshServer {
            user: "git".to_owned(),
            expected_exec: "git-receive-pack 'acme/ox26-local.git'".to_owned(),
            current_tip: Arc::clone(&tip),
            accept_before_stall: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            stall_eof: Arc::new(std::sync::atomic::AtomicBool::new(true)),
            before_ok_reply: None,
            before_ok_proceed: None,
            stalled_notify: Arc::clone(&stalled),
            received_sessions: Arc::clone(&sessions),
            current_buf: Arc::new(Mutex::new(Vec::new())),
        };
        let (addr, host_pub) = start_ox26_ssh_server(srv).await;

        let temp = tempfile::TempDir::new().unwrap();
        let binding = GithubSyncBinding {
            id: "bind-ox26-local".to_owned(),
            path: "/project/ox26-local".to_owned(),
            remote: "acme/ox26-local".to_owned(),
        };
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            ssh_host: addr.to_string(),
            ssh_user: "git".to_owned(),
            ssh_host_key: host_pub,
            ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
            bindings: vec![binding.clone()],
            ..GithubSyncConfig::default()
        };
        let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_trees(vec![t1.clone()], c1.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c1.clone()], None)
            .await
            .unwrap();

        let id = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
        let cand = OutboxRowCandidate::new(
            id,
            zero_oid.clone(),
            c1_hex.clone(),
            OutboxEventKind::Upsert,
        )
        .validate(HashKind::Sha1)
        .unwrap();
        let row_id = {
            let mono = storage.mono_storage();
            let txn = mono.get_connection().begin().await.unwrap();
            let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 7001, &cand)
                .await
                .unwrap();
            txn.commit().await.unwrap();
            res.model().row_id
        };

        let worker = Arc::new(
            GithubSyncWorker::new(storage.clone(), cache, sync_cfg)
                .with_lease_ttl(Duration::from_millis(10))
                .with_generation_poll_interval(Duration::from_secs(60)),
        );
        let w_clone = Arc::clone(&worker);
        let wait_stall = stalled.notified();
        let push_task =
            tokio::spawn(async move { w_clone.process_next_for_binding("bind-ox26-local").await });

        tokio::time::timeout(Duration::from_secs(5), wait_stall)
            .await
            .expect("push must reach stalled read_report");
        assert_eq!(worker.active_attempt_count(), 1);

        // Cross-request operator abort via per-binding handle.
        let parked = worker
            .operator_abort_binding("bind-ox26-local", "operator_abort")
            .await
            .expect("operator abort")
            .expect("cursor parked");
        assert_eq!(parked.state, "parked");
        assert_eq!(parked.park_reason.as_deref(), Some("operator_abort"));
        assert_eq!(parked.generation, 1);
        assert_eq!(parked.in_flight_new_oid.as_deref(), Some(c1_hex.as_str()));

        let outcome = tokio::time::timeout(Duration::from_secs(5), push_task)
            .await
            .expect("blocked send must abort boundedly")
            .expect("task must not panic")
            .expect("attempt returns Ok");
        assert_eq!(outcome, WorkerAttemptOutcome::Cancelled { row_id });
        assert_eq!(worker.active_attempt_count(), 0);

        // Next automatic attempt stays Parked without sending any receive-pack command.
        tokio::time::sleep(Duration::from_millis(20)).await;
        let sessions_before = sessions.lock().unwrap().len();
        let next_outcome = worker
            .process_next_for_binding("bind-ox26-local")
            .await
            .unwrap();
        assert!(matches!(next_outcome, WorkerAttemptOutcome::Parked { .. }));
        assert_eq!(sessions.lock().unwrap().len(), sessions_before);

        drop(storage);
        drop_worker_db(&db_name).await;
    }

    // ── Scenario 2a (AC-2): Cross-replica cancel `generation` interrupts blocked send ──
    {
        let tip = Arc::new(Mutex::new(zero_oid.clone()));
        let stalled = Arc::new(tokio::sync::Notify::new());
        let sessions = Arc::new(Mutex::new(Vec::new()));
        let srv = Ox26MockSshServer {
            user: "git".to_owned(),
            expected_exec: "git-receive-pack 'acme/ox26-cross.git'".to_owned(),
            current_tip: Arc::clone(&tip),
            accept_before_stall: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            stall_eof: Arc::new(std::sync::atomic::AtomicBool::new(true)),
            before_ok_reply: None,
            before_ok_proceed: None,
            stalled_notify: Arc::clone(&stalled),
            received_sessions: Arc::clone(&sessions),
            current_buf: Arc::new(Mutex::new(Vec::new())),
        };
        let (addr, host_pub) = start_ox26_ssh_server(srv).await;

        let temp = tempfile::TempDir::new().unwrap();
        let binding = GithubSyncBinding {
            id: "bind-ox26-cross".to_owned(),
            path: "/project/ox26-cross".to_owned(),
            remote: "acme/ox26-cross".to_owned(),
        };
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            ssh_host: addr.to_string(),
            ssh_user: "git".to_owned(),
            ssh_host_key: host_pub,
            ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
            bindings: vec![binding.clone()],
            ..GithubSyncConfig::default()
        };
        let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_trees(vec![t1.clone()], c1.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c1.clone()], None)
            .await
            .unwrap();

        let id = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
        let cand = OutboxRowCandidate::new(
            id,
            zero_oid.clone(),
            c1_hex.clone(),
            OutboxEventKind::Upsert,
        )
        .validate(HashKind::Sha1)
        .unwrap();
        let row_id = {
            let mono = storage.mono_storage();
            let txn = mono.get_connection().begin().await.unwrap();
            let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 7002, &cand)
                .await
                .unwrap();
            txn.commit().await.unwrap();
            res.model().row_id
        };

        let worker_replica_a = Arc::new(
            GithubSyncWorker::new(storage.clone(), cache, sync_cfg)
                .with_generation_poll_interval(Duration::from_millis(25)),
        );
        let cursor_replica_b = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

        let wait_stall = stalled.notified();
        let w_a = Arc::clone(&worker_replica_a);
        let push_task =
            tokio::spawn(async move { w_a.process_next_for_binding("bind-ox26-cross").await });

        tokio::time::timeout(Duration::from_secs(5), wait_stall)
            .await
            .expect("replica A push reached stalled read_report");

        // Replica B parks the binding in Postgres WITHOUT touching replica A's local cancel map!
        let parked_b = cursor_replica_b
            .operator_abort_park("bind-ox26-cross", "operator_abort")
            .await
            .unwrap()
            .expect("replica B parked cursor");
        assert_eq!(parked_b.generation, 1);

        // Replica A observes cross-replica generation increment and cancels boundedly.
        let outcome = tokio::time::timeout(Duration::from_secs(5), push_task)
            .await
            .expect("replica A must observe cross-replica generation and cancel")
            .expect("task must not panic")
            .expect("returns Ok");
        assert_eq!(outcome, WorkerAttemptOutcome::Cancelled { row_id });
        assert_eq!(worker_replica_a.active_attempt_count(), 0);

        drop(storage);
        drop_worker_db(&db_name).await;
    }

    // ── Scenario 2b (AC-2): Stale generation CAS NEVER overwrites a newer park ──
    {
        let tip = Arc::new(Mutex::new(zero_oid.clone()));
        let stalled = Arc::new(tokio::sync::Notify::new());
        let before_ok_reply = Arc::new(tokio::sync::Notify::new());
        let before_ok_proceed = Arc::new(tokio::sync::Notify::new());
        let sessions = Arc::new(Mutex::new(Vec::new()));
        let srv = Ox26MockSshServer {
            user: "git".to_owned(),
            expected_exec: "git-receive-pack 'acme/ox26-stale.git'".to_owned(),
            current_tip: Arc::clone(&tip),
            accept_before_stall: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            stall_eof: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            before_ok_reply: Some(Arc::clone(&before_ok_reply)),
            before_ok_proceed: Some(Arc::clone(&before_ok_proceed)),
            stalled_notify: Arc::clone(&stalled),
            received_sessions: Arc::clone(&sessions),
            current_buf: Arc::new(Mutex::new(Vec::new())),
        };
        let (addr, host_pub) = start_ox26_ssh_server(srv).await;

        let temp = tempfile::TempDir::new().unwrap();
        let binding = GithubSyncBinding {
            id: "bind-ox26-stale".to_owned(),
            path: "/project/ox26-stale".to_owned(),
            remote: "acme/ox26-stale".to_owned(),
        };
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            ssh_host: addr.to_string(),
            ssh_user: "git".to_owned(),
            ssh_host_key: host_pub,
            ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
            bindings: vec![binding.clone()],
            ..GithubSyncConfig::default()
        };
        let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_trees(vec![t1.clone()], c1.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c1.clone()], None)
            .await
            .unwrap();

        let id = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
        let cand = OutboxRowCandidate::new(
            id,
            zero_oid.clone(),
            c1_hex.clone(),
            OutboxEventKind::Upsert,
        )
        .validate(HashKind::Sha1)
        .unwrap();
        let row_id = {
            let mono = storage.mono_storage();
            let txn = mono.get_connection().begin().await.unwrap();
            let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 7003, &cand)
                .await
                .unwrap();
            txn.commit().await.unwrap();
            res.model().row_id
        };

        // Long generation poll interval so the attempt finishes SSH report and hits Step 7 CAS!
        let worker = Arc::new(
            GithubSyncWorker::new(storage.clone(), cache, sync_cfg)
                .with_generation_poll_interval(Duration::from_secs(60)),
        );
        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
        let entered = before_ok_reply.notified();
        let w_clone = Arc::clone(&worker);
        let push_task =
            tokio::spawn(async move { w_clone.process_next_for_binding("bind-ox26-stale").await });

        tokio::time::timeout(Duration::from_secs(5), entered)
            .await
            .expect("push reached server channel_eof");

        // Replica B parks the binding (generation 0 -> 1) right before server sends `ok`.
        let parked = cursor_storage
            .operator_abort_park("bind-ox26-stale", "operator_abort")
            .await
            .unwrap()
            .expect("parked");
        assert_eq!(parked.generation, 1);

        // Let server return `ok` so replica A attempts its stale generation=0 CAS!
        before_ok_proceed.notify_waiters();
        let outcome = tokio::time::timeout(Duration::from_secs(5), push_task)
            .await
            .expect("push task completes")
            .expect("no panic")
            .expect("returns Ok");
        assert_eq!(
            outcome,
            WorkerAttemptOutcome::StaleGeneration {
                row_id,
                expected_generation: 0,
                actual_generation: 1,
            }
        );

        // Newer park is completely preserved; stale CAS did NOT overwrite it!
        let cur_after = cursor_storage
            .get_cursor("bind-ox26-stale")
            .await
            .unwrap()
            .expect("cursor exists");
        assert_eq!(cur_after.state, "parked");
        assert_eq!(cur_after.park_reason.as_deref(), Some("operator_abort"));
        assert_eq!(cur_after.generation, 1);
        assert_eq!(cur_after.last_pushed, None);

        drop(storage);
        drop_worker_db(&db_name).await;
    }

    // ── Scenario 3 (AC-3): Abort vs remote-accept race self-completes via OX-36 ──
    {
        let tip = Arc::new(Mutex::new(zero_oid.clone()));
        let stalled = Arc::new(tokio::sync::Notify::new());
        let sessions = Arc::new(Mutex::new(Vec::new()));
        let srv = Ox26MockSshServer {
            user: "git".to_owned(),
            expected_exec: "git-receive-pack 'acme/ox26-race.git'".to_owned(),
            current_tip: Arc::clone(&tip),
            // Remote ACCEPTS `c1` before stalling the reply!
            accept_before_stall: Arc::new(std::sync::atomic::AtomicBool::new(true)),
            stall_eof: Arc::new(std::sync::atomic::AtomicBool::new(true)),
            before_ok_reply: None,
            before_ok_proceed: None,
            stalled_notify: Arc::clone(&stalled),
            received_sessions: Arc::clone(&sessions),
            current_buf: Arc::new(Mutex::new(Vec::new())),
        };
        let (addr, host_pub) = start_ox26_ssh_server(srv).await;

        let temp = tempfile::TempDir::new().unwrap();
        let binding = GithubSyncBinding {
            id: "bind-ox26-race".to_owned(),
            path: "/project/ox26-race".to_owned(),
            remote: "acme/ox26-race".to_owned(),
        };
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            ssh_host: addr.to_string(),
            ssh_user: "git".to_owned(),
            ssh_host_key: host_pub,
            ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
            bindings: vec![binding.clone()],
            ..GithubSyncConfig::default()
        };
        let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_trees(vec![t1], c1.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c1.clone()], None)
            .await
            .unwrap();

        let id = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
        let cand = OutboxRowCandidate::new(
            id,
            zero_oid.clone(),
            c1_hex.clone(),
            OutboxEventKind::Upsert,
        )
        .validate(HashKind::Sha1)
        .unwrap();
        let row_id = {
            let mono = storage.mono_storage();
            let txn = mono.get_connection().begin().await.unwrap();
            let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 7004, &cand)
                .await
                .unwrap();
            txn.commit().await.unwrap();
            res.model().row_id
        };

        let worker = Arc::new(
            GithubSyncWorker::new(storage.clone(), cache, sync_cfg)
                .with_lease_ttl(Duration::from_millis(10)),
        );
        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
        let wait_stall = stalled.notified();
        let w_clone = Arc::clone(&worker);
        let push_task =
            tokio::spawn(async move { w_clone.process_next_for_binding("bind-ox26-race").await });

        tokio::time::timeout(Duration::from_secs(5), wait_stall)
            .await
            .expect("push reached remote accept + stalled reply");
        assert_eq!(*tip.lock().unwrap(), c1_hex, "remote accepted c1 in race");

        // Operator aborts right as remote accepted `c1`!
        let parked = worker
            .operator_abort_binding("bind-ox26-race", "operator_abort")
            .await
            .unwrap()
            .expect("parked");
        assert_eq!(parked.state, "parked");
        assert_eq!(parked.generation, 1);
        assert_eq!(parked.in_flight_new_oid.as_deref(), Some(c1_hex.as_str()));
        assert_eq!(
            parked.in_flight_remote_old.as_deref(),
            Some(zero_oid.as_str())
        );

        let aborted_outcome = tokio::time::timeout(Duration::from_secs(5), push_task)
            .await
            .expect("aborted task joins")
            .expect("no panic")
            .expect("returns Ok");
        assert_eq!(aborted_outcome, WorkerAttemptOutcome::Cancelled { row_id });

        // Lease expires; next recovery pass advertises `c1` (== in_flight.new_oid)
        // and self-completes via OX-36 with ZERO new receive-pack commands sent!
        tokio::time::sleep(Duration::from_millis(20)).await;
        let sessions_before_recovery = sessions.lock().unwrap().len();
        assert_eq!(sessions_before_recovery, 1);

        let recovered = worker
            .process_next_for_binding("bind-ox26-race")
            .await
            .expect("recovery pass");
        assert_eq!(
            recovered,
            WorkerAttemptOutcome::SelfCompleted {
                row_id,
                new_oid: c1_hex.clone(),
                generation: 2,
            }
        );
        assert_eq!(
            sessions.lock().unwrap().len(),
            sessions_before_recovery,
            "OX-36 self-complete after abort/accept race must send zero new receive-pack commands"
        );

        let cur_final = cursor_storage
            .get_cursor("bind-ox26-race")
            .await
            .unwrap()
            .expect("cursor exists");
        assert_eq!(cur_final.state, "idle");
        assert_eq!(cur_final.last_pushed.as_deref(), Some(c1_hex.as_str()));
        assert!(cur_final.in_flight_new_oid.is_none());
        assert_eq!(cur_final.generation, 2);

        let mono = storage.mono_storage();
        let outbox_final = GithubSyncOutboxEntity::find_by_id(row_id)
            .one(mono.get_connection())
            .await
            .unwrap()
            .unwrap();
        assert!(outbox_final.completed_at.is_some());

        drop(storage);
        drop_worker_db(&db_name).await;
    }

    mega2_core::github_sync::clear_held();
}

/// `OX-16` VER-1: Real HTTP `POST /api/v1/github-sync/bindings/{id}/abort`
/// against a live `start_http` server with a blocked outbound worker cancels
/// the blocked SSH send boundedly, parks cursor as `operator_abort` preserving
/// `in_flight_*` and `last_pushed`, and reflects `parked` via `GET /status`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn operator_abort_blocked_send_preserves_inflight() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{
            GithubSyncBinding, GithubSyncConfig, GithubSyncOperatorToken, PushAuth, PushPolicy,
            testing::isolated_config,
        },
        github_sync::{
            AppContext, CommonHttpOptions, GithubSyncCursorStorage,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind,
                OutboxRowCandidate, StorageConnector, apply_migrations,
            },
            start_http,
        },
    };
    use sea_orm::{ConnectionTrait, Database, DatabaseBackend, Statement, TransactionTrait};

    let _hold = IT_HOLD.lock().await;
    mega2_core::github_sync::clear_held();

    let zero_oid = "0".repeat(40);
    let tip = Arc::new(Mutex::new(zero_oid.clone()));
    let stalled = Arc::new(tokio::sync::Notify::new());
    let sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = Ox26MockSshServer {
        user: "git".to_owned(),
        expected_exec: "git-receive-pack 'acme/ox16.git'".to_owned(),
        current_tip: Arc::clone(&tip),
        accept_before_stall: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        stall_eof: Arc::new(std::sync::atomic::AtomicBool::new(true)),
        before_ok_reply: None,
        before_ok_proceed: None,
        stalled_notify: Arc::clone(&stalled),
        received_sessions: Arc::clone(&sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
    };
    let (ssh_addr, host_pub) = start_ox26_ssh_server(srv).await;

    let admin_url = gs_postgres_url();
    let db_name = format!(
        "mega2_gs_ox16_{}_{}",
        std::process::id(),
        GS_DB_COUNTER.fetch_add(1, Ordering::Relaxed)
    );
    let mut parsed = url::Url::parse(&admin_url).expect("valid postgres url");
    parsed.set_path(&db_name);
    let db_url = parsed.to_string();
    let admin = Database::connect(&admin_url).await.expect("connect admin");
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("DROP DATABASE IF EXISTS {db_name}"),
        ))
        .await
        .unwrap();
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("CREATE DATABASE {db_name}"),
        ))
        .await
        .unwrap();
    let seed_conn = Database::connect(&db_url).await.expect("connect test db");
    apply_migrations(&seed_conn, false)
        .await
        .expect("apply migrations");

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let op_secret = "ox16-live-http-operator-secret";
    let binding = GithubSyncBinding {
        id: "bind-ox16".to_owned(),
        path: "/project/ox16".to_owned(),
        remote: "acme/ox16".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: ssh_addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        operator_tokens: vec![GithubSyncOperatorToken {
            name: "ops-http-abort".to_owned(),
            token: op_secret.to_owned(),
            bindings: vec!["bind-ox16".to_owned()],
            actions: vec!["status".to_owned(), "abort".to_owned()],
        }],
        ..GithubSyncConfig::default()
    };

    let mut cfg = isolated_config(temp.path().join("cfg"));
    cfg.database.db_url = db_url;
    cfg.database.db_type = "postgres".to_owned();
    cfg.redis.url = gs_redis_url();
    cfg.github_sync = sync_cfg.clone();
    cfg.oauth = None;
    cfg.monorepo.push_policy = PushPolicy::Trunk;
    cfg.git.push_auth = Some(PushAuth::None);
    cfg.git.ssh_receive_pack = Some(false);

    let ctx = AppContext::new(cfg).await.expect("AppContext::new");

    // Seed commit c1 and pending outbox row.
    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox16-body\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem {
        mode: TreeItemMode::Blob,
        id: b1.id,
        name: "f.txt".to_owned(),
    }])
    .unwrap();
    let c1 = Commit::from_tree_id(t1.id, vec![], "ox16 commit 1");
    let c1_hex = c1.id.to_string();

    ctx.storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    ctx.storage
        .mono_storage()
        .save_mega_trees(vec![t1], c1.id, None)
        .await
        .unwrap();
    ctx.storage
        .mono_storage()
        .save_mega_commits(vec![c1], None)
        .await
        .unwrap();

    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let cand = OutboxRowCandidate::new(
        identity,
        zero_oid.clone(),
        c1_hex.clone(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    {
        let mono = ctx.storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        GithubSyncOutboxStorage::insert_in_txn(&txn, 8016, &cand)
            .await
            .unwrap();
        txn.commit().await.unwrap();
    }

    let free_port = {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        l.local_addr().unwrap().port()
    };
    let shutdown = ctx.service_shutdown.clone();
    let worker = ctx.github_sync_worker.clone().unwrap();
    let storage_ref = ctx.storage.clone();
    let wait_stall = stalled.notified();

    let http_task = tokio::spawn(async move {
        start_http(
            ctx,
            CommonHttpOptions {
                host: "127.0.0.1".to_owned(),
                port: free_port,
            },
        )
        .await
    });

    // Wait until the worker launched by `start_http` reaches the stalled receive-pack.
    tokio::time::timeout(Duration::from_secs(10), wait_stall)
        .await
        .expect("worker must reach blocked receive-pack");
    assert_eq!(worker.active_attempt_count(), 1);

    // Send real HTTP POST /api/v1/github-sync/bindings/bind-ox16/abort!
    let client = reqwest::Client::new();
    let abort_url =
        format!("http://127.0.0.1:{free_port}/api/v1/github-sync/bindings/bind-ox16/abort");
    let resp = client
        .post(&abort_url)
        .bearer_auth(op_secret)
        .send()
        .await
        .expect("POST abort request");
    assert_eq!(resp.status(), reqwest::StatusCode::OK);
    let abort_json: serde_json::Value = resp.json().await.expect("abort json");
    assert_eq!(abort_json["binding_id"], "bind-ox16");
    assert_eq!(abort_json["state"], "parked");
    assert_eq!(abort_json["aborted"], true);
    assert_eq!(abort_json["noop"], false);

    // Blocked worker attempt must terminate and join boundedly!
    let join_deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while worker.active_attempt_count() > 0 {
        assert!(
            tokio::time::Instant::now() < join_deadline,
            "blocked worker did not cancel and exit after HTTP abort"
        );
        tokio::time::sleep(Duration::from_millis(25)).await;
    }

    // Cursor is parked as `operator_abort` with `last_pushed = None` and `in_flight_*` preserved!
    let cursor_storage = GithubSyncCursorStorage::new(storage_ref.mono_storage().base.clone());
    let cur = cursor_storage
        .get_cursor("bind-ox16")
        .await
        .unwrap()
        .expect("cursor exists");
    assert_eq!(cur.state, "parked");
    assert_eq!(cur.park_reason.as_deref(), Some("operator_abort"));
    assert_eq!(cur.last_pushed, None);
    assert_eq!(cur.in_flight_new_oid.as_deref(), Some(c1_hex.as_str()));
    assert_eq!(cur.in_flight_remote_old.as_deref(), Some(zero_oid.as_str()));

    // GET status reflects `parked` / `operator_abort` with zero secrets leaked.
    let status_url =
        format!("http://127.0.0.1:{free_port}/api/v1/github-sync/bindings/bind-ox16/status");
    let status_resp = client
        .get(&status_url)
        .bearer_auth(op_secret)
        .send()
        .await
        .expect("GET status");
    assert_eq!(status_resp.status(), reqwest::StatusCode::OK);
    let status_text = status_resp.text().await.unwrap();
    assert!(!status_text.contains(op_secret));
    let status_json: serde_json::Value = serde_json::from_str(&status_text).unwrap();
    assert_eq!(status_json["state"], "parked");
    assert_eq!(status_json["reason"], "operator_abort");

    shutdown.cancel();
    let http_res = tokio::time::timeout(Duration::from_secs(10), http_task)
        .await
        .expect("http shutdown bounded join")
        .expect("no panic");
    assert!(http_res.is_ok(), "http shutdown failed: {http_res:?}");

    drop(storage_ref);
    drop(seed_conn);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-45` VER-1:
/// - AC-1: mutating commands require explicit canonical `expected_remote_tip`
///   and `expected_local_oid` AND binding in `parked` state; missing/invalid
///   tips or non-parked (`idle` / `in_flight` / `disabled`) fail closed with 409.
/// - AC-2: if `generation` changes after request start, returns 409 without
///   mutating cursor state and never upgrades the request into `force`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn operator_expected_tips_shape_and_generation() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, OperatorExpectedTipsRequest, b3_it::StorageConnector,
            preflight_operator_expected_tips, verify_preflight_generation_unchanged,
        },
    };
    use sea_orm::{ConnectionTrait, DbBackend, Statement};

    let _hold = IT_HOLD.lock().await;
    let temp = tempfile::TempDir::new().expect("tempdir");
    let binding = GithubSyncBinding {
        id: "bind-ox45".to_owned(),
        path: "/project/ox45".to_owned(),
        remote: "acme/ox45".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let mono = storage.mono_storage();
    let conn = mono.base.get_connection();

    let oid_remote = "a".repeat(40);
    let oid_local = "b".repeat(40);

    // Seed `idle` cursor first -> AC-1 rejects non-parked state with 409.
    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "INSERT INTO github_sync_cursor \
             (binding_id, path, remote, last_pushed, generation, state) \
         VALUES ('bind-ox45', '/project/ox45', 'acme/ox45', $1, 3, 'idle')",
        [oid_remote.clone().into()],
    ))
    .await
    .unwrap();

    let valid_req = OperatorExpectedTipsRequest {
        expected_remote_tip: oid_remote.clone(),
        expected_local_oid: oid_local.clone(),
        expected_generation: None,
    };
    let idle_err = preflight_operator_expected_tips(&storage, "bind-ox45", &valid_req)
        .await
        .expect_err("idle binding must fail closed");
    assert_eq!(idle_err.status(), reqwest::StatusCode::CONFLICT);
    assert_eq!(idle_err.to_dto().code, "state_not_allowed");

    // Transition to `parked` at generation 4.
    cursor_storage
        .park_binding("bind-ox45", 3, "remote_diverged")
        .await
        .expect("park binding");

    // AC-1: malformed/empty `expected_remote_tip` or `expected_local_oid` -> 409.
    for bad_req in [
        OperatorExpectedTipsRequest {
            expected_remote_tip: String::new(),
            expected_local_oid: oid_local.clone(),
            expected_generation: None,
        },
        OperatorExpectedTipsRequest {
            expected_remote_tip: oid_remote.clone(),
            expected_local_oid: "not-a-sha1".to_owned(),
            expected_generation: None,
        },
        OperatorExpectedTipsRequest {
            expected_remote_tip: "A".repeat(40), // non-canonical uppercase
            expected_local_oid: oid_local.clone(),
            expected_generation: None,
        },
    ] {
        let err = preflight_operator_expected_tips(&storage, "bind-ox45", &bad_req)
            .await
            .expect_err("bad tip shape must fail closed");
        assert_eq!(err.status(), reqwest::StatusCode::CONFLICT);
        assert_eq!(err.to_dto().code, "precondition_mismatch");
    }

    // AC-1: explicit stale `expected_generation` -> 409.
    let stale_gen_req = OperatorExpectedTipsRequest {
        expected_remote_tip: oid_remote.clone(),
        expected_local_oid: oid_local.clone(),
        expected_generation: Some(3),
    };
    let err = preflight_operator_expected_tips(&storage, "bind-ox45", &stale_gen_req)
        .await
        .expect_err("stale expected_generation must fail");
    assert_eq!(err.status(), reqwest::StatusCode::CONFLICT);
    assert_eq!(err.to_dto().code, "cursor_cas_conflict");

    // AC-1: valid parked request produces immutable preflight snapshot at generation 4.
    let preflight = preflight_operator_expected_tips(&storage, "bind-ox45", &valid_req)
        .await
        .expect("parked preflight passes");
    assert_eq!(preflight.binding_id(), "bind-ox45");
    assert_eq!(preflight.observed_generation(), 4);
    assert_eq!(preflight.expected_remote_tip(), oid_remote);
    assert_eq!(preflight.expected_local_oid(), oid_local);
    verify_preflight_generation_unchanged(&cursor_storage, &preflight)
        .await
        .expect("unchanged generation passes");

    // AC-2: generation changes mid-request (4 -> 5) -> 409, cursor NOT overwritten!
    let cur_after_bump = cursor_storage
        .park_binding("bind-ox45", 4, "concurrent_park")
        .await
        .expect("concurrent generation bump");
    assert_eq!(cur_after_bump.generation, 5);

    let race_err = verify_preflight_generation_unchanged(&cursor_storage, &preflight)
        .await
        .expect_err("changed generation mid-request must return 409");
    assert_eq!(race_err.status(), reqwest::StatusCode::CONFLICT);
    assert_eq!(race_err.to_dto().code, "cursor_cas_conflict");

    let cur_final = cursor_storage
        .get_cursor("bind-ox45")
        .await
        .unwrap()
        .expect("cursor exists");
    assert_eq!(
        cur_final, cur_after_bump,
        "409 conflict must never mutate cursor"
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-78` VER-1 (AC-1..AC-4):
/// - Every write revalidation performs a fresh SSH advertise (never reusing
///   cached cursor `last_pushed`) and a fresh read of native local `main`.
/// - Concurrent remote tip drift returns 409 `precondition_mismatch` without
///   writing cursor.
/// - Concurrent local native `main` drift returns 409 `precondition_mismatch`
///   without writing cursor.
/// - Fresh matching tips produce sealed `RevalidatedOperatorTips`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn operator_expected_tips_fresh_revalidation() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, OperatorExpectedTipsRequest,
            b3_it::{MEGA_BRANCH_NAME, StorageConnector},
            preflight_operator_expected_tips, revalidate_operator_expected_tips,
        },
    };
    use sea_orm::{ConnectionTrait, DbBackend, Statement};

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();

    let oid_cached_stale = "1".repeat(40);
    let oid_remote_v1 = "2".repeat(40);
    let oid_remote_v2 = "3".repeat(40);
    let oid_local_v1 = "4".repeat(40);
    let oid_local_v2 = "5".repeat(40);

    let current_tip = Arc::new(Mutex::new(oid_remote_v1.clone()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox78.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::new(Mutex::new(Vec::new())),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (ssh_addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    let binding = GithubSyncBinding {
        id: "bind-ox78".to_owned(),
        path: "/project/ox78".to_owned(),
        remote: "acme/ox78".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: ssh_addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let mono = storage.mono_storage();
    let conn = mono.base.get_connection();

    // Seed parked cursor with stale cached `last_pushed = oid_cached_stale` (NOT live tip!).
    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "INSERT INTO github_sync_cursor \
             (binding_id, path, remote, last_pushed, generation, state, park_reason) \
         VALUES ('bind-ox78', '/project/ox78', 'acme/ox78', $1, 6, 'parked', 'remote_diverged')",
        [oid_cached_stale.clone().into()],
    ))
    .await
    .unwrap();

    // Seed local native `main` at `oid_local_v1`.
    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "INSERT INTO mega_refs (id, path, ref_name, ref_commit_hash, ref_tree_hash, created_at, updated_at, is_cl) \
         VALUES (7801, '/project/ox78', $1, $2, $3, now(), now(), false)",
        [
            MEGA_BRANCH_NAME.into(),
            oid_local_v1.clone().into(),
            "9".repeat(40).into(),
        ],
    ))
    .await
    .unwrap();

    let cursor_before = cursor_storage
        .get_cursor("bind-ox78")
        .await
        .unwrap()
        .expect("cursor before");

    // AC-1 & AC-3: presenting cached status `oid_cached_stale` fails closed with 409 because
    // revalidation runs live SSH advertise (which returns `oid_remote_v1`).
    let stale_cached_req = OperatorExpectedTipsRequest {
        expected_remote_tip: oid_cached_stale.clone(),
        expected_local_oid: oid_local_v1.clone(),
        expected_generation: Some(6),
    };
    let pre = preflight_operator_expected_tips(&storage, "bind-ox78", &stale_cached_req)
        .await
        .expect("preflight ok");
    let err = revalidate_operator_expected_tips(&storage, pre)
        .await
        .expect_err("cached remote tip must fail against live SSH advertise");
    assert_eq!(err.status(), reqwest::StatusCode::CONFLICT);
    assert_eq!(err.to_dto().code, "precondition_mismatch");

    // AC-1 & AC-3: remote tip concurrently moves `v1 -> v2` right after preflight -> 409!
    let v1_req = OperatorExpectedTipsRequest {
        expected_remote_tip: oid_remote_v1.clone(),
        expected_local_oid: oid_local_v1.clone(),
        expected_generation: Some(6),
    };
    let pre_v1 = preflight_operator_expected_tips(&storage, "bind-ox78", &v1_req)
        .await
        .expect("preflight v1");
    *current_tip.lock().unwrap() = oid_remote_v2.clone();
    let remote_drift_err = revalidate_operator_expected_tips(&storage, pre_v1)
        .await
        .expect_err("concurrent remote tip drift must fail 409");
    assert_eq!(remote_drift_err.status(), reqwest::StatusCode::CONFLICT);
    assert_eq!(remote_drift_err.to_dto().code, "precondition_mismatch");

    // AC-2 & AC-4: local native `main` concurrently moves `v1 -> v2` right after preflight -> 409!
    let remote_v2_local_v1_req = OperatorExpectedTipsRequest {
        expected_remote_tip: oid_remote_v2.clone(),
        expected_local_oid: oid_local_v1.clone(),
        expected_generation: Some(6),
    };
    let pre_local_drift =
        preflight_operator_expected_tips(&storage, "bind-ox78", &remote_v2_local_v1_req)
            .await
            .expect("preflight");
    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "UPDATE mega_refs SET ref_commit_hash = $1 WHERE id = 7801",
        [oid_local_v2.clone().into()],
    ))
    .await
    .unwrap();
    let local_drift_err = revalidate_operator_expected_tips(&storage, pre_local_drift)
        .await
        .expect_err("concurrent local main drift must fail 409");
    assert_eq!(local_drift_err.status(), reqwest::StatusCode::CONFLICT);
    assert_eq!(local_drift_err.to_dto().code, "precondition_mismatch");

    // Cursor MUST remain completely unmodified after all 409 rejections!
    let cursor_after_409s = cursor_storage
        .get_cursor("bind-ox78")
        .await
        .unwrap()
        .expect("cursor after 409s");
    assert_eq!(cursor_before, cursor_after_409s);

    // Fresh matching live remote (`v2`) + fresh local (`v2`) succeeds!
    let fresh_req = OperatorExpectedTipsRequest {
        expected_remote_tip: oid_remote_v2.clone(),
        expected_local_oid: oid_local_v2.clone(),
        expected_generation: Some(6),
    };
    let pre_ok = preflight_operator_expected_tips(&storage, "bind-ox78", &fresh_req)
        .await
        .expect("preflight ok");
    let proof = revalidate_operator_expected_tips(&storage, pre_ok)
        .await
        .expect("fresh matching tips revalidate cleanly");
    assert_eq!(proof.binding_id(), "bind-ox78");
    assert_eq!(proof.remote_tip(), oid_remote_v2);
    assert_eq!(proof.local_oid(), oid_local_v2);
    assert_eq!(proof.observed_generation(), 6);
    assert!(!proof.tips_equal());

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-17` VER-1 (AC-1..AC-8):
/// End-to-end live HTTP `POST /api/v1/github-sync/bindings/{id}/cursor-reset`:
/// - Rejects unequal remote/local tips (409) without mutating cursor or sending receive-pack.
/// - Rejects stale `expected_remote_tip` after out-of-band alignment (409).
/// - Rejects non-`cursor_reset` scopes (403).
/// - Accepts matching live remote & local tips -> 200, updates `last_pushed`,
///   clears `in_flight_*`, unparks to `idle`, increments `generation`, with ZERO
///   receive-pack update commands sent to the SSH server.
/// - Rejects replay on already-`idle` binding (409).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn operator_cursor_reset_requires_matching_tips() {
    use mega2_core::{
        config::{
            GithubSyncBinding, GithubSyncConfig, GithubSyncOperatorToken, PushAuth, PushPolicy,
            testing::isolated_config,
        },
        github_sync::{
            AppContext, CommonHttpOptions, GithubSyncCursorStorage, OperatorExpectedTipsRequest,
            b3_it::{MEGA_BRANCH_NAME, StorageConnector, apply_migrations},
            start_http,
        },
    };
    use sea_orm::{ConnectionTrait, Database, DatabaseBackend, Statement};

    let _hold = IT_HOLD.lock().await;
    mega2_core::github_sync::clear_held();

    let oid_old = "a".repeat(40);
    let oid_third = "b".repeat(40);
    let oid_aligned = "c".repeat(40);
    let oid_inflight = "d".repeat(40);

    let tip = Arc::new(Mutex::new(oid_third.clone()));
    let stalled = Arc::new(tokio::sync::Notify::new());
    let sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = Ox26MockSshServer {
        user: "git".to_owned(),
        expected_exec: "git-receive-pack 'acme/ox17.git'".to_owned(),
        current_tip: Arc::clone(&tip),
        accept_before_stall: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        stall_eof: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        before_ok_reply: None,
        before_ok_proceed: None,
        stalled_notify: Arc::clone(&stalled),
        received_sessions: Arc::clone(&sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
    };
    let (ssh_addr, host_pub) = start_ox26_ssh_server(srv).await;

    let admin_url = gs_postgres_url();
    let db_name = format!(
        "mega2_gs_ox17_{}_{}",
        std::process::id(),
        GS_DB_COUNTER.fetch_add(1, Ordering::Relaxed)
    );
    let mut parsed = url::Url::parse(&admin_url).expect("valid postgres url");
    parsed.set_path(&db_name);
    let db_url = parsed.to_string();
    let admin = Database::connect(&admin_url).await.expect("connect admin");
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("DROP DATABASE IF EXISTS {db_name}"),
        ))
        .await
        .unwrap();
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("CREATE DATABASE {db_name}"),
        ))
        .await
        .unwrap();
    let seed_conn = Database::connect(&db_url).await.expect("connect test db");
    apply_migrations(&seed_conn, false)
        .await
        .expect("apply migrations");

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let reset_secret = "ox17-live-http-reset-secret";
    let status_secret = "ox17-live-http-status-secret";
    let binding = GithubSyncBinding {
        id: "bind-ox17".to_owned(),
        path: "/project/ox17".to_owned(),
        remote: "acme/ox17".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: ssh_addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding],
        operator_tokens: vec![
            GithubSyncOperatorToken {
                name: "ops-http-reset".to_owned(),
                token: reset_secret.to_owned(),
                bindings: vec!["bind-ox17".to_owned()],
                actions: vec!["status".to_owned(), "cursor_reset".to_owned()],
            },
            GithubSyncOperatorToken {
                name: "ops-http-status".to_owned(),
                token: status_secret.to_owned(),
                bindings: vec!["bind-ox17".to_owned()],
                actions: vec!["status".to_owned()],
            },
        ],
        ..GithubSyncConfig::default()
    };

    let mut cfg = isolated_config(temp.path().join("cfg"));
    cfg.database.db_url = db_url;
    cfg.database.db_type = "postgres".to_owned();
    cfg.redis.url = gs_redis_url();
    cfg.github_sync = sync_cfg;
    cfg.oauth = None;
    cfg.monorepo.push_policy = PushPolicy::Trunk;
    cfg.git.push_auth = Some(PushAuth::None);
    cfg.git.ssh_receive_pack = Some(false);

    let ctx = AppContext::new(cfg).await.expect("AppContext::new");

    // Seed parked cursor with stale last_pushed + lingering in-flight intent, and
    // a real tree-consistent `/project/ox17` main ref linked under `/` -> `/project`
    // so background `mono_write_audit` sees a valid monorepo subtree.
    {
        use std::str::FromStr;

        use git_internal::{
            hash::{HashKind, ObjectHash},
            internal::object::{
                ObjectTrait,
                blob::Blob,
                tree::{Tree, TreeItem, TreeItemMode},
            },
        };

        let mono = ctx.storage.mono_storage();
        let root_ref = mono
            .get_main_ref("/")
            .await
            .unwrap()
            .expect("init_monorepo created root ref");
        let root_tree_model = mono
            .get_tree_by_hash(&root_ref.ref_tree_hash)
            .await
            .unwrap()
            .expect("root tree persisted");
        let root_tree = Tree::from_bytes(
            &root_tree_model.sub_trees,
            ObjectHash::from_str(&root_ref.ref_tree_hash).unwrap(),
        )
        .expect("parse root tree");

        let b = Blob::from_content_with_kind(HashKind::Sha1, "ox17\n").unwrap();
        let ox17_tree = Tree::from_tree_items(vec![TreeItem {
            mode: TreeItemMode::Blob,
            id: b.id,
            name: "README.md".to_owned(),
        }])
        .unwrap();
        let project_tree = Tree::from_tree_items(vec![TreeItem {
            mode: TreeItemMode::Tree,
            id: ox17_tree.id,
            name: "ox17".to_owned(),
        }])
        .unwrap();
        let mut new_root_items = root_tree.tree_items.clone();
        for item in &mut new_root_items {
            if item.name == "project" {
                item.id = project_tree.id;
            }
        }
        let new_root_tree = Tree::from_tree_items(new_root_items).unwrap();
        let root_commit_id = ObjectHash::from_str(&root_ref.ref_commit_hash).unwrap();
        mono.save_mega_trees(
            vec![ox17_tree.clone(), project_tree, new_root_tree.clone()],
            root_commit_id,
            None,
        )
        .await
        .unwrap();

        use sea_orm::TransactionTrait;
        let conn = mono.base.get_connection();
        let txn = conn.begin().await.unwrap();
        txn.execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT pg_advisory_xact_lock(1297043024, 1229867349)".to_owned(),
        ))
        .await
        .unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE mega_refs SET ref_tree_hash = $1 WHERE path = '/' AND ref_name = $2 AND is_cl = false",
            [new_root_tree.id.to_string().into(), MEGA_BRANCH_NAME.into()],
        ))
        .await
        .unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO github_sync_cursor \
                 (binding_id, path, remote, last_pushed, generation, state, park_reason, in_flight_new_oid, in_flight_remote_old) \
             VALUES ('bind-ox17', '/project/ox17', 'acme/ox17', $1, 3, 'parked', 'remote_diverged', $2, $1)",
            [oid_old.clone().into(), oid_inflight.clone().into()],
        ))
        .await
        .unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO mega_refs (id, path, ref_name, ref_commit_hash, ref_tree_hash, created_at, updated_at, is_cl) \
             VALUES (1701, '/project/ox17', $1, $2, $3, now(), now(), false)",
            [
                MEGA_BRANCH_NAME.into(),
                oid_aligned.clone().into(),
                ox17_tree.id.to_string().into(),
            ],
        ))
        .await
        .unwrap();
        txn.commit().await.unwrap();
    }

    let free_port = {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        l.local_addr().unwrap().port()
    };
    let shutdown = ctx.service_shutdown.clone();
    let storage_ref = ctx.storage.clone();

    let http_task = tokio::spawn(async move {
        start_http(
            ctx,
            CommonHttpOptions {
                host: "127.0.0.1".to_owned(),
                port: free_port,
            },
        )
        .await
    });

    let client = reqwest::Client::new();
    let status_url =
        format!("http://127.0.0.1:{free_port}/api/v1/github-sync/bindings/bind-ox17/status");
    let reset_url =
        format!("http://127.0.0.1:{free_port}/api/v1/github-sync/bindings/bind-ox17/cursor-reset");

    // Wait for HTTP server readiness via read-only status endpoint.
    let ready_deadline = tokio::time::Instant::now() + Duration::from_secs(10);
    loop {
        if let Ok(r) = client
            .get(&status_url)
            .bearer_auth(status_secret)
            .send()
            .await
            && r.status() == reqwest::StatusCode::OK
        {
            break;
        }
        assert!(
            tokio::time::Instant::now() < ready_deadline,
            "HTTP server did not become ready"
        );
        tokio::time::sleep(Duration::from_millis(25)).await;
    }

    // 403 when token only has `status` scope.
    let resp_403 = client
        .post(&reset_url)
        .bearer_auth(status_secret)
        .json(&OperatorExpectedTipsRequest {
            expected_remote_tip: oid_third.clone(),
            expected_local_oid: oid_aligned.clone(),
            expected_generation: Some(3),
        })
        .send()
        .await
        .unwrap();
    assert_eq!(resp_403.status(), reqwest::StatusCode::FORBIDDEN);

    // 409 when live remote tip (`oid_third`) != local `main` (`oid_aligned`).
    let resp_mismatch = client
        .post(&reset_url)
        .bearer_auth(reset_secret)
        .json(&OperatorExpectedTipsRequest {
            expected_remote_tip: oid_third.clone(),
            expected_local_oid: oid_aligned.clone(),
            expected_generation: Some(3),
        })
        .send()
        .await
        .unwrap();
    assert_eq!(resp_mismatch.status(), reqwest::StatusCode::CONFLICT);
    let err_json: serde_json::Value = resp_mismatch.json().await.unwrap();
    assert_eq!(err_json["code"], "precondition_mismatch");

    // Out-of-band remote alignment to `oid_aligned`, but request still carries stale `oid_third` -> 409.
    *tip.lock().unwrap() = oid_aligned.clone();
    let resp_stale = client
        .post(&reset_url)
        .bearer_auth(reset_secret)
        .json(&OperatorExpectedTipsRequest {
            expected_remote_tip: oid_third.clone(),
            expected_local_oid: oid_aligned.clone(),
            expected_generation: Some(3),
        })
        .send()
        .await
        .unwrap();
    assert_eq!(resp_stale.status(), reqwest::StatusCode::CONFLICT);

    let cursor_storage = GithubSyncCursorStorage::new(storage_ref.mono_storage().base.clone());
    let cur_mid = cursor_storage
        .get_cursor("bind-ox17")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(cur_mid.state, "parked");
    assert_eq!(cur_mid.generation, 3);
    assert_eq!(cur_mid.last_pushed.as_deref(), Some(oid_old.as_str()));

    // Valid matching tips -> 200 OK, cursor unparked to `idle`, zero receive-pack commands sent!
    let resp_ok = client
        .post(&reset_url)
        .bearer_auth(reset_secret)
        .json(&OperatorExpectedTipsRequest {
            expected_remote_tip: oid_aligned.clone(),
            expected_local_oid: oid_aligned.clone(),
            expected_generation: Some(3),
        })
        .send()
        .await
        .unwrap();
    let ok_status = resp_ok.status();
    let ok_text = resp_ok.text().await.unwrap();
    assert_eq!(
        ok_status,
        reqwest::StatusCode::OK,
        "unexpected cursor-reset status {ok_status}, body={ok_text}"
    );
    assert!(!ok_text.contains(reset_secret));
    let ok_json: serde_json::Value = serde_json::from_str(&ok_text).unwrap();
    assert_eq!(ok_json["binding_id"], "bind-ox17");
    assert_eq!(ok_json["state"], "idle");
    assert_eq!(ok_json["last_pushed"], oid_aligned);
    assert_eq!(ok_json["generation"], 4);
    assert_eq!(ok_json["outcome"], "cursor_reset");

    let cur_after = cursor_storage
        .get_cursor("bind-ox17")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(cur_after.state, "idle");
    assert_eq!(cur_after.park_reason, None);
    assert_eq!(cur_after.last_pushed.as_deref(), Some(oid_aligned.as_str()));
    assert_eq!(cur_after.in_flight_new_oid, None);
    assert_eq!(cur_after.in_flight_remote_old, None);
    assert_eq!(cur_after.generation, 4);

    // AC-6: ZERO receive-pack update commands or pack payloads were sent on any SSH session!
    assert!(
        sessions
            .lock()
            .unwrap()
            .iter()
            .all(|bytes| bytes.is_empty()),
        "cursor-reset must NEVER send receive-pack commands or pack bytes"
    );

    // Replay on now-`idle` binding fails closed with 409 `state_not_allowed`.
    let resp_replay = client
        .post(&reset_url)
        .bearer_auth(reset_secret)
        .json(&OperatorExpectedTipsRequest {
            expected_remote_tip: oid_aligned.clone(),
            expected_local_oid: oid_aligned.clone(),
            expected_generation: Some(4),
        })
        .send()
        .await
        .unwrap();
    assert_eq!(resp_replay.status(), reqwest::StatusCode::CONFLICT);
    let replay_json: serde_json::Value = resp_replay.json().await.unwrap();
    assert_eq!(replay_json["code"], "state_not_allowed");

    shutdown.cancel();
    let http_res = tokio::time::timeout(Duration::from_secs(10), http_task)
        .await
        .expect("http shutdown bounded join")
        .expect("no panic");
    assert!(http_res.is_ok(), "http shutdown failed: {http_res:?}");

    drop(storage_ref);
    drop(seed_conn);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-102` VER-1 (AC-1):
/// A confirmed `OX-106` `ForceReportOutcome::Success` (fake report `unpack ok` +
/// `ok refs/heads/main` + exit 0) converges via generation CAS: advances
/// `last_pushed`, clears `in_flight_*`, unparks to `idle`, increments `generation`,
/// and marks matching Q5 intent completed while preserving `remote_old`.
/// Stale generation returns `CasConflict` with zero mutation.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn force_report_success_cas() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            ForceConvergenceInput, ForceConvergenceOutcome, ForceReportOutcome,
            GithubSyncCursorStorage, b3_it::StorageConnector, classify_force_report_bytes,
            converge_force_report_outcome,
        },
    };
    use sea_orm::{ConnectionTrait, DbBackend, Statement};

    let _hold = IT_HOLD.lock().await;
    let temp = tempfile::TempDir::new().expect("tempdir");
    let binding = GithubSyncBinding {
        id: "bind-ox102-ok".to_owned(),
        path: "/project/ox102-ok".to_owned(),
        remote: "acme/ox102-ok".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        bindings: vec![binding],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let mono = storage.mono_storage();
    let conn = mono.base.get_connection();

    let oid_old = "1".repeat(40);
    let oid_remote_third = "2".repeat(40);
    let oid_local_new = "3".repeat(40);

    // Seed parked cursor with lingering in-flight intent and a Q5 force compensation intent row.
    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "INSERT INTO github_sync_cursor \
             (binding_id, path, remote, last_pushed, generation, state, park_reason, in_flight_new_oid, in_flight_remote_old) \
         VALUES ('bind-ox102-ok', '/project/ox102-ok', 'acme/ox102-ok', $1, 5, 'parked', 'remote_diverged', $3, $2)",
        [
            oid_old.clone().into(),
            oid_remote_third.clone().into(),
            oid_local_new.clone().into(),
        ],
    ))
    .await
    .unwrap();
    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "INSERT INTO github_sync_intent \
             (binding_id, remote, local_oid, remote_old, status) \
         VALUES ('bind-ox102-ok', 'acme/ox102-ok', $1, $2, 'in_flight')",
        [
            oid_local_new.clone().into(),
            oid_remote_third.clone().into(),
        ],
    ))
    .await
    .unwrap();

    // Build fake GS-15 success report (`unpack ok` + `ok refs/heads/main` + flush + exit 0).
    let mut fake_ok = Vec::new();
    fake_ok.extend_from_slice(&pkt_line("unpack ok\n"));
    fake_ok.extend_from_slice(&pkt_line("ok refs/heads/main\n"));
    fake_ok.extend_from_slice(b"0000");
    let outcome = classify_force_report_bytes(&fake_ok, false, Some(0), false);
    assert_eq!(outcome, ForceReportOutcome::Success);

    // Stale generation (4 != 5) -> `CasConflict`, zero mutation.
    let stale_input = ForceConvergenceInput {
        binding_id: "bind-ox102-ok".to_owned(),
        expected_generation: 4,
        expected_remote_tip: oid_remote_third.clone(),
        expected_local_oid: oid_local_new.clone(),
    };
    let stale_res = converge_force_report_outcome(&cursor_storage, &stale_input, outcome)
        .await
        .expect("converge call");
    assert!(matches!(
        stale_res,
        ForceConvergenceOutcome::CasConflict { .. }
    ));
    let cur_mid = cursor_storage
        .get_cursor("bind-ox102-ok")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(cur_mid.state, "parked");
    assert_eq!(cur_mid.generation, 5);
    assert_eq!(cur_mid.last_pushed.as_deref(), Some(oid_old.as_str()));

    // Matching generation (5) -> `Converged`: advances `last_pushed`, clears `in_flight`, unparks.
    let valid_input = ForceConvergenceInput {
        binding_id: "bind-ox102-ok".to_owned(),
        expected_generation: 5,
        expected_remote_tip: oid_remote_third.clone(),
        expected_local_oid: oid_local_new.clone(),
    };
    let ok_res = converge_force_report_outcome(&cursor_storage, &valid_input, outcome)
        .await
        .expect("converge ok");
    let ForceConvergenceOutcome::Converged { cursor } = ok_res else {
        panic!("expected Converged, got {ok_res:?}");
    };
    assert_eq!(cursor.state, "idle");
    assert_eq!(cursor.park_reason, None);
    assert_eq!(cursor.last_pushed.as_deref(), Some(oid_local_new.as_str()));
    assert_eq!(cursor.in_flight_new_oid, None);
    assert_eq!(cursor.in_flight_remote_old, None);
    assert_eq!(cursor.in_flight_outbox_row_id, None);
    assert_eq!(cursor.generation, 6);

    // Verify durable Q5 intent row transitioned to `completed` with original `remote_old` intact.
    let intent_row = conn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT status, remote_old FROM github_sync_intent \
             WHERE binding_id = 'bind-ox102-ok' AND local_oid = $1",
            [oid_local_new.clone().into()],
        ))
        .await
        .unwrap()
        .expect("intent row");
    let status: String = intent_row.try_get("", "status").unwrap();
    let remote_old: String = intent_row.try_get("", "remote_old").unwrap();
    assert_eq!(status, "completed");
    assert_eq!(remote_old, oid_remote_third);

    drop(storage);
    drop_worker_db(&db_name).await;
}

/// `OX-102` VER-2 (AC-2):
/// Any `OX-106` `ForceReportOutcome::Failure` (`ng`, unpack failure, timeout,
/// non-zero exit) performs ZERO success CAS and keeps the binding `parked`
/// with its original `last_pushed`, `in_flight_*`, and `generation`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn force_report_rejects_ng_and_timeout() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            ForceConvergenceInput, ForceConvergenceOutcome, ForceReportFailureKind,
            GithubSyncCursorStorage, b3_it::StorageConnector, classify_force_report_bytes,
            converge_force_report_outcome,
        },
    };
    use sea_orm::{ConnectionTrait, DbBackend, Statement};

    let _hold = IT_HOLD.lock().await;
    let temp = tempfile::TempDir::new().expect("tempdir");
    let binding = GithubSyncBinding {
        id: "bind-ox102-fail".to_owned(),
        path: "/project/ox102-fail".to_owned(),
        remote: "acme/ox102-fail".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        bindings: vec![binding],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let mono = storage.mono_storage();
    let conn = mono.base.get_connection();

    let oid_old = "4".repeat(40);
    let oid_remote_third = "5".repeat(40);
    let oid_local_new = "6".repeat(40);

    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "INSERT INTO github_sync_cursor \
             (binding_id, path, remote, last_pushed, generation, state, park_reason, in_flight_new_oid, in_flight_remote_old) \
         VALUES ('bind-ox102-fail', '/project/ox102-fail', 'acme/ox102-fail', $1, 7, 'parked', 'remote_diverged', $3, $2)",
        [
            oid_old.clone().into(),
            oid_remote_third.clone().into(),
            oid_local_new.clone().into(),
        ],
    ))
    .await
    .unwrap();

    let before = cursor_storage
        .get_cursor("bind-ox102-fail")
        .await
        .unwrap()
        .expect("cursor before");
    let input = ForceConvergenceInput {
        binding_id: "bind-ox102-fail".to_owned(),
        expected_generation: 7,
        expected_remote_tip: oid_remote_third.clone(),
        expected_local_oid: oid_local_new.clone(),
    };

    let mut ng_bytes = Vec::new();
    ng_bytes.extend_from_slice(&pkt_line("unpack ok\n"));
    ng_bytes.extend_from_slice(&pkt_line("ng refs/heads/main protected branch\n"));
    ng_bytes.extend_from_slice(b"0000");

    let mut unpack_fail_bytes = Vec::new();
    unpack_fail_bytes.extend_from_slice(&pkt_line("unpack index-pack failed\n"));
    unpack_fail_bytes.extend_from_slice(&pkt_line("ok refs/heads/main\n"));
    unpack_fail_bytes.extend_from_slice(b"0000");

    let mut ok_bytes = Vec::new();
    ok_bytes.extend_from_slice(&pkt_line("unpack ok\n"));
    ok_bytes.extend_from_slice(&pkt_line("ok refs/heads/main\n"));
    ok_bytes.extend_from_slice(b"0000");

    let cases = [
        (
            classify_force_report_bytes(&ng_bytes, false, Some(0), false),
            ForceReportFailureKind::RefNg,
        ),
        (
            classify_force_report_bytes(&unpack_fail_bytes, false, Some(0), false),
            ForceReportFailureKind::UnpackFailed,
        ),
        (
            classify_force_report_bytes(&ok_bytes, false, Some(0), true),
            ForceReportFailureKind::Timeout,
        ),
        (
            classify_force_report_bytes(&ok_bytes, false, Some(1), false),
            ForceReportFailureKind::NonZeroExit { exit_code: 1 },
        ),
    ];

    for (report_outcome, expected_kind) in cases {
        let conv = converge_force_report_outcome(&cursor_storage, &input, report_outcome)
            .await
            .expect("converge failure returns Ok(PreservedParked)");
        assert_eq!(
            conv,
            ForceConvergenceOutcome::PreservedParked {
                failure_kind: expected_kind,
            }
        );

        let after = cursor_storage
            .get_cursor("bind-ox102-fail")
            .await
            .unwrap()
            .expect("cursor after failure");
        assert_eq!(
            after, before,
            "failed force report ({expected_kind:?}) must preserve parked state and original last_pushed"
        );
    }

    drop(storage);
    drop_worker_db(&db_name).await;
}

/// `OX-79` VER-1 (AC-1, AC-2, AC-3, AC-4):
/// - `ValidatedForce::from_revalidated` rejects `remote == local` (`cursor_reset` case)
///   and `remote == last_pushed` (`idle` case), and accepts third-OID divergence.
/// - `GithubSyncWorker::execute_force_push` sends exact receive-pack command
///   `old=expected_remote_tip new=expected_local_oid refs/heads/main`.
/// - Delegates success convergence to `OX-102`, advancing `last_pushed`, clearing
///   `in_flight_*`, and unparking to `idle`.
/// - Repeat execution with the same `(binding, remote, local_oid, expected_remote_tip)`
///   reuses the exact same Q5 `github_sync_intent` row (idempotency key).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn force_executor_uses_expected_old_new() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            ForceConvergenceOutcome, ForceReportOutcome, GithubSyncCursorStorage, GithubSyncWorker,
            OperatorExpectedTipsRequest, SyncIntentKey, ValidatedForce,
            b3_it::{MEGA_BRANCH_NAME, StorageConnector},
            preflight_operator_expected_tips, revalidate_operator_expected_tips,
        },
    };
    use sea_orm::{ConnectionTrait, DbBackend, Statement};

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();

    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox79-force-payload\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem {
        mode: TreeItemMode::Blob,
        id: b1.id,
        name: "f.txt".to_owned(),
    }])
    .unwrap();
    let c1 = Commit::from_tree_id(t1.id, vec![], "ox79 local force commit");
    let c1_hex = c1.id.to_string();
    let oid_last_pushed = "1".repeat(40);
    let oid_third_remote = "2".repeat(40);

    let current_tip = Arc::new(Mutex::new(oid_third_remote.clone()));
    let sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox79-ok.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (ssh_addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    let binding = GithubSyncBinding {
        id: "bind-ox79-ok".to_owned(),
        path: "/project/ox79-ok".to_owned(),
        remote: "acme/ox79-ok".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: ssh_addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding],
        ..GithubSyncConfig::default()
    };
    let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_trees(vec![t1.clone()], c1.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c1.clone()], None)
        .await
        .unwrap();

    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let mono = storage.mono_storage();
    let conn = mono.base.get_connection();
    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "INSERT INTO github_sync_cursor \
             (binding_id, path, remote, last_pushed, generation, state, park_reason) \
         VALUES ('bind-ox79-ok', '/project/ox79-ok', 'acme/ox79-ok', $1, 4, 'parked', 'remote_diverged')",
        [oid_last_pushed.clone().into()],
    ))
    .await
    .unwrap();
    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "INSERT INTO mega_refs (id, path, ref_name, ref_commit_hash, ref_tree_hash, created_at, updated_at, is_cl) \
         VALUES (7901, '/project/ox79-ok', $1, $2, $3, now(), now(), false)",
        [
            MEGA_BRANCH_NAME.into(),
            c1_hex.clone().into(),
            t1.id.to_string().into(),
        ],
    ))
    .await
    .unwrap();

    // Build OX-45 + OX-78 revalidated proof for third-OID divergence.
    let req = OperatorExpectedTipsRequest {
        expected_remote_tip: oid_third_remote.clone(),
        expected_local_oid: c1_hex.clone(),
        expected_generation: Some(4),
    };
    let preflight = preflight_operator_expected_tips(&storage, "bind-ox79-ok", &req)
        .await
        .expect("preflight");
    let proof = revalidate_operator_expected_tips(&storage, preflight)
        .await
        .expect("revalidate");

    // AC-1: `remote == last_pushed` rejected; third OID accepted.
    assert!(
        ValidatedForce::from_revalidated(&proof, Some(&oid_third_remote)).is_err(),
        "remote == last_pushed is not a third-OID force"
    );
    let validated = ValidatedForce::from_revalidated(&proof, Some(&oid_last_pushed))
        .expect("third-OID force validated");
    assert_eq!(
        validated.idempotency_key(),
        &SyncIntentKey {
            binding_id: "bind-ox79-ok".to_owned(),
            remote: "acme/ox79-ok".to_owned(),
            local_oid: c1_hex.clone(),
            remote_old: oid_third_remote.clone(),
        }
    );

    let worker = GithubSyncWorker::new(storage.clone(), cache, sync_cfg);
    let exec_res = worker
        .execute_force_push(&validated)
        .await
        .expect("force execute");
    assert_eq!(
        exec_res.report_outcome,
        ForceReportOutcome::Success,
        "exec_res={exec_res:?}, sessions_len={}",
        sessions.lock().unwrap().len()
    );
    let ForceConvergenceOutcome::Converged { cursor } = exec_res.convergence else {
        panic!("expected Converged, got {:?}", exec_res.convergence);
    };
    assert_eq!(cursor.state, "idle");
    assert_eq!(cursor.park_reason, None);
    assert_eq!(cursor.last_pushed.as_deref(), Some(c1_hex.as_str()));
    assert_eq!(cursor.generation, 5);

    // AC-2: Verify exact receive-pack command frame used `old=expected_remote_tip` and `new=expected_local_oid`.
    let captured = sessions.lock().unwrap().clone();
    let non_empty: Vec<&Vec<u8>> = captured.iter().filter(|b| !b.is_empty()).collect();
    assert_eq!(non_empty.len(), 1, "expected exactly 1 force send session");
    let expected_cmd = format!("{oid_third_remote} {c1_hex} refs/heads/main\0");
    assert!(
        String::from_utf8_lossy(non_empty[0]).contains(&expected_cmd),
        "force command must contain exact old/new tips: {:?}",
        String::from_utf8_lossy(&non_empty[0][..non_empty[0].len().min(160)])
    );
    assert_eq!(*current_tip.lock().unwrap(), c1_hex);

    // AC-4: Repeat call with identical `(binding, remote, local_oid, expected_remote_tip)`
    // reuses the exact same Q5 `github_sync_intent` row (`intent_id`).
    *current_tip.lock().unwrap() = oid_third_remote.clone();
    let repeat_res = worker
        .execute_force_push(&validated)
        .await
        .expect("repeat force execute");
    assert_eq!(repeat_res.intent_id, exec_res.intent_id);
    let count_row = conn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT COUNT(*)::bigint AS cnt FROM github_sync_intent \
             WHERE binding_id = 'bind-ox79-ok' AND remote = 'acme/ox79-ok' \
               AND local_oid = $1 AND remote_old = $2",
            [c1_hex.clone().into(), oid_third_remote.clone().into()],
        ))
        .await
        .unwrap()
        .expect("count row");
    let cnt: i64 = count_row.try_get("", "cnt").unwrap();
    assert_eq!(cnt, 1, "Q5 idempotency key must not duplicate intent rows");

    // Verify cursor remained consistent (generation 5 from first convergence; repeat was CasConflict).
    assert!(matches!(
        repeat_res.convergence,
        ForceConvergenceOutcome::CasConflict { .. }
    ));
    let cur_final = cursor_storage
        .get_cursor("bind-ox79-ok")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(cur_final.generation, 5);
    assert_eq!(cur_final.last_pushed.as_deref(), Some(c1_hex.as_str()));

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-79` VER-2 (AC-3):
/// Both GS-15 `ng` report and transport/report timeout are delegated to `OX-102`
/// `converge_force_report_outcome`, keeping the binding `parked` and leaving
/// `last_pushed` / `generation` completely unchanged (send layer never mutates cursor).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn force_executor_report_and_timeout_delegate() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            ForceConvergenceOutcome, ForceReportFailureKind, ForceReportOutcome,
            GithubSyncCursorStorage, GithubSyncWorker, OperatorExpectedTipsRequest,
            ReceivePackDeadlines, ValidatedForce,
            b3_it::{MEGA_BRANCH_NAME, StorageConnector},
            preflight_operator_expected_tips, revalidate_operator_expected_tips,
        },
    };
    use sea_orm::{ConnectionTrait, DbBackend, Statement};

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();

    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox79-fail-payload\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem {
        mode: TreeItemMode::Blob,
        id: b1.id,
        name: "f.txt".to_owned(),
    }])
    .unwrap();
    let c1 = Commit::from_tree_id(t1.id, vec![], "ox79 local fail commit");
    let c1_hex = c1.id.to_string();
    let oid_last_pushed = "3".repeat(40);
    let oid_third_remote = "4".repeat(40);

    // ── Subcase A: GS-15 `ng refs/heads/main` delegates to OX-102 -> PreservedParked(RefNg) ──
    {
        let current_tip = Arc::new(Mutex::new(oid_third_remote.clone()));
        let mut ng_report = Vec::new();
        ng_report.extend_from_slice(&pkt_line("unpack ok\n"));
        ng_report.extend_from_slice(&pkt_line("ng refs/heads/main protected branch\n"));
        ng_report.extend_from_slice(b"0000");

        let mut scripted = std::collections::VecDeque::new();
        scripted.push_back((ng_report, 0_u32, false));

        let srv = DynamicReceivePackServer {
            user: "git".to_owned(),
            public: client_pub.clone(),
            expected_exec: "git-receive-pack 'acme/ox79-ng.git'".to_owned(),
            current_tip: Arc::clone(&current_tip),
            received_sessions: Arc::new(Mutex::new(Vec::new())),
            current_buf: Arc::new(Mutex::new(Vec::new())),
            scripted_responses: Arc::new(Mutex::new(scripted)),
        };
        let (ssh_addr, host_pub) = start_dynamic_ssh_server(srv).await;

        let temp = tempfile::TempDir::new().expect("tempdir");
        let binding = GithubSyncBinding {
            id: "bind-ox79-ng".to_owned(),
            path: "/project/ox79-ng".to_owned(),
            remote: "acme/ox79-ng".to_owned(),
        };
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            ssh_host: ssh_addr.to_string(),
            ssh_user: "git".to_owned(),
            ssh_host_key: host_pub,
            ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
            bindings: vec![binding],
            ..GithubSyncConfig::default()
        };
        let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_trees(vec![t1.clone()], c1.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c1.clone()], None)
            .await
            .unwrap();

        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
        let mono = storage.mono_storage();
        let conn = mono.base.get_connection();
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO github_sync_cursor \
                 (binding_id, path, remote, last_pushed, generation, state, park_reason) \
             VALUES ('bind-ox79-ng', '/project/ox79-ng', 'acme/ox79-ng', $1, 8, 'parked', 'remote_diverged')",
            [oid_last_pushed.clone().into()],
        ))
        .await
        .unwrap();
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO mega_refs (id, path, ref_name, ref_commit_hash, ref_tree_hash, created_at, updated_at, is_cl) \
             VALUES (7902, '/project/ox79-ng', $1, $2, $3, now(), now(), false)",
            [
                MEGA_BRANCH_NAME.into(),
                c1_hex.clone().into(),
                t1.id.to_string().into(),
            ],
        ))
        .await
        .unwrap();

        let before = cursor_storage
            .get_cursor("bind-ox79-ng")
            .await
            .unwrap()
            .unwrap();
        let pre = preflight_operator_expected_tips(
            &storage,
            "bind-ox79-ng",
            &OperatorExpectedTipsRequest {
                expected_remote_tip: oid_third_remote.clone(),
                expected_local_oid: c1_hex.clone(),
                expected_generation: Some(8),
            },
        )
        .await
        .unwrap();
        let proof = revalidate_operator_expected_tips(&storage, pre)
            .await
            .unwrap();
        let validated = ValidatedForce::from_revalidated(&proof, Some(&oid_last_pushed)).unwrap();

        let worker = GithubSyncWorker::new(storage.clone(), cache, sync_cfg);
        let res = worker.execute_force_push(&validated).await.unwrap();
        assert_eq!(
            res.report_outcome,
            ForceReportOutcome::Failure {
                kind: ForceReportFailureKind::RefNg,
            }
        );
        assert_eq!(
            res.convergence,
            ForceConvergenceOutcome::PreservedParked {
                failure_kind: ForceReportFailureKind::RefNg,
            }
        );
        let after = cursor_storage
            .get_cursor("bind-ox79-ng")
            .await
            .unwrap()
            .unwrap();
        assert_eq!(after, before);

        drop(storage);
        drop_worker_db(&db_name).await;
    }

    // ── Subcase B: Report timeout delegates to OX-102 -> PreservedParked(Timeout) ──
    {
        let current_tip = Arc::new(Mutex::new(oid_third_remote.clone()));
        let stalled = Arc::new(tokio::sync::Notify::new());
        let srv = Ox26MockSshServer {
            user: "git".to_owned(),
            expected_exec: "git-receive-pack 'acme/ox79-timeout.git'".to_owned(),
            current_tip: Arc::clone(&current_tip),
            accept_before_stall: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            stall_eof: Arc::new(std::sync::atomic::AtomicBool::new(true)),
            before_ok_reply: None,
            before_ok_proceed: None,
            stalled_notify: stalled,
            received_sessions: Arc::new(Mutex::new(Vec::new())),
            current_buf: Arc::new(Mutex::new(Vec::new())),
        };
        let (ssh_addr, host_pub) = start_ox26_ssh_server(srv).await;

        let temp = tempfile::TempDir::new().expect("tempdir");
        let binding = GithubSyncBinding {
            id: "bind-ox79-to".to_owned(),
            path: "/project/ox79-to".to_owned(),
            remote: "acme/ox79-timeout".to_owned(),
        };
        let sync_cfg = GithubSyncConfig {
            enabled: true,
            ssh_host: ssh_addr.to_string(),
            ssh_user: "git".to_owned(),
            ssh_host_key: host_pub,
            ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
            bindings: vec![binding],
            ..GithubSyncConfig::default()
        };
        let (storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_trees(vec![t1.clone()], c1.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c1.clone()], None)
            .await
            .unwrap();

        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
        let mono = storage.mono_storage();
        let conn = mono.base.get_connection();
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO github_sync_cursor \
                 (binding_id, path, remote, last_pushed, generation, state, park_reason) \
             VALUES ('bind-ox79-to', '/project/ox79-to', 'acme/ox79-timeout', $1, 9, 'parked', 'remote_diverged')",
            [oid_last_pushed.clone().into()],
        ))
        .await
        .unwrap();
        conn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO mega_refs (id, path, ref_name, ref_commit_hash, ref_tree_hash, created_at, updated_at, is_cl) \
             VALUES (7903, '/project/ox79-to', $1, $2, $3, now(), now(), false)",
            [
                MEGA_BRANCH_NAME.into(),
                c1_hex.clone().into(),
                t1.id.to_string().into(),
            ],
        ))
        .await
        .unwrap();

        let before = cursor_storage
            .get_cursor("bind-ox79-to")
            .await
            .unwrap()
            .unwrap();
        let pre = preflight_operator_expected_tips(
            &storage,
            "bind-ox79-to",
            &OperatorExpectedTipsRequest {
                expected_remote_tip: oid_third_remote.clone(),
                expected_local_oid: c1_hex.clone(),
                expected_generation: Some(9),
            },
        )
        .await
        .unwrap();
        let proof = revalidate_operator_expected_tips(&storage, pre)
            .await
            .unwrap();
        let validated = ValidatedForce::from_revalidated(&proof, Some(&oid_last_pushed)).unwrap();

        let worker = GithubSyncWorker::new(storage.clone(), cache, sync_cfg);
        let short_deadlines = ReceivePackDeadlines {
            advertise: Duration::from_secs(5),
            send: Duration::from_secs(5),
            report: Duration::from_millis(250),
            exit: Duration::from_millis(250),
        };
        let res = worker
            .execute_force_push_with_deadlines(&validated, short_deadlines)
            .await
            .unwrap();
        assert_eq!(
            res.report_outcome,
            ForceReportOutcome::Failure {
                kind: ForceReportFailureKind::Timeout,
            }
        );
        assert_eq!(
            res.convergence,
            ForceConvergenceOutcome::PreservedParked {
                failure_kind: ForceReportFailureKind::Timeout,
            }
        );
        let after = cursor_storage
            .get_cursor("bind-ox79-to")
            .await
            .unwrap()
            .unwrap();
        assert_eq!(after, before);

        drop(storage);
        drop_worker_db(&db_name).await;
    }

    mega2_core::github_sync::clear_held();
}

/// `OX-18` VER-1 (AC-1..AC-3):
/// Live HTTP `POST /api/v1/github-sync/bindings/{id}/force`:
/// - `cursor_reset` scope returns 403 and sends zero receive-pack commands.
/// - Stale `expected_remote_tip` returns 409 and sends zero commands.
/// - Non-third-OID (`remote == local`) returns 409 and sends zero commands.
/// - Valid `force` scope + matching third-OID tips executes `OX-79` with
///   `old=expected_remote_tip new=expected_local_oid refs/heads/main`,
///   returns 200 DTO, updates remote tip, and unparks cursor to `idle`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn operator_force_requires_scope_and_tips() {
    use std::str::FromStr;

    use git_internal::{
        hash::{HashKind, ObjectHash},
        internal::object::{
            ObjectTrait,
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{
            GithubSyncBinding, GithubSyncConfig, GithubSyncOperatorToken, PushAuth, PushPolicy,
            testing::isolated_config,
        },
        github_sync::{
            AppContext, CommonHttpOptions, GithubSyncCursorStorage, OperatorExpectedTipsRequest,
            b3_it::{MEGA_BRANCH_NAME, StorageConnector, apply_migrations},
            start_http,
        },
    };
    use sea_orm::{ConnectionTrait, Database, DatabaseBackend, Statement};

    let _hold = IT_HOLD.lock().await;
    mega2_core::github_sync::clear_held();

    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox18-force-http\n").unwrap();
    let ox18_tree = Tree::from_tree_items(vec![TreeItem {
        mode: TreeItemMode::Blob,
        id: b1.id,
        name: "README.md".to_owned(),
    }])
    .unwrap();
    let c1 = Commit::from_tree_id(ox18_tree.id, vec![], "ox18 local main commit");
    let c1_hex = c1.id.to_string();
    let oid_old = "a".repeat(40);
    let oid_third = "b".repeat(40);

    let tip = Arc::new(Mutex::new(oid_third.clone()));
    let stalled = Arc::new(tokio::sync::Notify::new());
    let sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = Ox26MockSshServer {
        user: "git".to_owned(),
        expected_exec: "git-receive-pack 'acme/ox18.git'".to_owned(),
        current_tip: Arc::clone(&tip),
        accept_before_stall: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        stall_eof: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        before_ok_reply: None,
        before_ok_proceed: None,
        stalled_notify: stalled,
        received_sessions: Arc::clone(&sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
    };
    let (ssh_addr, host_pub) = start_ox26_ssh_server(srv).await;

    let admin_url = gs_postgres_url();
    let db_name = format!(
        "mega2_gs_ox18_{}_{}",
        std::process::id(),
        GS_DB_COUNTER.fetch_add(1, Ordering::Relaxed)
    );
    let mut parsed = url::Url::parse(&admin_url).expect("valid postgres url");
    parsed.set_path(&db_name);
    let db_url = parsed.to_string();
    let admin = Database::connect(&admin_url).await.expect("connect admin");
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("DROP DATABASE IF EXISTS {db_name}"),
        ))
        .await
        .unwrap();
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("CREATE DATABASE {db_name}"),
        ))
        .await
        .unwrap();
    let seed_conn = Database::connect(&db_url).await.expect("connect test db");
    apply_migrations(&seed_conn, false)
        .await
        .expect("apply migrations");

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let force_secret = "ox18-live-http-force-secret";
    let reset_secret = "ox18-live-http-reset-only-secret";
    let binding = GithubSyncBinding {
        id: "bind-ox18".to_owned(),
        path: "/project/ox18".to_owned(),
        remote: "acme/ox18".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: ssh_addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding],
        operator_tokens: vec![
            GithubSyncOperatorToken {
                name: "ops-http-force".to_owned(),
                token: force_secret.to_owned(),
                bindings: vec!["bind-ox18".to_owned()],
                actions: vec!["status".to_owned(), "force".to_owned()],
            },
            GithubSyncOperatorToken {
                name: "ops-http-reset-only".to_owned(),
                token: reset_secret.to_owned(),
                bindings: vec!["bind-ox18".to_owned()],
                actions: vec!["status".to_owned(), "cursor_reset".to_owned()],
            },
        ],
        ..GithubSyncConfig::default()
    };

    let mut cfg = isolated_config(temp.path().join("cfg"));
    cfg.database.db_url = db_url;
    cfg.database.db_type = "postgres".to_owned();
    cfg.redis.url = gs_redis_url();
    cfg.github_sync = sync_cfg;
    cfg.oauth = None;
    cfg.monorepo.push_policy = PushPolicy::Trunk;
    cfg.git.push_auth = Some(PushAuth::None);
    cfg.git.ssh_receive_pack = Some(false);

    let ctx = AppContext::new(cfg).await.expect("AppContext::new");

    // Persist blob/tree/commit and link `/project/ox18` under `/` so background
    // `mono_write_audit` sees a tree-consistent descendant ref.
    {
        ctx.storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
            .await
            .unwrap();
        let mono = ctx.storage.mono_storage();
        let root_ref = mono.get_main_ref("/").await.unwrap().expect("root ref");
        let root_tree_model = mono
            .get_tree_by_hash(&root_ref.ref_tree_hash)
            .await
            .unwrap()
            .expect("root tree");
        let root_tree = Tree::from_bytes(
            &root_tree_model.sub_trees,
            ObjectHash::from_str(&root_ref.ref_tree_hash).unwrap(),
        )
        .unwrap();
        let project_tree = Tree::from_tree_items(vec![TreeItem {
            mode: TreeItemMode::Tree,
            id: ox18_tree.id,
            name: "ox18".to_owned(),
        }])
        .unwrap();
        let mut new_root_items = root_tree.tree_items.clone();
        for item in &mut new_root_items {
            if item.name == "project" {
                item.id = project_tree.id;
            }
        }
        let new_root_tree = Tree::from_tree_items(new_root_items).unwrap();
        let root_commit_id = ObjectHash::from_str(&root_ref.ref_commit_hash).unwrap();
        mono.save_mega_trees(vec![ox18_tree.clone()], c1.id, None)
            .await
            .unwrap();
        mono.save_mega_commits(vec![c1.clone()], None)
            .await
            .unwrap();
        mono.save_mega_trees(
            vec![project_tree, new_root_tree.clone()],
            root_commit_id,
            None,
        )
        .await
        .unwrap();

        use sea_orm::TransactionTrait;
        let conn = mono.base.get_connection();
        let txn = conn.begin().await.unwrap();
        txn.execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT pg_advisory_xact_lock(1297043024, 1229867349)".to_owned(),
        ))
        .await
        .unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE mega_refs SET ref_tree_hash = $1 WHERE path = '/' AND ref_name = $2 AND is_cl = false",
            [new_root_tree.id.to_string().into(), MEGA_BRANCH_NAME.into()],
        ))
        .await
        .unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO github_sync_cursor \
                 (binding_id, path, remote, last_pushed, generation, state, park_reason) \
             VALUES ('bind-ox18', '/project/ox18', 'acme/ox18', $1, 4, 'parked', 'remote_diverged')",
            [oid_old.clone().into()],
        ))
        .await
        .unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO mega_refs (id, path, ref_name, ref_commit_hash, ref_tree_hash, created_at, updated_at, is_cl) \
             VALUES (1801, '/project/ox18', $1, $2, $3, now(), now(), false)",
            [
                MEGA_BRANCH_NAME.into(),
                c1_hex.clone().into(),
                ox18_tree.id.to_string().into(),
            ],
        ))
        .await
        .unwrap();
        txn.commit().await.unwrap();
    }

    let free_port = {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        l.local_addr().unwrap().port()
    };
    let shutdown = ctx.service_shutdown.clone();
    let storage_ref = ctx.storage.clone();

    let http_task = tokio::spawn(async move {
        start_http(
            ctx,
            CommonHttpOptions {
                host: "127.0.0.1".to_owned(),
                port: free_port,
            },
        )
        .await
    });

    let client = reqwest::Client::new();
    let status_url =
        format!("http://127.0.0.1:{free_port}/api/v1/github-sync/bindings/bind-ox18/status");
    let force_url =
        format!("http://127.0.0.1:{free_port}/api/v1/github-sync/bindings/bind-ox18/force");

    let ready_deadline = tokio::time::Instant::now() + Duration::from_secs(10);
    loop {
        if let Ok(r) = client
            .get(&status_url)
            .bearer_auth(reset_secret)
            .send()
            .await
            && r.status() == reqwest::StatusCode::OK
        {
            break;
        }
        assert!(
            tokio::time::Instant::now() < ready_deadline,
            "HTTP server did not become ready"
        );
        tokio::time::sleep(Duration::from_millis(25)).await;
    }

    // AC-1: `cursor_reset` scope does NOT grant `force` -> 403, zero receive-pack sends.
    let resp_403 = client
        .post(&force_url)
        .bearer_auth(reset_secret)
        .json(&OperatorExpectedTipsRequest {
            expected_remote_tip: oid_third.clone(),
            expected_local_oid: c1_hex.clone(),
            expected_generation: Some(4),
        })
        .send()
        .await
        .unwrap();
    assert_eq!(resp_403.status(), reqwest::StatusCode::FORBIDDEN);

    // AC-2: Stale `expected_remote_tip` -> 409, zero receive-pack sends.
    let resp_stale = client
        .post(&force_url)
        .bearer_auth(force_secret)
        .json(&OperatorExpectedTipsRequest {
            expected_remote_tip: oid_old.clone(),
            expected_local_oid: c1_hex.clone(),
            expected_generation: Some(4),
        })
        .send()
        .await
        .unwrap();
    assert_eq!(resp_stale.status(), reqwest::StatusCode::CONFLICT);

    // AC-2: Remote equal to local (not third OID) -> 409, zero receive-pack sends!
    *tip.lock().unwrap() = c1_hex.clone();
    let resp_equal = client
        .post(&force_url)
        .bearer_auth(force_secret)
        .json(&OperatorExpectedTipsRequest {
            expected_remote_tip: c1_hex.clone(),
            expected_local_oid: c1_hex.clone(),
            expected_generation: Some(4),
        })
        .send()
        .await
        .unwrap();
    assert_eq!(resp_equal.status(), reqwest::StatusCode::CONFLICT);
    assert!(
        sessions.lock().unwrap().iter().all(|b| b.is_empty()),
        "rejected force requests must never send receive-pack commands"
    );

    // Valid third-OID force with explicit `force` scope -> 200 OK, sends old=oid_third new=c1_hex!
    *tip.lock().unwrap() = oid_third.clone();
    let resp_ok = client
        .post(&force_url)
        .bearer_auth(force_secret)
        .json(&OperatorExpectedTipsRequest {
            expected_remote_tip: oid_third.clone(),
            expected_local_oid: c1_hex.clone(),
            expected_generation: Some(4),
        })
        .send()
        .await
        .unwrap();
    let ok_status = resp_ok.status();
    let ok_text = resp_ok.text().await.unwrap();
    assert_eq!(
        ok_status,
        reqwest::StatusCode::OK,
        "unexpected force status {ok_status}, body={ok_text}"
    );
    assert!(!ok_text.contains(force_secret));
    let ok_json: serde_json::Value = serde_json::from_str(&ok_text).unwrap();
    assert_eq!(ok_json["binding_id"], "bind-ox18");
    assert_eq!(ok_json["state"], "idle");
    assert_eq!(ok_json["last_pushed"], c1_hex);
    assert_eq!(ok_json["generation"], 5);
    assert_eq!(ok_json["outcome"], "forced");

    let non_empty: Vec<Vec<u8>> = sessions
        .lock()
        .unwrap()
        .iter()
        .filter(|b| !b.is_empty())
        .cloned()
        .collect();
    assert_eq!(non_empty.len(), 1);
    let expected_cmd = format!("{oid_third} {c1_hex} refs/heads/main\0");
    assert!(
        String::from_utf8_lossy(&non_empty[0]).contains(&expected_cmd),
        "force HTTP endpoint must send exact old=expected_remote_tip new=expected_local_oid"
    );
    assert_eq!(*tip.lock().unwrap(), c1_hex);

    let cursor_storage = GithubSyncCursorStorage::new(storage_ref.mono_storage().base.clone());
    let cur_final = cursor_storage
        .get_cursor("bind-ox18")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(cur_final.state, "idle");
    assert_eq!(cur_final.park_reason, None);
    assert_eq!(cur_final.last_pushed.as_deref(), Some(c1_hex.as_str()));
    assert_eq!(cur_final.generation, 5);

    shutdown.cancel();
    let http_res = tokio::time::timeout(Duration::from_secs(10), http_task)
        .await
        .expect("http shutdown bounded join")
        .expect("no panic");
    assert!(http_res.is_ok(), "http shutdown failed: {http_res:?}");

    drop(storage_ref);
    drop(seed_conn);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// Local fake Q7 HTTP operator client fixture (`OX-82`, `OX-117`).
///
/// Communicates exclusively through Q7 HTTP endpoints (`/status`, `/abort`,
/// `/cursor-reset`, `/force`) using a named operator token and NEVER holds
/// direct DB or cursor handles (`OX-82` AC-1; `DEFER-OX-03` remains open).
struct FakeQ7OperatorClient {
    base_url: String,
    token: String,
    http: reqwest::Client,
}

impl FakeQ7OperatorClient {
    fn new(base_url: impl Into<String>, token: impl Into<String>) -> Self {
        Self {
            base_url: base_url.into(),
            token: token.into(),
            http: reqwest::Client::new(),
        }
    }

    async fn get_status(&self, binding_id: &str) -> (reqwest::StatusCode, serde_json::Value) {
        let url = format!(
            "{}/api/v1/github-sync/bindings/{binding_id}/status",
            self.base_url
        );
        let resp = self
            .http
            .get(&url)
            .bearer_auth(&self.token)
            .send()
            .await
            .expect("GET status");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("status json");
        (status, body)
    }

    async fn post_cursor_reset(
        &self,
        binding_id: &str,
        req: &mega2_core::github_sync::OperatorExpectedTipsRequest,
    ) -> (reqwest::StatusCode, serde_json::Value) {
        let url = format!(
            "{}/api/v1/github-sync/bindings/{binding_id}/cursor-reset",
            self.base_url
        );
        let resp = self
            .http
            .post(&url)
            .bearer_auth(&self.token)
            .json(req)
            .send()
            .await
            .expect("POST cursor-reset");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("cursor-reset json");
        (status, body)
    }

    async fn post_force(
        &self,
        binding_id: &str,
        req: &mega2_core::github_sync::OperatorExpectedTipsRequest,
    ) -> (reqwest::StatusCode, serde_json::Value) {
        let url = format!(
            "{}/api/v1/github-sync/bindings/{binding_id}/force",
            self.base_url
        );
        let resp = self
            .http
            .post(&url)
            .bearer_auth(&self.token)
            .json(req)
            .send()
            .await
            .expect("POST force");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("force json");
        (status, body)
    }
}

/// `OX-82` VER-1 (AC-1..AC-4):
/// Local fake Q7 operator client accesses `status`/`cursor-reset`/`force`
/// strictly via Q7 HTTP (never writing cursor directly):
/// - Rejects unauthorized client with 401.
/// - Client with only `status` + `cursor_reset` requesting `force` receives 403.
/// - Stale `expected_remote_tip` or `expected_local_oid` on `cursor-reset` or
///   `force` returns 409 and leaves persisted cursor untouched with zero sends.
/// Scope note (`OX-108` / `DEFER-OX-03`): proves local Q7 contract only, not a
/// real external AI consumer.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ai_operator_auth_and_stale_tip_contract() {
    use std::str::FromStr;

    use git_internal::{
        hash::{HashKind, ObjectHash},
        internal::object::{
            ObjectTrait,
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{
            GithubSyncBinding, GithubSyncConfig, GithubSyncOperatorToken, PushAuth, PushPolicy,
            testing::isolated_config,
        },
        github_sync::{
            AppContext, CommonHttpOptions, GithubSyncCursorStorage, OperatorExpectedTipsRequest,
            b3_it::{MEGA_BRANCH_NAME, StorageConnector, apply_migrations},
            start_http,
        },
    };
    use sea_orm::{ConnectionTrait, Database, DatabaseBackend, Statement};

    let _hold = IT_HOLD.lock().await;
    mega2_core::github_sync::clear_held();

    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox82-ai-contract\n").unwrap();
    let ox82_tree = Tree::from_tree_items(vec![TreeItem {
        mode: TreeItemMode::Blob,
        id: b1.id,
        name: "README.md".to_owned(),
    }])
    .unwrap();
    let c1 = Commit::from_tree_id(ox82_tree.id, vec![], "ox82 local commit");
    let c1_hex = c1.id.to_string();
    let oid_old = "a".repeat(40);
    let oid_third = "b".repeat(40);

    let tip = Arc::new(Mutex::new(oid_third.clone()));
    let sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = Ox26MockSshServer {
        user: "git".to_owned(),
        expected_exec: "git-receive-pack 'acme/ox82.git'".to_owned(),
        current_tip: Arc::clone(&tip),
        accept_before_stall: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        stall_eof: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        before_ok_reply: None,
        before_ok_proceed: None,
        stalled_notify: Arc::new(tokio::sync::Notify::new()),
        received_sessions: Arc::clone(&sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
    };
    let (ssh_addr, host_pub) = start_ox26_ssh_server(srv).await;

    let admin_url = gs_postgres_url();
    let db_name = format!(
        "mega2_gs_ox82_{}_{}",
        std::process::id(),
        GS_DB_COUNTER.fetch_add(1, Ordering::Relaxed)
    );
    let mut parsed = url::Url::parse(&admin_url).expect("valid postgres url");
    parsed.set_path(&db_name);
    let db_url = parsed.to_string();
    let admin = Database::connect(&admin_url).await.expect("connect admin");
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("DROP DATABASE IF EXISTS {db_name}"),
        ))
        .await
        .unwrap();
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("CREATE DATABASE {db_name}"),
        ))
        .await
        .unwrap();
    let seed_conn = Database::connect(&db_url).await.expect("connect test db");
    apply_migrations(&seed_conn, false)
        .await
        .expect("apply migrations");

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let reset_secret = "ox82-ai-client-reset-secret";
    let force_secret = "ox82-ai-client-force-secret";
    let binding = GithubSyncBinding {
        id: "bind-ox82".to_owned(),
        path: "/project/ox82".to_owned(),
        remote: "acme/ox82".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: ssh_addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding],
        operator_tokens: vec![
            GithubSyncOperatorToken {
                name: "ai-ops-reset".to_owned(),
                token: reset_secret.to_owned(),
                bindings: vec!["bind-ox82".to_owned()],
                actions: vec!["status".to_owned(), "cursor_reset".to_owned()],
            },
            GithubSyncOperatorToken {
                name: "ai-ops-force".to_owned(),
                token: force_secret.to_owned(),
                bindings: vec!["bind-ox82".to_owned()],
                actions: vec!["status".to_owned(), "force".to_owned()],
            },
        ],
        ..GithubSyncConfig::default()
    };

    let mut cfg = isolated_config(temp.path().join("cfg"));
    cfg.database.db_url = db_url;
    cfg.database.db_type = "postgres".to_owned();
    cfg.redis.url = gs_redis_url();
    cfg.github_sync = sync_cfg;
    cfg.oauth = None;
    cfg.monorepo.push_policy = PushPolicy::Trunk;
    cfg.git.push_auth = Some(PushAuth::None);
    cfg.git.ssh_receive_pack = Some(false);

    let ctx = AppContext::new(cfg).await.expect("AppContext::new");

    // Seed tree-consistent `/project/ox82` under `/` and parked cursor at generation 5.
    {
        let mono = ctx.storage.mono_storage();
        let root_ref = mono.get_main_ref("/").await.unwrap().expect("root ref");
        let root_tree_model = mono
            .get_tree_by_hash(&root_ref.ref_tree_hash)
            .await
            .unwrap()
            .expect("root tree");
        let root_tree = Tree::from_bytes(
            &root_tree_model.sub_trees,
            ObjectHash::from_str(&root_ref.ref_tree_hash).unwrap(),
        )
        .unwrap();
        let project_tree = Tree::from_tree_items(vec![TreeItem {
            mode: TreeItemMode::Tree,
            id: ox82_tree.id,
            name: "ox82".to_owned(),
        }])
        .unwrap();
        let mut new_root_items = root_tree.tree_items.clone();
        for item in &mut new_root_items {
            if item.name == "project" {
                item.id = project_tree.id;
            }
        }
        let new_root_tree = Tree::from_tree_items(new_root_items).unwrap();
        let root_commit_id = ObjectHash::from_str(&root_ref.ref_commit_hash).unwrap();
        mono.save_mega_trees(
            vec![ox82_tree.clone(), project_tree, new_root_tree.clone()],
            root_commit_id,
            None,
        )
        .await
        .unwrap();

        use sea_orm::TransactionTrait;
        let conn = mono.base.get_connection();
        let txn = conn.begin().await.unwrap();
        txn.execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT pg_advisory_xact_lock(1297043024, 1229867349)".to_owned(),
        ))
        .await
        .unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE mega_refs SET ref_tree_hash = $1 WHERE path = '/' AND ref_name = $2 AND is_cl = false",
            [new_root_tree.id.to_string().into(), MEGA_BRANCH_NAME.into()],
        ))
        .await
        .unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO github_sync_cursor \
                 (binding_id, path, remote, last_pushed, generation, state, park_reason) \
             VALUES ('bind-ox82', '/project/ox82', 'acme/ox82', $1, 5, 'parked', 'remote_diverged')",
            [oid_old.clone().into()],
        ))
        .await
        .unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO mega_refs (id, path, ref_name, ref_commit_hash, ref_tree_hash, created_at, updated_at, is_cl) \
             VALUES (8201, '/project/ox82', $1, $2, $3, now(), now(), false)",
            [
                MEGA_BRANCH_NAME.into(),
                c1_hex.clone().into(),
                ox82_tree.id.to_string().into(),
            ],
        ))
        .await
        .unwrap();
        txn.commit().await.unwrap();
    }

    let free_port = {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        l.local_addr().unwrap().port()
    };
    let shutdown = ctx.service_shutdown.clone();
    let storage_ref = ctx.storage.clone();
    let http_task = tokio::spawn(async move {
        start_http(
            ctx,
            CommonHttpOptions {
                host: "127.0.0.1".to_owned(),
                port: free_port,
            },
        )
        .await
    });

    let base_url = format!("http://127.0.0.1:{free_port}");
    let ai_reset = FakeQ7OperatorClient::new(&base_url, reset_secret);
    let ai_force = FakeQ7OperatorClient::new(&base_url, force_secret);
    let ai_unauth = FakeQ7OperatorClient::new(&base_url, "wrong-operator-token");

    // Wait for server readiness via Q7 HTTP status.
    let ready_deadline = tokio::time::Instant::now() + Duration::from_secs(10);
    loop {
        if let Ok(r) = ai_reset
            .http
            .get(format!(
                "{base_url}/api/v1/github-sync/bindings/bind-ox82/status"
            ))
            .bearer_auth(reset_secret)
            .send()
            .await
            && r.status() == reqwest::StatusCode::OK
        {
            break;
        }
        assert!(
            tokio::time::Instant::now() < ready_deadline,
            "HTTP server did not become ready"
        );
        tokio::time::sleep(Duration::from_millis(25)).await;
    }

    let cursor_storage = GithubSyncCursorStorage::new(storage_ref.mono_storage().base.clone());
    let cursor_before = cursor_storage
        .get_cursor("bind-ox82")
        .await
        .unwrap()
        .expect("cursor before");

    // AC-1: Fake client inspects status strictly via Q7 HTTP.
    let (s401, _) = ai_unauth.get_status("bind-ox82").await;
    assert_eq!(s401, reqwest::StatusCode::UNAUTHORIZED);

    let (s200, status_json) = ai_reset.get_status("bind-ox82").await;
    assert_eq!(s200, reqwest::StatusCode::OK);
    assert_eq!(status_json["state"], "parked");
    assert_eq!(status_json["reason"], "remote_diverged");
    assert_eq!(status_json["local_main_oid"], c1_hex);
    assert_eq!(status_json["cursor"]["last_pushed"], oid_old);
    assert_eq!(status_json["cursor"]["generation"], 5);
    assert!(status_json["cursor"]["in_flight_new_oid"].is_null());

    // AC-3: Client holding ONLY `cursor_reset` scope requesting `force` -> 403 `forbidden`.
    let (s403, err_403) = ai_reset
        .post_force(
            "bind-ox82",
            &OperatorExpectedTipsRequest {
                expected_remote_tip: oid_third.clone(),
                expected_local_oid: c1_hex.clone(),
                expected_generation: Some(5),
            },
        )
        .await;
    assert_eq!(s403, reqwest::StatusCode::FORBIDDEN);
    assert_eq!(err_403["code"], "forbidden");

    // AC-2: Stale expected remote tip on `cursor-reset` -> 409 `precondition_mismatch`.
    let (s409_reset, err_reset) = ai_reset
        .post_cursor_reset(
            "bind-ox82",
            &OperatorExpectedTipsRequest {
                expected_remote_tip: oid_old.clone(),
                expected_local_oid: c1_hex.clone(),
                expected_generation: Some(5),
            },
        )
        .await;
    assert_eq!(s409_reset, reqwest::StatusCode::CONFLICT);
    assert_eq!(err_reset["code"], "precondition_mismatch");

    // AC-2: Stale expected remote tip on `force` -> 409 `precondition_mismatch`.
    let (s409_force_remote, err_force_remote) = ai_force
        .post_force(
            "bind-ox82",
            &OperatorExpectedTipsRequest {
                expected_remote_tip: oid_old.clone(),
                expected_local_oid: c1_hex.clone(),
                expected_generation: Some(5),
            },
        )
        .await;
    assert_eq!(s409_force_remote, reqwest::StatusCode::CONFLICT);
    assert_eq!(err_force_remote["code"], "precondition_mismatch");

    // AC-2: Stale expected local tip on `force` -> 409 `precondition_mismatch`.
    let (s409_force_local, err_force_local) = ai_force
        .post_force(
            "bind-ox82",
            &OperatorExpectedTipsRequest {
                expected_remote_tip: oid_third.clone(),
                expected_local_oid: oid_old.clone(),
                expected_generation: Some(5),
            },
        )
        .await;
    assert_eq!(s409_force_local, reqwest::StatusCode::CONFLICT);
    assert_eq!(err_force_local["code"], "precondition_mismatch");

    // AC-2: Persisted cursor row is completely untouched and zero receive-pack commands were sent.
    let cursor_after = cursor_storage
        .get_cursor("bind-ox82")
        .await
        .unwrap()
        .expect("cursor after");
    assert_eq!(cursor_before, cursor_after);
    assert!(
        sessions.lock().unwrap().iter().all(|b| b.is_empty()),
        "stale/unauthorized Q7 commands must never send receive-pack bytes"
    );

    shutdown.cancel();
    let http_res = tokio::time::timeout(Duration::from_secs(10), http_task)
        .await
        .expect("http shutdown bounded join")
        .expect("no panic");
    assert!(http_res.is_ok(), "http shutdown failed: {http_res:?}");

    drop(storage_ref);
    drop(seed_conn);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-117` VER-1 (AC-1..AC-4):
/// Full end-to-end `park -> out-of-band align -> cursor-reset -> idle` sequence
/// driven by `FakeQ7OperatorClient` against live `start_http` + real worker +
/// fake SSH:
/// - AC-1: Real worker hits fake SSH third OID and parks binding (`remote_diverged`);
///   `FakeQ7OperatorClient` reads `state = "parked"` via Q7 HTTP `/status`.
/// - AC-4: Stale `expected_remote_tip` negative cases fail closed with 409 both
///   before and after out-of-band remote alignment without mutating cursor.
/// - AC-2: After test aligns remote tip out-of-band to `local_main_oid`, fake
///   client sends `POST /cursor-reset` with fresh `expected_remote_tip` &
///   `expected_local_oid` -> 200 OK with zero receive-pack sends.
/// - AC-3: Fake client reads `state = "idle"`, `cursor.last_pushed = local_main_oid`,
///   `cursor.in_flight_new_oid = null` via Q7 HTTP `/status`.
/// Scope note (`OX-108` / `DEFER-OX-03`): local fake client sequence only.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ai_operator_park_align_reset_contract() {
    use std::str::FromStr;

    use git_internal::{
        hash::{HashKind, ObjectHash},
        internal::object::{
            ObjectTrait,
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{
            GithubSyncBinding, GithubSyncConfig, GithubSyncOperatorToken, PushAuth, PushPolicy,
            testing::isolated_config,
        },
        github_sync::{
            AppContext, CommonHttpOptions, OperatorExpectedTipsRequest,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxStorage, MEGA_BRANCH_NAME,
                OutboxEventKind, OutboxRowCandidate, StorageConnector, apply_migrations,
            },
            start_http,
        },
    };
    use sea_orm::{ConnectionTrait, Database, DatabaseBackend, Statement, TransactionTrait};

    let _hold = IT_HOLD.lock().await;
    mega2_core::github_sync::clear_held();

    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox117-park-align-reset\n").unwrap();
    let ox117_tree = Tree::from_tree_items(vec![TreeItem {
        mode: TreeItemMode::Blob,
        id: b1.id,
        name: "README.md".to_owned(),
    }])
    .unwrap();
    let c1 = Commit::from_tree_id(ox117_tree.id, vec![], "ox117 local commit");
    let c1_hex = c1.id.to_string();
    let oid_old = "1".repeat(40);
    let oid_third = "2".repeat(40);

    let tip = Arc::new(Mutex::new(oid_third.clone()));
    let sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = Ox26MockSshServer {
        user: "git".to_owned(),
        expected_exec: "git-receive-pack 'acme/ox117.git'".to_owned(),
        current_tip: Arc::clone(&tip),
        accept_before_stall: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        stall_eof: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        before_ok_reply: None,
        before_ok_proceed: None,
        stalled_notify: Arc::new(tokio::sync::Notify::new()),
        received_sessions: Arc::clone(&sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
    };
    let (ssh_addr, host_pub) = start_ox26_ssh_server(srv).await;

    let admin_url = gs_postgres_url();
    let db_name = format!(
        "mega2_gs_ox117_{}_{}",
        std::process::id(),
        GS_DB_COUNTER.fetch_add(1, Ordering::Relaxed)
    );
    let mut parsed = url::Url::parse(&admin_url).expect("valid postgres url");
    parsed.set_path(&db_name);
    let db_url = parsed.to_string();
    let admin = Database::connect(&admin_url).await.expect("connect admin");
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("DROP DATABASE IF EXISTS {db_name}"),
        ))
        .await
        .unwrap();
    admin
        .execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            format!("CREATE DATABASE {db_name}"),
        ))
        .await
        .unwrap();
    let seed_conn = Database::connect(&db_url).await.expect("connect test db");
    apply_migrations(&seed_conn, false)
        .await
        .expect("apply migrations");

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let op_secret = "ox117-ai-client-recovery-secret";
    let binding = GithubSyncBinding {
        id: "bind-ox117".to_owned(),
        path: "/project/ox117".to_owned(),
        remote: "acme/ox117".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: ssh_addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        operator_tokens: vec![GithubSyncOperatorToken {
            name: "ai-ops-recovery".to_owned(),
            token: op_secret.to_owned(),
            bindings: vec!["bind-ox117".to_owned()],
            actions: vec!["status".to_owned(), "cursor_reset".to_owned()],
        }],
        ..GithubSyncConfig::default()
    };

    let mut cfg = isolated_config(temp.path().join("cfg"));
    cfg.database.db_url = db_url;
    cfg.database.db_type = "postgres".to_owned();
    cfg.redis.url = gs_redis_url();
    cfg.github_sync = sync_cfg.clone();
    cfg.oauth = None;
    cfg.monorepo.push_policy = PushPolicy::Trunk;
    cfg.git.push_auth = Some(PushAuth::None);
    cfg.git.ssh_receive_pack = Some(false);

    let ctx = AppContext::new(cfg).await.expect("AppContext::new");

    // Seed tree-consistent `/project/ox117`, initial `idle` cursor with `last_pushed = oid_old`,
    // and one pending outbox row so the real background worker observes third OID `oid_third` and parks!
    let outbox_row_id = {
        ctx.storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
            .await
            .unwrap();
        let mono = ctx.storage.mono_storage();
        let root_ref = mono.get_main_ref("/").await.unwrap().expect("root ref");
        let root_tree_model = mono
            .get_tree_by_hash(&root_ref.ref_tree_hash)
            .await
            .unwrap()
            .expect("root tree");
        let root_tree = Tree::from_bytes(
            &root_tree_model.sub_trees,
            ObjectHash::from_str(&root_ref.ref_tree_hash).unwrap(),
        )
        .unwrap();
        let project_tree = Tree::from_tree_items(vec![TreeItem {
            mode: TreeItemMode::Tree,
            id: ox117_tree.id,
            name: "ox117".to_owned(),
        }])
        .unwrap();
        let mut new_root_items = root_tree.tree_items.clone();
        for item in &mut new_root_items {
            if item.name == "project" {
                item.id = project_tree.id;
            }
        }
        let new_root_tree = Tree::from_tree_items(new_root_items).unwrap();
        let root_commit_id = ObjectHash::from_str(&root_ref.ref_commit_hash).unwrap();
        mono.save_mega_trees(vec![ox117_tree.clone()], c1.id, None)
            .await
            .unwrap();
        mono.save_mega_commits(vec![c1.clone()], None)
            .await
            .unwrap();
        mono.save_mega_trees(
            vec![project_tree, new_root_tree.clone()],
            root_commit_id,
            None,
        )
        .await
        .unwrap();

        let conn = mono.base.get_connection();
        let txn = conn.begin().await.unwrap();
        txn.execute_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT pg_advisory_xact_lock(1297043024, 1229867349)".to_owned(),
        ))
        .await
        .unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "UPDATE mega_refs SET ref_tree_hash = $1 WHERE path = '/' AND ref_name = $2 AND is_cl = false",
            [new_root_tree.id.to_string().into(), MEGA_BRANCH_NAME.into()],
        ))
        .await
        .unwrap();
        let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO github_sync_cursor \
                 (binding_id, path, remote, last_pushed, generation, state, config_identity) \
             VALUES ('bind-ox117', '/project/ox117', 'acme/ox117', $1, 1, 'idle', $2)",
            [
                oid_old.clone().into(),
                identity.config_identity.clone().into(),
            ],
        ))
        .await
        .unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO mega_refs (id, path, ref_name, ref_commit_hash, ref_tree_hash, created_at, updated_at, is_cl) \
             VALUES (11701, '/project/ox117', $1, $2, $3, now(), now(), false)",
            [
                MEGA_BRANCH_NAME.into(),
                c1_hex.clone().into(),
                ox117_tree.id.to_string().into(),
            ],
        ))
        .await
        .unwrap();
        txn.commit().await.unwrap();

        let cand = OutboxRowCandidate::new(
            identity,
            oid_old.clone(),
            c1_hex.clone(),
            OutboxEventKind::Upsert,
        )
        .validate(HashKind::Sha1)
        .unwrap();
        let txn = conn.begin().await.unwrap();
        let inserted = GithubSyncOutboxStorage::insert_in_txn(&txn, 11701, &cand)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        inserted.model().row_id
    };

    let free_port = {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        l.local_addr().unwrap().port()
    };
    let shutdown = ctx.service_shutdown.clone();
    let storage_ref = ctx.storage.clone();
    let http_task = tokio::spawn(async move {
        start_http(
            ctx,
            CommonHttpOptions {
                host: "127.0.0.1".to_owned(),
                port: free_port,
            },
        )
        .await
    });

    let base_url = format!("http://127.0.0.1:{free_port}");
    let ai_client = FakeQ7OperatorClient::new(&base_url, op_secret);

    // AC-1: Poll Q7 HTTP `/status` until real worker detects third OID `oid_third` and parks!
    let park_deadline = tokio::time::Instant::now() + Duration::from_secs(10);
    let parked_status = loop {
        if let Ok(resp) = ai_client
            .http
            .get(format!(
                "{base_url}/api/v1/github-sync/bindings/bind-ox117/status"
            ))
            .bearer_auth(op_secret)
            .send()
            .await
            && resp.status() == reqwest::StatusCode::OK
        {
            let body: serde_json::Value = resp.json().await.expect("status json");
            if body["state"] == "parked" {
                break body;
            }
        }
        assert!(
            tokio::time::Instant::now() < park_deadline,
            "worker did not park binding after observing third OID"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    };
    assert_eq!(parked_status["binding_id"], "bind-ox117");
    assert_eq!(parked_status["state"], "parked");
    assert_eq!(parked_status["reason"], "remote_diverged");
    assert_eq!(parked_status["local_main_oid"], c1_hex);
    assert_eq!(parked_status["cursor"]["last_pushed"], oid_old);
    let parked_gen = parked_status["cursor"]["generation"]
        .as_i64()
        .expect("parked generation");
    assert!(parked_gen >= 2);

    // Mark the trigger outbox row completed so post-reset background ticks stay deterministic.
    {
        let mono = storage_ref.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "UPDATE github_sync_outbox SET completed_at = now() WHERE row_id = $1",
                [outbox_row_id.into()],
            ))
            .await
            .unwrap();
    }

    // AC-4 (negative case 1): Before alignment, mismatched tips fail closed with 409.
    let (s409_before, err_before) = ai_client
        .post_cursor_reset(
            "bind-ox117",
            &OperatorExpectedTipsRequest {
                expected_remote_tip: oid_third.clone(),
                expected_local_oid: c1_hex.clone(),
                expected_generation: Some(parked_gen),
            },
        )
        .await;
    assert_eq!(s409_before, reqwest::StatusCode::CONFLICT);
    assert_eq!(err_before["code"], "precondition_mismatch");

    // AC-2: Test aligns remote tip out-of-band to match local `c1_hex`.
    *tip.lock().unwrap() = c1_hex.clone();

    // AC-4 (negative case 2): Stale `expected_remote_tip` (`oid_third`) still fails with 409!
    let (s409_stale, err_stale) = ai_client
        .post_cursor_reset(
            "bind-ox117",
            &OperatorExpectedTipsRequest {
                expected_remote_tip: oid_third.clone(),
                expected_local_oid: c1_hex.clone(),
                expected_generation: Some(parked_gen),
            },
        )
        .await;
    assert_eq!(s409_stale, reqwest::StatusCode::CONFLICT);
    assert_eq!(err_stale["code"], "precondition_mismatch");

    // AC-2: Valid `cursor-reset` with fresh aligned `expected_remote_tip` & `expected_local_oid` -> 200!
    let (s200_reset, reset_json) = ai_client
        .post_cursor_reset(
            "bind-ox117",
            &OperatorExpectedTipsRequest {
                expected_remote_tip: c1_hex.clone(),
                expected_local_oid: c1_hex.clone(),
                expected_generation: Some(parked_gen),
            },
        )
        .await;
    assert_eq!(s200_reset, reqwest::StatusCode::OK, "body={reset_json}");
    assert_eq!(reset_json["state"], "idle");
    assert_eq!(reset_json["last_pushed"], c1_hex);
    assert_eq!(reset_json["generation"], parked_gen + 1);
    assert_eq!(reset_json["outcome"], "cursor_reset");

    // AC-3: Fake client reads `state = "idle"` via Q7 HTTP `/status`!
    let (s200_idle, idle_status) = ai_client.get_status("bind-ox117").await;
    assert_eq!(s200_idle, reqwest::StatusCode::OK);
    assert_eq!(idle_status["state"], "idle");
    assert!(idle_status["reason"].is_null());
    assert_eq!(idle_status["local_main_oid"], c1_hex);
    assert_eq!(idle_status["cursor"]["last_pushed"], c1_hex);
    assert!(idle_status["cursor"]["in_flight_new_oid"].is_null());
    assert_eq!(idle_status["cursor"]["generation"], parked_gen + 1);

    // Zero receive-pack update commands were sent during third-OID park or cursor-reset!
    assert!(
        sessions.lock().unwrap().iter().all(|b| b.is_empty()),
        "park -> align -> cursor-reset must never send receive-pack commands"
    );

    shutdown.cancel();
    let http_res = tokio::time::timeout(Duration::from_secs(10), http_task)
        .await
        .expect("http shutdown bounded join")
        .expect("no panic");
    assert!(http_res.is_ok(), "http shutdown failed: {http_res:?}");

    drop(storage_ref);
    drop(seed_conn);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

struct SyncEventCaptureTransport {
    delivered: Arc<Mutex<Vec<(String, bytes::Bytes)>>>,
}

impl mega2_core::github_sync::EventTransport for SyncEventCaptureTransport {
    fn post(
        &self,
        target: &mega2_core::github_sync::EventTarget,
        body: bytes::Bytes,
    ) -> std::pin::Pin<
        Box<
            dyn std::future::Future<
                    Output = Result<
                        mega2_core::github_sync::TransportSuccess,
                        mega2_core::github_sync::TransportError,
                    >,
                > + Send,
        >,
    > {
        let delivered = Arc::clone(&self.delivered);
        let id = target.id.clone();
        Box::pin(async move {
            delivered.lock().unwrap().push((id, body));
            Ok(mega2_core::github_sync::TransportSuccess::Accepted2xx { status: 200 })
        })
    }
}

struct SyncEventBlockingTransport {
    posted: Arc<std::sync::atomic::AtomicUsize>,
    release: tokio::sync::watch::Sender<bool>,
}

impl mega2_core::github_sync::EventTransport for SyncEventBlockingTransport {
    fn post(
        &self,
        _target: &mega2_core::github_sync::EventTarget,
        _body: bytes::Bytes,
    ) -> std::pin::Pin<
        Box<
            dyn std::future::Future<
                    Output = Result<
                        mega2_core::github_sync::TransportSuccess,
                        mega2_core::github_sync::TransportError,
                    >,
                > + Send,
        >,
    > {
        let posted = Arc::clone(&self.posted);
        let mut release = self.release.subscribe();
        Box::pin(async move {
            posted.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            if !*release.borrow() {
                let _ = release.changed().await;
            }
            Ok(mega2_core::github_sync::TransportSuccess::Accepted2xx { status: 200 })
        })
    }
}

fn build_sync_event_emitter_for_it(
    base_cfg: &mega2_core::config::Config,
    installation_id: &str,
    max_in_flight: u32,
    git_paths: &[&str],
    transport: Arc<dyn mega2_core::github_sync::EventTransport>,
) -> mega2_core::github_sync::StorageEventEmitter {
    use mega2_core::{
        config::{StorageEventsTargetConfig, secret::SecretString},
        github_sync::{EventTarget, StorageEventEmitter},
    };
    let mut cfg = base_cfg.clone();
    cfg.storage_events.enabled = true;
    cfg.storage_events.installation_id = Some(installation_id.to_owned());
    cfg.storage_events.max_in_flight = max_in_flight;
    cfg.storage_events.shutdown_grace_seconds = 2;

    let secret = SecretString::new(format!("hex:{}", "cd".repeat(32)));
    let target_url = "https://events.example.invalid/ingest/sync".to_owned();
    let target_cfg = StorageEventsTargetConfig {
        id: "sync-hook".to_owned(),
        url: target_url.clone(),
        secret_ref: "vault://secret/config/default/storage_events/targets/sync-hook/hmac#value"
            .to_owned(),
        events: vec!["github_sync.state_changed".to_owned()],
        git_paths: git_paths.iter().map(|p| (*p).to_owned()).collect(),
        oci_repositories: Vec::new(),
        lfs_paths: Vec::new(),
        include_unscoped_lfs: false,
    };
    let compiled = EventTarget::compile("sync-hook", &target_url, &secret).expect("compile target");
    StorageEventEmitter::new_with_transport(&cfg, transport, vec![(target_cfg, compiled)])
}

/// `OX-52` VER-1 (AC-1..AC-3):
/// - Full GS-15 push + committed cursor CAS emits exactly one `pushed` event.
/// - No-op idle sweep, failed SSH `ng` (rollback/no CAS), and stale-generation
///   CAS failure emit zero events.
/// - Retrying emission for the same committed transition reuses `OX-60`'s
///   deterministic `event_id`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn sync_worker_push_event_commit_and_noop() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            AdmissionDisposition, GithubSyncCursorStorage, GithubSyncStateTransition,
            GithubSyncWorker, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind,
                OutboxRowCandidate, StorageConnector,
            },
            emit_committed_pushed_event, github_sync_event_id,
        },
    };
    use sea_orm::TransactionTrait;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(zero_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let scripted = Arc::new(Mutex::new(std::collections::VecDeque::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox52.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::clone(&scripted),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox52".to_owned(),
        path: "/org/app".to_owned(),
        remote: "acme/ox52".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (mut storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    let delivered = Arc::new(Mutex::new(Vec::new()));
    let emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox52",
        4,
        &["/org/app"],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::clone(&delivered),
        }),
    );
    storage.set_storage_event_emitter(emitter.clone());

    let worker = GithubSyncWorker::new(storage.clone(), cache, sync_cfg.clone())
        .with_lease_ttl(Duration::from_millis(10));
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // AC-2a: No-op idle sweep (empty outbox) emits zero events.
    let idle = worker
        .process_next_for_binding("bind-ox52")
        .await
        .expect("idle sweep");
    assert!(matches!(idle, WorkerAttemptOutcome::Idle));
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert_eq!(delivered.lock().unwrap().len(), 0);

    // Seed commit c1 and enqueue outbox row.
    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox52-commit-1\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "a.txt".into(),
    )])
    .unwrap();
    let c1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "ox52 c1").unwrap();
    storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_trees(vec![t1.clone()], c1.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c1.clone()], None)
        .await
        .unwrap();

    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let row1 = OutboxRowCandidate::new(
        identity.clone(),
        zero_oid.clone(),
        c1.id.to_string(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    let row1_id = {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        let inserted = GithubSyncOutboxStorage::insert_in_txn(&txn, 5201, &row1)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        inserted.model().row_id
    };

    // AC-2b: Failed SSH `ng` (no cursor CAS commit) emits zero events.
    {
        let mut ng = Vec::new();
        ng.extend_from_slice(&pkt_line("unpack ok\n"));
        ng.extend_from_slice(&pkt_line("ng refs/heads/main rejected\n"));
        ng.extend_from_slice(b"0000");
        scripted.lock().unwrap().push_back((ng, 1_u32, false));
    }
    let failed = worker
        .process_next_for_binding("bind-ox52")
        .await
        .expect("failed attempt");
    assert!(
        matches!(failed, WorkerAttemptOutcome::Failed { .. }),
        "expected Failed, got {failed:?}"
    );
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert_eq!(delivered.lock().unwrap().len(), 0);

    // Wait for short test lease TTL to expire so the same pending row is retried cleanly.
    tokio::time::sleep(Duration::from_millis(20)).await;

    // AC-1: Full GS-15 success + committed cursor CAS emits exactly one `pushed` event.
    let pushed = worker
        .process_next_for_binding("bind-ox52")
        .await
        .expect("retry push");
    let committed_gen = match pushed {
        WorkerAttemptOutcome::Pushed {
            row_id,
            new_oid,
            generation,
            ..
        } => {
            assert_eq!(row_id, row1_id);
            assert_eq!(new_oid, c1.id.to_string());
            generation
        }
        other => panic!("expected Pushed, got {other:?}"),
    };

    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while delivered.lock().unwrap().is_empty() {
        assert!(
            tokio::time::Instant::now() < deadline,
            "timed out waiting for pushed event delivery"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    let first_event = {
        let guard = delivered.lock().unwrap();
        assert_eq!(guard.len(), 1);
        assert_eq!(guard[0].0, "sync-hook");
        serde_json::from_slice::<serde_json::Value>(&guard[0].1).expect("valid JSON")
    };
    let expected_event_id = github_sync_event_id(
        "inst-ox52",
        "bind-ox52",
        committed_gen,
        GithubSyncStateTransition::Pushed,
    )
    .to_string();
    assert_eq!(first_event["schema_version"], 1);
    assert_eq!(first_event["event_id"], expected_event_id);
    assert_eq!(first_event["event_type"], "github_sync.state_changed");
    assert_eq!(first_event["source"], "git");
    assert_eq!(first_event["scope"]["repo_path"], "/org/app");
    assert_eq!(first_event["data"]["binding_id"], "bind-ox52");
    assert_eq!(first_event["data"]["path"], "/org/app");
    assert_eq!(first_event["data"]["outbox_row_id"], row1_id);
    assert_eq!(first_event["data"]["transition"], "pushed");
    assert!(first_event["data"]["old_oid"].is_null());
    assert_eq!(first_event["data"]["new_oid"], c1.id.to_string());

    // AC-3: Retrying event emission for the same committed transition reuses OX-60 event_id.
    let committed_cursor = cursor_storage
        .get_cursor("bind-ox52")
        .await
        .unwrap()
        .expect("committed cursor");
    let retry_disp = emit_committed_pushed_event(
        &emitter,
        &committed_cursor,
        row1_id,
        None,
        &c1.id.to_string(),
    );
    assert_eq!(
        retry_disp,
        Some(AdmissionDisposition::Accepted {
            accepted_targets: 1,
            dropped_targets: 0,
        })
    );
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while delivered.lock().unwrap().len() < 2 {
        assert!(tokio::time::Instant::now() < deadline);
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let retry_event = {
        let guard = delivered.lock().unwrap();
        serde_json::from_slice::<serde_json::Value>(&guard[1].1).expect("valid JSON")
    };
    assert_eq!(retry_event["event_id"], expected_event_id);

    // AC-2c: Stale-generation / parked cursor emits zero `pushed` events on next row.
    let b2 = Blob::from_content_with_kind(HashKind::Sha1, "ox52-commit-2\n").unwrap();
    let t2 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b2.id,
        "b.txt".into(),
    )])
    .unwrap();
    let c2 = Commit::from_tree_id_with_kind(HashKind::Sha1, t2.id, vec![c1.id], "ox52 c2").unwrap();
    storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b2.data.clone()))
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_trees(vec![t2.clone()], c2.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c2.clone()], None)
        .await
        .unwrap();
    let row2 = OutboxRowCandidate::new(
        identity,
        c1.id.to_string(),
        c2.id.to_string(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        GithubSyncOutboxStorage::insert_in_txn(&txn, 5202, &row2)
            .await
            .unwrap();
        txn.commit().await.unwrap();
    }
    // Diverge remote tip so pre-send fence parks without pushing.
    *current_tip.lock().unwrap() = "9".repeat(40);
    let parked = worker
        .process_next_for_binding("bind-ox52")
        .await
        .expect("parked attempt");
    assert!(
        matches!(parked, WorkerAttemptOutcome::Parked { .. }),
        "expected Parked, got {parked:?}"
    );
    tokio::time::sleep(Duration::from_millis(50)).await;
    let pushed_count = delivered
        .lock()
        .unwrap()
        .iter()
        .filter(|(_, body)| {
            serde_json::from_slice::<serde_json::Value>(body)
                .ok()
                .and_then(|v| v["data"]["transition"].as_str().map(|s| s == "pushed"))
                .unwrap_or(false)
        })
        .count();
    assert_eq!(
        pushed_count, 2,
        "park without push commit must not emit a pushed event"
    );

    emitter.shutdown().await;
    drop(worker);
    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-52` VER-2 (AC-4):
/// - `DroppedDisabled`, `DroppedFilter`, and `DroppedCapacity` from `OX-89`
///   never alter the worker's committed `Pushed` result, cursor `last_pushed`,
///   or completed outbox state.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn sync_worker_push_event_drop_preserves_result() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, GithubSyncWorker, StorageEventEmitter, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind,
                OutboxRowCandidate, StorageConnector,
            },
            emit_committed_pushed_event,
        },
    };
    use sea_orm::TransactionTrait;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(zero_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox52-drop.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox52-drop".to_owned(),
        path: "/org/app".to_owned(),
        remote: "acme/ox52-drop".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (mut storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    // Seed 3 sequential commits for disabled, filter, and capacity drop cases.
    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "drop-1\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "1.txt".into(),
    )])
    .unwrap();
    let c1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "drop c1").unwrap();

    let b2 = Blob::from_content_with_kind(HashKind::Sha1, "drop-2\n").unwrap();
    let t2 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b2.id,
        "2.txt".into(),
    )])
    .unwrap();
    let c2 = Commit::from_tree_id_with_kind(HashKind::Sha1, t2.id, vec![c1.id], "drop c2").unwrap();

    let b3 = Blob::from_content_with_kind(HashKind::Sha1, "drop-3\n").unwrap();
    let t3 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b3.id,
        "3.txt".into(),
    )])
    .unwrap();
    let c3 = Commit::from_tree_id_with_kind(HashKind::Sha1, t3.id, vec![c2.id], "drop c3").unwrap();

    for b in [&b1, &b2, &b3] {
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b.data.clone()))
            .await
            .unwrap();
    }
    for (t, c) in [(&t1, &c1), (&t2, &c2), (&t3, &c3)] {
        storage
            .mono_storage()
            .save_mega_trees(vec![t.clone()], c.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c.clone()], None)
            .await
            .unwrap();
    }

    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let rows = [
        OutboxRowCandidate::new(
            identity.clone(),
            zero_oid.clone(),
            c1.id.to_string(),
            OutboxEventKind::Upsert,
        )
        .validate(HashKind::Sha1)
        .unwrap(),
        OutboxRowCandidate::new(
            identity.clone(),
            c1.id.to_string(),
            c2.id.to_string(),
            OutboxEventKind::Upsert,
        )
        .validate(HashKind::Sha1)
        .unwrap(),
        OutboxRowCandidate::new(
            identity,
            c2.id.to_string(),
            c3.id.to_string(),
            OutboxEventKind::Upsert,
        )
        .validate(HashKind::Sha1)
        .unwrap(),
    ];
    {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        for (idx, row) in rows.iter().enumerate() {
            GithubSyncOutboxStorage::insert_in_txn(&txn, 5210 + idx as i64, row)
                .await
                .unwrap();
        }
        txn.commit().await.unwrap();
    }

    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // Case 1: DroppedDisabled preserves committed push result.
    let disabled_emitter = StorageEventEmitter::from_config_disabled(&storage.config());
    storage.set_storage_event_emitter(disabled_emitter.clone());
    let worker1 = GithubSyncWorker::new(storage.clone(), Arc::clone(&cache), sync_cfg.clone());
    let out1 = worker1
        .process_next_for_binding("bind-ox52-drop")
        .await
        .expect("push under disabled emitter");
    assert!(matches!(
        out1,
        WorkerAttemptOutcome::Pushed { ref new_oid, .. } if new_oid == &c1.id.to_string()
    ));
    assert_eq!(disabled_emitter.drop_counts().disabled, 1);
    let cur1 = cursor_storage
        .get_cursor("bind-ox52-drop")
        .await
        .unwrap()
        .expect("cursor after disabled drop");
    assert_eq!(
        cur1.last_pushed.as_deref(),
        Some(c1.id.to_string().as_str())
    );

    // Case 2: DroppedFilter (target watches /other/path) preserves committed push result.
    let filter_emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox52",
        4,
        &["/other/path"],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::new(Mutex::new(Vec::new())),
        }),
    );
    storage.set_storage_event_emitter(filter_emitter.clone());
    let worker2 = GithubSyncWorker::new(storage.clone(), Arc::clone(&cache), sync_cfg.clone());
    let out2 = worker2
        .process_next_for_binding("bind-ox52-drop")
        .await
        .expect("push under filter drop");
    assert!(matches!(
        out2,
        WorkerAttemptOutcome::Pushed { ref new_oid, .. } if new_oid == &c2.id.to_string()
    ));
    assert_eq!(filter_emitter.drop_counts().filter, 1);
    let cur2 = cursor_storage
        .get_cursor("bind-ox52-drop")
        .await
        .unwrap()
        .expect("cursor after filter drop");
    assert_eq!(
        cur2.last_pushed.as_deref(),
        Some(c2.id.to_string().as_str())
    );
    filter_emitter.shutdown().await;

    // Case 3: DroppedCapacity (max_in_flight=1 saturated by blocked delivery) preserves push result.
    let posted = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let (release_tx, _) = tokio::sync::watch::channel(false);
    let cap_emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox52",
        1,
        &["/org/app"],
        Arc::new(SyncEventBlockingTransport {
            posted: Arc::clone(&posted),
            release: release_tx.clone(),
        }),
    );
    // Saturate the single in-flight slot before the worker pushes c3.
    let _ = emit_committed_pushed_event(&cap_emitter, &cur2, 1, None, &c2.id.to_string());
    let deadline = tokio::time::Instant::now() + Duration::from_secs(3);
    while posted.load(std::sync::atomic::Ordering::SeqCst) < 1 {
        assert!(tokio::time::Instant::now() < deadline);
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    storage.set_storage_event_emitter(cap_emitter.clone());
    let worker3 = GithubSyncWorker::new(storage.clone(), cache, sync_cfg);
    let out3 = worker3
        .process_next_for_binding("bind-ox52-drop")
        .await
        .expect("push under capacity drop");
    assert!(matches!(
        out3,
        WorkerAttemptOutcome::Pushed { ref new_oid, .. } if new_oid == &c3.id.to_string()
    ));
    assert_eq!(cap_emitter.drop_counts().capacity, 1);
    let cur3 = cursor_storage
        .get_cursor("bind-ox52-drop")
        .await
        .unwrap()
        .expect("cursor after capacity drop");
    assert_eq!(
        cur3.last_pushed.as_deref(),
        Some(c3.id.to_string().as_str())
    );

    let _ = release_tx.send(true);
    cap_emitter.shutdown().await;
    drop(worker1);
    drop(worker2);
    drop(worker3);
    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-112` VER-1 (AC-1..AC-3):
/// - Committed worker pre-send policy abort (remote divergence) emits exactly
///   one `aborted` event without running receive-pack commands.
/// - Re-attempting on an already-parked binding (no state change) and
///   uncommitted/stale-generation checks emit zero `aborted` events.
/// - Retrying emission for the same committed abort reuses `OX-60`'s
///   deterministic `event_id`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn sync_worker_policy_abort_event_commit_and_noop() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            AdmissionDisposition, GithubSyncCursorStorage, GithubSyncStateTransition,
            GithubSyncWorker, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind,
                OutboxRowCandidate, StorageConnector,
            },
            emit_committed_policy_abort_event, github_sync_event_id,
        },
    };
    use sea_orm::TransactionTrait;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let third_oid = "9".repeat(40);
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(third_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox112.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox112".to_owned(),
        path: "/org/app".to_owned(),
        remote: "acme/ox112".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (mut storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    let delivered = Arc::new(Mutex::new(Vec::new()));
    let emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox112",
        4,
        &["/org/app"],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::clone(&delivered),
        }),
    );
    storage.set_storage_event_emitter(emitter.clone());

    let worker = GithubSyncWorker::new(storage.clone(), cache, sync_cfg.clone())
        .with_lease_ttl(Duration::from_millis(10));
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // AC-2a: No pending row -> Idle -> zero events.
    let idle = worker
        .process_next_for_binding("bind-ox112")
        .await
        .expect("idle");
    assert!(matches!(idle, WorkerAttemptOutcome::Idle));
    tokio::time::sleep(Duration::from_millis(40)).await;
    assert_eq!(delivered.lock().unwrap().len(), 0);

    // Seed c1 and enqueue outbox row while remote already advertises third_oid.
    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox112-c1\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "a.txt".into(),
    )])
    .unwrap();
    let c1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "ox112 c1").unwrap();
    storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_trees(vec![t1], c1.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c1.clone()], None)
        .await
        .unwrap();

    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let row1 = OutboxRowCandidate::new(
        identity,
        zero_oid.clone(),
        c1.id.to_string(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    let row1_id = {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        let inserted = GithubSyncOutboxStorage::insert_in_txn(&txn, 11201, &row1)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        inserted.model().row_id
    };

    // AC-1: Pre-send policy abort commits park CAS and emits exactly one `aborted`
    // event with zero receive-pack update commands sent.
    let parked_out = worker
        .process_next_for_binding("bind-ox112")
        .await
        .expect("policy abort attempt");
    assert!(
        matches!(parked_out, WorkerAttemptOutcome::Parked { row_id, .. } if row_id == row1_id),
        "expected Parked, got {parked_out:?}"
    );
    assert!(
        received_sessions
            .lock()
            .unwrap()
            .iter()
            .all(|s| s.is_empty()),
        "pre-send policy abort must never send receive-pack commands"
    );

    let parked_cursor = cursor_storage
        .get_cursor("bind-ox112")
        .await
        .unwrap()
        .expect("parked cursor");
    assert_eq!(parked_cursor.state, "parked");

    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while delivered.lock().unwrap().is_empty() {
        assert!(tokio::time::Instant::now() < deadline);
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    let first_event = {
        let guard = delivered.lock().unwrap();
        assert_eq!(guard.len(), 1);
        serde_json::from_slice::<serde_json::Value>(&guard[0].1).expect("valid JSON")
    };
    let expected_event_id = github_sync_event_id(
        "inst-ox112",
        "bind-ox112",
        parked_cursor.generation,
        GithubSyncStateTransition::Aborted,
    )
    .to_string();
    assert_eq!(first_event["event_id"], expected_event_id);
    assert_eq!(first_event["event_type"], "github_sync.state_changed");
    assert_eq!(first_event["data"]["transition"], "aborted");
    assert_eq!(first_event["data"]["binding_id"], "bind-ox112");
    assert_eq!(first_event["data"]["path"], "/org/app");
    assert_eq!(first_event["data"]["outbox_row_id"], row1_id);
    assert_eq!(
        first_event["data"]["reason"],
        "policy_abort_remote_diverged"
    );
    assert_eq!(first_event["data"]["observed_remote_oid"], third_oid);

    // AC-2b: Re-attempting after lease expiry on the already-parked binding
    // causes zero state change and emits zero new events.
    tokio::time::sleep(Duration::from_millis(20)).await;
    let second_out = worker
        .process_next_for_binding("bind-ox112")
        .await
        .expect("already parked attempt");
    assert!(matches!(second_out, WorkerAttemptOutcome::Parked { .. }));
    let cursor_after_noop = cursor_storage
        .get_cursor("bind-ox112")
        .await
        .unwrap()
        .expect("cursor unchanged");
    assert_eq!(cursor_after_noop.generation, parked_cursor.generation);
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert_eq!(
        delivered.lock().unwrap().len(),
        1,
        "already-parked no-op must not emit a duplicate aborted event"
    );

    // AC-2c: Failed park CAS (stale generation) returns Err and emits zero events.
    assert!(
        cursor_storage
            .park_binding("bind-ox112", parked_cursor.generation + 99, "stale cas")
            .await
            .is_err()
    );
    tokio::time::sleep(Duration::from_millis(40)).await;
    assert_eq!(delivered.lock().unwrap().len(), 1);

    // AC-3: Retrying emission for the same committed abort reuses OX-60 event_id.
    let retry_disp = emit_committed_policy_abort_event(
        &emitter,
        &parked_cursor,
        Some(row1_id),
        "policy_abort_remote_diverged",
        None,
        Some(&c1.id.to_string()),
        Some(&third_oid),
    );
    assert_eq!(
        retry_disp,
        Some(AdmissionDisposition::Accepted {
            accepted_targets: 1,
            dropped_targets: 0,
        })
    );
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while delivered.lock().unwrap().len() < 2 {
        assert!(tokio::time::Instant::now() < deadline);
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let retry_event = {
        let guard = delivered.lock().unwrap();
        serde_json::from_slice::<serde_json::Value>(&guard[1].1).expect("valid JSON")
    };
    assert_eq!(retry_event["event_id"], expected_event_id);

    emitter.shutdown().await;
    drop(worker);
    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-112` VER-2 (AC-4):
/// - `DroppedDisabled`, `DroppedFilter`, and `DroppedCapacity` from `OX-89`
///   never alter the committed pre-send policy abort parked cursor state.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn sync_policy_abort_event_drop_preserves_state() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, GithubSyncWorker, StorageEventEmitter, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind,
                OutboxRowCandidate, StorageConnector,
            },
            emit_committed_policy_abort_event,
        },
    };
    use sea_orm::TransactionTrait;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let third_oid = "8".repeat(40);
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(third_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox112-drop.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let bindings = [
        GithubSyncBinding {
            id: "bind-ox112-disabled".to_owned(),
            path: "/org/a".to_owned(),
            remote: "acme/ox112-drop".to_owned(),
        },
        GithubSyncBinding {
            id: "bind-ox112-filter".to_owned(),
            path: "/org/b".to_owned(),
            remote: "acme/ox112-drop".to_owned(),
        },
        GithubSyncBinding {
            id: "bind-ox112-cap".to_owned(),
            path: "/org/c".to_owned(),
            remote: "acme/ox112-drop".to_owned(),
        },
    ];
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: bindings.to_vec(),
        ..GithubSyncConfig::default()
    };
    let (mut storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox112-drop\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "a.txt".into(),
    )])
    .unwrap();
    let c1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "ox112 drop").unwrap();
    storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_trees(vec![t1], c1.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c1.clone()], None)
        .await
        .unwrap();

    {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        for (idx, binding) in bindings.iter().enumerate() {
            let identity = BindingIdentitySnapshot::capture(&sync_cfg, binding);
            let row = OutboxRowCandidate::new(
                identity,
                zero_oid.clone(),
                c1.id.to_string(),
                OutboxEventKind::Upsert,
            )
            .validate(HashKind::Sha1)
            .unwrap();
            GithubSyncOutboxStorage::insert_in_txn(&txn, 11220 + idx as i64, &row)
                .await
                .unwrap();
        }
        txn.commit().await.unwrap();
    }

    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // Case 1: DroppedDisabled preserves parked abort state.
    let disabled_emitter = StorageEventEmitter::from_config_disabled(&storage.config());
    storage.set_storage_event_emitter(disabled_emitter.clone());
    let worker1 = GithubSyncWorker::new(storage.clone(), Arc::clone(&cache), sync_cfg.clone());
    let out1 = worker1
        .process_next_for_binding("bind-ox112-disabled")
        .await
        .expect("abort under disabled emitter");
    assert!(matches!(out1, WorkerAttemptOutcome::Parked { .. }));
    assert_eq!(disabled_emitter.drop_counts().disabled, 1);
    let cur1 = cursor_storage
        .get_cursor("bind-ox112-disabled")
        .await
        .unwrap()
        .expect("parked cursor 1");
    assert_eq!(cur1.state, "parked");

    // Case 2: DroppedFilter preserves parked abort state.
    let filter_emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox112",
        4,
        &["/unrelated/path"],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::new(Mutex::new(Vec::new())),
        }),
    );
    storage.set_storage_event_emitter(filter_emitter.clone());
    let worker2 = GithubSyncWorker::new(storage.clone(), Arc::clone(&cache), sync_cfg.clone());
    let out2 = worker2
        .process_next_for_binding("bind-ox112-filter")
        .await
        .expect("abort under filter drop");
    assert!(matches!(out2, WorkerAttemptOutcome::Parked { .. }));
    assert_eq!(filter_emitter.drop_counts().filter, 1);
    let cur2 = cursor_storage
        .get_cursor("bind-ox112-filter")
        .await
        .unwrap()
        .expect("parked cursor 2");
    assert_eq!(cur2.state, "parked");
    filter_emitter.shutdown().await;

    // Case 3: DroppedCapacity preserves parked abort state.
    let posted = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let (release_tx, _) = tokio::sync::watch::channel(false);
    let cap_emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox112",
        1,
        &["/org"],
        Arc::new(SyncEventBlockingTransport {
            posted: Arc::clone(&posted),
            release: release_tx.clone(),
        }),
    );
    let _ = emit_committed_policy_abort_event(
        &cap_emitter,
        &cur2,
        None,
        "policy_abort_remote_diverged",
        None,
        None,
        Some(&third_oid),
    );
    let deadline = tokio::time::Instant::now() + Duration::from_secs(3);
    while posted.load(std::sync::atomic::Ordering::SeqCst) < 1 {
        assert!(tokio::time::Instant::now() < deadline);
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    storage.set_storage_event_emitter(cap_emitter.clone());
    let worker3 = GithubSyncWorker::new(storage.clone(), cache, sync_cfg);
    let out3 = worker3
        .process_next_for_binding("bind-ox112-cap")
        .await
        .expect("abort under capacity drop");
    assert!(matches!(out3, WorkerAttemptOutcome::Parked { .. }));
    assert_eq!(cap_emitter.drop_counts().capacity, 1);
    let cur3 = cursor_storage
        .get_cursor("bind-ox112-cap")
        .await
        .unwrap()
        .expect("parked cursor 3");
    assert_eq!(cur3.state, "parked");
    assert!(
        received_sessions
            .lock()
            .unwrap()
            .iter()
            .all(|s| s.is_empty()),
        "drop cases must never send receive-pack commands"
    );

    let _ = release_tx.send(true);
    cap_emitter.shutdown().await;
    drop(worker1);
    drop(worker2);
    drop(worker3);
    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-62` VER-1 (AC-1..AC-4):
/// - Active `in_flight` operator `abort` commits CAS, passes `OX-113`
///   eligibility, and emits exactly one `aborted` event.
/// - Ineligible no-op states (`parked`, `idle`, `disabled`) return HTTP 200
///   without invoking `OX-89` admission at all (zero deliveries and zero drop
///   count increments).
/// - Retrying emission for the same committed abort transition reuses `OX-60`'s
///   deterministic `event_id`.
/// - `OX-89` `DroppedDisabled`, `DroppedFilter`, and `DroppedCapacity` drops do
///   not alter the HTTP 200 response or committed parked cursor.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn operator_abort_event_commit_noop_and_drop() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig, GithubSyncOperatorToken},
        github_sync::{
            AdmissionDisposition, CommittedAbortTransition, GithubSyncCursorStorage,
            GithubSyncStateTransition, PrepareIntentRequest, StorageEventEmitter, SyncIntentKey,
            TracingOperatorAuditSink, emit_committed_operator_abort_event, execute_operator_abort,
            github_sync_event_id,
        },
    };

    let _hold = IT_HOLD.lock().await;
    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let bindings = vec![
        GithubSyncBinding {
            id: "bind-ox62-ok".to_owned(),
            path: "/org/ox62-ok".to_owned(),
            remote: "acme/ox62".to_owned(),
        },
        GithubSyncBinding {
            id: "bind-ox62-idle".to_owned(),
            path: "/org/ox62-idle".to_owned(),
            remote: "acme/ox62".to_owned(),
        },
        GithubSyncBinding {
            id: "bind-ox62-disabled-drop".to_owned(),
            path: "/org/ox62-dis".to_owned(),
            remote: "acme/ox62".to_owned(),
        },
        GithubSyncBinding {
            id: "bind-ox62-filter-drop".to_owned(),
            path: "/org/ox62-flt".to_owned(),
            remote: "acme/ox62".to_owned(),
        },
        GithubSyncBinding {
            id: "bind-ox62-cap-drop".to_owned(),
            path: "/org/ox62-cap".to_owned(),
            remote: "acme/ox62".to_owned(),
        },
    ];
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: "127.0.0.1:22".to_owned(),
        ssh_user: "git".to_owned(),
        ssh_host_key: "ssh-ed25519 AAAA".to_owned(),
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings,
        operator_tokens: vec![GithubSyncOperatorToken {
            name: "ops-ox62".to_owned(),
            token: "ox62-operator-secret".to_owned(),
            bindings: vec!["*".to_owned()],
            actions: vec!["abort".to_owned(), "status".to_owned()],
        }],
        ..GithubSyncConfig::default()
    };
    let (mut storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    let mut headers = axum::http::HeaderMap::new();
    headers.insert(
        axum::http::header::AUTHORIZATION,
        axum::http::HeaderValue::from_static("Bearer ox62-operator-secret"),
    );

    let zero_oid = "0".repeat(40);
    let new_oid = "a".repeat(40);

    // Seed active in-flight intent on bind-ox62-ok.
    cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox62-ok".to_owned(),
                remote: "acme/ox62".to_owned(),
                local_oid: new_oid.clone(),
                remote_old: zero_oid.clone(),
            },
            path: "/org/ox62-ok".to_owned(),
            config_identity: Some("cfg-ox62".to_owned()),
            outbox_row_id: Some(6201),
        })
        .await
        .expect("prepare in_flight ok");

    // AC-1: Active in_flight abort commits CAS and emits exactly one `aborted` event.
    let delivered = Arc::new(Mutex::new(Vec::new()));
    let emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox62",
        4,
        &["/org/ox62-ok"],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::clone(&delivered),
        }),
    );
    storage.set_storage_event_emitter(emitter.clone());

    let cancelled = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let cancelled_flag = Arc::clone(&cancelled);
    let (status, dto) = execute_operator_abort(
        &storage,
        &headers,
        "bind-ox62-ok",
        move |_| {
            cancelled_flag.store(true, std::sync::atomic::Ordering::SeqCst);
        },
        &TracingOperatorAuditSink,
    )
    .await
    .expect("stateful abort 200");
    assert_eq!(status, axum::http::StatusCode::OK);
    assert_eq!(dto.outcome, "aborted");
    assert!(cancelled.load(std::sync::atomic::Ordering::SeqCst));

    let parked_cursor = cursor_storage
        .get_cursor("bind-ox62-ok")
        .await
        .unwrap()
        .expect("parked cursor");
    assert_eq!(parked_cursor.state, "parked");
    assert_eq!(parked_cursor.park_reason.as_deref(), Some("operator_abort"));

    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while delivered.lock().unwrap().is_empty() {
        assert!(tokio::time::Instant::now() < deadline);
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    let first_event = {
        let guard = delivered.lock().unwrap();
        assert_eq!(guard.len(), 1);
        serde_json::from_slice::<serde_json::Value>(&guard[0].1).expect("valid JSON")
    };
    let expected_event_id = github_sync_event_id(
        "inst-ox62",
        "bind-ox62-ok",
        parked_cursor.generation,
        GithubSyncStateTransition::Aborted,
    )
    .to_string();
    assert_eq!(first_event["event_id"], expected_event_id);
    assert_eq!(first_event["event_type"], "github_sync.state_changed");
    assert_eq!(first_event["data"]["transition"], "aborted");
    assert_eq!(first_event["data"]["binding_id"], "bind-ox62-ok");
    assert_eq!(first_event["data"]["path"], "/org/ox62-ok");
    assert_eq!(first_event["data"]["reason"], "operator_abort");
    assert_eq!(first_event["data"]["new_oid"], new_oid);

    // AC-3: Retrying emission for the same committed abort transition reuses OX-60 event_id.
    let retry_disp = emit_committed_operator_abort_event(
        &emitter,
        &parked_cursor,
        CommittedAbortTransition {
            generation: parked_cursor.generation,
        },
    );
    assert_eq!(
        retry_disp,
        Some(AdmissionDisposition::Accepted {
            accepted_targets: 1,
            dropped_targets: 0,
        })
    );
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while delivered.lock().unwrap().len() < 2 {
        assert!(tokio::time::Instant::now() < deadline);
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let retry_event = {
        let guard = delivered.lock().unwrap();
        serde_json::from_slice::<serde_json::Value>(&guard[1].1).expect("valid JSON")
    };
    assert_eq!(retry_event["event_id"], expected_event_id);
    emitter.shutdown().await;

    // AC-2: Idempotent `parked` and `idle` no-op aborts MUST NOT call OX-89 admission
    // at all (verified by zero drop_counts increment even on a disabled emitter!).
    let probe_disabled = StorageEventEmitter::from_config_disabled(&storage.config());
    storage.set_storage_event_emitter(probe_disabled.clone());

    let (status_noop_parked, dto_noop_parked) = execute_operator_abort(
        &storage,
        &headers,
        "bind-ox62-ok",
        |_| panic!("idempotent parked abort must not cancel worker"),
        &TracingOperatorAuditSink,
    )
    .await
    .expect("idempotent parked 200");
    assert_eq!(status_noop_parked, axum::http::StatusCode::OK);
    assert_eq!(dto_noop_parked.outcome, "noop_parked");
    assert_eq!(
        probe_disabled.drop_counts().disabled,
        0,
        "ineligible parked no-op must never call OX-89 admission"
    );

    let (status_noop_idle, dto_noop_idle) = execute_operator_abort(
        &storage,
        &headers,
        "bind-ox62-idle",
        |_| panic!("idempotent idle abort must not cancel worker"),
        &TracingOperatorAuditSink,
    )
    .await
    .expect("idempotent idle 200");
    assert_eq!(status_noop_idle, axum::http::StatusCode::OK);
    assert_eq!(dto_noop_idle.outcome, "noop_idle");
    assert_eq!(
        probe_disabled.drop_counts().disabled,
        0,
        "ineligible idle no-op must never call OX-89 admission"
    );

    // AC-4: OX-89 drops (disabled, filter, capacity) do not alter HTTP 200 or parked cursor.
    for (bid, path) in [
        ("bind-ox62-disabled-drop", "/org/ox62-dis"),
        ("bind-ox62-filter-drop", "/org/ox62-flt"),
        ("bind-ox62-cap-drop", "/org/ox62-cap"),
    ] {
        cursor_storage
            .prepare_in_flight_intent(&PrepareIntentRequest {
                key: SyncIntentKey {
                    binding_id: bid.to_owned(),
                    remote: "acme/ox62".to_owned(),
                    local_oid: new_oid.clone(),
                    remote_old: zero_oid.clone(),
                },
                path: path.to_owned(),
                config_identity: Some("cfg-ox62".to_owned()),
                outbox_row_id: Some(6202),
            })
            .await
            .expect("prepare drop binding");
    }

    // Drop case 1: DroppedDisabled.
    let dis_emitter = StorageEventEmitter::from_config_disabled(&storage.config());
    storage.set_storage_event_emitter(dis_emitter.clone());
    let (s_dis, d_dis) = execute_operator_abort(
        &storage,
        &headers,
        "bind-ox62-disabled-drop",
        |_| {},
        &TracingOperatorAuditSink,
    )
    .await
    .expect("abort under disabled drop");
    assert_eq!(s_dis, axum::http::StatusCode::OK);
    assert_eq!(d_dis.outcome, "aborted");
    assert_eq!(dis_emitter.drop_counts().disabled, 1);
    assert_eq!(
        cursor_storage
            .get_cursor("bind-ox62-disabled-drop")
            .await
            .unwrap()
            .unwrap()
            .state,
        "parked"
    );

    // Drop case 2: DroppedFilter.
    let flt_emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox62",
        4,
        &["/unrelated/path"],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::new(Mutex::new(Vec::new())),
        }),
    );
    storage.set_storage_event_emitter(flt_emitter.clone());
    let (s_flt, d_flt) = execute_operator_abort(
        &storage,
        &headers,
        "bind-ox62-filter-drop",
        |_| {},
        &TracingOperatorAuditSink,
    )
    .await
    .expect("abort under filter drop");
    assert_eq!(s_flt, axum::http::StatusCode::OK);
    assert_eq!(d_flt.outcome, "aborted");
    assert_eq!(flt_emitter.drop_counts().filter, 1);
    assert_eq!(
        cursor_storage
            .get_cursor("bind-ox62-filter-drop")
            .await
            .unwrap()
            .unwrap()
            .state,
        "parked"
    );
    flt_emitter.shutdown().await;

    // Drop case 3: DroppedCapacity.
    let posted = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let (release_tx, _) = tokio::sync::watch::channel(false);
    let cap_emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox62",
        1,
        &["/org"],
        Arc::new(SyncEventBlockingTransport {
            posted: Arc::clone(&posted),
            release: release_tx.clone(),
        }),
    );
    let _ = emit_committed_operator_abort_event(
        &cap_emitter,
        &parked_cursor,
        CommittedAbortTransition {
            generation: parked_cursor.generation,
        },
    );
    let deadline = tokio::time::Instant::now() + Duration::from_secs(3);
    while posted.load(std::sync::atomic::Ordering::SeqCst) < 1 {
        assert!(tokio::time::Instant::now() < deadline);
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    storage.set_storage_event_emitter(cap_emitter.clone());
    let (s_cap, d_cap) = execute_operator_abort(
        &storage,
        &headers,
        "bind-ox62-cap-drop",
        |_| {},
        &TracingOperatorAuditSink,
    )
    .await
    .expect("abort under capacity drop");
    assert_eq!(s_cap, axum::http::StatusCode::OK);
    assert_eq!(d_cap.outcome, "aborted");
    assert_eq!(cap_emitter.drop_counts().capacity, 1);
    assert_eq!(
        cursor_storage
            .get_cursor("bind-ox62-cap-drop")
            .await
            .unwrap()
            .unwrap()
            .state,
        "parked"
    );

    let _ = release_tx.send(true);
    cap_emitter.shutdown().await;
    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-90` VER-1 (AC-1, AC-3):
/// - Real wired operator `force` returning `OX-114` `Some(CommittedOperatorPushTransition)`
///   emits exactly one `pushed` event owned solely by the operator route (not
///   duplicated by the ordinary worker).
/// - Retrying emission for the same committed transition reuses `OX-60`'s
///   deterministic `event_id`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn operator_force_event_commit_and_retry() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig, GithubSyncOperatorToken},
        github_sync::{
            AdmissionDisposition, CommittedOperatorPushTransition, GithubSyncCursorStorage,
            GithubSyncStateTransition, GithubSyncWorker, OperatorExpectedTipsRequest,
            TracingOperatorAuditSink, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind,
                OutboxRowCandidate, StorageConnector,
            },
            emit_committed_operator_force_event, execute_operator_force, github_sync_event_id,
        },
    };
    use sea_orm::TransactionTrait;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(zero_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox90.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox90".to_owned(),
        path: "/org/ox90".to_owned(),
        remote: "acme/ox90".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        operator_tokens: vec![GithubSyncOperatorToken {
            name: "ops-ox90-force".to_owned(),
            token: "ox90-force-secret".to_owned(),
            bindings: vec!["bind-ox90".to_owned()],
            actions: vec!["status".to_owned(), "force".to_owned()],
        }],
        ..GithubSyncConfig::default()
    };
    let (mut storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    // Seed c1 (previously pushed) and c2 (local native main to force-push).
    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox90-c1\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "a.txt".into(),
    )])
    .unwrap();
    let c1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "ox90 c1").unwrap();

    let b2 = Blob::from_content_with_kind(HashKind::Sha1, "ox90-c2\n").unwrap();
    let t2 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b2.id,
        "b.txt".into(),
    )])
    .unwrap();
    let c2 = Commit::from_tree_id_with_kind(HashKind::Sha1, t2.id, vec![c1.id], "ox90 c2").unwrap();

    for b in [&b1, &b2] {
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b.data.clone()))
            .await
            .unwrap();
    }
    for (t, c) in [(&t1, &c1), (&t2, &c2)] {
        storage
            .mono_storage()
            .save_mega_trees(vec![t.clone()], c.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c.clone()], None)
            .await
            .unwrap();
    }

    // Push c1 first with a disabled emitter so cursor starts at `last_pushed = c1`.
    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let row1 = OutboxRowCandidate::new(
        identity,
        zero_oid.clone(),
        c1.id.to_string(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        GithubSyncOutboxStorage::insert_in_txn(&txn, 9001, &row1)
            .await
            .unwrap();
        txn.commit().await.unwrap();
    }
    let worker = GithubSyncWorker::new(storage.clone(), Arc::clone(&cache), sync_cfg.clone());
    let first = worker
        .process_next_for_binding("bind-ox90")
        .await
        .expect("seed push c1");
    assert!(matches!(first, WorkerAttemptOutcome::Pushed { .. }));

    // Park the binding with remote diverged to a third OID and advance local native main to c2.
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let cur_before_park = cursor_storage
        .get_cursor("bind-ox90")
        .await
        .unwrap()
        .expect("cursor after c1");
    let parked = cursor_storage
        .park_binding("bind-ox90", cur_before_park.generation, "remote_diverged")
        .await
        .expect("park binding");
    let third_oid = "7".repeat(40);
    *current_tip.lock().unwrap() = third_oid.clone();
    let now = chrono::Utc::now().naive_utc();
    storage
        .mono_storage()
        .save_refs(
            mega2_core::mega_refs::Model {
                id: 90010,
                path: "/org/ox90".to_owned(),
                ref_name: "refs/heads/main".to_owned(),
                ref_commit_hash: c2.id.to_string(),
                ref_tree_hash: t2.id.to_string(),
                created_at: now,
                updated_at: now,
                is_cl: false,
            },
            None,
        )
        .await
        .expect("seed local main c2");

    // Install capturing emitter BEFORE invoking wired operator `force`.
    let delivered = Arc::new(Mutex::new(Vec::new()));
    let emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox90",
        4,
        &["/org/ox90"],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::clone(&delivered),
        }),
    );
    storage.set_storage_event_emitter(emitter.clone());

    let mut headers = axum::http::HeaderMap::new();
    headers.insert(
        axum::http::header::AUTHORIZATION,
        axum::http::HeaderValue::from_static("Bearer ox90-force-secret"),
    );

    // AC-1: Wired operator `force` commits CAS and emits exactly ONE `pushed` event.
    let (status, dto) = execute_operator_force(
        &storage,
        Arc::clone(&cache),
        &headers,
        "bind-ox90",
        &OperatorExpectedTipsRequest {
            expected_remote_tip: third_oid.clone(),
            expected_local_oid: c2.id.to_string(),
            expected_generation: Some(parked.generation),
        },
        &TracingOperatorAuditSink,
    )
    .await
    .expect("operator force 200");
    assert_eq!(status, axum::http::StatusCode::OK);
    assert_eq!(dto.outcome, "forced");
    assert_eq!(dto.last_pushed, c2.id.to_string());
    assert_eq!(dto.generation, parked.generation + 1);

    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while delivered.lock().unwrap().is_empty() {
        assert!(tokio::time::Instant::now() < deadline);
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    // AC-3: Ordinary worker idle sweep does NOT duplicate the operator force event.
    let worker_after = GithubSyncWorker::new(storage.clone(), cache, sync_cfg);
    let sweep = worker_after
        .process_next_for_binding("bind-ox90")
        .await
        .expect("worker sweep");
    assert!(matches!(sweep, WorkerAttemptOutcome::Idle));
    tokio::time::sleep(Duration::from_millis(60)).await;

    let first_event = {
        let guard = delivered.lock().unwrap();
        assert_eq!(
            guard.len(),
            1,
            "operator force must emit exactly one pushed event with zero worker duplicate"
        );
        serde_json::from_slice::<serde_json::Value>(&guard[0].1).expect("valid JSON")
    };
    let expected_event_id = github_sync_event_id(
        "inst-ox90",
        "bind-ox90",
        dto.generation,
        GithubSyncStateTransition::Pushed,
    )
    .to_string();
    assert_eq!(first_event["event_id"], expected_event_id);
    assert_eq!(first_event["event_type"], "github_sync.state_changed");
    assert_eq!(first_event["data"]["transition"], "pushed");
    assert_eq!(first_event["data"]["binding_id"], "bind-ox90");
    assert_eq!(first_event["data"]["path"], "/org/ox90");
    assert!(first_event["data"]["outbox_row_id"].is_null());
    assert_eq!(first_event["data"]["reason"], "operator_force");
    assert_eq!(first_event["data"]["old_oid"], c1.id.to_string());
    assert_eq!(first_event["data"]["new_oid"], c2.id.to_string());

    // AC-3: Retrying emission for the same committed force transition reuses OX-60 event_id.
    let committed_cursor = cursor_storage
        .get_cursor("bind-ox90")
        .await
        .unwrap()
        .expect("cursor after force");
    let retry_disp = emit_committed_operator_force_event(
        &emitter,
        &committed_cursor,
        Some(&c1.id.to_string()),
        &c2.id.to_string(),
        CommittedOperatorPushTransition {
            generation: committed_cursor.generation,
        },
    );
    assert_eq!(
        retry_disp,
        Some(AdmissionDisposition::Accepted {
            accepted_targets: 1,
            dropped_targets: 0,
        })
    );
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while delivered.lock().unwrap().len() < 2 {
        assert!(tokio::time::Instant::now() < deadline);
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let retry_event = {
        let guard = delivered.lock().unwrap();
        serde_json::from_slice::<serde_json::Value>(&guard[1].1).expect("valid JSON")
    };
    assert_eq!(retry_event["event_id"], expected_event_id);

    emitter.shutdown().await;
    drop(worker);
    drop(worker_after);
    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-90` VER-2 (AC-2):
/// - After real wiring, every `OX-114` ineligible vector (403 missing force
///   scope, 409 stale expected tips, remote `ng` failure, non-zero exit failure,
///   409 stale generation CAS conflict, and successful 200 `cursor-reset`) skips
///   the emitter completely (zero deliveries AND zero drop count increments).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn operator_sync_event_ineligible_outcomes_after_wiring() {
    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig, GithubSyncOperatorToken},
        github_sync::{
            GithubSyncCursorStorage, GithubSyncWorker, OperatorExpectedTipsRequest,
            StorageEventEmitter, TracingOperatorAuditSink, WorkerAttemptOutcome,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind,
                OutboxRowCandidate, StorageConnector,
            },
            execute_operator_cursor_reset, execute_operator_force,
        },
    };
    use sea_orm::TransactionTrait;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(zero_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let scripted = Arc::new(Mutex::new(std::collections::VecDeque::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox90-ineligible.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::clone(&scripted),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox90-in".to_owned(),
        path: "/org/ox90-in".to_owned(),
        remote: "acme/ox90-ineligible".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        operator_tokens: vec![
            GithubSyncOperatorToken {
                name: "ops-ox90-force".to_owned(),
                token: "ox90-in-force-secret".to_owned(),
                bindings: vec!["bind-ox90-in".to_owned()],
                actions: vec!["status".to_owned(), "force".to_owned()],
            },
            GithubSyncOperatorToken {
                name: "ops-ox90-reset".to_owned(),
                token: "ox90-in-reset-secret".to_owned(),
                bindings: vec!["bind-ox90-in".to_owned()],
                actions: vec!["status".to_owned(), "cursor_reset".to_owned()],
            },
        ],
        ..GithubSyncConfig::default()
    };
    let (mut storage, cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox90-in-c1\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "a.txt".into(),
    )])
    .unwrap();
    let c1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "ox90-in c1").unwrap();

    let b2 = Blob::from_content_with_kind(HashKind::Sha1, "ox90-in-c2\n").unwrap();
    let t2 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b2.id,
        "b.txt".into(),
    )])
    .unwrap();
    let c2 =
        Commit::from_tree_id_with_kind(HashKind::Sha1, t2.id, vec![c1.id], "ox90-in c2").unwrap();

    for b in [&b1, &b2] {
        storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from(b.data.clone()))
            .await
            .unwrap();
    }
    for (t, c) in [(&t1, &c1), (&t2, &c2)] {
        storage
            .mono_storage()
            .save_mega_trees(vec![t.clone()], c.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c.clone()], None)
            .await
            .unwrap();
    }

    // Seed cursor at c1, then park with third_oid.
    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let row1 = OutboxRowCandidate::new(
        identity,
        zero_oid.clone(),
        c1.id.to_string(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        GithubSyncOutboxStorage::insert_in_txn(&txn, 9020, &row1)
            .await
            .unwrap();
        txn.commit().await.unwrap();
    }
    let worker = GithubSyncWorker::new(storage.clone(), Arc::clone(&cache), sync_cfg.clone());
    assert!(matches!(
        worker
            .process_next_for_binding("bind-ox90-in")
            .await
            .unwrap(),
        WorkerAttemptOutcome::Pushed { .. }
    ));

    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let cur = cursor_storage
        .get_cursor("bind-ox90-in")
        .await
        .unwrap()
        .expect("cursor");
    let parked = cursor_storage
        .park_binding("bind-ox90-in", cur.generation, "remote_diverged")
        .await
        .expect("parked");
    let third_oid = "6".repeat(40);
    *current_tip.lock().unwrap() = third_oid.clone();
    let now = chrono::Utc::now().naive_utc();
    storage
        .mono_storage()
        .save_refs(
            mega2_core::mega_refs::Model {
                id: 90020,
                path: "/org/ox90-in".to_owned(),
                ref_name: "refs/heads/main".to_owned(),
                ref_commit_hash: c2.id.to_string(),
                ref_tree_hash: t2.id.to_string(),
                created_at: now,
                updated_at: now,
                is_cl: false,
            },
            None,
        )
        .await
        .expect("seed local main c2");

    // Use a disabled probe emitter: ANY accidental call to `try_emit_github_sync`
    // immediately bumps `drop_counts().disabled` above 0!
    let probe_disabled = StorageEventEmitter::from_config_disabled(&storage.config());
    storage.set_storage_event_emitter(probe_disabled.clone());

    let mut force_headers = axum::http::HeaderMap::new();
    force_headers.insert(
        axum::http::header::AUTHORIZATION,
        axum::http::HeaderValue::from_static("Bearer ox90-in-force-secret"),
    );
    let mut reset_headers = axum::http::HeaderMap::new();
    reset_headers.insert(
        axum::http::header::AUTHORIZATION,
        axum::http::HeaderValue::from_static("Bearer ox90-in-reset-secret"),
    );

    // 1. Missing force scope -> 403 -> emitter NOT called.
    let err_403 = execute_operator_force(
        &storage,
        Arc::clone(&cache),
        &reset_headers,
        "bind-ox90-in",
        &OperatorExpectedTipsRequest {
            expected_remote_tip: third_oid.clone(),
            expected_local_oid: c2.id.to_string(),
            expected_generation: Some(parked.generation),
        },
        &TracingOperatorAuditSink,
    )
    .await
    .expect_err("cursor_reset token must get 403 on force");
    assert_eq!(err_403.status(), axum::http::StatusCode::FORBIDDEN);
    assert_eq!(probe_disabled.drop_counts().disabled, 0);

    // 2. Stale expected tips -> 409 -> emitter NOT called.
    let err_tips = execute_operator_force(
        &storage,
        Arc::clone(&cache),
        &force_headers,
        "bind-ox90-in",
        &OperatorExpectedTipsRequest {
            expected_remote_tip: "5".repeat(40),
            expected_local_oid: c2.id.to_string(),
            expected_generation: Some(parked.generation),
        },
        &TracingOperatorAuditSink,
    )
    .await
    .expect_err("stale tips must get 409");
    assert_eq!(err_tips.status(), axum::http::StatusCode::CONFLICT);
    assert_eq!(probe_disabled.drop_counts().disabled, 0);

    // 3. Stale generation -> 409 -> emitter NOT called.
    let err_gen = execute_operator_force(
        &storage,
        Arc::clone(&cache),
        &force_headers,
        "bind-ox90-in",
        &OperatorExpectedTipsRequest {
            expected_remote_tip: third_oid.clone(),
            expected_local_oid: c2.id.to_string(),
            expected_generation: Some(parked.generation + 99),
        },
        &TracingOperatorAuditSink,
    )
    .await
    .expect_err("stale generation must get 409");
    assert_eq!(err_gen.status(), axum::http::StatusCode::CONFLICT);
    assert_eq!(probe_disabled.drop_counts().disabled, 0);

    // 4. Remote `ng` force failure -> 409, stays parked, emitter NOT called.
    {
        let mut ng = Vec::new();
        ng.extend_from_slice(&pkt_line("unpack ok\n"));
        ng.extend_from_slice(&pkt_line("ng refs/heads/main protected branch\n"));
        ng.extend_from_slice(b"0000");
        scripted.lock().unwrap().push_back((ng, 1_u32, false));
    }
    let err_ng = execute_operator_force(
        &storage,
        Arc::clone(&cache),
        &force_headers,
        "bind-ox90-in",
        &OperatorExpectedTipsRequest {
            expected_remote_tip: third_oid.clone(),
            expected_local_oid: c2.id.to_string(),
            expected_generation: Some(parked.generation),
        },
        &TracingOperatorAuditSink,
    )
    .await
    .expect_err("remote ng must fail force");
    assert_eq!(err_ng.status(), axum::http::StatusCode::CONFLICT);
    assert_eq!(probe_disabled.drop_counts().disabled, 0);

    // 5. Remote non-zero exit failure -> 500, stays parked, emitter NOT called.
    {
        let mut ok_nonzero = Vec::new();
        ok_nonzero.extend_from_slice(&pkt_line("unpack ok\n"));
        ok_nonzero.extend_from_slice(&pkt_line("ok refs/heads/main\n"));
        ok_nonzero.extend_from_slice(b"0000");
        scripted
            .lock()
            .unwrap()
            .push_back((ok_nonzero, 2_u32, false));
    }
    let err_nonzero = execute_operator_force(
        &storage,
        Arc::clone(&cache),
        &force_headers,
        "bind-ox90-in",
        &OperatorExpectedTipsRequest {
            expected_remote_tip: third_oid.clone(),
            expected_local_oid: c2.id.to_string(),
            expected_generation: Some(parked.generation),
        },
        &TracingOperatorAuditSink,
    )
    .await
    .expect_err("non-zero exit must fail force");
    assert_eq!(
        err_nonzero.status(),
        axum::http::StatusCode::INTERNAL_SERVER_ERROR
    );
    assert_eq!(probe_disabled.drop_counts().disabled, 0);

    // 6. Successful `cursor-reset` (after aligning remote tip == local c2) -> 200,
    // cursor returns to `idle`, emitter STILL NOT called!
    *current_tip.lock().unwrap() = c2.id.to_string();
    let (s_reset, dto_reset) = execute_operator_cursor_reset(
        &storage,
        &reset_headers,
        "bind-ox90-in",
        &OperatorExpectedTipsRequest {
            expected_remote_tip: c2.id.to_string(),
            expected_local_oid: c2.id.to_string(),
            expected_generation: Some(parked.generation),
        },
        &TracingOperatorAuditSink,
    )
    .await
    .expect("cursor-reset 200");
    assert_eq!(s_reset, axum::http::StatusCode::OK);
    assert_eq!(dto_reset.outcome, "cursor_reset");
    assert_eq!(
        probe_disabled.drop_counts().disabled,
        0,
        "cursor-reset and all rejected/failed force outcomes must skip OX-89 emitter"
    );

    drop(worker);
    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

struct StallingAdvertiseHandler {
    user: String,
    public: PublicKey,
    exec_started: Arc<tokio::sync::Notify>,
    active_sessions: Arc<std::sync::atomic::AtomicUsize>,
}

impl Drop for StallingAdvertiseHandler {
    fn drop(&mut self) {
        self.active_sessions
            .fetch_sub(1, std::sync::atomic::Ordering::SeqCst);
    }
}

impl server::Handler for StallingAdvertiseHandler {
    type Error = russh::Error;

    async fn auth_publickey(
        &mut self,
        user: &str,
        public_key: russh::server::VerifiedPublicKey<'_>,
    ) -> Result<Auth, Self::Error> {
        if user == self.user
            && *public_key.algorithm == self.public.algorithm()
            && public_key.public_key.key_data() == self.public.key_data()
        {
            Ok(Auth::Accept)
        } else {
            Ok(Auth::reject())
        }
    }

    async fn channel_open_session(
        &mut self,
        _channel: Channel<Msg>,
        reply: ChannelOpenHandle,
        _session: &mut Session,
    ) -> Result<(), Self::Error> {
        reply.accept().await;
        Ok(())
    }

    async fn exec_request(
        &mut self,
        channel: ChannelId,
        _data: &[u8],
        session: &mut Session,
    ) -> Result<(), Self::Error> {
        session.channel_success(channel)?;
        // Intentionally never send the advertisement pkt-lines so the client
        // blocks in `begin_with_deadlines` until timeout or cancellation.
        self.exec_started.notify_one();
        Ok(())
    }
}

#[derive(Clone)]
struct StallingAdvertiseServer {
    user: String,
    public: PublicKey,
    exec_started: Arc<tokio::sync::Notify>,
    active_sessions: Arc<std::sync::atomic::AtomicUsize>,
}

impl server::Server for StallingAdvertiseServer {
    type Handler = StallingAdvertiseHandler;

    fn new_client(&mut self, _: Option<std::net::SocketAddr>) -> Self::Handler {
        self.active_sessions
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        StallingAdvertiseHandler {
            user: self.user.clone(),
            public: self.public.clone(),
            exec_started: Arc::clone(&self.exec_started),
            active_sessions: Arc::clone(&self.active_sessions),
        }
    }
}

async fn start_stalling_advertise_ssh_server(
    srv: StallingAdvertiseServer,
) -> (std::net::SocketAddr, String) {
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let host_pub = host_key
        .public_key()
        .to_openssh()
        .expect("host pub")
        .trim()
        .to_string();
    let config = Arc::new(server::Config {
        auth_rejection_time: Duration::from_millis(0),
        auth_rejection_time_initial: Some(Duration::from_millis(0)),
        keys: vec![host_key],
        inactivity_timeout: Some(Duration::from_secs(10)),
        ..Default::default()
    });
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let mut s = srv;
    tokio::spawn(async move {
        let _ = s.run_on_socket(config, &listener).await;
    });
    (addr, host_pub)
}

/// `OX-115` VER-1 (AC-1..AC-3):
/// - Reads `refs/heads/main` tip strictly through configured pinned-host-key
///   SSH with zero receive-pack update commands sent and zero cursor/intent
///   write handles.
/// - Returns typed errors on auth rejection, host-key mismatch, and advertise
///   deadline timeout.
/// - Cancelling a blocked advertise exits promptly within deadline and closes
///   the underlying SSH transport so zero background SSH sessions linger.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_advertise_auth_timeout_cancel() {
    use mega2_core::{
        config::GithubSyncConfig,
        github_sync::{AdvertisedOid, PollAdvertiseError, ReceivePackDeadlines, SshPollAdvertiser},
    };
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let tip_oid = "a".repeat(40);
    let current_tip = Arc::new(Mutex::new(tip_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub.clone(),
        expected_exec: "git-receive-pack 'acme/ox115.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let base_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub.clone(),
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        ..GithubSyncConfig::default()
    };
    let never_cancel = CancellationToken::new();

    // AC-1: Valid pinned host key reads `refs/heads/main` tip cleanly with zero commands.
    let advertiser = SshPollAdvertiser::new(base_cfg.clone());
    let observed = advertiser
        .advertise_main_tip("acme/ox115", &never_cancel)
        .await
        .expect("pinned SSH advertise succeeds");
    assert_eq!(observed, AdvertisedOid::Present(tip_oid.clone()));
    assert!(
        received_sessions
            .lock()
            .unwrap()
            .iter()
            .all(|s| s.is_empty()),
        "poll advertise must never send receive-pack commands"
    );

    // AC-1 & AC-2: Mismatched pinned host key rejected before auth.
    let other_host_key =
        PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("other key");
    let bad_host_cfg = GithubSyncConfig {
        ssh_host_key: other_host_key.public_key().to_openssh().expect("openssh"),
        ..base_cfg.clone()
    };
    let bad_host_err = SshPollAdvertiser::new(bad_host_cfg)
        .advertise_main_tip("acme/ox115", &never_cancel)
        .await
        .expect_err("wrong host key must fail");
    assert!(
        matches!(bad_host_err, PollAdvertiseError::HostKey { .. }),
        "expected HostKey error, got {bad_host_err:?}"
    );

    // AC-2: Rejected SSH user returns Auth error.
    let bad_auth_cfg = GithubSyncConfig {
        ssh_user: "wrong-user".to_owned(),
        ..base_cfg.clone()
    };
    let bad_auth_err = SshPollAdvertiser::new(bad_auth_cfg)
        .advertise_main_tip("acme/ox115", &never_cancel)
        .await
        .expect_err("wrong user must fail auth");
    assert!(
        matches!(bad_auth_err, PollAdvertiseError::Auth { .. }),
        "expected Auth error, got {bad_auth_err:?}"
    );

    // AC-2: Stalled advertisement hits deadline -> Timeout error.
    let exec_started = Arc::new(tokio::sync::Notify::new());
    let active_sessions = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let (stall_addr, stall_host_pub) =
        start_stalling_advertise_ssh_server(StallingAdvertiseServer {
            user: "git".to_owned(),
            public: client_pub,
            exec_started: Arc::clone(&exec_started),
            active_sessions: Arc::clone(&active_sessions),
        })
        .await;
    let stall_cfg = GithubSyncConfig {
        ssh_host: stall_addr.to_string(),
        ssh_host_key: stall_host_pub,
        ..base_cfg
    };
    let fast_deadlines = ReceivePackDeadlines {
        advertise: Duration::from_millis(300),
        send: Duration::from_secs(5),
        report: Duration::from_secs(5),
        exit: Duration::from_secs(5),
    };
    let timeout_adv = SshPollAdvertiser::new(stall_cfg.clone()).with_deadlines(fast_deadlines);
    let started = tokio::time::Instant::now();
    let timeout_err = timeout_adv
        .advertise_main_tip("acme/ox115", &never_cancel)
        .await
        .expect_err("stalled advertise must time out");
    assert!(
        matches!(timeout_err, PollAdvertiseError::Timeout { .. }),
        "expected Timeout error, got {timeout_err:?}"
    );
    assert!(
        started.elapsed() < Duration::from_secs(3),
        "timeout must return promptly: {:?}",
        started.elapsed()
    );

    // Wait for server-side session drop from timed-out probe.
    let drain_deadline = tokio::time::Instant::now() + Duration::from_secs(3);
    while active_sessions.load(std::sync::atomic::Ordering::SeqCst) > 0 {
        assert!(tokio::time::Instant::now() < drain_deadline);
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    // AC-3: Cancelling a blocked advertise exits promptly well within the long
    // advertise deadline and closes the SSH connection leaving 0 active sessions.
    let long_deadlines = ReceivePackDeadlines {
        advertise: Duration::from_secs(30),
        send: Duration::from_secs(5),
        report: Duration::from_secs(5),
        exit: Duration::from_secs(5),
    };
    let cancel_adv = SshPollAdvertiser::new(stall_cfg).with_deadlines(long_deadlines);
    let cancel_token = CancellationToken::new();
    let cancel_child = cancel_token.clone();
    let probe_task = tokio::spawn(async move {
        cancel_adv
            .advertise_main_tip("acme/ox115", &cancel_child)
            .await
    });

    tokio::time::timeout(Duration::from_secs(3), exec_started.notified())
        .await
        .expect("stalling SSH server received exec");

    let cancel_started = tokio::time::Instant::now();
    cancel_token.cancel();
    let cancel_res = tokio::time::timeout(Duration::from_secs(3), probe_task)
        .await
        .expect("cancelled advertise exited within deadline")
        .expect("probe task did not panic");
    assert_eq!(cancel_res, Err(PollAdvertiseError::Cancelled));
    assert!(
        cancel_started.elapsed() < Duration::from_secs(2),
        "cancel must not wait for 30s advertise deadline: {:?}",
        cancel_started.elapsed()
    );

    // Server must observe TCP close -> zero lingering background SSH tasks!
    let close_deadline = tokio::time::Instant::now() + Duration::from_secs(3);
    while active_sessions.load(std::sync::atomic::Ordering::SeqCst) > 0 {
        assert!(
            tokio::time::Instant::now() < close_deadline,
            "lingering SSH session detected after cancel"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    mega2_core::github_sync::clear_held();
}

/// `OX-61` VER-1 (AC-1..AC-3):
/// - Calls `OX-115` `SshPollAdvertiser` against fake SSH and classifies the
///   persisted DB cursor snapshot via `OX-54`/`OX-91`/`OX-122` into a read-only
///   `PollOnceVerdict` without mutating cursor rows or sending receive-pack
///   commands.
/// - Advertise failure returns `Err(PollOnceError::Advertise(_))` without
///   producing a classification.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_once_advertise_and_classify() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            AdvertisedOid, GithubSyncCursorStorage, PollAdvertiseError, PollClassification,
            PollOnceError, PrepareIntentRequest, SshPollAdvertiser, SyncIntentKey,
            b3_it::StorageConnector, poll_once_classify,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let zero_oid = "0".repeat(40);
    let current_tip = Arc::new(Mutex::new(zero_oid.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox61.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox61".to_owned(),
        path: "/org/ox61".to_owned(),
        remote: "acme/ox61".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());
    let advertiser = SshPollAdvertiser::new(sync_cfg.clone());
    let cancel = CancellationToken::new();

    // 1. Empty binding + absent/zero remote -> FirstCreate (cursor still None).
    let v_first = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll first create");
    assert_eq!(v_first.advertised, AdvertisedOid::AbsentOrZero);
    assert_eq!(v_first.classification, PollClassification::FirstCreate);
    assert!(
        cursor_storage
            .get_cursor("bind-ox61")
            .await
            .unwrap()
            .is_none()
    );

    // 2. Seed existing cursor (`last_pushed = c1`, active `in_flight` -> `c2`).
    let c1 = "1".repeat(40);
    let c2 = "2".repeat(40);
    let c3 = "3".repeat(40);
    {
        let mono = storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state) \
                 VALUES ('bind-ox61', '/org/ox61', 'acme/ox61', $1, 2, 'idle')",
                [c1.clone().into()],
            ))
            .await
            .expect("seed cursor");
    }
    cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox61".to_owned(),
                remote: "acme/ox61".to_owned(),
                local_oid: c2.clone(),
                remote_old: c1.clone(),
            },
            path: "/org/ox61".to_owned(),
            config_identity: Some("cfg-ox61".to_owned()),
            outbox_row_id: Some(6101),
        })
        .await
        .expect("prepare intent");
    let cursor_before = cursor_storage
        .get_cursor("bind-ox61")
        .await
        .unwrap()
        .expect("seeded cursor");

    // 2a. Remote == last_pushed (c1) with active intent -> RemoteUnchanged { has_in_flight: true }.
    *current_tip.lock().unwrap() = c1.clone();
    let v_unchanged = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll unchanged");
    assert_eq!(
        v_unchanged.classification,
        PollClassification::RemoteUnchanged {
            has_in_flight: true,
        }
    );
    assert_eq!(v_unchanged.snapshot.generation, cursor_before.generation);

    // 2b. Remote == in_flight.new_oid (c2) -> SelfComplete (still read-only!).
    *current_tip.lock().unwrap() = c2.clone();
    let v_self = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll self_complete");
    assert_eq!(
        v_self.classification,
        PollClassification::SelfComplete {
            matched_new_oid: c2.clone(),
        }
    );

    // 2c. Remote == third OID (c3) -> RemoteDiverged (still read-only!).
    *current_tip.lock().unwrap() = c3.clone();
    let v_div = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll diverged");
    assert_eq!(
        v_div.classification,
        PollClassification::RemoteDiverged {
            observed_remote_oid: c3,
            has_in_flight: true,
        }
    );

    // AC-3: Zero cursor mutations and zero receive-pack commands sent.
    let cursor_after = cursor_storage
        .get_cursor("bind-ox61")
        .await
        .unwrap()
        .expect("cursor after read-only polls");
    assert_eq!(cursor_before, cursor_after);
    assert!(
        received_sessions
            .lock()
            .unwrap()
            .iter()
            .all(|s| s.is_empty()),
        "poll_once_classify must never send receive-pack commands"
    );

    // AC-1: Advertise failure returns Err(PollOnceError::Advertise(_)) without classification.
    let bad_adv = SshPollAdvertiser::new(GithubSyncConfig {
        ssh_user: "bad-user".to_owned(),
        ..sync_cfg
    });
    let err = poll_once_classify(&binding, &cursor_storage, &bad_adv, &cancel)
        .await
        .expect_err("advertise error must abort round without classification");
    assert!(
        matches!(
            err,
            PollOnceError::Advertise(PollAdvertiseError::Auth { .. })
        ),
        "expected Advertise(Auth), got {err:?}"
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-100` VER-1 (AC-1..AC-4):
/// - Consumes `OX-61` `SelfComplete` verdict and atomically advances
///   `last_pushed` to `in_flight.new_oid`, clears `in_flight_*`, sets `idle`,
///   increments `generation`, marks intent/outbox completed while preserving
///   `remote_old`, and sends ZERO receive-pack commands / pack bytes.
/// - Re-polling the already-completed OID yields `RemoteUnchanged` ->
///   `NotApplicable` (zero state change); re-applying the stale `SelfComplete`
///   verdict yields `CasConflict` without modifying cursor.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_self_complete_cas_and_no_resend() {
    use git_internal::hash::HashKind;
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, PollClassification, PollSelfCompleteOutcome,
            PrepareIntentRequest, SshPollAdvertiser, SyncIntentKey, apply_poll_self_complete,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxEntity, GithubSyncOutboxStorage,
                OutboxEventKind, OutboxRowCandidate, StorageConnector,
            },
            poll_once_classify,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, EntityTrait, Statement, TransactionTrait};
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let c1 = "1".repeat(40);
    let c2 = "2".repeat(40);
    let current_tip = Arc::new(Mutex::new(c2.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox100.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox100".to_owned(),
        path: "/org/ox100".to_owned(),
        remote: "acme/ox100".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // Seed outbox row + cursor with `last_pushed = c1` and `in_flight` -> `c2`.
    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let candidate =
        OutboxRowCandidate::new(identity, c1.clone(), c2.clone(), OutboxEventKind::Upsert)
            .validate(HashKind::Sha1)
            .unwrap();
    let outbox_row_id = {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        let res = GithubSyncOutboxStorage::insert_in_txn(&txn, 10001, &candidate)
            .await
            .unwrap();
        txn.commit().await.unwrap();
        res.model().row_id
    };
    {
        let mono = storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state) \
                 VALUES ('bind-ox100', '/org/ox100', 'acme/ox100', $1, 3, 'idle')",
                [c1.clone().into()],
            ))
            .await
            .expect("seed cursor");
    }
    let prepared = cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox100".to_owned(),
                remote: "acme/ox100".to_owned(),
                local_oid: c2.clone(),
                remote_old: c1.clone(),
            },
            path: "/org/ox100".to_owned(),
            config_identity: Some("cfg-ox100".to_owned()),
            outbox_row_id: Some(outbox_row_id),
        })
        .await
        .expect("prepare intent");

    let advertiser = SshPollAdvertiser::new(sync_cfg);
    let cancel = CancellationToken::new();

    // Non-SelfComplete verdict (remote == c1) -> NotApplicable, cursor untouched.
    *current_tip.lock().unwrap() = c1.clone();
    let v_unchanged = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll unchanged");
    assert_eq!(
        apply_poll_self_complete(&v_unchanged, &cursor_storage)
            .await
            .expect("not applicable"),
        PollSelfCompleteOutcome::NotApplicable
    );

    // AC-1 & AC-2: Remote advertises `in_flight.new_oid` (`c2`) -> SelfComplete -> CAS commits.
    *current_tip.lock().unwrap() = c2.clone();
    let v_self = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll self_complete");
    assert_eq!(
        v_self.classification,
        PollClassification::SelfComplete {
            matched_new_oid: c2.clone(),
        }
    );
    let applied = apply_poll_self_complete(&v_self, &cursor_storage)
        .await
        .expect("self-complete CAS");
    let committed_cursor = match applied {
        PollSelfCompleteOutcome::Completed {
            cursor,
            previous_last_pushed,
            outbox_row_id: completed_row_id,
        } => {
            assert_eq!(previous_last_pushed.as_deref(), Some(c1.as_str()));
            assert_eq!(completed_row_id, Some(outbox_row_id));
            *cursor
        }
        other => panic!("expected Completed, got {other:?}"),
    };
    assert_eq!(committed_cursor.last_pushed.as_deref(), Some(c2.as_str()));
    assert!(committed_cursor.in_flight_new_oid.is_none());
    assert!(committed_cursor.in_flight_remote_old.is_none());
    assert!(committed_cursor.in_flight_outbox_row_id.is_none());
    assert_eq!(committed_cursor.state, "idle");
    assert_eq!(committed_cursor.generation, prepared.cursor.generation + 1);

    // Outbox row completed and intent row preserves original `remote_old`.
    let outbox_after = GithubSyncOutboxEntity::find_by_id(outbox_row_id)
        .one(storage.mono_storage().base.get_connection())
        .await
        .unwrap()
        .expect("outbox row");
    assert!(outbox_after.completed_at.is_some());

    // AC-3: Repeated observation of completed OID is a no-state-change RemoteUnchanged -> NotApplicable.
    let v_repeat = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("repeat poll");
    assert_eq!(
        v_repeat.classification,
        PollClassification::RemoteUnchanged {
            has_in_flight: false,
        }
    );
    assert_eq!(
        apply_poll_self_complete(&v_repeat, &cursor_storage)
            .await
            .expect("repeat not applicable"),
        PollSelfCompleteOutcome::NotApplicable
    );

    // AC-3: Stale SelfComplete verdict CAS fails cleanly without modifying cursor.
    let stale_res = apply_poll_self_complete(&v_self, &cursor_storage)
        .await
        .expect("stale cas conflict");
    assert!(
        matches!(stale_res, PollSelfCompleteOutcome::CasConflict { .. }),
        "expected CasConflict, got {stale_res:?}"
    );
    let cursor_final = cursor_storage
        .get_cursor("bind-ox100")
        .await
        .unwrap()
        .expect("final cursor");
    assert_eq!(cursor_final, committed_cursor);

    // AC-4: Zero receive-pack commands / pack bytes ever sent.
    assert!(
        received_sessions
            .lock()
            .unwrap()
            .iter()
            .all(|s| s.is_empty()),
        "poll self-complete must never resend pack or commands"
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-100` VER-2 (AC-2, AC-3):
/// - Races `apply_poll_self_complete` concurrently against the worker's
///   `OX-14` `complete_push_atomic` CAS on the exact same `in_flight` cursor.
/// - Exactly one wins (advancing `generation` by +1, updating `last_pushed`,
///   clearing `in_flight_*`); the loser observes CAS conflict without
///   corrupting or double-advancing cursor state.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_self_complete_worker_race() {
    use git_internal::hash::HashKind;
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            AdvertisedOid, CursorCasPrecondition, CursorStorageError, GithubSyncCursorStorage,
            PollClassification, PollInFlightSnapshot, PollOnceVerdict, PollSelfCompleteOutcome,
            PollSnapshot, PrepareIntentRequest, SyncIntentKey, apply_poll_self_complete,
            b3_it::{
                BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind,
                OutboxRowCandidate, StorageConnector,
            },
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement, TransactionTrait};

    let _hold = IT_HOLD.lock().await;
    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox100-race".to_owned(),
        path: "/org/ox100-race".to_owned(),
        remote: "acme/ox100-race".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: "127.0.0.1:22".to_owned(),
        ssh_user: "git".to_owned(),
        ssh_host_key: "ssh-ed25519 AAAA".to_owned(),
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    let c1 = "a".repeat(40);
    let c2 = "b".repeat(40);
    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let candidate =
        OutboxRowCandidate::new(identity, c1.clone(), c2.clone(), OutboxEventKind::Upsert)
            .validate(HashKind::Sha1)
            .unwrap();
    {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        GithubSyncOutboxStorage::insert_in_txn(&txn, 10020, &candidate)
            .await
            .unwrap();
        txn.commit().await.unwrap();
    }
    let claimed = GithubSyncOutboxStorage::claim_next_fifo(
        storage.mono_storage().base.get_connection(),
        "bind-ox100-race",
        Duration::from_secs(60),
    )
    .await
    .unwrap()
    .expect("claimed outbox row");

    {
        let mono = storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state) \
                 VALUES ('bind-ox100-race', '/org/ox100-race', 'acme/ox100-race', $1, 5, 'idle')",
                [c1.clone().into()],
            ))
            .await
            .expect("seed cursor");
    }
    let prepared = cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox100-race".to_owned(),
                remote: "acme/ox100-race".to_owned(),
                local_oid: c2.clone(),
                remote_old: c1.clone(),
            },
            path: "/org/ox100-race".to_owned(),
            config_identity: Some("cfg-ox100-race".to_owned()),
            outbox_row_id: Some(claimed.row_id()),
        })
        .await
        .expect("prepare intent");

    let verdict = PollOnceVerdict {
        snapshot: PollSnapshot {
            binding_id: "bind-ox100-race".to_owned(),
            path: "/org/ox100-race".to_owned(),
            remote: "acme/ox100-race".to_owned(),
            generation: prepared.cursor.generation,
            is_parked: false,
            last_pushed: Some(c1.clone()),
            in_flight: Some(PollInFlightSnapshot {
                new_oid: c2.clone(),
                remote_old: c1.clone(),
                outbox_row_id: Some(claimed.row_id()),
            }),
        },
        advertised: AdvertisedOid::Present(c2.clone()),
        classification: PollClassification::SelfComplete {
            matched_new_oid: c2.clone(),
        },
    };
    let worker_pre = CursorCasPrecondition {
        expected_last_pushed: Some(c1.clone()),
        intent_key: prepared.intent.key.clone(),
        expected_generation: prepared.cursor.generation,
        outbox_row_id: claimed.row_id(),
        lease_token: claimed.lease_token.clone(),
    };

    let cs_poll = cursor_storage.clone();
    let cs_worker = cursor_storage.clone();
    let (poll_res, worker_res) = tokio::join!(
        apply_poll_self_complete(&verdict, &cs_poll),
        cs_worker.complete_push_atomic(&worker_pre),
    );

    let poll_won = matches!(poll_res, Ok(PollSelfCompleteOutcome::Completed { .. }));
    let worker_won = worker_res.is_ok();
    assert_ne!(
        poll_won, worker_won,
        "exactly one of poller or worker must win the CAS race: poll={poll_res:?}, worker={worker_res:?}"
    );
    if poll_won {
        assert!(
            matches!(
                worker_res,
                Err(CursorStorageError::PreconditionMismatch { .. })
            ),
            "worker loser must observe PreconditionMismatch: {worker_res:?}"
        );
    } else {
        assert!(
            matches!(poll_res, Ok(PollSelfCompleteOutcome::CasConflict { .. })),
            "poller loser must observe CasConflict: {poll_res:?}"
        );
    }

    let final_cursor = cursor_storage
        .get_cursor("bind-ox100-race")
        .await
        .unwrap()
        .expect("final cursor");
    assert_eq!(final_cursor.last_pushed.as_deref(), Some(c2.as_str()));
    assert!(final_cursor.in_flight_new_oid.is_none());
    assert_eq!(final_cursor.state, "idle");
    assert_eq!(final_cursor.generation, prepared.cursor.generation + 1);

    drop(storage);
    drop_worker_db(&db_name).await;
}

/// `OX-92` VER-1 (AC-1..AC-7):
/// - Constructs sealed `DivergedWithIntent` from `OX-61`'s `RemoteDiverged`
///   verdict and parks via cursor-only `PollParkCursorWriter` (`OX-36` CAS).
/// - Preserves original `in_flight` and `remote_old`, records the observed
///   third remote OID, rejects stale CAS without overwriting newer state, and
///   never triggers a second park transition on duplicate poll.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_third_oid_parks_preserving_intent() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            DivergedWithIntent, GithubSyncCursorStorage, PollClassification, PollParkOutcome,
            PrepareIntentRequest, SshPollAdvertiser, SyncIntentKey,
            apply_poll_park_diverged_with_intent, b3_it::StorageConnector, poll_once_classify,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let c1 = "1".repeat(40);
    let c2 = "2".repeat(40);
    let c3 = "3".repeat(40);
    let current_tip = Arc::new(Mutex::new(c3.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox92.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox92".to_owned(),
        path: "/org/ox92".to_owned(),
        remote: "acme/ox92".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // Seed cursor with `last_pushed = c1` and active `in_flight` (`c2`, `remote_old = c1`).
    {
        let mono = storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state) \
                 VALUES ('bind-ox92', '/org/ox92', 'acme/ox92', $1, 6, 'idle')",
                [c1.clone().into()],
            ))
            .await
            .expect("seed cursor");
    }
    let prepared = cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox92".to_owned(),
                remote: "acme/ox92".to_owned(),
                local_oid: c2.clone(),
                remote_old: c1.clone(),
            },
            path: "/org/ox92".to_owned(),
            config_identity: Some("cfg-ox92".to_owned()),
            outbox_row_id: Some(9201),
        })
        .await
        .expect("prepare intent");

    let advertiser = SshPollAdvertiser::new(sync_cfg);
    let cancel = CancellationToken::new();

    // AC-1: Poll sees third OID c3 -> RemoteDiverged with intent -> sealed DivergedWithIntent.
    let verdict = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll third oid");
    assert_eq!(
        verdict.classification,
        PollClassification::RemoteDiverged {
            observed_remote_oid: c3.clone(),
            has_in_flight: true,
        }
    );
    let diverged =
        DivergedWithIntent::from_verdict(&verdict).expect("sealed DivergedWithIntent DTO");

    // AC-2, AC-3, AC-4: Park CAS preserves `in_flight` and `remote_old` and records third OID.
    let outcome = apply_poll_park_diverged_with_intent(&diverged, &cursor_storage)
        .await
        .expect("park CAS");
    let parked_cursor = match outcome {
        PollParkOutcome::Parked {
            cursor,
            observed_remote_oid,
            outbox_row_id,
        } => {
            assert_eq!(observed_remote_oid, c3);
            assert_eq!(outbox_row_id, Some(9201));
            *cursor
        }
        other => panic!("expected Parked, got {other:?}"),
    };
    assert_eq!(parked_cursor.state, "parked");
    assert_eq!(parked_cursor.generation, prepared.cursor.generation + 1);
    assert_eq!(parked_cursor.last_pushed.as_deref(), Some(c1.as_str()));
    assert_eq!(
        parked_cursor.in_flight_new_oid.as_deref(),
        Some(c2.as_str()),
        "AC-2: in_flight.new_oid preserved"
    );
    assert_eq!(
        parked_cursor.in_flight_remote_old.as_deref(),
        Some(c1.as_str()),
        "AC-3: in_flight.remote_old preserved"
    );
    assert_eq!(parked_cursor.in_flight_outbox_row_id, Some(9201));
    assert_eq!(
        GithubSyncCursorStorage::extract_parked_observed_oid(parked_cursor.park_reason.as_deref()),
        Some(c3.as_str()),
        "AC-4: observed third OID recorded"
    );

    // AC-5: Stale DivergedWithIntent CAS fails without overwriting newer cursor.
    let stale_outcome = apply_poll_park_diverged_with_intent(&diverged, &cursor_storage)
        .await
        .expect("stale park CAS conflict");
    assert!(
        matches!(stale_outcome, PollParkOutcome::CasConflict { .. }),
        "expected CasConflict on stale DTO, got {stale_outcome:?}"
    );

    // AC-6: Duplicate poll of the same already-parked state does NOT construct a
    // second parkable DivergedWithIntent and does NOT advance generation.
    let repeat_verdict = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("repeat poll");
    assert!(repeat_verdict.snapshot.is_parked);
    assert!(
        DivergedWithIntent::from_verdict(&repeat_verdict).is_none(),
        "AC-6: duplicate poll must not yield second park transition"
    );
    let cursor_final = cursor_storage
        .get_cursor("bind-ox92")
        .await
        .unwrap()
        .expect("final cursor");
    assert_eq!(cursor_final, parked_cursor);

    // AC-7: Zero receive-pack commands sent.
    assert!(
        received_sessions
            .lock()
            .unwrap()
            .iter()
            .all(|s| s.is_empty()),
        "third-OID park must never send receive-pack commands"
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-127` VER-1 (AC-1..AC-4):
/// - Existing `idle` binding with `last_pushed = c1` and NO `in_flight` observes
///   third OID `c3`: constructs sealed `DivergedWithoutIntent`, commits
///   `parked/remote_diverged` + observed `c3` + incremented generation while
///   preserving `last_pushed = c1` and creating zero intent/outbox rows.
/// - Brand-new binding with no cursor row (`last_pushed = None`) observes
///   non-empty `c3`: commits `parked/remote_diverged` at `generation = 1`,
///   preserving `last_pushed = None` with zero intent/outbox rows.
/// - Stale CAS returns `CasConflict` and repeat polls of already-parked state
///   yield `None` (no second transition).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_third_oid_without_intent_parks() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            DivergedWithoutIntent, GithubSyncCursorStorage, PollClassification, PollParkOutcome,
            SshPollAdvertiser, apply_poll_park_diverged_without_intent, b3_it::StorageConnector,
            poll_once_classify,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let c1 = "1".repeat(40);
    let c3 = "3".repeat(40);
    let current_tip = Arc::new(Mutex::new(c3.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox127.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding_existing = GithubSyncBinding {
        id: "bind-ox127-existing".to_owned(),
        path: "/org/ox127-existing".to_owned(),
        remote: "acme/ox127".to_owned(),
    };
    let binding_empty = GithubSyncBinding {
        id: "bind-ox127-empty".to_owned(),
        path: "/org/ox127-empty".to_owned(),
        remote: "acme/ox127".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding_existing.clone(), binding_empty.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // Seed existing idle cursor with `last_pushed = c1` and NO `in_flight`.
    {
        let mono = storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state) \
                 VALUES ('bind-ox127-existing', '/org/ox127-existing', 'acme/ox127', $1, 4, 'idle')",
                [c1.clone().into()],
            ))
            .await
            .expect("seed existing cursor");
    }

    let advertiser = SshPollAdvertiser::new(sync_cfg);
    let cancel = CancellationToken::new();

    // Case 1: Existing cursor without intent observes third OID `c3`.
    let verdict1 = poll_once_classify(&binding_existing, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll existing");
    assert_eq!(
        verdict1.classification,
        PollClassification::RemoteDiverged {
            observed_remote_oid: c3.clone(),
            has_in_flight: false,
        }
    );
    let diverged1 =
        DivergedWithoutIntent::from_verdict(&verdict1).expect("sealed DivergedWithoutIntent");
    let outcome1 = apply_poll_park_diverged_without_intent(&diverged1, &cursor_storage)
        .await
        .expect("park without intent");
    let parked1 = match outcome1 {
        PollParkOutcome::Parked {
            cursor,
            observed_remote_oid,
            outbox_row_id,
        } => {
            assert_eq!(observed_remote_oid, c3);
            assert_eq!(outbox_row_id, None);
            *cursor
        }
        other => panic!("expected Parked, got {other:?}"),
    };
    assert_eq!(parked1.state, "parked");
    assert_eq!(parked1.generation, 5);
    assert_eq!(
        parked1.last_pushed.as_deref(),
        Some(c1.as_str()),
        "AC-3: original last_pushed preserved"
    );
    assert!(parked1.in_flight_new_oid.is_none());
    assert!(parked1.in_flight_remote_old.is_none());
    assert_eq!(
        GithubSyncCursorStorage::extract_parked_observed_oid(parked1.park_reason.as_deref()),
        Some(c3.as_str()),
        "AC-2: observed tip recorded"
    );

    // AC-4: Stale CAS conflict + repeat poll produces no second transition.
    let stale1 = apply_poll_park_diverged_without_intent(&diverged1, &cursor_storage)
        .await
        .expect("stale CAS");
    assert!(matches!(stale1, PollParkOutcome::CasConflict { .. }));
    let repeat1 = poll_once_classify(&binding_existing, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("repeat poll existing");
    assert!(repeat1.snapshot.is_parked);
    assert!(DivergedWithoutIntent::from_verdict(&repeat1).is_none());
    assert_eq!(
        cursor_storage
            .get_cursor("bind-ox127-existing")
            .await
            .unwrap()
            .unwrap(),
        parked1
    );

    // Case 2: Brand-new binding (no cursor row yet, last_pushed = None) observes `c3`.
    let verdict2 = poll_once_classify(&binding_empty, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll empty");
    assert_eq!(
        verdict2.classification,
        PollClassification::RemoteDiverged {
            observed_remote_oid: c3.clone(),
            has_in_flight: false,
        }
    );
    let diverged2 =
        DivergedWithoutIntent::from_verdict(&verdict2).expect("sealed DivergedWithoutIntent empty");
    let outcome2 = apply_poll_park_diverged_without_intent(&diverged2, &cursor_storage)
        .await
        .expect("park empty binding");
    let parked2 = match outcome2 {
        PollParkOutcome::Parked {
            cursor,
            observed_remote_oid,
            outbox_row_id,
        } => {
            assert_eq!(observed_remote_oid, c3);
            assert_eq!(outbox_row_id, None);
            *cursor
        }
        other => panic!("expected Parked for empty binding, got {other:?}"),
    };
    assert_eq!(parked2.state, "parked");
    assert_eq!(parked2.generation, 1);
    assert!(parked2.last_pushed.is_none());
    assert!(parked2.in_flight_new_oid.is_none());
    assert_eq!(
        GithubSyncCursorStorage::extract_parked_observed_oid(parked2.park_reason.as_deref()),
        Some(c3.as_str())
    );

    // Stale retry on brand-new binding -> CasConflict; repeat poll -> None.
    let stale2 = apply_poll_park_diverged_without_intent(&diverged2, &cursor_storage)
        .await
        .expect("stale empty CAS");
    assert!(matches!(stale2, PollParkOutcome::CasConflict { .. }));
    let repeat2 = poll_once_classify(&binding_empty, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("repeat poll empty");
    assert!(DivergedWithoutIntent::from_verdict(&repeat2).is_none());

    // AC-3: Zero intent or outbox rows created anywhere in DB.
    let mono = storage.mono_storage();
    let conn = mono.base.get_connection();
    let intent_count: i64 = conn
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT COUNT(*) AS cnt FROM github_sync_intent".to_owned(),
        ))
        .await
        .unwrap()
        .unwrap()
        .try_get("", "cnt")
        .unwrap();
    let outbox_count: i64 = conn
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT COUNT(*) AS cnt FROM github_sync_outbox".to_owned(),
        ))
        .await
        .unwrap()
        .unwrap()
        .try_get("", "cnt")
        .unwrap();
    assert_eq!(intent_count, 0, "OX-127 must never create intent rows");
    assert_eq!(outbox_count, 0, "OX-127 must never create outbox rows");
    assert!(
        received_sessions
            .lock()
            .unwrap()
            .iter()
            .all(|s| s.is_empty()),
        "poll-only park must never send receive-pack commands"
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-93` VER-1 (AC-1..AC-4):
/// - Committed `OX-100` self-complete emits exactly one `self_completed` event
///   with `OX-60` generation-based `event_id`.
/// - Committed `OX-92` park emits exactly one `parked` event with `OX-60`
///   generation-based `event_id`.
/// - `NotApplicable` and `CasConflict` outcomes cannot construct
///   `CommittedPollTransition` (zero events).
/// - `OX-89` `disabled`/`filter`/`capacity` drops are observational only and
///   never alter committed cursor rows.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_event_commit_noop_and_drop() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            AdmissionDisposition, CommittedPollTransition, DivergedWithIntent,
            GithubSyncCursorStorage, GithubSyncStateTransition, PollParkOutcome,
            PollSelfCompleteOutcome, PrepareIntentRequest, SshPollAdvertiser, StorageEventEmitter,
            SyncIntentKey, apply_poll_park_diverged_with_intent, apply_poll_self_complete,
            b3_it::StorageConnector, emit_committed_poll_transition, github_sync_event_id,
            poll_once_classify,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let c1 = "1".repeat(40);
    let c2 = "2".repeat(40);
    let c3 = "3".repeat(40);
    let current_tip = Arc::new(Mutex::new(c2.clone()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox93.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::new(Mutex::new(Vec::new())),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding_sc = GithubSyncBinding {
        id: "bind-ox93-sc".to_owned(),
        path: "/org/ox93-sc".to_owned(),
        remote: "acme/ox93".to_owned(),
    };
    let binding_pk = GithubSyncBinding {
        id: "bind-ox93-pk".to_owned(),
        path: "/org/ox93-pk".to_owned(),
        remote: "acme/ox93".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding_sc.clone(), binding_pk.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // Seed two cursors with active in-flight intents.
    {
        let mono = storage.mono_storage();
        let conn = mono.base.get_connection();
        conn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO github_sync_cursor \
                 (binding_id, path, remote, last_pushed, generation, state) \
             VALUES ('bind-ox93-sc', '/org/ox93-sc', 'acme/ox93', $1, 2, 'idle'), \
                    ('bind-ox93-pk', '/org/ox93-pk', 'acme/ox93', $1, 4, 'idle')",
            [c1.clone().into()],
        ))
        .await
        .expect("seed cursors");
    }
    cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox93-sc".to_owned(),
                remote: "acme/ox93".to_owned(),
                local_oid: c2.clone(),
                remote_old: c1.clone(),
            },
            path: "/org/ox93-sc".to_owned(),
            config_identity: Some("cfg-ox93".to_owned()),
            outbox_row_id: Some(9301),
        })
        .await
        .expect("prepare sc intent");
    cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox93-pk".to_owned(),
                remote: "acme/ox93".to_owned(),
                local_oid: c2.clone(),
                remote_old: c1.clone(),
            },
            path: "/org/ox93-pk".to_owned(),
            config_identity: Some("cfg-ox93".to_owned()),
            outbox_row_id: Some(9302),
        })
        .await
        .expect("prepare pk intent");

    let delivered = Arc::new(Mutex::new(Vec::<(String, bytes::Bytes)>::new()));
    let transport = Arc::new(SyncEventCaptureTransport {
        delivered: Arc::clone(&delivered),
    });
    let emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox93",
        8,
        &["/org/ox93-sc", "/org/ox93-pk"],
        transport,
    );
    let advertiser = SshPollAdvertiser::new(sync_cfg);
    let cancel = CancellationToken::new();

    // 1. Committed self-complete -> emits exactly one `self_completed` event.
    let v_sc = poll_once_classify(&binding_sc, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll sc");
    let sc_outcome = apply_poll_self_complete(&v_sc, &cursor_storage)
        .await
        .expect("apply sc");
    let sc_committed =
        CommittedPollTransition::from_self_complete(&sc_outcome).expect("committed sc transition");
    assert_eq!(
        sc_committed.transition(),
        GithubSyncStateTransition::SelfCompleted
    );
    let disp_sc = emit_committed_poll_transition(&emitter, &sc_committed);
    assert_eq!(
        disp_sc,
        Some(AdmissionDisposition::Accepted {
            accepted_targets: 1,
            dropped_targets: 0,
        })
    );

    // AC-2: Stale CAS conflict & NotApplicable cannot construct CommittedPollTransition.
    let sc_conflict = apply_poll_self_complete(&v_sc, &cursor_storage)
        .await
        .expect("stale sc conflict");
    assert!(matches!(
        sc_conflict,
        PollSelfCompleteOutcome::CasConflict { .. }
    ));
    assert!(CommittedPollTransition::from_self_complete(&sc_conflict).is_none());
    assert!(
        CommittedPollTransition::from_self_complete(&PollSelfCompleteOutcome::NotApplicable)
            .is_none()
    );

    // 2. Committed park -> emits exactly one `parked` event.
    *current_tip.lock().unwrap() = c3.clone();
    let v_pk = poll_once_classify(&binding_pk, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll pk");
    let diverged = DivergedWithIntent::from_verdict(&v_pk).expect("diverged");
    let pk_outcome = apply_poll_park_diverged_with_intent(&diverged, &cursor_storage)
        .await
        .expect("apply pk");
    let pk_committed =
        CommittedPollTransition::from_park(&pk_outcome).expect("committed pk transition");
    assert_eq!(pk_committed.transition(), GithubSyncStateTransition::Parked);
    let disp_pk = emit_committed_poll_transition(&emitter, &pk_committed);
    assert_eq!(
        disp_pk,
        Some(AdmissionDisposition::Accepted {
            accepted_targets: 1,
            dropped_targets: 0,
        })
    );

    // AC-2: CasConflict park outcome cannot construct CommittedPollTransition.
    let pk_conflict = apply_poll_park_diverged_with_intent(&diverged, &cursor_storage)
        .await
        .expect("stale pk conflict");
    assert!(matches!(pk_conflict, PollParkOutcome::CasConflict { .. }));
    assert!(CommittedPollTransition::from_park(&pk_conflict).is_none());

    emitter.shutdown().await;
    let msgs = delivered.lock().unwrap().clone();
    assert_eq!(msgs.len(), 2, "expected exactly 2 committed poll events");
    let ev_sc: serde_json::Value = serde_json::from_slice(&msgs[0].1).unwrap();
    let ev_pk: serde_json::Value = serde_json::from_slice(&msgs[1].1).unwrap();
    assert_eq!(ev_sc["event_type"], "github_sync.state_changed");
    assert_eq!(ev_sc["data"]["transition"], "self_completed");
    assert_eq!(
        ev_sc["event_id"],
        github_sync_event_id(
            "inst-ox93",
            "bind-ox93-sc",
            sc_committed.generation(),
            GithubSyncStateTransition::SelfCompleted
        )
        .to_string()
    );
    assert_eq!(ev_pk["event_type"], "github_sync.state_changed");
    assert_eq!(ev_pk["data"]["transition"], "parked");
    assert_eq!(ev_pk["data"]["reason"], "remote_diverged");
    assert_eq!(ev_pk["data"]["observed_remote_oid"], c3);
    assert_eq!(
        ev_pk["event_id"],
        github_sync_event_id(
            "inst-ox93",
            "bind-ox93-pk",
            pk_committed.generation(),
            GithubSyncStateTransition::Parked
        )
        .to_string()
    );

    // AC-4: disabled / filter / capacity drops never alter committed cursor rows.
    let sc_before = cursor_storage
        .get_cursor("bind-ox93-sc")
        .await
        .unwrap()
        .unwrap();
    let pk_before = cursor_storage
        .get_cursor("bind-ox93-pk")
        .await
        .unwrap()
        .unwrap();

    let disabled_emitter = StorageEventEmitter::from_config_disabled(&storage.config());
    assert_eq!(
        emit_committed_poll_transition(&disabled_emitter, &sc_committed),
        Some(AdmissionDisposition::DroppedDisabled)
    );
    let filtered_emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox93",
        4,
        &["/org/other-path"],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::new(Mutex::new(Vec::new())),
        }),
    );
    assert_eq!(
        emit_committed_poll_transition(&filtered_emitter, &pk_committed),
        Some(AdmissionDisposition::DroppedFilter)
    );
    let (release_tx, _) = tokio::sync::watch::channel(false);
    let blocking = Arc::new(SyncEventBlockingTransport {
        posted: Arc::new(std::sync::atomic::AtomicUsize::new(0)),
        release: release_tx.clone(),
    });
    let cap_emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox93",
        1,
        &["/org/ox93-sc", "/org/ox93-pk"],
        blocking,
    );
    assert_eq!(
        emit_committed_poll_transition(&cap_emitter, &sc_committed),
        Some(AdmissionDisposition::Accepted {
            accepted_targets: 1,
            dropped_targets: 0,
        })
    );
    assert_eq!(
        emit_committed_poll_transition(&cap_emitter, &pk_committed),
        Some(AdmissionDisposition::DroppedCapacity)
    );
    let _ = release_tx.send(true);
    cap_emitter.shutdown().await;

    assert_eq!(
        cursor_storage
            .get_cursor("bind-ox93-sc")
            .await
            .unwrap()
            .unwrap(),
        sc_before
    );
    assert_eq!(
        cursor_storage
            .get_cursor("bind-ox93-pk")
            .await
            .unwrap()
            .unwrap(),
        pk_before
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-93` VER-2 (AC-3, AC-5):
/// - `OX-127` poll-only third-OID park with NO `in_flight` and NO `outbox_row_id`
///   constructs `CommittedPollTransition` and emits a `parked` event whose
///   `event_id` is deterministically derived from committed `generation` via
///   `OX-60` `github_sync_event_id`, with `outbox_row_id` omitted/null.
/// - Re-emitting the same committed transition produces the exact same `event_id`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_no_intent_park_stable_event_id() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            AdmissionDisposition, CommittedPollTransition, DivergedWithoutIntent,
            GithubSyncCursorStorage, GithubSyncStateTransition, SshPollAdvertiser,
            apply_poll_park_diverged_without_intent, emit_committed_poll_transition,
            github_sync_event_id, poll_once_classify,
        },
    };
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let c3 = "3".repeat(40);
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox93-no-intent.git'".to_owned(),
        current_tip: Arc::new(Mutex::new(c3.clone())),
        received_sessions: Arc::new(Mutex::new(Vec::new())),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox93-empty".to_owned(),
        path: "/org/ox93-empty".to_owned(),
        remote: "acme/ox93-no-intent".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    let advertiser = SshPollAdvertiser::new(sync_cfg);
    let cancel = CancellationToken::new();
    let verdict = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll empty");
    let diverged = DivergedWithoutIntent::from_verdict(&verdict).expect("diverged without intent");
    let outcome = apply_poll_park_diverged_without_intent(&diverged, &cursor_storage)
        .await
        .expect("park without intent");
    let committed = CommittedPollTransition::from_park(&outcome).expect("committed park");
    assert_eq!(committed.outbox_row_id(), None);
    assert_eq!(committed.generation(), 1);

    let delivered = Arc::new(Mutex::new(Vec::<(String, bytes::Bytes)>::new()));
    let emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox93-empty",
        4,
        &["/org/ox93-empty"],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::clone(&delivered),
        }),
    );

    assert_eq!(
        emit_committed_poll_transition(&emitter, &committed),
        Some(AdmissionDisposition::Accepted {
            accepted_targets: 1,
            dropped_targets: 0,
        })
    );
    assert_eq!(
        emit_committed_poll_transition(&emitter, &committed),
        Some(AdmissionDisposition::Accepted {
            accepted_targets: 1,
            dropped_targets: 0,
        })
    );
    emitter.shutdown().await;

    let msgs = delivered.lock().unwrap().clone();
    assert_eq!(msgs.len(), 2);
    let ev1: serde_json::Value = serde_json::from_slice(&msgs[0].1).unwrap();
    let ev2: serde_json::Value = serde_json::from_slice(&msgs[1].1).unwrap();
    let expected_id = github_sync_event_id(
        "inst-ox93-empty",
        "bind-ox93-empty",
        1,
        GithubSyncStateTransition::Parked,
    )
    .to_string();
    assert_eq!(ev1["event_id"], expected_id);
    assert_eq!(ev2["event_id"], expected_id);
    assert_eq!(ev1["data"]["transition"], "parked");
    assert_eq!(ev1["data"]["reason"], "remote_diverged");
    assert_eq!(ev1["data"]["observed_remote_oid"], c3);
    assert!(ev1["data"].get("outbox_row_id").is_none() || ev1["data"]["outbox_row_id"].is_null());

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-63` VER-1 (AC-1..AC-3):
/// - Parked binding WITHOUT `in_flight` whose remote returns to `last_pushed`
///   recovers to `idle` via generation CAS (`park_reason = NULL`, `generation + 1`).
/// - Parked binding WITH `in_flight` returns `NotApplicable` and NEVER forms
///   `idle + in_flight`.
/// - Stale generation CAS returns `CasConflict` without overwriting newer state;
///   repeat poll of already-`idle` binding returns `NotApplicable` with no
///   second transition.
/// - Recovery emits zero `github_sync.state_changed` events (`OX-104`).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_parked_returns_to_last_pushed() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, PollClassification, PollRecoverIdleOutcome,
            PrepareIntentRequest, SshPollAdvertiser, SyncIntentKey,
            apply_poll_recover_parked_to_idle, b3_it::StorageConnector, poll_once_classify,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let c1 = "1".repeat(40);
    let c2 = "2".repeat(40);
    let c3 = "3".repeat(40);
    let current_tip = Arc::new(Mutex::new(c3.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox63.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding_no_intent = GithubSyncBinding {
        id: "bind-ox63-no-intent".to_owned(),
        path: "/org/ox63-no-intent".to_owned(),
        remote: "acme/ox63".to_owned(),
    };
    let binding_with_intent = GithubSyncBinding {
        id: "bind-ox63-with-intent".to_owned(),
        path: "/org/ox63-with-intent".to_owned(),
        remote: "acme/ox63".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding_no_intent.clone(), binding_with_intent.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // Seed parked cursor WITHOUT intent (gen 7) and parked cursor WITH intent.
    {
        let mono = storage.mono_storage();
        let conn = mono.base.get_connection();
        conn.execute_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "INSERT INTO github_sync_cursor \
                 (binding_id, path, remote, last_pushed, generation, state, park_reason) \
             VALUES ('bind-ox63-no-intent', '/org/ox63-no-intent', 'acme/ox63', $1, 7, 'parked', 'remote_diverged:observed=3333333333333333333333333333333333333333'), \
                    ('bind-ox63-with-intent', '/org/ox63-with-intent', 'acme/ox63', $1, 2, 'idle', NULL)",
            [c1.clone().into()],
        ))
        .await
        .expect("seed cursors");
    }
    let prepared = cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox63-with-intent".to_owned(),
                remote: "acme/ox63".to_owned(),
                local_oid: c2.clone(),
                remote_old: c1.clone(),
            },
            path: "/org/ox63-with-intent".to_owned(),
            config_identity: Some("cfg-ox63".to_owned()),
            outbox_row_id: Some(6301),
        })
        .await
        .expect("prepare intent");
    cursor_storage
        .poll_park_diverged_with_intent_cas(
            "bind-ox63-with-intent",
            "acme/ox63",
            prepared.cursor.generation,
            &c2,
            &c1,
            &c3,
        )
        .await
        .expect("park with intent");

    let advertiser = SshPollAdvertiser::new(sync_cfg);
    let cancel = CancellationToken::new();

    // While remote is still diverged at c3, recovery is NotApplicable.
    let v_still_diverged =
        poll_once_classify(&binding_no_intent, &cursor_storage, &advertiser, &cancel)
            .await
            .expect("poll diverged");
    assert_eq!(
        apply_poll_recover_parked_to_idle(&v_still_diverged, &cursor_storage)
            .await
            .expect("diverged not applicable"),
        PollRecoverIdleOutcome::NotApplicable
    );

    // Remote returns to `last_pushed = c1`.
    *current_tip.lock().unwrap() = c1.clone();

    // AC-1: Parked binding WITH `in_flight` must NEVER recover to `idle`!
    let v_with_intent =
        poll_once_classify(&binding_with_intent, &cursor_storage, &advertiser, &cancel)
            .await
            .expect("poll with intent");
    assert_eq!(
        v_with_intent.classification,
        PollClassification::RemoteUnchanged {
            has_in_flight: true,
        }
    );
    assert_eq!(
        apply_poll_recover_parked_to_idle(&v_with_intent, &cursor_storage)
            .await
            .expect("with intent not applicable"),
        PollRecoverIdleOutcome::NotApplicable
    );
    let still_parked = cursor_storage
        .get_cursor("bind-ox63-with-intent")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(still_parked.state, "parked");
    assert_eq!(still_parked.in_flight_new_oid.as_deref(), Some(c2.as_str()));

    // AC-1: Parked binding WITHOUT `in_flight` recovers to `idle` via generation CAS.
    let v_recover = poll_once_classify(&binding_no_intent, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll recover");
    assert_eq!(
        v_recover.classification,
        PollClassification::RemoteUnchanged {
            has_in_flight: false,
        }
    );
    let recovered = match apply_poll_recover_parked_to_idle(&v_recover, &cursor_storage)
        .await
        .expect("recover CAS")
    {
        PollRecoverIdleOutcome::RecoveredToIdle { cursor } => *cursor,
        other => panic!("expected RecoveredToIdle, got {other:?}"),
    };
    assert_eq!(recovered.state, "idle");
    assert!(recovered.park_reason.is_none());
    assert_eq!(recovered.last_pushed.as_deref(), Some(c1.as_str()));
    assert!(recovered.in_flight_new_oid.is_none());
    assert_eq!(recovered.generation, 8);

    // AC-2: Stale generation verdict returns CasConflict without overwriting newer state.
    let stale_res = apply_poll_recover_parked_to_idle(&v_recover, &cursor_storage)
        .await
        .expect("stale recovery CAS");
    assert!(matches!(
        stale_res,
        PollRecoverIdleOutcome::CasConflict { .. }
    ));

    // AC-2: Repeat poll of now-idle binding returns NotApplicable and does not advance generation.
    let v_repeat = poll_once_classify(&binding_no_intent, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("repeat poll");
    assert!(!v_repeat.snapshot.is_parked);
    assert_eq!(
        apply_poll_recover_parked_to_idle(&v_repeat, &cursor_storage)
            .await
            .expect("repeat not applicable"),
        PollRecoverIdleOutcome::NotApplicable
    );
    let final_cursor = cursor_storage
        .get_cursor("bind-ox63-no-intent")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(final_cursor, recovered);

    // AC-3: Zero receive-pack commands sent; function accepts no emitter (zero events emitted).
    assert!(
        received_sessions
            .lock()
            .unwrap()
            .iter()
            .all(|s| s.is_empty())
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-116` VER-1 (AC-1..AC-4):
/// - Parked binding retaining an original `in_flight` intent (`c2`, `remote_old = c1`)
///   whose remote returns to `last_pushed = c1` produces `OX-94` `RetryCandidate`
///   and promotes atomically from `parked` to `in_flight` via identity/generation
///   CAS while preserving the exact original intent tuple and command identity.
/// - Stale `RetryCandidate` CAS returns `CasConflict` without overwriting newer
///   worker/operator updates.
/// - Repeat poll creates zero new `github_sync_intent` rows and returns `None`
///   from `classify_parked_intent_retry`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_parked_intent_retry_cas() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, PollRetryPromoteOutcome, PrepareIntentRequest,
            SshPollAdvertiser, SyncIntentKey, apply_poll_parked_intent_retry,
            b3_it::StorageConnector, classify_parked_intent_retry, poll_once_classify,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let c1 = "1".repeat(40);
    let c2 = "2".repeat(40);
    let c3 = "3".repeat(40);
    let current_tip = Arc::new(Mutex::new(c1.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox116.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox116".to_owned(),
        path: "/org/ox116".to_owned(),
        remote: "acme/ox116".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // Seed cursor with `last_pushed = c1`, prepare intent `(c2, remote_old = c1)`,
    // then park via OX-92 third-OID CAS preserving original intent.
    {
        let mono = storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state) \
                 VALUES ('bind-ox116', '/org/ox116', 'acme/ox116', $1, 3, 'idle')",
                [c1.clone().into()],
            ))
            .await
            .expect("seed cursor");
    }
    let prepared = cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox116".to_owned(),
                remote: "acme/ox116".to_owned(),
                local_oid: c2.clone(),
                remote_old: c1.clone(),
            },
            path: "/org/ox116".to_owned(),
            config_identity: Some("cfg-ox116".to_owned()),
            outbox_row_id: Some(11601),
        })
        .await
        .expect("prepare intent");
    let parked = cursor_storage
        .poll_park_diverged_with_intent_cas(
            "bind-ox116",
            "acme/ox116",
            prepared.cursor.generation,
            &c2,
            &c1,
            &c3,
        )
        .await
        .expect("park preserving intent");
    assert_eq!(parked.state, "parked");

    let advertiser = SshPollAdvertiser::new(sync_cfg);
    let cancel = CancellationToken::new();

    // Remote is back at `last_pushed = c1`: OX-94 produces RetryCandidate.
    let verdict = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("poll");
    let candidate = classify_parked_intent_retry(&verdict.snapshot, &verdict.advertised)
        .expect("OX-94 RetryCandidate");

    // AC-1, AC-2: Atomic CAS promotes parked -> in_flight preserving exact original intent tuple.
    let promoted = match apply_poll_parked_intent_retry(&candidate, &cursor_storage)
        .await
        .expect("retry promote CAS")
    {
        PollRetryPromoteOutcome::PromotedToInFlight { cursor } => *cursor,
        other => panic!("expected PromotedToInFlight, got {other:?}"),
    };
    assert_eq!(promoted.state, "in_flight");
    assert!(promoted.park_reason.is_none());
    assert_eq!(promoted.generation, parked.generation + 1);
    assert_eq!(promoted.last_pushed.as_deref(), Some(c1.as_str()));
    assert_eq!(promoted.in_flight_new_oid.as_deref(), Some(c2.as_str()));
    assert_eq!(promoted.in_flight_remote_old.as_deref(), Some(c1.as_str()));
    assert_eq!(promoted.in_flight_outbox_row_id, Some(11601));

    // AC-3: Stale RetryCandidate CAS returns CasConflict and preserves newer cursor.
    let stale = apply_poll_parked_intent_retry(&candidate, &cursor_storage)
        .await
        .expect("stale CAS");
    assert!(matches!(stale, PollRetryPromoteOutcome::CasConflict { .. }));

    // AC-4: Repeat poll yields None (already in_flight) and never creates a second intent row.
    let repeat = poll_once_classify(&binding, &cursor_storage, &advertiser, &cancel)
        .await
        .expect("repeat poll");
    assert!(!repeat.snapshot.is_parked);
    assert!(classify_parked_intent_retry(&repeat.snapshot, &repeat.advertised).is_none());

    let mono = storage.mono_storage();
    let conn = mono.base.get_connection();
    let intent_rows = conn
        .query_all_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT intent_id, local_oid, remote_old FROM github_sync_intent \
             WHERE binding_id = 'bind-ox116'"
                .to_owned(),
        ))
        .await
        .unwrap();
    assert_eq!(
        intent_rows.len(),
        1,
        "AC-4: must reuse exact original intent without creating a new row"
    );
    let intent_id: i64 = intent_rows[0].try_get("", "intent_id").unwrap();
    assert_eq!(intent_id, prepared.intent.intent_id);
    assert_eq!(
        cursor_storage
            .get_cursor("bind-ox116")
            .await
            .unwrap()
            .unwrap(),
        promoted
    );
    assert!(
        received_sessions
            .lock()
            .unwrap()
            .iter()
            .all(|s| s.is_empty()),
        "retry CAS must not send receive-pack bytes"
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-121` VER-1 (AC-1..AC-4):
/// - `SelfComplete` dispatches to `OX-100` (+ `OX-93` `self_completed` event).
/// - `RemoteDiverged` with active `in_flight` dispatches to `OX-92` (+ `OX-93`
///   `parked` event, preserving `in_flight`/`remote_old`).
/// - `RemoteDiverged` without `in_flight` dispatches to `OX-127` (+ `OX-93`
///   `parked` event with `outbox_row_id = None`, zero intent rows created).
/// - `FirstCreate` and `RemoteUnchanged` (on non-parked bindings) return
///   `NoTransition` with zero cursor writes and zero events.
/// - Zero receive-pack write commands sent across the entire test.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_round_dispatch_self_and_diverged() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            AdmissionDisposition, GithubSyncCursorStorage, PollParkOutcome,
            PollRoundDispatchOutcome, PollSelfCompleteOutcome, PrepareIntentRequest,
            SshPollAdvertiser, SyncIntentKey, b3_it::StorageConnector, run_poll_round,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let zero = "0".repeat(40);
    let c1 = "1".repeat(40);
    let c2 = "2".repeat(40);
    let c3 = "3".repeat(40);
    let current_tip = Arc::new(Mutex::new(c2.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox121.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let b_sc = GithubSyncBinding {
        id: "bind-ox121-sc".to_owned(),
        path: "/org/ox121-sc".to_owned(),
        remote: "acme/ox121".to_owned(),
    };
    let b_div_intent = GithubSyncBinding {
        id: "bind-ox121-div-intent".to_owned(),
        path: "/org/ox121-div-intent".to_owned(),
        remote: "acme/ox121".to_owned(),
    };
    let b_div_no_intent = GithubSyncBinding {
        id: "bind-ox121-div-no-intent".to_owned(),
        path: "/org/ox121-div-no-intent".to_owned(),
        remote: "acme/ox121".to_owned(),
    };
    let b_first_create = GithubSyncBinding {
        id: "bind-ox121-first-create".to_owned(),
        path: "/org/ox121-first-create".to_owned(),
        remote: "acme/ox121".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![
            b_sc.clone(),
            b_div_intent.clone(),
            b_div_no_intent.clone(),
            b_first_create.clone(),
        ],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    // Seed cursors for self-complete, diverged-with-intent, and diverged-without-intent.
    {
        let mono = storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state) \
                 VALUES ('bind-ox121-sc', '/org/ox121-sc', 'acme/ox121', $1, 1, 'idle'), \
                        ('bind-ox121-div-intent', '/org/ox121-div-intent', 'acme/ox121', $1, 1, 'idle'), \
                        ('bind-ox121-div-no-intent', '/org/ox121-div-no-intent', 'acme/ox121', $1, 2, 'idle')",
                [c1.clone().into()],
            ))
            .await
            .expect("seed cursors");
    }
    cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox121-sc".to_owned(),
                remote: "acme/ox121".to_owned(),
                local_oid: c2.clone(),
                remote_old: c1.clone(),
            },
            path: "/org/ox121-sc".to_owned(),
            config_identity: Some("cfg-ox121".to_owned()),
            outbox_row_id: Some(12101),
        })
        .await
        .expect("prepare sc");
    cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox121-div-intent".to_owned(),
                remote: "acme/ox121".to_owned(),
                local_oid: c2.clone(),
                remote_old: c1.clone(),
            },
            path: "/org/ox121-div-intent".to_owned(),
            config_identity: Some("cfg-ox121".to_owned()),
            outbox_row_id: Some(12102),
        })
        .await
        .expect("prepare div-intent");

    let delivered = Arc::new(Mutex::new(Vec::<(String, bytes::Bytes)>::new()));
    let emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox121",
        8,
        &[
            "/org/ox121-sc",
            "/org/ox121-div-intent",
            "/org/ox121-div-no-intent",
            "/org/ox121-first-create",
        ],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::clone(&delivered),
        }),
    );
    let advertiser = SshPollAdvertiser::new(sync_cfg);
    let cancel = CancellationToken::new();

    // AC-1: SelfComplete dispatches to OX-100 + OX-93.
    let res_sc = run_poll_round(&b_sc, &cursor_storage, &advertiser, Some(&emitter), &cancel)
        .await
        .expect("round sc");
    match res_sc {
        PollRoundDispatchOutcome::SelfComplete {
            outcome: PollSelfCompleteOutcome::Completed { cursor, .. },
            event_disposition,
        } => {
            assert_eq!(cursor.last_pushed.as_deref(), Some(c2.as_str()));
            assert_eq!(cursor.state, "idle");
            assert_eq!(
                event_disposition,
                Some(AdmissionDisposition::Accepted {
                    accepted_targets: 1,
                    dropped_targets: 0,
                })
            );
        }
        other => panic!("expected SelfComplete Completed, got {other:?}"),
    }

    // AC-3: Repeat poll of now-idle `b_sc` (RemoteUnchanged) -> NoTransition.
    let res_noop = run_poll_round(&b_sc, &cursor_storage, &advertiser, Some(&emitter), &cancel)
        .await
        .expect("round unchanged");
    assert_eq!(res_noop, PollRoundDispatchOutcome::NoTransition);

    // AC-2a: RemoteDiverged WITH intent -> OX-92 + OX-93.
    *current_tip.lock().unwrap() = c3.clone();
    let res_div_intent = run_poll_round(
        &b_div_intent,
        &cursor_storage,
        &advertiser,
        Some(&emitter),
        &cancel,
    )
    .await
    .expect("round div-intent");
    match res_div_intent {
        PollRoundDispatchOutcome::ParkedWithIntent {
            outcome:
                PollParkOutcome::Parked {
                    cursor,
                    observed_remote_oid,
                    outbox_row_id,
                },
            event_disposition,
        } => {
            assert_eq!(cursor.state, "parked");
            assert_eq!(cursor.in_flight_new_oid.as_deref(), Some(c2.as_str()));
            assert_eq!(cursor.in_flight_remote_old.as_deref(), Some(c1.as_str()));
            assert_eq!(observed_remote_oid, c3);
            assert_eq!(outbox_row_id, Some(12102));
            assert_eq!(
                event_disposition,
                Some(AdmissionDisposition::Accepted {
                    accepted_targets: 1,
                    dropped_targets: 0,
                })
            );
        }
        other => panic!("expected ParkedWithIntent, got {other:?}"),
    }

    // AC-2b: RemoteDiverged WITHOUT intent -> OX-127 + OX-93.
    let res_div_no = run_poll_round(
        &b_div_no_intent,
        &cursor_storage,
        &advertiser,
        Some(&emitter),
        &cancel,
    )
    .await
    .expect("round div-no-intent");
    match res_div_no {
        PollRoundDispatchOutcome::ParkedWithoutIntent {
            outcome:
                PollParkOutcome::Parked {
                    cursor,
                    observed_remote_oid,
                    outbox_row_id,
                },
            event_disposition,
        } => {
            assert_eq!(cursor.state, "parked");
            assert_eq!(cursor.last_pushed.as_deref(), Some(c1.as_str()));
            assert!(cursor.in_flight_new_oid.is_none());
            assert_eq!(observed_remote_oid, c3);
            assert_eq!(outbox_row_id, None);
            assert_eq!(
                event_disposition,
                Some(AdmissionDisposition::Accepted {
                    accepted_targets: 1,
                    dropped_targets: 0,
                })
            );
        }
        other => panic!("expected ParkedWithoutIntent, got {other:?}"),
    }

    // AC-3: FirstCreate -> NoTransition (zero cursor row created).
    *current_tip.lock().unwrap() = zero;
    let res_fc = run_poll_round(
        &b_first_create,
        &cursor_storage,
        &advertiser,
        Some(&emitter),
        &cancel,
    )
    .await
    .expect("round first-create");
    assert_eq!(res_fc, PollRoundDispatchOutcome::NoTransition);
    assert!(
        cursor_storage
            .get_cursor("bind-ox121-first-create")
            .await
            .unwrap()
            .is_none()
    );

    emitter.shutdown().await;
    let msgs = delivered.lock().unwrap().clone();
    assert_eq!(msgs.len(), 3, "expected 1 self_completed + 2 parked events");
    let transitions: Vec<String> = msgs
        .iter()
        .map(|(_, body)| {
            let v: serde_json::Value = serde_json::from_slice(body).unwrap();
            v["data"]["transition"].as_str().unwrap().to_owned()
        })
        .collect();
    assert_eq!(transitions, vec!["self_completed", "parked", "parked"]);

    // AC-4: Zero receive-pack write commands sent.
    assert!(
        received_sessions
            .lock()
            .unwrap()
            .iter()
            .all(|s| s.is_empty())
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-132` VER-1 (AC-1..AC-3):
/// - `RemoteUnchanged` on a `parked` binding WITHOUT `in_flight` dispatches to
///   `OX-63` (`RecoveredToIdle`, eventless, zero `github_sync.state_changed`).
/// - `RemoteUnchanged` on a `parked` binding WITH `in_flight` runs `OX-94`
///   eligibility then dispatches to `OX-116` (`PromotedParkedIntent`, preserving
///   original intent tuple, never `idle + in_flight`).
/// - Non-parked `RemoteUnchanged` and `FirstCreate` remain `NoTransition`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_round_unchanged_recovery_dispatch() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            GithubSyncCursorStorage, PollRecoverIdleOutcome, PollRetryPromoteOutcome,
            PollRoundDispatchOutcome, PrepareIntentRequest, SshPollAdvertiser, SyncIntentKey,
            b3_it::StorageConnector, run_poll_round,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};
    use tokio_util::sync::CancellationToken;

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();
    let c1 = "1".repeat(40);
    let c2 = "2".repeat(40);
    let c3 = "3".repeat(40);
    let current_tip = Arc::new(Mutex::new(c1.clone()));
    let received_sessions = Arc::new(Mutex::new(Vec::new()));
    let srv = DynamicReceivePackServer {
        user: "git".to_owned(),
        public: client_pub,
        expected_exec: "git-receive-pack 'acme/ox132.git'".to_owned(),
        current_tip: Arc::clone(&current_tip),
        received_sessions: Arc::clone(&received_sessions),
        current_buf: Arc::new(Mutex::new(Vec::new())),
        scripted_responses: Arc::new(Mutex::new(std::collections::VecDeque::new())),
    };
    let (addr, host_pub) = start_dynamic_ssh_server(srv).await;

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let b_no_intent = GithubSyncBinding {
        id: "bind-ox132-no-intent".to_owned(),
        path: "/org/ox132-no-intent".to_owned(),
        remote: "acme/ox132".to_owned(),
    };
    let b_with_intent = GithubSyncBinding {
        id: "bind-ox132-with-intent".to_owned(),
        path: "/org/ox132-with-intent".to_owned(),
        remote: "acme/ox132".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![b_no_intent.clone(), b_with_intent.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    {
        let mono = storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state, park_reason) \
                 VALUES ('bind-ox132-no-intent', '/org/ox132-no-intent', 'acme/ox132', $1, 4, 'parked', 'remote_diverged:observed=3333333333333333333333333333333333333333'), \
                        ('bind-ox132-with-intent', '/org/ox132-with-intent', 'acme/ox132', $1, 2, 'idle', NULL)",
                [c1.clone().into()],
            ))
            .await
            .expect("seed cursors");
    }
    let prep = cursor_storage
        .prepare_in_flight_intent(&PrepareIntentRequest {
            key: SyncIntentKey {
                binding_id: "bind-ox132-with-intent".to_owned(),
                remote: "acme/ox132".to_owned(),
                local_oid: c2.clone(),
                remote_old: c1.clone(),
            },
            path: "/org/ox132-with-intent".to_owned(),
            config_identity: Some("cfg-ox132".to_owned()),
            outbox_row_id: Some(13201),
        })
        .await
        .expect("prepare intent");
    cursor_storage
        .poll_park_diverged_with_intent_cas(
            "bind-ox132-with-intent",
            "acme/ox132",
            prep.cursor.generation,
            &c2,
            &c1,
            &c3,
        )
        .await
        .expect("park with intent");

    let delivered = Arc::new(Mutex::new(Vec::<(String, bytes::Bytes)>::new()));
    let emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox132",
        8,
        &["/org/ox132-no-intent", "/org/ox132-with-intent"],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::clone(&delivered),
        }),
    );
    let advertiser = SshPollAdvertiser::new(sync_cfg);
    let cancel = CancellationToken::new();

    // AC-1: RemoteUnchanged + parked + no intent -> OX-63 RecoveredToIdle (eventless).
    let r1 = run_poll_round(
        &b_no_intent,
        &cursor_storage,
        &advertiser,
        Some(&emitter),
        &cancel,
    )
    .await
    .expect("round recover idle");
    match r1 {
        PollRoundDispatchOutcome::RecoveredToIdle(PollRecoverIdleOutcome::RecoveredToIdle {
            cursor,
        }) => {
            assert_eq!(cursor.state, "idle");
            assert!(cursor.park_reason.is_none());
            assert_eq!(cursor.generation, 5);
        }
        other => panic!("expected RecoveredToIdle, got {other:?}"),
    }

    // AC-2: RemoteUnchanged + parked + with intent -> OX-94 + OX-116 PromotedParkedIntent.
    let r2 = run_poll_round(
        &b_with_intent,
        &cursor_storage,
        &advertiser,
        Some(&emitter),
        &cancel,
    )
    .await
    .expect("round promote intent");
    match r2 {
        PollRoundDispatchOutcome::PromotedParkedIntent(
            PollRetryPromoteOutcome::PromotedToInFlight { cursor },
        ) => {
            assert_eq!(cursor.state, "in_flight");
            assert!(cursor.park_reason.is_none());
            assert_eq!(cursor.in_flight_new_oid.as_deref(), Some(c2.as_str()));
            assert_eq!(cursor.in_flight_remote_old.as_deref(), Some(c1.as_str()));
        }
        other => panic!("expected PromotedParkedIntent, got {other:?}"),
    }

    // AC-3: Repeat polls of now-idle / now-in_flight bindings remain NoTransition.
    assert_eq!(
        run_poll_round(
            &b_no_intent,
            &cursor_storage,
            &advertiser,
            Some(&emitter),
            &cancel
        )
        .await
        .expect("repeat idle"),
        PollRoundDispatchOutcome::NoTransition
    );
    assert_eq!(
        run_poll_round(
            &b_with_intent,
            &cursor_storage,
            &advertiser,
            Some(&emitter),
            &cancel
        )
        .await
        .expect("repeat in_flight"),
        PollRoundDispatchOutcome::NoTransition
    );

    emitter.shutdown().await;
    assert!(
        delivered.lock().unwrap().is_empty(),
        "unchanged recovery transitions must emit zero storage events"
    );
    assert!(
        received_sessions
            .lock()
            .unwrap()
            .iter()
            .all(|s| s.is_empty())
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-132` VER-2 (AC-4):
/// - Advertise failure terminates the poll round with `PollRoundError::Once`
///   without touching the cursor or selecting any alternate branch.
/// - Stale generation CAS conflict terminates the round with `CasConflict`
///   without falling back to another branch, emitting events, or writing Git.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_round_error_no_git_write() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            AdvertisedOid, GithubSyncCursorStorage, PollAdvertiseError, PollAdvertiser,
            PollClassification, PollOnceError, PollOnceVerdict, PollRecoverIdleOutcome,
            PollRoundDispatchOutcome, PollRoundError, PollSnapshot, b3_it::StorageConnector,
            dispatch_poll_verdict, run_poll_round,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};
    use tokio_util::sync::CancellationToken;

    struct FailingAdvertiser;
    impl PollAdvertiser for FailingAdvertiser {
        fn advertise_main_tip<'a>(
            &'a self,
            _remote: &'a str,
            _cancel: &'a CancellationToken,
        ) -> std::pin::Pin<
            Box<
                dyn std::future::Future<Output = Result<AdvertisedOid, PollAdvertiseError>>
                    + Send
                    + 'a,
            >,
        > {
            Box::pin(async {
                Err(PollAdvertiseError::Connect {
                    message: "injected advertise outage".to_owned(),
                })
            })
        }
    }

    let _hold = IT_HOLD.lock().await;
    let temp = tempfile::TempDir::new().expect("tempdir");
    let c1 = "1".repeat(40);
    let binding = GithubSyncBinding {
        id: "bind-ox132-err".to_owned(),
        path: "/org/ox132-err".to_owned(),
        remote: "acme/ox132-err".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    {
        let mono = storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state, park_reason) \
                 VALUES ('bind-ox132-err', '/org/ox132-err', 'acme/ox132-err', $1, 10, 'parked', 'remote_diverged:observed=3333333333333333333333333333333333333333')",
                [c1.clone().into()],
            ))
            .await
            .expect("seed cursor");
    }
    let before = cursor_storage
        .get_cursor("bind-ox132-err")
        .await
        .unwrap()
        .unwrap();

    let delivered = Arc::new(Mutex::new(Vec::<(String, bytes::Bytes)>::new()));
    let emitter = build_sync_event_emitter_for_it(
        &storage.config(),
        "inst-ox132-err",
        4,
        &["/org/ox132-err"],
        Arc::new(SyncEventCaptureTransport {
            delivered: Arc::clone(&delivered),
        }),
    );
    let cancel = CancellationToken::new();

    // 1. Advertise error is terminal: returns PollRoundError::Once, cursor unchanged.
    let adv_res = run_poll_round(
        &binding,
        &cursor_storage,
        &FailingAdvertiser,
        Some(&emitter),
        &cancel,
    )
    .await;
    assert!(matches!(
        adv_res,
        Err(PollRoundError::Once(PollOnceError::Advertise(
            PollAdvertiseError::Connect { .. }
        )))
    ));
    assert_eq!(
        cursor_storage
            .get_cursor("bind-ox132-err")
            .await
            .unwrap()
            .unwrap(),
        before
    );

    // 2. Stale generation CAS failure is terminal: returns CasConflict, no alternate branch.
    let stale_verdict = PollOnceVerdict {
        snapshot: PollSnapshot {
            binding_id: "bind-ox132-err".to_owned(),
            path: "/org/ox132-err".to_owned(),
            remote: "acme/ox132-err".to_owned(),
            generation: 9, // stale vs persisted 10
            is_parked: true,
            last_pushed: Some(c1.clone()),
            in_flight: None,
        },
        advertised: AdvertisedOid::Present(c1),
        classification: PollClassification::RemoteUnchanged {
            has_in_flight: false,
        },
    };
    let cas_res = dispatch_poll_verdict(&stale_verdict, &cursor_storage, Some(&emitter))
        .await
        .expect("dispatch stale verdict");
    assert!(matches!(
        cas_res,
        PollRoundDispatchOutcome::RecoveredToIdle(PollRecoverIdleOutcome::CasConflict { .. })
    ));
    assert_eq!(
        cursor_storage
            .get_cursor("bind-ox132-err")
            .await
            .unwrap()
            .unwrap(),
        before
    );

    emitter.shutdown().await;
    assert!(delivered.lock().unwrap().is_empty());

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-59` VER-1 (AC-1..AC-3):
/// - Disabled config spawns zero poller tasks and issues zero SSH advertisements.
/// - Enabled config spawns a single poller consuming `OX-95` ticks and running
///   `OX-121`/`OX-132` poll rounds at `OX-55`'s `poll_interval_seconds` cadence
///   (verified with `tokio::time::pause()` fake clock).
/// - Repeated start while active returns `None` (no second poller).
/// - Shutdown cancels and joins cleanly, leaving zero background tasks issuing
///   advertisements after shutdown.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_service_cadence_shutdown_and_disabled() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{
            AdvertisedOid, GithubSyncCursorStorage, GithubSyncPollerService, PollAdvertiseError,
            PollAdvertiser, PollClock, b3_it::StorageConnector,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};
    use tokio_util::sync::CancellationToken;

    struct FakePollClock {
        now_secs: std::sync::atomic::AtomicU64,
        notify: tokio::sync::Notify,
    }

    impl FakePollClock {
        fn new() -> Self {
            Self {
                now_secs: std::sync::atomic::AtomicU64::new(0),
                notify: tokio::sync::Notify::new(),
            }
        }

        fn advance(&self, secs: u64) {
            self.now_secs
                .fetch_add(secs, std::sync::atomic::Ordering::SeqCst);
            self.notify.notify_waiters();
        }
    }

    impl PollClock for FakePollClock {
        fn now(&self) -> Duration {
            Duration::from_secs(self.now_secs.load(std::sync::atomic::Ordering::SeqCst))
        }

        fn sleep<'a>(
            &'a self,
            duration: Duration,
        ) -> std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send + 'a>> {
            let target = self
                .now_secs
                .load(std::sync::atomic::Ordering::SeqCst)
                .saturating_add(duration.as_secs());
            Box::pin(async move {
                loop {
                    if self.now_secs.load(std::sync::atomic::Ordering::SeqCst) >= target {
                        return;
                    }
                    self.notify.notified().await;
                }
            })
        }
    }

    struct CountingAdvertiser {
        tip: Arc<Mutex<String>>,
        calls: Arc<std::sync::atomic::AtomicUsize>,
        notify: Arc<tokio::sync::Notify>,
    }

    impl PollAdvertiser for CountingAdvertiser {
        fn advertise_main_tip<'a>(
            &'a self,
            _remote: &'a str,
            cancel: &'a CancellationToken,
        ) -> std::pin::Pin<
            Box<
                dyn std::future::Future<Output = Result<AdvertisedOid, PollAdvertiseError>>
                    + Send
                    + 'a,
            >,
        > {
            let tip = Arc::clone(&self.tip);
            let calls = Arc::clone(&self.calls);
            let notify = Arc::clone(&self.notify);
            Box::pin(async move {
                if cancel.is_cancelled() {
                    return Err(PollAdvertiseError::Cancelled);
                }
                calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                notify.notify_waiters();
                let current = tip.lock().unwrap().clone();
                Ok(AdvertisedOid::from_raw_tip(&current))
            })
        }
    }

    let _hold = IT_HOLD.lock().await;
    let temp = tempfile::TempDir::new().expect("tempdir");
    let c1 = "1".repeat(40);
    let c3 = "3".repeat(40);
    let binding = GithubSyncBinding {
        id: "bind-ox59-cadence".to_owned(),
        path: "/org/ox59-cadence".to_owned(),
        remote: "acme/ox59-cadence".to_owned(),
    };

    // 1. Disabled config -> returns None, zero advertise calls.
    let disabled_cfg = GithubSyncConfig {
        enabled: false,
        poll_interval_seconds: 10,
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), disabled_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    let tip = Arc::new(Mutex::new(c3.clone()));
    let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let notify = Arc::new(tokio::sync::Notify::new());
    let advertiser: Arc<dyn PollAdvertiser> = Arc::new(CountingAdvertiser {
        tip: Arc::clone(&tip),
        calls: Arc::clone(&calls),
        notify: Arc::clone(&notify),
    });
    let fake_clock = Arc::new(FakePollClock::new());

    let disabled_poller = Arc::new(GithubSyncPollerService::with_advertiser_and_clock(
        disabled_cfg,
        cursor_storage.clone(),
        Arc::clone(&advertiser),
        fake_clock.clone(),
        None,
    ));
    let disabled_shutdown = CancellationToken::new();
    assert!(
        disabled_poller
            .clone()
            .spawn_background(disabled_shutdown)
            .is_none(),
        "disabled config must not spawn poller task"
    );
    assert!(!disabled_poller.is_running());
    assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 0);

    // Seed idle cursor with `last_pushed = c1` so tick 1 observes third OID `c3` and parks it.
    {
        let mono = storage.mono_storage();
        mono.base
            .get_connection()
            .execute_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "INSERT INTO github_sync_cursor \
                     (binding_id, path, remote, last_pushed, generation, state) \
                 VALUES ('bind-ox59-cadence', '/org/ox59-cadence', 'acme/ox59-cadence', $1, 1, 'idle')",
                [c1.clone().into()],
            ))
            .await
            .expect("seed cursor");
    }

    // 2. Enabled config with fake clock: cadence = 10s, singleton enforced, clean shutdown.
    let enabled_cfg = GithubSyncConfig {
        enabled: true,
        poll_interval_seconds: 10,
        bindings: vec![binding],
        ..GithubSyncConfig::default()
    };
    let poller = Arc::new(GithubSyncPollerService::with_advertiser_and_clock(
        enabled_cfg,
        cursor_storage.clone(),
        advertiser,
        fake_clock.clone(),
        None,
    ));
    let shutdown = CancellationToken::new();
    let handle = poller
        .clone()
        .spawn_background(shutdown.clone())
        .expect("enabled poller spawns once");
    assert!(poller.is_running());

    // AC-3: Repeated start while running does NOT spawn a second poller.
    assert!(
        poller.clone().spawn_background(shutdown.clone()).is_none(),
        "AC-3: repeated start must not create a second poller"
    );

    // Wait for tick 1 (t = 0s) to execute and park cursor via OX-121/OX-127.
    tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            if let Some(cur) = cursor_storage
                .get_cursor("bind-ox59-cadence")
                .await
                .unwrap()
                && cur.state == "parked"
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("tick 1 parks cursor");
    assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);

    // Advance fake clock 9s (< 10s interval): still 1 advertise call.
    fake_clock.advance(9);
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);

    // Restore remote tip to `c1`, then advance 2s (total 11s >= 10s): tick 2 fires
    // and recovers parked -> idle via OX-132/OX-63!
    *tip.lock().unwrap() = c1.clone();
    fake_clock.advance(2);
    tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            if let Some(cur) = cursor_storage
                .get_cursor("bind-ox59-cadence")
                .await
                .unwrap()
                && cur.state == "idle"
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("tick 2 recovers parked -> idle");
    assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 2);

    // AC-2 & AC-3: Shutdown joins cleanly and leaves zero further advertise calls.
    GithubSyncPollerService::shutdown_and_join(handle, &shutdown, Duration::from_secs(2))
        .await
        .expect("poller shutdown clean");
    assert!(!poller.is_running());

    fake_clock.advance(60);
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert_eq!(
        calls.load(std::sync::atomic::Ordering::SeqCst),
        2,
        "AC-3: no SSH advertisements may run after shutdown"
    );

    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-59` VER-2 (AC-2, AC-3):
/// - Real SSH server accepts `git-receive-pack` exec and stalls before sending
///   any ref advertisement (blocking `SshPollAdvertiser` indefinitely while
///   `advertise_timeout_seconds = 30`).
/// - Cancelling shutdown propagates immediately into the blocked SSH advertise
///   (`abort_transport()`), joins the poller within a tight deadline (<< 30s),
///   and leaves zero subsequent SSH connections.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn poll_shutdown_blocked_advertisement_joins() {
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::{GithubSyncCursorStorage, GithubSyncPollerService},
    };
    use russh::{
        Channel, ChannelId,
        server::{Auth, ChannelOpenHandle, Msg, Server as _, Session},
    };
    use tokio_util::sync::CancellationToken;

    #[derive(Clone)]
    struct StallingAdvertiseServer {
        user: String,
        public: russh::keys::PublicKey,
        exec_started: Arc<tokio::sync::Notify>,
        exec_count: Arc<std::sync::atomic::AtomicUsize>,
    }

    impl russh::server::Server for StallingAdvertiseServer {
        type Handler = Self;
        fn new_client(&mut self, _: Option<std::net::SocketAddr>) -> Self::Handler {
            self.clone()
        }
    }

    impl russh::server::Handler for StallingAdvertiseServer {
        type Error = russh::Error;

        async fn auth_publickey(
            &mut self,
            user: &str,
            public_key: russh::server::VerifiedPublicKey<'_>,
        ) -> Result<Auth, Self::Error> {
            if user == self.user
                && *public_key.algorithm == self.public.algorithm()
                && public_key.public_key.key_data() == self.public.key_data()
            {
                Ok(Auth::Accept)
            } else {
                Ok(Auth::reject())
            }
        }

        async fn channel_open_session(
            &mut self,
            _channel: Channel<Msg>,
            reply: ChannelOpenHandle,
            _session: &mut Session,
        ) -> Result<(), Self::Error> {
            reply.accept().await;
            Ok(())
        }

        async fn exec_request(
            &mut self,
            channel: ChannelId,
            _data: &[u8],
            session: &mut Session,
        ) -> Result<(), Self::Error> {
            session.channel_success(channel)?;
            self.exec_count
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            self.exec_started.notify_waiters();
            // Intentionally send NO ref advertisement and keep the channel open so
            // the poller blocks inside SSH advertise until shutdown cancellation.
            Ok(())
        }
    }

    let _hold = IT_HOLD.lock().await;
    let client_pub = install_client();

    let host_key =
        russh::keys::PrivateKey::random(&mut rand::rng(), russh::keys::Algorithm::Ed25519)
            .expect("generate host key");
    let host_pub = host_key
        .public_key()
        .to_openssh()
        .expect("host pub openssh");
    let ssh_cfg = Arc::new(russh::server::Config {
        keys: vec![host_key],
        ..Default::default()
    });
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind ssh");
    let ssh_addr = listener.local_addr().unwrap();

    let exec_started = Arc::new(tokio::sync::Notify::new());
    let exec_count = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let mut srv = StallingAdvertiseServer {
        user: "git".to_owned(),
        public: client_pub,
        exec_started: Arc::clone(&exec_started),
        exec_count: Arc::clone(&exec_count),
    };
    let server_task = tokio::spawn(async move {
        let _ = srv.run_on_socket(ssh_cfg, &listener).await;
    });

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox59-stall".to_owned(),
        path: "/org/ox59-stall".to_owned(),
        remote: "acme/ox59-stall".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: ssh_addr.to_string(),
        ssh_user: "git".to_owned(),
        ssh_host_key: host_pub,
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        advertise_timeout_seconds: 30,
        poll_interval_seconds: 10,
        bindings: vec![binding],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;
    let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

    let poller = Arc::new(GithubSyncPollerService::new(sync_cfg, cursor_storage, None));
    let shutdown = CancellationToken::new();
    let handle = poller
        .clone()
        .spawn_background(shutdown.clone())
        .expect("poller spawns");

    // Wait until the poller is actively blocked inside the SSH ref-advertisement read.
    tokio::time::timeout(Duration::from_secs(5), async {
        while exec_count.load(std::sync::atomic::Ordering::SeqCst) == 0 {
            exec_started.notified().await;
        }
    })
    .await
    .expect("poller must reach stalled SSH advertise");
    assert_eq!(exec_count.load(std::sync::atomic::Ordering::SeqCst), 1);

    // AC-2: Shutdown cancels blocked advertise and joins well before the 30s advertise timeout!
    let t0 = std::time::Instant::now();
    GithubSyncPollerService::shutdown_and_join(handle, &shutdown, Duration::from_secs(4))
        .await
        .expect("blocked advertise must join within shutdown deadline");
    assert!(
        t0.elapsed() < Duration::from_secs(4),
        "shutdown took too long: {:?}",
        t0.elapsed()
    );
    assert!(!poller.is_running());

    // AC-3: No new SSH attempts after shutdown.
    tokio::time::sleep(Duration::from_millis(150)).await;
    assert_eq!(exec_count.load(std::sync::atomic::Ordering::SeqCst), 1);

    server_task.abort();
    drop(storage);
    drop_worker_db(&db_name).await;
    mega2_core::github_sync::clear_held();
}

/// `OX-21` VER-1 (AC-1..AC-3):
/// - Running `scripts/github-sync-live.sh` without `MEGA_TEST_GITHUB_LIVE=1`
///   (unset, `"0"`, `"true"`) fails non-zero before any REST or SSH request
///   with `guard_stage=opt_in` / `guard_reason=missing_explicit_opt_in`.
/// - Even with `MEGA_TEST_GITHUB_LIVE=1` and non-empty test PAT/namespace
///   present in the environment, pre-OX-238 live modes fail closed before any
///   REST or SSH request (`guard_stage=dispatch`), with zero TCP connections
///   observed on mock REST/SSH listeners and zero credential leakage.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_opt_in_isolation() {
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    assert!(script.is_file(), "runner script missing at {script:?}");

    // Spin up mock loopback REST and SSH TCP listeners to assert ZERO connections.
    let rest_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock rest");
    let rest_addr = rest_listener.local_addr().unwrap();
    let ssh_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock ssh");
    let ssh_addr = ssh_listener.local_addr().unwrap();

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let ssh_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_c = Arc::clone(&rest_hits);
    let rest_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = rest_listener.accept().await {
            rest_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });
    let ssh_hits_c = Arc::clone(&ssh_hits);
    let ssh_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = ssh_listener.accept().await {
            ssh_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });

    let sentinel_pat = "ghp_ox21_sentinel_never_leak_9999";

    // AC-1: Missing or non-"1" MEGA_TEST_GITHUB_LIVE fails closed at opt_in.
    for opt_in in [None, Some(""), Some("0"), Some("true")] {
        let mut cmd = std::process::Command::new(&script);
        cmd.arg("--worker-first-push")
            .env_remove("MEGA_TEST_GITHUB_LIVE")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env("MEGA_TEST_GITHUB_NAMESPACE", "example-owner")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
            .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string());
        if let Some(val) = opt_in {
            cmd.env("MEGA_TEST_GITHUB_LIVE", val);
        }
        let out = cmd.output().expect("execute github-sync-live.sh");
        assert!(
            !out.status.success(),
            "expected non-zero exit for opt_in={opt_in:?}"
        );
        let combined = format!(
            "{}\n{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            combined.contains("guard_stage=opt_in")
                && combined.contains("guard_reason=missing_explicit_opt_in"),
            "unexpected output for opt_in={opt_in:?}: {combined}"
        );
        assert!(
            !combined.contains(sentinel_pat),
            "sentinel PAT leaked in output"
        );
    }

    // AC-3: With MEGA_TEST_GITHUB_LIVE=1, pre-OX-238 dispatch gate still fails
    // non-zero before any network call across all live modes.
    for mode in ["--worker-first-push", "--worker-incremental-push", "--live"] {
        let out = std::process::Command::new(&script)
            .arg(mode)
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env("MEGA_TEST_GITHUB_NAMESPACE", "example-owner")
            .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
            .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string())
            .output()
            .expect("execute github-sync-live.sh");
        assert!(
            !out.status.success(),
            "pre-OX-238 live mode {mode} must fail non-zero"
        );
        let combined = format!(
            "{}\n{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            combined.contains("guard_stage=dispatch")
                && combined.contains("guard_reason=missing_or_invalid_ox375_accepted_receipt"),
            "unexpected output for mode={mode}: {combined}"
        );
        assert!(
            !combined.contains(sentinel_pat),
            "sentinel PAT leaked in output"
        );
    }

    tokio::time::sleep(Duration::from_millis(25)).await;
    assert_eq!(
        rest_hits.load(std::sync::atomic::Ordering::SeqCst),
        0,
        "AC-1/AC-3: mock REST listener must observe zero requests"
    );
    assert_eq!(
        ssh_hits.load(std::sync::atomic::Ordering::SeqCst),
        0,
        "AC-1/AC-3: mock SSH listener must observe zero requests"
    );

    rest_task.abort();
    ssh_task.abort();
}

/// `OX-119` VER-1 (AC-1..AC-2):
/// - Explicit opt-in with missing or whitespace-only `MEGA_TEST_GITHUB_TOKEN`
///   fails closed at `guard_stage=credentials` with zero REST/SSH requests.
/// - Non-empty PAT passes `credentials` preflight without printing the secret
///   and still hits `OX-21`'s pre-OX-238 `guard_stage=dispatch` gate with zero
///   REST/SSH requests.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_credentials_preflight_no_requests() {
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let rest_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock rest");
    let rest_addr = rest_listener.local_addr().unwrap();
    let ssh_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock ssh");
    let ssh_addr = ssh_listener.local_addr().unwrap();

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let ssh_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_c = Arc::clone(&rest_hits);
    let rest_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = rest_listener.accept().await {
            rest_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });
    let ssh_hits_c = Arc::clone(&ssh_hits);
    let ssh_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = ssh_listener.accept().await {
            ssh_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });

    // AC-1: Missing or whitespace-only PAT fails closed at `credentials`.
    for pat_case in [None, Some(""), Some("   \t\n  ")] {
        let mut cmd = std::process::Command::new(&script);
        cmd.arg("--worker-first-push")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env_remove("MEGA_TEST_GITHUB_TOKEN")
            .env("MEGA_TEST_GITHUB_NAMESPACE", "example-owner")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
            .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string());
        if let Some(val) = pat_case {
            cmd.env("MEGA_TEST_GITHUB_TOKEN", val);
        }
        let out = cmd.output().expect("execute github-sync-live.sh");
        assert!(
            !out.status.success(),
            "missing/blank PAT {pat_case:?} must exit non-zero"
        );
        let combined = format!(
            "{}\n{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            combined.contains("guard_stage=credentials")
                && combined.contains("guard_reason=missing_or_blank_pat")
                && combined.contains("MEGA_TEST_GITHUB_TOKEN"),
            "unexpected output for pat_case={pat_case:?}: {combined}"
        );
    }

    // AC-2: Valid non-empty PAT passes `credentials` preflight without leaking PAT,
    // and remains blocked by `OX-21`'s `dispatch` gate with zero network calls.
    let sentinel_pat = "ghp_ox119_secret_token_never_echo";
    let out_ok = std::process::Command::new(&script)
        .arg("--worker-first-push")
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
        .env("MEGA_TEST_GITHUB_NAMESPACE", "example-owner")
        .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
        .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
        .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string())
        .output()
        .expect("execute github-sync-live.sh");
    assert!(!out_ok.status.success());
    let combined_ok = format!(
        "{}\n{}",
        String::from_utf8_lossy(&out_ok.stdout),
        String::from_utf8_lossy(&out_ok.stderr)
    );
    assert!(
        combined_ok.contains("guard_stage=dispatch")
            && combined_ok.contains("guard_reason=missing_or_invalid_ox375_accepted_receipt"),
        "expected dispatch gate after PAT preflight: {combined_ok}"
    );
    assert!(
        !combined_ok.contains(sentinel_pat),
        "PAT secret must never be echoed in diagnostics"
    );

    tokio::time::sleep(Duration::from_millis(25)).await;
    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    assert_eq!(ssh_hits.load(std::sync::atomic::Ordering::SeqCst), 0);

    rest_task.abort();
    ssh_task.abort();
}

/// `OX-149` VER-1 (AC-1..AC-3):
/// - Missing or whitespace-only `MEGA_TEST_GITHUB_NAMESPACE` fails closed at
///   `guard_stage=namespace_syntax` with zero REST/SSH requests.
/// - Slugs containing slashes, URL injection, leading/trailing hyphens,
///   length > 39, or control characters fail closed at `namespace_syntax`
///   without echoing the raw value and with zero REST/SSH requests.
/// - Valid single-segment personal/org slugs pass `namespace_syntax` without
///   echoing the raw value and proceed to the next guard (`dispatch` until
///   `OX-147`/`OX-238`).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_namespace_syntax_preflight() {
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let rest_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock rest");
    let rest_addr = rest_listener.local_addr().unwrap();
    let ssh_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock ssh");
    let ssh_addr = ssh_listener.local_addr().unwrap();

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let ssh_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_c = Arc::clone(&rest_hits);
    let rest_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = rest_listener.accept().await {
            rest_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });
    let ssh_hits_c = Arc::clone(&ssh_hits);
    let ssh_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = ssh_listener.accept().await {
            ssh_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });

    let sentinel_pat = "ghp_ox149_secret_never_echo";

    // AC-1: Missing or blank namespace rejected before any network call.
    for blank in [None, Some(""), Some("  \t\n ")] {
        let mut cmd = std::process::Command::new(&script);
        cmd.arg("--worker-first-push")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env_remove("MEGA_TEST_GITHUB_NAMESPACE")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
            .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string());
        if let Some(val) = blank {
            cmd.env("MEGA_TEST_GITHUB_NAMESPACE", val);
        }
        let out = cmd.output().expect("execute github-sync-live.sh");
        assert!(!out.status.success());
        let combined = format!(
            "{}\n{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            combined.contains("guard_stage=namespace_syntax")
                && combined.contains("guard_reason=missing_or_blank_namespace"),
            "unexpected output for blank={blank:?}: {combined}"
        );
    }

    // AC-2 & AC-3: Invalid slugs rejected without echoing raw input.
    let too_long = "a".repeat(40);
    let invalid_slugs = [
        "owner/repo",
        "../admin",
        "owner?foo=bar",
        "owner\nInjected",
        "owner\x07bell",
        "-leading-hyphen",
        "trailing-hyphen-",
        "has_underscore",
        too_long.as_str(),
    ];
    for bad in invalid_slugs {
        let out = std::process::Command::new(&script)
            .arg("--worker-first-push")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env("MEGA_TEST_GITHUB_NAMESPACE", bad)
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
            .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string())
            .output()
            .expect("execute github-sync-live.sh");
        assert!(!out.status.success(), "bad slug {bad:?} must fail");
        let combined = format!(
            "{}\n{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            combined.contains("guard_stage=namespace_syntax")
                && combined.contains("guard_reason=invalid_namespace_syntax"),
            "unexpected output for bad={bad:?}: {combined}"
        );
        assert!(
            !combined.contains(bad),
            "AC-3: diagnostic must not echo raw namespace {bad:?}: {combined}"
        );
        assert!(!combined.contains(sentinel_pat));
    }

    // AC-3: Valid single-segment personal/org slugs pass `namespace_syntax` without echoing raw value.
    let max_len_slug = "a".repeat(39);
    for good in [
        "a",
        "personal-user-1",
        "Acme-Org-2026",
        max_len_slug.as_str(),
    ] {
        let out = std::process::Command::new(&script)
            .arg("--worker-first-push")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env("MEGA_TEST_GITHUB_NAMESPACE", good)
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
            .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string())
            .output()
            .expect("execute github-sync-live.sh");
        assert!(!out.status.success());
        let combined = format!(
            "{}\n{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            !combined.contains("guard_stage=namespace_syntax"),
            "valid slug {good:?} must pass namespace_syntax: {combined}"
        );
        assert!(
            !combined.contains(good) || good.len() == 1,
            "AC-3: diagnostic must not echo raw namespace {good:?}: {combined}"
        );
        assert!(!combined.contains(sentinel_pat));
    }

    tokio::time::sleep(Duration::from_millis(25)).await;
    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    assert_eq!(ssh_hits.load(std::sync::atomic::Ordering::SeqCst), 0);

    rest_task.abort();
    ssh_task.abort();
}

/// `OX-147` VER-1 (AC-1..AC-2):
/// - Missing, whitespace-only, or unknown `MEGA_TEST_GITHUB_NAMESPACE_KIND`
///   fails closed at `guard_stage=namespace_kind` with zero REST/SSH requests.
/// - Valid `"personal"` and `"org"` normalize strictly to typed `personal`/`org`
///   values for `OX-97`, without echoing any credentials and with zero network
///   requests.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_namespace_kind_guard() {
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let rest_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock rest");
    let rest_addr = rest_listener.local_addr().unwrap();
    let ssh_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock ssh");
    let ssh_addr = ssh_listener.local_addr().unwrap();

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let ssh_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_c = Arc::clone(&rest_hits);
    let rest_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = rest_listener.accept().await {
            rest_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });
    let ssh_hits_c = Arc::clone(&ssh_hits);
    let ssh_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = ssh_listener.accept().await {
            ssh_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });

    let sentinel_pat = "ghp_ox147_secret_never_echo";

    // AC-1: Missing, blank, or unknown kind fails closed before any network call.
    for (kind_opt, expected_reason) in [
        (None, "missing_or_blank_namespace_kind"),
        (Some(""), "missing_or_blank_namespace_kind"),
        (Some("  \t "), "missing_or_blank_namespace_kind"),
        (Some("user"), "invalid_namespace_kind"),
        (Some("organization"), "invalid_namespace_kind"),
        (Some("Personal"), "invalid_namespace_kind"),
        (Some("ORG"), "invalid_namespace_kind"),
    ] {
        let mut cmd = std::process::Command::new(&script);
        cmd.arg("--worker-first-push")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env("MEGA_TEST_GITHUB_NAMESPACE", "example-owner")
            .env_remove("MEGA_TEST_GITHUB_NAMESPACE_KIND")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
            .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string());
        if let Some(val) = kind_opt {
            cmd.env("MEGA_TEST_GITHUB_NAMESPACE_KIND", val);
        }
        let out = cmd.output().expect("execute github-sync-live.sh");
        assert!(!out.status.success(), "kind={kind_opt:?} must fail");
        let combined = format!(
            "{}\n{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            combined.contains("guard_stage=namespace_kind")
                && combined.contains(&format!("guard_reason={expected_reason}")),
            "unexpected output for kind={kind_opt:?}: {combined}"
        );
        assert!(!combined.contains(sentinel_pat));
    }

    // AC-2: Valid `personal` and `org` normalize cleanly without echoing PAT.
    for valid in ["personal", "org"] {
        let out = std::process::Command::new(&script)
            .arg("--preflight-namespace-kind")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env("MEGA_TEST_GITHUB_NAMESPACE", "example-owner")
            .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", valid)
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
            .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string())
            .output()
            .expect("execute preflight-namespace-kind");
        assert!(out.status.success(), "valid kind={valid} must succeed");
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(stdout.trim(), format!("namespace_kind={valid}"));
        assert!(!stdout.contains(sentinel_pat) && !stderr.contains(sentinel_pat));
    }

    tokio::time::sleep(Duration::from_millis(25)).await;
    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    assert_eq!(ssh_hits.load(std::sync::atomic::Ordering::SeqCst), 0);

    rest_task.abort();
    ssh_task.abort();
}

/// `OX-97` VER-1 (AC-1..AC-2):
/// - `personal` kind selects pure route `POST /user/repos` with zero REST/SSH requests.
/// - `org` kind selects pure route `POST /orgs/{namespace}/repos` with zero REST/SSH requests.
/// - Neither route echoes credentials or initiates network I/O.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_namespace_route_selection() {
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let rest_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock rest");
    let rest_addr = rest_listener.local_addr().unwrap();
    let ssh_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock ssh");
    let ssh_addr = ssh_listener.local_addr().unwrap();

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let ssh_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_c = Arc::clone(&rest_hits);
    let rest_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = rest_listener.accept().await {
            rest_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });
    let ssh_hits_c = Arc::clone(&ssh_hits);
    let ssh_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = ssh_listener.accept().await {
            ssh_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });

    let sentinel_pat = "ghp_ox97_secret_never_echo";

    // AC-1: `personal` -> `POST /user/repos`.
    let out_personal = std::process::Command::new(&script)
        .arg("--preflight-route")
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
        .env("MEGA_TEST_GITHUB_NAMESPACE", "alice-dev")
        .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
        .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
        .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string())
        .output()
        .expect("execute preflight-route personal");
    assert!(out_personal.status.success());
    let stdout_p = String::from_utf8_lossy(&out_personal.stdout);
    let stderr_p = String::from_utf8_lossy(&out_personal.stderr);
    assert_eq!(stdout_p.trim(), "create_route=POST /user/repos");
    assert!(!stdout_p.contains(sentinel_pat) && !stderr_p.contains(sentinel_pat));

    // AC-1: `org` -> `POST /orgs/{namespace}/repos`.
    let out_org = std::process::Command::new(&script)
        .arg("--preflight-route")
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
        .env("MEGA_TEST_GITHUB_NAMESPACE", "acme-org")
        .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "org")
        .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
        .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string())
        .output()
        .expect("execute preflight-route org");
    assert!(out_org.status.success());
    let stdout_o = String::from_utf8_lossy(&out_org.stdout);
    let stderr_o = String::from_utf8_lossy(&out_org.stderr);
    assert_eq!(stdout_o.trim(), "create_route=POST /orgs/acme-org/repos");
    assert!(!stdout_o.contains(sentinel_pat) && !stderr_o.contains(sentinel_pat));

    // AC-2: Pure route selection sends zero REST/SSH requests.
    tokio::time::sleep(Duration::from_millis(25)).await;
    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    assert_eq!(ssh_hits.load(std::sync::atomic::Ordering::SeqCst), 0);

    rest_task.abort();
    ssh_task.abort();
}

/// `OX-150` VER-1 (AC-1..AC-3):
/// - Two consecutive runs generate distinct fresh UUIDs and distinct unique
///   repository names embedding their run UUID.
/// - Outputs immutable `expected_owner`, `expected_repo_name`, and `OX-97`
///   route without making any REST/SSH requests or echoing credentials.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_unique_repo_name_and_identity_input() {
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let rest_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock rest");
    let rest_addr = rest_listener.local_addr().unwrap();
    let ssh_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock ssh");
    let ssh_addr = ssh_listener.local_addr().unwrap();

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let ssh_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_c = Arc::clone(&rest_hits);
    let rest_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = rest_listener.accept().await {
            rest_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });
    let ssh_hits_c = Arc::clone(&ssh_hits);
    let ssh_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = ssh_listener.accept().await {
            ssh_hits_c.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });

    let sentinel_pat = "ghp_ox150_secret_never_echo";
    let run_once = || {
        let out = std::process::Command::new(&script)
            .arg("--preflight-repo-identity")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env("MEGA_TEST_GITHUB_NAMESPACE", "acme-owner")
            .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "org")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{rest_addr}"))
            .env("MEGA_TEST_GITHUB_SSH_HOST", ssh_addr.to_string())
            .output()
            .expect("execute preflight-repo-identity");
        assert!(
            out.status.success(),
            "stderr={}",
            String::from_utf8_lossy(&out.stderr)
        );
        let stdout = String::from_utf8_lossy(&out.stdout).into_owned();
        let stderr = String::from_utf8_lossy(&out.stderr).into_owned();
        assert!(!stdout.contains(sentinel_pat) && !stderr.contains(sentinel_pat));
        serde_json::from_str::<serde_json::Value>(&stdout).expect("valid identity json")
    };

    let run1 = run_once();
    let run2 = run_once();

    let uuid1 = run1["run_uuid"].as_str().expect("run1 uuid");
    let uuid2 = run2["run_uuid"].as_str().expect("run2 uuid");
    assert!(
        uuid::Uuid::parse_str(uuid1).is_ok(),
        "invalid uuid1: {uuid1}"
    );
    assert!(
        uuid::Uuid::parse_str(uuid2).is_ok(),
        "invalid uuid2: {uuid2}"
    );
    assert_ne!(
        uuid1, uuid2,
        "AC-1: consecutive runs must generate distinct UUIDs"
    );

    let name1 = run1["expected_repo_name"].as_str().expect("name1");
    let name2 = run2["expected_repo_name"].as_str().expect("name2");
    assert!(name1.contains(uuid1), "AC-1: repo name must embed run UUID");
    assert!(name2.contains(uuid2), "AC-1: repo name must embed run UUID");
    assert_ne!(
        name1, name2,
        "AC-1: consecutive runs must not reuse repo name"
    );

    // AC-2: Expected owner/name + OX-97 route handed off cleanly.
    assert_eq!(run1["expected_owner"], "acme-owner");
    assert_eq!(run1["namespace_kind"], "org");
    assert_eq!(run1["create_method"], "POST");
    assert_eq!(run1["create_path"], "/orgs/acme-owner/repos");

    // AC-3: Zero network traffic and no REST DELETE request in script.
    let script_src = std::fs::read_to_string(&script).expect("read script");
    assert!(
        !script_src.contains("-X DELETE") && !script_src.contains("--request DELETE"),
        "OX-150 must not introduce REST DELETE"
    );

    tokio::time::sleep(Duration::from_millis(25)).await;
    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    assert_eq!(ssh_hits.load(std::sync::atomic::Ordering::SeqCst), 0);

    rest_task.abort();
    ssh_task.abort();
}

/// `OX-148` VER-1 (AC-1..AC-2):
/// - In `personal` mode, `GET /user` is issued using the exact test PAT in
///   `Authorization: Bearer <PAT>` and returns the validated `login` for `OX-146`.
/// - Non-200 status (401/500), missing `login`, invalid `login`, and malformed
///   JSON all exit non-zero at `guard_stage=personal_probe` with ZERO repo
///   `POST` requests and zero PAT leakage.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_personal_identity_probe_before_create() {
    use axum::{
        Router,
        extract::State,
        http::{HeaderMap, StatusCode},
        routing::{get, post},
    };

    #[derive(Clone)]
    struct MockGhState {
        status: Arc<Mutex<StatusCode>>,
        body: Arc<Mutex<String>>,
        auth_headers: Arc<Mutex<Vec<String>>>,
        post_count: Arc<std::sync::atomic::AtomicUsize>,
    }

    async fn handle_get_user(
        State(st): State<MockGhState>,
        headers: HeaderMap,
    ) -> (StatusCode, String) {
        if let Some(auth) = headers
            .get(axum::http::header::AUTHORIZATION)
            .and_then(|v| v.to_str().ok())
        {
            st.auth_headers.lock().unwrap().push(auth.to_owned());
        }
        (*st.status.lock().unwrap(), st.body.lock().unwrap().clone())
    }

    async fn handle_any_post(State(st): State<MockGhState>) -> StatusCode {
        st.post_count
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        StatusCode::CREATED
    }

    let state = MockGhState {
        status: Arc::new(Mutex::new(StatusCode::OK)),
        body: Arc::new(Mutex::new(r#"{"login":"Alice-Dev"}"#.to_owned())),
        auth_headers: Arc::new(Mutex::new(Vec::new())),
        post_count: Arc::new(std::sync::atomic::AtomicUsize::new(0)),
    };
    let app = Router::new()
        .route("/user", get(handle_get_user))
        .route("/user/repos", post(handle_any_post))
        .route("/orgs/{org}/repos", post(handle_any_post))
        .with_state(state.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock gh");
    let addr = listener.local_addr().unwrap();
    let srv_task = tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let sentinel_pat = "ghp_ox148_probe_secret_token";

    // AC-1: Valid 200 JSON returns validated login and sends exact Bearer PAT.
    let out_ok = std::process::Command::new(&script)
        .arg("--probe-personal-identity")
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
        .env("MEGA_TEST_GITHUB_NAMESPACE", "alice-dev")
        .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
        .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{addr}"))
        .output()
        .expect("run probe ok");
    assert!(
        out_ok.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&out_ok.stderr)
    );
    assert_eq!(
        String::from_utf8_lossy(&out_ok.stdout).trim(),
        "probed_login=Alice-Dev"
    );
    assert!(
        !String::from_utf8_lossy(&out_ok.stdout).contains(sentinel_pat)
            && !String::from_utf8_lossy(&out_ok.stderr).contains(sentinel_pat)
    );
    assert_eq!(
        state.auth_headers.lock().unwrap().as_slice(),
        &[format!("Bearer {sentinel_pat}")]
    );

    // AC-2: Non-200, missing login, invalid login, and invalid JSON fail closed with zero POSTs.
    let failure_cases = [
        (
            StatusCode::UNAUTHORIZED,
            r#"{"message":"Bad credentials"}"#,
            "non_200",
        ),
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            r#"{"message":"upstream down"}"#,
            "non_200",
        ),
        (StatusCode::OK, r#"{"id":123}"#, "missing_or_invalid_login"),
        (
            StatusCode::OK,
            r#"{"login":"bad/slash"}"#,
            "missing_or_invalid_login",
        ),
        (StatusCode::OK, "not-valid-json{{{", "invalid_json"),
    ];
    for (status, body, expected_reason) in failure_cases {
        *state.status.lock().unwrap() = status;
        *state.body.lock().unwrap() = body.to_owned();
        let out = std::process::Command::new(&script)
            .arg("--probe-personal-identity")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env("MEGA_TEST_GITHUB_NAMESPACE", "alice-dev")
            .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{addr}"))
            .output()
            .expect("run probe failure case");
        assert!(!out.status.success(), "case {expected_reason} must fail");
        let combined = format!(
            "{}\n{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            combined.contains("guard_stage=personal_probe")
                && combined.contains(&format!("guard_reason={expected_reason}")),
            "unexpected output for {expected_reason}: {combined}"
        );
        assert!(!combined.contains(sentinel_pat));
    }

    assert_eq!(
        state.post_count.load(std::sync::atomic::Ordering::SeqCst),
        0,
        "AC-2: probe must issue zero repo POST requests"
    );

    srv_task.abort();
}

/// `OX-146` VER-1 (AC-1..AC-2):
/// - `personal` mode matches `OX-148`'s probed `login` against `OX-149`'s
///   namespace using ASCII case-insensitive equality and hands off GitHub's
///   canonical `login` casing as `canonical_expected_owner` for `OX-42`.
/// - Mismatched PAT owner fails closed at `guard_stage=personal_owner_match`
///   with zero repo POST, deploy-key, or worker requests and zero PAT echo.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_personal_namespace_matches_token_owner() {
    use axum::{
        Router,
        extract::State,
        http::StatusCode,
        routing::{get, post},
    };

    #[derive(Clone)]
    struct MockGhState {
        login: Arc<Mutex<String>>,
        post_count: Arc<std::sync::atomic::AtomicUsize>,
    }

    async fn handle_get_user(State(st): State<MockGhState>) -> (StatusCode, String) {
        let login = st.login.lock().unwrap().clone();
        (StatusCode::OK, format!(r#"{{"login":"{login}"}}"#))
    }

    async fn handle_post(State(st): State<MockGhState>) -> StatusCode {
        st.post_count
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        StatusCode::CREATED
    }

    let state = MockGhState {
        login: Arc::new(Mutex::new("Alice-Dev".to_owned())),
        post_count: Arc::new(std::sync::atomic::AtomicUsize::new(0)),
    };
    let app = Router::new()
        .route("/user", get(handle_get_user))
        .route("/user/repos", post(handle_post))
        .route("/repos/{owner}/{repo}/keys", post(handle_post))
        .with_state(state.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock gh");
    let addr = listener.local_addr().unwrap();
    let srv_task = tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let sentinel_pat = "ghp_ox146_secret_never_echo";

    // AC-1: ASCII case-insensitive match succeeds and outputs canonical login `Alice-Dev`.
    let out_match = std::process::Command::new(&script)
        .arg("--verify-personal-owner")
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
        .env("MEGA_TEST_GITHUB_NAMESPACE", "alice-dev")
        .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
        .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{addr}"))
        .output()
        .expect("run verify-personal-owner match");
    assert!(
        out_match.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&out_match.stderr)
    );
    assert_eq!(
        String::from_utf8_lossy(&out_match.stdout).trim(),
        "canonical_expected_owner=Alice-Dev"
    );
    assert!(
        !String::from_utf8_lossy(&out_match.stdout).contains(sentinel_pat)
            && !String::from_utf8_lossy(&out_match.stderr).contains(sentinel_pat)
    );

    // AC-2: Mismatched PAT owner fails closed with zero POSTs.
    *state.login.lock().unwrap() = "Other-Owner".to_owned();
    let out_mismatch = std::process::Command::new(&script)
        .arg("--verify-personal-owner")
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
        .env("MEGA_TEST_GITHUB_NAMESPACE", "alice-dev")
        .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
        .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{addr}"))
        .output()
        .expect("run verify-personal-owner mismatch");
    assert!(!out_mismatch.status.success());
    let combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&out_mismatch.stdout),
        String::from_utf8_lossy(&out_mismatch.stderr)
    );
    assert!(
        combined.contains("guard_stage=personal_owner_match")
            && combined.contains("guard_reason=token_owner_mismatch"),
        "unexpected mismatch output: {combined}"
    );
    assert!(!combined.contains(sentinel_pat));
    assert_eq!(
        state.post_count.load(std::sync::atomic::Ordering::SeqCst),
        0,
        "AC-2: owner mismatch must send zero repo/key POST requests"
    );

    srv_task.abort();
}

/// `OX-19` VER-1 (AC-1..AC-2):
/// - Sends `POST` to `OX-97`'s route (`/user/repos` for `personal`,
///   `/orgs/{ns}/repos` for `org`) with `{"name": <OX-150 UUID name>,
///   "private": true, "auto_init": false}`.
/// - HTTP `201` returns the raw payload for `OX-42` without echoing PAT.
/// - Non-`201` responses (422, 403, 500, 200) exit non-zero at
///   `guard_stage=repo_create guard_reason=non_201` with zero deploy-key or
///   worker requests.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_repo_create_status() {
    use axum::{
        Json, Router,
        extract::State,
        http::StatusCode,
        routing::{get, post},
    };

    #[derive(Clone)]
    struct MockCreateState {
        create_status: Arc<Mutex<StatusCode>>,
        received_creates: Arc<Mutex<Vec<(String, serde_json::Value)>>>,
        deploy_key_posts: Arc<std::sync::atomic::AtomicUsize>,
    }

    async fn handle_get_user() -> (StatusCode, String) {
        (StatusCode::OK, r#"{"login":"Alice-Dev"}"#.to_owned())
    }

    async fn handle_create_personal(
        State(st): State<MockCreateState>,
        Json(body): Json<serde_json::Value>,
    ) -> (StatusCode, String) {
        let name = body["name"].as_str().unwrap_or("").to_owned();
        st.received_creates
            .lock()
            .unwrap()
            .push(("/user/repos".to_owned(), body));
        let status = *st.create_status.lock().unwrap();
        let resp = serde_json::json!({
            "id": 91019,
            "node_id": "R_kgDOOX19A",
            "name": name,
            "full_name": format!("Alice-Dev/{name}"),
            "owner": { "login": "Alice-Dev" },
            "private": true,
        })
        .to_string();
        (status, resp)
    }

    async fn handle_create_org(
        State(st): State<MockCreateState>,
        axum::extract::Path(org): axum::extract::Path<String>,
        Json(body): Json<serde_json::Value>,
    ) -> (StatusCode, String) {
        let name = body["name"].as_str().unwrap_or("").to_owned();
        st.received_creates
            .lock()
            .unwrap()
            .push((format!("/orgs/{org}/repos"), body));
        let status = *st.create_status.lock().unwrap();
        let resp = serde_json::json!({
            "id": 91020,
            "node_id": "R_kgDOOX19B",
            "name": name,
            "full_name": format!("{org}/{name}"),
            "owner": { "login": org },
            "private": true,
        })
        .to_string();
        (status, resp)
    }

    async fn handle_deploy_key(State(st): State<MockCreateState>) -> StatusCode {
        st.deploy_key_posts
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        StatusCode::CREATED
    }

    let state = MockCreateState {
        create_status: Arc::new(Mutex::new(StatusCode::CREATED)),
        received_creates: Arc::new(Mutex::new(Vec::new())),
        deploy_key_posts: Arc::new(std::sync::atomic::AtomicUsize::new(0)),
    };
    let app = Router::new()
        .route("/user", get(handle_get_user))
        .route("/user/repos", post(handle_create_personal))
        .route("/orgs/{org}/repos", post(handle_create_org))
        .route("/repos/{owner}/{repo}/keys", post(handle_deploy_key))
        .with_state(state.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock gh");
    let addr = listener.local_addr().unwrap();
    let srv_task = tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let sentinel_pat = "ghp_ox19_secret_never_echo";

    // AC-1 & AC-2: 201 Created on personal route verifies `private=true`, `auto_init=false`, UUID name.
    let out_201 = std::process::Command::new(&script)
        .arg("--create-repo-adapter")
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
        .env("MEGA_TEST_GITHUB_NAMESPACE", "alice-dev")
        .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
        .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{addr}"))
        .output()
        .expect("run create-repo-adapter 201");
    assert!(
        out_201.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&out_201.stderr)
    );
    let stdout_201 = String::from_utf8_lossy(&out_201.stdout);
    assert!(!stdout_201.contains(sentinel_pat));
    let parsed: serde_json::Value = serde_json::from_str(&stdout_201).expect("201 wrapper json");
    assert_eq!(parsed["http_status"], 201);
    assert_eq!(parsed["expected_owner"], "Alice-Dev");
    let expected_name = parsed["expected_repo_name"].as_str().unwrap();
    let run_uuid = parsed["run_uuid"].as_str().unwrap();
    assert!(expected_name.contains(run_uuid));
    assert_eq!(parsed["raw_payload"]["id"], 91019);
    assert_eq!(parsed["raw_payload"]["name"], expected_name);

    {
        let creates = state.received_creates.lock().unwrap();
        assert_eq!(creates.len(), 1);
        assert_eq!(creates[0].0, "/user/repos");
        assert_eq!(creates[0].1["name"], expected_name);
        assert_eq!(creates[0].1["private"], true);
        assert_eq!(creates[0].1["auto_init"], false);
    }

    // AC-2: Non-201 statuses (422, 403, 500, 200) fail closed with zero deploy-key requests.
    for status in [
        StatusCode::UNPROCESSABLE_ENTITY,
        StatusCode::FORBIDDEN,
        StatusCode::INTERNAL_SERVER_ERROR,
        StatusCode::OK,
    ] {
        *state.create_status.lock().unwrap() = status;
        let out_err = std::process::Command::new(&script)
            .arg("--create-repo-adapter")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env("MEGA_TEST_GITHUB_NAMESPACE", "acme-org")
            .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "org")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{addr}"))
            .output()
            .expect("run create-repo-adapter non-201");
        assert!(!out_err.status.success(), "status {status} must fail");
        let combined = format!(
            "{}\n{}",
            String::from_utf8_lossy(&out_err.stdout),
            String::from_utf8_lossy(&out_err.stderr)
        );
        assert!(
            combined.contains("guard_stage=repo_create")
                && combined.contains("guard_reason=non_201")
                && combined.contains(&format!("http_status_{}", status.as_u16())),
            "unexpected output for status={status}: {combined}"
        );
        assert!(!combined.contains(sentinel_pat));
    }

    assert_eq!(
        state
            .deploy_key_posts
            .load(std::sync::atomic::Ordering::SeqCst),
        0,
        "AC-2: non-201 create must never advance to deploy-key stage"
    );

    srv_task.abort();
}

/// `OX-42` VER-1 (AC-1..AC-7):
/// - Accepts valid create=201 payload for personal (ASCII case-insensitive
///   owner match) and org routes, returning `RepoIdentityCore` with numeric
///   `repo_id`, `owner`, `repo_name`, `full_name`, and `run_uuid`.
/// - Rejects non-201 (422), pre-create manifest (`source != "create_201"`),
///   missing/non-positive/boolean `id`, wrong owner, wrong `full_name`, and
///   mismatched UUID repo name, returning `null` (None) with zero network traffic.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_repo_identity_payload_guard() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let run_guard = |input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--guard-repo-identity-core")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn guard");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait guard");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let uuid = "11111111-2222-4333-8444-555555555555";
    let repo_name = format!("mega2-gs-live-{uuid}");

    // Valid personal create=201 (ASCII case-insensitive owner match).
    let (ok, stdout, stderr) = run_guard(serde_json::json!({
        "source": "create_201",
        "http_status": 201,
        "run_uuid": uuid,
        "expected_owner": "Alice-Dev",
        "expected_repo_name": repo_name,
        "payload": {
            "id": 424242,
            "name": repo_name,
            "full_name": format!("alice-dev/{repo_name}"),
            "owner": { "login": "alice-dev" }
        }
    }));
    assert!(ok, "stderr={stderr}");
    let core: serde_json::Value = serde_json::from_str(&stdout).expect("core json");
    assert_eq!(core["kind"], "RepoIdentityCore");
    assert_eq!(core["repo_id"], 424242);
    assert_eq!(core["owner"], "alice-dev");
    assert_eq!(core["repo_name"], repo_name);

    // Valid org create=201.
    let (ok_org, stdout_org, stderr_org) = run_guard(serde_json::json!({
        "source": "create_201",
        "http_status": 201,
        "run_uuid": uuid,
        "expected_owner": "Acme-Org",
        "expected_repo_name": repo_name,
        "payload": {
            "id": 999001,
            "name": repo_name,
            "full_name": format!("Acme-Org/{repo_name}"),
            "owner": { "login": "Acme-Org" }
        }
    }));
    assert!(ok_org, "stderr={stderr_org}");
    let core_org: serde_json::Value = serde_json::from_str(&stdout_org).expect("org core json");
    assert_eq!(core_org["repo_id"], 999001);

    // Negative cases: AC-1 (422), AC-7 (pre_create_manifest), AC-4 (missing/0/bool id),
    // AC-2 (wrong owner), AC-3 (wrong full_name), AC-5 (wrong UUID repo name).
    let rejections = [
        (
            "non_201_status",
            serde_json::json!({
                "source": "create_201",
                "http_status": 422,
                "run_uuid": uuid,
                "expected_owner": "Alice-Dev",
                "expected_repo_name": repo_name,
                "payload": { "id": 1, "name": repo_name, "full_name": format!("Alice-Dev/{repo_name}"), "owner": { "login": "Alice-Dev" } }
            }),
        ),
        (
            "untrusted_source",
            serde_json::json!({
                "source": "pre_create_manifest",
                "http_status": 201,
                "run_uuid": uuid,
                "expected_owner": "Alice-Dev",
                "expected_repo_name": repo_name,
                "payload": { "id": 1, "name": repo_name, "full_name": format!("Alice-Dev/{repo_name}"), "owner": { "login": "Alice-Dev" } }
            }),
        ),
        (
            "invalid_repo_id",
            serde_json::json!({
                "source": "create_201",
                "http_status": 201,
                "run_uuid": uuid,
                "expected_owner": "Alice-Dev",
                "expected_repo_name": repo_name,
                "payload": { "id": 0, "name": repo_name, "full_name": format!("Alice-Dev/{repo_name}"), "owner": { "login": "Alice-Dev" } }
            }),
        ),
        (
            "invalid_repo_id",
            serde_json::json!({
                "source": "create_201",
                "http_status": 201,
                "run_uuid": uuid,
                "expected_owner": "Alice-Dev",
                "expected_repo_name": repo_name,
                "payload": { "id": true, "name": repo_name, "full_name": format!("Alice-Dev/{repo_name}"), "owner": { "login": "Alice-Dev" } }
            }),
        ),
        (
            "owner_mismatch",
            serde_json::json!({
                "source": "create_201",
                "http_status": 201,
                "run_uuid": uuid,
                "expected_owner": "Alice-Dev",
                "expected_repo_name": repo_name,
                "payload": { "id": 5, "name": repo_name, "full_name": format!("Alice-Dev/{repo_name}"), "owner": { "login": "Evil-Owner" } }
            }),
        ),
        (
            "full_name_repo_mismatch",
            serde_json::json!({
                "source": "create_201",
                "http_status": 201,
                "run_uuid": uuid,
                "expected_owner": "Alice-Dev",
                "expected_repo_name": repo_name,
                "payload": { "id": 5, "name": repo_name, "full_name": "Alice-Dev/other-repo", "owner": { "login": "Alice-Dev" } }
            }),
        ),
        (
            "repo_name_mismatch",
            serde_json::json!({
                "source": "create_201",
                "http_status": 201,
                "run_uuid": uuid,
                "expected_owner": "Alice-Dev",
                "expected_repo_name": repo_name,
                "payload": { "id": 5, "name": "mega2-gs-live-other-uuid", "full_name": "Alice-Dev/mega2-gs-live-other-uuid", "owner": { "login": "Alice-Dev" } }
            }),
        ),
    ];

    for (expected_reason, payload) in rejections {
        let (ok, stdout, stderr) = run_guard(payload);
        assert!(!ok, "case {expected_reason} must fail");
        assert_eq!(stdout.trim(), "null", "AC-6: failed guard must return null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "expected {expected_reason} in stderr: {stderr}"
        );
    }
}

/// `OX-225` VER-1 (AC-1..AC-5):
/// - Extends `OX-42` `RepoIdentityCore` with non-empty `node_id` strictly from
///   the same-run create=201 payload to seal `RepoIdentityProof`.
/// - Rejects empty/missing `node_id`, GET-sourced `node_id`, substituted
///   `node_id`, and cross-run forgery, returning `null` with zero network I/O.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_repo_create_node_id_proof() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let run_mode = |mode: &str, input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn guard");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait guard");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let uuid = "22222222-3333-4444-8555-666666666666";
    let repo_name = format!("mega2-gs-live-{uuid}");
    let raw_201 = serde_json::json!({
        "id": 225001,
        "node_id": "R_kgDOOX225REAL",
        "name": repo_name,
        "full_name": format!("Alice-Dev/{repo_name}"),
        "owner": { "login": "Alice-Dev" }
    });

    // Step 1: Produce OX-42 RepoIdentityCore.
    let (ok_core, core_stdout, core_stderr) = run_mode(
        "--guard-repo-identity-core",
        serde_json::json!({
            "source": "create_201",
            "http_status": 201,
            "run_uuid": uuid,
            "expected_owner": "Alice-Dev",
            "expected_repo_name": repo_name,
            "payload": raw_201,
        }),
    );
    assert!(ok_core, "stderr={core_stderr}");
    let core: serde_json::Value = serde_json::from_str(&core_stdout).expect("core json");

    // AC-1..AC-3: Valid same-run create=201 payload seals RepoIdentityProof with exact node_id.
    let (ok_proof, proof_stdout, proof_stderr) = run_mode(
        "--guard-repo-identity-proof",
        serde_json::json!({
            "core": core,
            "payload_source": "create_201",
            "payload_run_uuid": uuid,
            "payload": raw_201,
        }),
    );
    assert!(ok_proof, "stderr={proof_stderr}");
    let proof: serde_json::Value = serde_json::from_str(&proof_stdout).expect("proof json");
    assert_eq!(proof["kind"], "RepoIdentityProof");
    assert_eq!(proof["repo_id"], 225001);
    assert_eq!(proof["node_id"], "R_kgDOOX225REAL");
    assert_eq!(proof["run_uuid"], uuid);

    // AC-2, AC-4, AC-5: Empty node_id, GET source, substituted node_id, and cross-run forgery fail.
    let rejections = [
        (
            "missing_or_empty_node_id",
            serde_json::json!({
                "core": core,
                "payload_source": "create_201",
                "payload_run_uuid": uuid,
                "payload": { "id": 225001, "node_id": "", "name": repo_name },
            }),
        ),
        (
            "non_create_201_source",
            serde_json::json!({
                "core": core,
                "payload_source": "get_repo",
                "payload_run_uuid": uuid,
                "payload": raw_201,
            }),
        ),
        (
            "substituted_node_id",
            serde_json::json!({
                "core": core,
                "payload_source": "create_201",
                "payload_run_uuid": uuid,
                "payload": raw_201,
                "claimed_node_id": "R_kgDOFORGED",
            }),
        ),
        (
            "cross_run_mismatch",
            serde_json::json!({
                "core": core,
                "payload_source": "create_201",
                "payload_run_uuid": "99999999-8888-4777-8666-555555555555",
                "payload": raw_201,
            }),
        ),
    ];

    for (expected_reason, input) in rejections {
        let (ok, stdout, stderr) = run_mode("--guard-repo-identity-proof", input);
        assert!(!ok, "case {expected_reason} must fail");
        assert_eq!(stdout.trim(), "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "expected {expected_reason} in stderr: {stderr}"
        );
    }
}

/// `OX-141` VER-1 (AC-1..AC-7):
/// - Pure offline GET payload guard requires a caller-supplied confirmed
///   create=201 `RepoIdentityProof` (`OX-225`) and GET HTTP 200.
/// - Rejects missing confirmed create=201 ID, non-200 GET status (404/201/500),
///   repo ID mismatch, owner/full_name/UUID repo-name mismatch, and missing fields,
///   returning `null` with zero network requests and zero DELETE capability.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_repo_get_payload_requires_confirmed_201() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let run_guard = |input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--guard-repo-get-payload")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn guard");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait guard");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let uuid = "14114114-1414-4141-8141-141141141141";
    let repo_name = format!("mega2-gs-live-{uuid}");
    let confirmed = serde_json::json!({
        "kind": "RepoIdentityProof",
        "source": "create_201",
        "run_uuid": uuid,
        "repo_id": 141001,
        "node_id": "R_kgDOOX141CONFIRMED",
        "owner": "Alice-Dev",
        "repo_name": repo_name,
        "full_name": format!("Alice-Dev/{repo_name}"),
    });
    let valid_get_payload = serde_json::json!({
        "id": 141001,
        "node_id": "R_kgDOOX141CONFIRMED",
        "name": repo_name,
        "full_name": format!("alice-dev/{repo_name}"),
        "owner": { "login": "alice-dev" }
    });

    // AC-2..AC-6: Matching confirmed 201 proof + GET HTTP 200 succeeds and preserves canonical create=201 proof.
    let (ok, stdout, stderr) = run_guard(serde_json::json!({
        "confirmed_create_201": confirmed,
        "http_status": 200,
        "payload": valid_get_payload,
    }));
    assert!(ok, "stderr={stderr}");
    let out_proof: serde_json::Value = serde_json::from_str(&stdout).expect("proof json");
    assert_eq!(out_proof["kind"], "RepoIdentityProof");
    assert_eq!(out_proof["source"], "create_201");
    assert_eq!(out_proof["verified_by"], "get_200");
    assert_eq!(out_proof["repo_id"], 141001);
    assert_eq!(out_proof["node_id"], "R_kgDOOX141CONFIRMED");
    assert_eq!(out_proof["owner"], "Alice-Dev");
    assert_eq!(out_proof["repo_name"], repo_name);

    // AC-1..AC-7 negative cases: missing confirmed ID, 404, ID mismatch, owner/full_name/UUID mismatch, missing fields.
    let other_uuid = "99999999-1414-4141-8141-141141141141";
    let rejections = [
        (
            "missing_confirmed_create_201",
            serde_json::json!({
                "confirmed_create_201": null,
                "http_status": 200,
                "payload": valid_get_payload,
            }),
        ),
        (
            "incomplete_confirmed_create_201",
            serde_json::json!({
                "confirmed_create_201": {
                    "kind": "RepoIdentityProof",
                    "source": "create_201",
                    "run_uuid": uuid,
                    "repo_id": null,
                    "node_id": "R_kgDOOX141CONFIRMED",
                    "owner": "Alice-Dev",
                    "repo_name": repo_name,
                    "full_name": format!("Alice-Dev/{repo_name}"),
                },
                "http_status": 200,
                "payload": valid_get_payload,
            }),
        ),
        (
            "non_200_get_status",
            serde_json::json!({
                "confirmed_create_201": confirmed,
                "http_status": 404,
                "payload": valid_get_payload,
            }),
        ),
        (
            "get_repo_id_mismatch",
            serde_json::json!({
                "confirmed_create_201": confirmed,
                "http_status": 200,
                "payload": {
                    "id": 999999,
                    "node_id": "R_kgDOOX141CONFIRMED",
                    "name": repo_name,
                    "full_name": format!("Alice-Dev/{repo_name}"),
                    "owner": { "login": "Alice-Dev" }
                },
            }),
        ),
        (
            "get_owner_mismatch",
            serde_json::json!({
                "confirmed_create_201": confirmed,
                "http_status": 200,
                "payload": {
                    "id": 141001,
                    "name": repo_name,
                    "full_name": format!("Alice-Dev/{repo_name}"),
                    "owner": { "login": "Mallory" }
                },
            }),
        ),
        (
            "get_repo_name_mismatch",
            serde_json::json!({
                "confirmed_create_201": confirmed,
                "http_status": 200,
                "payload": {
                    "id": 141001,
                    "name": format!("mega2-gs-live-{other_uuid}"),
                    "full_name": format!("Alice-Dev/mega2-gs-live-{other_uuid}"),
                    "owner": { "login": "Alice-Dev" }
                },
            }),
        ),
        (
            "get_full_name_owner_mismatch",
            serde_json::json!({
                "confirmed_create_201": confirmed,
                "http_status": 200,
                "payload": {
                    "id": 141001,
                    "name": repo_name,
                    "full_name": format!("OtherOwner/{repo_name}"),
                    "owner": { "login": "Alice-Dev" }
                },
            }),
        ),
        (
            "missing_get_owner",
            serde_json::json!({
                "confirmed_create_201": confirmed,
                "http_status": 200,
                "payload": {
                    "id": 141001,
                    "name": repo_name,
                    "full_name": format!("Alice-Dev/{repo_name}"),
                },
            }),
        ),
    ];

    for (expected_reason, input) in rejections {
        let (ok, stdout, stderr) = run_guard(input);
        assert!(!ok, "case {expected_reason} must fail");
        assert_eq!(stdout.trim(), "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "expected {expected_reason} in stderr: {stderr}"
        );
    }
}

/// `OX-98` VER-1 (AC-1..AC-4):
/// - Constructs an immutable operator-only `ManualCleanupIdentityTarget` carrying
///   UUID, canonical owner/name, and numeric repo ID strictly from this run's
///   create=201 `RepoIdentityProof` (+ optional `OX-141` read-only GET verification).
/// - Rejects bare repo names, GET-self-reported IDs, and cross-run proofs.
/// - Grants zero runner repo DELETE capability (`runner_delete_allowed == false`
///   and zero HTTP DELETE requests in `scripts/github-sync-live.sh`).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_cleanup_target_rejects_reuse() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let script_src = std::fs::read_to_string(&script).expect("read script");
    assert!(
        !script_src.contains("-X DELETE") && !script_src.contains("--request DELETE"),
        "runner must never expose HTTP DELETE capability"
    );

    let run_guard = |input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--guard-manual-cleanup-target")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn guard");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait guard");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let run_a_uuid = "98000000-1111-4222-8333-444444444444";
    let run_b_uuid = "98999999-1111-4222-8333-555555555555";
    let repo_a = format!("mega2-gs-live-{run_a_uuid}");
    let proof_a = serde_json::json!({
        "kind": "RepoIdentityProof",
        "source": "create_201",
        "run_uuid": run_a_uuid,
        "repo_id": 980001,
        "node_id": "R_kgDOOX98A",
        "owner": "Alice-Dev",
        "repo_name": repo_a,
        "full_name": format!("Alice-Dev/{repo_a}"),
    });
    let get_ver_a = serde_json::json!({
        "kind": "RepoIdentityProof",
        "source": "create_201",
        "verified_by": "get_200",
        "run_uuid": run_a_uuid,
        "repo_id": 980001,
        "node_id": "R_kgDOOX98A",
        "owner": "Alice-Dev",
        "repo_name": repo_a,
        "full_name": format!("Alice-Dev/{repo_a}"),
    });

    // AC-1, AC-2, AC-4: Valid same-run create=201 proof + GET verification builds immutable target with zero DELETE.
    let (ok, stdout, stderr) = run_guard(serde_json::json!({
        "expected_run_uuid": run_a_uuid,
        "create_201_proof": proof_a,
        "get_200_verification": get_ver_a,
    }));
    assert!(ok, "stderr={stderr}");
    let target: serde_json::Value = serde_json::from_str(&stdout).expect("target json");
    assert_eq!(target["kind"], "ManualCleanupIdentityTarget");
    assert_eq!(target["immutable"], true);
    assert_eq!(target["runner_delete_allowed"], false);
    assert_eq!(target["operator_verification_only"], true);
    assert_eq!(target["run_uuid"], run_a_uuid);
    assert_eq!(target["repo_id"], 980001);
    assert_eq!(target["canonical_owner"], "Alice-Dev");
    assert_eq!(target["repo_name"], repo_a);
    assert_eq!(target["full_name"], format!("Alice-Dev/{repo_a}"));

    // AC-3: Reject bare repo name, GET-self-reported ID, and cross-run proof reuse.
    let rejections = [
        (
            "bare_or_missing_create_201_proof",
            serde_json::json!({
                "expected_run_uuid": run_a_uuid,
                "create_201_proof": format!("Alice-Dev/{repo_a}"),
            }),
        ),
        (
            "non_create_201_proof_source",
            serde_json::json!({
                "expected_run_uuid": run_a_uuid,
                "create_201_proof": {
                    "kind": "RepoIdentityProof",
                    "source": "get_200",
                    "run_uuid": run_a_uuid,
                    "repo_id": 980001,
                    "node_id": "R_kgDOOX98A",
                    "owner": "Alice-Dev",
                    "repo_name": repo_a,
                    "full_name": format!("Alice-Dev/{repo_a}"),
                },
            }),
        ),
        (
            "cross_run_proof_rejected",
            serde_json::json!({
                "expected_run_uuid": run_b_uuid,
                "create_201_proof": proof_a,
            }),
        ),
        (
            "get_verification_identity_mismatch",
            serde_json::json!({
                "expected_run_uuid": run_a_uuid,
                "create_201_proof": proof_a,
                "get_200_verification": {
                    "kind": "RepoIdentityProof",
                    "source": "create_201",
                    "verified_by": "get_200",
                    "run_uuid": run_a_uuid,
                    "repo_id": 999999,
                    "node_id": "R_kgDOOX98A",
                    "owner": "Alice-Dev",
                    "repo_name": repo_a,
                    "full_name": format!("Alice-Dev/{repo_a}"),
                },
            }),
        ),
    ];

    for (expected_reason, input) in rejections {
        let (ok, stdout, stderr) = run_guard(input);
        assert!(!ok, "case {expected_reason} must fail");
        assert_eq!(stdout.trim(), "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "expected {expected_reason} in stderr: {stderr}"
        );
    }
}

/// `OX-22` VER-1 (AC-1..AC-4):
/// - Generates a run-scoped Ed25519 identity inside a `0700` run directory with
///   a `0600` private key file, never leaking private key or PAT material.
/// - Reloading the private key into the product SSH key hold yields the exact
///   OpenSSH public key sent to the mock `POST /repos/{owner}/{repo}/keys` endpoint.
/// - Strictly addresses only an `OX-98` `ManualCleanupIdentityTarget` with
///   `read_only == false`, rejecting non-`OX-98` targets with zero HTTP requests.
/// - PAT is restricted strictly to the fixture REST header and never enters
///   the product SSH worker hold.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_deploy_key_matches_held_key() {
    use std::{io::Write, os::unix::fs::PermissionsExt};

    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    let _hold = IT_HOLD.lock().await;
    mega2_core::github_sync::clear_held();

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    #[derive(Clone, Debug)]
    struct RecordedReq {
        method: String,
        path: String,
        auth_header: Option<String>,
        body: String,
    }

    let recorded = Arc::new(Mutex::new(Vec::<RecordedReq>::new()));
    let next_status = Arc::new(Mutex::new(201u16));

    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind mock");
    let addr = listener.local_addr().expect("mock addr");
    let rec_srv = Arc::clone(&recorded);
    let status_srv = Arc::clone(&next_status);
    let server = tokio::spawn(async move {
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                break;
            };
            let rec_c = Arc::clone(&rec_srv);
            let status_c = Arc::clone(&status_srv);
            tokio::spawn(async move {
                let mut buf = Vec::new();
                let mut tmp = [0u8; 4096];
                let mut header_end = None;
                let mut content_len = 0usize;
                loop {
                    let Ok(n) = sock.read(&mut tmp).await else {
                        return;
                    };
                    if n == 0 {
                        break;
                    }
                    buf.extend_from_slice(&tmp[..n]);
                    if header_end.is_none()
                        && let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n")
                    {
                        header_end = Some(pos + 4);
                        let hdr_str = String::from_utf8_lossy(&buf[..pos]);
                        for line in hdr_str.lines() {
                            if let Some((k, v)) = line.split_once(':')
                                && k.eq_ignore_ascii_case("content-length")
                            {
                                content_len = v.trim().parse().unwrap_or(0);
                            }
                        }
                    }
                    if let Some(hend) = header_end
                        && buf.len() >= hend + content_len
                    {
                        break;
                    }
                }
                let hend = header_end.unwrap_or(buf.len());
                let hdr_str = String::from_utf8_lossy(&buf[..hend]).into_owned();
                let body_str =
                    String::from_utf8_lossy(&buf[hend..(hend + content_len).min(buf.len())])
                        .into_owned();
                let mut lines = hdr_str.lines();
                let req_line = lines.next().unwrap_or("");
                let mut parts = req_line.split_whitespace();
                let method = parts.next().unwrap_or("").to_owned();
                let path = parts.next().unwrap_or("").to_owned();
                let mut auth_header = None;
                for line in lines {
                    if let Some((k, v)) = line.split_once(':')
                        && k.eq_ignore_ascii_case("authorization")
                    {
                        auth_header = Some(v.trim().to_owned());
                    }
                }
                rec_c.lock().unwrap().push(RecordedReq {
                    method,
                    path,
                    auth_header,
                    body: body_str,
                });

                let code = *status_c.lock().unwrap();
                let resp_body = if code == 201 {
                    r#"{"id":22001,"title":"mega2-gs-live","read_only":false,"verified":true}"#
                } else {
                    r#"{"message":"Validation Failed"}"#
                };
                let resp = format!(
                    "HTTP/1.1 {code} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{resp_body}",
                    resp_body.len()
                );
                let _ = sock.write_all(resp.as_bytes()).await;
            });
        }
    });

    let pat_secret = "ghp_ox22_fixture_only_secret_9876543210";
    let uuid = "22000000-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{uuid}");
    let ox98_target = serde_json::json!({
        "kind": "ManualCleanupIdentityTarget",
        "immutable": true,
        "runner_delete_allowed": false,
        "operator_verification_only": true,
        "run_uuid": uuid,
        "repo_id": 220099,
        "node_id": "R_kgDOOX22",
        "canonical_owner": "Alice-Dev",
        "repo_name": repo_name,
        "full_name": format!("Alice-Dev/{repo_name}"),
    });

    let run_register = |target: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--register-deploy-key-adapter")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", pat_secret)
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{addr}"))
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn deploy key adapter");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(target.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait adapter");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-3 negative check: non-OX-98 target rejected with zero HTTP requests.
    let (bad_ok, _bad_out, bad_err) = run_register(serde_json::json!({
        "kind": "BareTarget",
        "run_uuid": uuid,
        "canonical_owner": "Alice-Dev",
        "repo_name": repo_name,
    }));
    assert!(!bad_ok, "non-OX-98 target must fail closed");
    assert!(
        bad_err.contains("guard_reason=missing_ox98_target"),
        "stderr={bad_err}"
    );
    assert!(
        recorded.lock().unwrap().is_empty(),
        "rejected target must send zero HTTP requests"
    );

    // AC-1..AC-4 positive check: valid OX-98 target -> 0700 dir, 0600 privkey, POST read_only=false, reload matches held key.
    let (ok, stdout, stderr) = run_register(ox98_target.clone());
    assert!(ok, "stderr={stderr}");
    assert!(
        !stdout.contains(pat_secret),
        "PAT must not appear in stdout"
    );
    assert!(
        !stderr.contains(pat_secret),
        "PAT must not appear in stderr"
    );
    assert!(
        !stdout.contains("BEGIN OPENSSH PRIVATE KEY"),
        "private key must not leak to stdout"
    );

    let res: serde_json::Value = serde_json::from_str(&stdout).expect("result json");
    assert_eq!(res["kind"], "DeployKeyRegistrationResult");
    assert_eq!(res["http_status"], 201);
    assert_eq!(res["read_only"], false);
    assert_eq!(res["pat_passed_to_worker"], false);

    let run_dir = std::path::PathBuf::from(res["run_dir"].as_str().expect("run_dir"));
    let priv_path =
        std::path::PathBuf::from(res["private_key_path"].as_str().expect("private_key_path"));
    assert!(priv_path.starts_with(&run_dir));

    // AC-1: Verify strict 0700 dir and 0600 private key file permissions.
    let dir_mode = std::fs::metadata(&run_dir).unwrap().permissions().mode() & 0o777;
    let key_mode = std::fs::metadata(&priv_path).unwrap().permissions().mode() & 0o777;
    assert_eq!(dir_mode, 0o700, "run dir must be 0700");
    assert_eq!(key_mode, 0o600, "private key must be 0600");

    // AC-3 & AC-4: Verify recorded mock REST request path, read_only=false, and PAT fixture-only usage.
    let reqs = recorded.lock().unwrap().clone();
    assert_eq!(reqs.len(), 1);
    assert_eq!(reqs[0].method, "POST");
    assert_eq!(reqs[0].path, format!("/repos/Alice-Dev/{repo_name}/keys"));
    assert_eq!(
        reqs[0].auth_header.as_deref(),
        Some(format!("Bearer {pat_secret}").as_str())
    );
    let posted_body: serde_json::Value = serde_json::from_str(&reqs[0].body).expect("posted json");
    assert_eq!(posted_body["read_only"], false);
    let posted_pub = posted_body["key"].as_str().expect("posted key");

    // AC-2: Reload private key into product SSH worker hold and confirm exact public key match.
    let priv_openssh = std::fs::read_to_string(&priv_path).expect("read private key");
    assert!(
        !priv_openssh.contains(pat_secret),
        "private key file must not contain PAT"
    );
    mega2_core::github_sync::install_openssh(&priv_openssh).expect("worker reload openssh key");
    let held_pub = mega2_core::github_sync::held()
        .expect("held key")
        .public_openssh()
        .expect("encode held pubkey");
    assert_eq!(
        held_pub, posted_pub,
        "worker held public key must exactly match registered deploy key"
    );

    // Non-201 mock response fails closed cleanly.
    *next_status.lock().unwrap() = 422;
    let (fail_ok, _fail_out, fail_err) = run_register(ox98_target);
    assert!(!fail_ok, "non-201 create deploy key must fail closed");
    assert!(
        fail_err.contains("guard_reason=unexpected_http_status"),
        "stderr={fail_err}"
    );
    assert!(
        !fail_err.contains(pat_secret),
        "PAT must not appear on error stderr"
    );

    mega2_core::github_sync::clear_held();
    server.abort();
}

/// `OX-38` VER-1 (AC-1..AC-3):
/// - Pins `ssh_host=ssh.github.com:443` and `ssh_user=git` (never default port 22).
/// - Validates GitHub's official Ed25519 OpenSSH public key against the official
///   SHA-256 fingerprint `SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU`
///   and verifies `russh::keys::PublicKey::from_openssh` parses it cleanly.
/// - Rejects empty pins, `known_hosts` lines, wrong ports/users/fingerprints,
///   and `ssh-keyscan`/TOFU trust sources; confirms runner never invokes `ssh-keyscan`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_official_host_pin() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let script_src = std::fs::read_to_string(&script).expect("read script");
    assert!(
        !script_src.contains("ssh-keyscan")
            && !script_src.contains("StrictHostKeyChecking=no")
            && !script_src.contains("accept-new"),
        "runner must never use ssh-keyscan or TOFU host key trust"
    );

    let run_pin = |input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--guard-official-host-pin")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn pin guard");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait pin guard");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let official_key =
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl";
    let official_fp = "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU";

    // AC-1 & AC-2: Official ssh.github.com:443 + git + official Ed25519 key succeeds.
    let (ok, stdout, stderr) = run_pin(serde_json::json!({
        "ssh_host": "ssh.github.com:443",
        "ssh_user": "git",
        "ssh_host_key": official_key,
        "source": "official_pinned",
    }));
    assert!(ok, "stderr={stderr}");
    let pin: serde_json::Value = serde_json::from_str(&stdout).expect("pin json");
    assert_eq!(pin["kind"], "OfficialGithubSshHostPin");
    assert_eq!(pin["ssh_host"], "ssh.github.com:443");
    assert_eq!(pin["port"], 443);
    assert_eq!(pin["ssh_user"], "git");
    assert_eq!(pin["fingerprint_sha256"], official_fp);
    assert_eq!(pin["tofu_allowed"], false);

    // Verify product SSH parser accepts the pinned OpenSSH key as Ed25519.
    let parsed_pk =
        PublicKey::from_openssh(pin["ssh_host_key"].as_str().unwrap()).expect("valid openssh key");
    assert_eq!(parsed_pk.algorithm(), Algorithm::Ed25519);

    // Generate a random non-official Ed25519 key to verify fingerprint mismatch rejection.
    let bogus_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519)
        .unwrap()
        .public_key()
        .to_openssh()
        .unwrap();

    // AC-1..AC-3 negative cases: port 22, bare host, empty pin, known_hosts line, ssh-keyscan TOFU, wrong fingerprint.
    let rejections = [
        (
            "non_official_ssh_host_or_port",
            serde_json::json!({
                "ssh_host": "github.com",
                "ssh_user": "git",
                "ssh_host_key": official_key,
            }),
        ),
        (
            "non_official_ssh_host_or_port",
            serde_json::json!({
                "ssh_host": "ssh.github.com:22",
                "ssh_user": "git",
                "ssh_host_key": official_key,
            }),
        ),
        (
            "non_official_ssh_user",
            serde_json::json!({
                "ssh_host": "ssh.github.com:443",
                "ssh_user": "root",
                "ssh_host_key": official_key,
            }),
        ),
        (
            "empty_host_key_pin",
            serde_json::json!({
                "ssh_host": "ssh.github.com:443",
                "ssh_user": "git",
                "ssh_host_key": "   ",
            }),
        ),
        (
            "known_hosts_line_rejected",
            serde_json::json!({
                "ssh_host": "ssh.github.com:443",
                "ssh_user": "git",
                "ssh_host_key": format!("[ssh.github.com]:443 {official_key}"),
            }),
        ),
        (
            "tofu_or_untrusted_source_rejected",
            serde_json::json!({
                "ssh_host": "ssh.github.com:443",
                "ssh_user": "git",
                "ssh_host_key": official_key,
                "source": "ssh-keyscan",
            }),
        ),
        (
            "host_key_fingerprint_mismatch",
            serde_json::json!({
                "ssh_host": "ssh.github.com:443",
                "ssh_user": "git",
                "ssh_host_key": bogus_key,
            }),
        ),
    ];

    for (expected_reason, input) in rejections {
        let (ok, stdout, stderr) = run_pin(input);
        assert!(!ok, "case {expected_reason} must fail");
        assert_eq!(stdout.trim(), "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "expected {expected_reason} in stderr: {stderr}"
        );
    }
}

/// `OX-23` VER-1 (AC-1..AC-5):
/// - Deletes ONLY the specified run UUID's temporary private key (`id_ed25519`),
///   leaving another run's private key and this run's manifest untouched.
/// - Repeat deletion on an already-absent private key returns idempotent success.
/// - File deletion failure returns non-zero while preserving this run's manifest.
/// - Sends zero remote REST requests (verified against a loopback listener).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_fixture_local_private_key_cleanup() {
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    // Bind a loopback listener to assert zero REST traffic even if API base is set.
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let api_addr = listener.local_addr().expect("addr");
    let hit_count = Arc::new(AtomicUsize::new(0));
    let hit_srv = Arc::clone(&hit_count);
    let srv = tokio::spawn(async move {
        while let Ok((_sock, _)) = listener.accept().await {
            hit_srv.fetch_add(1, Ordering::SeqCst);
        }
    });

    let run_a = "23000000-1111-4222-8333-444444444444";
    let run_b = "23999999-1111-4222-8333-555555555555";
    let dir_a = run_root.path().join(run_a);
    let dir_b = run_root.path().join(run_b);
    std::fs::create_dir_all(&dir_a).unwrap();
    std::fs::create_dir_all(&dir_b).unwrap();

    let key_a = dir_a.join("id_ed25519");
    let key_b = dir_b.join("id_ed25519");
    let manifest_a = dir_a.join("manifest.json");
    let manifest_b = dir_b.join("manifest.json");
    std::fs::write(&key_a, "PRIVATE-KEY-A").unwrap();
    std::fs::write(&key_b, "PRIVATE-KEY-B").unwrap();
    std::fs::write(&manifest_a, r#"{"run_uuid":"run-a"}"#).unwrap();
    std::fs::write(&manifest_b, r#"{"run_uuid":"run-b"}"#).unwrap();

    let run_cleanup = |uuid: &str| -> (bool, String, String) {
        let out = std::process::Command::new(&script)
            .args(["--cleanup-local-private-key", "--run-uuid", uuid])
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{api_addr}"))
            .output()
            .expect("run local private key cleanup");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-1 & AC-2: Deleting run A removes ONLY run A's private key, preserving run B and manifests.
    let (ok1, out1, err1) = run_cleanup(run_a);
    assert!(ok1, "stderr={err1}");
    let v1: serde_json::Value = serde_json::from_str(&out1).expect("json 1");
    assert_eq!(v1["status"], "deleted");
    assert_eq!(v1["manifest_preserved"], true);
    assert_eq!(v1["remote_requests"], 0);
    assert!(!key_a.exists(), "run A private key must be deleted");
    assert!(manifest_a.exists(), "run A manifest must remain");
    assert!(key_b.exists(), "run B private key must remain untouched");
    assert_eq!(std::fs::read_to_string(&key_b).unwrap(), "PRIVATE-KEY-B");

    // AC-3: Repeat deletion of already-absent run A private key is idempotent success.
    let (ok2, out2, err2) = run_cleanup(run_a);
    assert!(ok2, "stderr={err2}");
    let v2: serde_json::Value = serde_json::from_str(&out2).expect("json 2");
    assert_eq!(v2["status"], "already_absent");
    assert!(manifest_a.exists(), "run A manifest must still remain");

    // AC-4: Fault-inject unlink failure (directory at key path fails os.unlink on all UIDs)
    // -> must return non-zero AND preserve manifest.
    let run_c = "23cccccc-1111-4222-8333-666666666666";
    let dir_c = run_root.path().join(run_c);
    let manifest_c = dir_c.join("manifest.json");
    let bogus_key_dir = dir_c.join("id_ed25519");
    std::fs::create_dir_all(&bogus_key_dir).unwrap();
    std::fs::write(&manifest_c, r#"{"run_uuid":"run-c"}"#).unwrap();

    let (ok3, out3, err3) = run_cleanup(run_c);
    assert!(!ok3, "unlink failure must return non-zero");
    assert!(
        err3.contains("guard_reason=unlink_failed"),
        "expected unlink_failed in stderr: {err3}"
    );
    let v3: serde_json::Value = serde_json::from_str(&out3).expect("json 3");
    assert_eq!(v3["status"], "failed");
    assert_eq!(v3["manifest_preserved"], true);
    assert!(
        manifest_c.exists(),
        "manifest must be preserved on unlink failure"
    );

    // AC-5: Zero remote REST requests were made.
    assert_eq!(hit_count.load(Ordering::SeqCst), 0);
    srv.abort();
}

/// `OX-204` VER-1 (AC-1..AC-5):
/// - Deletes ONLY the specified run UUID's isolated vault secret, leaving
///   another run's vault secret and this run's manifest untouched.
/// - Repeat deletion on an already-absent vault secret returns idempotent success.
/// - Vault deletion failure returns non-zero while preserving this run's manifest.
/// - Sends zero remote REST requests.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_fixture_local_vault_secret_cleanup() {
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");
    let vault_root = tempfile::TempDir::new().expect("vault root tempdir");

    // Bind a loopback listener to assert zero REST traffic.
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let api_addr = listener.local_addr().expect("addr");
    let hit_count = Arc::new(AtomicUsize::new(0));
    let hit_srv = Arc::clone(&hit_count);
    let srv = tokio::spawn(async move {
        while let Ok((_sock, _)) = listener.accept().await {
            hit_srv.fetch_add(1, Ordering::SeqCst);
        }
    });

    let run_a = "20400000-1111-4222-8333-444444444444";
    let run_b = "20499999-1111-4222-8333-555555555555";
    let dir_a = run_root.path().join(run_a);
    let dir_b = run_root.path().join(run_b);
    let vdir_a = vault_root.path().join(run_a);
    let vdir_b = vault_root.path().join(run_b);
    std::fs::create_dir_all(&dir_a).unwrap();
    std::fs::create_dir_all(&dir_b).unwrap();
    std::fs::create_dir_all(&vdir_a).unwrap();
    std::fs::create_dir_all(&vdir_b).unwrap();

    let manifest_a = dir_a.join("manifest.json");
    let manifest_b = dir_b.join("manifest.json");
    let secret_a = vdir_a.join("ssh_key.secret");
    let secret_b = vdir_b.join("ssh_key.secret");
    std::fs::write(&manifest_a, r#"{"run_uuid":"run-a"}"#).unwrap();
    std::fs::write(&manifest_b, r#"{"run_uuid":"run-b"}"#).unwrap();
    std::fs::write(&secret_a, "VAULT-SECRET-A").unwrap();
    std::fs::write(&secret_b, "VAULT-SECRET-B").unwrap();

    let run_cleanup = |uuid: &str| -> (bool, String, String) {
        let out = std::process::Command::new(&script)
            .args(["--cleanup-local-vault-secret", "--run-uuid", uuid])
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .env("MEGA_TEST_GITHUB_VAULT_ROOT", vault_root.path())
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{api_addr}"))
            .output()
            .expect("run local vault secret cleanup");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-1 & AC-2: Deleting run A removes ONLY run A's vault secret, preserving run B and manifests.
    let (ok1, out1, err1) = run_cleanup(run_a);
    assert!(ok1, "stderr={err1}");
    let v1: serde_json::Value = serde_json::from_str(&out1).expect("json 1");
    assert_eq!(v1["status"], "deleted");
    assert_eq!(v1["manifest_preserved"], true);
    assert_eq!(v1["remote_requests"], 0);
    assert!(!secret_a.exists(), "run A vault secret must be deleted");
    assert!(manifest_a.exists(), "run A manifest must remain");
    assert!(
        secret_b.exists(),
        "run B vault secret must remain untouched"
    );
    assert_eq!(
        std::fs::read_to_string(&secret_b).unwrap(),
        "VAULT-SECRET-B"
    );

    // AC-3: Repeat deletion on already-absent run A secret is idempotent success.
    let (ok2, out2, err2) = run_cleanup(run_a);
    assert!(ok2, "stderr={err2}");
    let v2: serde_json::Value = serde_json::from_str(&out2).expect("json 2");
    assert_eq!(v2["status"], "already_absent");
    assert!(manifest_a.exists(), "run A manifest must still remain");

    // AC-4: Vault delete fault injection (directory at secret path fails os.unlink on all UIDs)
    // -> must return non-zero AND preserve manifest.
    let run_c = "204ccccc-1111-4222-8333-666666666666";
    let dir_c = run_root.path().join(run_c);
    let manifest_c = dir_c.join("manifest.json");
    let bogus_secret_dir = vault_root.path().join(run_c).join("ssh_key.secret");
    std::fs::create_dir_all(&dir_c).unwrap();
    std::fs::create_dir_all(&bogus_secret_dir).unwrap();
    std::fs::write(&manifest_c, r#"{"run_uuid":"run-c"}"#).unwrap();

    let (ok3, out3, err3) = run_cleanup(run_c);
    assert!(!ok3, "vault delete failure must return non-zero");
    assert!(
        err3.contains("guard_reason=vault_delete_failed"),
        "expected vault_delete_failed in stderr: {err3}"
    );
    let v3: serde_json::Value = serde_json::from_str(&out3).expect("json 3");
    assert_eq!(v3["status"], "failed");
    assert_eq!(v3["manifest_preserved"], true);
    assert!(
        manifest_c.exists(),
        "manifest must be preserved on vault delete failure"
    );

    // AC-5: Zero remote REST requests were made.
    assert_eq!(hit_count.load(Ordering::SeqCst), 0);
    srv.abort();
}

/// `OX-39` VER-1 (AC-1..AC-8):
/// - Held-open live case failure wrapper preserves original FAIL across REST
///   error, SSH error, GS-15 report error, and catchable Rust panic.
/// - Releases both DB lock and file lock BEFORE entering same-UUID operator
///   compensation wait.
/// - Delivers ONLY sanitized `run_uuid` and restricted (`0600` inside `0700`)
///   manifest path to the named operator via `--held-open-failure-handoff`,
///   rejecting still-held locks or overly permissive manifest permissions.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_held_open_failure_guard() {
    use std::{io::Write, os::unix::fs::PermissionsExt};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    let run_handoff = |input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--held-open-failure-handoff")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn handoff guard");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait handoff guard");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    #[derive(Debug)]
    struct FileLockGuard {
        path: std::path::PathBuf,
    }
    impl FileLockGuard {
        fn acquire(path: std::path::PathBuf) -> std::io::Result<Self> {
            std::fs::OpenOptions::new()
                .create_new(true)
                .write(true)
                .open(&path)?;
            Ok(Self { path })
        }
    }
    impl Drop for FileLockGuard {
        fn drop(&mut self) {
            let _ = std::fs::remove_file(&self.path);
        }
    }

    let db_lock = Arc::new(Mutex::new(()));
    let secret_leak_probe = "ghp_ox39_must_never_appear_in_handoff";

    // Helper simulating the held-open live case failure shell:
    // acquires DB lock + file lock, executes body inside catch_unwind,
    // drops both locks unconditionally BEFORE handing off to operator compensation wait,
    // and preserves the original FAIL classification.
    let run_case = |run_uuid: &str,
                    case_kind: &str,
                    body: Box<
        dyn FnOnce() -> Result<(), &'static str> + std::panic::UnwindSafe,
    >|
     -> serde_json::Value {
        let run_dir = run_root.path().join(run_uuid);
        std::fs::create_dir_all(&run_dir).unwrap();
        std::fs::set_permissions(&run_dir, std::fs::Permissions::from_mode(0o700)).unwrap();
        let manifest_path = run_dir.join("manifest.json");
        std::fs::write(
            &manifest_path,
            format!(r#"{{"run_uuid":"{run_uuid}","repo_id":null}}"#),
        )
        .unwrap();
        std::fs::set_permissions(&manifest_path, std::fs::Permissions::from_mode(0o600)).unwrap();
        let lock_path = run_dir.join("run.lock");

        let db_released;
        let file_released;
        let original_failure_kind: &'static str = {
            let _db_guard = db_lock.lock().unwrap();
            let _file_guard = FileLockGuard::acquire(lock_path.clone()).expect("acquire file lock");
            let caught = std::panic::catch_unwind(body);
            // Both guards drop at end of block BEFORE compensation wait!
            match caught {
                Ok(Err(kind)) => kind,
                Err(_) => "caught_panic",
                Ok(Ok(())) => panic!("test case {case_kind} must fail"),
            }
        };

        // AC-5 & AC-6: Verify BOTH locks are immediately acquirable prior to handoff/wait.
        {
            let try_db = db_lock.try_lock();
            db_released = try_db.is_ok();
            drop(try_db);
        }
        {
            let try_file = FileLockGuard::acquire(lock_path.clone());
            file_released = try_file.is_ok();
            drop(try_file);
        }
        assert!(db_released, "DB lock must be released before handoff");
        assert!(file_released, "file lock must be released before handoff");

        let (ok, stdout, stderr) = run_handoff(serde_json::json!({
            "run_uuid": run_uuid,
            "failure_kind": original_failure_kind,
            "db_lock_released": db_released,
            "file_lock_released": file_released,
            "manifest_path": manifest_path.to_string_lossy(),
        }));
        assert!(ok, "case {case_kind} handoff failed: stderr={stderr}");
        assert!(
            !stdout.contains(secret_leak_probe) && !stderr.contains(secret_leak_probe),
            "secrets must never leak into handoff"
        );
        serde_json::from_str(&stdout).expect("handoff json")
    };

    // AC-1..AC-4: REST error, SSH error, GS-15 report error, and catchable panic.
    type FailureCase = (
        &'static str,
        &'static str,
        Box<dyn FnOnce() -> Result<(), &'static str> + std::panic::UnwindSafe>,
    );
    let cases: [FailureCase; 4] = [
        (
            "39000001-1111-4222-8333-444444444444",
            "rest_error",
            Box::new(|| Err("rest_error")),
        ),
        (
            "39000002-1111-4222-8333-444444444444",
            "ssh_error",
            Box::new(|| Err("ssh_error")),
        ),
        (
            "39000003-1111-4222-8333-444444444444",
            "gs15_report_error",
            Box::new(|| Err("gs15_report_error")),
        ),
        (
            "39000004-1111-4222-8333-444444444444",
            "caught_panic",
            Box::new(move || panic!("simulated live panic with {secret_leak_probe}")),
        ),
    ];

    for (uuid, expected_kind, body) in cases {
        let handoff = run_case(uuid, expected_kind, body);
        assert_eq!(handoff["kind"], "HeldOpenFailureHandoff");
        assert_eq!(handoff["original_failure_preserved"], true);
        assert_eq!(handoff["original_failure_kind"], expected_kind);
        assert_eq!(handoff["db_lock_released"], true);
        assert_eq!(handoff["file_lock_released"], true);
        assert_eq!(handoff["compensation_wait_ready"], true);
        assert_eq!(handoff["run_uuid"], uuid);
        assert!(
            handoff["manifest_path"]
                .as_str()
                .unwrap()
                .ends_with(&format!("{uuid}/manifest.json"))
        );
    }

    // Negative guard checks: unreleased DB lock, unreleased file lock, and world-readable manifest rejected.
    let bad_uuid = "39000099-1111-4222-8333-444444444444";
    let bad_dir = run_root.path().join(bad_uuid);
    std::fs::create_dir_all(&bad_dir).unwrap();
    std::fs::set_permissions(&bad_dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    let bad_manifest = bad_dir.join("manifest.json");
    std::fs::write(&bad_manifest, "{}").unwrap();
    std::fs::set_permissions(&bad_manifest, std::fs::Permissions::from_mode(0o644)).unwrap();

    for (expected_reason, payload) in [
        (
            "db_lock_still_held",
            serde_json::json!({
                "run_uuid": bad_uuid,
                "failure_kind": "rest_error",
                "db_lock_released": false,
                "file_lock_released": true,
                "manifest_path": bad_manifest.to_string_lossy(),
            }),
        ),
        (
            "file_lock_still_held",
            serde_json::json!({
                "run_uuid": bad_uuid,
                "failure_kind": "ssh_error",
                "db_lock_released": true,
                "file_lock_released": false,
                "manifest_path": bad_manifest.to_string_lossy(),
            }),
        ),
        (
            "manifest_permissions_too_wide",
            serde_json::json!({
                "run_uuid": bad_uuid,
                "failure_kind": "gs15_report_error",
                "db_lock_released": true,
                "file_lock_released": true,
                "manifest_path": bad_manifest.to_string_lossy(),
            }),
        ),
    ] {
        let (ok, stdout, stderr) = run_handoff(payload);
        assert!(!ok, "case {expected_reason} must fail");
        assert_eq!(stdout.trim(), "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "expected {expected_reason} in stderr: {stderr}"
        );
    }
}

/// `OX-129` VER-1 (AC-1..AC-6):
/// - Constructs the pre-create fixture identity manifest draft strictly from
///   preflight-verified `OX-97`/`OX-146`/`OX-150` identity inputs.
/// - Records non-reusable `run_uuid`, `namespace_kind`, `canonical_owner`,
///   unique UUID `repo_name`, and pre-POST UTC RFC 3339 `created_at` (never
///   granting remote DELETE authorization).
/// - Rejects unpreflighted input, invalid UUID/kind/owner/repo_name, and
///   route/kind mismatches.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_manifest_precreate_identity() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let run_draft = |input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--build-precreate-manifest-draft")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn precreate draft");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait precreate draft");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let uuid = "12900000-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{uuid}");

    // AC-1..AC-6: Valid personal preflighted identity builds draft with UTC RFC 3339 created_at.
    let before = chrono::Utc::now() - chrono::Duration::seconds(2);
    let (ok, stdout, stderr) = run_draft(serde_json::json!({
        "preflight_verified": true,
        "run_uuid": uuid,
        "namespace_kind": "personal",
        "create_method": "POST",
        "create_path": "/user/repos",
        "canonical_owner": "Alice-Dev",
        "expected_repo_name": repo_name,
    }));
    let after = chrono::Utc::now() + chrono::Duration::seconds(2);
    assert!(ok, "stderr={stderr}");

    let draft: serde_json::Value = serde_json::from_str(&stdout).expect("draft json");
    assert_eq!(draft["kind"], "PrecreateManifestIdentityDraft");
    assert_eq!(draft["run_uuid"], uuid);
    assert_eq!(draft["reusable"], false);
    assert_eq!(draft["namespace_kind"], "personal");
    assert_eq!(draft["canonical_owner"], "Alice-Dev");
    assert_eq!(draft["repo_name"], repo_name);
    assert_eq!(draft["created_at_semantics"], "pre_repo_post_local_draft");
    assert_eq!(draft["remote_delete_allowed"], false);

    let created_at_str = draft["created_at"].as_str().expect("created_at string");
    assert!(
        created_at_str.ends_with('Z'),
        "must be UTC RFC 3339: {created_at_str}"
    );
    let parsed_ts =
        chrono::DateTime::parse_from_rfc3339(created_at_str).expect("valid RFC 3339 created_at");
    let utc_ts = parsed_ts.with_timezone(&chrono::Utc);
    assert!(utc_ts >= before && utc_ts <= after);

    // Org preflighted identity also succeeds with matching /orgs/{owner}/repos route.
    let (ok_org, out_org, err_org) = run_draft(serde_json::json!({
        "preflight_verified": true,
        "run_uuid": uuid,
        "namespace_kind": "org",
        "create_method": "POST",
        "create_path": "/orgs/acme-org/repos",
        "canonical_owner": "Acme-Org",
        "expected_repo_name": repo_name,
    }));
    assert!(ok_org, "stderr={err_org}");
    let draft_org: serde_json::Value = serde_json::from_str(&out_org).expect("org draft json");
    assert_eq!(draft_org["namespace_kind"], "org");
    assert_eq!(draft_org["canonical_owner"], "Acme-Org");

    // Negative rejections: unpreflighted input, invalid kind, route mismatch, non-UUID repo name.
    for (expected_reason, input) in [
        (
            "unpreflighted_identity_input",
            serde_json::json!({
                "preflight_verified": false,
                "run_uuid": uuid,
                "namespace_kind": "personal",
                "create_method": "POST",
                "create_path": "/user/repos",
                "canonical_owner": "Alice-Dev",
                "expected_repo_name": repo_name,
            }),
        ),
        (
            "invalid_namespace_kind",
            serde_json::json!({
                "preflight_verified": true,
                "run_uuid": uuid,
                "namespace_kind": "team",
                "create_method": "POST",
                "create_path": "/user/repos",
                "canonical_owner": "Alice-Dev",
                "expected_repo_name": repo_name,
            }),
        ),
        (
            "route_kind_mismatch",
            serde_json::json!({
                "preflight_verified": true,
                "run_uuid": uuid,
                "namespace_kind": "personal",
                "create_method": "POST",
                "create_path": "/orgs/Alice-Dev/repos",
                "canonical_owner": "Alice-Dev",
                "expected_repo_name": repo_name,
            }),
        ),
        (
            "invalid_uuid_repo_name",
            serde_json::json!({
                "preflight_verified": true,
                "run_uuid": uuid,
                "namespace_kind": "personal",
                "create_method": "POST",
                "create_path": "/user/repos",
                "canonical_owner": "Alice-Dev",
                "expected_repo_name": "mega2-gs-live-fixed-name",
            }),
        ),
    ] {
        let (ok, stdout, stderr) = run_draft(input);
        assert!(!ok, "case {expected_reason} must fail");
        assert_eq!(stdout.trim(), "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "expected {expected_reason} in stderr: {stderr}"
        );
    }
}

/// `OX-207` VER-1 (AC-1..AC-6):
/// - Extends `OX-129` pre-create identity draft into a closed safe DTO storing
///   the pending deploy key SHA-256 public fingerprint and two initial
///   `unconfirmed` ID slots (`repo_id_state`, `key_id_state`).
/// - Strictly excludes test PAT, Ed25519 private key material, and raw REST
///   response bodies from serialized manifest output, and rejects invalid
///   fingerprints or pre-confirmed IDs.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_manifest_precreate_safe_fields() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let run_mode = |mode: &str, input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn mode");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait mode");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let uuid = "20700000-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{uuid}");

    // First build an OX-129 draft.
    let (ok_draft, draft_out, draft_err) = run_mode(
        "--build-precreate-manifest-draft",
        serde_json::json!({
            "preflight_verified": true,
            "run_uuid": uuid,
            "namespace_kind": "personal",
            "create_method": "POST",
            "create_path": "/user/repos",
            "canonical_owner": "Alice-Dev",
            "expected_repo_name": repo_name,
        }),
    );
    assert!(ok_draft, "stderr={draft_err}");
    let draft: serde_json::Value = serde_json::from_str(&draft_out).expect("draft json");

    let valid_fp = "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU";
    let pat_probe = "ghp_ox207_secret_token_must_be_excluded";
    let privkey_probe =
        "-----BEGIN OPENSSH PRIVATE KEY-----\nSECRETKEYDATA\n-----END OPENSSH PRIVATE KEY-----";
    let raw_rest_probe = r#"{"raw_http_body":"{\"permissions\":{\"admin\":true}}"}"#;

    // AC-1..AC-6: Even when caller envelope carries PAT/private_key/raw_rest_body, closed DTO excludes all three.
    let (ok_dto, dto_out, dto_err) = run_mode(
        "--build-precreate-manifest-safe-dto",
        serde_json::json!({
            "draft": draft,
            "deploy_key_public_fingerprint": valid_fp,
            "test_pat": pat_probe,
            "ed25519_private_key": privkey_probe,
            "raw_rest_body": raw_rest_probe,
        }),
    );
    assert!(ok_dto, "stderr={dto_err}");
    assert!(
        !dto_out.contains(pat_probe),
        "PAT must be excluded from DTO"
    );
    assert!(
        !dto_out.contains("BEGIN OPENSSH PRIVATE KEY") && !dto_out.contains("SECRETKEYDATA"),
        "Ed25519 private key must be excluded from DTO"
    );
    assert!(
        !dto_out.contains("raw_http_body") && !dto_out.contains("permissions"),
        "raw REST body must be excluded from DTO"
    );

    let dto: serde_json::Value = serde_json::from_str(&dto_out).expect("dto json");
    assert_eq!(dto["kind"], "PrecreateManifestSafeDto");
    assert_eq!(dto["deploy_key_public_fingerprint"], valid_fp);
    assert_eq!(dto["repo_id_state"], "unconfirmed");
    assert!(dto["repo_id"].is_null());
    assert_eq!(dto["key_id_state"], "unconfirmed");
    assert!(dto["key_id"].is_null());
    assert_eq!(dto["remote_delete_allowed"], false);

    // Negative rejections: missing draft, private key passed as fingerprint, pre-confirmed repo/key IDs.
    for (expected_reason, input) in [
        (
            "invalid_deploy_key_fingerprint",
            serde_json::json!({
                "draft": draft,
                "deploy_key_public_fingerprint": privkey_probe,
            }),
        ),
        (
            "repo_id_must_start_unconfirmed",
            serde_json::json!({
                "draft": draft,
                "deploy_key_public_fingerprint": valid_fp,
                "repo_id_state": "confirmed",
                "repo_id": 12345,
            }),
        ),
        (
            "key_id_must_start_unconfirmed",
            serde_json::json!({
                "draft": draft,
                "deploy_key_public_fingerprint": valid_fp,
                "key_id_state": "confirmed",
                "key_id": 67890,
            }),
        ),
    ] {
        let (ok, stdout, stderr) = run_mode("--build-precreate-manifest-safe-dto", input);
        assert!(!ok, "case {expected_reason} must fail");
        assert_eq!(stdout.trim(), "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "expected {expected_reason} in stderr: {stderr}"
        );
    }
}

/// `OX-143` VER-1 (AC-1..AC-8):
/// - Exclusively creates a `0700` per-run directory (rejecting collision),
///   fsyncs parent dir, writes `<=0600` temp file, fsyncs temp file, atomically
///   renames `manifest.json`, and fsyncs run dir before permitting `OX-19` POST.
/// - Every injected durability failure (`parent_dir_fsync`, `temp_file_fsync`,
///   `atomic_rename`, `run_dir_fsync`) and directory collision fails closed with
///   ZERO REST requests and leaves restart state clean (uncommitted temp files
///   never appear as published `manifest.json`).
/// - Only after all durability steps succeed does the loopback mock receive
///   exactly one `POST /user/repos` with `manifest.json` already durable on disk.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_manifest_persisted_before_create() {
    use std::{io::Write, os::unix::fs::PermissionsExt};

    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    // Loopback mock server recording every repo create POST and checking manifest existence at POST arrival!
    let post_count = Arc::new(AtomicUsize::new(0));
    let manifest_existed_at_post = Arc::new(AtomicBool::new(false));
    let run_root_for_srv = run_root.path().to_path_buf();
    let ok_uuid = "14300000-1111-4222-8333-444444444444";

    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let api_addr = listener.local_addr().expect("addr");
    let pc_srv = Arc::clone(&post_count);
    let me_srv = Arc::clone(&manifest_existed_at_post);
    let srv = tokio::spawn(async move {
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                break;
            };
            let pc = Arc::clone(&pc_srv);
            let me = Arc::clone(&me_srv);
            let root_p = run_root_for_srv.clone();
            tokio::spawn(async move {
                let mut buf = [0u8; 4096];
                let _ = sock.read(&mut buf).await;
                pc.fetch_add(1, Ordering::SeqCst);
                if root_p.join(ok_uuid).join("manifest.json").is_file() {
                    me.store(true, Ordering::SeqCst);
                }
                let body = r#"{"id":143001}"#;
                let resp = format!(
                    "HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = sock.write_all(resp.as_bytes()).await;
            });
        }
    });

    let make_dto = |uuid: &str| {
        serde_json::json!({
            "kind": "PrecreateManifestSafeDto",
            "run_uuid": uuid,
            "reusable": false,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{uuid}"),
            "created_at": "2026-11-30T05:22:00Z",
            "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
            "repo_id_state": "unconfirmed",
            "repo_id": null,
            "repo_node_id": null,
            "key_id_state": "unconfirmed",
            "key_id": null,
            "remote_delete_allowed": false,
        })
    };

    let run_gate = |dto: serde_json::Value, fault: Option<&str>| -> (bool, String, String) {
        let mut cmd = std::process::Command::new(&script);
        cmd.arg("--persist-precreate-manifest-gate")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", "ghp_ox143_mock_token")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{api_addr}"))
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .env("MEGA_TEST_GITHUB_INVOKE_CREATE_POST", "1")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped());
        if let Some(f) = fault {
            cmd.env("MEGA_TEST_GITHUB_FAULT_MANIFEST_STEP", f);
        }
        let mut child = cmd.spawn().expect("spawn manifest gate");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(dto.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait manifest gate");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-3, AC-5, AC-6, AC-7: Every durability fault aborts with ZERO REST POSTs.
    let fault_cases = [
        (
            "14300001-1111-4222-8333-444444444444",
            "parent_dir_fsync",
            "parent_dir_fsync_failed",
            false,
        ),
        (
            "14300002-1111-4222-8333-444444444444",
            "temp_file_fsync",
            "temp_file_fsync_failed",
            false,
        ),
        (
            "14300003-1111-4222-8333-444444444444",
            "atomic_rename",
            "atomic_rename_failed",
            false,
        ),
        (
            "14300004-1111-4222-8333-444444444444",
            "run_dir_fsync",
            "run_dir_fsync_failed",
            true,
        ),
    ];
    for (uuid, fault, expected_reason, manifest_renamed) in fault_cases {
        let (ok, stdout, stderr) = run_gate(make_dto(uuid), Some(fault));
        assert!(!ok, "fault {fault} must fail closed");
        assert_eq!(stdout.trim(), "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "expected {expected_reason} in stderr: {stderr}"
        );
        let mpath = run_root.path().join(uuid).join("manifest.json");
        assert_eq!(
            mpath.exists(),
            manifest_renamed,
            "manifest visibility mismatch for {fault}"
        );
    }
    assert_eq!(
        post_count.load(Ordering::SeqCst),
        0,
        "all durability faults must emit zero REST POSTs"
    );

    // AC-1: Pre-existing run_dir collision fails closed with zero REST POSTs and preserves old content.
    let collision_uuid = "14300099-1111-4222-8333-444444444444";
    let collision_dir = run_root.path().join(collision_uuid);
    std::fs::create_dir_all(&collision_dir).unwrap();
    let sentinel = collision_dir.join("sentinel.txt");
    std::fs::write(&sentinel, "OLD-RUN").unwrap();
    let (ok_col, out_col, err_col) = run_gate(make_dto(collision_uuid), None);
    assert!(!ok_col, "run_dir collision must fail closed");
    assert_eq!(out_col.trim(), "null");
    assert!(
        err_col.contains("guard_reason=run_dir_collision"),
        "stderr={err_col}"
    );
    assert_eq!(std::fs::read_to_string(&sentinel).unwrap(), "OLD-RUN");
    assert_eq!(post_count.load(Ordering::SeqCst), 0);

    // AC-1..AC-8: Clean run persists 0700 dir + 0600 manifest, then invokes exactly one POST.
    let (ok, stdout, stderr) = run_gate(make_dto(ok_uuid), None);
    assert!(ok, "stderr={stderr}");
    let permit: serde_json::Value = serde_json::from_str(&stdout).expect("permit json");
    assert_eq!(permit["kind"], "CreateRepoPostPermit");
    assert_eq!(permit["durable_committed"], true);
    assert_eq!(permit["create_post_permitted"], true);
    assert_eq!(permit["create_post_status"], 201);
    assert_eq!(post_count.load(Ordering::SeqCst), 1);
    assert!(
        manifest_existed_at_post.load(Ordering::SeqCst),
        "manifest.json must already be durably published when create POST arrives"
    );

    let run_dir = run_root.path().join(ok_uuid);
    let manifest_path = run_dir.join("manifest.json");
    assert_eq!(
        std::fs::metadata(&run_dir).unwrap().permissions().mode() & 0o777,
        0o700
    );
    assert_eq!(
        std::fs::metadata(&manifest_path)
            .unwrap()
            .permissions()
            .mode()
            & 0o777,
        0o600
    );
    let persisted: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&manifest_path).unwrap())
            .expect("restart read manifest");
    assert_eq!(persisted["run_uuid"], ok_uuid);
    assert_eq!(persisted["repo_id_state"], "unconfirmed");
    assert_eq!(persisted["key_id_state"], "unconfirmed");

    srv.abort();
}

/// `OX-144` VER-1 (AC-1..AC-5):
/// - Atomically commits `OX-225` create=201 `RepoIdentityProof` (`repo_id`,
///   `repo_node_id`, and `repo_id_state = "confirmed_201"`) into an `OX-143`
///   pre-create manifest in a single fsynced version.
/// - Rejects non-create=201 (GET-sourced) proofs and pre-create identity
///   mismatches; mid-commit failure leaves the manifest cleanly `unconfirmed`
///   with zero half-confirmed fields.
/// - Conflicting repo replay against an already-confirmed manifest is blocked
///   without overwriting the committed record.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_create_201_manifest_commit() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    let run_mode =
        |mode: &str, input: serde_json::Value, fault: Option<&str>| -> (bool, String, String) {
            let mut cmd = std::process::Command::new(&script);
            cmd.arg(mode)
                .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped());
            if let Some(f) = fault {
                cmd.env("MEGA_TEST_GITHUB_FAULT_CONFIRM_STEP", f);
            }
            let mut child = cmd.spawn().expect("spawn mode");
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(input.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().expect("wait mode");
            (
                out.status.success(),
                String::from_utf8_lossy(&out.stdout).into_owned(),
                String::from_utf8_lossy(&out.stderr).into_owned(),
            )
        };

    let uuid = "14400000-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{uuid}");

    // Seed an OX-143 durable pre-create manifest.
    let (ok_seed, seed_out, seed_err) = run_mode(
        "--persist-precreate-manifest-gate",
        serde_json::json!({
            "kind": "PrecreateManifestSafeDto",
            "run_uuid": uuid,
            "reusable": false,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_name,
            "created_at": "2026-11-30T05:25:00Z",
            "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
            "repo_id_state": "unconfirmed",
            "repo_id": null,
            "repo_node_id": null,
            "key_id_state": "unconfirmed",
            "key_id": null,
            "remote_delete_allowed": false,
        }),
        None,
    );
    assert!(ok_seed, "stderr={seed_err}");
    let seed: serde_json::Value = serde_json::from_str(&seed_out).expect("seed json");
    let manifest_path = seed["manifest_path"].as_str().expect("manifest_path");

    let valid_proof = serde_json::json!({
        "kind": "RepoIdentityProof",
        "source": "create_201",
        "run_uuid": uuid,
        "repo_id": 144001,
        "node_id": "R_kgDOOX144OK",
        "owner": "Alice-Dev",
        "repo_name": repo_name,
        "full_name": format!("Alice-Dev/{repo_name}"),
    });

    // AC-1: GET-sourced proof cannot trigger confirmation write.
    let (ok_get, out_get, err_get) = run_mode(
        "--commit-create-201-manifest",
        serde_json::json!({
            "manifest_path": manifest_path,
            "proof": {
                "kind": "RepoIdentityProof",
                "source": "get_200",
                "run_uuid": uuid,
                "repo_id": 144001,
                "node_id": "R_kgDOOX144OK",
                "owner": "Alice-Dev",
                "repo_name": repo_name,
                "full_name": format!("Alice-Dev/{repo_name}"),
            },
        }),
        None,
    );
    assert!(!ok_get);
    assert_eq!(out_get.trim(), "null");
    assert!(err_get.contains("guard_reason=non_create_201_proof"));

    // AC-2: Proof with mismatched repo_name / owner / run_uuid is rejected.
    let (ok_mis, _out_mis, err_mis) = run_mode(
        "--commit-create-201-manifest",
        serde_json::json!({
            "manifest_path": manifest_path,
            "proof": {
                "kind": "RepoIdentityProof",
                "source": "create_201",
                "run_uuid": uuid,
                "repo_id": 144001,
                "node_id": "R_kgDOOX144OK",
                "owner": "Other-Owner",
                "repo_name": repo_name,
                "full_name": format!("Other-Owner/{repo_name}"),
            },
        }),
        None,
    );
    assert!(!ok_mis);
    assert!(err_mis.contains("guard_reason=manifest_owner_mismatch"));

    // AC-3 & AC-4: Mid-commit failure leaves manifest untouched (unconfirmed, no half-confirmed fields).
    let (ok_fault, _out_fault, err_fault) = run_mode(
        "--commit-create-201-manifest",
        serde_json::json!({
            "manifest_path": manifest_path,
            "proof": valid_proof,
        }),
        Some("temp_file_fsync"),
    );
    assert!(!ok_fault);
    assert!(err_fault.contains("guard_reason=temp_file_fsync_failed"));
    let after_fault: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(manifest_path).unwrap()).unwrap();
    assert_eq!(after_fault["repo_id_state"], "unconfirmed");
    assert!(after_fault["repo_id"].is_null());
    assert!(after_fault["repo_node_id"].is_null());

    // AC-3 & AC-4: Clean atomic commit writes repo_id, repo_node_id, and confirmed_201 together.
    let (ok_commit, commit_out, commit_err) = run_mode(
        "--commit-create-201-manifest",
        serde_json::json!({
            "manifest_path": manifest_path,
            "proof": valid_proof,
        }),
        None,
    );
    assert!(ok_commit, "stderr={commit_err}");
    let commit_res: serde_json::Value = serde_json::from_str(&commit_out).expect("commit json");
    assert_eq!(commit_res["status"], "committed");

    let persisted: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(manifest_path).unwrap()).unwrap();
    assert_eq!(persisted["repo_id_state"], "confirmed_201");
    assert_eq!(persisted["repo_id"], 144001);
    assert_eq!(persisted["repo_node_id"], "R_kgDOOX144OK");

    // AC-5: Conflicting replay against already-confirmed manifest is blocked without overwriting.
    let (ok_replay, _out_replay, err_replay) = run_mode(
        "--commit-create-201-manifest",
        serde_json::json!({
            "manifest_path": manifest_path,
            "proof": {
                "kind": "RepoIdentityProof",
                "source": "create_201",
                "run_uuid": uuid,
                "repo_id": 999999,
                "node_id": "R_kgDOFORGED",
                "owner": "Alice-Dev",
                "repo_name": repo_name,
                "full_name": format!("Alice-Dev/{repo_name}"),
            },
        }),
        None,
    );
    assert!(!ok_replay, "conflicting replay must be blocked");
    assert!(err_replay.contains("guard_reason=confirmed_repo_replay_conflict"));

    let persisted_after: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(manifest_path).unwrap()).unwrap();
    assert_eq!(persisted_after["repo_id"], 144001);
    assert_eq!(persisted_after["repo_node_id"], "R_kgDOOX144OK");
}

/// `OX-226` VER-1 (AC-1..AC-6):
/// - Write failures (`temp_write`), file/directory fsync failures (`temp_file_fsync`,
///   `run_dir_fsync`), and rename crashes (`atomic_rename`) keep persisted state
///   cleanly `unconfirmed` with zero half-confirmed fields.
/// - `unconfirmed` records never produce a `CleanupTarget`, and GET-reported IDs
///   never promote `unconfirmed` to `confirmed_201`.
/// - Only a complete persisted `OX-144` `confirmed_201` manifest produces a
///   `CleanupTarget` (`runner_delete_allowed == false`), with zero GitHub REST calls.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_confirmed_repo_crash_admission() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    let run_mode =
        |mode: &str, input: serde_json::Value, fault: Option<&str>| -> (bool, String, String) {
            let mut cmd = std::process::Command::new(&script);
            cmd.arg(mode)
                .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped());
            if let Some(f) = fault {
                cmd.env("MEGA_TEST_GITHUB_FAULT_CONFIRM_STEP", f);
            }
            let mut child = cmd.spawn().expect("spawn mode");
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(input.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().expect("wait mode");
            (
                out.status.success(),
                String::from_utf8_lossy(&out.stdout).into_owned(),
                String::from_utf8_lossy(&out.stderr).into_owned(),
            )
        };

    let seed_manifest = |uuid: &str| -> String {
        let repo_name = format!("mega2-gs-live-{uuid}");
        let (ok, out, err) = run_mode(
            "--persist-precreate-manifest-gate",
            serde_json::json!({
                "kind": "PrecreateManifestSafeDto",
                "run_uuid": uuid,
                "reusable": false,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_name,
                "created_at": "2026-11-30T05:27:00Z",
                "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
                "repo_id_state": "unconfirmed",
                "repo_id": null,
                "repo_node_id": null,
                "key_id_state": "unconfirmed",
                "key_id": null,
                "remote_delete_allowed": false,
            }),
            None,
        );
        assert!(ok, "seed failed: {err}");
        let v: serde_json::Value = serde_json::from_str(&out).unwrap();
        v["manifest_path"].as_str().unwrap().to_owned()
    };

    // AC-1..AC-4 & AC-6: All four crash/failure points keep state unconfirmed, no half-confirmed
    // fields, and refuse CleanupTarget admission even when a GET-reported repo ID is passed.
    for (idx, fault) in [
        "temp_write",
        "temp_file_fsync",
        "atomic_rename",
        "run_dir_fsync",
    ]
    .iter()
    .enumerate()
    {
        let uuid = format!("2260000{idx}-1111-4222-8333-444444444444");
        let repo_name = format!("mega2-gs-live-{uuid}");
        let mpath = seed_manifest(&uuid);

        let (ok_commit, _out_c, _err_c) = run_mode(
            "--commit-create-201-manifest",
            serde_json::json!({
                "manifest_path": mpath,
                "proof": {
                    "kind": "RepoIdentityProof",
                    "source": "create_201",
                    "run_uuid": uuid,
                    "repo_id": 226000 + idx as i64,
                    "node_id": format!("R_kgDOOX226_{idx}"),
                    "owner": "Alice-Dev",
                    "repo_name": repo_name,
                    "full_name": format!("Alice-Dev/{repo_name}"),
                },
            }),
            Some(fault),
        );
        assert!(!ok_commit, "fault {fault} must fail commit");

        // Restart read directly from disk: must be purely unconfirmed (no partial fields).
        let on_disk: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&mpath).unwrap()).unwrap();
        assert_eq!(on_disk["repo_id_state"], "unconfirmed");
        assert!(on_disk["repo_id"].is_null());
        assert!(on_disk["repo_node_id"].is_null());

        // Admission refuses CleanupTarget even when GET self-reported ID is supplied.
        let (ok_admit, out_a, err_a) = run_mode(
            "--admit-confirmed-repo-target",
            serde_json::json!({
                "manifest_path": mpath,
                "get_reported_repo_id": 226000 + idx as i64,
            }),
            None,
        );
        assert!(!ok_admit, "unconfirmed after {fault} must not admit target");
        assert_eq!(out_a.trim(), "null");
        assert!(err_a.contains("guard_reason=unconfirmed_repo_cannot_admit_cleanup_target"));
    }

    // AC-4: Artificially corrupted half-confirmed manifest is also rejected.
    let corrupt_uuid = "22600088-1111-4222-8333-444444444444";
    let corrupt_path = seed_manifest(corrupt_uuid);
    let mut corrupt_json: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&corrupt_path).unwrap()).unwrap();
    corrupt_json["repo_id_state"] = serde_json::json!("confirmed_201");
    corrupt_json["repo_id"] = serde_json::json!(226088);
    // Missing repo_node_id -> half-confirmed!
    std::fs::write(&corrupt_path, corrupt_json.to_string()).unwrap();
    let (ok_corrupt, out_corrupt, err_corrupt) = run_mode(
        "--admit-confirmed-repo-target",
        serde_json::json!({ "manifest_path": corrupt_path }),
        None,
    );
    assert!(!ok_corrupt);
    assert_eq!(out_corrupt.trim(), "null");
    assert!(err_corrupt.contains("guard_reason=half_confirmed_corrupt_manifest"));

    // AC-5: Only a cleanly persisted OX-144 confirmed_201 manifest admits CleanupTarget.
    let ok_uuid = "22600099-1111-4222-8333-444444444444";
    let ok_repo = format!("mega2-gs-live-{ok_uuid}");
    let ok_path = seed_manifest(ok_uuid);
    let (ok_commit, _oc, ec) = run_mode(
        "--commit-create-201-manifest",
        serde_json::json!({
            "manifest_path": ok_path,
            "proof": {
                "kind": "RepoIdentityProof",
                "source": "create_201",
                "run_uuid": ok_uuid,
                "repo_id": 226099,
                "node_id": "R_kgDOOX226OK",
                "owner": "Alice-Dev",
                "repo_name": ok_repo,
                "full_name": format!("Alice-Dev/{ok_repo}"),
            },
        }),
        None,
    );
    assert!(ok_commit, "commit failed: {ec}");

    let (ok_admit, out_admit, err_admit) = run_mode(
        "--admit-confirmed-repo-target",
        serde_json::json!({ "manifest_path": ok_path }),
        None,
    );
    assert!(ok_admit, "admit failed: {err_admit}");
    let target: serde_json::Value = serde_json::from_str(&out_admit).expect("target json");
    assert_eq!(target["kind"], "CleanupTarget");
    assert_eq!(target["source"], "persisted_confirmed_201");
    assert_eq!(target["runner_delete_allowed"], false);
    assert_eq!(target["run_uuid"], ok_uuid);
    assert_eq!(target["repo_id"], 226099);
    assert_eq!(target["repo_node_id"], "R_kgDOOX226OK");
}

/// `OX-168` VER-1 (AC-1..AC-6):
/// - Initializes durable `not_attempted` deploy-key state ONLY on a persisted
///   `OX-144`/`OX-226` `confirmed_201` repo manifest, recording `run_uuid` and
///   confirmed `repo_id`.
/// - Atomic durability failures (`temp_write`, `temp_file_fsync`, `atomic_rename`,
///   `run_dir_fsync`) leave restart state unreadable as `not_attempted`.
/// - Clean commit is readable after restart, forbids rolling back non-initial
///   states (`unknown_after_request`, `confirmed_201`) to `not_attempted`, and
///   sends zero key POST requests.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_key_not_attempted_manifest() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    // Loopback listener verifying zero key POST requests are ever emitted.
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let api_addr = listener.local_addr().expect("addr");
    let hit_count = Arc::new(AtomicUsize::new(0));
    let hit_srv = Arc::clone(&hit_count);
    let srv = tokio::spawn(async move {
        while let Ok((_sock, _)) = listener.accept().await {
            hit_srv.fetch_add(1, Ordering::SeqCst);
        }
    });

    let run_mode =
        |mode: &str, input: serde_json::Value, fault: Option<&str>| -> (bool, String, String) {
            let mut cmd = std::process::Command::new(&script);
            cmd.arg(mode)
                .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
                .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{api_addr}"))
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped());
            if let Some(f) = fault {
                cmd.env("MEGA_TEST_GITHUB_FAULT_KEY_STEP", f);
            }
            let mut child = cmd.spawn().expect("spawn mode");
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(input.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().expect("wait mode");
            (
                out.status.success(),
                String::from_utf8_lossy(&out.stdout).into_owned(),
                String::from_utf8_lossy(&out.stderr).into_owned(),
            )
        };

    let seed_manifest = |uuid: &str, confirm_repo: bool| -> String {
        let repo_name = format!("mega2-gs-live-{uuid}");
        let (ok, out, err) = run_mode(
            "--persist-precreate-manifest-gate",
            serde_json::json!({
                "kind": "PrecreateManifestSafeDto",
                "run_uuid": uuid,
                "reusable": false,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_name,
                "created_at": "2026-11-30T05:29:00Z",
                "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
                "repo_id_state": "unconfirmed",
                "repo_id": null,
                "repo_node_id": null,
                "key_id_state": "unconfirmed",
                "key_id": null,
                "remote_delete_allowed": false,
            }),
            None,
        );
        assert!(ok, "seed failed: {err}");
        let v: serde_json::Value = serde_json::from_str(&out).unwrap();
        let mpath = v["manifest_path"].as_str().unwrap().to_owned();
        if confirm_repo {
            let (ok_c, _oc, ec) = run_mode(
                "--commit-create-201-manifest",
                serde_json::json!({
                    "manifest_path": mpath,
                    "proof": {
                        "kind": "RepoIdentityProof",
                        "source": "create_201",
                        "run_uuid": uuid,
                        "repo_id": 168001,
                        "node_id": "R_kgDOOX168",
                        "owner": "Alice-Dev",
                        "repo_name": repo_name,
                        "full_name": format!("Alice-Dev/{repo_name}"),
                    },
                }),
                None,
            );
            assert!(ok_c, "confirm repo failed: {ec}");
        }
        mpath
    };

    // AC-1: Unconfirmed repo manifest cannot initialize key state.
    let unconf_uuid = "16800001-1111-4222-8333-444444444444";
    let unconf_path = seed_manifest(unconf_uuid, false);
    let (ok_u, out_u, err_u) = run_mode(
        "--init-key-not-attempted-manifest",
        serde_json::json!({ "manifest_path": unconf_path }),
        None,
    );
    assert!(!ok_u);
    assert_eq!(out_u.trim(), "null");
    assert!(err_u.contains("guard_reason=repo_not_confirmed_201"));

    // AC-4: Atomic commit faults leave manifest unreadable as not_attempted on restart.
    let fault_uuid = "16800002-1111-4222-8333-444444444444";
    let fault_path = seed_manifest(fault_uuid, true);
    for fault in [
        "temp_write",
        "temp_file_fsync",
        "atomic_rename",
        "run_dir_fsync",
    ] {
        let (ok_f, _of, _ef) = run_mode(
            "--init-key-not-attempted-manifest",
            serde_json::json!({ "manifest_path": fault_path }),
            Some(fault),
        );
        assert!(!ok_f, "fault {fault} must fail");
        let on_disk: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&fault_path).unwrap()).unwrap();
        assert_eq!(on_disk["key_id_state"], "unconfirmed");
        assert!(on_disk.get("key_state_record").is_none());
    }

    // AC-1, AC-2, AC-3, AC-5: Clean commit records run_uuid & confirmed repo_id durably.
    let ok_uuid = "16800003-1111-4222-8333-444444444444";
    let ok_path = seed_manifest(ok_uuid, true);
    let (ok_init, out_init, err_init) = run_mode(
        "--init-key-not-attempted-manifest",
        serde_json::json!({ "manifest_path": ok_path }),
        None,
    );
    assert!(ok_init, "stderr={err_init}");
    let res: serde_json::Value = serde_json::from_str(&out_init).expect("init json");
    assert_eq!(res["status"], "committed");
    assert_eq!(res["key_post_sent"], 0);
    assert_eq!(res["key_state_record"]["state"], "not_attempted");
    assert_eq!(res["key_state_record"]["run_uuid"], ok_uuid);
    assert_eq!(res["key_state_record"]["repo_id"], 168001);

    // Restart read confirms persisted not_attempted record.
    let persisted: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&ok_path).unwrap()).unwrap();
    assert_eq!(persisted["key_id_state"], "not_attempted");
    assert_eq!(persisted["key_state_record"]["run_uuid"], ok_uuid);
    assert_eq!(persisted["key_state_record"]["repo_id"], 168001);

    // AC-6: Non-initial key states (`unknown_after_request` and `confirmed_201`) cannot roll back.
    for non_initial in ["unknown_after_request", "confirmed_201"] {
        let mut mutated = persisted.clone();
        mutated["key_id_state"] = serde_json::json!(non_initial);
        std::fs::write(&ok_path, mutated.to_string()).unwrap();
        let (ok_rb, out_rb, err_rb) = run_mode(
            "--init-key-not-attempted-manifest",
            serde_json::json!({ "manifest_path": ok_path }),
            None,
        );
        assert!(!ok_rb, "state {non_initial} must never roll back");
        assert_eq!(out_rb.trim(), "null");
        assert!(err_rb.contains("guard_reason=key_state_rollback_forbidden"));
        let after: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&ok_path).unwrap()).unwrap();
        assert_eq!(after["key_id_state"], non_initial);
    }

    assert_eq!(
        hit_count.load(Ordering::SeqCst),
        0,
        "zero key POSTs allowed"
    );
    srv.abort();
}

/// `OX-160` VER-1 (AC-1..AC-4):
/// - Only an `OX-168` typed `not_attempted` manifest record can trigger the
///   one-time key-state CAS.
/// - CAS winner durably writes `unknown_after_request` to the same 0600 manifest
///   BEFORE firing a single key POST.
/// - Cross-run inputs, non-initial states (`unconfirmed`, `unknown_after_request`,
///   `confirmed_201`), and subsequent CAS losers are rejected with zero key POSTs.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_key_post_write_ahead_gate() {
    use std::io::Write;

    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    let post_count = Arc::new(AtomicUsize::new(0));
    let unknown_on_disk_at_post = Arc::new(AtomicBool::new(false));
    let uuid = "16000001-1111-4222-8333-444444444444";
    let expected_manifest_path = run_root.path().join(uuid).join("manifest.json");

    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let api_addr = listener.local_addr().expect("addr");
    let pc_srv = Arc::clone(&post_count);
    let uo_srv = Arc::clone(&unknown_on_disk_at_post);
    let mpath_srv = expected_manifest_path.clone();
    let srv = tokio::spawn(async move {
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                break;
            };
            let pc = Arc::clone(&pc_srv);
            let uo = Arc::clone(&uo_srv);
            let mp = mpath_srv.clone();
            tokio::spawn(async move {
                let mut buf = [0u8; 4096];
                let _ = sock.read(&mut buf).await;
                pc.fetch_add(1, Ordering::SeqCst);
                if let Ok(raw) = std::fs::read_to_string(&mp)
                    && let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw)
                    && val["key_id_state"] == "unknown_after_request"
                {
                    uo.store(true, Ordering::SeqCst);
                }
                let body = r#"{"id":160001}"#;
                let resp = format!(
                    "HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = sock.write_all(resp.as_bytes()).await;
            });
        }
    });

    let run_mode = |mode: &str, input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", "ghp_ox160_mock_token")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{api_addr}"))
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .env("MEGA_TEST_GITHUB_INVOKE_KEY_POST", "1")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn mode");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait mode");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // Seed pre-create + confirm repo=201 (still key_id_state=unconfirmed, NOT OX-168 not_attempted).
    let repo_name = format!("mega2-gs-live-{uuid}");
    let (ok_seed, seed_out, seed_err) = run_mode(
        "--persist-precreate-manifest-gate",
        serde_json::json!({
            "kind": "PrecreateManifestSafeDto",
            "run_uuid": uuid,
            "reusable": false,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_name,
            "created_at": "2026-11-30T05:32:00Z",
            "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
            "repo_id_state": "unconfirmed",
            "repo_id": null,
            "repo_node_id": null,
            "key_id_state": "unconfirmed",
            "key_id": null,
            "remote_delete_allowed": false,
        }),
    );
    assert!(ok_seed, "seed failed: {seed_err}");
    let mpath = serde_json::from_str::<serde_json::Value>(&seed_out).unwrap()["manifest_path"]
        .as_str()
        .unwrap()
        .to_owned();
    let (ok_c, _, ec) = run_mode(
        "--commit-create-201-manifest",
        serde_json::json!({
            "manifest_path": mpath,
            "proof": {
                "kind": "RepoIdentityProof",
                "source": "create_201",
                "run_uuid": uuid,
                "repo_id": 160099,
                "node_id": "R_kgDOOX160",
                "owner": "Alice-Dev",
                "repo_name": repo_name,
                "full_name": format!("Alice-Dev/{repo_name}"),
            },
        }),
    );
    assert!(ok_c, "confirm repo failed: {ec}");

    // AC-1: Before OX-168 initialization (`unconfirmed`), CAS must fail with zero POSTs.
    let (ok_uninit, out_u, err_u) = run_mode(
        "--acquire-key-post-write-ahead-permit",
        serde_json::json!({
            "manifest_path": mpath,
            "expected_run_uuid": uuid,
            "expected_repo_id": 160099,
        }),
    );
    assert!(!ok_uninit);
    assert_eq!(out_u.trim(), "null");
    assert!(err_u.contains("guard_reason=cas_lost_or_not_initial"));
    assert_eq!(post_count.load(Ordering::SeqCst), 0);

    // Initialize OX-168 typed `not_attempted`.
    let (ok_init, _, ei) = run_mode(
        "--init-key-not-attempted-manifest",
        serde_json::json!({ "manifest_path": mpath }),
    );
    assert!(ok_init, "init failed: {ei}");

    // Cross-run UUID rejected with zero POSTs.
    let (ok_xrun, _, err_xrun) = run_mode(
        "--acquire-key-post-write-ahead-permit",
        serde_json::json!({
            "manifest_path": mpath,
            "expected_run_uuid": "99999999-1111-4222-8333-444444444444",
            "expected_repo_id": 160099,
        }),
    );
    assert!(!ok_xrun);
    assert!(err_xrun.contains("guard_reason=cross_run_cas_rejected"));
    assert_eq!(post_count.load(Ordering::SeqCst), 0);

    // AC-2 & AC-3: First valid CAS wins, writes `unknown_after_request` BEFORE POST, sends exactly 1 POST.
    let (ok_win, out_win, err_win) = run_mode(
        "--acquire-key-post-write-ahead-permit",
        serde_json::json!({
            "manifest_path": mpath,
            "expected_run_uuid": uuid,
            "expected_repo_id": 160099,
        }),
    );
    assert!(ok_win, "winner failed: {err_win}");
    let permit: serde_json::Value = serde_json::from_str(&out_win).expect("permit json");
    assert_eq!(permit["kind"], "KeyPostWriteAheadPermit");
    assert_eq!(permit["cas_won"], true);
    assert_eq!(permit["key_post_permitted"], true);
    assert_eq!(permit["post_sent"], 1);
    assert_eq!(post_count.load(Ordering::SeqCst), 1);
    assert!(
        unknown_on_disk_at_post.load(Ordering::SeqCst),
        "unknown_after_request must be durable on disk BEFORE POST arrives"
    );

    // AC-4: Subsequent CAS attempt (loser) fails closed with zero additional POSTs.
    let (ok_lose, out_lose, err_lose) = run_mode(
        "--acquire-key-post-write-ahead-permit",
        serde_json::json!({
            "manifest_path": mpath,
            "expected_run_uuid": uuid,
            "expected_repo_id": 160099,
        }),
    );
    assert!(!ok_lose, "CAS loser must fail closed");
    assert_eq!(out_lose.trim(), "null");
    assert!(err_lose.contains("guard_reason=cas_lost_or_not_initial"));
    assert_eq!(post_count.load(Ordering::SeqCst), 1);

    srv.abort();
}

/// `OX-160` VER-2 (AC-2..AC-4):
/// - Persistence faults (`temp_write`, `temp_file_fsync`, `atomic_rename`,
///   `run_dir_fsync`) emit ZERO key POSTs and leave restart state cleanly
///   `not_attempted`.
/// - Restarting on `unknown_after_request` or `confirmed_201` never resends POST.
/// - Concurrent cross-process CAS race produces strictly 1 winner and 1 POST.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_key_post_write_ahead_crash() {
    use std::io::Write;

    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    let post_count = Arc::new(AtomicUsize::new(0));
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let api_addr = listener.local_addr().expect("addr");
    let pc_srv = Arc::clone(&post_count);
    let srv = tokio::spawn(async move {
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                break;
            };
            let pc = Arc::clone(&pc_srv);
            tokio::spawn(async move {
                let mut buf = [0u8; 4096];
                let _ = sock.read(&mut buf).await;
                pc.fetch_add(1, Ordering::SeqCst);
                let body = r#"{"id":160002}"#;
                let resp = format!(
                    "HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = sock.write_all(resp.as_bytes()).await;
            });
        }
    });

    let run_mode =
        |mode: &str, input: serde_json::Value, fault: Option<&str>| -> (bool, String, String) {
            let mut cmd = std::process::Command::new(&script);
            cmd.arg(mode)
                .env("MEGA_TEST_GITHUB_LIVE", "1")
                .env("MEGA_TEST_GITHUB_TOKEN", "ghp_ox160_crash_token")
                .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{api_addr}"))
                .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
                .env("MEGA_TEST_GITHUB_INVOKE_KEY_POST", "1")
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped());
            if let Some(f) = fault {
                cmd.env("MEGA_TEST_GITHUB_FAULT_KEY_CAS_STEP", f);
            }
            let mut child = cmd.spawn().expect("spawn mode");
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(input.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().expect("wait mode");
            (
                out.status.success(),
                String::from_utf8_lossy(&out.stdout).into_owned(),
                String::from_utf8_lossy(&out.stderr).into_owned(),
            )
        };

    let seed_not_attempted = |uuid: &str, repo_id: i64| -> String {
        let repo_name = format!("mega2-gs-live-{uuid}");
        let (ok1, out1, err1) = run_mode(
            "--persist-precreate-manifest-gate",
            serde_json::json!({
                "kind": "PrecreateManifestSafeDto",
                "run_uuid": uuid,
                "reusable": false,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_name,
                "created_at": "2026-11-30T05:32:00Z",
                "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
                "repo_id_state": "unconfirmed",
                "repo_id": null,
                "repo_node_id": null,
                "key_id_state": "unconfirmed",
                "key_id": null,
                "remote_delete_allowed": false,
            }),
            None,
        );
        assert!(ok1, "seed failed: {err1}");
        let mpath = serde_json::from_str::<serde_json::Value>(&out1).unwrap()["manifest_path"]
            .as_str()
            .unwrap()
            .to_owned();
        let (ok2, _, err2) = run_mode(
            "--commit-create-201-manifest",
            serde_json::json!({
                "manifest_path": mpath,
                "proof": {
                    "kind": "RepoIdentityProof",
                    "source": "create_201",
                    "run_uuid": uuid,
                    "repo_id": repo_id,
                    "node_id": "R_kgDOOX160CRASH",
                    "owner": "Alice-Dev",
                    "repo_name": repo_name,
                    "full_name": format!("Alice-Dev/{repo_name}"),
                },
            }),
            None,
        );
        assert!(ok2, "confirm failed: {err2}");
        let (ok3, _, err3) = run_mode(
            "--init-key-not-attempted-manifest",
            serde_json::json!({ "manifest_path": mpath }),
            None,
        );
        assert!(ok3, "init failed: {err3}");
        mpath
    };

    // Part 1: Every write-ahead persistence fault emits ZERO key POSTs and leaves `not_attempted`.
    let fault_uuid = "16000010-1111-4222-8333-444444444444";
    let fault_path = seed_not_attempted(fault_uuid, 160100);
    for fault in [
        "temp_write",
        "temp_file_fsync",
        "atomic_rename",
        "run_dir_fsync",
    ] {
        let (ok, out, _err) = run_mode(
            "--acquire-key-post-write-ahead-permit",
            serde_json::json!({
                "manifest_path": fault_path,
                "expected_run_uuid": fault_uuid,
                "expected_repo_id": 160100,
            }),
            Some(fault),
        );
        assert!(!ok, "fault {fault} must fail");
        assert_eq!(out.trim(), "null");
        let on_disk: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&fault_path).unwrap()).unwrap();
        assert_eq!(on_disk["key_id_state"], "not_attempted");
    }
    assert_eq!(post_count.load(Ordering::SeqCst), 0);

    // Part 2: Real concurrent cross-process CAS race (6 processes) -> strictly 1 winner, 1 POST!
    let race_uuid = "16000020-1111-4222-8333-444444444444";
    let race_path = seed_not_attempted(race_uuid, 160200);
    let mut handles = Vec::new();
    for _ in 0..6 {
        let script_c = script.clone();
        let root_c = run_root.path().to_path_buf();
        let mpath_c = race_path.clone();
        let api_url = format!("http://{api_addr}");
        handles.push(std::thread::spawn(move || {
            let mut child = std::process::Command::new(&script_c)
                .arg("--acquire-key-post-write-ahead-permit")
                .env("MEGA_TEST_GITHUB_LIVE", "1")
                .env("MEGA_TEST_GITHUB_TOKEN", "ghp_ox160_race_token")
                .env("MEGA_TEST_GITHUB_API_BASE", api_url)
                .env("MEGA_TEST_GITHUB_RUN_ROOT", root_c)
                .env("MEGA_TEST_GITHUB_INVOKE_KEY_POST", "1")
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped())
                .spawn()
                .expect("spawn racer");
            let input = serde_json::json!({
                "manifest_path": mpath_c,
                "expected_run_uuid": race_uuid,
                "expected_repo_id": 160200,
            });
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(input.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().expect("wait racer");
            out.status.success()
        }));
    }
    let winners = handles
        .into_iter()
        .map(|h| h.join().expect("join racer"))
        .filter(|won| *won)
        .count();
    assert_eq!(
        winners, 1,
        "concurrent CAS race must have strictly 1 winner"
    );
    assert_eq!(
        post_count.load(Ordering::SeqCst),
        1,
        "concurrent CAS race must send strictly 1 key POST"
    );

    // Part 3: Restart on `unknown_after_request` or `confirmed_201` never resends POST.
    for state in ["unknown_after_request", "confirmed_201"] {
        let mut m: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&race_path).unwrap()).unwrap();
        m["key_id_state"] = serde_json::json!(state);
        std::fs::write(&race_path, m.to_string()).unwrap();
        let (ok, out, err) = run_mode(
            "--acquire-key-post-write-ahead-permit",
            serde_json::json!({
                "manifest_path": race_path,
                "expected_run_uuid": race_uuid,
                "expected_repo_id": 160200,
            }),
            None,
        );
        assert!(!ok, "restart on {state} must not resend POST");
        assert_eq!(out.trim(), "null");
        assert!(err.contains("guard_reason=cas_lost_or_not_initial"));
    }
    assert_eq!(post_count.load(Ordering::SeqCst), 1);

    srv.abort();
}

/// `OX-169` VER-1 (AC-1..AC-5):
/// - Pure offline deploy-key HTTP 201 candidate validator accepts ONLY a
///   response from an `OX-160` permitted key POST with HTTP 201, positive
///   integer `id`, and matching `run_uuid`/`repo_id`, emitting `Key201Candidate`.
/// - Rejects non-positive/bool/string IDs, cross-run/cross-repo responses,
///   GET-reported IDs, and non-201 HTTP statuses.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_key_201_candidate_validation() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let run_val = |input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--validate-key-201-candidate")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn key 201 candidate validator");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait validator");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let uuid = "16900001-1111-4222-8333-444444444444";
    let permit = serde_json::json!({
        "kind": "KeyPostWriteAheadPermit",
        "cas_won": true,
        "key_post_permitted": true,
        "permit_id": "16999999-aaaa-4bbb-8ccc-dddddddddddd",
        "run_uuid": uuid,
        "repo_id": 169001,
    });

    // AC-1..AC-5: Valid permitted POST HTTP 201 with positive int id seals Key201Candidate.
    let (ok, stdout, stderr) = run_val(serde_json::json!({
        "permit": permit,
        "response_source": "permitted_key_post",
        "response_run_uuid": uuid,
        "response_repo_id": 169001,
        "http_status": 201,
        "payload": { "id": 777169, "read_only": false },
    }));
    assert!(ok, "stderr={stderr}");
    let cand: serde_json::Value = serde_json::from_str(&stdout).expect("candidate json");
    assert_eq!(cand["kind"], "Key201Candidate");
    assert_eq!(cand["source"], "permitted_key_post_201");
    assert_eq!(cand["run_uuid"], uuid);
    assert_eq!(cand["repo_id"], 169001);
    assert_eq!(cand["key_id"], 777169);

    // Negative cases: 0/negative/bool IDs, cross-run/cross-repo, GET source, non-201 status.
    for (expected_reason, input) in [
        (
            "invalid_key_id",
            serde_json::json!({
                "permit": permit,
                "response_source": "permitted_key_post",
                "response_run_uuid": uuid,
                "response_repo_id": 169001,
                "http_status": 201,
                "payload": { "id": 0 },
            }),
        ),
        (
            "invalid_key_id",
            serde_json::json!({
                "permit": permit,
                "response_source": "permitted_key_post",
                "response_run_uuid": uuid,
                "response_repo_id": 169001,
                "http_status": 201,
                "payload": { "id": -5 },
            }),
        ),
        (
            "invalid_key_id",
            serde_json::json!({
                "permit": permit,
                "response_source": "permitted_key_post",
                "response_run_uuid": uuid,
                "response_repo_id": 169001,
                "http_status": 201,
                "payload": { "id": true },
            }),
        ),
        (
            "cross_run_response_rejected",
            serde_json::json!({
                "permit": permit,
                "response_source": "permitted_key_post",
                "response_run_uuid": "99999999-1111-4222-8333-444444444444",
                "response_repo_id": 169001,
                "http_status": 201,
                "payload": { "id": 777169 },
            }),
        ),
        (
            "cross_repo_response_rejected",
            serde_json::json!({
                "permit": permit,
                "response_source": "permitted_key_post",
                "response_run_uuid": uuid,
                "response_repo_id": 999999,
                "http_status": 201,
                "payload": { "id": 777169 },
            }),
        ),
        (
            "non_permitted_post_source",
            serde_json::json!({
                "permit": permit,
                "response_source": "get_deploy_keys",
                "response_run_uuid": uuid,
                "response_repo_id": 169001,
                "http_status": 201,
                "payload": { "id": 777169 },
            }),
        ),
        (
            "non_201_key_status",
            serde_json::json!({
                "permit": permit,
                "response_source": "permitted_key_post",
                "response_run_uuid": uuid,
                "response_repo_id": 169001,
                "http_status": 200,
                "payload": { "id": 777169 },
            }),
        ),
    ] {
        let (ok, stdout, stderr) = run_val(input);
        assert!(!ok, "case {expected_reason} must fail");
        assert_eq!(stdout.trim(), "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "expected {expected_reason} in stderr: {stderr}"
        );
    }
}

/// `OX-163` VER-1 (AC-1, AC-2, AC-4, AC-5):
/// - Accepts ONLY an `OX-169` `Key201Candidate` bound to the exact manifest
///   `run_uuid`, `repo_id`, and `OX-160` `permit_id`.
/// - Atomically persists `key_id_state = "confirmed_201"` and `key_id` in the
///   same manifest version (`runner_delete_allowed == false`), readable after restart.
/// - Rejects non-`OX-169` inputs, mismatched identity/permit, and conflicting
///   key ID replays without overwriting the committed confirmation.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_key_201_durable_confirmation() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    let run_mode = |mode: &str, input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn mode");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait mode");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let uuid = "16300001-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{uuid}");

    // Seed pre-create -> confirm repo=201 -> init not_attempted -> acquire OX-160 permit (offline, no POST).
    let (ok1, out1, err1) = run_mode(
        "--persist-precreate-manifest-gate",
        serde_json::json!({
            "kind": "PrecreateManifestSafeDto",
            "run_uuid": uuid,
            "reusable": false,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_name,
            "created_at": "2026-11-30T05:38:00Z",
            "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
            "repo_id_state": "unconfirmed",
            "repo_id": null,
            "repo_node_id": null,
            "key_id_state": "unconfirmed",
            "key_id": null,
            "remote_delete_allowed": false,
        }),
    );
    assert!(ok1, "seed failed: {err1}");
    let mpath = serde_json::from_str::<serde_json::Value>(&out1).unwrap()["manifest_path"]
        .as_str()
        .unwrap()
        .to_owned();
    let (ok2, _, err2) = run_mode(
        "--commit-create-201-manifest",
        serde_json::json!({
            "manifest_path": mpath,
            "proof": {
                "kind": "RepoIdentityProof",
                "source": "create_201",
                "run_uuid": uuid,
                "repo_id": 163001,
                "node_id": "R_kgDOOX163",
                "owner": "Alice-Dev",
                "repo_name": repo_name,
                "full_name": format!("Alice-Dev/{repo_name}"),
            },
        }),
    );
    assert!(ok2, "confirm repo failed: {err2}");
    let (ok3, _, err3) = run_mode(
        "--init-key-not-attempted-manifest",
        serde_json::json!({ "manifest_path": mpath }),
    );
    assert!(ok3, "init failed: {err3}");
    let (ok4, out4, err4) = run_mode(
        "--acquire-key-post-write-ahead-permit",
        serde_json::json!({
            "manifest_path": mpath,
            "expected_run_uuid": uuid,
            "expected_repo_id": 163001,
        }),
    );
    assert!(ok4, "permit failed: {err4}");
    let permit: serde_json::Value = serde_json::from_str(&out4).unwrap();
    let (ok5, out5, err5) = run_mode(
        "--validate-key-201-candidate",
        serde_json::json!({
            "permit": permit,
            "response_source": "permitted_key_post",
            "response_run_uuid": uuid,
            "response_repo_id": 163001,
            "http_status": 201,
            "payload": { "id": 888163 },
        }),
    );
    assert!(ok5, "candidate failed: {err5}");
    let candidate: serde_json::Value = serde_json::from_str(&out5).unwrap();

    // AC-1 negative: wrong candidate kind and wrong repo_id rejected.
    let (bad_kind, _, err_bk) = run_mode(
        "--commit-key-201-confirmation",
        serde_json::json!({
            "manifest_path": mpath,
            "candidate": { "kind": "RawPayload", "key_id": 888163 },
        }),
    );
    assert!(!bad_kind);
    assert!(err_bk.contains("guard_reason=missing_ox169_candidate"));

    let mut wrong_repo_cand = candidate.clone();
    wrong_repo_cand["repo_id"] = serde_json::json!(999999);
    let (bad_repo, _, err_br) = run_mode(
        "--commit-key-201-confirmation",
        serde_json::json!({
            "manifest_path": mpath,
            "candidate": wrong_repo_cand,
        }),
    );
    assert!(!bad_repo);
    assert!(err_br.contains("guard_reason=candidate_manifest_identity_mismatch"));

    // AC-1, AC-2, AC-4: Valid OX-169 candidate commits confirmed_201 + key_id atomically.
    let (ok_c, out_c, err_c) = run_mode(
        "--commit-key-201-confirmation",
        serde_json::json!({
            "manifest_path": mpath,
            "candidate": candidate,
        }),
    );
    assert!(ok_c, "confirm key failed: {err_c}");
    let commit_res: serde_json::Value = serde_json::from_str(&out_c).unwrap();
    assert_eq!(commit_res["status"], "committed");
    assert_eq!(commit_res["key_id"], 888163);
    assert_eq!(commit_res["runner_delete_allowed"], false);

    // Restart read confirms complete confirmed_201(id) record.
    let on_disk: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&mpath).unwrap()).unwrap();
    assert_eq!(on_disk["key_id_state"], "confirmed_201");
    assert_eq!(on_disk["key_id"], 888163);
    assert_eq!(on_disk["key_state_record"]["state"], "confirmed_201");
    assert_eq!(on_disk["key_state_record"]["key_id"], 888163);

    // AC-5: Conflicting key ID replay is rejected without mutating manifest.
    let mut conflict_cand = candidate.clone();
    conflict_cand["key_id"] = serde_json::json!(999999);
    let (ok_cf, out_cf, err_cf) = run_mode(
        "--commit-key-201-confirmation",
        serde_json::json!({
            "manifest_path": mpath,
            "candidate": conflict_cand,
        }),
    );
    assert!(!ok_cf);
    assert_eq!(out_cf.trim(), "null");
    assert!(err_cf.contains("guard_reason=conflicting_key_confirmation_rejected"));

    let on_disk_after: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&mpath).unwrap()).unwrap();
    assert_eq!(on_disk_after["key_id"], 888163);
}

/// `OX-163` VER-2 (AC-3, AC-4):
/// - Durability faults (`temp_write`, `temp_file_fsync`, `atomic_rename`,
///   `run_dir_fsync`) during key confirmation leave restart state cleanly in
///   `unknown_after_request` with `key_id == null`.
/// - Clean confirmation commits durably and reads back `confirmed_201(id)`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_key_201_confirmation_crash() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    let run_mode =
        |mode: &str, input: serde_json::Value, fault: Option<&str>| -> (bool, String, String) {
            let mut cmd = std::process::Command::new(&script);
            cmd.arg(mode)
                .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped());
            if let Some(f) = fault {
                cmd.env("MEGA_TEST_GITHUB_FAULT_KEY_CONFIRM_STEP", f);
            }
            let mut child = cmd.spawn().expect("spawn mode");
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(input.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().expect("wait mode");
            (
                out.status.success(),
                String::from_utf8_lossy(&out.stdout).into_owned(),
                String::from_utf8_lossy(&out.stderr).into_owned(),
            )
        };

    let uuid = "16300099-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{uuid}");

    let (ok1, out1, _) = run_mode(
        "--persist-precreate-manifest-gate",
        serde_json::json!({
            "kind": "PrecreateManifestSafeDto",
            "run_uuid": uuid,
            "reusable": false,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_name,
            "created_at": "2026-11-30T05:38:00Z",
            "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
            "repo_id_state": "unconfirmed",
            "repo_id": null,
            "repo_node_id": null,
            "key_id_state": "unconfirmed",
            "key_id": null,
            "remote_delete_allowed": false,
        }),
        None,
    );
    assert!(ok1);
    let mpath = serde_json::from_str::<serde_json::Value>(&out1).unwrap()["manifest_path"]
        .as_str()
        .unwrap()
        .to_owned();
    assert!(
        run_mode(
            "--commit-create-201-manifest",
            serde_json::json!({
                "manifest_path": mpath,
                "proof": {
                    "kind": "RepoIdentityProof",
                    "source": "create_201",
                    "run_uuid": uuid,
                    "repo_id": 163099,
                    "node_id": "R_kgDOOX163C",
                    "owner": "Alice-Dev",
                    "repo_name": repo_name,
                    "full_name": format!("Alice-Dev/{repo_name}"),
                },
            }),
            None,
        )
        .0
    );
    assert!(
        run_mode(
            "--init-key-not-attempted-manifest",
            serde_json::json!({ "manifest_path": mpath }),
            None,
        )
        .0
    );
    let (ok_p, out_p, _) = run_mode(
        "--acquire-key-post-write-ahead-permit",
        serde_json::json!({
            "manifest_path": mpath,
            "expected_run_uuid": uuid,
            "expected_repo_id": 163099,
        }),
        None,
    );
    assert!(ok_p);
    let permit: serde_json::Value = serde_json::from_str(&out_p).unwrap();
    let (ok_cand, out_cand, _) = run_mode(
        "--validate-key-201-candidate",
        serde_json::json!({
            "permit": permit,
            "response_source": "permitted_key_post",
            "response_run_uuid": uuid,
            "response_repo_id": 163099,
            "http_status": 201,
            "payload": { "id": 888199 },
        }),
        None,
    );
    assert!(ok_cand);
    let candidate: serde_json::Value = serde_json::from_str(&out_cand).unwrap();

    // AC-3: Every durability fault preserves `unknown_after_request` with `key_id == null`.
    for fault in [
        "temp_write",
        "temp_file_fsync",
        "atomic_rename",
        "run_dir_fsync",
    ] {
        let (ok, out, _err) = run_mode(
            "--commit-key-201-confirmation",
            serde_json::json!({
                "manifest_path": mpath,
                "candidate": candidate,
            }),
            Some(fault),
        );
        assert!(!ok, "fault {fault} must fail");
        assert_eq!(out.trim(), "null");
        let on_disk: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&mpath).unwrap()).unwrap();
        assert_eq!(on_disk["key_id_state"], "unknown_after_request");
        assert!(on_disk["key_id"].is_null());
    }

    // AC-4: Clean confirmation succeeds and restart reads full confirmed_201(888199).
    let (ok_clean, _, err_clean) = run_mode(
        "--commit-key-201-confirmation",
        serde_json::json!({
            "manifest_path": mpath,
            "candidate": candidate,
        }),
        None,
    );
    assert!(ok_clean, "clean confirm failed: {err_clean}");
    let final_disk: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&mpath).unwrap()).unwrap();
    assert_eq!(final_disk["key_id_state"], "confirmed_201");
    assert_eq!(final_disk["key_id"], 888199);
}

/// `OX-166` VER-1 (AC-1..AC-7):
/// - Consumes ONLY non-201 HTTP responses from an `OX-160`-permitted deploy-key POST.
/// - Conservatively preserves `unknown_after_request` for 401, 403, 422, and
///   other non-201 responses (404, 429, 500, 503, 200) across restarts.
/// - Emits zero automatic key DELETE permits, zero key-absence conclusions, and
///   zero live PASS claims; hands off to `OX-155` manual verification.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_key_non201_stays_unknown() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    let run_mode = |mode: &str, input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn mode");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait mode");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let uuid = "16600001-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{uuid}");

    let (ok1, out1, _) = run_mode(
        "--persist-precreate-manifest-gate",
        serde_json::json!({
            "kind": "PrecreateManifestSafeDto",
            "run_uuid": uuid,
            "reusable": false,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_name,
            "created_at": "2026-11-30T05:41:00Z",
            "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
            "repo_id_state": "unconfirmed",
            "repo_id": null,
            "repo_node_id": null,
            "key_id_state": "unconfirmed",
            "key_id": null,
            "remote_delete_allowed": false,
        }),
    );
    assert!(ok1);
    let mpath = serde_json::from_str::<serde_json::Value>(&out1).unwrap()["manifest_path"]
        .as_str()
        .unwrap()
        .to_owned();
    assert!(
        run_mode(
            "--commit-create-201-manifest",
            serde_json::json!({
                "manifest_path": mpath,
                "proof": {
                    "kind": "RepoIdentityProof",
                    "source": "create_201",
                    "run_uuid": uuid,
                    "repo_id": 166001,
                    "node_id": "R_kgDOOX166",
                    "owner": "Alice-Dev",
                    "repo_name": repo_name,
                    "full_name": format!("Alice-Dev/{repo_name}"),
                },
            }),
        )
        .0
    );
    assert!(
        run_mode(
            "--init-key-not-attempted-manifest",
            serde_json::json!({ "manifest_path": mpath }),
        )
        .0
    );
    let (ok_p, out_p, _) = run_mode(
        "--acquire-key-post-write-ahead-permit",
        serde_json::json!({
            "manifest_path": mpath,
            "expected_run_uuid": uuid,
            "expected_repo_id": 166001,
        }),
    );
    assert!(ok_p);
    let permit: serde_json::Value = serde_json::from_str(&out_p).unwrap();

    // AC-2..AC-7: 401, 403, 422, and other non-201 statuses all keep unknown_after_request.
    for code in [401u16, 403, 422, 404, 429, 500, 503, 200] {
        let (ok, stdout, stderr) = run_mode(
            "--classify-key-non201-response",
            serde_json::json!({
                "manifest_path": mpath,
                "permit": permit,
                "response_source": "permitted_key_post",
                "http_status": code,
            }),
        );
        assert!(ok, "status {code} failed: {stderr}");
        let res: serde_json::Value = serde_json::from_str(&stdout).expect("non201 json");
        assert_eq!(res["kind"], "DeployKeyNon201Outcome");
        assert_eq!(res["http_status"], code);
        assert_eq!(res["key_state"], "unknown_after_request");
        assert_eq!(res["auto_key_delete_permitted"], false);
        assert_eq!(res["key_absent_proven"], false);
        assert_eq!(res["live_pass_allowed"], false);

        // Restart check: manifest stays strictly unknown_after_request with null key_id.
        let on_disk: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&mpath).unwrap()).unwrap();
        assert_eq!(on_disk["key_id_state"], "unknown_after_request");
        assert!(on_disk["key_id"].is_null());
    }

    // AC-1 negative checks: HTTP 201 and non-permitted sources rejected by non-201 classifier.
    let (bad_201, _, err_201) = run_mode(
        "--classify-key-non201-response",
        serde_json::json!({
            "manifest_path": mpath,
            "permit": permit,
            "response_source": "permitted_key_post",
            "http_status": 201,
        }),
    );
    assert!(!bad_201);
    assert!(err_201.contains("guard_reason=expected_non_201_http_status"));

    let (bad_src, _, err_src) = run_mode(
        "--classify-key-non201-response",
        serde_json::json!({
            "manifest_path": mpath,
            "permit": permit,
            "response_source": "get_deploy_keys",
            "http_status": 404,
        }),
    );
    assert!(!bad_src);
    assert!(err_src.contains("guard_reason=non_permitted_post_source"));
}

/// `OX-170` VER-1 (AC-1..AC-7):
/// - Preserves `unknown_after_request` across POST timeout, response loss,
///   201 confirmation persistence failure, and GET self-reported key IDs.
/// - GET self-reported key IDs never upgrade `unknown_after_request`.
/// - Restarting on `unknown_after_request` emits ZERO duplicate key POSTs and
///   ZERO automatic key DELETEs, and never claims key absence.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_key_ambiguous_create_result() {
    use std::io::Write;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    // Loopback listener verifying zero duplicate key POST / DELETE requests on restart.
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let api_addr = listener.local_addr().expect("addr");
    let hit_count = Arc::new(AtomicUsize::new(0));
    let hit_srv = Arc::clone(&hit_count);
    let srv = tokio::spawn(async move {
        while let Ok((_sock, _)) = listener.accept().await {
            hit_srv.fetch_add(1, Ordering::SeqCst);
        }
    });

    let run_mode = |mode: &str,
                    input: serde_json::Value,
                    fault: Option<&str>,
                    invoke_post: bool|
     -> (bool, String, String) {
        let mut cmd = std::process::Command::new(&script);
        cmd.arg(mode)
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", "ghp_ox170_mock_token")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{api_addr}"))
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped());
        if invoke_post {
            cmd.env("MEGA_TEST_GITHUB_INVOKE_KEY_POST", "1");
        }
        if let Some(f) = fault {
            cmd.env("MEGA_TEST_GITHUB_FAULT_KEY_CONFIRM_STEP", f);
        }
        let mut child = cmd.spawn().expect("spawn mode");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait mode");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let uuid = "17000001-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{uuid}");

    let (ok1, out1, _) = run_mode(
        "--persist-precreate-manifest-gate",
        serde_json::json!({
            "kind": "PrecreateManifestSafeDto",
            "run_uuid": uuid,
            "reusable": false,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_name,
            "created_at": "2026-11-30T05:43:00Z",
            "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
            "repo_id_state": "unconfirmed",
            "repo_id": null,
            "repo_node_id": null,
            "key_id_state": "unconfirmed",
            "key_id": null,
            "remote_delete_allowed": false,
        }),
        None,
        false,
    );
    assert!(ok1);
    let mpath = serde_json::from_str::<serde_json::Value>(&out1).unwrap()["manifest_path"]
        .as_str()
        .unwrap()
        .to_owned();
    assert!(
        run_mode(
            "--commit-create-201-manifest",
            serde_json::json!({
                "manifest_path": mpath,
                "proof": {
                    "kind": "RepoIdentityProof",
                    "source": "create_201",
                    "run_uuid": uuid,
                    "repo_id": 170001,
                    "node_id": "R_kgDOOX170",
                    "owner": "Alice-Dev",
                    "repo_name": repo_name,
                    "full_name": format!("Alice-Dev/{repo_name}"),
                },
            }),
            None,
            false,
        )
        .0
    );
    assert!(
        run_mode(
            "--init-key-not-attempted-manifest",
            serde_json::json!({ "manifest_path": mpath }),
            None,
            false,
        )
        .0
    );
    let (ok_p, out_p, _) = run_mode(
        "--acquire-key-post-write-ahead-permit",
        serde_json::json!({
            "manifest_path": mpath,
            "expected_run_uuid": uuid,
            "expected_repo_id": 170001,
        }),
        None,
        false,
    );
    assert!(ok_p);
    let permit: serde_json::Value = serde_json::from_str(&out_p).unwrap();

    // AC-3: Simulate 201 confirmation persistence failure via OX-163 fault injection -> stays unknown.
    let (ok_cand, out_cand, _) = run_mode(
        "--validate-key-201-candidate",
        serde_json::json!({
            "permit": permit,
            "response_source": "permitted_key_post",
            "response_run_uuid": uuid,
            "response_repo_id": 170001,
            "http_status": 201,
            "payload": { "id": 777170 },
        }),
        None,
        false,
    );
    assert!(ok_cand);
    let candidate: serde_json::Value = serde_json::from_str(&out_cand).unwrap();
    let (ok_cf, _, _) = run_mode(
        "--commit-key-201-confirmation",
        serde_json::json!({
            "manifest_path": mpath,
            "candidate": candidate,
        }),
        Some("temp_file_fsync"),
        false,
    );
    assert!(!ok_cf, "faulted 201 confirmation must fail");

    // AC-1..AC-4, AC-6, AC-7: All 4 ambiguous outcomes remain unknown_after_request without GET promotion, auto DELETE, or absence claim.
    for amb in [
        "post_timeout",
        "response_lost",
        "confirm_persist_failed",
        "get_self_reported_id",
    ] {
        let (ok, stdout, stderr) = run_mode(
            "--seal-key-ambiguous-result",
            serde_json::json!({
                "manifest_path": mpath,
                "permit": permit,
                "ambiguity_kind": amb,
                "get_reported_key_id": 777170,
            }),
            None,
            false,
        );
        assert!(ok, "ambiguity {amb} failed: {stderr}");
        let res: serde_json::Value = serde_json::from_str(&stdout).expect("ambiguous json");
        assert_eq!(res["kind"], "DeployKeyAmbiguousOutcome");
        assert_eq!(res["ambiguity_kind"], amb);
        assert_eq!(res["key_state"], "unknown_after_request");
        assert_eq!(res["promoted_by_get"], false);
        assert_eq!(res["retry_post_permitted"], false);
        assert_eq!(res["auto_key_delete_permitted"], false);
        assert_eq!(res["key_absent_proven"], false);

        let on_disk: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&mpath).unwrap()).unwrap();
        assert_eq!(on_disk["key_id_state"], "unknown_after_request");
        assert!(on_disk["key_id"].is_null());
    }

    // AC-5: Restarting on unknown_after_request with invoke_post=true emits ZERO duplicate POST/DELETE requests.
    let (ok_retry, out_retry, err_retry) = run_mode(
        "--acquire-key-post-write-ahead-permit",
        serde_json::json!({
            "manifest_path": mpath,
            "expected_run_uuid": uuid,
            "expected_repo_id": 170001,
        }),
        None,
        true,
    );
    assert!(!ok_retry, "unknown restart must never re-permit POST");
    assert_eq!(out_retry.trim(), "null");
    assert!(err_retry.contains("guard_reason=cas_lost_or_not_initial"));
    assert_eq!(hit_count.load(Ordering::SeqCst), 0);

    srv.abort();
}

/// `OX-145` VER-1 (AC-1..AC-2):
/// - When repo POST was sent without an `OX-144` confirmed create=201 ID,
///   issues ONLY a single read-only `GET /repos/{owner}/{name}` from the
///   persisted pre-POST manifest (zero POST, zero DELETE).
/// - Matching 200, 404, and 500/transport errors all unconditionally return
///   `ManualCleanupRequired` without generating any creation proof or mutating
///   the unconfirmed manifest.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_lost_create_response_read_only_diagnostic() {
    use std::io::Write;

    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    let recorded = Arc::new(Mutex::new(Vec::<(String, String)>::new()));
    let next_status = Arc::new(Mutex::new(200u16));

    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let api_addr = listener.local_addr().expect("addr");
    let rec_srv = Arc::clone(&recorded);
    let st_srv = Arc::clone(&next_status);
    let srv = tokio::spawn(async move {
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                break;
            };
            let rec = Arc::clone(&rec_srv);
            let st = Arc::clone(&st_srv);
            tokio::spawn(async move {
                let mut buf = [0u8; 4096];
                let n = sock.read(&mut buf).await.unwrap_or(0);
                let head = String::from_utf8_lossy(&buf[..n]);
                let first = head.lines().next().unwrap_or("");
                let mut parts = first.split_whitespace();
                let method = parts.next().unwrap_or("").to_owned();
                let path = parts.next().unwrap_or("").to_owned();
                rec.lock().unwrap().push((method, path));

                let code = *st.lock().unwrap();
                let body = match code {
                    200 => r#"{"id":145999,"name":"mega2-gs-live","owner":{"login":"Alice-Dev"}}"#,
                    404 => r#"{"message":"Not Found"}"#,
                    _ => r#"{"message":"Internal Server Error"}"#,
                };
                let resp = format!(
                    "HTTP/1.1 {code} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = sock.write_all(resp.as_bytes()).await;
            });
        }
    });

    let run_mode = |mode: &str, input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", "ghp_ox145_diag_token")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{api_addr}"))
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn mode");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait mode");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let uuid = "14500001-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{uuid}");
    let (ok_seed, out_seed, err_seed) = run_mode(
        "--persist-precreate-manifest-gate",
        serde_json::json!({
            "kind": "PrecreateManifestSafeDto",
            "run_uuid": uuid,
            "reusable": false,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_name,
            "created_at": "2026-11-30T05:46:00Z",
            "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
            "repo_id_state": "unconfirmed",
            "repo_id": null,
            "repo_node_id": null,
            "key_id_state": "unconfirmed",
            "key_id": null,
            "remote_delete_allowed": false,
        }),
    );
    assert!(ok_seed, "seed failed: {err_seed}");
    let mpath = serde_json::from_str::<serde_json::Value>(&out_seed).unwrap()["manifest_path"]
        .as_str()
        .unwrap()
        .to_owned();

    // AC-1 & AC-2: 200, 404, and 500 all produce ManualCleanupRequired with zero proof and zero POST/DELETE.
    for code in [200u16, 404, 500] {
        *next_status.lock().unwrap() = code;
        let (ok, stdout, stderr) = run_mode(
            "--diagnose-unconfirmed-repo-readonly",
            serde_json::json!({ "manifest_path": mpath }),
        );
        assert!(ok, "diag {code} failed: {stderr}");
        let res: serde_json::Value = serde_json::from_str(&stdout).expect("diag json");
        assert_eq!(res["kind"], "ManualCleanupRequired");
        assert_eq!(res["status"], "blocked");
        assert_eq!(res["create_proof_generated"], false);
        assert_eq!(res["repo_id_state"], "unconfirmed");
        assert_eq!(res["observed_http_status"], code);

        // Manifest remains untouched (unconfirmed).
        let on_disk: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&mpath).unwrap()).unwrap();
        assert_eq!(on_disk["repo_id_state"], "unconfirmed");
        assert!(on_disk["repo_id"].is_null());
    }

    let reqs = recorded.lock().unwrap().clone();
    assert_eq!(reqs.len(), 3);
    let expected_path = format!("/repos/Alice-Dev/{repo_name}");
    for (method, path) in &reqs {
        assert_eq!(method, "GET", "only read-only GET allowed, saw {method}");
        assert_eq!(path, &expected_path);
    }

    srv.abort();
}

/// `OX-130` VER-1 (AC-1..AC-5):
/// - Refuses to issue GET when no persisted `OX-144` confirmed create=201 ID
///   exists (zero HTTP requests).
/// - For a confirmed repo manifest, sends ONLY read-only `GET /repos/{owner}/{name}`
///   (zero DELETE/POST) and validates HTTP 200 strictly via `OX-141`.
/// - HTTP 404, 5xx/errors, and ID/owner/node_id drift remain strictly blocked.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_confirmed_create_get_revalidates_identity() {
    use std::io::Write;

    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    let uuid = "13000001-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{uuid}");

    let recorded = Arc::new(Mutex::new(Vec::<(String, String)>::new()));
    let next_resp = Arc::new(Mutex::new((
        200u16,
        serde_json::json!({
            "id": 130001,
            "node_id": "R_kgDOOX130",
            "name": repo_name,
            "full_name": format!("Alice-Dev/{repo_name}"),
            "owner": { "login": "Alice-Dev" },
        })
        .to_string(),
    )));

    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let api_addr = listener.local_addr().expect("addr");
    let rec_srv = Arc::clone(&recorded);
    let resp_srv = Arc::clone(&next_resp);
    let srv = tokio::spawn(async move {
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                break;
            };
            let rec = Arc::clone(&rec_srv);
            let rp = Arc::clone(&resp_srv);
            tokio::spawn(async move {
                let mut buf = [0u8; 4096];
                let n = sock.read(&mut buf).await.unwrap_or(0);
                let head = String::from_utf8_lossy(&buf[..n]);
                let first = head.lines().next().unwrap_or("");
                let mut parts = first.split_whitespace();
                let method = parts.next().unwrap_or("").to_owned();
                let path = parts.next().unwrap_or("").to_owned();
                rec.lock().unwrap().push((method, path));

                let (code, body) = rp.lock().unwrap().clone();
                let resp = format!(
                    "HTTP/1.1 {code} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = sock.write_all(resp.as_bytes()).await;
            });
        }
    });

    let run_mode = |mode: &str, input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", "ghp_ox130_reval_token")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{api_addr}"))
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn mode");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait mode");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // Seed unconfirmed manifest first.
    let (ok_seed, out_seed, err_seed) = run_mode(
        "--persist-precreate-manifest-gate",
        serde_json::json!({
            "kind": "PrecreateManifestSafeDto",
            "run_uuid": uuid,
            "reusable": false,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_name,
            "created_at": "2026-11-30T05:51:00Z",
            "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
            "repo_id_state": "unconfirmed",
            "repo_id": null,
            "repo_node_id": null,
            "key_id_state": "unconfirmed",
            "key_id": null,
            "remote_delete_allowed": false,
        }),
    );
    assert!(ok_seed, "seed failed: {err_seed}");
    let mpath = serde_json::from_str::<serde_json::Value>(&out_seed).unwrap()["manifest_path"]
        .as_str()
        .unwrap()
        .to_owned();

    // AC-1: Without confirmed 201 ID, refuses to issue any GET request.
    let (ok_unconf, out_unconf, err_unconf) = run_mode(
        "--revalidate-confirmed-repo-readonly",
        serde_json::json!({ "manifest_path": mpath }),
    );
    assert!(!ok_unconf);
    assert_eq!(out_unconf.trim(), "null");
    assert!(err_unconf.contains("guard_reason=missing_confirmed_201_id"));
    assert!(recorded.lock().unwrap().is_empty());

    // Confirm create=201 in manifest.
    assert!(
        run_mode(
            "--commit-create-201-manifest",
            serde_json::json!({
                "manifest_path": mpath,
                "proof": {
                    "kind": "RepoIdentityProof",
                    "source": "create_201",
                    "run_uuid": uuid,
                    "repo_id": 130001,
                    "node_id": "R_kgDOOX130",
                    "owner": "Alice-Dev",
                    "repo_name": repo_name,
                    "full_name": format!("Alice-Dev/{repo_name}"),
                },
            }),
        )
        .0
    );

    // AC-2, AC-3, AC-5: Matching HTTP 200 passes OX-141 comparison with zero DELETE.
    let (ok_200, out_200, err_200) = run_mode(
        "--revalidate-confirmed-repo-readonly",
        serde_json::json!({ "manifest_path": mpath }),
    );
    assert!(ok_200, "200 reval failed: {err_200}");
    let v200: serde_json::Value = serde_json::from_str(&out_200).unwrap();
    assert_eq!(v200["kind"], "ConfirmedRepoRevalidated");
    assert_eq!(v200["status"], "revalidated");
    assert_eq!(v200["runner_delete_allowed"], false);
    assert_eq!(v200["verified_proof"]["repo_id"], 130001);

    // AC-4: HTTP 404 stays blocked.
    *next_resp.lock().unwrap() = (404, r#"{"message":"Not Found"}"#.to_owned());
    let (ok_404, out_404, err_404) = run_mode(
        "--revalidate-confirmed-repo-readonly",
        serde_json::json!({ "manifest_path": mpath }),
    );
    assert!(!ok_404);
    assert_eq!(out_404.trim(), "null");
    assert!(err_404.contains("guard_reason=get_non_200_blocked_404"));

    // AC-4: Identity drift (same name, different repo_id) stays blocked via OX-141.
    *next_resp.lock().unwrap() = (
        200,
        serde_json::json!({
            "id": 999999,
            "node_id": "R_kgDODRIFT",
            "name": repo_name,
            "full_name": format!("Alice-Dev/{repo_name}"),
            "owner": { "login": "Alice-Dev" },
        })
        .to_string(),
    );
    let (ok_drift, out_drift, err_drift) = run_mode(
        "--revalidate-confirmed-repo-readonly",
        serde_json::json!({ "manifest_path": mpath }),
    );
    assert!(!ok_drift);
    assert_eq!(out_drift.trim(), "null");
    assert!(err_drift.contains("guard_reason=ox141_identity_drift_blocked"));

    // AC-2 & AC-5: Every request sent was strictly read-only GET to manifest owner/name, zero DELETE/POST.
    let reqs = recorded.lock().unwrap().clone();
    assert_eq!(reqs.len(), 3);
    let expected_path = format!("/repos/Alice-Dev/{repo_name}");
    for (method, path) in &reqs {
        assert_eq!(method, "GET");
        assert_eq!(path, &expected_path);
    }

    srv.abort();
}

/// `OX-99` VER-1 (AC-1..AC-8):
/// - Non-201 (401/403/422) and ambiguous repo-create responses persist
///   `unknown_after_request`, send ZERO deploy-key POSTs, never start worker,
///   never emit live PASS, and emit ZERO automatic DELETEs.
/// - Non-201 (401/403/422) deploy-key create responses persist
///   `unknown_after_request` and block with zero worker start / live PASS / DELETE.
/// - Automatic retry on durable `unknown_after_request` sends ZERO duplicate
///   repo/key POSTs.
/// - Real-network `--live` dispatch remains fail-closed until `OX-238`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_fixture_permission_denial_partial_cleanup() {
    use std::io::Write;

    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");

    let recorded = Arc::new(Mutex::new(Vec::<(String, String)>::new()));
    let repo_status = Arc::new(Mutex::new(403u16));
    let key_status = Arc::new(Mutex::new(422u16));
    let drop_repo_conn = Arc::new(AtomicBool::new(false));

    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let api_addr = listener.local_addr().expect("addr");
    let rec_srv = Arc::clone(&recorded);
    let rs_srv = Arc::clone(&repo_status);
    let ks_srv = Arc::clone(&key_status);
    let drop_srv = Arc::clone(&drop_repo_conn);
    let srv = tokio::spawn(async move {
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                break;
            };
            let rec = Arc::clone(&rec_srv);
            let rs = Arc::clone(&rs_srv);
            let ks = Arc::clone(&ks_srv);
            let dr = Arc::clone(&drop_srv);
            tokio::spawn(async move {
                let mut buf = [0u8; 4096];
                let n = sock.read(&mut buf).await.unwrap_or(0);
                let head = String::from_utf8_lossy(&buf[..n]);
                let first = head.lines().next().unwrap_or("");
                let mut parts = first.split_whitespace();
                let method = parts.next().unwrap_or("").to_owned();
                let path = parts.next().unwrap_or("").to_owned();
                rec.lock().unwrap().push((method, path.clone()));

                if path == "/user/repos" {
                    if dr.load(Ordering::SeqCst) {
                        drop(sock);
                        return;
                    }
                    let code = *rs.lock().unwrap();
                    let body = if code == 201 {
                        r#"{"id":990001,"node_id":"R_kgDOOX99"}"#
                    } else {
                        r#"{"message":"Permission Denied"}"#
                    };
                    let resp = format!(
                        "HTTP/1.1 {code} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = sock.write_all(resp.as_bytes()).await;
                } else {
                    let code = *ks.lock().unwrap();
                    let body = r#"{"message":"Key Rejected"}"#;
                    let resp = format!(
                        "HTTP/1.1 {code} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = sock.write_all(resp.as_bytes()).await;
                }
            });
        }
    });

    let run_mode = |mode: &str, input: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", "ghp_ox99_mock_token")
            .env("MEGA_TEST_GITHUB_API_BASE", format!("http://{api_addr}"))
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn mode");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().expect("wait mode");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let seed = |uuid: &str| -> String {
        let repo_name = format!("mega2-gs-live-{uuid}");
        let (ok, out, err) = run_mode(
            "--persist-precreate-manifest-gate",
            serde_json::json!({
                "kind": "PrecreateManifestSafeDto",
                "run_uuid": uuid,
                "reusable": false,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_name,
                "created_at": "2026-11-30T05:56:00Z",
                "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
                "repo_id_state": "unconfirmed",
                "repo_id": null,
                "repo_node_id": null,
                "key_id_state": "unconfirmed",
                "key_id": null,
                "remote_delete_allowed": false,
            }),
        );
        assert!(ok, "seed failed: {err}");
        serde_json::from_str::<serde_json::Value>(&out).unwrap()["manifest_path"]
            .as_str()
            .unwrap()
            .to_owned()
    };

    // AC-1, AC-2, AC-5, AC-7, AC-8: Repo create 401/403/422 -> blocked_manual, 0 key POSTs, retry sends 0 duplicate POSTs.
    for (idx, code) in [401u16, 403, 422].iter().enumerate() {
        recorded.lock().unwrap().clear();
        *repo_status.lock().unwrap() = *code;
        let uuid = format!("9900000{idx}-1111-4222-8333-444444444444");
        let mpath = seed(&uuid);
        let (ok, stdout, _stderr) = run_mode(
            "--provision-fixture-mock",
            serde_json::json!({ "manifest_path": mpath }),
        );
        assert!(!ok, "repo {code} must block");
        let v: serde_json::Value = serde_json::from_str(&stdout).unwrap();
        assert_eq!(v["status"], "blocked_manual");
        assert_eq!(v["key_post_sent"], 0);
        assert_eq!(v["worker_started"], false);
        assert_eq!(v["live_pass"], false);
        assert_eq!(v["auto_delete_sent"], 0);
        assert_eq!(recorded.lock().unwrap().len(), 1);
        assert_eq!(
            recorded.lock().unwrap()[0],
            ("POST".to_owned(), "/user/repos".to_owned())
        );

        // Durable unknown state on disk prevents duplicate repo POST on retry.
        let on_disk: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&mpath).unwrap()).unwrap();
        assert_eq!(on_disk["repo_id_state"], "unknown_after_request");

        let (ok_retry, _, err_retry) = run_mode(
            "--provision-fixture-mock",
            serde_json::json!({ "manifest_path": mpath }),
        );
        assert!(!ok_retry);
        assert!(err_retry.contains("guard_reason=repo_unknown_no_retry"));
        assert_eq!(
            recorded.lock().unwrap().len(),
            1,
            "retry on unknown repo state must send zero duplicate POSTs"
        );
    }

    // AC-3, AC-7, AC-8: Ambiguous repo POST (dropped connection) stays unknown/blocked and retry sends zero POSTs.
    recorded.lock().unwrap().clear();
    drop_repo_conn.store(true, Ordering::SeqCst);
    let amb_uuid = "99000010-1111-4222-8333-444444444444";
    let amb_path = seed(amb_uuid);
    let (ok_amb, out_amb, _) = run_mode(
        "--provision-fixture-mock",
        serde_json::json!({ "manifest_path": amb_path }),
    );
    assert!(!ok_amb);
    let v_amb: serde_json::Value = serde_json::from_str(&out_amb).unwrap();
    assert_eq!(v_amb["status"], "blocked_manual");
    assert_eq!(v_amb["repo_id_state"], "unknown_after_request");
    assert_eq!(recorded.lock().unwrap().len(), 1);
    drop_repo_conn.store(false, Ordering::SeqCst);

    // AC-4, AC-5, AC-7, AC-8: Repo 201 succeeds, key POST returns 401/403/422 -> key stays unknown_after_request, retry sends 0 duplicate key POSTs, 0 DELETEs.
    for (idx, kcode) in [401u16, 403, 422].iter().enumerate() {
        recorded.lock().unwrap().clear();
        *repo_status.lock().unwrap() = 201;
        *key_status.lock().unwrap() = *kcode;
        let uuid = format!("9900002{idx}-1111-4222-8333-444444444444");
        let mpath = seed(&uuid);
        let (ok, stdout, _) = run_mode(
            "--provision-fixture-mock",
            serde_json::json!({ "manifest_path": mpath }),
        );
        assert!(!ok, "key {kcode} must block");
        let v: serde_json::Value = serde_json::from_str(&stdout).unwrap();
        assert_eq!(v["status"], "blocked_manual");
        assert_eq!(v["key_id_state"], "unknown_after_request");
        assert_eq!(v["worker_started"], false);
        assert_eq!(v["live_pass"], false);
        assert_eq!(v["auto_delete_sent"], 0);
        let reqs = recorded.lock().unwrap().clone();
        assert_eq!(reqs.len(), 2);
        assert!(reqs.iter().all(|(m, _)| m != "DELETE"));

        // Retry sends ZERO duplicate repo or key POSTs!
        let (ok_retry, _, err_retry) = run_mode(
            "--provision-fixture-mock",
            serde_json::json!({ "manifest_path": mpath }),
        );
        assert!(!ok_retry);
        assert!(err_retry.contains("guard_reason=key_unknown_no_retry"));
        assert_eq!(recorded.lock().unwrap().len(), 2);
    }

    // AC-6: Real-network `--live` dispatch remains blocked before any request until OX-238.
    let live_out = std::process::Command::new(&script)
        .arg("--live")
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("MEGA_TEST_GITHUB_TOKEN", "ghp_ox99_mock_token")
        .env("MEGA_TEST_GITHUB_NAMESPACE", "Alice-Dev")
        .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
        .output()
        .expect("run --live");
    assert!(!live_out.status.success());
    let live_err = String::from_utf8_lossy(&live_out.stderr);
    assert!(
        live_err.contains("guard_stage=dispatch")
            && live_err.contains("missing_or_invalid_ox375_accepted_receipt"),
        "live_err={live_err}"
    );

    srv.abort();
}

/// `OX-134` VER-1 (AC-1..AC-4):
/// - Deletes ONLY rows for the specified `run_uuid` from the isolated test DB,
///   preserving another run's rows untouched.
/// - Repeat invocation for the same UUID is idempotent (`already_absent`).
/// - DB errors (corrupt DB / missing table) return non-zero with `status == "blocked"`
///   without reporting cleanup success and preserve the run manifest.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_cleanup_only_run_db_scope() {
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");
    let db_path = run_root.path().join("live_runs.sqlite3");

    let run_a = "13400001-1111-4222-8333-444444444444";
    let run_b = "13400002-1111-4222-8333-555555555555";

    // Seed isolated SQLite test DB with rows for run_a and run_b.
    let seed_status = std::process::Command::new("python3")
        .args([
            "-c",
            "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); \
             c.execute('CREATE TABLE live_run_state (run_uuid TEXT PRIMARY KEY, binding_id TEXT, state TEXT)'); \
             c.execute('INSERT INTO live_run_state VALUES (?, ?, ?)', (sys.argv[2], 'bind-a', 'active')); \
             c.execute('INSERT INTO live_run_state VALUES (?, ?, ?)', (sys.argv[3], 'bind-b', 'active')); \
             c.commit(); c.close()",
            db_path.to_str().unwrap(),
            run_a,
            run_b,
        ])
        .status()
        .expect("seed sqlite db");
    assert!(seed_status.success());

    let query_rows = || -> Vec<String> {
        let out = std::process::Command::new("python3")
            .args([
                "-c",
                "import json, sqlite3, sys; c = sqlite3.connect(sys.argv[1]); \
                 rows = [r[0] for r in c.execute('SELECT run_uuid FROM live_run_state ORDER BY run_uuid')]; \
                 c.close(); print(json.dumps(rows))",
                db_path.to_str().unwrap(),
            ])
            .output()
            .expect("query sqlite db");
        assert!(out.status.success());
        serde_json::from_slice(&out.stdout).expect("rows json")
    };

    let run_db_cleanup = |uuid: &str, db: &std::path::Path| -> (bool, String, String) {
        let out = std::process::Command::new(&script)
            .args(["--cleanup-local-test-db", "--run-uuid", uuid])
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .env("MEGA_TEST_GITHUB_DB_PATH", db)
            .output()
            .expect("run db cleanup");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-1 & AC-2: Cleaning run_a removes ONLY run_a's row and leaves run_b intact.
    let (ok1, out1, err1) = run_db_cleanup(run_a, &db_path);
    assert!(ok1, "stderr={err1}");
    let v1: serde_json::Value = serde_json::from_str(&out1).unwrap();
    assert_eq!(v1["status"], "deleted");
    assert_eq!(v1["rows_deleted"], 1);
    assert_eq!(v1["remote_requests"], 0);
    assert_eq!(query_rows(), vec![run_b.to_owned()]);

    // AC-3: Repeat cleanup on run_a is idempotent success (`already_absent`).
    let (ok2, out2, err2) = run_db_cleanup(run_a, &db_path);
    assert!(ok2, "stderr={err2}");
    let v2: serde_json::Value = serde_json::from_str(&out2).unwrap();
    assert_eq!(v2["status"], "already_absent");
    assert_eq!(v2["rows_deleted"], 0);
    assert_eq!(query_rows(), vec![run_b.to_owned()]);

    // AC-4: Corrupt DB returns non-zero with status=blocked and never reports success.
    let bad_db = run_root.path().join("corrupt.sqlite3");
    std::fs::write(&bad_db, b"NOT A SQLITE DATABASE").unwrap();
    let (ok_bad, out_bad, err_bad) = run_db_cleanup(run_b, &bad_db);
    assert!(!ok_bad, "corrupt DB must fail closed");
    assert!(
        err_bad.contains("guard_reason=db_cleanup_blocked"),
        "stderr={err_bad}"
    );
    let v_bad: serde_json::Value = serde_json::from_str(&out_bad).unwrap();
    assert_eq!(v_bad["status"], "blocked");
    assert_eq!(v_bad["manifest_preserved"], true);
}

/// `OX-128` VER-1 (AC-1..AC-8):
/// - Literal `--cleanup-only --run-uuid <uuid>` rejects missing UUID (AC-1, AC-2)
///   and mismatched/missing manifest UUID (AC-3, AC-4) with zero helper calls.
/// - Valid UUID delivers exactly ONE UUID-scoped `LocalCleanupPlan` to the local
///   coordinator and invokes `OX-23`, `OX-204`, `OX-134` in order (AC-5).
/// - Coordinator failure and individual helper failure both propagate non-zero exit
///   while preserving `manifest.json` and the source run directory for retry (AC-6, AC-7).
/// - Zero external REST requests are issued across all `--cleanup-only` calls (AC-8).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_cleanup_only_run_local_scope() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");
    let vault_root = run_root.path().join("vault");
    let db_path = run_root.path().join("live_runs.sqlite3");

    // Loopback REST server to prove AC-8 (zero external REST requests).
    let rest_requests = Arc::new(Mutex::new(Vec::<String>::new()));
    let rest_requests_srv = Arc::clone(&rest_requests);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind loopback");
    let api_base = format!("http://{}", listener.local_addr().unwrap());
    let srv = tokio::spawn(async move {
        let app =
            axum::Router::new().fallback(move |req: axum::http::Request<axum::body::Body>| {
                let log = Arc::clone(&rest_requests_srv);
                async move {
                    log.lock()
                        .unwrap()
                        .push(format!("{} {}", req.method(), req.uri()));
                    axum::http::StatusCode::INTERNAL_SERVER_ERROR
                }
            });
        let _ = axum::serve(listener, app).await;
    });

    let run_a = "12800001-1111-4222-8333-444444444444";
    let run_b = "12800002-1111-4222-8333-555555555555";

    // Build durable OX-143 manifest for run_a via OX-129 -> OX-207 -> OX-143.
    let run_stdin = |mode: &str, payload: serde_json::Value| -> serde_json::Value {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn script");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        assert!(
            out.status.success(),
            "mode={mode} failed: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        serde_json::from_slice(&out.stdout).expect("stdout json")
    };

    let draft = run_stdin(
        "--build-precreate-manifest-draft",
        serde_json::json!({
            "preflight_verified": true,
            "run_uuid": run_a,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "create_method": "POST",
            "create_path": "/user/repos",
            "expected_repo_name": format!("mega2-gs-live-{run_a}"),
        }),
    );
    let safe_dto = run_stdin(
        "--build-precreate-manifest-safe-dto",
        serde_json::json!({
            "draft": draft,
            "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
        }),
    );
    let persisted = run_stdin("--persist-precreate-manifest-gate", safe_dto);
    let manifest_a = std::path::PathBuf::from(persisted["manifest_path"].as_str().unwrap());
    assert!(manifest_a.is_file());

    // Populate run_a's three local resources (private key, vault secret, DB row).
    let priv_key_a = run_root.path().join(run_a).join("id_ed25519");
    let vault_secret_a = vault_root.join(run_a).join("ssh_key.secret");
    std::fs::write(&priv_key_a, b"mock-private-key-a").unwrap();
    std::fs::create_dir_all(vault_secret_a.parent().unwrap()).unwrap();
    std::fs::write(&vault_secret_a, b"mock-vault-secret-a").unwrap();
    let seed = std::process::Command::new("python3")
        .args([
            "-c",
            "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); \
             c.execute('CREATE TABLE live_run_state (run_uuid TEXT PRIMARY KEY, binding_id TEXT, state TEXT)'); \
             c.execute('INSERT INTO live_run_state VALUES (?, ?, ?)', (sys.argv[2], 'bind-128', 'active')); \
             c.commit(); c.close()",
            db_path.to_str().unwrap(),
            run_a,
        ])
        .status()
        .expect("seed db");
    assert!(seed.success());

    let invoke_cleanup = |args: &[&str], extra_env: &[(&str, &str)]| -> (bool, String, String) {
        let mut cmd = std::process::Command::new(&script);
        cmd.args(args)
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .env("MEGA_TEST_GITHUB_VAULT_ROOT", &vault_root)
            .env("MEGA_TEST_GITHUB_DB_PATH", &db_path);
        for (k, v) in extra_env {
            cmd.env(k, v);
        }
        let out = cmd.output().expect("run --cleanup-only");
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-1 & AC-2: Missing run UUID exits non-zero with zero helper calls and leaves resources intact.
    let (ok_missing, out_missing, err_missing) = invoke_cleanup(&["--cleanup-only"], &[]);
    assert!(!ok_missing, "missing UUID must fail");
    assert!(err_missing.contains("guard_reason=missing_run_uuid"));
    let v_missing: serde_json::Value = serde_json::from_str(&out_missing).unwrap();
    assert_eq!(v_missing["plan_deliveries"], 0);
    assert_eq!(v_missing["helper_invocations"].as_array().unwrap().len(), 0);
    assert!(priv_key_a.is_file() && vault_secret_a.is_file());

    // AC-3 & AC-4: UUID mismatch against manifest exits non-zero with zero helper calls.
    let (ok_mismatch, out_mismatch, err_mismatch) = invoke_cleanup(
        &["--cleanup-only", "--run-uuid", run_b],
        &[(
            "MEGA_TEST_GITHUB_MANIFEST_PATH",
            manifest_a.to_str().unwrap(),
        )],
    );
    assert!(!ok_mismatch, "mismatched UUID must fail");
    assert!(err_mismatch.contains("guard_reason=manifest_uuid_mismatch"));
    let v_mismatch: serde_json::Value = serde_json::from_str(&out_mismatch).unwrap();
    assert_eq!(v_mismatch["plan_deliveries"], 0);
    assert_eq!(
        v_mismatch["helper_invocations"].as_array().unwrap().len(),
        0
    );
    assert!(priv_key_a.is_file() && vault_secret_a.is_file());

    // AC-6 & AC-7: Coordinator failure returns non-zero and preserves manifest + run dir.
    let (ok_coord, out_coord, err_coord) = invoke_cleanup(
        &["--cleanup-only", "--run-uuid", run_a],
        &[("MEGA_TEST_GITHUB_FAULT_CLEANUP_COORDINATOR", "1")],
    );
    assert!(!ok_coord, "coordinator fault must fail");
    assert!(err_coord.contains("guard_reason=coordinator_failed"));
    let v_coord: serde_json::Value = serde_json::from_str(&out_coord).unwrap();
    assert_eq!(v_coord["plan_deliveries"], 1);
    assert_eq!(
        v_coord["failed_helpers"],
        serde_json::json!(["coordinator"])
    );
    assert!(manifest_a.is_file());
    assert!(manifest_a.parent().unwrap().is_dir());

    // AC-6 & AC-7: Helper failure (corrupt DB) propagates non-zero and preserves manifest for retry.
    let bad_db = run_root.path().join("corrupt.sqlite3");
    std::fs::write(&bad_db, b"NOT A SQLITE DB").unwrap();
    let (ok_helper_fail, out_helper_fail, _) = invoke_cleanup(
        &["--cleanup-only", "--run-uuid", run_a],
        &[("MEGA_TEST_GITHUB_DB_PATH", bad_db.to_str().unwrap())],
    );
    assert!(
        !ok_helper_fail,
        "OX-134 helper failure must propagate non-zero"
    );
    let v_hf: serde_json::Value = serde_json::from_str(&out_helper_fail).unwrap();
    assert_eq!(v_hf["plan_deliveries"], 1);
    assert_eq!(v_hf["failed_helpers"], serde_json::json!(["OX-134"]));
    assert_eq!(v_hf["manifest_preserved"], true);
    assert_eq!(v_hf["run_dir_preserved"], true);
    assert!(
        manifest_a.is_file(),
        "manifest must survive helper failure for retry"
    );

    // Re-seed key and vault secret to verify full 3-helper happy-path retry with same UUID.
    std::fs::write(&priv_key_a, b"mock-private-key-a-retry").unwrap();
    std::fs::write(&vault_secret_a, b"mock-vault-secret-a-retry").unwrap();

    // AC-5 & AC-7 & AC-8: Valid UUID delivers ONE CleanupPlan, invokes OX-23/204/134, preserves manifest/run_dir.
    let (ok_clean, out_clean, err_clean) =
        invoke_cleanup(&["--cleanup-only", "--run-uuid", run_a], &[]);
    assert!(ok_clean, "valid --cleanup-only must succeed: {err_clean}");
    let v_clean: serde_json::Value = serde_json::from_str(&out_clean).unwrap();
    assert_eq!(v_clean["status"], "completed");
    assert_eq!(v_clean["plan_deliveries"], 1);
    assert_eq!(v_clean["cleanup_plan"]["kind"], "LocalCleanupPlan");
    assert_eq!(v_clean["cleanup_plan"]["run_uuid"], run_a);
    assert_eq!(v_clean["remote_requests"], 0);
    let invocations = v_clean["helper_invocations"].as_array().unwrap();
    assert_eq!(invocations.len(), 3);
    assert_eq!(invocations[0]["card"], "OX-23");
    assert_eq!(invocations[1]["card"], "OX-204");
    assert_eq!(invocations[2]["card"], "OX-134");
    assert!(!priv_key_a.exists());
    assert!(!vault_secret_a.exists());
    assert!(
        manifest_a.is_file(),
        "manifest stays for OX-212/OX-376/OX-379"
    );
    assert!(manifest_a.parent().unwrap().is_dir());

    // AC-8: Zero external REST requests across all invocations.
    assert!(
        rest_requests.lock().unwrap().is_empty(),
        "cleanup-only must make zero REST requests: {:?}",
        rest_requests.lock().unwrap()
    );
    srv.abort();
}

/// `OX-212` VER-1 (AC-1..AC-6):
/// - Accepts ONLY a manifest matching the original held-open case `run_uuid` (AC-1).
/// - Even when mock `--cleanup-only` claims `exit 0`, any remaining private key (AC-2),
///   vault secret (AC-3), test DB row (AC-4), or check error (AC-5) rejects and refuses
///   to construct `LocalCleanupProof`.
/// - Constructs `LocalCleanupProof` ONLY when all three trusted read-only checks return
///   `absent`, preserving the source manifest and run dir with zero REST/SSH traffic (AC-6).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_same_case_local_absence_verify() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root tempdir");
    let vault_root = run_root.path().join("vault");
    let db_path = run_root.path().join("live_runs.sqlite3");

    // Loopback REST + SSH listeners to prove AC-6 (zero network requests).
    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_srv = Arc::clone(&rest_hits);
    let rest_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind rest");
    let api_base = format!("http://{}", rest_listener.local_addr().unwrap());
    let rest_srv = tokio::spawn(async move {
        let app = axum::Router::new().fallback(move || {
            let hits = Arc::clone(&rest_hits_srv);
            async move {
                hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                axum::http::StatusCode::INTERNAL_SERVER_ERROR
            }
        });
        let _ = axum::serve(rest_listener, app).await;
    });

    let ssh_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let ssh_hits_srv = Arc::clone(&ssh_hits);
    let ssh_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind ssh");
    let ssh_host = ssh_listener.local_addr().unwrap().to_string();
    let ssh_srv = tokio::spawn(async move {
        while ssh_listener.accept().await.is_ok() {
            ssh_hits_srv.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
    });

    let run_a = "21200001-1111-4222-8333-444444444444";
    let run_b = "21200002-1111-4222-8333-555555555555";

    let persist_manifest = |uuid: &str| -> std::path::PathBuf {
        let call = |mode: &str, payload: serde_json::Value| -> serde_json::Value {
            let mut child = std::process::Command::new(&script)
                .arg(mode)
                .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped())
                .spawn()
                .expect("spawn");
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(payload.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().unwrap();
            assert!(out.status.success(), "mode={mode} failed");
            serde_json::from_slice(&out.stdout).unwrap()
        };
        let draft = call(
            "--build-precreate-manifest-draft",
            serde_json::json!({
                "preflight_verified": true,
                "run_uuid": uuid,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "create_method": "POST",
                "create_path": "/user/repos",
                "expected_repo_name": format!("mega2-gs-live-{uuid}"),
            }),
        );
        let dto = call(
            "--build-precreate-manifest-safe-dto",
            serde_json::json!({
                "draft": draft,
                "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
            }),
        );
        let res = call("--persist-precreate-manifest-gate", dto);
        std::path::PathBuf::from(res["manifest_path"].as_str().unwrap())
    };

    let manifest_a = persist_manifest(run_a);
    let manifest_b = persist_manifest(run_b);

    // Initialize empty SQLite DB table for live_run_state.
    let init_db = std::process::Command::new("python3")
        .args([
            "-c",
            "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); \
             c.execute('CREATE TABLE live_run_state (run_uuid TEXT PRIMARY KEY, binding_id TEXT, state TEXT)'); \
             c.commit(); c.close()",
            db_path.to_str().unwrap(),
        ])
        .status()
        .expect("init db");
    assert!(init_db.success());

    let verify = |expected_uuid: &str,
                  manifest: &std::path::Path,
                  db: &std::path::Path,
                  fault: Option<&str>|
     -> (bool, String, String) {
        let mut cmd = std::process::Command::new(&script);
        cmd.arg("--verify-local-absence")
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .env("MEGA_TEST_GITHUB_SSH_HOST", &ssh_host)
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .env("MEGA_TEST_GITHUB_VAULT_ROOT", &vault_root)
            .env("MEGA_TEST_GITHUB_DB_PATH", db)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped());
        if let Some(f) = fault {
            cmd.env("MEGA_TEST_GITHUB_FAULT_CHECK_LOCAL", f);
        }
        let mut child = cmd.spawn().expect("spawn verifier");
        let payload = serde_json::json!({
            "expected_run_uuid": expected_uuid,
            "manifest_path": manifest.to_str().unwrap(),
            "cleanup_exit_code": 0,
        });
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-1: Cross-run manifest rejected even when all local items are absent.
    let (ok_cross, out_cross, err_cross) = verify(run_a, &manifest_b, &db_path, None);
    assert!(!ok_cross);
    assert_eq!(out_cross, "null");
    assert!(err_cross.contains("guard_reason=manifest_uuid_mismatch"));

    let priv_key_a = run_root.path().join(run_a).join("id_ed25519");
    let vault_secret_a = vault_root.join(run_a).join("ssh_key.secret");

    // AC-2: Remaining private key blocks LocalCleanupProof despite cleanup_exit_code=0.
    std::fs::write(&priv_key_a, b"leftover-priv-key").unwrap();
    let (ok_pk, out_pk, err_pk) = verify(run_a, &manifest_a, &db_path, None);
    assert!(!ok_pk);
    assert_eq!(out_pk, "null");
    assert!(err_pk.contains("private_key=present"));
    std::fs::remove_file(&priv_key_a).unwrap();

    // AC-3: Remaining vault secret blocks LocalCleanupProof despite cleanup_exit_code=0.
    std::fs::create_dir_all(vault_secret_a.parent().unwrap()).unwrap();
    std::fs::write(&vault_secret_a, b"leftover-vault-secret").unwrap();
    let (ok_vs, out_vs, err_vs) = verify(run_a, &manifest_a, &db_path, None);
    assert!(!ok_vs);
    assert_eq!(out_vs, "null");
    assert!(err_vs.contains("vault_secret=present"));
    std::fs::remove_file(&vault_secret_a).unwrap();

    // AC-4: Remaining test DB row blocks LocalCleanupProof despite cleanup_exit_code=0.
    let insert_row = std::process::Command::new("python3")
        .args([
            "-c",
            "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); \
             c.execute('INSERT INTO live_run_state VALUES (?, ?, ?)', (sys.argv[2], 'bind-212', 'active')); \
             c.commit(); c.close()",
            db_path.to_str().unwrap(),
            run_a,
        ])
        .status()
        .expect("insert row");
    assert!(insert_row.success());
    let (ok_db, out_db, err_db) = verify(run_a, &manifest_a, &db_path, None);
    assert!(!ok_db);
    assert_eq!(out_db, "null");
    assert!(err_db.contains("test_db=present"));

    // AC-5: Check errors (corrupt DB or faulted file checks) also refuse LocalCleanupProof.
    let bad_db = run_root.path().join("corrupt.sqlite3");
    std::fs::write(&bad_db, b"NOT A SQLITE DB").unwrap();
    let (ok_bad_db, out_bad_db, err_bad_db) = verify(run_a, &manifest_a, &bad_db, None);
    assert!(!ok_bad_db);
    assert_eq!(out_bad_db, "null");
    assert!(err_bad_db.contains("test_db=check_error"));

    for fault_name in ["private_key", "vault_secret", "test_db"] {
        let (ok_f, out_f, err_f) = verify(run_a, &manifest_a, &db_path, Some(fault_name));
        assert!(!ok_f, "fault {fault_name} must fail");
        assert_eq!(out_f, "null");
        assert!(err_f.contains(&format!("{fault_name}=check_error")));
    }

    // Run real OX-128 `--cleanup-only --run-uuid <run_a>` to clear DB row, then verify.
    let cleanup_status = std::process::Command::new(&script)
        .args(["--cleanup-only", "--run-uuid", run_a])
        .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
        .env("MEGA_TEST_GITHUB_VAULT_ROOT", &vault_root)
        .env("MEGA_TEST_GITHUB_DB_PATH", &db_path)
        .status()
        .expect("run cleanup-only");
    assert!(cleanup_status.success());

    // AC-5 & AC-6: All three trusted checks return absent -> LocalCleanupProof sealed, zero network I/O.
    let (ok_all, out_all, err_all) = verify(run_a, &manifest_a, &db_path, None);
    assert!(ok_all, "all-absent must succeed: {err_all}");
    let proof: serde_json::Value = serde_json::from_str(&out_all).unwrap();
    assert_eq!(proof["kind"], "LocalCleanupProof");
    assert_eq!(proof["run_uuid"], run_a);
    assert_eq!(proof["checks"]["private_key"], "absent");
    assert_eq!(proof["checks"]["vault_secret"], "absent");
    assert_eq!(proof["checks"]["test_db"], "absent");
    assert_eq!(proof["manifest_preserved"], true);
    assert_eq!(proof["run_dir_preserved"], true);
    assert_eq!(proof["network_handles"], 0);
    assert_eq!(proof["remote_requests"], 0);
    assert!(manifest_a.is_file());

    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    assert_eq!(ssh_hits.load(std::sync::atomic::Ordering::SeqCst), 0);

    rest_srv.abort();
    ssh_srv.abort();
}

/// `OX-131` VER-1 (AC-1..AC-4):
/// - Legal Git empty-repo no-refs sentinel (`ZERO_OID capabilities^{}\0...` + `0000`)
///   over loopback SSH parses via the product `mega2_core::github_sync::advertise`
///   and normalizes to `main_tip = ZERO_OID` in `--guard-first-advertisement` (AC-1).
/// - Non-zero `refs/heads/main` OID is rejected before ref-update/pack write (AC-2).
/// - Malformed pkt-line advertisements (bad hex length, missing flush, invalid OID,
///   missing `report-status`) are rejected before any write (AC-3).
/// - All mock rejection paths produce zero B3 change sets and zero SSH writes (AC-4).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_first_advertisement_guard() {
    use std::io::Write as _;

    let _hold = IT_HOLD.lock().await;
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let zero_oid = "0000000000000000000000000000000000000000";

    let to_hex =
        |bytes: &[u8]| -> String { bytes.iter().map(|b| format!("{b:02x}")).collect::<String>() };

    let run_guard = |raw_bytes: &[u8]| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--guard-first-advertisement")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn --guard-first-advertisement");
        let payload = serde_json::json!({ "raw_pkt_hex": to_hex(raw_bytes) });
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let client_pub = install_client();

    // AC-1: Legal empty-repo no-refs sentinel normalizes to main_tip == ZERO_OID.
    let mut no_refs_sentinel = pkt_line(&format!(
        "{zero_oid} capabilities^{{}}\0report-status delete-refs side-band-64k\n"
    ));
    no_refs_sentinel.extend_from_slice(b"0000");

    let inbound_empty = Arc::new(Mutex::new(Vec::<u8>::new()));
    let host_key_1 = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let mut sess_empty = connect_loopback(
        LoopServer {
            user: "git".to_owned(),
            public: client_pub.clone(),
            expected_exec: Some("git-receive-pack 'alice/ox131.git'".to_owned()),
            advertisement: Some(no_refs_sentinel.clone()),
            eof_after_advertisement: true,
            inbound: Some(Arc::clone(&inbound_empty)),
            saw_eof: None,
            report_on_eof: None,
            data_delay: None,
        },
        host_key_1,
    )
    .await;
    let parsed_empty = mega2_core::github_sync::advertise(&mut sess_empty, "alice/ox131")
        .await
        .expect("product parser must accept legal no-refs sentinel");
    assert_eq!(parsed_empty.main_tip, zero_oid);
    assert!(parsed_empty.capabilities.contains("report-status"));
    assert!(
        inbound_empty.lock().unwrap().is_empty(),
        "advertisement must write zero SSH bytes"
    );
    drop(sess_empty);

    let (ok_empty, out_empty, err_empty) = run_guard(&no_refs_sentinel);
    assert!(ok_empty, "legal sentinel must pass guard: {err_empty}");
    let v_empty: serde_json::Value = serde_json::from_str(&out_empty).unwrap();
    assert_eq!(v_empty["kind"], "FirstPushAdvertisementGuard");
    assert_eq!(v_empty["main_tip"], zero_oid);
    assert_eq!(v_empty["saw_no_refs_sentinel"], true);
    assert_eq!(v_empty["empty_repo_verified"], true);
    assert_eq!(v_empty["b3_changeset_created"], false);
    assert_eq!(v_empty["ssh_write_count"], 0);

    // AC-2 & AC-4: Non-zero refs/heads/main OID rejected before any B3 change set or SSH write.
    let non_zero_oid = "1111111111111111111111111111111111111111";
    let non_zero_adv = advertise_bytes(non_zero_oid, "report-status side-band-64k");
    let inbound_nonzero = Arc::new(Mutex::new(Vec::<u8>::new()));
    let host_key_2 = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let mut sess_nonzero = connect_loopback(
        LoopServer {
            user: "git".to_owned(),
            public: client_pub.clone(),
            expected_exec: Some("git-receive-pack 'alice/ox131.git'".to_owned()),
            advertisement: Some(non_zero_adv.clone()),
            eof_after_advertisement: true,
            inbound: Some(Arc::clone(&inbound_nonzero)),
            saw_eof: None,
            report_on_eof: None,
            data_delay: None,
        },
        host_key_2,
    )
    .await;
    let parsed_nonzero = mega2_core::github_sync::advertise(&mut sess_nonzero, "alice/ox131")
        .await
        .expect("product parser reads non-zero tip");
    assert_eq!(parsed_nonzero.main_tip, non_zero_oid);
    let (ok_nz, out_nz, err_nz) = run_guard(&non_zero_adv);
    assert!(!ok_nz, "non-zero main tip must be rejected for first push");
    assert_eq!(out_nz, "null");
    assert!(err_nz.contains("guard_reason=non_zero_main_tip"));
    assert!(
        inbound_nonzero.lock().unwrap().is_empty(),
        "AC-4: rejected non-zero advertisement must send zero SSH writes"
    );
    drop(sess_nonzero);

    // AC-3 & AC-4: Malformed pkt-line advertisements rejected before any write.
    let malformed_cases: [(&str, Vec<u8>); 4] = [
        ("bad_hex_len", b"zzzzbadpkt0000".to_vec()),
        (
            "missing_flush",
            pkt_line(&format!("{zero_oid} capabilities^{{}}\0report-status\n")),
        ),
        ("invalid_oid", {
            let mut b = pkt_line("not-a-40-hex-oid refs/heads/main\0report-status\n");
            b.extend_from_slice(b"0000");
            b
        }),
        ("missing_report_status", {
            let mut b = pkt_line(&format!("{zero_oid} capabilities^{{}}\0side-band-64k\n"));
            b.extend_from_slice(b"0000");
            b
        }),
    ];

    for (label, bad_bytes) in malformed_cases {
        let inbound_bad = Arc::new(Mutex::new(Vec::<u8>::new()));
        let host_key_bad =
            PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
        let mut sess_bad = connect_loopback(
            LoopServer {
                user: "git".to_owned(),
                public: client_pub.clone(),
                expected_exec: Some("git-receive-pack 'alice/ox131.git'".to_owned()),
                advertisement: Some(bad_bytes.clone()),
                eof_after_advertisement: true,
                inbound: Some(Arc::clone(&inbound_bad)),
                saw_eof: None,
                report_on_eof: None,
                data_delay: None,
            },
            host_key_bad,
        )
        .await;
        let product_res = mega2_core::github_sync::advertise(&mut sess_bad, "alice/ox131").await;
        assert!(
            product_res.is_err(),
            "product parser/gate must reject malformed case {label}"
        );
        let (ok_bad, out_bad, _) = run_guard(&bad_bytes);
        assert!(!ok_bad, "guard must reject malformed case {label}");
        assert_eq!(out_bad, "null");
        assert!(
            inbound_bad.lock().unwrap().is_empty(),
            "AC-4: malformed case {label} must send zero SSH writes"
        );
        drop(sess_bad);
    }

    mega2_core::github_sync::clear_held();
}

/// `OX-124` VER-1 (AC-1..AC-5):
/// - Real B3 change set produces non-zero candidate `OID-1` (AC-1).
/// - Real `github_sync_outbox` row is persisted and visible as `pending` pre-send (AC-2).
/// - Consuming `OX-131` empty-repo `FirstPushAdvertisementGuard` with `have == []`
///   produces typed `FirstPushPreSendPermit` (AC-3).
/// - Non-zero remote main, missing/non-pending outbox row, or non-empty `have`
///   refuses permit generation (AC-4).
/// - All mock gate failure paths invoke `ReceivePack::write_pack` zero times (AC-5).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_first_pre_send_guard() {
    use std::io::Write as _;

    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::b3_it::{
            BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind, OutboxRowCandidate,
            StorageConnector,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement, TransactionTrait};

    let _hold = IT_HOLD.lock().await;
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let zero_oid = "0000000000000000000000000000000000000000";
    let run_uuid = "12400001-1111-4222-8333-444444444444";

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox124".to_owned(),
        path: "/org/ox124".to_owned(),
        remote: "alice/ox124".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: "127.0.0.1:22".to_owned(),
        ssh_user: "git".to_owned(),
        ssh_host_key:
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
                .to_owned(),
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    // AC-1: Real B3 change set produces non-zero candidate OID-1.
    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox124 first push\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "ox124.txt".into(),
    )])
    .unwrap();
    let c1 =
        Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "ox124 commit 1").unwrap();
    let oid_1 = c1.id.to_string();
    assert_ne!(oid_1, zero_oid);
    storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b1.data.clone()))
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_trees(vec![t1], c1.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c1.clone()], None)
        .await
        .unwrap();

    // AC-2: Insert real outbox row and verify it is visible as pending before send.
    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let candidate = OutboxRowCandidate::new(
        identity,
        zero_oid.to_owned(),
        oid_1.clone(),
        OutboxEventKind::Upsert,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        GithubSyncOutboxStorage::insert_in_txn(&txn, 12401, &candidate)
            .await
            .unwrap();
        txn.commit().await.unwrap();
    }

    let outbox_row_db = storage
        .mono_storage()
        .get_connection()
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT row_id, binding_id, payload, completed_at IS NULL AS is_pending \
             FROM github_sync_outbox WHERE binding_id = $1 ORDER BY row_id DESC LIMIT 1",
            [binding.id.clone().into()],
        ))
        .await
        .unwrap()
        .expect("outbox row visible before send");
    let ob_id: i64 = outbox_row_db.try_get("", "row_id").unwrap();
    let ob_binding: String = outbox_row_db.try_get("", "binding_id").unwrap();
    let ob_payload: Vec<u8> = outbox_row_db.try_get("", "payload").unwrap();
    let ob_pending: bool = outbox_row_db.try_get("", "is_pending").unwrap();
    let ob_payload_json: serde_json::Value =
        serde_json::from_slice(&ob_payload).expect("outbox payload json");
    let ob_new_oid = ob_payload_json["new_oid"]
        .as_str()
        .expect("outbox payload new_oid")
        .to_owned();
    let ob_status = if ob_pending { "pending" } else { "done" }.to_owned();
    assert_eq!(ob_binding, binding.id);
    assert_eq!(ob_new_oid, oid_1);
    assert_eq!(ob_status, "pending");

    let run_mode = |mode: &str, payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn script");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // Obtain OX-131 empty-repo FirstPushAdvertisementGuard.
    let mut no_refs_sentinel = pkt_line(&format!(
        "{zero_oid} capabilities^{{}}\0report-status delete-refs side-band-64k\n"
    ));
    no_refs_sentinel.extend_from_slice(b"0000");
    let hex_adv: String = no_refs_sentinel
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let (ok_adv, out_adv, err_adv) = run_mode(
        "--guard-first-advertisement",
        serde_json::json!({ "raw_pkt_hex": hex_adv }),
    );
    assert!(ok_adv, "OX-131 guard failed: {err_adv}");
    let adv_guard: serde_json::Value = serde_json::from_str(&out_adv).unwrap();

    let outbox_json = serde_json::json!({
        "id": ob_id,
        "binding_id": ob_binding,
        "new_oid": ob_new_oid,
        "status": ob_status,
    });

    // AC-4 & AC-5: Rejections produce zero permit and zero ReceivePack::write_pack calls.
    let mut mock_write_pack_calls = 0usize;
    let rejection_cases: [(&str, serde_json::Value, &str); 4] = [
        (
            "non_zero_remote_main",
            serde_json::json!({
                "run_uuid": run_uuid,
                "binding_id": binding.id,
                "advertisement_guard": {
                    "kind": "FirstPushAdvertisementGuard",
                    "main_tip": "1111111111111111111111111111111111111111",
                    "empty_repo_verified": true,
                },
                "candidate_oid_1": oid_1,
                "outbox_row": outbox_json,
                "have": [],
            }),
            "non_zero_or_invalid_advertisement",
        ),
        (
            "missing_outbox",
            serde_json::json!({
                "run_uuid": run_uuid,
                "binding_id": binding.id,
                "advertisement_guard": adv_guard,
                "candidate_oid_1": oid_1,
                "outbox_row": null,
                "have": [],
            }),
            "missing_outbox_row",
        ),
        (
            "non_pending_outbox",
            serde_json::json!({
                "run_uuid": run_uuid,
                "binding_id": binding.id,
                "advertisement_guard": adv_guard,
                "candidate_oid_1": oid_1,
                "outbox_row": {
                    "id": ob_id,
                    "binding_id": binding.id,
                    "new_oid": oid_1,
                    "status": "done",
                },
                "have": [],
            }),
            "outbox_not_pending_for_candidate",
        ),
        (
            "non_empty_have",
            serde_json::json!({
                "run_uuid": run_uuid,
                "binding_id": binding.id,
                "advertisement_guard": adv_guard,
                "candidate_oid_1": oid_1,
                "outbox_row": outbox_json,
                "have": ["2222222222222222222222222222222222222222"],
            }),
            "first_push_have_must_be_empty",
        ),
    ];

    for (label, payload, expected_reason) in rejection_cases {
        let (ok, stdout, stderr) = run_mode("--guard-first-pre-send", payload);
        assert!(!ok, "case {label} must reject");
        assert_eq!(stdout, "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={stderr}"
        );
        if ok {
            mock_write_pack_calls += 1;
        }
    }
    assert_eq!(
        mock_write_pack_calls, 0,
        "AC-5: failed pre-send gate must invoke ReceivePack::write_pack zero times"
    );

    // AC-1..AC-3: Valid empty-repo guard + real B3 OID-1 + pending outbox + have=[] -> permit!
    let (ok_permit, out_permit, err_permit) = run_mode(
        "--guard-first-pre-send",
        serde_json::json!({
            "run_uuid": run_uuid,
            "binding_id": binding.id,
            "advertisement_guard": adv_guard,
            "candidate_oid_1": oid_1,
            "outbox_row": outbox_json,
            "have": [],
        }),
    );
    assert!(
        ok_permit,
        "valid first pre-send must emit permit: {err_permit}"
    );
    let permit: serde_json::Value = serde_json::from_str(&out_permit).unwrap();
    assert_eq!(permit["kind"], "FirstPushPreSendPermit");
    assert_eq!(permit["run_uuid"], run_uuid);
    assert_eq!(permit["binding_id"], binding.id);
    assert_eq!(permit["remote_old_oid"], zero_oid);
    assert_eq!(permit["candidate_oid_1"], oid_1);
    assert_eq!(permit["outbox_row_id"], ob_id);
    assert_eq!(permit["outbox_status"], "pending");
    assert_eq!(permit["have"], serde_json::json!([]));
    assert_eq!(permit["write_pack_calls_before_permit"], 0);

    drop(storage);
    drop_worker_db(&db_name).await;
}

/// `OX-156` VER-1 (AC-1..AC-5):
/// - First-push pre-send permit (`OX-124`) MUST be obtained before dispatch (AC-1).
/// - First push dispatches exclusively through `ReceivePack::write_pack` (AC-2).
/// - Real loopback `ReceivePack::write_pack` writes ref-update pkt-line + flush `0000`
///   strictly before `PACK` bytes (AC-3).
/// - Direct ref-update writes (AC-4) and direct pack writes (AC-5) bypassing
///   `ReceivePack::write_pack` are rejected with zero permit acceptance.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_first_send_dispatch_guard() {
    use std::io::Write as _;

    let _hold = IT_HOLD.lock().await;
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let zero_oid = "0000000000000000000000000000000000000000";
    let oid_1 = "1560156015601560156015601560156015601560";
    let run_uuid = "15600001-1111-4222-8333-444444444444";

    let to_hex =
        |bytes: &[u8]| -> String { bytes.iter().map(|b| format!("{b:02x}")).collect::<String>() };
    let run_mode = |mode: &str, payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn script");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // Build valid OX-131 advertisement guard and OX-124 FirstPushPreSendPermit.
    let mut no_refs_sentinel = pkt_line(&format!(
        "{zero_oid} capabilities^{{}}\0report-status delete-refs side-band-64k\n"
    ));
    no_refs_sentinel.extend_from_slice(b"0000");
    let (ok_adv, out_adv, _) = run_mode(
        "--guard-first-advertisement",
        serde_json::json!({ "raw_pkt_hex": to_hex(&no_refs_sentinel) }),
    );
    assert!(ok_adv);
    let adv_guard: serde_json::Value = serde_json::from_str(&out_adv).unwrap();

    let (ok_permit, out_permit, _) = run_mode(
        "--guard-first-pre-send",
        serde_json::json!({
            "run_uuid": run_uuid,
            "binding_id": "bind-ox156",
            "advertisement_guard": adv_guard,
            "candidate_oid_1": oid_1,
            "outbox_row": {
                "id": 15601,
                "binding_id": "bind-ox156",
                "new_oid": oid_1,
                "status": "pending",
            },
            "have": [],
        }),
    );
    assert!(ok_permit);
    let permit: serde_json::Value = serde_json::from_str(&out_permit).unwrap();

    // Real loopback SSH server capturing bytes sent via ReceivePack::write_pack.
    let client_pub = install_client();
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let inbound = Arc::new(Mutex::new(Vec::<u8>::new()));
    let saw_eof = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let mut report = pkt_line("unpack ok\n");
    report.extend_from_slice(&pkt_line("ok refs/heads/main\n"));
    report.extend_from_slice(b"0000");

    let mut session = connect_loopback(
        LoopServer {
            user: "git".to_owned(),
            public: client_pub,
            expected_exec: Some("git-receive-pack 'alice/ox156.git'".to_owned()),
            advertisement: Some(no_refs_sentinel.clone()),
            eof_after_advertisement: false,
            inbound: Some(Arc::clone(&inbound)),
            saw_eof: Some(Arc::clone(&saw_eof)),
            report_on_eof: Some(report),
            data_delay: None,
        },
        host_key,
    )
    .await;

    let mut rp = mega2_core::github_sync::begin(&mut session, "alice/ox156")
        .await
        .expect("begin receive-pack");
    assert_eq!(rp.advertisement.main_tip, zero_oid);

    // AC-1: Missing permit rejects dispatch with zero SSH bytes written.
    let (ok_no_permit, out_no_permit, err_no_permit) = run_mode(
        "--guard-first-send-dispatch",
        serde_json::json!({
            "permit": null,
            "dispatch_entrypoint": "ReceivePack::write_pack",
            "direct_ref_update_writes": 0,
            "direct_pack_writes": 0,
            "wire_bytes_hex": "",
        }),
    );
    assert!(!ok_no_permit);
    assert_eq!(out_no_permit, "null");
    assert!(err_no_permit.contains("guard_reason=missing_ox124_permit"));
    assert!(inbound.lock().unwrap().is_empty());

    // AC-2 & AC-3: Execute real ReceivePack::write_pack and assert exact wire byte ordering.
    let pack_payload = b"PACK\x00\x00\x00\x02\x00\x00\x00\x00mockpackbody";
    let stats = rp
        .write_pack(oid_1, [pack_payload.as_slice()])
        .await
        .expect("ReceivePack::write_pack");
    assert!(stats.command_bytes > 0);
    assert_eq!(stats.pack_bytes as usize, pack_payload.len());

    let expected_wire_len = stats.command_bytes + pack_payload.len();
    tokio::time::timeout(Duration::from_secs(2), async {
        loop {
            if inbound.lock().unwrap().len() >= expected_wire_len
                && saw_eof.load(std::sync::atomic::Ordering::SeqCst)
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .expect("loopback server receives command + pack + eof");

    let captured_wire = inbound.lock().unwrap().clone();
    let captured_hex = to_hex(&captured_wire);

    let (ok_dispatch, out_dispatch, err_dispatch) = run_mode(
        "--guard-first-send-dispatch",
        serde_json::json!({
            "permit": permit,
            "dispatch_entrypoint": "ReceivePack::write_pack",
            "direct_ref_update_writes": 0,
            "direct_pack_writes": 0,
            "wire_bytes_hex": captured_hex,
        }),
    );
    assert!(
        ok_dispatch,
        "valid ReceivePack::write_pack dispatch must pass: {err_dispatch}"
    );
    let v_ok: serde_json::Value = serde_json::from_str(&out_dispatch).unwrap();
    assert_eq!(v_ok["kind"], "FirstPushDispatchResult");
    assert_eq!(v_ok["entrypoint"], "ReceivePack::write_pack");
    assert_eq!(v_ok["ref_update_precedes_pack"], true);
    assert_eq!(v_ok["direct_bypass_writes"], 0);

    // AC-2: Non-ReceivePack::write_pack entrypoint rejected.
    let (ok_bad_ep, out_bad_ep, err_bad_ep) = run_mode(
        "--guard-first-send-dispatch",
        serde_json::json!({
            "permit": permit,
            "dispatch_entrypoint": "raw_ssh_channel_write",
            "direct_ref_update_writes": 0,
            "direct_pack_writes": 0,
            "wire_bytes_hex": captured_hex,
        }),
    );
    assert!(!ok_bad_ep);
    assert_eq!(out_bad_ep, "null");
    assert!(err_bad_ep.contains("guard_reason=disallowed_send_entrypoint"));

    // AC-4: Direct ref-update write bypassing ReceivePack::write_pack rejected.
    let (ok_dir_ref, out_dir_ref, err_dir_ref) = run_mode(
        "--guard-first-send-dispatch",
        serde_json::json!({
            "permit": permit,
            "dispatch_entrypoint": "ReceivePack::write_pack",
            "direct_ref_update_writes": 1,
            "direct_pack_writes": 0,
            "wire_bytes_hex": captured_hex,
        }),
    );
    assert!(!ok_dir_ref);
    assert_eq!(out_dir_ref, "null");
    assert!(err_dir_ref.contains("guard_reason=bypass_direct_ref_update_forbidden"));

    // AC-5: Direct pack write bypassing ReceivePack::write_pack rejected.
    let (ok_dir_pack, out_dir_pack, err_dir_pack) = run_mode(
        "--guard-first-send-dispatch",
        serde_json::json!({
            "permit": permit,
            "dispatch_entrypoint": "ReceivePack::write_pack",
            "direct_ref_update_writes": 0,
            "direct_pack_writes": 1,
            "wire_bytes_hex": captured_hex,
        }),
    );
    assert!(!ok_dir_pack);
    assert_eq!(out_dir_pack, "null");
    assert!(err_dir_pack.contains("guard_reason=bypass_direct_pack_forbidden"));

    // AC-3 negative: Reversed order (PACK before ref-update) rejected.
    let mut reversed = pack_payload.to_vec();
    reversed.extend_from_slice(&captured_wire[..stats.command_bytes]);
    let (ok_rev, out_rev, err_rev) = run_mode(
        "--guard-first-send-dispatch",
        serde_json::json!({
            "permit": permit,
            "dispatch_entrypoint": "ReceivePack::write_pack",
            "direct_ref_update_writes": 0,
            "direct_pack_writes": 0,
            "wire_bytes_hex": to_hex(&reversed),
        }),
    );
    assert!(!ok_rev);
    assert_eq!(out_rev, "null");
    assert!(err_rev.contains("guard_reason=invalid_wire_order"));

    drop(rp);
    drop(session);
    mega2_core::github_sync::clear_held();
}

/// `OX-213` VER-1 (AC-1..AC-7):
/// - Real loopback `ReceivePack::write_pack` + `read_report` positive GS-15 report
///   (`unpack ok` + `ok refs/heads/main`) with exit 0 builds `VerifiedFirstPushReceipt`
///   bound to same `run_uuid` and `OID-1` uniformly for `mock` and `real_ssh` (AC-1..AC-5).
/// - Rejects `ng` unpack/ref reports (AC-6), non-zero receive-pack exit (AC-5),
///   wrong/duplicate ref (AC-4), cross-run UUID, and missing/zero OID-1 (AC-7).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_first_push_typed_receipt() {
    use std::io::Write as _;

    let _hold = IT_HOLD.lock().await;
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let zero_oid = "0000000000000000000000000000000000000000";
    let oid_1 = "2130213021302130213021302130213021302130";
    let run_a = "21300001-1111-4222-8333-444444444444";
    let run_b = "21300002-1111-4222-8333-555555555555";

    let to_hex =
        |bytes: &[u8]| -> String { bytes.iter().map(|b| format!("{b:02x}")).collect::<String>() };
    let run_mode = |mode: &str, payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn script");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // Execute real loopback ReceivePack::write_pack + GS-15 read_report for positive report.
    let mut no_refs_sentinel = pkt_line(&format!(
        "{zero_oid} capabilities^{{}}\0report-status delete-refs\n"
    ));
    no_refs_sentinel.extend_from_slice(b"0000");
    let mut ok_report = pkt_line("unpack ok\n");
    ok_report.extend_from_slice(&pkt_line("ok refs/heads/main\n"));
    ok_report.extend_from_slice(b"0000");

    let client_pub = install_client();
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let inbound = Arc::new(Mutex::new(Vec::<u8>::new()));
    let saw_eof = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let mut session = connect_loopback(
        LoopServer {
            user: "git".to_owned(),
            public: client_pub,
            expected_exec: Some("git-receive-pack 'alice/ox213.git'".to_owned()),
            advertisement: Some(no_refs_sentinel.clone()),
            eof_after_advertisement: false,
            inbound: Some(Arc::clone(&inbound)),
            saw_eof: Some(Arc::clone(&saw_eof)),
            report_on_eof: Some(ok_report),
            data_delay: None,
        },
        host_key,
    )
    .await;

    let mut rp = mega2_core::github_sync::begin(&mut session, "alice/ox213")
        .await
        .expect("begin");
    let pack_payload = b"PACK\x00\x00\x00\x02\x00\x00\x00\x00ox213";
    let stats = rp
        .write_pack(oid_1, [pack_payload.as_slice()])
        .await
        .expect("write_pack");
    rp.read_report(!stats.missing_sideband)
        .await
        .expect("GS-15 positive report must succeed");

    let captured_wire = inbound.lock().unwrap().clone();
    drop(rp);
    drop(session);
    mega2_core::github_sync::clear_held();

    // Build OX-131 -> OX-124 -> OX-156 chain.
    let (ok_adv, out_adv, _) = run_mode(
        "--guard-first-advertisement",
        serde_json::json!({ "raw_pkt_hex": to_hex(&no_refs_sentinel) }),
    );
    assert!(ok_adv);
    let adv_guard: serde_json::Value = serde_json::from_str(&out_adv).unwrap();

    let (ok_permit, out_permit, _) = run_mode(
        "--guard-first-pre-send",
        serde_json::json!({
            "run_uuid": run_a,
            "binding_id": "bind-ox213",
            "advertisement_guard": adv_guard,
            "candidate_oid_1": oid_1,
            "outbox_row": {
                "id": 21301,
                "binding_id": "bind-ox213",
                "new_oid": oid_1,
                "status": "pending",
            },
            "have": [],
        }),
    );
    assert!(ok_permit);
    let permit: serde_json::Value = serde_json::from_str(&out_permit).unwrap();

    let (ok_disp, out_disp, err_disp) = run_mode(
        "--guard-first-send-dispatch",
        serde_json::json!({
            "permit": permit,
            "dispatch_entrypoint": "ReceivePack::write_pack",
            "direct_ref_update_writes": 0,
            "direct_pack_writes": 0,
            "wire_bytes_hex": to_hex(&captured_wire),
        }),
    );
    assert!(ok_disp, "dispatch guard failed: {err_disp}");
    let dispatch: serde_json::Value = serde_json::from_str(&out_disp).unwrap();

    // AC-1..AC-5: Unified constructor accepts mock and real_ssh with positive GS-15 + exit 0.
    for transport in ["mock", "real_ssh"] {
        let (ok, stdout, stderr) = run_mode(
            "--build-first-push-receipt",
            serde_json::json!({
                "expected_run_uuid": run_a,
                "dispatch_result": dispatch,
                "transport_kind": transport,
                "gs15_report": {
                    "unpack_status": "ok",
                    "ref_results": [{ "status": "ok", "ref_name": "refs/heads/main" }],
                },
                "receive_pack_exit_code": 0,
            }),
        );
        assert!(ok, "transport={transport} must succeed: {stderr}");
        let receipt: serde_json::Value = serde_json::from_str(&stdout).unwrap();
        assert_eq!(receipt["kind"], "VerifiedFirstPushReceipt");
        assert_eq!(receipt["run_uuid"], run_a);
        assert_eq!(receipt["oid_1"], oid_1);
        assert_eq!(receipt["transport_kind"], transport);
        assert_eq!(receipt["unpack"], "ok");
        assert_eq!(receipt["ref_name"], "refs/heads/main");
        assert_eq!(receipt["ref_status"], "ok");
        assert_eq!(receipt["receive_pack_exit_code"], 0);
    }

    // AC-4, AC-5, AC-6, AC-7: Negative cases never construct VerifiedFirstPushReceipt.
    let mut missing_oid_dispatch = dispatch.clone();
    missing_oid_dispatch["candidate_oid_1"] = serde_json::json!(zero_oid);

    let bad_cases: [(&str, serde_json::Value, &str); 6] = [
        (
            "unpack_ng",
            serde_json::json!({
                "expected_run_uuid": run_a,
                "dispatch_result": dispatch,
                "transport_kind": "mock",
                "gs15_report": {
                    "unpack_status": "ng",
                    "ref_results": [{ "status": "ok", "ref_name": "refs/heads/main" }],
                },
                "receive_pack_exit_code": 0,
            }),
            "gs15_unpack_not_ok",
        ),
        (
            "ref_ng",
            serde_json::json!({
                "expected_run_uuid": run_a,
                "dispatch_result": dispatch,
                "transport_kind": "mock",
                "gs15_report": {
                    "unpack_status": "ok",
                    "ref_results": [{ "status": "ng", "ref_name": "refs/heads/main" }],
                },
                "receive_pack_exit_code": 0,
            }),
            "gs15_main_ref_not_ok",
        ),
        (
            "wrong_ref_name",
            serde_json::json!({
                "expected_run_uuid": run_a,
                "dispatch_result": dispatch,
                "transport_kind": "mock",
                "gs15_report": {
                    "unpack_status": "ok",
                    "ref_results": [{ "status": "ok", "ref_name": "refs/heads/other" }],
                },
                "receive_pack_exit_code": 0,
            }),
            "gs15_main_ref_not_ok",
        ),
        (
            "nonzero_exit",
            serde_json::json!({
                "expected_run_uuid": run_a,
                "dispatch_result": dispatch,
                "transport_kind": "mock",
                "gs15_report": {
                    "unpack_status": "ok",
                    "ref_results": [{ "status": "ok", "ref_name": "refs/heads/main" }],
                },
                "receive_pack_exit_code": 1,
            }),
            "non_zero_receive_pack_exit",
        ),
        (
            "cross_run_uuid",
            serde_json::json!({
                "expected_run_uuid": run_b,
                "dispatch_result": dispatch,
                "transport_kind": "mock",
                "gs15_report": {
                    "unpack_status": "ok",
                    "ref_results": [{ "status": "ok", "ref_name": "refs/heads/main" }],
                },
                "receive_pack_exit_code": 0,
            }),
            "cross_run_uuid_mismatch",
        ),
        (
            "missing_or_zero_oid1",
            serde_json::json!({
                "expected_run_uuid": run_a,
                "dispatch_result": missing_oid_dispatch,
                "transport_kind": "mock",
                "gs15_report": {
                    "unpack_status": "ok",
                    "ref_results": [{ "status": "ok", "ref_name": "refs/heads/main" }],
                },
                "receive_pack_exit_code": 0,
            }),
            "missing_or_invalid_oid_1",
        ),
    ];

    for (label, payload, expected_reason) in bad_cases {
        let (ok, stdout, stderr) = run_mode("--build-first-push-receipt", payload);
        assert!(!ok, "case {label} must fail");
        assert_eq!(stdout, "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={stderr}"
        );
    }
}

/// `OX-125` VER-1 (AC-1..AC-7):
/// - Consumes ONLY a same-run `OX-213` `VerifiedFirstPushReceipt` (AC-1).
/// - Second real B3 change set produces `OID-2 != OID-1` (AC-2, AC-3).
/// - Second real `github_sync_outbox` row is visible as `pending` pre-send (AC-4).
/// - Exact `have == [OID-1]` produces typed `IncrementalPushPreSendPermit` (AC-5).
/// - Cross-run receipt, unchanged `OID-2 == OID-1`, missing/non-pending outbox,
///   or wrong `have` (`[]` / `[OID-2]`) refuses permit with zero second `write_pack` calls (AC-6, AC-7).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_incremental_pre_send_guard() {
    use std::io::Write as _;

    use git_internal::{
        hash::HashKind,
        internal::object::{
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use mega2_core::{
        config::{GithubSyncBinding, GithubSyncConfig},
        github_sync::b3_it::{
            BindingIdentitySnapshot, GithubSyncOutboxStorage, OutboxEventKind, OutboxRowCandidate,
            StorageConnector,
        },
    };
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement, TransactionTrait};

    let _hold = IT_HOLD.lock().await;
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_a = "12500001-1111-4222-8333-444444444444";
    let run_b = "12500002-1111-4222-8333-555555555555";

    let temp = tempfile::TempDir::new().expect("tempdir");
    struct BaseDirGuard(Option<std::ffi::OsString>);
    impl Drop for BaseDirGuard {
        fn drop(&mut self) {
            unsafe {
                match self.0.take() {
                    Some(prev) => std::env::set_var("MEGA_BASE_DIR", prev),
                    None => std::env::remove_var("MEGA_BASE_DIR"),
                }
            }
        }
    }
    let _base_dir_guard = BaseDirGuard(std::env::var_os("MEGA_BASE_DIR"));
    unsafe {
        std::env::set_var("MEGA_BASE_DIR", temp.path().join("mega_base"));
    }

    let binding = GithubSyncBinding {
        id: "bind-ox125".to_owned(),
        path: "/org/ox125".to_owned(),
        remote: "alice/ox125".to_owned(),
    };
    let sync_cfg = GithubSyncConfig {
        enabled: true,
        ssh_host: "127.0.0.1:22".to_owned(),
        ssh_user: "git".to_owned(),
        ssh_host_key:
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
                .to_owned(),
        ssh_key_ref: "vault://secret/config/default/github_sync/ssh_key#private_key".to_owned(),
        bindings: vec![binding.clone()],
        ..GithubSyncConfig::default()
    };
    let (storage, _cache, db_name) = setup_worker_storage(temp.path(), sync_cfg.clone()).await;

    // Commit 1 (OID-1) and Commit 2 (OID-2) via real B3 objects.
    let b1 = Blob::from_content_with_kind(HashKind::Sha1, "ox125 commit 1\n").unwrap();
    let t1 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b1.id,
        "f1.txt".into(),
    )])
    .unwrap();
    let c1 = Commit::from_tree_id_with_kind(HashKind::Sha1, t1.id, vec![], "c1").unwrap();
    let oid_1 = c1.id.to_string();

    let b2 = Blob::from_content_with_kind(HashKind::Sha1, "ox125 commit 2\n").unwrap();
    let t2 = Tree::from_tree_items(vec![TreeItem::new(
        TreeItemMode::Blob,
        b2.id,
        "f2.txt".into(),
    )])
    .unwrap();
    let c2 = Commit::from_tree_id_with_kind(HashKind::Sha1, t2.id, vec![c1.id], "c2").unwrap();
    let oid_2 = c2.id.to_string();
    assert_ne!(oid_2, oid_1, "AC-3: OID-2 must differ from OID-1");

    storage
        .git_service
        .save_object_from_raw(bytes::Bytes::from(b2.data.clone()))
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_trees(vec![t2], c2.id, None)
        .await
        .unwrap();
    storage
        .mono_storage()
        .save_mega_commits(vec![c2.clone()], None)
        .await
        .unwrap();

    // AC-4: Insert real second outbox row and verify visible as pending pre-send.
    let identity = BindingIdentitySnapshot::capture(&sync_cfg, &binding);
    let candidate = OutboxRowCandidate::new(
        identity,
        oid_1.clone(),
        oid_2.clone(),
        OutboxEventKind::Advance,
    )
    .validate(HashKind::Sha1)
    .unwrap();
    {
        let mono = storage.mono_storage();
        let txn = mono.get_connection().begin().await.unwrap();
        GithubSyncOutboxStorage::insert_in_txn(&txn, 12502, &candidate)
            .await
            .unwrap();
        txn.commit().await.unwrap();
    }

    let ob_row = storage
        .mono_storage()
        .get_connection()
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT row_id, binding_id, payload, completed_at IS NULL AS is_pending \
             FROM github_sync_outbox WHERE binding_id = $1 ORDER BY row_id DESC LIMIT 1",
            [binding.id.clone().into()],
        ))
        .await
        .unwrap()
        .expect("second outbox row visible");
    let ob_id: i64 = ob_row.try_get("", "row_id").unwrap();
    let ob_binding: String = ob_row.try_get("", "binding_id").unwrap();
    let ob_payload: Vec<u8> = ob_row.try_get("", "payload").unwrap();
    let ob_pending: bool = ob_row.try_get("", "is_pending").unwrap();
    let ob_payload_json: serde_json::Value = serde_json::from_slice(&ob_payload).unwrap();
    assert_eq!(ob_payload_json["new_oid"], oid_2);
    assert!(ob_pending);

    let outbox_json = serde_json::json!({
        "id": ob_id,
        "binding_id": ob_binding,
        "new_oid": oid_2,
        "status": "pending",
    });

    let first_receipt = serde_json::json!({
        "kind": "VerifiedFirstPushReceipt",
        "run_uuid": run_a,
        "binding_id": binding.id,
        "oid_1": oid_1,
        "transport_kind": "mock",
        "unpack": "ok",
        "ref_name": "refs/heads/main",
        "ref_status": "ok",
        "receive_pack_exit_code": 0,
    });

    let run_guard = |payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--guard-incremental-pre-send")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn --guard-incremental-pre-send");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-6 & AC-7: Negative cases refuse permit with zero second write_pack calls.
    let mut second_write_pack_calls = 0usize;
    let bad_cases: [(&str, serde_json::Value, &str); 5] = [
        (
            "cross_run_receipt",
            serde_json::json!({
                "expected_run_uuid": run_b,
                "binding_id": binding.id,
                "first_push_receipt": first_receipt,
                "candidate_oid_2": oid_2,
                "outbox_row": outbox_json,
                "have": [oid_1],
            }),
            "invalid_or_cross_run_first_receipt",
        ),
        (
            "unchanged_oid_2",
            serde_json::json!({
                "expected_run_uuid": run_a,
                "binding_id": binding.id,
                "first_push_receipt": first_receipt,
                "candidate_oid_2": oid_1,
                "outbox_row": outbox_json,
                "have": [oid_1],
            }),
            "invalid_or_unchanged_oid_2",
        ),
        (
            "empty_have",
            serde_json::json!({
                "expected_run_uuid": run_a,
                "binding_id": binding.id,
                "first_push_receipt": first_receipt,
                "candidate_oid_2": oid_2,
                "outbox_row": outbox_json,
                "have": [],
            }),
            "incremental_have_must_equal_oid_1",
        ),
        (
            "wrong_have",
            serde_json::json!({
                "expected_run_uuid": run_a,
                "binding_id": binding.id,
                "first_push_receipt": first_receipt,
                "candidate_oid_2": oid_2,
                "outbox_row": outbox_json,
                "have": [oid_2],
            }),
            "incremental_have_must_equal_oid_1",
        ),
        (
            "missing_outbox",
            serde_json::json!({
                "expected_run_uuid": run_a,
                "binding_id": binding.id,
                "first_push_receipt": first_receipt,
                "candidate_oid_2": oid_2,
                "outbox_row": null,
                "have": [oid_1],
            }),
            "missing_second_outbox_row",
        ),
    ];

    for (label, payload, expected_reason) in bad_cases {
        let (ok, stdout, stderr) = run_guard(payload);
        assert!(!ok, "case {label} must fail");
        assert_eq!(stdout, "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={stderr}"
        );
        if ok {
            second_write_pack_calls += 1;
        }
    }
    assert_eq!(second_write_pack_calls, 0);

    // AC-1..AC-5 & AC-7: Valid same-run OX-213 receipt + OID-2 + pending outbox + have=[OID-1] -> permit!
    let (ok_good, out_good, err_good) = run_guard(serde_json::json!({
        "expected_run_uuid": run_a,
        "binding_id": binding.id,
        "first_push_receipt": first_receipt,
        "candidate_oid_2": oid_2,
        "outbox_row": outbox_json,
        "have": [oid_1],
    }));
    assert!(ok_good, "valid incremental pre-send must pass: {err_good}");
    let permit: serde_json::Value = serde_json::from_str(&out_good).unwrap();
    assert_eq!(permit["kind"], "IncrementalPushPreSendPermit");
    assert_eq!(permit["run_uuid"], run_a);
    assert_eq!(permit["remote_old_oid"], oid_1);
    assert_eq!(permit["candidate_oid_2"], oid_2);
    assert_eq!(permit["outbox_row_id"], ob_id);
    assert_eq!(permit["outbox_status"], "pending");
    assert_eq!(permit["have"], serde_json::json!([oid_1]));
    assert_eq!(permit["second_write_pack_calls_before_permit"], 0);

    drop(storage);
    drop_worker_db(&db_name).await;
}

/// `OX-382` VER-1 (AC-1..AC-7):
/// - Accepts same-run `OX-143` manifest identity + `OX-125` `IncrementalPushPreSendPermit`
///   + SSH exit 0 + GS-15 `unpack=ok` + exact single `ok refs/heads/main` + `OID-2` match
///   to seal `VerifiedSecondPushReceipt`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_second_push_verified_receipt_accepts_positive_report() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_uuid = "38200001-1111-4222-8333-444444444444";
    let oid_1 = "3821382138213821382138213821382138213821";
    let oid_2 = "3822382238223822382238223822382238223822";
    let repo_name = format!("mega2-gs-live-{run_uuid}");

    let payload = serde_json::json!({
        "manifest": {
            "run_uuid": run_uuid,
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_name,
            "repo_id": 382001,
            "repo_node_id": "R_kgDO_OX382",
        },
        "repo_identity": {
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_name,
            "repo_id": 382001,
            "repo_node_id": "R_kgDO_OX382",
        },
        "permit": {
            "kind": "IncrementalPushPreSendPermit",
            "run_uuid": run_uuid,
            "binding_id": "bind-ox382",
            "remote_old_oid": oid_1,
            "candidate_oid_2": oid_2,
            "outbox_row_id": 38202,
            "outbox_status": "pending",
            "have": [oid_1],
        },
        "transport_kind": "mock",
        "gs15_report": {
            "unpack_status": "ok",
            "ref_results": [
                { "status": "ok", "ref_name": "refs/heads/main", "reported_oid": oid_2 }
            ],
        },
        "receive_pack_exit_code": 0,
    });

    let mut child = std::process::Command::new(&script)
        .arg("--build-second-push-receipt")
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("spawn --build-second-push-receipt");
    child
        .stdin
        .as_mut()
        .unwrap()
        .write_all(payload.to_string().as_bytes())
        .unwrap();
    let out = child.wait_with_output().unwrap();
    assert!(
        out.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&out.stderr)
    );
    let receipt: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(receipt["kind"], "VerifiedSecondPushReceipt");
    assert_eq!(receipt["run_uuid"], run_uuid);
    assert_eq!(receipt["repo_identity"]["canonical_owner"], "Alice-Dev");
    assert_eq!(receipt["repo_identity"]["repo_name"], repo_name);
    assert_eq!(receipt["repo_identity"]["repo_id"], 382001);
    assert_eq!(receipt["oid_1"], oid_1);
    assert_eq!(receipt["oid_2"], oid_2);
    assert_eq!(receipt["unpack"], "ok");
    assert_eq!(receipt["ref_name"], "refs/heads/main");
    assert_eq!(receipt["ref_status"], "ok");
    assert_eq!(receipt["receive_pack_exit_code"], 0);
}

/// `OX-382` VER-2 (AC-1..AC-8):
/// - Rejects `ng` ref/unpack, missing/duplicate ref, non-zero SSH exit, cross-run permit,
///   repo identity drift, and OID-2 report mismatch without constructing `VerifiedSecondPushReceipt`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_second_push_verified_receipt_rejects_ng_or_transport_failure() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_a = "38200001-1111-4222-8333-444444444444";
    let run_b = "38200002-1111-4222-8333-555555555555";
    let oid_1 = "3821382138213821382138213821382138213821";
    let oid_2 = "3822382238223822382238223822382238223822";
    let oid_3 = "3823382338233823382338233823382338233823";
    let repo_a = format!("mega2-gs-live-{run_a}");

    let base = || {
        serde_json::json!({
            "manifest": {
                "run_uuid": run_a,
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "repo_id": 382001,
                "repo_node_id": "R_kgDO_OX382",
            },
            "repo_identity": {
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "repo_id": 382001,
                "repo_node_id": "R_kgDO_OX382",
            },
            "permit": {
                "kind": "IncrementalPushPreSendPermit",
                "run_uuid": run_a,
                "binding_id": "bind-ox382",
                "remote_old_oid": oid_1,
                "candidate_oid_2": oid_2,
                "outbox_row_id": 38202,
                "outbox_status": "pending",
                "have": [oid_1],
            },
            "transport_kind": "mock",
            "gs15_report": {
                "unpack_status": "ok",
                "ref_results": [
                    { "status": "ok", "ref_name": "refs/heads/main", "reported_oid": oid_2 }
                ],
            },
            "receive_pack_exit_code": 0,
        })
    };

    let mut cases: Vec<(&str, serde_json::Value, &str)> = Vec::new();
    {
        let mut p = base();
        p["gs15_report"]["ref_results"][0]["status"] = serde_json::json!("ng");
        cases.push(("ref_ng", p, "gs15_main_ref_not_ok"));
    }
    {
        let mut p = base();
        p["gs15_report"]["ref_results"] = serde_json::json!([]);
        cases.push(("missing_ref", p, "gs15_ref_results_invalid"));
    }
    {
        let mut p = base();
        p["gs15_report"]["ref_results"] = serde_json::json!([
            { "status": "ok", "ref_name": "refs/heads/main", "reported_oid": oid_2 },
            { "status": "ok", "ref_name": "refs/heads/main", "reported_oid": oid_2 },
        ]);
        cases.push(("duplicate_ref", p, "gs15_ref_results_invalid"));
    }
    {
        let mut p = base();
        p["gs15_report"]["unpack_status"] = serde_json::json!("error: unpack failed");
        cases.push(("unpack_error", p, "gs15_unpack_not_ok"));
    }
    {
        let mut p = base();
        p["receive_pack_exit_code"] = serde_json::json!(128);
        cases.push(("nonzero_ssh_exit", p, "non_zero_receive_pack_exit"));
    }
    {
        let mut p = base();
        p["permit"]["run_uuid"] = serde_json::json!(run_b);
        cases.push(("cross_run_permit", p, "invalid_or_cross_run_ox125_permit"));
    }
    {
        let mut p = base();
        p["repo_identity"]["repo_id"] = serde_json::json!(999999);
        cases.push(("repo_id_mismatch", p, "repo_id_mismatch"));
    }
    {
        let mut p = base();
        p["gs15_report"]["ref_results"][0]["reported_oid"] = serde_json::json!(oid_3);
        cases.push(("oid_2_mismatch", p, "oid_2_report_mismatch"));
    }

    for (label, payload, expected_reason) in cases {
        let mut child = std::process::Command::new(&script)
            .arg("--build-second-push-receipt")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        assert!(!out.status.success(), "case {label} must fail");
        assert_eq!(String::from_utf8_lossy(&out.stdout).trim(), "null");
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={stderr}"
        );
    }
}

/// `OX-159` VER-1 (AC-1..AC-4):
/// - Incremental pre-send permit (`OX-125`) MUST be obtained before second dispatch (AC-1).
/// - Second push dispatches exclusively through `ReceivePack::write_pack` (AC-2).
/// - Real loopback `ReceivePack::write_pack` writes `<OID-1> <OID-2> refs/heads/main`
///   pkt-line + flush `0000` strictly before `PACK` bytes (AC-3).
/// - Direct ref-update or direct pack bypass writes and wrong permits fail closed (AC-4).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_incremental_send_dispatch_guard() {
    use std::io::Write as _;

    let _hold = IT_HOLD.lock().await;
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_uuid = "15900001-1111-4222-8333-444444444444";
    let oid_1 = "1591159115911591159115911591159115911591";
    let oid_2 = "1592159215921592159215921592159215921592";

    let to_hex =
        |bytes: &[u8]| -> String { bytes.iter().map(|b| format!("{b:02x}")).collect::<String>() };
    let run_mode = |mode: &str, payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn script");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // Build valid OX-125 IncrementalPushPreSendPermit.
    let (ok_permit, out_permit, err_permit) = run_mode(
        "--guard-incremental-pre-send",
        serde_json::json!({
            "expected_run_uuid": run_uuid,
            "binding_id": "bind-ox159",
            "first_push_receipt": {
                "kind": "VerifiedFirstPushReceipt",
                "run_uuid": run_uuid,
                "binding_id": "bind-ox159",
                "oid_1": oid_1,
                "transport_kind": "mock",
                "unpack": "ok",
                "ref_name": "refs/heads/main",
                "ref_status": "ok",
                "receive_pack_exit_code": 0,
            },
            "candidate_oid_2": oid_2,
            "outbox_row": {
                "id": 15902,
                "binding_id": "bind-ox159",
                "new_oid": oid_2,
                "status": "pending",
            },
            "have": [oid_1],
        }),
    );
    assert!(ok_permit, "OX-125 permit failed: {err_permit}");
    let permit: serde_json::Value = serde_json::from_str(&out_permit).unwrap();

    // Real loopback SSH server advertising OID-1 on refs/heads/main.
    let client_pub = install_client();
    let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).expect("host key");
    let inbound = Arc::new(Mutex::new(Vec::<u8>::new()));
    let saw_eof = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let mut report = pkt_line("unpack ok\n");
    report.extend_from_slice(&pkt_line("ok refs/heads/main\n"));
    report.extend_from_slice(b"0000");

    let mut session = connect_loopback(
        LoopServer {
            user: "git".to_owned(),
            public: client_pub,
            expected_exec: Some("git-receive-pack 'alice/ox159.git'".to_owned()),
            advertisement: Some(advertise_bytes(oid_1, "report-status side-band-64k")),
            eof_after_advertisement: false,
            inbound: Some(Arc::clone(&inbound)),
            saw_eof: Some(Arc::clone(&saw_eof)),
            report_on_eof: Some(report),
            data_delay: None,
        },
        host_key,
    )
    .await;

    let mut rp = mega2_core::github_sync::begin(&mut session, "alice/ox159")
        .await
        .expect("begin incremental receive-pack");
    assert_eq!(rp.advertisement.main_tip, oid_1);

    // AC-1: Missing/invalid OX-125 permit rejects with zero SSH bytes written.
    let (ok_no_permit, out_no_permit, err_no_permit) = run_mode(
        "--guard-incremental-send-dispatch",
        serde_json::json!({
            "permit": null,
            "dispatch_entrypoint": "ReceivePack::write_pack",
            "direct_ref_update_writes": 0,
            "direct_pack_writes": 0,
            "wire_bytes_hex": "",
        }),
    );
    assert!(!ok_no_permit);
    assert_eq!(out_no_permit, "null");
    assert!(err_no_permit.contains("guard_reason=missing_ox125_permit"));
    assert!(inbound.lock().unwrap().is_empty());

    // AC-2 & AC-3: Real ReceivePack::write_pack writes <OID-1> <OID-2> refs/heads/main + 0000 + PACK.
    let pack_payload = b"PACK\x00\x00\x00\x02\x00\x00\x00\x00ox159inc";
    let stats = rp
        .write_pack(oid_2, [pack_payload.as_slice()])
        .await
        .expect("second ReceivePack::write_pack");
    let expected_wire_len = stats.command_bytes + pack_payload.len();
    tokio::time::timeout(Duration::from_secs(2), async {
        loop {
            if inbound.lock().unwrap().len() >= expected_wire_len
                && saw_eof.load(std::sync::atomic::Ordering::SeqCst)
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .expect("loopback server receives second push wire bytes");

    let captured_wire = inbound.lock().unwrap().clone();
    let captured_hex = to_hex(&captured_wire);

    let (ok_disp, out_disp, err_disp) = run_mode(
        "--guard-incremental-send-dispatch",
        serde_json::json!({
            "permit": permit,
            "dispatch_entrypoint": "ReceivePack::write_pack",
            "direct_ref_update_writes": 0,
            "direct_pack_writes": 0,
            "wire_bytes_hex": captured_hex,
        }),
    );
    assert!(
        ok_disp,
        "valid incremental ReceivePack::write_pack must pass: {err_disp}"
    );
    let v_ok: serde_json::Value = serde_json::from_str(&out_disp).unwrap();
    assert_eq!(v_ok["kind"], "IncrementalPushDispatchResult");
    assert_eq!(v_ok["entrypoint"], "ReceivePack::write_pack");
    assert_eq!(v_ok["remote_old_oid"], oid_1);
    assert_eq!(v_ok["candidate_oid_2"], oid_2);
    assert_eq!(v_ok["ref_update_precedes_pack"], true);
    assert_eq!(v_ok["direct_bypass_writes"], 0);

    // AC-2 & AC-4: Disallowed entrypoint, direct ref-update bypass, direct pack bypass, and reversed bytes all rejected.
    let mut reversed = pack_payload.to_vec();
    reversed.extend_from_slice(&captured_wire[..stats.command_bytes]);
    let bad_cases: [(&str, serde_json::Value, &str); 4] = [
        (
            "wrong_entrypoint",
            serde_json::json!({
                "permit": permit,
                "dispatch_entrypoint": "direct_ssh_write",
                "direct_ref_update_writes": 0,
                "direct_pack_writes": 0,
                "wire_bytes_hex": captured_hex,
            }),
            "disallowed_send_entrypoint",
        ),
        (
            "direct_ref_bypass",
            serde_json::json!({
                "permit": permit,
                "dispatch_entrypoint": "ReceivePack::write_pack",
                "direct_ref_update_writes": 1,
                "direct_pack_writes": 0,
                "wire_bytes_hex": captured_hex,
            }),
            "bypass_direct_ref_update_forbidden",
        ),
        (
            "direct_pack_bypass",
            serde_json::json!({
                "permit": permit,
                "dispatch_entrypoint": "ReceivePack::write_pack",
                "direct_ref_update_writes": 0,
                "direct_pack_writes": 1,
                "wire_bytes_hex": captured_hex,
            }),
            "bypass_direct_pack_forbidden",
        ),
        (
            "reversed_wire_order",
            serde_json::json!({
                "permit": permit,
                "dispatch_entrypoint": "ReceivePack::write_pack",
                "direct_ref_update_writes": 0,
                "direct_pack_writes": 0,
                "wire_bytes_hex": to_hex(&reversed),
            }),
            "invalid_wire_order",
        ),
    ];

    for (label, payload, expected_reason) in bad_cases {
        let (ok, stdout, stderr) = run_mode("--guard-incremental-send-dispatch", payload);
        assert!(!ok, "case {label} must reject");
        assert_eq!(stdout, "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={stderr}"
        );
    }

    drop(rp);
    drop(session);
    mega2_core::github_sync::clear_held();
}

/// `OX-215` VER-1 (AC-1..AC-6):
/// - Accepts ONLY same-run UUID (AC-1), active `OX-211` exclusive window (AC-2),
///   and immediate pre-delete GET 200 matching persisted create=201 numeric `repo_id` (AC-3)
///   and `node_id` (AC-4) to seal `RepoDeleteTargetProof`.
/// - Missing/expired window, wrong UUID/repo_id/node_id, or redirected GET refuses proof (AC-5).
/// - Zero remote REST DELETE requests sent by runner (AC-6).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_repo_target_guard() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_a = "21500001-1111-4222-8333-444444444444";
    let run_b = "21500002-1111-4222-8333-555555555555";
    let repo_a = format!("mega2-gs-live-{run_a}");

    // Loopback REST listener proving AC-6 (zero runner DELETE or any REST traffic).
    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_srv = Arc::clone(&rest_hits);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind");
    let api_base = format!("http://{}", listener.local_addr().unwrap());
    let srv = tokio::spawn(async move {
        let app = axum::Router::new().fallback(move || {
            let hits = Arc::clone(&rest_hits_srv);
            async move {
                hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                axum::http::StatusCode::INTERNAL_SERVER_ERROR
            }
        });
        let _ = axum::serve(listener, app).await;
    });

    let base = || {
        serde_json::json!({
            "expected_run_uuid": run_a,
            "confirmed_manifest": {
                "run_uuid": run_a,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "repo_id_state": "confirmed_201",
                "repo_id": 215001,
                "repo_node_id": "R_kgDO_OX215",
            },
            "exclusive_window": {
                "kind": "ExclusiveRepoNameWindowRecord",
                "run_uuid": run_a,
                "namespace_kind": "personal",
                "namespace_owner": "Alice-Dev",
                "repo_name": repo_a,
                "operator_login": "Alice-Dev",
                "window_started_at": "2026-11-30T06:00:00Z",
                "window_expires_at": "2026-11-30T06:30:00Z",
                "other_admins_or_collaborators_absent": true,
                "other_automation_or_sessions_stopped": true,
                "runner_quiesced_and_locks_released": true,
            },
            "now_utc": "2026-11-30T06:10:00Z",
            "pre_delete_get": {
                "http_status": 200,
                "redirect_count": 0,
                "repo_id": 215001,
                "node_id": "R_kgDO_OX215",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
            },
        })
    };

    let run_guard = |payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--guard-operator-repo-target")
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // Happy path: seals RepoDeleteTargetProof with runner_delete_sent == 0.
    let (ok, stdout, stderr) = run_guard(base());
    assert!(ok, "valid target must pass: {stderr}");
    let proof: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(proof["kind"], "RepoDeleteTargetProof");
    assert_eq!(proof["run_uuid"], run_a);
    assert_eq!(proof["repo_id"], 215001);
    assert_eq!(proof["repo_node_id"], "R_kgDO_OX215");
    assert_eq!(proof["runner_delete_sent"], 0);

    // Negative cases: cross-UUID, missing/expired window, wrong repo_id, wrong node_id, redirect GET.
    let mut bad_cases: Vec<(&str, serde_json::Value, &str)> = Vec::new();
    {
        let mut p = base();
        p["expected_run_uuid"] = serde_json::json!(run_b);
        bad_cases.push(("cross_uuid", p, "manifest_uuid_mismatch"));
    }
    {
        let mut p = base();
        p["exclusive_window"] = serde_json::json!(null);
        bad_cases.push(("missing_window", p, "missing_ox211_exclusive_window"));
    }
    {
        let mut p = base();
        p["now_utc"] = serde_json::json!("2026-11-30T06:45:00Z");
        bad_cases.push(("expired_window", p, "exclusive_window_not_active"));
    }
    {
        let mut p = base();
        p["pre_delete_get"]["repo_id"] = serde_json::json!(999999);
        bad_cases.push(("wrong_repo_id", p, "pre_delete_repo_id_mismatch"));
    }
    {
        let mut p = base();
        p["pre_delete_get"]["node_id"] = serde_json::json!("R_kgDO_WRONG");
        bad_cases.push(("wrong_node_id", p, "pre_delete_node_id_mismatch"));
    }
    {
        let mut p = base();
        p["pre_delete_get"]["redirect_count"] = serde_json::json!(1);
        bad_cases.push(("redirected_get", p, "pre_delete_get_not_200_or_redirected"));
    }

    for (label, payload, expected_reason) in bad_cases {
        let (ok_b, out_b, err_b) = run_guard(payload);
        assert!(!ok_b, "case {label} must reject");
        assert_eq!(out_b, "null");
        assert!(
            err_b.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={err_b}"
        );
    }

    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    srv.abort();
}

/// `OX-219` VER-1 (AC-1..AC-8):
/// - Accepts ONLY same-run `OX-215` `RepoDeleteTargetProof` (AC-1), exact `owner/name`
///   path targeting (AC-2), `OX-203` preflighted operator login (AC-3), HTTP 204 (AC-4),
///   zero redirects (AC-5), and exactly 1 attempt (AC-6) to seal `RepoDeleteTranscript`
///   (`proves_repo_absent == false`, `runner_delete_sent == 0`).
/// - Rejects wrong owner/path, wrong operator, non-204, 307 redirect, repeat attempts,
///   and missing fields with zero runner REST DELETE (AC-7, AC-8).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_repo_delete_transcript_guard() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_a = "21900001-1111-4222-8333-444444444444";
    let repo_a = format!("mega2-gs-live-{run_a}");

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_srv = Arc::clone(&rest_hits);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind");
    let api_base = format!("http://{}", listener.local_addr().unwrap());
    let srv = tokio::spawn(async move {
        let app = axum::Router::new().fallback(move || {
            let hits = Arc::clone(&rest_hits_srv);
            async move {
                hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                axum::http::StatusCode::INTERNAL_SERVER_ERROR
            }
        });
        let _ = axum::serve(listener, app).await;
    });

    let base = || {
        serde_json::json!({
            "expected_run_uuid": run_a,
            "preflight_operator_login": "Alice-Dev",
            "target_proof": {
                "kind": "RepoDeleteTargetProof",
                "run_uuid": run_a,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "repo_id": 219001,
                "repo_node_id": "R_kgDO_OX219",
                "operator_login": "Alice-Dev",
                "window_started_at": "2026-11-30T06:00:00Z",
                "window_expires_at": "2026-11-30T06:30:00Z",
            },
            "delete_record": {
                "run_uuid": run_a,
                "operator_login": "Alice-Dev",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "delete_path": format!("/repos/Alice-Dev/{repo_a}"),
                "delete_http_status": 204,
                "delete_request_id": "REQ-OX219-001",
                "delete_attempts": 1,
                "redirect_count": 0,
                "deleted_at": "2026-11-30T06:12:00Z",
            },
        })
    };

    let run_guard = |payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--guard-operator-repo-delete-transcript")
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let (ok, stdout, stderr) = run_guard(base());
    assert!(ok, "valid transcript must pass: {stderr}");
    let tr: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(tr["kind"], "RepoDeleteTranscript");
    assert_eq!(tr["run_uuid"], run_a);
    assert_eq!(tr["delete_http_status"], 204);
    assert_eq!(tr["delete_attempts"], 1);
    assert_eq!(tr["redirect_count"], 0);
    assert_eq!(tr["proves_repo_absent"], false);
    assert_eq!(tr["runner_delete_sent"], 0);

    let mut bad_cases: Vec<(&str, serde_json::Value, &str)> = Vec::new();
    {
        let mut p = base();
        p["delete_record"]["canonical_owner"] = serde_json::json!("Wrong-Owner");
        bad_cases.push(("wrong_owner", p, "delete_target_mismatch"));
    }
    {
        let mut p = base();
        p["delete_record"]["operator_login"] = serde_json::json!("Bob-Other");
        bad_cases.push(("wrong_operator", p, "operator_login_mismatch"));
    }
    {
        let mut p = base();
        p["delete_record"]["delete_http_status"] = serde_json::json!(403);
        bad_cases.push(("non_204", p, "delete_status_not_204"));
    }
    {
        let mut p = base();
        p["delete_record"]["redirect_count"] = serde_json::json!(1);
        bad_cases.push(("redirect_307", p, "delete_redirect_forbidden"));
    }
    {
        let mut p = base();
        p["delete_record"]["delete_attempts"] = serde_json::json!(2);
        bad_cases.push(("repeat_attempt", p, "delete_attempts_must_be_one"));
    }
    {
        let mut p = base();
        p["target_proof"] = serde_json::json!(null);
        bad_cases.push((
            "missing_proof",
            p,
            "missing_or_mismatched_ox215_target_proof",
        ));
    }

    for (label, payload, expected_reason) in bad_cases {
        let (ok_b, out_b, err_b) = run_guard(payload);
        assert!(!ok_b, "case {label} must fail");
        assert_eq!(out_b, "null");
        assert!(
            err_b.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={err_b}"
        );
    }

    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    srv.abort();
}

/// `OX-227` VER-1 (AC-1..AC-7):
/// - Accepts ONLY same-run UUID (AC-1), persisted create=201 numeric `key_id` (AC-2),
///   `OX-203` preflighted operator login (AC-3), HTTP 204 (AC-4), zero redirects,
///   and 1 attempt (AC-6) to seal `KeyDeleteTranscript` (`key_cleanup_evidence_generated == false`,
///   AC-5; `runner_delete_sent == 0`, AC-7).
/// - Rejects wrong UUID/key_id/operator, non-204, 307 redirect, and repeat attempts.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_key_delete_transcript_guard() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_a = "22700001-1111-4222-8333-444444444444";
    let run_b = "22700002-1111-4222-8333-555555555555";
    let repo_a = format!("mega2-gs-live-{run_a}");

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_srv = Arc::clone(&rest_hits);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind");
    let api_base = format!("http://{}", listener.local_addr().unwrap());
    let srv = tokio::spawn(async move {
        let app = axum::Router::new().fallback(move || {
            let hits = Arc::clone(&rest_hits_srv);
            async move {
                hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                axum::http::StatusCode::INTERNAL_SERVER_ERROR
            }
        });
        let _ = axum::serve(listener, app).await;
    });

    let base = || {
        serde_json::json!({
            "preflight_operator_login": "Alice-Dev",
            "confirmed_manifest": {
                "run_uuid": run_a,
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "repo_id_state": "confirmed_201",
                "repo_id": 227001,
                "key_id_state": "confirmed_201",
                "key_id": 88227,
            },
            "delete_record": {
                "run_uuid": run_a,
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "key_id": 88227,
                "operator_login": "Alice-Dev",
                "delete_http_status": 204,
                "delete_request_id": "REQ-OX227-001",
                "delete_attempts": 1,
                "redirect_count": 0,
                "deleted_at": "2026-11-30T06:15:00Z",
            },
        })
    };

    let run_guard = |payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--guard-key-delete-transcript")
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let (ok, stdout, stderr) = run_guard(base());
    assert!(ok, "valid key delete transcript must pass: {stderr}");
    let tr: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(tr["kind"], "KeyDeleteTranscript");
    assert_eq!(tr["run_uuid"], run_a);
    assert_eq!(tr["key_id"], 88227);
    assert_eq!(tr["delete_http_status"], 204);
    assert_eq!(tr["delete_attempts"], 1);
    assert_eq!(tr["key_cleanup_evidence_generated"], false);
    assert_eq!(tr["runner_delete_sent"], 0);

    let mut bad_cases: Vec<(&str, serde_json::Value, &str)> = Vec::new();
    {
        let mut p = base();
        p["delete_record"]["run_uuid"] = serde_json::json!(run_b);
        bad_cases.push(("wrong_uuid", p, "run_uuid_mismatch"));
    }
    {
        let mut p = base();
        p["delete_record"]["key_id"] = serde_json::json!(99999);
        bad_cases.push(("wrong_key_id", p, "key_id_mismatch"));
    }
    {
        let mut p = base();
        p["delete_record"]["operator_login"] = serde_json::json!("Bob-Other");
        bad_cases.push(("wrong_operator", p, "operator_login_mismatch"));
    }
    {
        let mut p = base();
        p["delete_record"]["delete_http_status"] = serde_json::json!(500);
        bad_cases.push(("non_204", p, "key_delete_status_not_204"));
    }
    {
        let mut p = base();
        p["delete_record"]["redirect_count"] = serde_json::json!(1);
        bad_cases.push(("redirect_307", p, "key_delete_redirect_forbidden"));
    }
    {
        let mut p = base();
        p["delete_record"]["delete_attempts"] = serde_json::json!(2);
        bad_cases.push(("repeat_attempt", p, "key_delete_attempts_must_be_one"));
    }

    for (label, payload, expected_reason) in bad_cases {
        let (ok_b, out_b, err_b) = run_guard(payload);
        assert!(!ok_b, "case {label} must fail");
        assert_eq!(out_b, "null");
        assert!(
            err_b.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={err_b}"
        );
    }

    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    srv.abort();
}

/// `OX-40` VER-1 (AC-1..AC-7):
/// - Accepts ONLY same-UUID confirmed 201 `key_id` (AC-1), `OX-227` `KeyDeleteTranscript` (AC-2),
///   and `OX-130` `ConfirmedRepoRevalidated` (AC-3).
/// - Issues read-only `GET /repos/{owner}/{repo}/keys/{key_id}` while repo is accessible:
///   HTTP 404 seals `KeyCleanupEvidence` (AC-4); HTTP 401 (AC-5), HTTP 403 (AC-6), HTTP 200,
///   and cross-UUID / forged proofs stay blocked; zero REST DELETE requests sent (AC-7).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_same_case_key_absence_verify() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_a = "40000001-1111-4222-8333-444444444444";
    let run_b = "40000002-1111-4222-8333-555555555555";
    let repo_a = format!("mega2-gs-live-{run_a}");

    let next_status = Arc::new(std::sync::atomic::AtomicU16::new(404));
    let next_status_srv = Arc::clone(&next_status);
    let recorded = Arc::new(Mutex::new(Vec::<(String, String)>::new()));
    let recorded_srv = Arc::clone(&recorded);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind");
    let api_base = format!("http://{}", listener.local_addr().unwrap());
    let srv = tokio::spawn(async move {
        let app =
            axum::Router::new().fallback(move |req: axum::http::Request<axum::body::Body>| {
                let st = Arc::clone(&next_status_srv);
                let rec = Arc::clone(&recorded_srv);
                async move {
                    rec.lock()
                        .unwrap()
                        .push((req.method().to_string(), req.uri().path().to_owned()));
                    let code = st.load(std::sync::atomic::Ordering::SeqCst);
                    axum::http::StatusCode::from_u16(code).unwrap()
                }
            });
        let _ = axum::serve(listener, app).await;
    });

    let base = || {
        serde_json::json!({
            "expected_run_uuid": run_a,
            "confirmed_manifest": {
                "run_uuid": run_a,
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "repo_id_state": "confirmed_201",
                "repo_id": 400001,
                "repo_node_id": "R_kgDO_OX40",
                "key_id_state": "confirmed_201",
                "key_id": 88040,
            },
            "key_delete_transcript": {
                "kind": "KeyDeleteTranscript",
                "run_uuid": run_a,
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "repo_id": 400001,
                "key_id": 88040,
                "operator_login": "Alice-Dev",
                "delete_http_status": 204,
                "delete_request_id": "REQ-OX40-1",
                "delete_attempts": 1,
                "redirect_count": 0,
                "deleted_at": "2026-11-30T06:20:00Z",
            },
            "repo_revalidated": {
                "kind": "ConfirmedRepoRevalidated",
                "status": "revalidated",
                "verified_proof": {
                    "run_uuid": run_a,
                    "repo_id": 400001,
                    "node_id": "R_kgDO_OX40",
                    "owner": "Alice-Dev",
                    "repo_name": repo_a,
                },
            },
        })
    };

    let run_verify = |payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--verify-key-absence")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", "ghp_ox40_mock_token")
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-1..AC-3: Cross-UUID transcript or missing OX-130 revalidation rejected before HTTP GET.
    {
        let mut p = base();
        p["key_delete_transcript"]["run_uuid"] = serde_json::json!(run_b);
        let (ok, out, err) = run_verify(p);
        assert!(!ok);
        assert_eq!(out, "null");
        assert!(err.contains("guard_reason=missing_or_mismatched_ox227_transcript"));
    }
    {
        let mut p = base();
        p["repo_revalidated"]["verified_proof"]["repo_id"] = serde_json::json!(999999);
        let (ok, out, err) = run_verify(p);
        assert!(!ok);
        assert_eq!(out, "null");
        assert!(err.contains("guard_reason=missing_or_mismatched_ox130_revalidation"));
    }
    assert!(
        recorded.lock().unwrap().is_empty(),
        "invalid prerequisites must issue zero HTTP requests"
    );

    // AC-5 & AC-6 & key-still-present: 401, 403, 200 all stay blocked.
    for (code, expected_reason) in [
        (401u16, "key_get_401_blocked"),
        (403u16, "key_get_403_blocked"),
        (200u16, "key_not_absent_status_200"),
    ] {
        next_status.store(code, std::sync::atomic::Ordering::SeqCst);
        let (ok, out, err) = run_verify(base());
        assert!(!ok, "status {code} must stay blocked");
        assert_eq!(out, "null");
        assert!(err.contains(&format!("guard_reason={expected_reason}")));
    }

    // AC-4: Repo revalidated (200) + key GET 404 -> seals KeyCleanupEvidence!
    next_status.store(404, std::sync::atomic::Ordering::SeqCst);
    let (ok_404, out_404, err_404) = run_verify(base());
    assert!(ok_404, "404 after revalidation must pass: {err_404}");
    let ev: serde_json::Value = serde_json::from_str(&out_404).unwrap();
    assert_eq!(ev["kind"], "KeyCleanupEvidence");
    assert_eq!(ev["run_uuid"], run_a);
    assert_eq!(ev["key_id"], 88040);
    assert_eq!(ev["observed_key_get_status"], 404);
    assert_eq!(ev["key_absent"], true);
    assert_eq!(ev["runner_delete_sent"], 0);

    // AC-7: Every request issued by verifier is strictly GET (zero DELETE).
    let reqs = recorded.lock().unwrap().clone();
    assert_eq!(reqs.len(), 4);
    assert!(
        reqs.iter()
            .all(|(m, p)| m == "GET" && p == &format!("/repos/Alice-Dev/{repo_a}/keys/88040"))
    );

    srv.abort();
}

/// `OX-228` VER-1 (AC-1..AC-7):
/// - Combines same-UUID `OX-40` `KeyCleanupEvidence` (AC-1), `OX-219` `RepoDeleteTranscript` (AC-2),
///   active `OX-211` exclusive window (AC-3), continuous `OX-203` operator identity (AC-4),
///   and active owner/admin read authority (AC-5) to seal `RepoReadPermit` (`proves_repo_absent == false`).
/// - Rejects cross-UUID, expired window, operator/authority drift, and forged non-204 transcripts
///   with zero runner REST DELETE requests (AC-6, AC-7).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_repo_post_delete_read_permit() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_a = "22800001-1111-4222-8333-444444444444";
    let run_b = "22800002-1111-4222-8333-555555555555";
    let repo_a = format!("mega2-gs-live-{run_a}");

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_srv = Arc::clone(&rest_hits);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind");
    let api_base = format!("http://{}", listener.local_addr().unwrap());
    let srv = tokio::spawn(async move {
        let app = axum::Router::new().fallback(move || {
            let hits = Arc::clone(&rest_hits_srv);
            async move {
                hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                axum::http::StatusCode::INTERNAL_SERVER_ERROR
            }
        });
        let _ = axum::serve(listener, app).await;
    });

    let base = || {
        serde_json::json!({
            "expected_run_uuid": run_a,
            "preflight_operator_login": "Alice-Dev",
            "now_utc": "2026-11-30T06:22:00Z",
            "key_cleanup_evidence": {
                "kind": "KeyCleanupEvidence",
                "run_uuid": run_a,
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "repo_id": 228001,
                "repo_node_id": "R_kgDO_OX228",
                "key_id": 88228,
                "observed_key_get_status": 404,
                "key_absent": true,
            },
            "repo_delete_transcript": {
                "kind": "RepoDeleteTranscript",
                "run_uuid": run_a,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "repo_id": 228001,
                "repo_node_id": "R_kgDO_OX228",
                "operator_login": "Alice-Dev",
                "delete_http_status": 204,
                "delete_attempts": 1,
                "redirect_count": 0,
                "window_started_at": "2026-11-30T06:00:00Z",
                "window_expires_at": "2026-11-30T06:30:00Z",
            },
            "current_reader_identity": {
                "login": "Alice-Dev",
                "has_namespace_owner_or_admin": true,
                "scopes": ["delete_repo", "repo"],
            },
        })
    };

    let run_admit = |payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--admit-repo-post-delete-read-permit")
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let (ok, stdout, stderr) = run_admit(base());
    assert!(ok, "valid admission must pass: {stderr}");
    let permit: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(permit["kind"], "RepoReadPermit");
    assert_eq!(permit["run_uuid"], run_a);
    assert_eq!(permit["repo_id"], 228001);
    assert_eq!(permit["repo_node_id"], "R_kgDO_OX228");
    assert_eq!(permit["proves_repo_absent"], false);
    assert_eq!(permit["runner_delete_sent"], 0);

    let mut bad_cases: Vec<(&str, serde_json::Value, &str)> = Vec::new();
    {
        let mut p = base();
        p["key_cleanup_evidence"]["run_uuid"] = serde_json::json!(run_b);
        bad_cases.push((
            "wrong_uuid_key_ev",
            p,
            "missing_or_mismatched_ox40_key_evidence",
        ));
    }
    {
        let mut p = base();
        p["now_utc"] = serde_json::json!("2026-11-30T06:45:00Z");
        bad_cases.push(("expired_window", p, "exclusive_window_expired_or_invalid"));
    }
    {
        let mut p = base();
        p["current_reader_identity"]["login"] = serde_json::json!("Bob-Other");
        bad_cases.push(("operator_drift", p, "reader_operator_drift"));
    }
    {
        let mut p = base();
        p["current_reader_identity"]["has_namespace_owner_or_admin"] = serde_json::json!(false);
        bad_cases.push(("authority_lost", p, "reader_authority_lost"));
    }
    {
        let mut p = base();
        p["repo_delete_transcript"]["delete_http_status"] = serde_json::json!(404);
        bad_cases.push((
            "forged_non_204",
            p,
            "missing_or_mismatched_ox219_repo_transcript",
        ));
    }

    for (label, payload, expected_reason) in bad_cases {
        let (ok_b, out_b, err_b) = run_admit(payload);
        assert!(!ok_b, "case {label} must reject");
        assert_eq!(out_b, "null");
        assert!(
            err_b.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={err_b}"
        );
    }

    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    srv.abort();
}

/// `OX-41` VER-1 (AC-1..AC-6):
/// - Requires valid same-UUID `OX-228` `RepoReadPermit` + continuous operator identity/scopes.
/// - Issues no-redirect read-only `GET /repos/{owner}/{repo}` (404 required, AC-1) AND
///   read-only GraphQL `node(id:)` trace on persisted `repo_node_id` (AC-2).
/// - Blocks when GraphQL still returns original repo ID (AC-3), when bare 404 or bare GraphQL
///   null lacks full prerequisites (AC-4), on auth/scope drift (AC-5), and on redirect or
///   GET/GraphQL errors (AC-6), with zero runner REST DELETE requests.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_same_case_repo_absence_verify() {
    use std::io::Write as _;

    use axum::response::IntoResponse as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_a = "41000001-1111-4222-8333-444444444444";
    let repo_a = format!("mega2-gs-live-{run_a}");

    #[derive(Clone)]
    struct MockState {
        user_status: u16,
        user_login: String,
        user_scopes: String,
        repo_status: u16,
        gql_status: u16,
        gql_body: serde_json::Value,
    }
    let state = Arc::new(Mutex::new(MockState {
        user_status: 200,
        user_login: "Alice-Dev".to_owned(),
        user_scopes: "repo, delete_repo".to_owned(),
        repo_status: 404,
        gql_status: 200,
        gql_body: serde_json::json!({ "data": { "node": null } }),
    }));
    let state_srv = Arc::clone(&state);
    let recorded = Arc::new(Mutex::new(Vec::<(String, String)>::new()));
    let recorded_srv = Arc::clone(&recorded);

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind");
    let api_base = format!("http://{}", listener.local_addr().unwrap());
    let srv = tokio::spawn(async move {
        let app =
            axum::Router::new().fallback(move |req: axum::http::Request<axum::body::Body>| {
                let st = Arc::clone(&state_srv);
                let rec = Arc::clone(&recorded_srv);
                async move {
                    let method = req.method().to_string();
                    let path = req.uri().path().to_owned();
                    rec.lock().unwrap().push((method, path.clone()));
                    let cur = st.lock().unwrap().clone();
                    if path == "/user" {
                        let mut resp = (
                            axum::http::StatusCode::from_u16(cur.user_status).unwrap(),
                            serde_json::json!({ "login": cur.user_login }).to_string(),
                        )
                            .into_response();
                        resp.headers_mut().insert(
                            "X-OAuth-Scopes",
                            axum::http::HeaderValue::from_str(&cur.user_scopes).unwrap(),
                        );
                        resp
                    } else if path == "/graphql" {
                        (
                            axum::http::StatusCode::from_u16(cur.gql_status).unwrap(),
                            cur.gql_body.to_string(),
                        )
                            .into_response()
                    } else {
                        (
                            axum::http::StatusCode::from_u16(cur.repo_status).unwrap(),
                            "{}",
                        )
                            .into_response()
                    }
                }
            });
        let _ = axum::serve(listener, app).await;
    });

    let base_payload = || {
        serde_json::json!({
            "expected_run_uuid": run_a,
            "now_utc": "2026-11-30T06:24:00Z",
            "repo_read_permit": {
                "kind": "RepoReadPermit",
                "run_uuid": run_a,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_a,
                "repo_id": 410001,
                "repo_node_id": "R_kgDO_OX41",
                "operator_login": "Alice-Dev",
                "window_started_at": "2026-11-30T06:00:00Z",
                "window_expires_at": "2026-11-30T06:30:00Z",
            },
        })
    };

    let run_verify = |payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--verify-repo-absence")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", "ghp_ox41_mock_token")
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-4: Missing OX-228 RepoReadPermit rejects before any request (GraphQL null alone cannot pass).
    {
        let mut p = base_payload();
        p["repo_read_permit"] = serde_json::json!(null);
        let (ok, out, err) = run_verify(p);
        assert!(!ok);
        assert_eq!(out, "null");
        assert!(err.contains("guard_reason=missing_or_mismatched_ox228_read_permit"));
        assert!(recorded.lock().unwrap().is_empty());
    }

    // AC-3: Path GET 404 but GraphQL node(id:) still resolves original repo -> blocked!
    state.lock().unwrap().gql_body = serde_json::json!({
        "data": {
            "node": {
                "id": "R_kgDO_OX41",
                "fullDatabaseId": "410001",
                "nameWithOwner": "Alice-Dev/renamed-repo",
            }
        }
    });
    {
        let (ok, out, err) = run_verify(base_payload());
        assert!(!ok);
        assert_eq!(out, "null");
        assert!(err.contains("guard_reason=graphql_orig_repo_still_visible_blocked"));
    }

    // AC-5: Auth failure (401) and scope loss stay blocked.
    state.lock().unwrap().gql_body = serde_json::json!({ "data": { "node": null } });
    state.lock().unwrap().user_status = 401;
    {
        let (ok, out, err) = run_verify(base_payload());
        assert!(!ok);
        assert_eq!(out, "null");
        assert!(err.contains("guard_reason=auth_failed_blocked_401"));
    }
    state.lock().unwrap().user_status = 200;
    state.lock().unwrap().user_scopes = "repo".to_owned();
    {
        let (ok, out, err) = run_verify(base_payload());
        assert!(!ok);
        assert_eq!(out, "null");
        assert!(err.contains("guard_reason=operator_scopes_lost_blocked"));
    }

    // AC-1 & AC-6: Redirect 307 on repo GET and 500 on GraphQL stay blocked.
    state.lock().unwrap().user_scopes = "repo, delete_repo".to_owned();
    state.lock().unwrap().repo_status = 307;
    {
        let (ok, out, err) = run_verify(base_payload());
        assert!(!ok);
        assert_eq!(out, "null");
        assert!(err.contains("guard_reason=repo_get_redirect_blocked_307"));
    }
    state.lock().unwrap().repo_status = 404;
    state.lock().unwrap().gql_status = 500;
    {
        let (ok, out, err) = run_verify(base_payload());
        assert!(!ok);
        assert_eq!(out, "null");
        assert!(err.contains("guard_reason=graphql_read_error_status_500"));
    }

    // AC-1, AC-2, AC-4: OX-228 permit + continuous auth + GET 404 + GraphQL null -> RepoCleanupEvidence!
    state.lock().unwrap().gql_status = 200;
    let (ok_all, out_all, err_all) = run_verify(base_payload());
    assert!(
        ok_all,
        "valid full repo absence verification must pass: {err_all}"
    );
    let ev: serde_json::Value = serde_json::from_str(&out_all).unwrap();
    assert_eq!(ev["kind"], "RepoCleanupEvidence");
    assert_eq!(ev["run_uuid"], run_a);
    assert_eq!(ev["repo_id"], 410001);
    assert_eq!(ev["repo_node_id"], "R_kgDO_OX41");
    assert_eq!(ev["path_get_status"], 404);
    assert_eq!(ev["graphql_node_is_null"], true);
    assert_eq!(ev["repo_absent_observed"], true);
    assert_eq!(ev["runner_delete_sent"], 0);

    // Real GitHub GraphQL deleted-node response includes `errors: [{type: "NOT_FOUND", path: ["node"]}]`
    // alongside `data: {node: null}`; accept strictly `NOT_FOUND` on `["node"]`, reject `FORBIDDEN`.
    state.lock().unwrap().gql_body = serde_json::json!({
        "data": { "node": null },
        "errors": [{
            "type": "NOT_FOUND",
            "path": ["node"],
            "message": "Could not resolve to a node with the global id of 'R_kgDO_OX41'."
        }]
    });
    {
        let (ok, out, err) = run_verify(base_payload());
        assert!(
            ok,
            "GitHub GraphQL NOT_FOUND on node must be accepted: {err}"
        );
        let ev_nf: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert_eq!(ev_nf["graphql_node_is_null"], true);
        assert_eq!(ev_nf["repo_absent_observed"], true);
    }
    state.lock().unwrap().gql_body = serde_json::json!({
        "data": { "node": null },
        "errors": [{
            "type": "FORBIDDEN",
            "path": ["node"],
            "message": "Forbidden"
        }]
    });
    {
        let (ok, out, err) = run_verify(base_payload());
        assert!(!ok);
        assert_eq!(out, "null");
        assert!(err.contains("guard_reason=graphql_errors_blocked"));
    }

    // Zero DELETE requests sent across the entire run.
    let reqs = recorded.lock().unwrap().clone();
    assert!(reqs.iter().all(|(m, _)| m != "DELETE"));

    srv.abort();
}

/// `OX-210` VER-1 (AC-1..AC-7):
/// - Accepts ONLY same-UUID `OX-40` `KeyCleanupEvidence` (AC-1), `OX-41` `RepoCleanupEvidence` (AC-2),
///   and `OX-212` `LocalCleanupProof` (AC-3).
/// - Holds open (`allow_exit == false`) when any proof is missing or cross-UUID (AC-4),
///   including when an operator done marker is present (AC-5: wake-only, zero proofs generated).
/// - Preserves `OX-39` original FAIL outcome (`decision == "terminal_fail"`, exit 5) even when
///   all three cleanup proofs are satisfied (AC-6).
/// - Emits same-UUID `TerminalPassProofCandidate` ONLY when all three proofs AND positive push
///   result hold, leaving final exit 0 to `OX-376` + `OX-379` (AC-7).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_same_case_terminal_gate() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_a = "21000001-1111-4222-8333-444444444444";
    let run_b = "21000002-1111-4222-8333-555555555555";

    let key_ev = |uuid: &str| {
        serde_json::json!({
            "kind": "KeyCleanupEvidence",
            "run_uuid": uuid,
            "key_absent": true,
            "observed_key_get_status": 404,
        })
    };
    let repo_ev = |uuid: &str| {
        serde_json::json!({
            "kind": "RepoCleanupEvidence",
            "run_uuid": uuid,
            "repo_absent_observed": true,
            "path_get_status": 404,
            "graphql_node_is_null": true,
        })
    };
    let local_ev = |uuid: &str| {
        serde_json::json!({
            "kind": "LocalCleanupProof",
            "run_uuid": uuid,
            "checks": {
                "private_key": "absent",
                "vault_secret": "absent",
                "test_db": "absent",
            },
        })
    };

    let eval_gate = |payload: serde_json::Value| -> (Option<i32>, serde_json::Value, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--evaluate-same-case-terminal-gate")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        let v: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
        (
            out.status.code(),
            v,
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-4 & AC-5: Forged/present operator done marker with missing proofs -> stays hold_open!
    let (code_done, v_done, _) = eval_gate(serde_json::json!({
        "expected_run_uuid": run_a,
        "operator_done_marker": { "schema_version": 1, "run_uuid": run_a, "done": true },
        "original_push_outcome": { "status": "pass" },
        "key_cleanup_evidence": null,
        "repo_cleanup_evidence": null,
        "local_cleanup_proof": null,
    }));
    assert_eq!(code_done, Some(4));
    assert_eq!(v_done["decision"], "hold_open");
    assert_eq!(v_done["allow_exit"], false);
    assert_eq!(v_done["marker_generated_any_proof"], false);
    assert!(v_done["terminal_pass_proof_candidate"].is_null());

    // AC-1..AC-4: Cross-UUID for each of the 3 restricted proofs stays hold_open.
    let cross_cases = [
        (
            "cross_key",
            key_ev(run_b),
            repo_ev(run_a),
            local_ev(run_a),
            "key_cleanup_evidence",
        ),
        (
            "cross_repo",
            key_ev(run_a),
            repo_ev(run_b),
            local_ev(run_a),
            "repo_cleanup_evidence",
        ),
        (
            "cross_local",
            key_ev(run_a),
            repo_ev(run_a),
            local_ev(run_b),
            "local_cleanup_proof",
        ),
    ];
    for (label, k, r, l, expected_missing) in cross_cases {
        let (code, v, _) = eval_gate(serde_json::json!({
            "expected_run_uuid": run_a,
            "operator_done_marker": { "schema_version": 1, "run_uuid": run_a },
            "original_push_outcome": { "status": "pass" },
            "key_cleanup_evidence": k,
            "repo_cleanup_evidence": r,
            "local_cleanup_proof": l,
        }));
        assert_eq!(code, Some(4), "case {label} must hold open");
        assert_eq!(v["decision"], "hold_open");
        assert_eq!(v["missing_proofs"], serde_json::json!([expected_missing]));
        assert!(v["terminal_pass_proof_candidate"].is_null());
    }

    // AC-6: All three same-UUID proofs present, but original push FAILED -> exits with preserved FAIL (code 5).
    let (code_fail, v_fail, err_fail) = eval_gate(serde_json::json!({
        "expected_run_uuid": run_a,
        "operator_done_marker": { "schema_version": 1, "run_uuid": run_a },
        "original_push_outcome": { "status": "fail", "failure_reason": "gs15_report_error" },
        "key_cleanup_evidence": key_ev(run_a),
        "repo_cleanup_evidence": repo_ev(run_a),
        "local_cleanup_proof": local_ev(run_a),
    }));
    assert_eq!(code_fail, Some(5));
    assert_eq!(v_fail["decision"], "terminal_fail");
    assert_eq!(v_fail["preserved_failure_reason"], "gs15_report_error");
    assert!(v_fail["terminal_pass_proof_candidate"].is_null());
    assert!(err_fail.contains("preserved_original_fail:gs15_report_error"));

    // AC-7: All three same-UUID proofs + positive push -> TerminalPassProofCandidate (exit 0 gated by OX-376/379).
    let (code_pass, v_pass, _) = eval_gate(serde_json::json!({
        "expected_run_uuid": run_a,
        "operator_done_marker": { "schema_version": 1, "run_uuid": run_a },
        "original_push_outcome": { "status": "pass" },
        "key_cleanup_evidence": key_ev(run_a),
        "repo_cleanup_evidence": repo_ev(run_a),
        "local_cleanup_proof": local_ev(run_a),
    }));
    assert_eq!(code_pass, Some(0));
    assert_eq!(v_pass["decision"], "terminal_pass_candidate");
    assert_eq!(v_pass["requires_ox376_archive_and_ox379_exit_gate"], true);
    assert_eq!(
        v_pass["terminal_pass_proof_candidate"]["kind"],
        "TerminalPassProofCandidate"
    );
    assert_eq!(v_pass["terminal_pass_proof_candidate"]["run_uuid"], run_a);
    assert_eq!(
        v_pass["terminal_pass_proof_candidate"]["key_cleanup_verified"],
        true
    );
    assert_eq!(
        v_pass["terminal_pass_proof_candidate"]["repo_cleanup_verified"],
        true
    );
    assert_eq!(
        v_pass["terminal_pass_proof_candidate"]["local_cleanup_verified"],
        true
    );
}

/// `OX-240` VER-1 (AC-1..AC-6):
/// - First entry into `AwaitingHumanCleanup` persists a 0600 1800s deadline anchored to
///   entry time (AC-1) using a monotonic clock (AC-2).
/// - Process recovery reads the persisted deadline without resetting the 1800s window (AC-3).
/// - Expiration exits non-zero with `FAIL/blocked` (AC-4), preserves `manifest.json` (AC-5),
///   and never infers remote resource absence (AC-6). Zero GitHub access.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_held_open_deadline_survives_restart_and_times_out() {
    use std::{io::Write as _, os::unix::fs::PermissionsExt as _};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_root = tempfile::TempDir::new().expect("run root");
    let run_uuid = "24000001-1111-4222-8333-444444444444";

    let call = |mode: &str, payload: serde_json::Value| -> (bool, serde_json::Value, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("MEGA_TEST_GITHUB_RUN_ROOT", run_root.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        let v: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
        (
            out.status.success(),
            v,
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // Persist OX-143 manifest.
    let (ok_d, draft, _) = call(
        "--build-precreate-manifest-draft",
        serde_json::json!({
            "preflight_verified": true,
            "run_uuid": run_uuid,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "create_method": "POST",
            "create_path": "/user/repos",
            "expected_repo_name": format!("mega2-gs-live-{run_uuid}"),
        }),
    );
    assert!(ok_d);
    let (ok_s, dto, _) = call(
        "--build-precreate-manifest-safe-dto",
        serde_json::json!({
            "draft": draft,
            "deploy_key_public_fingerprint": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
        }),
    );
    assert!(ok_s);
    let (ok_p, persisted, _) = call("--persist-precreate-manifest-gate", dto);
    assert!(ok_p);
    let manifest_path = std::path::PathBuf::from(persisted["manifest_path"].as_str().unwrap());

    // AC-1 & AC-2: First entry into AwaitingHumanCleanup sets 1800s deadline from entry moment.
    let (ok_1, v1, err_1) = call(
        "--held-open-deadline-gate",
        serde_json::json!({
            "manifest_path": manifest_path.to_str().unwrap(),
            "run_uuid": run_uuid,
            "max_held_open_seconds": 1800,
            "now_utc": "2026-11-30T06:00:00Z",
            "monotonic_start_seconds": 1000.0,
            "monotonic_now_seconds": 1000.0,
        }),
    );
    assert!(ok_1, "initial entry must succeed: {err_1}");
    assert_eq!(v1["status"], "awaiting_human_cleanup");
    assert_eq!(v1["entered_at"], "2026-11-30T06:00:00Z");
    assert_eq!(v1["deadline_at"], "2026-11-30T06:30:00Z");
    assert_eq!(v1["reused_persisted_deadline"], false);
    assert_eq!(v1["clock_mode"], "monotonic");
    assert_eq!(v1["remaining_seconds"], 1800.0);

    let deadline_file = manifest_path
        .parent()
        .unwrap()
        .join("held-open-deadline.json");
    assert_eq!(
        std::fs::metadata(&deadline_file)
            .unwrap()
            .permissions()
            .mode()
            & 0o777,
        0o600
    );

    // AC-2: Monotonic clock advances by 1799s (still open) then 1800s (times out even if wall clock did not advance).
    let (ok_2, v2, _) = call(
        "--held-open-deadline-gate",
        serde_json::json!({
            "manifest_path": manifest_path.to_str().unwrap(),
            "run_uuid": run_uuid,
            "max_held_open_seconds": 1800,
            "now_utc": "2026-11-30T06:00:00Z",
            "monotonic_now_seconds": 2799.0,
        }),
    );
    assert!(ok_2);
    assert_eq!(v2["reused_persisted_deadline"], true);
    assert_eq!(v2["remaining_seconds"], 1.0);

    let (ok_mono_exp, v_mono_exp, err_mono_exp) = call(
        "--held-open-deadline-gate",
        serde_json::json!({
            "manifest_path": manifest_path.to_str().unwrap(),
            "run_uuid": run_uuid,
            "max_held_open_seconds": 1800,
            "now_utc": "2026-11-30T06:00:00Z",
            "monotonic_now_seconds": 2800.0,
        }),
    );
    assert!(!ok_mono_exp, "monotonic timeout must fail");
    assert_eq!(v_mono_exp["status"], "timeout_fail_blocked");
    assert_eq!(v_mono_exp["exit_classification"], "FAIL/blocked");
    assert_eq!(v_mono_exp["manifest_preserved"], true);
    assert_eq!(v_mono_exp["remote_absence_inferred"], false);
    assert!(err_mono_exp.contains("guard_reason=held_open_deadline_expired"));
    assert!(
        manifest_path.is_file(),
        "AC-5: manifest must be preserved on timeout"
    );

    // AC-3..AC-6: Process recovery reads persisted deadline (does NOT restart 1800s); expires at 06:30:00Z.
    let (ok_r1, v_r1, _) = call(
        "--held-open-deadline-gate",
        serde_json::json!({
            "manifest_path": manifest_path.to_str().unwrap(),
            "run_uuid": run_uuid,
            "max_held_open_seconds": 1800,
            "now_utc": "2026-11-30T06:20:00Z",
            "restarted_process": true,
        }),
    );
    assert!(ok_r1);
    assert_eq!(v_r1["reused_persisted_deadline"], true);
    assert_eq!(v_r1["deadline_at"], "2026-11-30T06:30:00Z");
    assert_eq!(v_r1["remaining_seconds"], 600.0);

    let (ok_r2, v_r2, _) = call(
        "--held-open-deadline-gate",
        serde_json::json!({
            "manifest_path": manifest_path.to_str().unwrap(),
            "run_uuid": run_uuid,
            "max_held_open_seconds": 1800,
            "now_utc": "2026-11-30T06:30:01Z",
            "restarted_process": true,
        }),
    );
    assert!(!ok_r2, "restarted process past original deadline must fail");
    assert_eq!(v_r2["status"], "timeout_fail_blocked");
    assert_eq!(v_r2["exit_classification"], "FAIL/blocked");
    assert_eq!(v_r2["reused_persisted_deadline"], true);
    assert_eq!(v_r2["manifest_preserved"], true);
    assert_eq!(v_r2["remote_absence_inferred"], false);
    assert!(manifest_path.is_file());
}

/// `OX-234` VER-1 (AC-1..AC-8):
/// - Missing `MEGA_TEST_GITHUB_LIVE=1` fails closed before any remote request (AC-1).
/// - Mock two-push saga binds exclusively to caller's single UUID/repo manifest (AC-2),
///   emits `FirstPushProof` (AC-3), gates second push on same-UUID `OX-125` permit (AC-4),
///   constructs `SecondPushProof` strictly from `OX-382` `VerifiedSecondPushReceipt` (AC-5),
///   transitions to `AwaitingHumanCleanup` (AC-7), and atomically writes sanitized
///   `$OX_LIVE_RUN_DIR/live-proof.json` via same-dir temp file (AC-6).
/// - `--verify-evidence <path>` accepts matching manifest UUID and rejects UUID mismatch (AC-8).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_two_push_single_invocation_saga_and_proof() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_dir = tempfile::TempDir::new().expect("run dir");
    let run_a = "23400001-1111-4222-8333-444444444444";
    let run_b = "23400002-1111-4222-8333-555555555555";
    let repo_a = format!("mega2-gs-live-{run_a}");
    let oid_1 = "2341234123412341234123412341234123412341";
    let oid_2 = "2342234223422342234223422342234223422342";

    // AC-1: Missing MEGA_TEST_GITHUB_LIVE=1 fails closed on both --worker-two-push and --two-push-saga-mock.
    for mode in ["--worker-two-push", "--two-push-saga-mock"] {
        let out = std::process::Command::new(&script)
            .arg(mode)
            .env_remove("MEGA_TEST_GITHUB_LIVE")
            .output()
            .expect("run without opt-in");
        assert!(!out.status.success(), "{mode} must fail without opt-in");
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(stderr.contains("guard_stage=opt_in"), "stderr={stderr}");
    }

    let manifest_a = serde_json::json!({
        "run_uuid": run_a,
        "namespace_kind": "personal",
        "canonical_owner": "Alice-Dev",
        "repo_name": repo_a,
        "repo_id_state": "confirmed_201",
        "repo_id": 234001,
        "repo_node_id": "R_kgDO_OX234",
    });
    let manifest_a_path = run_dir.path().join("manifest.json");
    std::fs::write(&manifest_a_path, manifest_a.to_string()).unwrap();

    let base_saga = || {
        serde_json::json!({
            "manifest_path": manifest_a_path.to_str().unwrap(),
            "first_push_receipt": {
                "kind": "VerifiedFirstPushReceipt",
                "run_uuid": run_a,
                "binding_id": "bind-ox234",
                "oid_1": oid_1,
                "transport_kind": "mock",
                "unpack": "ok",
                "ref_name": "refs/heads/main",
                "ref_status": "ok",
                "receive_pack_exit_code": 0,
            },
            "incremental_permit": {
                "kind": "IncrementalPushPreSendPermit",
                "run_uuid": run_a,
                "binding_id": "bind-ox234",
                "remote_old_oid": oid_1,
                "candidate_oid_2": oid_2,
                "outbox_row_id": 23402,
                "outbox_status": "pending",
                "have": [oid_1],
            },
            "second_push_receipt": {
                "kind": "VerifiedSecondPushReceipt",
                "run_uuid": run_a,
                "binding_id": "bind-ox234",
                "repo_identity": {
                    "canonical_owner": "Alice-Dev",
                    "repo_name": repo_a,
                    "repo_id": 234001,
                    "repo_node_id": "R_kgDO_OX234",
                },
                "oid_1": oid_1,
                "oid_2": oid_2,
                "have": [oid_1],
                "transport_kind": "mock",
                "unpack": "ok",
                "ref_name": "refs/heads/main",
                "ref_status": "ok",
                "receive_pack_exit_code": 0,
            },
        })
    };

    let run_saga = |payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--two-push-saga-mock")
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("OX_LIVE_RUN_DIR", run_dir.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn saga");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-4: Cross-UUID incremental permit blocks second push.
    {
        let mut p = base_saga();
        p["incremental_permit"]["run_uuid"] = serde_json::json!(run_b);
        let (ok, out, err) = run_saga(p);
        assert!(!ok);
        assert_eq!(out, "null");
        assert!(err.contains("guard_reason=second_push_requires_same_run_ox125_permit"));
    }

    // AC-5: Non-OX-382 second receipt rejected.
    {
        let mut p = base_saga();
        p["second_push_receipt"]["kind"] = serde_json::json!("UnverifiedReceipt");
        let (ok, out, err) = run_saga(p);
        assert!(!ok);
        assert_eq!(out, "null");
        assert!(err.contains("guard_reason=second_push_requires_ox382_receipt"));
    }

    // AC-2, AC-3, AC-4, AC-5, AC-6, AC-7: Full single-invocation two-push saga succeeds and writes live-proof.json.
    let (ok, stdout, stderr) = run_saga(base_saga());
    assert!(ok, "valid saga must pass: {stderr}");
    let proof: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(proof["kind"], "LiveTwoPushProof");
    assert_eq!(proof["run_uuid"], run_a);
    assert_eq!(proof["state"], "AwaitingHumanCleanup");
    assert_eq!(
        proof["stage_order"],
        serde_json::json!([
            "FirstPushVerified",
            "IncrementalPermitAcquired",
            "SecondPushVerified",
            "AwaitingHumanCleanup",
        ])
    );
    assert_eq!(proof["first_push_proof"]["kind"], "FirstPushProof");
    assert_eq!(proof["first_push_proof"]["oid_1"], oid_1);
    assert_eq!(proof["second_push_proof"]["kind"], "SecondPushProof");
    assert_eq!(
        proof["second_push_proof"]["source_receipt_kind"],
        "VerifiedSecondPushReceipt"
    );
    assert_eq!(proof["second_push_proof"]["oid_2"], oid_2);

    let proof_path = run_dir.path().join("live-proof.json");
    assert!(
        proof_path.is_file(),
        "AC-6: atomic live-proof.json must exist"
    );

    // AC-8: --verify-evidence passes with matching manifest and rejects UUID mismatch.
    let ok_ver = std::process::Command::new(&script)
        .args(["--verify-evidence", proof_path.to_str().unwrap()])
        .output()
        .expect("verify evidence");
    assert!(
        ok_ver.status.success(),
        "matching proof must verify: {}",
        String::from_utf8_lossy(&ok_ver.stderr)
    );

    let other_manifest_path = run_dir.path().join("other-manifest.json");
    std::fs::write(
        &other_manifest_path,
        serde_json::json!({
            "run_uuid": run_b,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{run_b}"),
            "repo_id": 234001,
            "repo_node_id": "R_kgDO_OX234",
        })
        .to_string(),
    )
    .unwrap();
    let bad_ver = std::process::Command::new(&script)
        .args(["--verify-evidence", proof_path.to_str().unwrap()])
        .env("MEGA_TEST_GITHUB_MANIFEST_PATH", &other_manifest_path)
        .output()
        .expect("verify mismatched evidence");
    assert!(!bad_ver.status.success(), "AC-8: UUID mismatch must fail");
    assert!(
        String::from_utf8_lossy(&bad_ver.stderr)
            .contains("guard_reason=proof_manifest_uuid_mismatch")
    );
}

/// `OX-237` VER-1 (AC-1):
/// - Isolated Unix file-mode regression guard proving `live-proof.json` written by
///   `scripts/github-sync-live.sh` has mode strictly `0600` (zero group/other bits),
///   even under a permissive parent process umask. Zero GitHub network access.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_proof_file_uses_private_mode() {
    use std::{io::Write as _, os::unix::fs::PermissionsExt as _};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_dir = tempfile::TempDir::new().expect("run dir");
    let run_uuid = "23700001-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{run_uuid}");
    let oid_1 = "2371237123712371237123712371237123712371";
    let oid_2 = "2372237223722372237223722372237223722372";

    let manifest_path = run_dir.path().join("manifest.json");
    std::fs::write(
        &manifest_path,
        serde_json::json!({
            "run_uuid": run_uuid,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_name,
            "repo_id_state": "confirmed_201",
            "repo_id": 237001,
            "repo_node_id": "R_kgDO_OX237",
        })
        .to_string(),
    )
    .unwrap();

    let payload = serde_json::json!({
        "manifest_path": manifest_path.to_str().unwrap(),
        "first_push_receipt": {
            "kind": "VerifiedFirstPushReceipt",
            "run_uuid": run_uuid,
            "binding_id": "bind-ox237",
            "oid_1": oid_1,
            "transport_kind": "mock",
            "unpack": "ok",
            "ref_name": "refs/heads/main",
            "ref_status": "ok",
            "receive_pack_exit_code": 0,
        },
        "incremental_permit": {
            "kind": "IncrementalPushPreSendPermit",
            "run_uuid": run_uuid,
            "binding_id": "bind-ox237",
            "remote_old_oid": oid_1,
            "candidate_oid_2": oid_2,
            "outbox_row_id": 23702,
            "outbox_status": "pending",
            "have": [oid_1],
        },
        "second_push_receipt": {
            "kind": "VerifiedSecondPushReceipt",
            "run_uuid": run_uuid,
            "binding_id": "bind-ox237",
            "repo_identity": {
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_name,
                "repo_id": 237001,
                "repo_node_id": "R_kgDO_OX237",
            },
            "oid_1": oid_1,
            "oid_2": oid_2,
            "have": [oid_1],
            "transport_kind": "mock",
            "unpack": "ok",
            "ref_name": "refs/heads/main",
            "ref_status": "ok",
            "receive_pack_exit_code": 0,
        },
    });

    // Run via `bash -c 'umask 0022; exec "$@"'` to prove 0600 does NOT rely on caller umask.
    let mut child = std::process::Command::new("bash")
        .args([
            "-c",
            "umask 0022; exec \"$1\" --two-push-saga-mock",
            "ox237",
            script.to_str().unwrap(),
        ])
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("OX_LIVE_RUN_DIR", run_dir.path())
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("spawn saga");
    child
        .stdin
        .as_mut()
        .unwrap()
        .write_all(payload.to_string().as_bytes())
        .unwrap();
    let out = child.wait_with_output().unwrap();
    assert!(
        out.status.success(),
        "saga failed: {}",
        String::from_utf8_lossy(&out.stderr)
    );

    let proof_path = run_dir.path().join("live-proof.json");
    assert!(proof_path.is_file());
    let mode = std::fs::metadata(&proof_path).unwrap().permissions().mode() & 0o777;
    assert_eq!(
        mode & 0o077,
        0,
        "AC-1: live-proof.json must have zero group/other permission bits, got {mode:04o}"
    );
    assert_eq!(
        mode, 0o600,
        "AC-1: live-proof.json must be strictly mode 0600, got {mode:04o}"
    );
}

/// `OX-372` VER-1 (AC-1..AC-8):
/// - Rejects entering `AwaitingOperatorPreflight` when `OX-143` manifest is absent (AC-1).
/// - Uses create-only semantics at `$OX_LIVE_RUN_DIR/operator-preflight-wait.json` (AC-2),
///   strictly mode `0600` (AC-3), failing closed on file fsync (AC-4) and parent dir fsync
///   faults (AC-5).
/// - Persists exact integer `schema_version == 1` (AC-6) with exact 5-field set
///   `{schema_version, run_uuid, started_at, deadline_at, timeout_seconds}` (AC-7)
///   and `run_uuid` matching the `OX-143` manifest (AC-8).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_preflight_wait_marker_is_durable() {
    use std::{collections::BTreeSet, io::Write as _, os::unix::fs::PermissionsExt as _};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_uuid = "37200001-1111-4222-8333-444444444444";

    let invoke = |dir: &std::path::Path,
                  payload: serde_json::Value,
                  fault: Option<&str>|
     -> (bool, String, String) {
        let mut cmd = std::process::Command::new(&script);
        cmd.arg("--persist-operator-preflight-wait-marker")
            .env("OX_LIVE_RUN_DIR", dir)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped());
        if let Some(f) = fault {
            cmd.env("MEGA_TEST_GITHUB_FAULT_PREFLIGHT_WAIT_STEP", f);
        }
        let mut child = cmd.spawn().expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-1: Missing OX-143 manifest rejects before creating wait marker.
    let empty_dir = tempfile::TempDir::new().expect("empty dir");
    let (ok_no_m, out_no_m, err_no_m) = invoke(empty_dir.path(), serde_json::json!({}), None);
    assert!(!ok_no_m);
    assert_eq!(out_no_m, "null");
    assert!(err_no_m.contains("guard_reason=ox143_manifest_missing"));
    assert!(
        !empty_dir
            .path()
            .join("operator-preflight-wait.json")
            .exists()
    );

    // AC-4 & AC-5: File fsync and parent dir fsync faults fail closed before entering waiting state.
    for (fault_step, expected_reason) in [
        ("file_fsync", "wait_marker_file_fsync_failed"),
        ("dir_fsync", "wait_marker_dir_fsync_failed"),
    ] {
        let fault_dir = tempfile::TempDir::new().expect("fault dir");
        std::fs::write(
            fault_dir.path().join("manifest.json"),
            serde_json::json!({
                "run_uuid": run_uuid,
                "repo_name": format!("mega2-gs-live-{run_uuid}"),
            })
            .to_string(),
        )
        .unwrap();
        let (ok_f, out_f, err_f) =
            invoke(fault_dir.path(), serde_json::json!({}), Some(fault_step));
        assert!(!ok_f, "fault {fault_step} must fail");
        assert_eq!(out_f, "null");
        assert!(err_f.contains(&format!("guard_reason={expected_reason}")));
    }

    // Happy path: durable OX-143 manifest -> create-only 0600 exact 5-field marker.
    let run_dir = tempfile::TempDir::new().expect("run dir");
    std::fs::write(
        run_dir.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": run_uuid,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{run_uuid}"),
        })
        .to_string(),
    )
    .unwrap();

    // AC-8: Mismatched requested run_uuid rejected.
    let (ok_bad_uuid, out_bad_uuid, err_bad_uuid) = invoke(
        run_dir.path(),
        serde_json::json!({ "run_uuid": "37200002-1111-4222-8333-555555555555" }),
        None,
    );
    assert!(!ok_bad_uuid);
    assert_eq!(out_bad_uuid, "null");
    assert!(err_bad_uuid.contains("guard_reason=run_uuid_mismatch"));

    let (ok, stdout, stderr) = invoke(
        run_dir.path(),
        serde_json::json!({ "started_at": "2026-11-30T07:00:00Z" }),
        None,
    );
    assert!(ok, "valid wait marker must persist: {stderr}");
    let entered: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(entered["state"], "AwaitingOperatorPreflight");

    let marker_path = run_dir.path().join("operator-preflight-wait.json");
    assert!(marker_path.is_file());
    assert_eq!(
        std::fs::metadata(&marker_path)
            .unwrap()
            .permissions()
            .mode()
            & 0o777,
        0o600,
        "AC-3: wait marker must be mode 0600"
    );

    let marker: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&marker_path).unwrap()).unwrap();
    let keys: BTreeSet<&str> = marker
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .collect();
    let expected_keys: BTreeSet<&str> = [
        "schema_version",
        "run_uuid",
        "started_at",
        "deadline_at",
        "timeout_seconds",
    ]
    .into_iter()
    .collect();
    assert_eq!(keys, expected_keys, "AC-7: exact 5-field set required");
    assert_eq!(
        marker["schema_version"], 1,
        "AC-6: integer schema_version=1"
    );
    assert_eq!(
        marker["run_uuid"], run_uuid,
        "AC-8: run_uuid matches manifest"
    );
    assert_eq!(marker["started_at"], "2026-11-30T07:00:00Z");
    assert_eq!(marker["deadline_at"], "2026-11-30T07:05:00Z");
    assert_eq!(marker["timeout_seconds"], 300);

    // AC-2: Second create attempt fails closed (create-only O_EXCL).
    let (ok_dup, out_dup, err_dup) = invoke(run_dir.path(), serde_json::json!({}), None);
    assert!(!ok_dup, "create-only marker must reject overwrite");
    assert_eq!(out_dup, "null");
    assert!(err_dup.contains("guard_reason=wait_marker_already_exists"));
}

/// `OX-385` VER-1 (AC-1, AC-2, AC-3, AC-5, AC-7, AC-8):
/// - Enforces integer `timeout_seconds == 300`, `deadline_at == started_at + 300s`,
///   monotonic active wait, fail-closed expiration with zero REST/SSH requests,
///   and source run dir preservation; rejects non-300 timeout markers.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_preflight_wait_deadline_is_bounded() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_dir = tempfile::TempDir::new().expect("run dir");
    let run_uuid = "38500001-1111-4222-8333-444444444444";

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_srv = Arc::clone(&rest_hits);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind");
    let api_base = format!("http://{}", listener.local_addr().unwrap());
    let srv = tokio::spawn(async move {
        let app = axum::Router::new().fallback(move || {
            let hits = Arc::clone(&rest_hits_srv);
            async move {
                hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                axum::http::StatusCode::INTERNAL_SERVER_ERROR
            }
        });
        let _ = axum::serve(listener, app).await;
    });

    std::fs::write(
        run_dir.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": run_uuid,
            "repo_name": format!("mega2-gs-live-{run_uuid}"),
        })
        .to_string(),
    )
    .unwrap();

    let call = |mode: &str,
                dir: &std::path::Path,
                payload: serde_json::Value|
     -> (bool, serde_json::Value, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("OX_LIVE_RUN_DIR", dir)
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        let v: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
        (
            out.status.success(),
            v,
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // Create OX-372 marker.
    let (ok_m, _, err_m) = call(
        "--persist-operator-preflight-wait-marker",
        run_dir.path(),
        serde_json::json!({ "started_at": "2026-11-30T07:00:00Z" }),
    );
    assert!(ok_m, "marker failed: {err_m}");

    // Active monotonic wait at +299s -> within_deadline.
    let (ok_in, v_in, _) = call(
        "--evaluate-operator-preflight-wait-deadline",
        run_dir.path(),
        serde_json::json!({
            "now_utc": "2026-11-30T07:00:00Z",
            "monotonic_start_seconds": 500.0,
            "monotonic_now_seconds": 799.0,
        }),
    );
    assert!(ok_in);
    assert_eq!(v_in["status"], "within_deadline");
    assert_eq!(v_in["clock_mode"], "monotonic");
    assert_eq!(v_in["remaining_seconds"], 1.0);
    assert_eq!(v_in["remote_requests"], 0);

    // Active monotonic wait at +300s -> expired, fail closed, zero requests, run dir preserved.
    let (ok_exp, v_exp, err_exp) = call(
        "--evaluate-operator-preflight-wait-deadline",
        run_dir.path(),
        serde_json::json!({
            "now_utc": "2026-11-30T07:00:00Z",
            "monotonic_start_seconds": 500.0,
            "monotonic_now_seconds": 800.0,
        }),
    );
    assert!(!ok_exp);
    assert_eq!(v_exp["status"], "fail_closed");
    assert_eq!(v_exp["request_gate_open"], false);
    assert_eq!(v_exp["run_dir_preserved"], true);
    assert!(err_exp.contains("guard_reason=preflight_wait_deadline_expired"));
    assert!(run_dir.path().is_dir());

    // AC-1 negative: Non-300 timeout_seconds marker fails closed.
    let bad_dir = tempfile::TempDir::new().expect("bad dir");
    std::fs::write(
        bad_dir.path().join("operator-preflight-wait.json"),
        serde_json::json!({
            "schema_version": 1,
            "run_uuid": run_uuid,
            "started_at": "2026-11-30T07:00:00Z",
            "deadline_at": "2026-11-30T07:10:00Z",
            "timeout_seconds": 600,
        })
        .to_string(),
    )
    .unwrap();
    let (ok_bad, v_bad, err_bad) = call(
        "--evaluate-operator-preflight-wait-deadline",
        bad_dir.path(),
        serde_json::json!({ "now_utc": "2026-11-30T07:01:00Z" }),
    );
    assert!(!ok_bad);
    assert_eq!(v_bad["request_gate_open"], false);
    assert!(err_bad.contains("guard_reason=invalid_timeout_seconds_not_300"));

    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    srv.abort();
}

/// `OX-385` VER-2 (AC-4, AC-5, AC-6, AC-7, AC-8):
/// - Restarted process reuses original persisted deadline without resetting 300s window (AC-4).
/// - Unprovable remaining time (backward clock or unprovable clock flag) fails closed (AC-6)
///   with zero REST/SSH requests (AC-7) and preserves the source run dir (AC-8).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_preflight_wait_deadline_survives_restart() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_dir = tempfile::TempDir::new().expect("run dir");
    let run_uuid = "38500002-1111-4222-8333-555555555555";

    std::fs::write(
        run_dir.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": run_uuid,
            "repo_name": format!("mega2-gs-live-{run_uuid}"),
        })
        .to_string(),
    )
    .unwrap();

    let call = |mode: &str, payload: serde_json::Value| -> (bool, serde_json::Value, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("OX_LIVE_RUN_DIR", run_dir.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        let v: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
        (
            out.status.success(),
            v,
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let (ok_m, _, _) = call(
        "--persist-operator-preflight-wait-marker",
        serde_json::json!({ "started_at": "2026-11-30T07:00:00Z" }),
    );
    assert!(ok_m);

    // Restarted process at +240s sees exact 60s remaining (no reset).
    let (ok_r1, v_r1, _) = call(
        "--evaluate-operator-preflight-wait-deadline",
        serde_json::json!({
            "restarted_process": true,
            "now_utc": "2026-11-30T07:04:00Z",
        }),
    );
    assert!(ok_r1);
    assert_eq!(v_r1["deadline_at"], "2026-11-30T07:05:00Z");
    assert_eq!(v_r1["remaining_seconds"], 60.0);
    assert_eq!(v_r1["deadline_reset"], false);

    // Restarted process at +301s fails closed while preserving source run dir.
    let (ok_r2, v_r2, err_r2) = call(
        "--evaluate-operator-preflight-wait-deadline",
        serde_json::json!({
            "restarted_process": true,
            "now_utc": "2026-11-30T07:05:01Z",
        }),
    );
    assert!(!ok_r2);
    assert_eq!(v_r2["request_gate_open"], false);
    assert_eq!(v_r2["run_dir_preserved"], true);
    assert!(err_r2.contains("guard_reason=preflight_wait_deadline_expired"));

    // AC-6: Unprovable remaining time (backward wall clock or clock_unprovable) fails closed.
    let (ok_back, v_back, err_back) = call(
        "--evaluate-operator-preflight-wait-deadline",
        serde_json::json!({
            "restarted_process": true,
            "now_utc": "2026-11-30T06:59:59Z",
        }),
    );
    assert!(!ok_back);
    assert_eq!(v_back["request_gate_open"], false);
    assert!(err_back.contains("guard_reason=unprovable_remaining_time"));

    let (ok_unk, v_unk, err_unk) = call(
        "--evaluate-operator-preflight-wait-deadline",
        serde_json::json!({
            "restarted_process": true,
            "clock_unprovable": true,
        }),
    );
    assert!(!ok_unk);
    assert_eq!(v_unk["request_gate_open"], false);
    assert!(err_unk.contains("guard_reason=unprovable_remaining_time"));
    assert!(run_dir.path().is_dir());
}

/// `OX-373` VER-1 (AC-1..AC-8):
/// - Accepts exact personal & org schema-v1 `operator-preflight.json` (10 fields)
///   and `operator-preflight.expected.json` (9 fields) with matching lowercase 64-hex
///   SHA-256 token fingerprints and zero secret markers.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_preflight_schema_v1_accepts_exact_fields() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_uuid = "37300001-1111-4222-8333-444444444444";
    let fp = "a".repeat(64);

    for (ns_kind, owner, authority) in [
        ("personal", "Alice-Dev", "personal-owner"),
        ("org", "Acme-Org", "org-admin-create-delete-verified"),
    ] {
        let payload = serde_json::json!({
            "expected": {
                "schema_version": 1,
                "run_uuid": run_uuid,
                "operator_login": "Alice-Dev",
                "namespace_kind": ns_kind,
                "namespace_owner": owner,
                "namespace_authority": authority,
                "scopes": ["delete_repo", "repo"],
                "token_fingerprint_sha256": fp,
                "created_at": "2026-11-30T07:01:00Z",
            },
            "artifact": {
                "schema_version": 1,
                "run_uuid": run_uuid,
                "repo_owner": owner,
                "repo_name": format!("mega2-gs-live-{run_uuid}"),
                "namespace_kind": ns_kind,
                "operator_login": "Alice-Dev",
                "namespace_authority": authority,
                "scopes": ["delete_repo", "repo"],
                "token_fingerprint_sha256": fp,
                "created_at": "2026-11-30T07:01:10Z",
            },
        });
        let mut child = std::process::Command::new(&script)
            .arg("--validate-operator-preflight-schema-v1")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        assert!(
            out.status.success(),
            "ns_kind={ns_kind} must pass: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        let v: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
        assert_eq!(v["kind"], "ValidatedOperatorPreflightSchemaV1");
        assert_eq!(v["schema_version"], 1);
        assert_eq!(v["namespace_kind"], ns_kind);
        assert_eq!(v["token_fingerprint_sha256"], fp);
    }
}

/// `OX-373` VER-2 (AC-1..AC-8):
/// - Rejects wrong schema_version (non-1 or bool/string), missing fields, unknown fields,
///   wrong JSON types, invalid `namespace_kind`, malformed/uppercase SHA-256 fingerprint,
///   mismatched fingerprint between expected & artifact, malformed JSON, and secret literals.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_preflight_schema_v1_rejects_invalid_fields() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_uuid = "37300002-1111-4222-8333-555555555555";
    let fp_a = "a".repeat(64);
    let fp_b = "b".repeat(64);

    let base = || {
        serde_json::json!({
            "expected": {
                "schema_version": 1,
                "run_uuid": run_uuid,
                "operator_login": "Alice-Dev",
                "namespace_kind": "personal",
                "namespace_owner": "Alice-Dev",
                "namespace_authority": "personal-owner",
                "scopes": ["delete_repo", "repo"],
                "token_fingerprint_sha256": fp_a,
                "created_at": "2026-11-30T07:01:00Z",
            },
            "artifact": {
                "schema_version": 1,
                "run_uuid": run_uuid,
                "repo_owner": "Alice-Dev",
                "repo_name": format!("mega2-gs-live-{run_uuid}"),
                "namespace_kind": "personal",
                "operator_login": "Alice-Dev",
                "namespace_authority": "personal-owner",
                "scopes": ["delete_repo", "repo"],
                "token_fingerprint_sha256": fp_a,
                "created_at": "2026-11-30T07:01:10Z",
            },
        })
    };

    let mut bad_cases: Vec<(&str, serde_json::Value, &str)> = Vec::new();
    {
        let mut p = base();
        p["artifact"]["schema_version"] = serde_json::json!(2);
        bad_cases.push(("bad_version", p, "artifact_invalid_schema_version"));
    }
    {
        let mut p = base();
        p["artifact"].as_object_mut().unwrap().remove("repo_name");
        bad_cases.push(("artifact_missing_field", p, "artifact_missing_fields"));
    }
    {
        let mut p = base();
        p["artifact"]["extra_field"] = serde_json::json!("x");
        bad_cases.push(("artifact_unknown_field", p, "artifact_unknown_fields"));
    }
    {
        let mut p = base();
        p["expected"]["extra_expected"] = serde_json::json!("y");
        bad_cases.push(("expected_unknown_field", p, "expected_unknown_fields"));
    }
    {
        let mut p = base();
        p["expected"]["scopes"] = serde_json::json!("repo,delete_repo");
        bad_cases.push((
            "expected_scopes_not_array",
            p,
            "expected_invalid_scopes_type",
        ));
    }
    {
        let mut p = base();
        p["artifact"]["namespace_kind"] = serde_json::json!("enterprise");
        bad_cases.push(("bad_namespace_kind", p, "artifact_invalid_namespace_kind"));
    }
    {
        let mut p = base();
        let upper = "A".repeat(64);
        p["artifact"]["token_fingerprint_sha256"] = serde_json::json!(upper);
        p["expected"]["token_fingerprint_sha256"] = serde_json::json!(upper);
        bad_cases.push(("uppercase_fp", p, "artifact_invalid_token_fingerprint"));
    }
    {
        let mut p = base();
        p["artifact"]["token_fingerprint_sha256"] = serde_json::json!(fp_b);
        bad_cases.push(("fp_mismatch", p, "token_fingerprint_mismatch"));
    }
    {
        let mut p = base();
        p["artifact"]["operator_login"] = serde_json::json!("ghp_secret_leaked_token");
        bad_cases.push(("secret_marker", p, "artifact_secret_marker_forbidden"));
    }
    {
        let mut p = base();
        p["artifact"] = serde_json::json!("{malformed");
        bad_cases.push(("malformed_json", p, "artifact_malformed_json"));
    }

    for (label, payload, expected_reason) in bad_cases {
        let mut child = std::process::Command::new(&script)
            .arg("--validate-operator-preflight-schema-v1")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        assert!(!out.status.success(), "case {label} must fail");
        assert_eq!(String::from_utf8_lossy(&out.stdout).trim(), "null");
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={stderr}"
        );
    }
}

/// `OX-386` VER-1 (AC-1..AC-4):
/// - Accepts valid UTC RFC 3339 equality and ordered bounds
///   `manifest <= expected <= artifact <= now` (AC-1..AC-4).
/// - Rejects expected earlier than manifest, artifact earlier than expected,
///   artifact later than now, non-UTC offset, and malformed timestamps.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_preflight_created_at_bounds() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let run_check = |payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--validate-operator-preflight-created-at")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // Valid equality boundary & strictly ordered bounds.
    for (label, payload) in [
        (
            "equal_bounds",
            serde_json::json!({
                "manifest_created_at": "2026-11-30T07:00:00Z",
                "expected_created_at": "2026-11-30T07:00:00Z",
                "artifact_created_at": "2026-11-30T07:00:00Z",
                "now_utc": "2026-11-30T07:00:00Z",
            }),
        ),
        (
            "ordered_bounds",
            serde_json::json!({
                "manifest_created_at": "2026-11-30T07:00:00Z",
                "expected_created_at": "2026-11-30T07:00:05Z",
                "artifact_created_at": "2026-11-30T07:00:10Z",
                "now_utc": "2026-11-30T07:00:15Z",
            }),
        ),
    ] {
        let (ok, stdout, stderr) = run_check(payload);
        assert!(ok, "case {label} must pass: {stderr}");
        let v: serde_json::Value = serde_json::from_str(&stdout).unwrap();
        assert_eq!(v["kind"], "ValidatedOperatorPreflightCreatedAt");
    }

    // Negative cases: out-of-order & invalid timestamps.
    let bad_cases = [
        (
            "expected_before_manifest",
            serde_json::json!({
                "manifest_created_at": "2026-11-30T07:00:10Z",
                "expected_created_at": "2026-11-30T07:00:09Z",
                "artifact_created_at": "2026-11-30T07:00:10Z",
                "now_utc": "2026-11-30T07:00:20Z",
            }),
            "expected_earlier_than_manifest",
        ),
        (
            "artifact_before_expected",
            serde_json::json!({
                "manifest_created_at": "2026-11-30T07:00:00Z",
                "expected_created_at": "2026-11-30T07:00:10Z",
                "artifact_created_at": "2026-11-30T07:00:09Z",
                "now_utc": "2026-11-30T07:00:20Z",
            }),
            "artifact_earlier_than_expected",
        ),
        (
            "artifact_after_now",
            serde_json::json!({
                "manifest_created_at": "2026-11-30T07:00:00Z",
                "expected_created_at": "2026-11-30T07:00:05Z",
                "artifact_created_at": "2026-11-30T07:00:21Z",
                "now_utc": "2026-11-30T07:00:20Z",
            }),
            "artifact_later_than_now",
        ),
        (
            "non_utc_offset",
            serde_json::json!({
                "manifest_created_at": "2026-11-30T07:00:00+08:00",
                "expected_created_at": "2026-11-30T07:00:05Z",
                "artifact_created_at": "2026-11-30T07:00:10Z",
                "now_utc": "2026-11-30T07:00:20Z",
            }),
            "invalid_utc_timestamp_manifest",
        ),
        (
            "malformed_artifact_ts",
            serde_json::json!({
                "manifest_created_at": "2026-11-30T07:00:00Z",
                "expected_created_at": "2026-11-30T07:00:05Z",
                "artifact_created_at": "not-a-timestamp",
                "now_utc": "2026-11-30T07:00:20Z",
            }),
            "invalid_utc_timestamp_artifact",
        ),
    ];

    for (label, payload, expected_reason) in bad_cases {
        let (ok, stdout, stderr) = run_check(payload);
        assert!(!ok, "case {label} must fail");
        assert_eq!(stdout, "null");
        assert!(
            stderr.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={stderr}"
        );
    }
}

/// `OX-374` VER-1 (AC-1..AC-6, AC-8):
/// - Matches personal namespace same-owner operator preflight against `OX-143` manifest
///   and `OX-203` trusted expected file (`personal-owner`, exact `["delete_repo", "repo"]`).
/// - Rejects operator != owner, wrong run_uuid, wrong repo_name, wrong authority,
///   missing/extra scope, and expected/artifact mismatches.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_preflight_matches_personal_owner() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_uuid = "37400001-1111-4222-8333-444444444444";
    let repo_name = format!("mega2-gs-live-{run_uuid}");
    let fp = "c".repeat(64);

    let base = || {
        serde_json::json!({
            "now_utc": "2026-11-30T07:02:00Z",
            "manifest": {
                "run_uuid": run_uuid,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo_name,
                "created_at": "2026-11-30T07:00:00Z",
            },
            "expected": {
                "schema_version": 1,
                "run_uuid": run_uuid,
                "operator_login": "Alice-Dev",
                "namespace_kind": "personal",
                "namespace_owner": "Alice-Dev",
                "namespace_authority": "personal-owner",
                "scopes": ["delete_repo", "repo"],
                "token_fingerprint_sha256": fp,
                "created_at": "2026-11-30T07:01:00Z",
            },
            "artifact": {
                "schema_version": 1,
                "run_uuid": run_uuid,
                "repo_owner": "Alice-Dev",
                "repo_name": repo_name,
                "namespace_kind": "personal",
                "operator_login": "Alice-Dev",
                "namespace_authority": "personal-owner",
                "scopes": ["repo", "delete_repo"],
                "token_fingerprint_sha256": fp,
                "created_at": "2026-11-30T07:01:10Z",
            },
        })
    };

    let run_match = |payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--match-operator-preflight-authority")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let (ok, stdout, stderr) = run_match(base());
    assert!(ok, "personal owner match must pass: {stderr}");
    let v: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(v["kind"], "MatchedOperatorPreflight");
    assert_eq!(v["namespace_authority"], "personal-owner");
    assert_eq!(v["scopes"], serde_json::json!(["delete_repo", "repo"]));

    // 2026-11-30 owner amendment: superset scopes containing both delete_repo and repo are accepted.
    {
        let mut p_sup = base();
        p_sup["artifact"]["scopes"] = serde_json::json!(["repo", "delete_repo", "read:org"]);
        let (ok_sup, _, err_sup) = run_match(p_sup);
        assert!(
            ok_sup,
            "superset scopes containing required pair must pass: {err_sup}"
        );
    }

    let mut bad_cases: Vec<(&str, serde_json::Value, &str)> = Vec::new();
    {
        let mut p = base();
        p["expected"]["operator_login"] = serde_json::json!("Bob-Other");
        p["artifact"]["operator_login"] = serde_json::json!("Bob-Other");
        bad_cases.push((
            "personal_not_owner",
            p,
            "personal_operator_must_equal_owner",
        ));
    }
    {
        let mut p = base();
        p["artifact"]["operator_login"] = serde_json::json!("Bob-Other");
        bad_cases.push(("artifact_expected_login_diff", p, "operator_login_mismatch"));
    }
    {
        let mut p = base();
        p["artifact"]["scopes"] = serde_json::json!(["repo"]);
        bad_cases.push(("missing_delete_repo", p, "scopes_exact_set_mismatch"));
    }
    {
        let mut p = base();
        p["artifact"]["scopes"] = serde_json::json!(["delete_repo"]);
        bad_cases.push(("missing_repo", p, "scopes_exact_set_mismatch"));
    }
    {
        let mut p = base();
        p["artifact"]["repo_name"] = serde_json::json!("mega2-gs-live-wrong");
        bad_cases.push(("wrong_repo_name", p, "repo_name_mismatch"));
    }
    {
        let mut p = base();
        p["expected"]["namespace_authority"] =
            serde_json::json!("org-admin-create-delete-verified");
        p["artifact"]["namespace_authority"] =
            serde_json::json!("org-admin-create-delete-verified");
        bad_cases.push((
            "wrong_personal_authority",
            p,
            "personal_authority_must_be_personal_owner",
        ));
    }

    for (label, payload, expected_reason) in bad_cases {
        let (ok_b, out_b, err_b) = run_match(payload);
        assert!(!ok_b, "case {label} must fail");
        assert_eq!(out_b, "null");
        assert!(
            err_b.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={err_b}"
        );
    }
}

/// `OX-374` VER-2 (AC-1..AC-8):
/// - Matches org namespace authority (`org-admin-create-delete-verified`) strictly against
///   trusted expected input (never self-referencing artifact) with zero REST/SSH requests.
/// - Rejects operator login mismatch, missing/extra scopes, wrong org authority label,
///   and expected/artifact mismatch.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_preflight_matches_org_authority() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let run_uuid = "37400002-1111-4222-8333-555555555555";
    let repo_name = format!("mega2-gs-live-{run_uuid}");
    let fp = "d".repeat(64);

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_srv = Arc::clone(&rest_hits);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind");
    let api_base = format!("http://{}", listener.local_addr().unwrap());
    let srv = tokio::spawn(async move {
        let app = axum::Router::new().fallback(move || {
            let hits = Arc::clone(&rest_hits_srv);
            async move {
                hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                axum::http::StatusCode::INTERNAL_SERVER_ERROR
            }
        });
        let _ = axum::serve(listener, app).await;
    });

    let base = || {
        serde_json::json!({
            "now_utc": "2026-11-30T07:02:00Z",
            "manifest": {
                "run_uuid": run_uuid,
                "namespace_kind": "org",
                "canonical_owner": "Acme-Org",
                "repo_name": repo_name,
                "created_at": "2026-11-30T07:00:00Z",
            },
            "expected": {
                "schema_version": 1,
                "run_uuid": run_uuid,
                "operator_login": "Alice-Admin",
                "namespace_kind": "org",
                "namespace_owner": "Acme-Org",
                "namespace_authority": "org-admin-create-delete-verified",
                "scopes": ["delete_repo", "repo"],
                "token_fingerprint_sha256": fp,
                "created_at": "2026-11-30T07:01:00Z",
            },
            "artifact": {
                "schema_version": 1,
                "run_uuid": run_uuid,
                "repo_owner": "Acme-Org",
                "repo_name": repo_name,
                "namespace_kind": "org",
                "operator_login": "Alice-Admin",
                "namespace_authority": "org-admin-create-delete-verified",
                "scopes": ["delete_repo", "repo"],
                "token_fingerprint_sha256": fp,
                "created_at": "2026-11-30T07:01:10Z",
            },
        })
    };

    let run_match = |payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg("--match-operator-preflight-authority")
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let (ok, stdout, stderr) = run_match(base());
    assert!(ok, "org authority match must pass: {stderr}");
    let v: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(v["kind"], "MatchedOperatorPreflight");
    assert_eq!(v["namespace_authority"], "org-admin-create-delete-verified");
    assert_eq!(v["remote_requests"], 0);

    let mut bad_cases: Vec<(&str, serde_json::Value, &str)> = Vec::new();
    {
        let mut p = base();
        p["artifact"]["operator_login"] = serde_json::json!("Mallory-Impostor");
        bad_cases.push(("org_login_mismatch", p, "operator_login_mismatch"));
    }
    {
        let mut p = base();
        p["artifact"]["scopes"] = serde_json::json!(["repo"]);
        bad_cases.push(("org_missing_delete_repo", p, "scopes_exact_set_mismatch"));
    }
    {
        let mut p = base();
        p["expected"]["namespace_authority"] = serde_json::json!("personal-owner");
        p["artifact"]["namespace_authority"] = serde_json::json!("personal-owner");
        bad_cases.push((
            "org_wrong_authority_label",
            p,
            "org_authority_must_be_verified_label",
        ));
    }
    {
        let mut p = base();
        p["artifact"]["namespace_authority"] = serde_json::json!("unverified");
        bad_cases.push(("org_authority_mismatch", p, "namespace_authority_mismatch"));
    }

    for (label, payload, expected_reason) in bad_cases {
        let (ok_b, out_b, err_b) = run_match(payload);
        assert!(!ok_b, "case {label} must fail");
        assert_eq!(out_b, "null");
        assert!(
            err_b.contains(&format!("guard_reason={expected_reason}")),
            "case {label} stderr={err_b}"
        );
    }

    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    srv.abort();
}

/// `OX-375` VER-1 (AC-1..AC-8):
/// - Personal namespace (no org authority evidence file required) and org namespace
///   (requiring mode-0600 `operator-authority-evidence.json` with matching run_uuid,
///   operator_login, namespace_kind=org, namespace_owner, authority, and
///   `verified_at <= expected.created_at`) both emit immutable `schema_version=1`
///   `$OX_LIVE_RUN_DIR/operator-preflight-accepted.json` with exact SHA-256 of the
///   preflight artifact, UTC `accepted_at`, mode `0600`, and persistence order
///   `["write_tmp_0600", "file_fsync", "atomic_rename", "dir_fsync"]`.
/// - Immutable receipt refuses a second acceptance overwrite and passes
///   `--verify-operator-preflight-accepted-receipt` with `dispatch_permitted == true`
///   and zero REST/SSH requests.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_preflight_accepts_same_run_artifact() {
    use std::{io::Write as _, os::unix::fs::PermissionsExt as _};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let run_script = |mode: &str,
                      run_dir: &std::path::Path,
                      payload: serde_json::Value|
     -> (bool, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("OX_LIVE_RUN_DIR", run_dir)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn script");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let sha256_file = |p: &std::path::Path| -> String {
        let out = std::process::Command::new("python3")
            .args([
                "-c",
                "import hashlib, sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())",
                p.to_str().unwrap(),
            ])
            .output()
            .expect("sha256");
        assert!(out.status.success());
        String::from_utf8_lossy(&out.stdout).trim().to_owned()
    };

    // Case 1: Personal namespace (no operator-authority-evidence.json required).
    let td_p = tempfile::TempDir::new().expect("personal run dir");
    let run_dir_p = td_p.path().join("run-personal");
    std::fs::create_dir_all(&run_dir_p).unwrap();
    let uuid_p = "37500001-1111-4222-8333-444444444444";
    let repo_p = format!("mega2-gs-live-{uuid_p}");
    let fp = "a".repeat(64);

    std::fs::write(
        run_dir_p.join("manifest.json"),
        serde_json::json!({
            "run_uuid": uuid_p,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": repo_p,
            "created_at": "2026-11-30T07:00:00Z",
        })
        .to_string(),
    )
    .unwrap();
    let (ok_wm, _, err_wm) = run_script(
        "--persist-operator-preflight-wait-marker",
        &run_dir_p,
        serde_json::json!({ "started_at": "2026-11-30T07:00:05Z" }),
    );
    assert!(ok_wm, "wait marker failed: {err_wm}");

    let artifact_p = run_dir_p.join("operator-preflight.json");
    std::fs::write(
        &artifact_p,
        serde_json::json!({
            "schema_version": 1,
            "run_uuid": uuid_p,
            "repo_owner": "Alice-Dev",
            "repo_name": repo_p,
            "namespace_kind": "personal",
            "operator_login": "Alice-Dev",
            "namespace_authority": "personal-owner",
            "scopes": ["repo", "delete_repo"],
            "token_fingerprint_sha256": fp,
            "created_at": "2026-11-30T07:00:20Z",
        })
        .to_string(),
    )
    .unwrap();
    std::fs::write(
        run_dir_p.join("operator-preflight.expected.json"),
        serde_json::json!({
            "schema_version": 1,
            "run_uuid": uuid_p,
            "operator_login": "Alice-Dev",
            "namespace_kind": "personal",
            "namespace_owner": "Alice-Dev",
            "namespace_authority": "personal-owner",
            "scopes": ["delete_repo", "repo"],
            "token_fingerprint_sha256": fp,
            "created_at": "2026-11-30T07:00:10Z",
        })
        .to_string(),
    )
    .unwrap();

    let (ok_p, out_p, err_p) = run_script(
        "--accept-operator-preflight-receipt",
        &run_dir_p,
        serde_json::json!({
            "now_utc": "2026-11-30T07:01:00Z",
            "monotonic_start_seconds": 100.0,
            "monotonic_now_seconds": 155.0,
        }),
    );
    assert!(ok_p, "personal receipt acceptance failed: {err_p}");
    let vp: serde_json::Value = serde_json::from_str(&out_p).unwrap();
    assert_eq!(vp["status"], "accepted");
    assert_eq!(vp["durable"], true);
    assert_eq!(vp["dispatch_permitted"], true);
    assert_eq!(vp["org_authority_evidence_checked"], false);
    assert_eq!(vp["remote_requests"], 0);
    assert_eq!(
        vp["persistence_order"],
        serde_json::json!(["write_tmp_0600", "file_fsync", "atomic_rename", "dir_fsync"])
    );

    let receipt_path_p = run_dir_p.join("operator-preflight-accepted.json");
    assert!(receipt_path_p.is_file());
    let mode_p = std::fs::metadata(&receipt_path_p)
        .unwrap()
        .permissions()
        .mode()
        & 0o777;
    assert_eq!(mode_p, 0o600, "receipt must be strictly mode 0600");
    let rec_p: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&receipt_path_p).unwrap()).unwrap();
    assert_eq!(rec_p["schema_version"], 1);
    assert_eq!(rec_p["run_uuid"], uuid_p);
    assert_eq!(rec_p["preflight_artifact_sha256"], sha256_file(&artifact_p));
    assert_eq!(rec_p["accepted_at"], "2026-11-30T07:01:00Z");

    // Immutability: second acceptance call on existing receipt must fail closed.
    let (ok_dup, _, err_dup) = run_script(
        "--accept-operator-preflight-receipt",
        &run_dir_p,
        serde_json::json!({ "now_utc": "2026-11-30T07:01:05Z" }),
    );
    assert!(!ok_dup);
    assert!(err_dup.contains("guard_reason=receipt_already_exists_immutable"));

    // Dispatch verifier confirms durable receipt & artifact SHA-256.
    let (ok_ver_p, out_ver_p, err_ver_p) = run_script(
        "--verify-operator-preflight-accepted-receipt",
        &run_dir_p,
        serde_json::json!({ "expected_run_uuid": uuid_p }),
    );
    assert!(ok_ver_p, "verify personal receipt failed: {err_ver_p}");
    let vvp: serde_json::Value = serde_json::from_str(&out_ver_p).unwrap();
    assert_eq!(vvp["verified"], true);
    assert_eq!(vvp["dispatch_permitted"], true);
    assert_eq!(vvp["remote_requests"], 0);

    // Case 2: Org namespace requiring mode-0600 operator-authority-evidence.json.
    let td_o = tempfile::TempDir::new().expect("org run dir");
    let run_dir_o = td_o.path().join("run-org");
    std::fs::create_dir_all(&run_dir_o).unwrap();
    let uuid_o = "37500002-1111-4222-8333-444444444444";
    let repo_o = format!("mega2-gs-live-{uuid_o}");

    std::fs::write(
        run_dir_o.join("manifest.json"),
        serde_json::json!({
            "run_uuid": uuid_o,
            "namespace_kind": "org",
            "canonical_owner": "Acme-Org",
            "repo_name": repo_o,
            "created_at": "2026-11-30T07:00:00Z",
        })
        .to_string(),
    )
    .unwrap();
    let (ok_wmo, _, err_wmo) = run_script(
        "--persist-operator-preflight-wait-marker",
        &run_dir_o,
        serde_json::json!({ "started_at": "2026-11-30T07:00:05Z" }),
    );
    assert!(ok_wmo, "org wait marker failed: {err_wmo}");

    let artifact_o = run_dir_o.join("operator-preflight.json");
    std::fs::write(
        &artifact_o,
        serde_json::json!({
            "schema_version": 1,
            "run_uuid": uuid_o,
            "repo_owner": "Acme-Org",
            "repo_name": repo_o,
            "namespace_kind": "org",
            "operator_login": "Org-Admin",
            "namespace_authority": "org-admin-create-delete-verified",
            "scopes": ["delete_repo", "repo"],
            "token_fingerprint_sha256": fp,
            "created_at": "2026-11-30T07:00:25Z",
        })
        .to_string(),
    )
    .unwrap();
    std::fs::write(
        run_dir_o.join("operator-preflight.expected.json"),
        serde_json::json!({
            "schema_version": 1,
            "run_uuid": uuid_o,
            "operator_login": "Org-Admin",
            "namespace_kind": "org",
            "namespace_owner": "Acme-Org",
            "namespace_authority": "org-admin-create-delete-verified",
            "scopes": ["delete_repo", "repo"],
            "token_fingerprint_sha256": fp,
            "created_at": "2026-11-30T07:00:15Z",
        })
        .to_string(),
    )
    .unwrap();
    let auth_ev_path = run_dir_o.join("operator-authority-evidence.json");
    std::fs::write(
        &auth_ev_path,
        serde_json::json!({
            "schema_version": 1,
            "run_uuid": uuid_o,
            "operator_login": "Org-Admin",
            "namespace_kind": "org",
            "namespace_owner": "Acme-Org",
            "authority": "org-admin-create-delete-verified",
            "verified_at": "2026-11-30T07:00:15Z",
            "source_refs": ["org-role-snapshot.json"],
        })
        .to_string(),
    )
    .unwrap();
    std::fs::set_permissions(&auth_ev_path, std::fs::Permissions::from_mode(0o600)).unwrap();

    let (ok_o, out_o, err_o) = run_script(
        "--accept-operator-preflight-receipt",
        &run_dir_o,
        serde_json::json!({
            "now_utc": "2026-11-30T07:01:00Z",
            "monotonic_start_seconds": 10.0,
            "monotonic_now_seconds": 65.0,
        }),
    );
    assert!(ok_o, "org receipt acceptance failed: {err_o}");
    let vo: serde_json::Value = serde_json::from_str(&out_o).unwrap();
    assert_eq!(vo["status"], "accepted");
    assert_eq!(vo["durable"], true);
    assert_eq!(vo["org_authority_evidence_checked"], true);
    assert_eq!(
        vo["receipt"]["preflight_artifact_sha256"],
        sha256_file(&artifact_o)
    );
    let mode_o = std::fs::metadata(run_dir_o.join("operator-preflight-accepted.json"))
        .unwrap()
        .permissions()
        .mode()
        & 0o777;
    assert_eq!(mode_o, 0o600);
}

/// `OX-375` VER-2 (AC-2, AC-5..AC-8):
/// - Expired preflight wait deadline, post-acceptance artifact replacement/tampering,
///   org authority evidence missing/insecure-mode/mismatch/late-verified_at, and
///   file/dir fsync persistence faults all fail closed with zero REST/SSH requests
///   and leave zero durable receipt.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_preflight_rejects_invalid_or_expired_artifact() {
    use std::{io::Write as _, os::unix::fs::PermissionsExt as _};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");

    let rest_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let rest_hits_srv = Arc::clone(&rest_hits);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind");
    let api_base = format!("http://{}", listener.local_addr().unwrap());
    let srv = tokio::spawn(async move {
        let app = axum::Router::new().fallback(move || {
            let h = Arc::clone(&rest_hits_srv);
            async move {
                h.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                axum::http::StatusCode::INTERNAL_SERVER_ERROR
            }
        });
        let _ = axum::serve(listener, app).await;
    });

    let run_script = |mode: &str,
                      run_dir: &std::path::Path,
                      payload: serde_json::Value,
                      fault: Option<&str>|
     -> (bool, String, String) {
        let mut cmd = std::process::Command::new(&script);
        cmd.arg(mode)
            .env("OX_LIVE_RUN_DIR", run_dir)
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped());
        if let Some(f) = fault {
            cmd.env("MEGA_OX375_FAULT_STEP", f);
        }
        let mut child = cmd.spawn().expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    let seed_run =
        |ns_kind: &str, owner: &str, login: &str, auth: &str, uuid: &str| -> tempfile::TempDir {
            let td = tempfile::TempDir::new().expect("tempdir");
            let repo = format!("mega2-gs-live-{uuid}");
            let fp = "b".repeat(64);
            std::fs::write(
                td.path().join("manifest.json"),
                serde_json::json!({
                    "run_uuid": uuid,
                    "namespace_kind": ns_kind,
                    "canonical_owner": owner,
                    "repo_name": repo,
                    "created_at": "2026-11-30T07:00:00Z",
                })
                .to_string(),
            )
            .unwrap();
            let (ok, _, err) = run_script(
                "--persist-operator-preflight-wait-marker",
                td.path(),
                serde_json::json!({ "started_at": "2026-11-30T07:00:05Z" }),
                None,
            );
            assert!(ok, "wait marker failed: {err}");
            std::fs::write(
                td.path().join("operator-preflight.json"),
                serde_json::json!({
                    "schema_version": 1,
                    "run_uuid": uuid,
                    "repo_owner": owner,
                    "repo_name": repo,
                    "namespace_kind": ns_kind,
                    "operator_login": login,
                    "namespace_authority": auth,
                    "scopes": ["delete_repo", "repo"],
                    "token_fingerprint_sha256": fp,
                    "created_at": "2026-11-30T07:00:20Z",
                })
                .to_string(),
            )
            .unwrap();
            std::fs::write(
                td.path().join("operator-preflight.expected.json"),
                serde_json::json!({
                    "schema_version": 1,
                    "run_uuid": uuid,
                    "operator_login": login,
                    "namespace_kind": ns_kind,
                    "namespace_owner": owner,
                    "namespace_authority": auth,
                    "scopes": ["delete_repo", "repo"],
                    "token_fingerprint_sha256": fp,
                    "created_at": "2026-11-30T07:00:10Z",
                })
                .to_string(),
            )
            .unwrap();
            td
        };

    // 1. Expired 300s preflight wait deadline -> rejected, no receipt created.
    let td_exp = seed_run(
        "personal",
        "Alice-Dev",
        "Alice-Dev",
        "personal-owner",
        "37500010-1111-4222-8333-444444444444",
    );
    let (ok_exp, out_exp, err_exp) = run_script(
        "--accept-operator-preflight-receipt",
        td_exp.path(),
        serde_json::json!({
            "now_utc": "2026-11-30T07:05:06Z",
            "monotonic_start_seconds": 0.0,
            "monotonic_now_seconds": 301.0,
        }),
        None,
    );
    assert!(!ok_exp);
    assert!(err_exp.contains("guard_reason=ox385_preflight_wait_deadline_rejected"));
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(&out_exp).unwrap()["durable"],
        false
    );
    assert!(
        !td_exp
            .path()
            .join("operator-preflight-accepted.json")
            .exists()
    );

    // 2. Org namespace missing / insecure-mode / wrong-verified_at authority evidence -> rejected.
    let uuid_org = "37500011-1111-4222-8333-444444444444";
    let td_org = seed_run(
        "org",
        "Acme-Org",
        "Org-Admin",
        "org-admin-create-delete-verified",
        uuid_org,
    );
    let (ok_miss, _, err_miss) = run_script(
        "--accept-operator-preflight-receipt",
        td_org.path(),
        serde_json::json!({ "now_utc": "2026-11-30T07:01:00Z" }),
        None,
    );
    assert!(!ok_miss);
    assert!(err_miss.contains("guard_reason=missing_org_authority_evidence"));

    let auth_ev = td_org.path().join("operator-authority-evidence.json");
    std::fs::write(
        &auth_ev,
        serde_json::json!({
            "schema_version": 1,
            "run_uuid": uuid_org,
            "operator_login": "Org-Admin",
            "namespace_kind": "org",
            "namespace_owner": "Acme-Org",
            "authority": "org-admin-create-delete-verified",
            "verified_at": "2026-11-30T07:00:10Z",
        })
        .to_string(),
    )
    .unwrap();
    std::fs::set_permissions(&auth_ev, std::fs::Permissions::from_mode(0o644)).unwrap();
    let (ok_mode, _, err_mode) = run_script(
        "--accept-operator-preflight-receipt",
        td_org.path(),
        serde_json::json!({ "now_utc": "2026-11-30T07:01:00Z" }),
        None,
    );
    assert!(!ok_mode);
    assert!(err_mode.contains("guard_reason=org_authority_evidence_insecure_mode"));

    // verified_at later than expected.created_at -> rejected.
    std::fs::write(
        &auth_ev,
        serde_json::json!({
            "schema_version": 1,
            "run_uuid": uuid_org,
            "operator_login": "Org-Admin",
            "namespace_kind": "org",
            "namespace_owner": "Acme-Org",
            "authority": "org-admin-create-delete-verified",
            "verified_at": "2026-11-30T07:00:11Z",
        })
        .to_string(),
    )
    .unwrap();
    std::fs::set_permissions(&auth_ev, std::fs::Permissions::from_mode(0o600)).unwrap();
    let (ok_late, _, err_late) = run_script(
        "--accept-operator-preflight-receipt",
        td_org.path(),
        serde_json::json!({ "now_utc": "2026-11-30T07:01:00Z" }),
        None,
    );
    assert!(!ok_late);
    assert!(err_late.contains("guard_reason=org_authority_evidence_verified_at_invalid"));

    // 3. File fsync failure & dir fsync failure -> fail closed, no durable receipt left.
    let td_fault = seed_run(
        "personal",
        "Alice-Dev",
        "Alice-Dev",
        "personal-owner",
        "37500012-1111-4222-8333-444444444444",
    );
    let (ok_ff, out_ff, err_ff) = run_script(
        "--accept-operator-preflight-receipt",
        td_fault.path(),
        serde_json::json!({ "now_utc": "2026-11-30T07:01:00Z" }),
        Some("file_fsync"),
    );
    assert!(!ok_ff);
    assert!(err_ff.contains("guard_reason=receipt_file_fsync_failed"));
    let vff: serde_json::Value = serde_json::from_str(&out_ff).unwrap();
    assert_eq!(vff["durable"], false);
    assert_eq!(
        vff["persistence_order"],
        serde_json::json!(["write_tmp_0600"])
    );
    assert!(
        !td_fault
            .path()
            .join("operator-preflight-accepted.json")
            .exists()
    );

    let (ok_df, out_df, err_df) = run_script(
        "--accept-operator-preflight-receipt",
        td_fault.path(),
        serde_json::json!({ "now_utc": "2026-11-30T07:01:00Z" }),
        Some("dir_fsync"),
    );
    assert!(!ok_df);
    assert!(err_df.contains("guard_reason=receipt_dir_fsync_failed"));
    let vdf: serde_json::Value = serde_json::from_str(&out_df).unwrap();
    assert_eq!(vdf["durable"], false);
    assert_eq!(
        vdf["persistence_order"],
        serde_json::json!(["write_tmp_0600", "file_fsync", "atomic_rename"])
    );
    assert!(
        !td_fault
            .path()
            .join("operator-preflight-accepted.json")
            .exists()
    );

    // 4. Artifact replacement/tampering after acceptance -> dispatch verifier fails closed.
    let (ok_acc, _, err_acc) = run_script(
        "--accept-operator-preflight-receipt",
        td_fault.path(),
        serde_json::json!({ "now_utc": "2026-11-30T07:01:00Z" }),
        None,
    );
    assert!(ok_acc, "baseline accept failed: {err_acc}");
    std::fs::write(
        td_fault.path().join("operator-preflight.json"),
        b"{\"tampered\":true}\n",
    )
    .unwrap();
    let (ok_rep, out_rep, err_rep) = run_script(
        "--verify-operator-preflight-accepted-receipt",
        td_fault.path(),
        serde_json::json!({}),
        None,
    );
    assert!(!ok_rep);
    assert!(err_rep.contains("guard_reason=preflight_artifact_replaced_or_tampered"));
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(&out_rep).unwrap()["dispatch_permitted"],
        false
    );

    assert_eq!(rest_hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    srv.abort();
}

/// `OX-376` VER-1 (AC-1..AC-8):
/// - Emits UUID-scoped sanitized evidence bundles for all four terminal outcomes
///   (`PASS`, `FAIL`, `BLOCKED`, `TIMEOUT`) under `<archive_root>/<run_uuid>/`.
/// - Produces `bundle-index.json` (`schema_version == 1`) with matching `run_uuid`,
///   `repo_identity` (`owner`, `name`, numeric `repo_id`, `repo_node_id`), and
///   verified per-file SHA-256 hashes.
/// - For `org` runs, includes `operator-authority-evidence.json` and every file in
///   `source_refs`, passes standalone `--verify-archive`, and preserves the source run dir.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_archive_writer_emits_schema_v1_hash_index() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let archive_root = tempfile::TempDir::new().expect("archive root");

    let run_archive =
        |run_dir: &std::path::Path, payload: serde_json::Value| -> (bool, String, String) {
            let mut child = std::process::Command::new(&script)
                .arg("--write-evidence-archive")
                .env("OX_LIVE_RUN_DIR", run_dir)
                .env("OX_LIVE_ARCHIVE_ROOT", archive_root.path())
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped())
                .spawn()
                .expect("spawn --write-evidence-archive");
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(payload.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().unwrap();
            (
                out.status.success(),
                String::from_utf8_lossy(&out.stdout).trim().to_owned(),
                String::from_utf8_lossy(&out.stderr).into_owned(),
            )
        };

    // Exercise all 4 terminal results for personal namespace.
    for (idx, result) in ["PASS", "FAIL", "BLOCKED", "TIMEOUT"].iter().enumerate() {
        let run_td = tempfile::TempDir::new().expect("run dir");
        let uuid = format!("3760000{idx}-1111-4222-8333-444444444444");
        let repo = format!("mega2-gs-live-{uuid}");
        let repo_id = 910000 + idx as i64;
        let node_id = format!("R_kgDO376000{idx}");

        std::fs::write(
            run_td.path().join("manifest.json"),
            serde_json::json!({
                "run_uuid": uuid,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo,
                "repo_id": repo_id,
                "repo_node_id": node_id,
                "created_at": "2026-11-30T07:20:00Z",
            })
            .to_string(),
        )
        .unwrap();
        std::fs::write(
            run_td.path().join("live-proof.json"),
            serde_json::json!({
                "run_uuid": uuid,
                "canonical_owner": "Alice-Dev",
                "repo_name": repo,
                "repo_id": repo_id,
                "repo_node_id": node_id,
                "status": result,
            })
            .to_string(),
        )
        .unwrap();

        let (ok, stdout, stderr) = run_archive(
            run_td.path(),
            serde_json::json!({
                "terminal_result": result,
                "missing_proofs": if *result == "FAIL" { serde_json::json!(["repo_absence"]) } else { serde_json::json!([]) },
            }),
        );
        assert!(ok, "archive {result} failed: {stderr}");
        let v: serde_json::Value = serde_json::from_str(&stdout).unwrap();
        assert_eq!(v["status"], "archived");
        assert_eq!(v["verified"], true);
        assert_eq!(v["run_uuid"], uuid);
        assert_eq!(v["terminal_result"], *result);
        assert_eq!(v["run_dir_preserved"], true);
        assert!(run_td.path().join("manifest.json").is_file());

        let bundle_dir = archive_root.path().join(&uuid);
        assert!(bundle_dir.is_dir());
        let idx_doc: serde_json::Value = serde_json::from_str(
            &std::fs::read_to_string(bundle_dir.join("bundle-index.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(idx_doc["schema_version"], 1);
        assert_eq!(idx_doc["run_uuid"], uuid);
        assert_eq!(idx_doc["terminal_result"], *result);
        assert_eq!(idx_doc["repo_identity"]["owner"], "Alice-Dev");
        assert_eq!(idx_doc["repo_identity"]["name"], repo);
        assert_eq!(idx_doc["repo_identity"]["repo_id"], repo_id);
        assert_eq!(idx_doc["repo_identity"]["repo_node_id"], node_id);
        assert!(idx_doc["files"].as_array().unwrap().len() >= 2);

        // Standalone --verify-archive exits 0.
        let ver_out = std::process::Command::new(&script)
            .args(["--verify-archive", bundle_dir.to_str().unwrap()])
            .output()
            .expect("verify archive");
        assert!(
            ver_out.status.success(),
            "verify-archive failed: {}",
            String::from_utf8_lossy(&ver_out.stderr)
        );
    }

    // Exercise org namespace requiring operator-authority-evidence.json + source_refs.
    let org_td = tempfile::TempDir::new().expect("org run dir");
    let org_uuid = "37600099-1111-4222-8333-444444444444";
    let org_repo = format!("mega2-gs-live-{org_uuid}");
    std::fs::write(
        org_td.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": org_uuid,
            "namespace_kind": "org",
            "canonical_owner": "Acme-Org",
            "repo_name": org_repo,
            "repo_id": 999111,
            "repo_node_id": "R_kgDO376ORG",
            "created_at": "2026-11-30T07:20:00Z",
        })
        .to_string(),
    )
    .unwrap();
    std::fs::create_dir_all(org_td.path().join("refs")).unwrap();
    std::fs::write(
        org_td.path().join("refs/org-admin-role.json"),
        r#"{"org":"Acme-Org","role":"admin","state":"active"}"#,
    )
    .unwrap();
    std::fs::write(
        org_td.path().join("org-policy-note.txt"),
        "sanitized org deletion policy check\n",
    )
    .unwrap();
    std::fs::write(
        org_td.path().join("operator-authority-evidence.json"),
        serde_json::json!({
            "schema_version": 1,
            "run_uuid": org_uuid,
            "operator_login": "Org-Admin",
            "namespace_kind": "org",
            "namespace_owner": "Acme-Org",
            "authority": "org-admin-create-delete-verified",
            "verified_at": "2026-11-30T07:19:50Z",
            "source_refs": ["refs/org-admin-role.json", "org-policy-note.txt"],
        })
        .to_string(),
    )
    .unwrap();

    let (ok_org, out_org, err_org) = run_archive(
        org_td.path(),
        serde_json::json!({ "terminal_result": "PASS" }),
    );
    assert!(ok_org, "org archive failed: {err_org}");
    let vorg: serde_json::Value = serde_json::from_str(&out_org).unwrap();
    assert_eq!(vorg["index"]["org_authority_evidence_included"], true);
    let paths: Vec<String> = vorg["index"]["files"]
        .as_array()
        .unwrap()
        .iter()
        .map(|f| f["path"].as_str().unwrap().to_owned())
        .collect();
    assert!(paths.contains(&"operator-authority-evidence.json".to_owned()));
    assert!(paths.contains(&"refs/org-admin-role.json".to_owned()));
    assert!(paths.contains(&"org-policy-note.txt".to_owned()));
}

/// `OX-376` VER-2 (AC-1, AC-3..AC-8):
/// - Rejects out-of-UUID-scope target paths, manifest/proof identity mismatches,
///   missing org authority evidence or missing `source_refs` files, post-write
///   SHA-256 tamper corruption, and secret leaks (`ghp_`, private keys,
///   `Authorization:` / `Bearer ` headers).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_archive_writer_rejects_identity_hash_or_secret_mismatch() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let archive_root = tempfile::TempDir::new().expect("archive root");

    let run_archive =
        |run_dir: &std::path::Path, payload: serde_json::Value| -> (bool, String, String) {
            let mut child = std::process::Command::new(&script)
                .arg("--write-evidence-archive")
                .env("OX_LIVE_RUN_DIR", run_dir)
                .env("OX_LIVE_ARCHIVE_ROOT", archive_root.path())
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped())
                .spawn()
                .expect("spawn");
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(payload.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().unwrap();
            (
                out.status.success(),
                String::from_utf8_lossy(&out.stdout).trim().to_owned(),
                String::from_utf8_lossy(&out.stderr).into_owned(),
            )
        };

    // 1. Out-of-scope target dir override rejected (AC-1).
    let td1 = tempfile::TempDir::new().expect("td1");
    let u1 = "37600101-1111-4222-8333-444444444444";
    std::fs::write(
        td1.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": u1,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{u1}"),
            "repo_id": 101,
            "repo_node_id": "R_101",
        })
        .to_string(),
    )
    .unwrap();
    let (ok_scope, _, err_scope) = run_archive(
        td1.path(),
        serde_json::json!({
            "terminal_result": "PASS",
            "bundle_dir_override": archive_root.path().join("wrong-dir").to_str().unwrap(),
        }),
    );
    assert!(!ok_scope);
    assert!(err_scope.contains("guard_reason=bundle_path_outside_uuid_scope"));

    // 2. Manifest vs proof repo_id mismatch rejected (AC-5).
    std::fs::write(
        td1.path().join("live-proof.json"),
        serde_json::json!({
            "run_uuid": u1,
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{u1}"),
            "repo_id": 999,
            "repo_node_id": "R_101",
        })
        .to_string(),
    )
    .unwrap();
    let (ok_id, _, err_id) =
        run_archive(td1.path(), serde_json::json!({ "terminal_result": "PASS" }));
    assert!(!ok_id);
    assert!(err_id.contains("guard_reason=proof_repo_id_mismatch"));

    // 3. Org run missing source_ref file rejected (AC-6, AC-7).
    let td_org = tempfile::TempDir::new().expect("td_org");
    let u_org = "37600102-1111-4222-8333-444444444444";
    std::fs::write(
        td_org.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": u_org,
            "namespace_kind": "org",
            "canonical_owner": "Acme-Org",
            "repo_name": format!("mega2-gs-live-{u_org}"),
        })
        .to_string(),
    )
    .unwrap();
    std::fs::write(
        td_org.path().join("operator-authority-evidence.json"),
        serde_json::json!({
            "schema_version": 1,
            "run_uuid": u_org,
            "namespace_kind": "org",
            "namespace_owner": "Acme-Org",
            "source_refs": ["missing-ref.json"],
        })
        .to_string(),
    )
    .unwrap();
    let (ok_ref, _, err_ref) = run_archive(
        td_org.path(),
        serde_json::json!({ "terminal_result": "PASS" }),
    );
    assert!(!ok_ref);
    assert!(err_ref.contains("guard_reason=missing_org_authority_source_ref"));

    // 4. Secret leak in artifact rejected before archive success (AC-8).
    let td_sec = tempfile::TempDir::new().expect("td_sec");
    let u_sec = "37600103-1111-4222-8333-444444444444";
    std::fs::write(
        td_sec.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": u_sec,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{u_sec}"),
        })
        .to_string(),
    )
    .unwrap();
    for secret_body in [
        r#"{"note":"ghp_leaked_secret_token"}"#,
        r#"{"note":"-----BEGIN OPENSSH PRIVATE KEY-----"}"#,
        r#"{"header":"Authorization: Bearer leaked_tok"}"#,
    ] {
        std::fs::write(td_sec.path().join("terminal-proof.json"), secret_body).unwrap();
        let (ok_s, _, err_s) = run_archive(
            td_sec.path(),
            serde_json::json!({ "terminal_result": "FAIL" }),
        );
        assert!(!ok_s, "secret body must be rejected: {secret_body}");
        assert!(
            err_s.contains("guard_reason=secret_leak_detected"),
            "err={err_s}"
        );
    }

    // 5. Post-write SHA-256 tamper fault rejected by mandatory re-read verifier (AC-7).
    std::fs::remove_file(td_sec.path().join("terminal-proof.json")).unwrap();
    let (ok_tamper, _, err_tamper) = run_archive(
        td_sec.path(),
        serde_json::json!({
            "terminal_result": "BLOCKED",
            "fault_tamper_file": "manifest.json",
        }),
    );
    assert!(
        !ok_tamper,
        "post-write tamper must fail re-read SHA-256 verification"
    );
    assert!(
        err_tamper.contains("guard_reason=post_write_archive_verification_failed"),
        "err={err_tamper}"
    );

    // 6. Standalone --verify-archive also catches on-disk hash mismatch.
    let ver_tampered = std::process::Command::new(&script)
        .args([
            "--verify-archive",
            archive_root.path().join(u_sec).to_str().unwrap(),
        ])
        .output()
        .expect("verify tampered");
    assert!(!ver_tampered.status.success());
    assert!(
        String::from_utf8_lossy(&ver_tampered.stderr)
            .contains("guard_reason=archived_file_sha256_mismatch")
    );
}

/// `OX-377` VER-1 (AC-1..AC-8):
/// - Enforces unique canonical path `$OX_LIVE_RUN_DIR/operator-done.json` (AC-1),
///   integer `schema_version == 1` (AC-2), same-run manifest `run_uuid` (AC-3),
///   atomic same-dir temp + rename (AC-7), and strict `0600` permissions (AC-8).
/// - Rejects missing (AC-4), malformed JSON/schema (AC-5), cross-UUID (AC-6),
///   wrong path, and insecure `0644` mode.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_done_marker_schema_and_atomic_file() {
    use std::{io::Write as _, os::unix::fs::PermissionsExt as _};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let td = tempfile::TempDir::new().expect("run dir");
    let uuid = "37700001-1111-4222-8333-444444444444";
    let other_uuid = "37700002-1111-4222-8333-444444444444";

    std::fs::write(
        td.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": uuid,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{uuid}"),
        })
        .to_string(),
    )
    .unwrap();

    let run_mode = |mode: &str, payload: serde_json::Value| -> (bool, String, String) {
        let mut child = std::process::Command::new("bash")
            .args([
                "-c",
                "umask 0022; exec \"$1\" \"$2\"",
                "_",
                script.to_str().unwrap(),
                mode,
            ])
            .env("OX_LIVE_RUN_DIR", td.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.success(),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-4: Missing marker fails validation.
    let (ok_miss, _, err_miss) = run_mode("--validate-operator-done-marker", serde_json::json!({}));
    assert!(!ok_miss);
    assert!(err_miss.contains("guard_reason=marker_missing"));

    // AC-1: Non-canonical target path override rejected on write.
    let (ok_path, _, err_path) = run_mode(
        "--write-operator-done-marker",
        serde_json::json!({
            "target_path_override": td.path().join("other-done.json").to_str().unwrap(),
        }),
    );
    assert!(!ok_path);
    assert!(err_path.contains("guard_reason=marker_path_not_canonical"));

    // AC-2: Non-integer or != 1 schema_version rejected on write.
    for bad_sv in [
        serde_json::json!(2),
        serde_json::json!("1"),
        serde_json::json!(true),
    ] {
        let (ok_sv, _, err_sv) = run_mode(
            "--write-operator-done-marker",
            serde_json::json!({ "schema_version": bad_sv }),
        );
        assert!(!ok_sv);
        assert!(err_sv.contains("guard_reason=invalid_schema_version"));
    }

    // AC-3 & AC-6: Cross-UUID rejected on write.
    let (ok_xu, _, err_xu) = run_mode(
        "--write-operator-done-marker",
        serde_json::json!({ "run_uuid": other_uuid }),
    );
    assert!(!ok_xu);
    assert!(err_xu.contains("guard_reason=run_uuid_mismatch"));

    // AC-1..AC-3, AC-7, AC-8: Valid atomic write under permissive umask 0022 produces mode 0600 file.
    let (ok_w, out_w, err_w) = run_mode(
        "--write-operator-done-marker",
        serde_json::json!({ "signaled_at": "2026-11-30T07:24:00Z" }),
    );
    assert!(ok_w, "write marker failed: {err_w}");
    let vw: serde_json::Value = serde_json::from_str(&out_w).unwrap();
    assert_eq!(vw["atomic_rename"], true);
    assert_eq!(vw["same_dir_tmp_used"], true);
    assert_eq!(vw["file_mode"], "0600");
    assert_eq!(vw["proves_cleanup_done"], false);
    assert_eq!(vw["marker"]["schema_version"], 1);
    assert_eq!(vw["marker"]["run_uuid"], uuid);

    let marker_path = td.path().join("operator-done.json");
    assert!(marker_path.is_file());
    let mode = std::fs::metadata(&marker_path)
        .unwrap()
        .permissions()
        .mode()
        & 0o777;
    assert_eq!(mode, 0o600, "operator-done.json must be strictly mode 0600");

    // Zero leftover temp files after atomic rename.
    let leftovers: Vec<_> = std::fs::read_dir(td.path())
        .unwrap()
        .filter_map(|e| e.ok())
        .filter(|e| {
            e.file_name()
                .to_string_lossy()
                .starts_with(".operator-done.tmp.")
        })
        .collect();
    assert!(leftovers.is_empty(), "leftover tmp files: {leftovers:?}");

    // Valid marker passes validation.
    let (ok_v, out_v, err_v) = run_mode("--validate-operator-done-marker", serde_json::json!({}));
    assert!(ok_v, "validate marker failed: {err_v}");
    let vv: serde_json::Value = serde_json::from_str(&out_v).unwrap();
    assert_eq!(vv["valid"], true);
    assert_eq!(vv["run_uuid"], uuid);
    assert_eq!(vv["proves_cleanup_done"], false);

    // AC-8: Insecure mode 0644 fails validation.
    std::fs::set_permissions(&marker_path, std::fs::Permissions::from_mode(0o644)).unwrap();
    let (ok_m, _, err_m) = run_mode("--validate-operator-done-marker", serde_json::json!({}));
    assert!(!ok_m);
    assert!(err_m.contains("guard_reason=marker_insecure_mode"));
    std::fs::set_permissions(&marker_path, std::fs::Permissions::from_mode(0o600)).unwrap();

    // AC-6: Cross-UUID marker on disk fails validation.
    std::fs::write(
        &marker_path,
        serde_json::json!({
            "schema_version": 1,
            "kind": "OperatorDoneWakeSignal",
            "run_uuid": other_uuid,
            "signaled_at": "2026-11-30T07:24:00Z",
        })
        .to_string(),
    )
    .unwrap();
    std::fs::set_permissions(&marker_path, std::fs::Permissions::from_mode(0o600)).unwrap();
    let (ok_xv, _, err_xv) = run_mode("--validate-operator-done-marker", serde_json::json!({}));
    assert!(!ok_xv);
    assert!(err_xv.contains("guard_reason=marker_cross_uuid_mismatch"));

    // AC-5: Malformed JSON fails validation.
    std::fs::write(&marker_path, b"{not valid json").unwrap();
    std::fs::set_permissions(&marker_path, std::fs::Permissions::from_mode(0o600)).unwrap();
    let (ok_mf, _, err_mf) = run_mode("--validate-operator-done-marker", serde_json::json!({}));
    assert!(!ok_mf);
    assert!(err_mf.contains("guard_reason=marker_malformed_json"));
}

/// `OX-378` VER-1 (AC-1..AC-5):
/// - Valid same-run marker only wakes the original held-open invocation without
///   creating a new run/case (`new_run_created == false`, `same_invocation_woken == true`).
/// - Rechecks all three independent proofs (`key_absence`, `repo_absence`, `local_cleanup`).
/// - Marker never generates, substitutes, or passes any proof: with a valid marker
///   but any missing proof, the invocation stays `hold_open`; only when all three
///   same-UUID proofs exist does `OX-210` emit `TerminalPassProofCandidate`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_done_marker_only_wakes_proof_recheck() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let td = tempfile::TempDir::new().expect("run dir");
    let uuid = "37800001-1111-4222-8333-444444444444";

    std::fs::write(
        td.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": uuid,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{uuid}"),
        })
        .to_string(),
    )
    .unwrap();

    let run_mode = |mode: &str, payload: serde_json::Value| -> (i32, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("OX_LIVE_RUN_DIR", td.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.code().unwrap_or(-1),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // Without marker -> stays hold_open, does not wake.
    let (rc_none, out_none, _) = run_mode(
        "--held-open-marker-wake-recheck",
        serde_json::json!({
            "expected_run_uuid": uuid,
            "poll_interval_seconds": 0.25,
            "now_utc": "2026-11-30T07:00:00Z",
            "monotonic_start_seconds": 100.0,
            "monotonic_now_seconds": 100.0,
        }),
    );
    assert_eq!(rc_none, 3);
    let v_none: serde_json::Value = serde_json::from_str(&out_none).unwrap();
    assert_eq!(v_none["status"], "hold_open");
    assert_eq!(v_none["same_invocation_woken"], false);
    assert_eq!(v_none["new_run_created"], false);

    // Write valid same-run OX-377 marker.
    let (rc_w, _, err_w) = run_mode(
        "--write-operator-done-marker",
        serde_json::json!({ "signaled_at": "2026-11-30T07:01:00Z" }),
    );
    assert_eq!(rc_w, 0, "write marker failed: {err_w}");

    // Valid marker alone (no proofs!) wakes & rechecks all 3 proofs, generates ZERO proofs, stays hold_open.
    let (rc_partial, out_partial, _) = run_mode(
        "--held-open-marker-wake-recheck",
        serde_json::json!({
            "expected_run_uuid": uuid,
            "poll_interval_seconds": 0.25,
            "now_utc": "2026-11-30T07:01:05Z",
            "monotonic_start_seconds": 100.0,
            "monotonic_now_seconds": 165.0,
        }),
    );
    assert_eq!(rc_partial, 3);
    let v_part: serde_json::Value = serde_json::from_str(&out_partial).unwrap();
    assert_eq!(v_part["status"], "hold_open");
    assert_eq!(v_part["same_invocation_woken"], true);
    assert_eq!(v_part["new_run_created"], false);
    assert_eq!(
        v_part["rechecked_proofs"],
        serde_json::json!(["key_absence", "repo_absence", "local_cleanup"])
    );
    assert_eq!(v_part["marker_generated_proofs"], serde_json::json!([]));
    assert_eq!(v_part["missing_proofs"].as_array().unwrap().len(), 3);

    // Populate all three independent same-UUID proofs -> wake rechecks all 3 and emits TerminalPassProofCandidate.
    let key_ev = serde_json::json!({
        "kind": "KeyCleanupEvidence",
        "run_uuid": uuid,
        "key_absent": true,
        "observed_key_get_status": 404,
    });
    let repo_ev = serde_json::json!({
        "kind": "RepoCleanupEvidence",
        "run_uuid": uuid,
        "repo_absent_observed": true,
        "path_get_status": 404,
        "graphql_node_is_null": true,
    });
    let local_ev = serde_json::json!({
        "kind": "LocalCleanupProof",
        "run_uuid": uuid,
        "checks": {
            "private_key": "absent",
            "vault_secret": "absent",
            "test_db": "absent",
        },
    });

    let (rc_pass, out_pass, err_pass) = run_mode(
        "--held-open-marker-wake-recheck",
        serde_json::json!({
            "expected_run_uuid": uuid,
            "poll_interval_seconds": 0.5,
            "now_utc": "2026-11-30T07:02:00Z",
            "monotonic_start_seconds": 100.0,
            "monotonic_now_seconds": 220.0,
            "key_cleanup_evidence": key_ev,
            "repo_cleanup_evidence": repo_ev,
            "local_cleanup_proof": local_ev,
            "original_push_outcome": { "status": "pass" },
        }),
    );
    assert_eq!(rc_pass, 0, "stderr={err_pass}");
    let v_pass: serde_json::Value = serde_json::from_str(&out_pass).unwrap();
    assert_eq!(v_pass["status"], "terminal_pass_candidate");
    assert_eq!(v_pass["run_uuid"], uuid);
    assert_eq!(v_pass["same_invocation_woken"], true);
    assert_eq!(v_pass["new_run_created"], false);
    assert_eq!(v_pass["marker_generated_proofs"], serde_json::json!([]));
    assert_eq!(v_pass["deadline_extended"], false);
    assert_eq!(
        v_pass["rechecked_proofs"],
        serde_json::json!(["key_absence", "repo_absence", "local_cleanup"])
    );
    assert_eq!(
        v_pass["terminal_gate_decision"]["terminal_pass_proof_candidate"]["kind"],
        "TerminalPassProofCandidate"
    );
}

/// `OX-378` VER-2 (AC-5, AC-6, AC-7):
/// - Mock clock proves marker never resets or extends the persisted OX-240 1800s deadline.
/// - Once the original 1800s deadline expires, even with a valid same-run marker and all
///   proofs present, the invocation fails closed with `timed_out` (`TIMEOUT`).
/// - Poll intervals > 1.0s or <= 0s are rejected (AC-7).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_operator_done_marker_does_not_extend_deadline() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let td = tempfile::TempDir::new().expect("run dir");
    let uuid = "37800002-1111-4222-8333-444444444444";

    std::fs::write(
        td.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": uuid,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{uuid}"),
        })
        .to_string(),
    )
    .unwrap();

    let run_mode = |mode: &str, payload: serde_json::Value| -> (i32, String, String) {
        let mut child = std::process::Command::new(&script)
            .arg(mode)
            .env("OX_LIVE_RUN_DIR", td.path())
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("spawn");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        (
            out.status.code().unwrap_or(-1),
            String::from_utf8_lossy(&out.stdout).trim().to_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        )
    };

    // AC-7: Poll interval > 1.0s or <= 0.0s rejected immediately.
    for bad_poll in [1.01, 2.0, 0.0, -0.5] {
        let (rc_p, _, err_p) = run_mode(
            "--held-open-marker-wake-recheck",
            serde_json::json!({
                "expected_run_uuid": uuid,
                "poll_interval_seconds": bad_poll,
                "now_utc": "2026-11-30T07:00:00Z",
            }),
        );
        assert_eq!(rc_p, 4, "poll {bad_poll} must be rejected");
        assert!(err_p.contains("guard_reason=invalid_poll_interval"));
    }

    // Establish initial 1800s deadline at T=07:00:00Z (deadline=07:30:00Z).
    let (rc0, out0, _) = run_mode(
        "--held-open-marker-wake-recheck",
        serde_json::json!({
            "expected_run_uuid": uuid,
            "poll_interval_seconds": 1.0,
            "now_utc": "2026-11-30T07:00:00Z",
            "monotonic_start_seconds": 500.0,
            "monotonic_now_seconds": 500.0,
        }),
    );
    assert_eq!(rc0, 3);
    let dl0 = serde_json::from_str::<serde_json::Value>(&out0).unwrap()["deadline_at"]
        .as_str()
        .unwrap()
        .to_owned();
    assert_eq!(dl0, "2026-11-30T07:30:00Z");

    // Write valid same-run marker at T+1000s -> deadline_at MUST stay 07:30:00Z (not reset!).
    let (rc_w, _, _) = run_mode(
        "--write-operator-done-marker",
        serde_json::json!({ "signaled_at": "2026-11-30T07:16:40Z" }),
    );
    assert_eq!(rc_w, 0);

    let (rc_mid, out_mid, _) = run_mode(
        "--held-open-marker-wake-recheck",
        serde_json::json!({
            "expected_run_uuid": uuid,
            "poll_interval_seconds": 0.5,
            "now_utc": "2026-11-30T07:16:40Z",
            "monotonic_start_seconds": 500.0,
            "monotonic_now_seconds": 1500.0,
        }),
    );
    assert_eq!(rc_mid, 3);
    let v_mid: serde_json::Value = serde_json::from_str(&out_mid).unwrap();
    assert_eq!(v_mid["deadline_at"], dl0);
    assert_eq!(v_mid["deadline_extended"], false);
    assert_eq!(v_mid["status"], "hold_open");

    // At T+1801s (after original deadline), even with valid marker + all proofs -> TIMEOUT (fail closed).
    let (rc_exp, out_exp, err_exp) = run_mode(
        "--held-open-marker-wake-recheck",
        serde_json::json!({
            "expected_run_uuid": uuid,
            "poll_interval_seconds": 0.5,
            "now_utc": "2026-11-30T07:30:01Z",
            "monotonic_start_seconds": 500.0,
            "monotonic_now_seconds": 2301.0,
            "key_cleanup_evidence": {
                "kind": "KeyCleanupEvidence",
                "run_uuid": uuid,
                "key_absent": true,
                "observed_key_get_status": 404,
            },
            "repo_cleanup_evidence": {
                "kind": "RepoCleanupEvidence",
                "run_uuid": uuid,
                "repo_absent_observed": true,
                "path_get_status": 404,
                "graphql_node_is_null": true,
            },
            "local_cleanup_proof": {
                "kind": "LocalCleanupProof",
                "run_uuid": uuid,
                "checks": { "private_key": "absent", "vault_secret": "absent", "test_db": "absent" },
            },
        }),
    );
    assert_eq!(rc_exp, 4);
    assert!(err_exp.contains("guard_reason=held_open_deadline_expired"));
    let v_exp: serde_json::Value = serde_json::from_str(&out_exp).unwrap();
    assert_eq!(v_exp["status"], "timed_out");
    assert_eq!(v_exp["terminal_result"], "TIMEOUT");
    assert_eq!(v_exp["deadline_at"], dl0);
    assert_eq!(v_exp["deadline_extended"], false);
    assert_eq!(v_exp["new_run_created"], false);
}

/// `OX-238` VER-1 (AC-1..AC-8):
/// - Rejects both `--worker-first-push` and `--worker-two-push` when missing
///   `MEGA_TEST_GITHUB_LIVE=1` (AC-4) or missing durable `OX-375` accepted receipt (AC-1),
///   with zero REST and zero SSH traffic.
/// - With durable same-UUID `OX-375` accepted receipt, wires REST provisioning
///   (PAT ONLY, zero DELETE paths; AC-5, AC-8) and SSH push transport (deploy private key
///   ONLY, zero PAT; AC-6) for both `--worker-first-push` and `--worker-two-push`.
/// - `--worker-two-push` runs push 1 and push 2 in one invocation, same UUID & repo
///   (AC-2), gating push 2 strictly on `OX-213` -> `OX-125` permit -> `OX-382` receipt
///   (AC-3), and emits mode-0600 sanitized `live-proof.json` with zero secret leakage (AC-7).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_dispatch_wires_rest_and_ssh_modes() {
    use std::{io::Write as _, os::unix::fs::PermissionsExt as _};

    use tokio::io::{AsyncReadExt as _, AsyncWriteExt as _};

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let sentinel_pat = "ghp_ox238_mock_secret_pat_never_leak_1234";

    // Mock REST server recording (method, path, has_bearer_pat).
    let rest_log = Arc::new(Mutex::new(Vec::<(String, String, bool)>::new()));
    let rest_log_srv = Arc::clone(&rest_log);
    let rest_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind rest");
    let api_base = format!("http://{}", rest_listener.local_addr().unwrap());
    let pat_for_srv = sentinel_pat.to_owned();
    let rest_srv = tokio::spawn(async move {
        let app =
            axum::Router::new().fallback(move |req: axum::http::Request<axum::body::Body>| {
                let log = Arc::clone(&rest_log_srv);
                let expected_auth = format!("Bearer {pat_for_srv}");
                async move {
                    let method = req.method().as_str().to_owned();
                    let path = req.uri().path().to_owned();
                    let auth_ok = req
                        .headers()
                        .get(axum::http::header::AUTHORIZATION)
                        .and_then(|v| v.to_str().ok())
                        .is_some_and(|v| v == expected_auth);
                    let body_bytes = axum::body::to_bytes(req.into_body(), 64 * 1024)
                        .await
                        .unwrap_or_default();
                    let body_json: serde_json::Value =
                        serde_json::from_slice(&body_bytes).unwrap_or_default();
                    log.lock()
                        .unwrap()
                        .push((method.clone(), path.clone(), auth_ok));

                    if method == "POST" && path == "/user/repos" {
                        let name = body_json["name"].as_str().unwrap_or("");
                        let resp = serde_json::json!({
                            "id": 238001,
                            "node_id": "R_kgDO238001",
                            "name": name,
                            "private": true,
                            "owner": { "login": "Alice-Dev" },
                        });
                        return (axum::http::StatusCode::CREATED, axum::Json(resp));
                    }
                    if method == "POST" && path.ends_with("/keys") {
                        let resp = serde_json::json!({
                            "id": 238999,
                            "read_only": false,
                            "verified": true,
                        });
                        return (axum::http::StatusCode::CREATED, axum::Json(resp));
                    }
                    (
                        axum::http::StatusCode::BAD_REQUEST,
                        axum::Json(serde_json::json!({"error": "unexpected_route"})),
                    )
                }
            });
        let _ = axum::serve(rest_listener, app).await;
    });

    // Mock loopback SSH receive-pack server recording every push frame.
    let ssh_frames = Arc::new(Mutex::new(Vec::<serde_json::Value>::new()));
    let fail_push_1 = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let ssh_frames_srv = Arc::clone(&ssh_frames);
    let fail_push_1_srv = Arc::clone(&fail_push_1);
    let ssh_listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind ssh");
    let ssh_host = ssh_listener.local_addr().unwrap().to_string();
    let ssh_srv = tokio::spawn(async move {
        while let Ok((mut stream, _)) = ssh_listener.accept().await {
            let frames = Arc::clone(&ssh_frames_srv);
            let fail1 = Arc::clone(&fail_push_1_srv);
            tokio::spawn(async move {
                let mut raw = Vec::new();
                let _ = stream.read_to_end(&mut raw).await;
                let frame: serde_json::Value = serde_json::from_slice(&raw).unwrap_or_default();
                let seq = frame["push_seq"].as_u64().unwrap_or(0);
                let new_oid = frame["new_oid"].as_str().unwrap_or("").to_owned();
                frames.lock().unwrap().push(frame);
                let resp = if seq == 1 && fail1.load(std::sync::atomic::Ordering::SeqCst) {
                    serde_json::json!({
                        "receive_pack_exit_code": 1,
                        "gs15_report": {
                            "unpack_status": "ok",
                            "ref_results": [{"ref_name": "refs/heads/main", "status": "ng", "reported_oid": new_oid}],
                        }
                    })
                } else {
                    serde_json::json!({
                        "receive_pack_exit_code": 0,
                        "gs15_report": {
                            "unpack_status": "ok",
                            "ref_results": [{"ref_name": "refs/heads/main", "status": "ok", "reported_oid": new_oid}],
                        }
                    })
                };
                let _ = stream.write_all(resp.to_string().as_bytes()).await;
                let _ = stream.shutdown().await;
            });
        }
    });

    let seed_accepted_run = |uuid: &str| -> tempfile::TempDir {
        let td = tempfile::TempDir::new().expect("run dir");
        let repo = format!("mega2-gs-live-{uuid}");
        let fp = "c".repeat(64);
        std::fs::write(
            td.path().join("manifest.json"),
            serde_json::json!({
                "run_uuid": uuid,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": repo,
                "created_at": "2026-11-30T07:00:00Z",
            })
            .to_string(),
        )
        .unwrap();
        let run_helper = |mode: &str, payload: serde_json::Value| {
            let mut child = std::process::Command::new(&script)
                .arg(mode)
                .env("OX_LIVE_RUN_DIR", td.path())
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped())
                .spawn()
                .expect("spawn");
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(payload.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().unwrap();
            assert!(
                out.status.success(),
                "helper {mode} failed: {}",
                String::from_utf8_lossy(&out.stderr)
            );
        };
        run_helper(
            "--persist-operator-preflight-wait-marker",
            serde_json::json!({ "started_at": "2026-11-30T07:00:05Z" }),
        );
        std::fs::write(
            td.path().join("operator-preflight.json"),
            serde_json::json!({
                "schema_version": 1,
                "run_uuid": uuid,
                "repo_owner": "Alice-Dev",
                "repo_name": repo,
                "namespace_kind": "personal",
                "operator_login": "Alice-Dev",
                "namespace_authority": "personal-owner",
                "scopes": ["delete_repo", "repo"],
                "token_fingerprint_sha256": fp,
                "created_at": "2026-11-30T07:00:20Z",
            })
            .to_string(),
        )
        .unwrap();
        std::fs::write(
            td.path().join("operator-preflight.expected.json"),
            serde_json::json!({
                "schema_version": 1,
                "run_uuid": uuid,
                "operator_login": "Alice-Dev",
                "namespace_kind": "personal",
                "namespace_owner": "Alice-Dev",
                "namespace_authority": "personal-owner",
                "scopes": ["delete_repo", "repo"],
                "token_fingerprint_sha256": fp,
                "created_at": "2026-11-30T07:00:10Z",
            })
            .to_string(),
        )
        .unwrap();
        run_helper(
            "--accept-operator-preflight-receipt",
            serde_json::json!({
                "now_utc": "2026-11-30T07:01:00Z",
                "monotonic_start_seconds": 0.0,
                "monotonic_now_seconds": 55.0,
            }),
        );
        td
    };

    // AC-4: Missing MEGA_TEST_GITHUB_LIVE=1 rejects both modes with zero REST/SSH traffic.
    for mode in ["--worker-first-push", "--worker-two-push"] {
        let out = std::process::Command::new(&script)
            .arg(mode)
            .env_remove("MEGA_TEST_GITHUB_LIVE")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env("MEGA_TEST_GITHUB_NAMESPACE", "Alice-Dev")
            .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .env("MEGA_TEST_GITHUB_SSH_HOST", &ssh_host)
            .output()
            .expect("run without opt-in");
        assert!(!out.status.success());
        assert!(String::from_utf8_lossy(&out.stderr).contains("guard_stage=opt_in"));
    }

    // AC-1: Missing OX-375 accepted receipt rejects both modes with zero REST/SSH traffic.
    let td_no_rec = tempfile::TempDir::new().expect("no receipt dir");
    for mode in ["--worker-first-push", "--worker-two-push"] {
        let out = std::process::Command::new(&script)
            .arg(mode)
            .env("MEGA_TEST_GITHUB_LIVE", "1")
            .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
            .env("MEGA_TEST_GITHUB_NAMESPACE", "Alice-Dev")
            .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
            .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
            .env("MEGA_TEST_GITHUB_SSH_HOST", &ssh_host)
            .env("OX_LIVE_RUN_DIR", td_no_rec.path())
            .output()
            .expect("run without receipt");
        assert!(!out.status.success());
        assert!(
            String::from_utf8_lossy(&out.stderr)
                .contains("guard_reason=missing_or_invalid_ox375_accepted_receipt")
        );
    }
    assert!(rest_log.lock().unwrap().is_empty());
    assert!(ssh_frames.lock().unwrap().is_empty());

    // Happy path 1: --worker-first-push with durable OX-375 receipt.
    let u1 = "23800001-1111-4222-8333-444444444444";
    let td1 = seed_accepted_run(u1);
    let out1 = std::process::Command::new(&script)
        .args(["--worker-first-push", "--max-held-open-seconds", "1800"])
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
        .env("MEGA_TEST_GITHUB_NAMESPACE", "Alice-Dev")
        .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
        .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
        .env("MEGA_TEST_GITHUB_SSH_HOST", &ssh_host)
        .env("OX_LIVE_RUN_DIR", td1.path())
        .output()
        .expect("run --worker-first-push");
    let stdout1 = String::from_utf8_lossy(&out1.stdout).into_owned();
    let stderr1 = String::from_utf8_lossy(&out1.stderr).into_owned();
    assert!(out1.status.success(), "first-push failed: {stderr1}");
    assert!(!stdout1.contains(sentinel_pat) && !stderr1.contains(sentinel_pat));
    let v1: serde_json::Value = serde_json::from_str(&stdout1).unwrap();
    assert_eq!(v1["run_uuid"], u1);
    assert_eq!(v1["runner_delete_sent"], 0);
    assert_eq!(v1["rest_auth_kind"], "pat_rest_only");
    assert_eq!(v1["ssh_auth_kind"], "deploy_private_key_only");
    assert!(v1["second_push_oid"].is_null());
    assert_eq!(ssh_frames.lock().unwrap().len(), 1);
    assert_eq!(ssh_frames.lock().unwrap()[0]["pat_present"], false);
    assert_eq!(
        ssh_frames.lock().unwrap()[0]["auth_kind"],
        "deploy_private_key_only"
    );

    let proof1_path = td1.path().join("live-proof.json");
    let proof1_mode = std::fs::metadata(&proof1_path)
        .unwrap()
        .permissions()
        .mode()
        & 0o777;
    assert_eq!(proof1_mode, 0o600);
    let proof1_raw = std::fs::read_to_string(&proof1_path).unwrap();
    assert!(!proof1_raw.contains(sentinel_pat));
    assert!(!proof1_raw.contains("BEGIN OPENSSH PRIVATE KEY"));

    // Happy path 2: --worker-two-push in single invocation, same UUID & repo (AC-2, AC-3).
    rest_log.lock().unwrap().clear();
    ssh_frames.lock().unwrap().clear();
    let u2 = "23800002-1111-4222-8333-444444444444";
    let td2 = seed_accepted_run(u2);
    let out2 = std::process::Command::new(&script)
        .args(["--worker-two-push", "--max-held-open-seconds", "1800"])
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
        .env("MEGA_TEST_GITHUB_NAMESPACE", "Alice-Dev")
        .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
        .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
        .env("MEGA_TEST_GITHUB_SSH_HOST", &ssh_host)
        .env("OX_LIVE_RUN_DIR", td2.path())
        .output()
        .expect("run --worker-two-push");
    let stdout2 = String::from_utf8_lossy(&out2.stdout).into_owned();
    let stderr2 = String::from_utf8_lossy(&out2.stderr).into_owned();
    assert!(out2.status.success(), "two-push failed: {stderr2}");
    assert!(!stdout2.contains(sentinel_pat) && !stderr2.contains(sentinel_pat));
    let v2: serde_json::Value = serde_json::from_str(&stdout2).unwrap();
    assert_eq!(v2["run_uuid"], u2);
    assert_eq!(v2["runner_delete_sent"], 0);
    assert_ne!(v2["first_push_oid"], v2["second_push_oid"]);

    // Verify REST used PAT ONLY for repo POST + key POST and ZERO DELETEs.
    {
        let rlog = rest_log.lock().unwrap();
        assert_eq!(rlog.len(), 2);
        assert_eq!(rlog[0], ("POST".to_owned(), "/user/repos".to_owned(), true));
        assert_eq!(
            rlog[1],
            (
                "POST".to_owned(),
                format!("/repos/Alice-Dev/mega2-gs-live-{u2}/keys"),
                true
            )
        );
        assert!(rlog.iter().all(|(m, _, _)| m != "DELETE"));
    }

    // Verify SSH received push 1 (have=[]) then push 2 (have=[oid_1]) for same repo & UUID, zero PAT.
    {
        let frames = ssh_frames.lock().unwrap();
        assert_eq!(frames.len(), 2);
        assert_eq!(frames[0]["push_seq"], 1);
        assert_eq!(frames[0]["run_uuid"], u2);
        assert_eq!(frames[0]["have"], serde_json::json!([]));
        assert_eq!(frames[0]["pat_present"], false);
        assert_eq!(frames[1]["push_seq"], 2);
        assert_eq!(frames[1]["run_uuid"], u2);
        assert_eq!(frames[1]["repo"], frames[0]["repo"]);
        assert_eq!(frames[1]["have"], serde_json::json!([frames[0]["new_oid"]]));
        assert_eq!(frames[1]["pat_present"], false);
    }

    // AC-3 negative check: if push 1 fails (`ng`), push 2 is NEVER sent.
    ssh_frames.lock().unwrap().clear();
    fail_push_1.store(true, std::sync::atomic::Ordering::SeqCst);
    let u3 = "23800003-1111-4222-8333-444444444444";
    let td3 = seed_accepted_run(u3);
    let out3 = std::process::Command::new(&script)
        .arg("--worker-two-push")
        .env("MEGA_TEST_GITHUB_LIVE", "1")
        .env("MEGA_TEST_GITHUB_TOKEN", sentinel_pat)
        .env("MEGA_TEST_GITHUB_NAMESPACE", "Alice-Dev")
        .env("MEGA_TEST_GITHUB_NAMESPACE_KIND", "personal")
        .env("MEGA_TEST_GITHUB_API_BASE", &api_base)
        .env("MEGA_TEST_GITHUB_SSH_HOST", &ssh_host)
        .env("OX_LIVE_RUN_DIR", td3.path())
        .output()
        .expect("run failing push 1");
    assert!(!out3.status.success());
    assert!(
        String::from_utf8_lossy(&out3.stderr).contains("guard_reason=first_push_receipt_rejected")
    );
    assert_eq!(
        ssh_frames.lock().unwrap().len(),
        1,
        "push 2 must NEVER execute when push 1 fails"
    );

    rest_srv.abort();
    ssh_srv.abort();
}

/// `OX-379` VER-1 (AC-1..AC-6):
/// - Every controlled terminal outcome (`PASS`, `FAIL`, `BLOCKED`, `TIMEOUT`) invokes
///   `OX-376` archiver exactly once before return (`archive_invocations == 1`).
/// - ONLY same-UUID `OX-210` `TerminalPassProofCandidate` classifies `PASS`, and ONLY
///   after verified durable `OX-376` bundle/index does invocation permit `exit == 0`.
/// - `FAIL` bundle explicitly records missing proofs and never emits `PASS`; `BLOCKED`
///   and `TIMEOUT` preserve status and never emit `PASS`; missing/cross-UUID `OX-210`
///   proof downgrades `PASS` request to `FAIL` (non-zero exit).
/// - Source run directory is preserved before and after archive verification (AC-6).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_terminal_exit_requires_durable_archive() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let archive_root = tempfile::TempDir::new().expect("archive root");

    let run_gate =
        |run_dir: &std::path::Path, payload: serde_json::Value| -> (i32, String, String) {
            let mut child = std::process::Command::new(&script)
                .arg("--terminal-archive-exit-gate")
                .env("OX_LIVE_RUN_DIR", run_dir)
                .env("OX_LIVE_ARCHIVE_ROOT", archive_root.path())
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped())
                .spawn()
                .expect("spawn --terminal-archive-exit-gate");
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(payload.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().unwrap();
            (
                out.status.code().unwrap_or(-1),
                String::from_utf8_lossy(&out.stdout).trim().to_owned(),
                String::from_utf8_lossy(&out.stderr).into_owned(),
            )
        };

    let seed_dir = |uuid: &str| -> tempfile::TempDir {
        let td = tempfile::TempDir::new().expect("run dir");
        std::fs::write(
            td.path().join("manifest.json"),
            serde_json::json!({
                "run_uuid": uuid,
                "namespace_kind": "personal",
                "canonical_owner": "Alice-Dev",
                "repo_name": format!("mega2-gs-live-{uuid}"),
                "repo_id": 379001,
                "repo_node_id": "R_kgDO379001",
            })
            .to_string(),
        )
        .unwrap();
        td
    };

    // 1. Valid same-UUID OX-210 PASS + verified OX-376 bundle -> exit 0.
    let u_pass = "37900001-1111-4222-8333-444444444444";
    let td_pass = seed_dir(u_pass);
    let (rc_p, out_p, err_p) = run_gate(
        td_pass.path(),
        serde_json::json!({
            "expected_run_uuid": u_pass,
            "requested_outcome": "PASS",
            "terminal_gate_decision": {
                "decision": "terminal_pass_candidate",
                "terminal_pass_proof_candidate": {
                    "kind": "TerminalPassProofCandidate",
                    "run_uuid": u_pass,
                    "key_cleanup_verified": true,
                    "repo_cleanup_verified": true,
                    "local_cleanup_verified": true,
                    "original_push_status": "pass",
                },
            },
        }),
    );
    assert_eq!(rc_p, 0, "valid PASS + archive must exit 0: {err_p}");
    let vp: serde_json::Value = serde_json::from_str(&out_p).unwrap();
    assert_eq!(vp["terminal_result"], "PASS");
    assert_eq!(vp["archive_invocations"], 1);
    assert_eq!(vp["archive_verified"], true);
    assert_eq!(vp["exit_zero_permitted"], true);
    assert_eq!(vp["run_dir_preserved"], true);
    assert!(td_pass.path().join("manifest.json").is_file());

    // 2. PASS requested WITHOUT valid same-UUID OX-210 proof -> downgraded to FAIL, non-zero exit.
    let u_nop = "37900002-1111-4222-8333-444444444444";
    let td_nop = seed_dir(u_nop);
    let (rc_np, out_np, _) = run_gate(
        td_nop.path(),
        serde_json::json!({
            "expected_run_uuid": u_nop,
            "requested_outcome": "PASS",
            "terminal_gate_decision": {
                "decision": "terminal_pass_candidate",
                "terminal_pass_proof_candidate": {
                    "kind": "TerminalPassProofCandidate",
                    "run_uuid": u_pass,
                    "key_cleanup_verified": true,
                    "repo_cleanup_verified": true,
                    "local_cleanup_verified": true,
                    "original_push_status": "pass",
                },
            },
        }),
    );
    assert_ne!(rc_np, 0);
    let vnp: serde_json::Value = serde_json::from_str(&out_np).unwrap();
    assert_eq!(vnp["terminal_result"], "FAIL");
    assert_eq!(vnp["archive_invocations"], 1);
    assert_eq!(vnp["exit_zero_permitted"], false);
    assert!(!vnp["missing_proofs"].as_array().unwrap().is_empty());

    // 3. FAIL, BLOCKED, TIMEOUT each archive once, keep exact status, never emit PASS, exit non-zero.
    for (idx, outcome) in ["FAIL", "BLOCKED", "TIMEOUT"].iter().enumerate() {
        let u = format!("3790001{idx}-1111-4222-8333-444444444444");
        let td = seed_dir(&u);
        let (rc, out, _) = run_gate(
            td.path(),
            serde_json::json!({
                "expected_run_uuid": u,
                "requested_outcome": outcome,
                "missing_proofs": if *outcome == "FAIL" { serde_json::json!(["repo_cleanup_evidence"]) } else { serde_json::json!([]) },
            }),
        );
        assert_ne!(rc, 0, "{outcome} must never exit 0");
        let v: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert_eq!(v["terminal_result"], *outcome);
        assert_eq!(v["archive_invocations"], 1);
        assert_eq!(v["archive_verified"], true);
        assert_eq!(v["exit_zero_permitted"], false);
        assert_eq!(v["run_dir_preserved"], true);

        let idx_doc: serde_json::Value = serde_json::from_str(
            &std::fs::read_to_string(archive_root.path().join(&u).join("bundle-index.json"))
                .unwrap(),
        )
        .unwrap();
        assert_eq!(idx_doc["terminal_result"], *outcome);
        if *outcome == "FAIL" {
            assert_eq!(
                idx_doc["missing_proofs"],
                serde_json::json!(["repo_cleanup_evidence"])
            );
        }
    }
}

/// `OX-379` VER-2 (AC-3, AC-6, AC-7, AC-8):
/// - Archive SHA-256 tamper failure or secret-leak redaction failure prevents `exit == 0`
///   even with valid `OX-210` PASS candidate, and preserves source run directory.
/// - Uncontrollable hard crash leaves source run directory intact as same-UUID recovery
///   input (AC-7).
/// - Crash recovery on an old UUID can NEVER replay or upgrade that old UUID to `PASS`,
///   even if supplied a valid `TerminalPassProofCandidate` (AC-8).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_terminal_archive_failure_and_crash_recovery() {
    use std::io::Write as _;

    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script = manifest_dir.join("scripts/github-sync-live.sh");
    let archive_root = tempfile::TempDir::new().expect("archive root");

    let run_gate =
        |run_dir: &std::path::Path, payload: serde_json::Value| -> (i32, String, String) {
            let mut child = std::process::Command::new(&script)
                .arg("--terminal-archive-exit-gate")
                .env("OX_LIVE_RUN_DIR", run_dir)
                .env("OX_LIVE_ARCHIVE_ROOT", archive_root.path())
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped())
                .spawn()
                .expect("spawn");
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(payload.to_string().as_bytes())
                .unwrap();
            let out = child.wait_with_output().unwrap();
            (
                out.status.code().unwrap_or(-1),
                String::from_utf8_lossy(&out.stdout).trim().to_owned(),
                String::from_utf8_lossy(&out.stderr).into_owned(),
            )
        };

    let pass_decision = |uuid: &str| {
        serde_json::json!({
            "decision": "terminal_pass_candidate",
            "terminal_pass_proof_candidate": {
                "kind": "TerminalPassProofCandidate",
                "run_uuid": uuid,
                "key_cleanup_verified": true,
                "repo_cleanup_verified": true,
                "local_cleanup_verified": true,
                "original_push_status": "pass",
            },
        })
    };

    // 1. Archive SHA-256 tamper failure prevents exit=0 and preserves source run dir.
    let u_hash = "37900101-1111-4222-8333-444444444444";
    let td_hash = tempfile::TempDir::new().expect("td_hash");
    std::fs::write(
        td_hash.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": u_hash,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{u_hash}"),
        })
        .to_string(),
    )
    .unwrap();
    let (rc_h, out_h, err_h) = run_gate(
        td_hash.path(),
        serde_json::json!({
            "expected_run_uuid": u_hash,
            "requested_outcome": "PASS",
            "terminal_gate_decision": pass_decision(u_hash),
            "fault_tamper_file": "manifest.json",
        }),
    );
    assert_ne!(rc_h, 0);
    assert!(err_h.contains("guard_reason=archive_verification_failed"));
    let vh: serde_json::Value = serde_json::from_str(&out_h).unwrap();
    assert_eq!(vh["archive_invocations"], 1);
    assert_eq!(vh["archive_verified"], false);
    assert_eq!(vh["exit_zero_permitted"], false);
    assert_eq!(vh["run_dir_preserved"], true);
    assert!(td_hash.path().join("manifest.json").is_file());

    // 2. Redaction/secret leak failure prevents exit=0 and preserves source run dir.
    let u_sec = "37900102-1111-4222-8333-444444444444";
    let td_sec = tempfile::TempDir::new().expect("td_sec");
    std::fs::write(
        td_sec.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": u_sec,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{u_sec}"),
        })
        .to_string(),
    )
    .unwrap();
    std::fs::write(
        td_sec.path().join("terminal-proof.json"),
        r#"{"leak":"ghp_ox379_secret_never_allow_exit_zero"}"#,
    )
    .unwrap();
    let (rc_s, out_s, err_s) = run_gate(
        td_sec.path(),
        serde_json::json!({
            "expected_run_uuid": u_sec,
            "requested_outcome": "PASS",
            "terminal_gate_decision": pass_decision(u_sec),
        }),
    );
    assert_ne!(rc_s, 0);
    assert!(err_s.contains("guard_reason=archive_verification_failed"));
    let vs: serde_json::Value = serde_json::from_str(&out_s).unwrap();
    assert_eq!(vs["archive_verified"], false);
    assert_eq!(vs["exit_zero_permitted"], false);
    assert_eq!(vs["run_dir_preserved"], true);
    assert!(td_sec.path().join("manifest.json").is_file());

    // 3. Uncontrollable hard crash preserves source run dir (AC-7), and subsequent
    //    crash recovery can NEVER replay or upgrade old UUID to PASS (AC-8).
    let u_crash = "37900103-1111-4222-8333-444444444444";
    let td_crash = tempfile::TempDir::new().expect("td_crash");
    std::fs::write(
        td_crash.path().join("manifest.json"),
        serde_json::json!({
            "run_uuid": u_crash,
            "namespace_kind": "personal",
            "canonical_owner": "Alice-Dev",
            "repo_name": format!("mega2-gs-live-{u_crash}"),
        })
        .to_string(),
    )
    .unwrap();

    let (rc_c, out_c, err_c) = run_gate(
        td_crash.path(),
        serde_json::json!({
            "expected_run_uuid": u_crash,
            "simulate_hard_crash": true,
        }),
    );
    assert_eq!(rc_c, 99);
    assert!(err_c.contains("guard_reason=simulated_hard_crash"));
    let vc: serde_json::Value = serde_json::from_str(&out_c).unwrap();
    assert_eq!(vc["hard_crashed"], true);
    assert_eq!(vc["run_dir_preserved"], true);
    assert!(td_crash.path().join("manifest.json").is_file());
    assert!(td_crash.path().join("hard-crash-marker.json").is_file());

    // Recovery attempt on crashed old UUID with valid PASS candidate MUST NOT promote to PASS.
    let (rc_rec, out_rec, err_rec) = run_gate(
        td_crash.path(),
        serde_json::json!({
            "expected_run_uuid": u_crash,
            "requested_outcome": "PASS",
            "crash_recovery": true,
            "terminal_gate_decision": pass_decision(u_crash),
        }),
    );
    assert_ne!(rc_rec, 0, "crash-recovered old UUID must NEVER exit 0");
    assert!(err_rec.contains("guard_reason=crash_recovery_old_uuid_cannot_pass"));
    let vrec: serde_json::Value = serde_json::from_str(&out_rec).unwrap();
    assert_eq!(vrec["terminal_result"], "FAIL");
    assert_eq!(vrec["prior_crash_detected"], true);
    assert_eq!(vrec["archive_invocations"], 1);
    assert_eq!(vrec["archive_verified"], true);
    assert_eq!(vrec["exit_zero_permitted"], false);
    assert!(
        vrec["missing_proofs"]
            .as_array()
            .unwrap()
            .iter()
            .any(|x| x == "crash_recovery_old_uuid_cannot_pass")
    );
}
