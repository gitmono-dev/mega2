use std::io;

use tokio::{sync::Notify, time::timeout};

use super::*;
use crate::orbit_api::error::IoOrbitError;

#[derive(Clone)]
pub(super) struct ChunkFault {
    pub(super) oid: String,
    pub(super) size: u64,
    pattern: Bytes,
    mode: RangeMode,
    requests: Arc<std::sync::Mutex<Vec<(String, u64, u64)>>>,
}

#[derive(Clone)]
enum RangeMode {
    Good,
    WrongMeta,
    WrongDigest,
    Truncated,
    TooLong,
    LateError,
    Unsupported,
    WrongOffset,
    Missing,
    Held {
        entered: Arc<Notify>,
        release: Arc<Notify>,
        drops: Arc<AtomicUsize>,
    },
}

struct DropCount(Arc<AtomicUsize>);
impl Drop for DropCount {
    fn drop(&mut self) {
        self.0.fetch_add(1, Ordering::SeqCst);
    }
}

impl ChunkFault {
    pub(super) fn probe(
        mut self,
        start: u64,
        end: u64,
    ) -> OrbitResult<Option<(ObjectByteStream, ObjectMeta)>> {
        // Keep client request accounting separate from admission reads.
        self.requests = Arc::default();
        self.range_stream(start, end)
    }

    pub(super) fn full_stream(self) -> ObjectByteStream {
        Box::pin(futures::stream::unfold(
            (self.pattern, 0u64, self.size),
            |(pattern, offset, size)| async move {
                if offset == size {
                    return None;
                }
                let len = (size - offset).min(CHUNK_SIZE as u64) as usize;
                let bytes = pattern.slice(..len);
                Some((Ok(bytes), (pattern, offset + len as u64, size)))
            },
        ))
    }

    pub(super) fn range_stream(
        self,
        start: u64,
        end: u64,
    ) -> OrbitResult<Option<(ObjectByteStream, ObjectMeta)>> {
        self.requests
            .lock()
            .unwrap()
            .push((self.oid.clone(), start, end));
        if matches!(self.mode, RangeMode::Unsupported) {
            return Ok(None);
        }
        if matches!(self.mode, RangeMode::WrongOffset) {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "wrong backend range").into());
        }
        if matches!(self.mode, RangeMode::Missing) {
            return Err(IoOrbitError::object_store_not_found("fixed raw missing"));
        }
        assert!(start < end && end <= self.size && end - start <= CHUNK_SIZE as u64);
        assert_eq!(start % CHUNK_SIZE as u64, 0);
        let len = (end - start) as usize;
        let raw = self.pattern.slice(..len);
        let meta = ObjectMeta {
            size: if matches!(self.mode, RangeMode::WrongMeta) {
                self.size as i64 + 1
            } else {
                self.size as i64
            },
            ..Default::default()
        };
        let stream: ObjectByteStream = match self.mode {
            RangeMode::WrongDigest => {
                Box::pin(futures::stream::iter([Ok(Bytes::from(vec![0; len]))]))
            }
            RangeMode::Truncated => Box::pin(futures::stream::iter([Ok(raw.slice(..len - 1))])),
            RangeMode::TooLong => Box::pin(futures::stream::iter([
                Ok(raw),
                Ok(Bytes::from_static(b"!")),
            ])),
            RangeMode::LateError => Box::pin(futures::stream::iter([
                Ok(raw),
                Err(io::Error::other("late range error")),
            ])),
            RangeMode::Held {
                entered,
                release,
                drops,
            } => Box::pin(futures::stream::unfold(
                (Some(raw), entered, release, DropCount(drops)),
                |(raw, entered, release, owner)| async move {
                    let raw = raw?;
                    entered.notify_one();
                    release.notified().await;
                    Some((Ok(raw), (None, entered, release, owner)))
                },
            )),
            _ => Box::pin(futures::stream::iter([Ok(raw)])),
        };
        Ok(Some((stream, meta)))
    }
}

async fn oid_for(fixture: &Fixture, path: &str) -> String {
    let handler = MonoApiService::from(&fixture.state);
    let main = fixture
        .state
        .storage
        .mono_storage()
        .get_main_ref("/project")
        .await
        .unwrap()
        .unwrap();
    let tree = handler.get_tree_by_hash(&main.ref_tree_hash).await.unwrap();
    match resolve_abs_metadata(&handler, &tree, path).await.unwrap() {
        MetadataWalkOutcome::FoundFile { oid, .. } => oid,
        other => panic!("fixture did not resolve: {other:?}"),
    }
}

fn request(path: &str, digest: [u8; 32], map_id: &str, index: u64) -> Value {
    json!({"items":[{"path":path,"expected_digest":format!("sha256:{}",hex_of(&digest)),"map_id":map_id,"chunk_index":index.to_string()}],"encoding":"identity"})
}

async fn assert_chunk(response: Response, body: &Value, raw: &[u8], index: u64) {
    assert_eq!(response.status(), 200);
    let wire = to_bytes(response.into_body(), 2 * 1024 * 1024)
        .await
        .unwrap();
    let frames = parse_stream(&wire).unwrap();
    let [Frame::Chunk(chunk), Frame::End(end)] = frames.as_slice() else {
        panic!("one CHUNK and END required");
    };
    assert_eq!(chunk.chunk_bytes, raw);
    assert_eq!(chunk.chunk_index, index);
    assert_eq!(end.request_item_count, 1);
    assert_eq!(end.unique_unit_count, 1);
    assert_eq!(end.logical_bytes, raw.len() as u64);
    assert_eq!(
        end.request_body_sha256,
        <[u8; 32]>::from(Sha256::digest(body.to_string().as_bytes()))
    );
}

#[tokio::test]
async fn mst2_large_chunk_uses_current_oid_strict_range_faults_cancel_retry_and_lease() {
    let mut pattern = vec![51; CHUNK_SIZE as usize];
    let seed = uuid::Uuid::new_v4();
    pattern[..16].copy_from_slice(seed.as_bytes());
    let pattern = Bytes::from(pattern);
    let size = 512 * CHUNK_SIZE as u64 + 7;
    let mut hash = Sha256::new();
    for _ in 0..512 {
        hash.update(&pattern);
    }
    hash.update(&pattern[..7]);
    let digest: [u8; 32] = hash.finalize().into();
    let requests = Arc::new(std::sync::Mutex::new(Vec::new()));
    let mut fixture = Fixture::new_rooted_with_options(
        &[("other".to_string(), vec![19; 4096])],
        FixtureOptions {
            // FIX-OX-26: the assertion does not concern the lease budget; the
            // default lease can lapse while this heavy 512-chunk test runs
            // under a loaded parallel suite, so state a test-only budget.
            lease_seconds: Some(3600),
            initial_facts: vec![
                InitialFact {
                    path: "/file",
                    size,
                    digest,
                },
                InitialFact {
                    path: "/other",
                    size,
                    digest,
                },
            ],
            initial_chunk_faults: ["/file", "/other"]
                .into_iter()
                .map(|path| {
                    (
                        path,
                        ChunkFault {
                            oid: String::new(),
                            size,
                            pattern: pattern.clone(),
                            mode: RangeMode::Good,
                            requests: requests.clone(),
                        },
                    )
                })
                .collect(),
        },
    )
    .await;
    fixture.digest = digest;
    let other = oid_for(&fixture, "/other").await;
    fixture.counts.reset();
    let map = fixture.map("/file").await;
    assert_eq!(map["map"]["file_size"], size.to_string());
    fixture.counts.assert(1, size as usize);
    let map_id = map["map"]["map_id"].as_str().unwrap();
    fixture.counts.reset();
    super::persisted_chunk_maps::assert_three_page_proofs_and_selected_sibling_faults(
        &fixture, map_id, digest, &pattern,
    )
    .await;
    // Each distinct OID earns its own full-stream receipt before map reuse.
    assert_eq!(fixture.map("/other").await["map"], map["map"]);
    fixture.counts.assert(1, size as usize);
    fixture.counts.reset();
    // Equal content map sharing never carries the first source's OID.
    let body = request("/other", digest, map_id, 512);
    assert_chunk(
        fixture
            .send_retrying("POST", "chunks", || Body::from(body.to_string()))
            .await,
        &body,
        &pattern[..7],
        512,
    )
    .await;
    assert_eq!(
        requests.lock().unwrap().as_slice(),
        &[(other.clone(), 512 * CHUNK_SIZE as u64, size)]
    );
    assert_eq!(fixture.counts.whole.load(Ordering::SeqCst), 0);
    assert_eq!(fixture.counts.range.load(Ordering::SeqCst), 1);
    assert_eq!(fixture.counts.bytes.load(Ordering::SeqCst), 7);
    for (index, encoding) in [(0, "identity"), (511, "zstd")] {
        let mut full = request("/other", digest, map_id, index);
        full["encoding"] = json!(encoding);
        fixture.counts.reset();
        assert_chunk(
            fixture
                .send_retrying("POST", "chunks", || Body::from(full.to_string()))
                .await,
            &full,
            &pattern,
            index,
        )
        .await;
        assert_eq!(fixture.counts.whole.load(Ordering::SeqCst), 0);
        assert_eq!(fixture.counts.range.load(Ordering::SeqCst), 1);
        assert_eq!(
            fixture.counts.bytes.load(Ordering::SeqCst),
            CHUNK_SIZE as usize
        );
        assert_eq!(
            requests.lock().unwrap().last().unwrap(),
            &(
                other.clone(),
                index * CHUNK_SIZE as u64,
                (index + 1) * CHUNK_SIZE as u64
            )
        );
    }
    for (mode, status, code, bytes) in [
        (RangeMode::WrongMeta, 502, "INTEGRITY_ERROR", 0),
        (RangeMode::WrongDigest, 502, "INTEGRITY_ERROR", 7),
        (RangeMode::Truncated, 502, "INTEGRITY_ERROR", 6),
        (RangeMode::TooLong, 502, "INTEGRITY_ERROR", 8),
        (RangeMode::LateError, 503, "OBJECT_UNAVAILABLE", 7),
        (RangeMode::Unsupported, 400, "RANGE_NOT_SUPPORTED", 0),
        (RangeMode::WrongOffset, 502, "INTEGRITY_ERROR", 0),
        (RangeMode::Missing, 503, "OBJECT_UNAVAILABLE", 0),
    ] {
        fixture.counts.chunk_faults.lock().unwrap()[1].mode = mode;
        fixture.counts.reset();
        error(
            fixture
                .send("POST", "chunks", Body::from(body.to_string()))
                .await,
            status,
            code,
            false,
        )
        .await;
        assert_eq!(fixture.counts.whole.load(Ordering::SeqCst), 0);
        assert_eq!(fixture.counts.range.load(Ordering::SeqCst), 1);
        assert_eq!(fixture.counts.bytes.load(Ordering::SeqCst), bytes);
    }
    fixture.counts.chunk_faults.lock().unwrap()[1].mode = RangeMode::LateError;
    let first = request("/file", digest, map_id, 0);
    let batch = json!({"items":[first["items"][0],body["items"][0]],"encoding":"identity"});
    fixture.counts.reset();
    error(
        fixture
            .send("POST", "chunks", Body::from(batch.to_string()))
            .await,
        503,
        "OBJECT_UNAVAILABLE",
        false,
    )
    .await;
    assert_eq!(fixture.counts.whole.load(Ordering::SeqCst), 0);
    assert_eq!(fixture.counts.range.load(Ordering::SeqCst), 2);
    assert_eq!(
        fixture.counts.bytes.load(Ordering::SeqCst),
        CHUNK_SIZE as usize + 7
    );
    let entered = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    let drops = Arc::new(AtomicUsize::new(0));
    fixture.counts.chunk_faults.lock().unwrap()[1].mode = RangeMode::Held {
        entered: entered.clone(),
        release: release.clone(),
        drops: drops.clone(),
    };
    // FIX-OX-26: a held-range request can surface the documented transient
    // `503 TEMPORARY_UNAVAILABLE` while the source settles under a heavy
    // parallel full-suite load; retry it so the range is eventually entered.
    // `oneshot` for the held range does not resolve until release, so the
    // wrapper simply awaits it (and the `entered` notification fires) once the
    // range is actually reached.
    let task = tokio::spawn({
        let app = fixture.app.clone();
        let snapshot = fixture.snapshot.clone();
        let lease = fixture.lease.clone();
        let body = body.clone();
        super::retrying(move || {
            let request = Request::builder()
                .method("POST")
                .uri(format!("/api/v2/snapshots/{snapshot}/chunks"))
                .header("authorization", format!("Bearer {TOKEN}"))
                .header("x-mega-snapshot-lease", &lease)
                .header("content-type", "application/json")
                .body(Body::from(body.to_string()))
                .unwrap();
            let app = app.clone();
            async move { app.oneshot(request).await.unwrap() }
        })
    });
    timeout(Duration::from_secs(600), entered.notified())
        .await
        .unwrap();
    task.abort();
    assert!(task.await.err().unwrap().is_cancelled());
    assert_eq!(drops.load(Ordering::SeqCst), 1);
    fixture.counts.chunk_faults.lock().unwrap()[1].mode = RangeMode::Good;
    assert_chunk(
        fixture
            .send_retrying("POST", "chunks", || Body::from(body.to_string()))
            .await,
        &body,
        &pattern[..7],
        512,
    )
    .await;
    // Revocation while the range is held is a pre-header 410 JSON response.
    fixture.counts.chunk_faults.lock().unwrap()[1].mode = RangeMode::Held {
        entered: entered.clone(),
        release: release.clone(),
        drops: drops.clone(),
    };
    let task = tokio::spawn(fixture.app.clone().oneshot(fixture.request(
        "POST",
        "chunks",
        Body::from(body.to_string()),
    )));
    timeout(Duration::from_secs(600), entered.notified())
        .await
        .unwrap();
    let revoked = fixture
        .app
        .clone()
        .oneshot(
            Request::builder()
                .method("DELETE")
                .uri(format!("/api/v2/snapshots/leases/{}", fixture.lease))
                .header("authorization", format!("Bearer {TOKEN}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(revoked.status(), 200);
    release.notify_one();
    error(
        timeout(Duration::from_secs(10), task)
            .await
            .unwrap()
            .unwrap()
            .unwrap(),
        410,
        "LEASE_EXPIRED",
        false,
    )
    .await;
    assert_eq!(drops.load(Ordering::SeqCst), 2);
}

#[tokio::test]
async fn mst2_chunk_batch_live_budget_and_invalid_later_path_reject_before_body_io() {
    let size = 512 * CHUNK_SIZE as u64;
    let sources: Vec<_> = ["/file", "/one", "/two"]
        .into_iter()
        .enumerate()
        .map(|(index, path)| {
            let pattern = Bytes::from(vec![index as u8 + 11; CHUNK_SIZE as usize]);
            let mut hash = Sha256::new();
            for _ in 0..512 {
                hash.update(&pattern);
            }
            let digest = hash.finalize().into();
            (path, pattern, digest)
        })
        .collect();
    let requests = Arc::new(std::sync::Mutex::new(Vec::new()));
    let fixture = Fixture::new_rooted_with_options(
        &[
            ("one".to_string(), vec![11; 4096]),
            ("two".to_string(), vec![12; 4096]),
        ],
        FixtureOptions {
            initial_facts: sources
                .iter()
                .map(|(path, _, digest)| InitialFact {
                    path,
                    size,
                    digest: *digest,
                })
                .collect(),
            initial_chunk_faults: sources
                .iter()
                .map(|(path, pattern, _)| {
                    (
                        *path,
                        ChunkFault {
                            oid: String::new(),
                            size,
                            pattern: pattern.clone(),
                            mode: RangeMode::Good,
                            requests: requests.clone(),
                        },
                    )
                })
                .collect(),
            ..Default::default()
        },
    )
    .await;
    let budget = crate::ceres::snapshot::content_budget::MemoryBudget::new(1024 * 1024);
    let repository = crate::jupiter::storage::native_chunk_map::PostgresChunkMapRepository::new(
        fixture
            .state
            .storage
            .mono_storage()
            .get_connection()
            .clone(),
    )
    .await
    .unwrap()
    .with_test_budget(budget.clone());
    assert!(
        fixture
            .state
            .storage
            .native_chunk_maps
            .set(repository)
            .is_ok()
    );
    let mut items = Vec::new();
    for (index, (path, _, digest)) in sources.iter().enumerate() {
        items.push(
            request(
                path,
                *digest,
                &format!("sha256:{}", hex_of(&[index as u8 + 1; 32])),
                0,
            )["items"][0]
                .clone(),
        );
    }
    fixture.counts.reset();
    error(
        fixture
            .send(
                "POST",
                "chunks",
                Body::from(json!({"items":items,"encoding":"identity"}).to_string()),
            )
            .await,
        413,
        "LIMIT_EXCEEDED",
        false,
    )
    .await;
    fixture.counts.assert(0, 0);
    assert_eq!(budget.used(), 0);
    let fixture = Fixture::new().await;
    let mut body = fixture.chunk_body("/file", &format!("sha256:{}", hex_of(&[1; 32])), "0");
    let mut invalid = body["items"][0].clone();
    invalid["path"] = json!("/absent");
    body["items"].as_array_mut().unwrap().push(invalid);
    error(
        fixture
            .send_retrying("POST", "chunks", || Body::from(body.to_string()))
            .await,
        404,
        "PATH_NOT_FOUND",
        false,
    )
    .await;
    fixture.counts.assert(0, 0);
}

#[tokio::test]
async fn mst2_budgeted_chunk_body_preserves_per_frame_revocation_and_no_end() {
    let fixture = Fixture::new().await;
    let map = fixture.map("/file").await;
    let map_id = map["map"]["map_id"].as_str().unwrap();
    let mut body = fixture.chunk_body("/file", map_id, "0");
    body["items"]
        .as_array_mut()
        .unwrap()
        .push(fixture.chunk_body("/file", map_id, "1")["items"][0].clone());
    let response = fixture
        .send("POST", "chunks", Body::from(body.to_string()))
        .await;
    assert_eq!(response.status(), 200);
    let mut data = response.into_body().into_data_stream();
    let first = data.next().await.unwrap().unwrap();
    let (frame, consumed) = mst2_codec::treeframe::parse_frame(&first).unwrap();
    assert_eq!(consumed, first.len());
    let Frame::Chunk(chunk) = frame else {
        panic!("first DATA must contain exactly one CHUNK frame");
    };
    assert_eq!(format!("sha256:{}", hex_of(&chunk.map_id)), map_id);
    assert_eq!(chunk.file_content_id, fixture.digest);
    assert_eq!(chunk.chunk_index, 0);
    assert_eq!(chunk.chunk_bytes, fixture.raw[..CHUNK_SIZE as usize]);
    let received = first.to_vec();
    let revoked = fixture
        .app
        .clone()
        .oneshot(
            Request::builder()
                .method("DELETE")
                .uri(format!("/api/v2/snapshots/leases/{}", fixture.lease))
                .header("authorization", format!("Bearer {TOKEN}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(revoked.status(), 200);
    assert!(data.next().await.unwrap().is_err());
    assert!(data.next().await.is_none());
    assert!(matches!(
        parse_stream(&received),
        Err(mst2_codec::CodecError::BadOrdering(
            "stream missing END/ERROR frame"
        ))
    ));
}
