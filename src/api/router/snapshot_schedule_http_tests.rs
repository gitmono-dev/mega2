use super::*;

fn switches(fixture: &Fixture, enabled: bool, hints: bool) {
    let mut config = (*fixture.state.storage.config()).clone();
    config.git.push_auth = Some(crate::config::PushAuth::None);
    config.git.ssh_receive_pack = Some(false);
    config.cedar.enforcement = "off".into();
    config.mst2.scheduling_enabled = enabled;
    config.mst2.region_hints_enabled = hints;
    fixture
        .state
        .storage
        .config_handle()
        .reload(config)
        .unwrap();
}

#[tokio::test]
async fn scheduling_off_preserves_protocol_output_on_fixed_storage() {
    // All 32 requests compare the same snapshot and lease, even on slow CI hosts.
    let fixture = Fixture::new_rooted_with_options(
        &[],
        FixtureOptions {
            lease_seconds: Some(3600),
            ..Default::default()
        },
    )
    .await;
    let map = fixture.map("/file").await;
    let id = map["map"]["map_id"].as_str().unwrap();
    let mut chunks = fixture.chunk_body("/file", id, "0");
    chunks["items"]
        .as_array_mut()
        .unwrap()
        .push(fixture.chunk_body("/file", id, "1")["items"][0].clone());
    let objects = json!({"items":[{"path":"/link","expected_digest":format!("sha256:{}",hex_of(&digest(b"file")))}]}).to_string();
    for (method, target, input, status) in [
        ("GET", "directory?path=/nested", String::new(), 200),
        (
            "POST",
            "metadata/pages",
            r#"{"items":[{"directory_path":"/"}]}"#.into(),
            200,
        ),
        ("POST", "lookup", r#"{"paths":["/file"]}"#.into(), 200),
        ("GET", "blob?path=/file", String::new(), 200),
        ("POST", "objects", objects, 200),
        ("POST", "chunks", chunks.to_string(), 200),
        (
            "POST",
            "objects",
            r#"{"items":[{"path":"/link","expected_digest":"wrong"}]}"#.into(),
            409,
        ),
        (
            "POST",
            "chunks",
            fixture.chunk_body("/file", id, "3").to_string(),
            400,
        ),
    ] {
        let mut baseline = None;
        for (enabled, hydrate) in [(false, false), (true, false), (true, true), (false, true)] {
            switches(&fixture, enabled, false);
            fixture.counts.reset();
            let response = fixture
                .oneshot_retrying(|| {
                    let mut req = fixture.request(method, target, Body::from(input.clone()));
                    req.headers_mut()
                        .insert("x-request-id", "wire-equality".parse().unwrap());
                    if hydrate {
                        req.headers_mut()
                            .insert("x-mega-work-class", "full-hydrate".parse().unwrap());
                    }
                    req
                })
                .await;
            let (parts, body) = response.into_parts();
            let bytes = to_bytes(body, 4 * 1024 * 1024).await.unwrap();
            assert_eq!(parts.status.as_u16(), status, "{target}");
            if target == "chunks" && status == 200 {
                assert_eq!(
                    fixture.counts.range.load(Ordering::SeqCst),
                    if enabled { 1 } else { 2 }
                );
            }
            let actual = (parts.status, parts.headers, bytes);
            assert_eq!(
                baseline.get_or_insert_with(|| actual.clone()),
                &actual,
                "{target}"
            );
        }
    }
}

#[tokio::test]
async fn region_hints_require_exact_authorized_members() {
    let fixture = Fixture::new().await;
    error(
        fixture
            .send("GET", "region-hints?path=/", Body::empty())
            .await,
        404,
        "PATH_NOT_FOUND",
        false,
    )
    .await;
    switches(&fixture, true, true);
    let hints = success_json(
        fixture
            .send_retrying("GET", "region-hints?path=/", Body::empty)
            .await,
    )
    .await;
    assert!(!hints.to_string().contains("namespace_view"));
    fixture.counts.assert(0, 0);
    let mut items = hints["regions"][0]["members"].as_array().unwrap().clone();
    assert_eq!(items.len(), 2);
    assert_eq!(
        fixture
            .send_retrying("POST", "objects", || Body::from(
                json!({"items":items}).to_string()
            ))
            .await
            .status(),
        200
    );
    fixture.counts.reset();
    items[1]["path"] = json!("/../outside");
    error(
        fixture
            .send(
                "POST",
                "objects",
                Body::from(json!({"items":items}).to_string()),
            )
            .await,
        400,
        "SCOPE_INVALID",
        false,
    )
    .await;
    error(
        fixture
            .send("POST", "objects", Body::from(r#"{"region_id":"anything"}"#))
            .await,
        400,
        "INVALID_REQUEST",
        false,
    )
    .await;
    let mut unauthorized = fixture.request("GET", "region-hints?path=/", Body::empty());
    unauthorized.headers_mut().remove("authorization");
    error(
        fixture.app.clone().oneshot(unauthorized).await.unwrap(),
        401,
        "UNAUTHENTICATED",
        false,
    )
    .await;
    fixture.counts.assert(0, 0);
}

#[tokio::test]
async fn mixed_cache_and_scheduling_splits_ranges_with_fresh_stream_ids() {
    let raw: Vec<u8> = (0..(3 * CHUNK_SIZE as usize))
        .map(|i| (((i / CHUNK_SIZE as usize) + 1) * 37 + (i % 251)) as u8)
        .collect();
    let expected_digest = format!("sha256:{}", hex_of(&digest(&raw)));
    let mut fixture = Fixture::new_in_publication_mode_with_options(
        false,
        0,
        &[("three-chunks.bin".to_string(), raw.clone())],
        false,
        true,
        FixtureOptions {
            lease_seconds: Some(3600),
            ..Default::default()
        },
    )
    .await;
    let mut cfg = (*fixture.state.storage.config()).clone();
    cfg.git.push_auth = Some(crate::config::PushAuth::None);
    cfg.git.ssh_receive_pack = Some(false);
    cfg.cedar.enforcement = "off".into();
    cfg.mst2.scheduling_enabled = true;
    cfg.mst2.region_hints_enabled = true;
    cfg.mst2.prefetch_streams = 1;
    cfg.mst2.frame_cache_bytes = 8 * 1024 * 1024;
    let conn = Arc::new(
        fixture
            .state
            .storage
            .mono_storage()
            .get_connection()
            .clone(),
    );
    let mut storage = crate::jupiter::storage::Storage::new_with_connection(
        Arc::new(cfg),
        conn,
        fixture.state.storage.git_service.obj_storage.clone(),
    )
    .await
    .unwrap();
    storage.git_service = GitService {
        obj_storage: fixture.state.storage.git_service.obj_storage.clone(),
    };
    fixture.state.entity_store = storage.entity_store.clone();
    fixture.state.storage = storage;
    fixture.app = Router::new().nest(
        "/api/v2",
        routers(fixture.state.clone()).with_state(fixture.state.clone()),
    );

    let map = fixture.map("/three-chunks.bin").await;
    let map_id = map["map"]["map_id"].as_str().unwrap().to_string();
    let chunk_item = |index: u64| {
        json!({
            "path": "/three-chunks.bin",
            "expected_digest": expected_digest,
            "map_id": map_id,
            "chunk_index": index.to_string(),
        })
    };

    let warm_body = json!({"items": [chunk_item(1)], "encoding": "identity"}).to_string();
    let warm_res = fixture
        .send_retrying("POST", "chunks", || Body::from(warm_body.clone()))
        .await;
    assert_eq!(warm_res.status(), 200);
    let warm_wire = to_bytes(warm_res.into_body(), 2 * 1024 * 1024)
        .await
        .unwrap();
    let warm_frames = parse_stream(&warm_wire).unwrap();
    assert_eq!(warm_frames.len(), 2);
    let warm_stream_id = u32::from_le_bytes(warm_wire[20..24].try_into().unwrap());

    fixture.counts.reset();
    let hits_before = fixture.state.storage.frame_cache.hits();
    let mixed_body = json!({
        "items": [chunk_item(0), chunk_item(1), chunk_item(2)],
        "encoding": "identity"
    })
    .to_string();
    let mixed_res = fixture
        .send_retrying("POST", "chunks", || Body::from(mixed_body.clone()))
        .await;
    assert_eq!(mixed_res.status(), 200);
    assert_eq!(
        fixture.counts.range.load(Ordering::SeqCst),
        2,
        "cached middle chunk must split uncached 0 and 2 into 2 separate range reads"
    );
    assert_eq!(fixture.state.storage.frame_cache.hits(), hits_before + 1);

    let mixed_wire = to_bytes(mixed_res.into_body(), 4 * 1024 * 1024)
        .await
        .unwrap();
    let mixed_frames = parse_stream(&mixed_wire).unwrap();
    let [
        Frame::Chunk(c0),
        Frame::Chunk(c1),
        Frame::Chunk(c2),
        Frame::End(_),
    ] = mixed_frames.as_slice()
    else {
        panic!("expected 3 CHUNK frames + END frame");
    };
    let cs = CHUNK_SIZE as usize;
    assert_eq!(c0.chunk_index, 0);
    assert_eq!(c0.chunk_bytes, raw[..cs]);
    assert_eq!(c1.chunk_index, 1);
    assert_eq!(c1.chunk_bytes, raw[cs..2 * cs]);
    assert_eq!(c2.chunk_index, 2);
    assert_eq!(c2.chunk_bytes, raw[2 * cs..3 * cs]);

    let mixed_stream_id = u32::from_le_bytes(mixed_wire[20..24].try_into().unwrap());
    assert_ne!(mixed_stream_id, warm_stream_id);
    let mut offset = 0usize;
    while offset < mixed_wire.len() {
        let len =
            u32::from_le_bytes(mixed_wire[offset + 12..offset + 16].try_into().unwrap()) as usize;
        let frame_sid =
            u32::from_le_bytes(mixed_wire[offset + 20..offset + 24].try_into().unwrap());
        assert_eq!(frame_sid, mixed_stream_id);
        offset += 64 + len;
    }

    let dir_res = fixture
        .send_retrying("GET", "directory?path=/nested", Body::empty)
        .await;
    assert_eq!(dir_res.status(), 200);
}
