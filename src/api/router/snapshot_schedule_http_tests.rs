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
    let fixture = Fixture::new().await;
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
