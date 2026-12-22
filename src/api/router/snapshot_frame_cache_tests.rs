use super::*;
use crate::ceres::snapshot::frame_cache::FrameCache;

async fn cached_fixture() -> Fixture {
    let mut fixture = Fixture::new_rooted_with_options(
        &[],
        FixtureOptions {
            lease_seconds: Some(3600),
            ..Default::default()
        },
    )
    .await;
    let mut config = fixture.state.storage.config().mst2.clone();
    config.frame_cache_bytes = 8 * 1024 * 1024;
    fixture.state.storage.frame_cache = Arc::new(FrameCache::new(&config));
    fixture.app = Router::new().nest(
        "/api/v2",
        routers(fixture.state.clone()).with_state(fixture.state.clone()),
    );
    fixture
}

async fn request(fixture: &Fixture, route: &str, body: &[u8], id: &str) -> Bytes {
    let response = fixture
        .oneshot_retrying(|| {
            let mut request = fixture.request("POST", route, Body::from(body.to_owned()));
            request
                .headers_mut()
                .insert("x-request-id", id.parse().unwrap());
            request
        })
        .await;
    assert_eq!(response.status(), 200, "{route}");
    assert_eq!(response.headers()["x-request-id"], id);
    assert_eq!(response.headers()["x-mega-snapshot-id"], fixture.snapshot);
    assert_eq!(
        response.headers()["x-mega-request-digest"],
        format!("sha256:{}", hex_of(&digest(body)))
    );
    let bytes = to_bytes(response.into_body(), 4 * 1024 * 1024)
        .await
        .unwrap();
    let frames = parse_stream(&bytes).unwrap();
    assert!(
        matches!(frames.last(), Some(Frame::End(end)) if end.request_body_sha256 == digest(body))
    );
    bytes
}

fn payloads(mut bytes: &[u8]) -> Vec<&[u8]> {
    let mut payloads = Vec::new();
    while bytes[6] != mst2_codec::treeframe::KIND_END {
        let size = u32::from_le_bytes(bytes[12..16].try_into().unwrap()) as usize;
        payloads.push(&bytes[64..64 + size]);
        bytes = &bytes[64 + size..];
    }
    payloads
}

#[tokio::test]
async fn repeat_meta_object_and_chunk_reads_rebind_headers_and_end() {
    let fixture = cached_fixture().await;
    let map = fixture.map("/file").await;
    let id = map["map"]["map_id"].as_str().unwrap();
    let mut chunks = fixture.chunk_body("/file", id, "0");
    chunks["items"]
        .as_array_mut()
        .unwrap()
        .push(fixture.chunk_body("/file", id, "1")["items"][0].clone());
    let cache = &fixture.state.storage.frame_cache;
    for (route, mut value) in [
        ("metadata/pages", json!({"items":[{"directory_path":"/"}]})),
        (
            "objects",
            json!({"items":[{"path":"/link","expected_digest":format!("sha256:{}", hex_of(&digest(b"file")))}]}),
        ),
        ("chunks", chunks),
    ] {
        for encoding in ["identity", "zstd"] {
            value["encoding"] = json!(encoding);
            let body = serde_json::to_vec(&value).unwrap();
            let pretty = serde_json::to_vec_pretty(&value).unwrap();
            let cold = request(&fixture, route, &body, "cold").await;
            let before = cache.hits();
            fixture.counts.reset();
            let warm = request(&fixture, route, &body, "warm").await;
            let rebound = request(&fixture, route, &pretty, "different").await;
            let units = payloads(&cold);
            assert!(!units.is_empty());
            assert!(cache.hits() >= before + 2 * units.len() as u64);
            assert_eq!(payloads(&warm), units);
            assert_eq!(payloads(&rebound), units);
            assert_ne!(cold[20..24], warm[20..24]);
            assert_ne!(warm[20..24], rebound[20..24]);
            fixture.counts.assert(0, 0);
        }
    }
}

#[tokio::test]
async fn object_subset_and_denied_nested_read_do_not_reuse_warm_superset() {
    let mut fixture = cached_fixture().await;
    let item = |path: &str, raw: &[u8]| json!({"path":path, "expected_digest":format!("sha256:{}", hex_of(&digest(raw)))});
    let link = item("/link", b"file");
    let both = json!({"items":[item("/empty",b""), link]}).to_string();
    let one = json!({"items":[link]}).to_string();
    request(&fixture, "objects", both.as_bytes(), "both").await;
    let cache = fixture.state.storage.frame_cache.clone();
    let before = cache.hits();
    let subset = request(&fixture, "objects", one.as_bytes(), "one").await;
    assert_eq!(cache.hits(), before);
    let frames = parse_stream(&subset).unwrap();
    assert!(
        matches!(&frames[0], Frame::Object(batch) if batch.objects == [(digest(b"file"),b"file".to_vec())])
    );
    assert_eq!(frames.len(), 2);
    let route = "metadata/pages";
    let body = br#"{"items":[{"directory_path":"/nested"}]}"#;
    request(&fixture, route, body, "nested").await;
    crate::api::router::snapshot_router::request_tests::session_reader(&mut fixture.state, true);
    let app = Router::new().nest(
        "/api/v2",
        routers(fixture.state.clone()).with_state(fixture.state.clone()),
    );
    let mut req = fixture.request("POST", route, Body::from(&body[..]));
    req.headers_mut().remove("authorization");
    req.headers_mut()
        .insert("cookie", "session=test".parse().unwrap());
    error(
        app.oneshot(req).await.unwrap(),
        403,
        "SCOPE_FORBIDDEN",
        false,
    )
    .await;
    assert_eq!(cache.hits(), before);
}

fn data_flags(mut bytes: &[u8]) -> Vec<u8> {
    let mut flags = Vec::new();
    while bytes[6] != mst2_codec::treeframe::KIND_END {
        let size = u32::from_le_bytes(bytes[12..16].try_into().unwrap()) as usize;
        flags.push(bytes[7]);
        bytes = &bytes[64 + size..];
    }
    flags
}

/// GC-05 (spec 16 §6, frame fallback; spec 10 §3): evicted or missing
/// cached frame payloads never reach the client as an error, a gap or a short
/// read. The same members are rebuilt from the fixed view and the
/// identity-encoded payloads are byte-identical.
#[tokio::test]
async fn gc_05_evicted_frames_rebuild_identical_identity_bytes() {
    let fixture = cached_fixture().await;
    let map = fixture.map("/file").await;
    let id = map["map"]["map_id"].as_str().unwrap();
    let mut chunks = fixture.chunk_body("/file", id, "0");
    chunks["encoding"] = json!("identity");
    let cache = fixture.state.storage.frame_cache.clone();
    for (route, value) in [
        (
            "metadata/pages",
            json!({"items":[{"directory_path":"/"}],"encoding":"identity"}),
        ),
        (
            "objects",
            json!({"items":[{"path":"/link","expected_digest":format!("sha256:{}", hex_of(&digest(b"file")))}],"encoding":"identity"}),
        ),
        ("chunks", chunks.clone()),
    ] {
        let body = serde_json::to_vec(&value).unwrap();
        let cold = request(&fixture, route, &body, "cold").await;
        let units: Vec<Vec<u8>> = payloads(&cold).iter().map(|p| p.to_vec()).collect();
        assert!(!units.is_empty(), "{route}");
        let hits = cache.hits();
        request(&fixture, route, &body, "warm").await;
        assert!(
            cache.hits() >= hits + units.len() as u64,
            "{route} was cached"
        );

        assert!(cache.evict_all() >= units.len(), "{route}");
        let (hits, misses) = (cache.hits(), cache.misses());
        let rebuilt = request(&fixture, route, &body, "rebuilt").await;
        let rebuilt_units: Vec<Vec<u8>> = payloads(&rebuilt).iter().map(|p| p.to_vec()).collect();
        assert_eq!(rebuilt_units, units, "{route} rebuilt identical bytes");
        assert!(
            data_flags(&rebuilt).iter().all(|flag| *flag == 0),
            "{route} identity"
        );
        assert_eq!(
            cache.hits(),
            hits,
            "{route} served nothing from the evicted cache"
        );
        assert!(cache.misses() >= misses + units.len() as u64, "{route}");
        // The rebuild refilled the cache for the next reader.
        let hits = cache.hits();
        let warm = request(&fixture, route, &body, "warm-again").await;
        assert_eq!(
            payloads(&warm)
                .iter()
                .map(|p| p.to_vec())
                .collect::<Vec<_>>(),
            units
        );
        assert!(cache.hits() > hits, "{route}");
    }
}
