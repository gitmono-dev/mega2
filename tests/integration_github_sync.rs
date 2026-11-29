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

struct DynamicReceivePackServer {
    user: String,
    public: PublicKey,
    expected_exec: String,
    current_tip: Arc<Mutex<String>>,
    received_sessions: Arc<Mutex<Vec<Vec<u8>>>>,
    current_buf: Arc<Mutex<Vec<u8>>>,
    scripted_responses: Arc<Mutex<std::collections::VecDeque<(Vec<u8>, u32, bool)>>>,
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
        ssh_key_ref: "vault://github_sync/key".to_owned(),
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
        ssh_key_ref: "vault://github_sync/key".to_owned(),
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
        ssh_key_ref: "vault://github_sync/key".to_owned(),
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
        ssh_key_ref: "vault://github_sync/key".to_owned(),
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
        ssh_key_ref: "vault://github_sync/key".to_owned(),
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
