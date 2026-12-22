//! NS-01..10 and ING-01..10. Run with the normal isolated PostgreSQL fixture.
//! All reads below pass through the real snapshot authentication middleware.
use std::collections::{BTreeMap, BTreeSet};

use git_internal::internal::metadata::EntryMeta;
use mst2_codec::{
    metapage::{Page, page_id},
    namespace::{BindingPolicy, NamespaceBinding, SourceSnapshot},
};

use super::*;
use crate::{
    ceres::snapshot::{
        descriptor::NamespaceReadiness,
        namespace::NamespaceError,
        pages::{base64_of, build_directory_page, scoped_proof_pages},
        runtime::runtime,
        view::abs_view_path,
    },
    jupiter::{
        storage::{composite_namespace::NamespaceMount, fixed_projection::ProjectionDb},
        utils::converter::IntoGitModel,
    },
};

const SOURCE: &str = "22222222-2222-4222-8222-222222222222";
const REPO: i64 = 1793;

async fn import(f: &Fixture, version: &str) -> SourceSnapshot {
    let storage = &f.state.storage;
    let mono = storage.mono_storage();
    let db = mono.get_connection();
    if crate::git_repo::Entity::find_by_id(REPO)
        .one(db)
        .await
        .unwrap()
        .is_none()
    {
        let now = chrono::Utc::now().naive_utc();
        storage
            .git_db_storage()
            .save_git_repo(crate::git_repo::Model {
                id: REPO,
                repo_path: "/vendor/source".into(),
                repo_name: "source".into(),
                created_at: now,
                updated_at: now,
            })
            .await
            .unwrap();
    }
    let raw = storage
        .git_service
        .save_object_from_raw(Bytes::copy_from_slice(version.as_bytes()))
        .await
        .unwrap();
    let raw = ObjectHash::from_hex_for_kind(HashKind::Sha1, &raw).unwrap();
    let fixed = ObjectHash::from_hex_for_kind(HashKind::Sha1, &f.oid).unwrap();
    let stable = tree(vec![item(TreeItemMode::Blob, fixed, "large")]);
    let changed = tree(vec![item(TreeItemMode::Blob, raw, "value")]);
    let src = tree(vec![
        item(TreeItemMode::Tree, changed.id, "changed"),
        item(TreeItemMode::Tree, stable.id, "stable"),
        item(TreeItemMode::Blob, raw, "value"),
    ]);
    let inner = tree(vec![
        item(TreeItemMode::Blob, fixed, "hidden"),
        item(TreeItemMode::Tree, src.id, "src"),
    ]);
    let root = tree(vec![
        item(TreeItemMode::Tree, inner.id, "inner"),
        item(TreeItemMode::Blob, fixed, "outside"),
    ]);
    let commit = Commit::from_tree_id_with_kind(HashKind::Sha1, root.id, vec![], version).unwrap();
    let source = SourceSnapshot::new(
        SOURCE.into(),
        "/inner".into(),
        commit.id.to_string(),
        inner.id.to_string(),
    )
    .unwrap();
    for dir in [root, inner, src, changed, stable] {
        if storage
            .git_db_storage()
            .get_tree_by_hash(REPO, &dir.id.to_string())
            .await
            .unwrap()
            .is_none()
        {
            let mut row = dir.into_git_model(EntryMeta::new());
            row.repo_id = REPO;
            row.into_active_model().insert(db).await.unwrap();
        }
    }
    let mut row = commit.into_git_model(EntryMeta::new());
    row.repo_id = REPO;
    row.into_active_model().insert(db).await.unwrap();
    source
}

fn mount(path: &str, source: &SourceSnapshot, sub: &str, policy: BindingPolicy) -> NamespaceMount {
    NamespaceMount {
        binding: NamespaceBinding::new(path.into(), source.clone(), sub.into(), policy).unwrap(),
        repo_id: Some(REPO),
    }
}
fn mutable(path: &str, source: &SourceSnapshot) -> NamespaceMount {
    mount(path, source, "src", BindingPolicy::Mutable)
}

async fn resolve(f: &Fixture, scope: &str, view: Option<&str>) -> Response {
    let target = match view {
        Some(id) => json!({"kind":"view","view_id":id}),
        None => json!({"kind":"latest"}),
    };
    f.app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/v2/snapshots/resolve")
                .header("authorization", format!("Bearer {TOKEN}"))
                .header("content-type", "application/json")
                .body(Body::from(
                    json!({"target":target,"scope":scope}).to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap()
}

async fn select(f: &mut Fixture, scope: &str, view: Option<&str>) -> Value {
    let resolved = success_json(resolve(f, scope, view).await).await;
    f.snapshot = resolved["descriptor"]["snapshot_id"]
        .as_str()
        .unwrap()
        .into();
    f.lease = resolved["lease_id"].as_str().unwrap().into();
    let descriptor = success_json(f.send("GET", "descriptor", Body::empty()).await).await;
    assert_eq!(descriptor["descriptor"], resolved["descriptor"]);
    resolved
}
async fn publish(f: &Fixture, inputs: Vec<NamespaceMount>) -> String {
    let storage = &f.state.storage;
    let candidate = storage.stage_namespace(inputs).await.unwrap();
    assert_eq!(
        storage
            .publish_namespace(&candidate.view_id, None)
            .await
            .unwrap(),
        1
    );
    candidate.view_id
}
async fn lookup(f: &Fixture, paths: &[&str]) -> Value {
    success_json(
        f.send(
            "POST",
            "lookup",
            Body::from(json!({"paths":paths}).to_string()),
        )
        .await,
    )
    .await["results"]
        .clone()
}
async fn body(response: Response) -> Bytes {
    assert_eq!(response.status(), 200);
    to_bytes(response.into_body(), 8 * 1024 * 1024)
        .await
        .unwrap()
}
async fn blob(f: &Fixture, path: &str) -> Bytes {
    body(
        f.send("GET", &format!("blob?path={path}"), Body::empty())
            .await,
    )
    .await
}

#[tokio::test]
async fn ns_01_native_identity_and_ns_02_attestation_do_not_advance_latest() {
    let mut f = Fixture::new().await;
    let native = f.snapshot.clone();
    let source = import(&f, "attest").await;
    let candidate = f
        .state
        .storage
        .stage_namespace(vec![mutable("/lib", &source)])
        .await
        .unwrap();
    assert_eq!(
        f.state
            .storage
            .namespace_readiness(&candidate.view_id)
            .await
            .unwrap(),
        NamespaceReadiness {
            bindings: true,
            immutable_release: true
        }
    );
    assert_eq!(
        resolve(&f, "/lib", Some(&candidate.view_id)).await.status(),
        404
    );
    select(&mut f, "/project", None).await;
    assert_eq!(f.snapshot, native);
    let caps = success_json(
        f.app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v2/snapshots/capabilities")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap(),
    )
    .await;
    assert_eq!(caps["features"].as_object().unwrap().len(), 10);
    assert!(caps["features"].get("bindings").is_none());
    assert!(caps["features"].get("immutable_release").is_none());
}

#[tokio::test]
async fn ns_03_scoped_import_subpath_and_ns_04_component_longest_prefix() {
    let mut f = Fixture::new().await;
    let a = import(&f, "outer").await;
    let b = import(&f, "inner").await;
    let view = publish(&f, vec![mutable("/lib", &a), mutable("/lib/changed", &b)]).await;
    let resolved = select(&mut f, "/", None).await;
    assert_eq!(resolved["descriptor"]["namespace_view_id"], view);
    let results = lookup(
        &f,
        &[
            "/lib",
            "/lib/stable",
            "/lib/hidden",
            "/library",
            "/lib/outside",
            "/lib/src",
        ],
    )
    .await;
    assert_eq!(results[0]["node"]["node_class"], "aggregate");
    assert_eq!(results[1]["node"]["node_class"], "import_tree");
    for i in 2..6 {
        assert_eq!(results[i]["status"], "absent");
    }
    assert_eq!(blob(&f, "/lib/value").await, "outer");
    assert_eq!(blob(&f, "/lib/changed/value").await, "inner");
}

#[tokio::test]
async fn ns_05_missing_file_subpaths_and_false_scope_attestation_fail_closed() {
    let f = Fixture::new().await;
    let source = import(&f, "subpath").await;
    for sub in ["missing", "src/value", "src/value/deeper"] {
        let result = f
            .state
            .storage
            .stage_namespace(vec![mount("/lib", &source, sub, BindingPolicy::Mutable)])
            .await;
        assert!(
            matches!(result,Err(NamespaceError::SourceSubpathNotDirectory(path)) if path=="/lib")
        );
    }
    let wrong = SourceSnapshot::new(
        SOURCE.into(),
        "/".into(),
        source.commit_oid().into(),
        source.root_tree_oid().into(),
    )
    .unwrap();
    assert!(
        f.state
            .storage
            .stage_namespace(vec![mutable("/lib", &wrong)])
            .await
            .is_err()
    );
    assert_eq!(
        success_json(resolve(&f, "/project", None).await).await["descriptor"]["snapshot_id"],
        f.snapshot
    );
}

#[tokio::test]
async fn ns_06_conflict_rejects_native_and_import_files_including_synthetic_ancestors() {
    let f = Fixture::new().await;
    let source = import(&f, "conflict").await;
    for (mounts, path) in [
        (vec![mutable("/outside", &source)], "/outside"),
        (
            vec![mutable("/project/file/deep/lib", &source)],
            "/project/file",
        ),
        (
            vec![
                mutable("/lib", &source),
                mutable("/lib/value/deep", &source),
            ],
            "/lib/value",
        ),
    ] {
        let result = f.state.storage.stage_namespace(mounts).await;
        assert!(matches!(result,Err(NamespaceError::Conflict(actual)) if actual==path));
    }
    assert_eq!(
        success_json(resolve(&f, "/project", None).await).await["descriptor"]["snapshot_id"],
        f.snapshot
    );
}

#[tokio::test]
async fn ns_07_synthetic_ancestors_import_root_and_native_checkout_classification() {
    let mut f = Fixture::new().await;
    let source = import(&f, "class").await;
    let instance = f.state.storage.config().mst2.instance_uuid.clone().unwrap();
    let main = f
        .state
        .storage
        .mono_storage()
        .get_main_ref("/")
        .await
        .unwrap()
        .unwrap();
    let native = SourceSnapshot::new(
        instance,
        "/".into(),
        main.ref_commit_hash,
        main.ref_tree_hash,
    )
    .unwrap();
    let mut checkout = mount("/checkout", &native, "project", BindingPolicy::Mutable);
    checkout.repo_id = None;
    publish(&f, vec![mutable("/x/y/lib", &source), checkout]).await;
    select(&mut f, "/", None).await;
    let listing = success_json(
        f.send("GET", "directory?path=/x/y&ancestors=chain", Body::empty())
            .await,
    )
    .await;
    assert_eq!(listing["node_class"], "aggregate");
    assert_eq!(listing["entries"][0]["name"], "lib");
    assert_eq!(listing["entries"][0]["node_class"], "import_root");
    let results = lookup(
        &f,
        &[
            "/x",
            "/x/y",
            "/x/y/lib",
            "/x/y/lib/stable",
            "/checkout",
            "/project",
        ],
    )
    .await;
    for (i, class) in [
        "aggregate",
        "aggregate",
        "import_root",
        "import_tree",
        "native_checkout_root",
        "native_tree",
    ]
    .iter()
    .enumerate()
    {
        assert_eq!(results[i]["node"]["node_class"], *class);
    }
}

#[tokio::test]
async fn ns_08_immutable_release_pins_revision_and_fences_every_publication() {
    let mut f = Fixture::new().await;
    let old = import(&f, "frozen").await;
    let new = import(&f, "mutable").await;
    let pin = || mount("/release", &old, "src", BindingPolicy::ImmutableRelease);
    let view = publish(&f, vec![pin()]).await;
    for inputs in [
        vec![mutable("/release", &old)],
        vec![mount(
            "/release",
            &new,
            "src",
            BindingPolicy::ImmutableRelease,
        )],
        vec![mutable("/elsewhere", &new)],
    ] {
        let candidate = f.state.storage.stage_namespace(inputs).await.unwrap();
        let gates = f
            .state
            .storage
            .namespace_readiness(&candidate.view_id)
            .await
            .unwrap();
        assert!(gates.bindings && !gates.immutable_release);
        assert!(matches!(
            f.state
                .storage
                .publish_namespace(&candidate.view_id, Some(&view))
                .await,
            Err(NamespaceError::ImmutableRelease(_))
        ));
    }
    let next = f
        .state
        .storage
        .stage_namespace(vec![pin(), mutable("/next", &new)])
        .await
        .unwrap();
    assert!(
        f.state
            .storage
            .publish_namespace(&next.view_id, None)
            .await
            .is_err()
    );
    f.state
        .storage
        .publish_namespace(&next.view_id, Some(&view))
        .await
        .unwrap();
    select(&mut f, "/", None).await;
    assert_eq!(blob(&f, "/release/value").await, "frozen");
    assert_eq!(blob(&f, "/next/value").await, "mutable");
    let entries = lookup(&f, &["/release", "/release/stable", "/next"]).await;
    assert_eq!(entries[0]["node"]["lifecycle"], "immutable_release");
    assert_eq!(entries[1]["node"]["lifecycle"], "immutable_release");
    assert_eq!(entries[2]["node"]["lifecycle"], "mutable");
}

#[tokio::test]
async fn ns_09_historical_source_retention_ing_02_cow_changed_ancestors_only() {
    let mut f = Fixture::new().await;
    let a = import(&f, "first").await;
    let b = import(&f, "second").await;
    let old = publish(&f, vec![mutable("/lib", &a)]).await;
    select(&mut f, "/", None).await;
    let paths = [
        "/",
        "/lib",
        "/lib/changed",
        "/lib/stable",
        "/project",
        "/project/nested",
    ];
    let before = lookup(&f, &paths).await;
    let update = f
        .state
        .storage
        .stage_namespace(vec![mutable("/lib", &b)])
        .await
        .unwrap();
    assert_eq!(
        update.new_pages, 3,
        "only changed, lib and root may emit pages"
    );
    assert!(update.reused_subtrees >= 2);
    f.state
        .storage
        .publish_namespace(&update.view_id, Some(&old))
        .await
        .unwrap();
    assert_eq!(blob(&f, "/lib/value").await, "first");
    let latest = select(&mut f, "/", None).await;
    assert_eq!(latest["publication_sequence"], "2");
    assert_eq!(blob(&f, "/lib/value").await, "second");
    let after = lookup(&f, &paths).await;
    let ids = |v: &Value| {
        v.as_array()
            .unwrap()
            .iter()
            .map(|item| item["node"]["directory_root"].as_str().unwrap().to_string())
            .collect::<BTreeSet<_>>()
    };
    let previous = ids(&before);
    let current = ids(&after);
    assert_eq!(previous.intersection(&current).count(), 3);
    assert_eq!(current.difference(&previous).count(), update.new_pages);
    for i in 3..paths.len() {
        assert_eq!(before[i], after[i]);
    }
    select(&mut f, "/lib", Some(&old)).await;
    assert_eq!(blob(&f, "/value").await, "first");
    assert_eq!(
        select(&mut f, "/", None).await["descriptor"]["namespace_view_id"],
        update.view_id
    );
}

#[tokio::test]
async fn ns_10_shared_trees_across_bindings_ing_03_scoped_proof_and_lease_isolation() {
    let mut f = Fixture::new().await;
    let source = import(&f, "shared").await;
    let view = publish(&f, vec![mutable("/a", &source), mutable("/b", &source)]).await;
    let first = select(&mut f, "/a", None).await;
    let sid = f.snapshot.clone();
    let second = select(&mut f, "/b", None).await;
    assert_ne!(f.snapshot, sid);
    assert_eq!(
        first["descriptor"]["metadata_root"],
        second["descriptor"]["metadata_root"]
    );
    let results = lookup(&f, &["/hidden", "/outside", "/a", "/b", "/value"]).await;
    for i in 0..4 {
        assert_eq!(results[i]["status"], "absent");
    }
    assert_eq!(results[4]["status"], "found");
    let mut req = f.request("GET", "descriptor", Body::empty());
    *req.uri_mut() = format!("/api/v2/snapshots/{sid}/descriptor")
        .parse()
        .unwrap();
    assert!(
        !f.app
            .clone()
            .oneshot(req)
            .await
            .unwrap()
            .status()
            .is_success()
    );
    assert_eq!(
        select(&mut f, "/", None).await["descriptor"]["namespace_view_id"],
        view
    );
}

#[tokio::test]
async fn ing_04_objects_ing_05_raw_blob_ing_06_map_and_ing_07_chunks_follow_import_membership() {
    let mut f = Fixture::new().await;
    let source = import(&f, "small").await;
    publish(&f, vec![mutable("/lib", &source)]).await;
    select(&mut f, "/lib", None).await;
    let items = json!({"items":[{"path":"/value","expected_digest":format!("sha256:{}",hex_of(&digest(b"small")))}]});
    let objects = body(
        f.send("POST", "objects", Body::from(items.to_string()))
            .await,
    )
    .await;
    let frames = parse_stream(&objects).unwrap();
    let Frame::Object(data) = &frames[0] else {
        panic!("expected OBJECT")
    };
    assert_eq!(data.objects, vec![(digest(b"small"), b"small".to_vec())]);
    assert_eq!(blob(&f, "/value").await, "small");
    let path = "/stable/large";
    let map = f.map(path).await;
    let map_id = map["map"]["map_id"].as_str().unwrap();
    let leaf = success_json(
        f.send(
            "GET",
            &format!("chunk-map/pages?path={path}&map_id={map_id}&page_index=0"),
            Body::empty(),
        )
        .await,
    )
    .await;
    assert_eq!(leaf["map_id"], map_id);
    f.counts.reset();
    let chunks = body(
        f.send(
            "POST",
            "chunks",
            Body::from(f.chunk_body(path, map_id, "1").to_string()),
        )
        .await,
    )
    .await;
    let frames = parse_stream(&chunks).unwrap();
    let Frame::Chunk(chunk) = &frames[0] else {
        panic!("expected CHUNK")
    };
    assert_eq!(chunk.chunk_bytes, &f.raw[CHUNK_SIZE as usize..]);
    assert_eq!(f.counts.whole.load(Ordering::SeqCst), 0);
    assert_eq!(f.counts.range.load(Ordering::SeqCst), 1);
    assert_eq!(f.counts.bytes.load(Ordering::SeqCst), 113);
}

#[tokio::test]
async fn ing_01_and_ing_08_reject_unverified_range_before_map_and_revoked_locator_before_chunks() {
    let f = Fixture::new().await;
    f.counts.reject_probe.store(true, Ordering::SeqCst);
    error(
        f.send("GET", "chunk-map?path=/file", Body::empty()).await,
        400,
        "RANGE_NOT_SUPPORTED",
        false,
    )
    .await;
    assert_eq!(f.counts.probes.load(Ordering::SeqCst), 1);
    assert_eq!(f.counts.receipt_writes.load(Ordering::SeqCst), 0);
    f.counts.reject_probe.store(false, Ordering::SeqCst);
    let map = f.map("/file").await;
    let request = f.chunk_body("/file", map["map"]["map_id"].as_str().unwrap(), "1");
    let mono = f.state.storage.mono_storage();
    let updated = mono
        .get_connection()
        .execute_unprepared(
            "UPDATE mst2_storage_locator SET state='RETIRED' WHERE storage_domain='git'",
        )
        .await
        .unwrap();
    assert_eq!(updated.rows_affected(), 1);
    f.counts.reset();
    error(
        f.send("GET", "chunk-map?path=/file", Body::empty()).await,
        400,
        "RANGE_NOT_SUPPORTED",
        false,
    )
    .await;
    error(
        f.send("POST", "chunks", Body::from(request.to_string()))
            .await,
        400,
        "RANGE_NOT_SUPPORTED",
        false,
    )
    .await;
    f.counts.assert(0, 0);
}

#[tokio::test]
async fn ing_09_byte_identity_every_directory_radix_route_and_signed_cursor() {
    let objects: Vec<_> = (0..270)
        .map(|i| (format!("group-{:03}", i), b"identical".to_vec()))
        .chain([
            ("é".into(), vec![0]),
            ("B".into(), vec![]),
            ("group-".into(), vec![1]),
        ])
        .collect();
    let f = Fixture::new_in_publication_mode(true, 0, &objects, false, false).await;
    let handler = MonoApiService::from(&f.state);
    let ctx = f
        .state
        .storage
        .snapshot_context(&f.snapshot, &f.lease)
        .await
        .unwrap();
    let tree = handler.get_tree_by_hash(&ctx.root_tree_oid).await.unwrap();
    let db = ProjectionDb::open(&f.state.storage).await.unwrap();
    let mut pending = vec!["/".to_owned()];
    let mut all = BTreeMap::new();
    while let Some(path) = pending.pop() {
        let absolute = abs_view_path("/project", &path);
        let built = build_directory_page(&handler, &tree, &absolute)
            .await
            .unwrap();
        if path == "/" {
            assert_eq!(built.page_id, ctx.built.descriptor.metadata_root);
        }
        for entry in built
            .entries
            .iter()
            .filter(|e| e.fs_kind == FsKind::Directory)
        {
            pending.push(abs_view_path(&path, &format!("/{}", entry.name)));
        }
        let mut routes = vec![Vec::<u8>::new()];
        while let Some(route) = routes.pop() {
            let expected = Page::pages_along_route(&built.codec_entries, &route).unwrap();
            let last = expected.last().unwrap();
            let pid = page_id(last);
            if route.is_empty() {
                assert_eq!(*last, built.page_bytes);
                assert_eq!(pid, built.page_id);
            }
            if let Page::Branch { children, .. } = Page::decode(last).unwrap().0 {
                for child in children {
                    let mut next = route.clone();
                    next.push(child.label);
                    routes.push(next);
                }
            }
            let req = json!({"items":[{"directory_path":path,"route":route,"expected_digest":format!("sha256:{}",hex_of(&pid))}]});
            let bytes = body(
                f.send("POST", "metadata/pages", Body::from(req.to_string()))
                    .await,
            )
            .await;
            let mut actual = Vec::new();
            for frame in parse_stream(&bytes).unwrap() {
                match frame {
                    Frame::Meta(meta) => actual.extend(meta.pages),
                    Frame::End(end) => assert_eq!(end.unique_unit_count, expected.len() as u32),
                    _ => panic!("non-META frame on {path}, {route:?}"),
                }
            }
            assert_eq!(actual.len(), expected.len());
            for ((id, bytes), reference) in actual.into_iter().zip(expected) {
                assert_eq!(id, page_id(&reference), "page ID at {path}, {route:?}");
                assert_eq!(bytes, reference, "wire bytes at {path}, {route:?}");
                assert_eq!(
                    db.page(id).await.unwrap(),
                    reference,
                    "persisted bytes at {path}, {route:?}"
                );
                all.insert(id, reference);
            }
        }
        let proofs = scoped_proof_pages(&handler, &tree, "/project", &path)
            .await
            .unwrap()
            .into_iter()
            .map(|(_, id, raw)| {
                json!({
                    "digest":format!("sha256:{}",hex_of(&id)), "data_base64":base64_of(&raw)
                })
            })
            .collect::<Vec<_>>();
        for limit in [17, 128, 256] {
            let mut start = 0;
            let mut cursor: Option<String> = None;
            loop {
                let mut params = vec![("path", path.clone()), ("limit", limit.to_string())];
                if let Some(token) = cursor.take() {
                    params.push(("cursor", token));
                }
                let query = url::form_urlencoded::Serializer::new(String::new())
                    .extend_pairs(params)
                    .finish();
                let window = success_json(
                    f.send("GET", &format!("directory?{query}"), Body::empty())
                        .await,
                )
                .await;
                assert_eq!(
                    window["proof_pages"],
                    json!(proofs),
                    "proof bytes at {path} offset {start}"
                );
                assert_eq!(window["entry_count"], built.entries.len().to_string());
                assert_eq!(
                    window["directory_root"],
                    format!("sha256:{}", hex_of(&built.page_id))
                );
                let end = (start + limit).min(built.entries.len());
                let expected: Vec<_> = built.entries[start..end]
                    .iter()
                    .map(|e| {
                        let mut value = json!({"name":e.name,"fs_kind":e.fs_kind.as_str()});
                        if let Some(id) = e.directory_root {
                            value["directory_root"] = json!(format!("sha256:{}", hex_of(&id)));
                            value["node_class"] = json!("native_tree");
                            value["lifecycle"] = json!("mutable");
                        } else {
                            value["content_digest"] =
                                json!(format!("sha256:{}", hex_of(&e.content_digest.unwrap())));
                            value["size"] = json!(e.size.unwrap().to_string());
                        }
                        value
                    })
                    .collect();
                assert_eq!(
                    window["entries"],
                    json!(expected),
                    "entry bytes or order at {path} offset {start}"
                );
                assert_eq!(
                    window["range_start_exclusive"],
                    json!(start.checked_sub(1).map(|i| &built.entries[i].name))
                );
                if end == built.entries.len() {
                    assert!(window["next_cursor"].is_null());
                    break;
                }
                let payload =
                    json!({"s":f.snapshot,"p":absolute,"l":limit,"a":built.entries[end-1].name});
                let encoded = base64_of(&serde_json::to_vec(&payload).unwrap());
                let token = format!("{encoded}.{}", runtime().sign_cursor(&encoded));
                assert_eq!(
                    window["next_cursor"], token,
                    "cursor bytes at {path} offset {end}"
                );
                cursor = Some(token);
                start = end;
            }
        }
    }
    let rows = f
        .state
        .storage
        .mono_storage()
        .get_connection()
        .query_all_raw(sea_orm::Statement::from_string(
            sea_orm::DbBackend::Postgres,
            "SELECT identity FROM mst2_storage_locator WHERE storage_domain='mtp2'",
        ))
        .await
        .unwrap();
    assert_eq!(rows.len(), all.len(), "unexpected or missing stored pages");
    assert!(all.len() > 4, "oracle must cover branch children");
}

#[tokio::test]
async fn ing_10_warm_routes_use_persisted_segments_after_source_removal_and_fail_on_corruption() {
    let mut f = Fixture::new().await;
    let source = import(&f, "retained").await;
    publish(&f, vec![mutable("/lib", &source)]).await;
    let resolved = select(&mut f, "/lib", None).await;
    let mono = f.state.storage.mono_storage();
    let db = mono.get_connection();
    crate::git_tree::Entity::delete_many()
        .filter(crate::git_tree::Column::RepoId.eq(REPO))
        .exec(db)
        .await
        .unwrap();
    let listing = success_json(f.send("GET", "directory?path=/", Body::empty()).await).await;
    assert_eq!(
        listing["directory_root"],
        resolved["descriptor"]["metadata_root"]
    );
    assert_eq!(lookup(&f, &["/value"]).await[0]["status"], "found");
    let route = || Body::from(r#"{"items":[{"directory_path":"/"}]}"#);
    let bytes = body(f.send("POST", "metadata/pages", route()).await).await;
    let frames = parse_stream(&bytes).unwrap();
    let Frame::Meta(meta) = &frames[0] else {
        panic!("expected a persisted page")
    };
    assert_eq!(
        format!("sha256:{}", hex_of(&meta.pages[0].0)),
        listing["directory_root"]
    );
    assert_eq!(blob(&f, "/value").await, "retained");
    db.execute_unprepared(
        "UPDATE mst2_projection_segment SET payload=repeat('x',octet_length(payload))::bytea",
    )
    .await
    .unwrap();
    error(
        f.send("POST", "metadata/pages", route()).await,
        502,
        "INTEGRITY_ERROR",
        false,
    )
    .await;
}

#[tokio::test]
async fn stale_namespace_view_publisher_is_fenced() {
    let f = Fixture::new().await;
    let source = import(&f, "first").await;
    let candidate = f
        .state
        .storage
        .stage_namespace(vec![mutable("/lib", &source)])
        .await
        .unwrap();
    let adv = f
        .state
        .storage
        .mono_storage()
        .advance_writer_epoch(None, None)
        .await
        .unwrap();
    assert_eq!(adv.new_epoch, 2);

    let err = f
        .state
        .storage
        .publish_namespace(&candidate.view_id, None)
        .await
        .unwrap_err();
    assert!(
        matches!(
            err,
            NamespaceError::Snapshot(ref snap)
                if snap.code == SnapshotErrorCode::Conflict
                    && snap.message.contains("WriterEpochFenced")
        ),
        "stale epoch-1 namespace publisher must be fenced, got {err:?}"
    );

    let mut cfg2 = (*f.state.storage.config()).clone();
    cfg2.mst2.writer_epoch = 2;
    let conn = std::sync::Arc::new(f.state.storage.mono_storage().get_connection().clone());
    let mut storage2 = crate::jupiter::storage::Storage::new_with_connection(
        std::sync::Arc::new(cfg2),
        conn,
        f.state.storage.git_service.obj_storage.clone(),
    )
    .await
    .unwrap();
    storage2.git_service = GitService {
        obj_storage: f.state.storage.git_service.obj_storage.clone(),
    };
    let state2 = MonoApiServiceState {
        entity_store: storage2.entity_store.clone(),
        storage: storage2.clone(),
        ..f.state.clone()
    };
    let app2 = Router::new().nest("/api/v2", routers(state2.clone()).with_state(state2));
    assert_eq!(
        storage2
            .publish_namespace(&candidate.view_id, None)
            .await
            .unwrap(),
        1
    );
    let resolved = success_json(
        app2.oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/v2/snapshots/resolve")
                .header("authorization", format!("Bearer {TOKEN}"))
                .header("content-type", "application/json")
                .body(Body::from(
                    json!({"target":{"kind":"latest"},"scope":"/"}).to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap(),
    )
    .await;
    assert_eq!(resolved["writer_epoch"], "2");
    assert_eq!(resolved["publication_sequence"], "1");
}
