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
