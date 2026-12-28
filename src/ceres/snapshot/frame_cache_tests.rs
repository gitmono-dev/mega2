use mst2_codec::{
    metapage::{Entry, EntryKind, Page, page_id},
    treeframe::{Frame, parse_stream},
};

use super::*;
use crate::ceres::snapshot::{descriptor, frame_stream::FrameStream, view::SnapshotView};

fn context() -> SnapshotContext {
    let view = SnapshotView::from_commit(&"a".repeat(40), &"b".repeat(40));
    let config = Mst2Config {
        instance_uuid: Some(uuid::Uuid::new_v4().to_string()),
        ..Default::default()
    };
    SnapshotContext {
        built: descriptor::build(&config, &view, "/project", [7; 32]).unwrap(),
        commit_oid: view.commit_oid,
        root_tree_oid: view.root_tree_oid,
        authorization_epoch: 1,
        lease_id: "lease".into(),
        lease_expires_at_unix: 10,
    }
}

fn cache(limit: usize, dir: Option<PathBuf>) -> Arc<FrameCache> {
    Arc::new(FrameCache::new(&Mst2Config {
        frame_cache_bytes: limit,
        frame_cache_dir: dir,
        ..Default::default()
    }))
}

fn object_id(data: &[u8]) -> Id {
    Sha256::digest(data).into()
}

fn key(ctx: &SnapshotContext, user: &str, data: &[&[u8]], encoding: Encoding) -> CacheKey {
    let mut binding = FrameBinding::new(ctx, b"cedar-session", user.as_bytes());
    for item in data {
        binding.add(&object_id(item));
    }
    binding.key(tf::KIND_OBJECT, encoding)
}

async fn objects(cache: &Arc<FrameCache>, key: CacheKey, data: &[&[u8]], body: &[u8]) -> Vec<u8> {
    let mut stream = FrameStream::for_response(cache, key.compression_profile);
    let members: Vec<_> = data
        .iter()
        .map(|bytes| (object_id(bytes), bytes.to_vec()))
        .collect();
    let mut bytes = match stream
        .cached(
            cache,
            key,
            |f| matches!(f, Frame::Object(batch) if batch.objects == members),
        )
        .await
    {
        Some(bytes) => bytes,
        None => {
            let bytes = stream.object(members).unwrap();
            cache.insert(key, &bytes).await;
            bytes
        }
    };
    let count = data.len() as u32;
    bytes.extend(stream.end(
        count,
        count,
        data.iter().map(|d| d.len() as u64).sum(),
        object_id(body),
    ));
    parse_stream(&bytes).unwrap();
    bytes
}

fn wire(frame: &[u8]) -> &[u8] {
    let len = u32::from_le_bytes(frame[12..16].try_into().unwrap()) as usize;
    &frame[tf::HEADER_LEN..tf::HEADER_LEN + len]
}

#[tokio::test]
async fn identical_payloads_get_fresh_stream_sequence_and_end_binding() {
    let ctx = context();
    let dir = tempfile::tempdir().unwrap();
    for backend in [None, Some(dir.path().to_owned())] {
        let cache = cache(65536, backend);
        for (i, encoding) in [Encoding::Identity, Encoding::Zstd].into_iter().enumerate() {
            let items: &[&[u8]] = &[&[42; 8192], b"second"];
            let key = key(&ctx, "alice", items, encoding);
            let cold = objects(&cache, key, items, b"request").await;
            let warm = objects(&cache, key, items, b"request").await;
            let changed = objects(&cache, key, items, b" request ").await;
            assert_eq!(cache.hits(), (i as u64 + 1) * 2);
            assert_eq!(wire(&cold), wire(&warm));
            assert_eq!(wire(&cold), wire(&changed));
            assert_ne!(&cold[20..24], &warm[20..24]);
            assert_eq!(warm[7], if i == 0 { 0 } else { tf::FLAG_ZSTD });
            let Frame::End(end) = parse_stream(&changed).unwrap().pop().unwrap() else {
                panic!("missing END")
            };
            assert_eq!(end.request_body_sha256, object_id(b" request "));
            let entries = cache.entries.lock().unwrap();
            let value = &entries.values[&key];
            let raw = raw_payload(&key, wire(&warm), value.raw_len).unwrap();
            let mut canonical = b"mega.mst2.framepayload\0".to_vec();
            canonical.push(tf::KIND_OBJECT);
            canonical.extend_from_slice(&raw);
            assert_eq!(value.payload_id, object_id(&canonical));
            assert_eq!(value.wire_digest, object_id(wire(&warm)));
            assert_eq!(value.wire_len, wire(&warm).len());
        }
    }
}

#[tokio::test]
async fn subset_reordering_and_misindexed_superset_never_serve_a_neighbor() {
    let cache = cache(16384, None);
    let ctx = context();
    let both: &[&[u8]] = &[b"allowed", b"private"];
    let subset = &both[..1];
    let key_for = |data: &[&[u8]]| key(&ctx, "alice", data, Encoding::Identity);
    let superset = objects(&cache, key_for(both), both, b"both").await;
    let reversed = [both[1], both[0]];
    objects(&cache, key_for(&reversed), &reversed, b"reverse").await;
    assert!(cache.lookup(key_for(subset)).await.is_none());
    // Simulate a stale index pointing at an internally valid wrong frame.
    let first_len = tf::HEADER_LEN + wire(&superset).len();
    cache.insert(key_for(subset), &superset[..first_len]).await;
    let bytes = objects(&cache, key_for(subset), subset, b"one").await;
    assert_eq!(cache.hits(), 0);
    let Frame::Object(payload) = &parse_stream(&bytes).unwrap()[0] else {
        panic!("expected OBJECT")
    };
    assert_eq!(
        payload.objects,
        [(object_id(b"allowed"), b"allowed".to_vec())]
    );
    objects(&cache, key_for(subset), subset, b"one").await;
    assert_eq!(cache.hits(), 1);
}

#[tokio::test]
async fn current_identity_partition_source_scope_epoch_and_profile_are_independent() {
    let cache = cache(16384, None);
    let ctx = context();
    let data: &[&[u8]] = &[b"same bytes"];
    let alice = key(&ctx, "alice", data, Encoding::Identity);
    objects(&cache, alice, data, b"a").await;
    assert!(
        cache
            .lookup(key(&ctx, "bob", data, Encoding::Identity))
            .await
            .is_none()
    );
    assert!(
        cache
            .lookup(key(&ctx, "alice", data, Encoding::Zstd))
            .await
            .is_none()
    );
    for change in 0..6 {
        let mut other = ctx.clone();
        match change {
            0 => other.built.descriptor.instance_uuid[0] ^= 1,
            1 => other.authorization_epoch += 1,
            2 => other.built.descriptor.scope.push_str("/nested"),
            3 => other.commit_oid.push('1'),
            4 => other.root_tree_oid.push('2'),
            _ => other.built.snapshot_id.push('3'),
        }
        assert!(
            cache
                .lookup(key(&other, "alice", data, Encoding::Identity))
                .await
                .is_none()
        );
    }
    let mut renewal = ctx.clone();
    renewal.lease_id = "another valid lease".into();
    assert_eq!(key(&renewal, "alice", data, Encoding::Identity), alice);
    assert_eq!(cache.hits(), 0);
}

#[tokio::test]
async fn reclaim_or_disabled_budget_is_a_clean_identity_rebuild() {
    let ctx = context();
    let data: &[&[u8]] = &[b"x"];
    let first = key(&ctx, "alice", data, Encoding::Zstd);
    let other = key(&ctx, "bob", data, Encoding::Zstd);
    let disabled = cache(0, None);
    let baseline = objects(&disabled, first, data, b"a").await;
    assert!(disabled.entries.lock().unwrap().values.is_empty());
    let cache = cache(ENTRY_COST + 64, None);
    // Tiny, incompressible data negotiates the mandatory identity fallback.
    let tiny: &[&[u8]] = &[b"abcdefghijklmnopq"];
    let tiny_key = key(&ctx, "alice", tiny, Encoding::Zstd);
    let tiny_wire = objects(&cache, tiny_key, tiny, b"abc").await;
    assert_eq!(tiny_wire[7], 0);
    objects(&cache, first, data, b"a").await;
    objects(&cache, other, data, b"b").await;
    assert!(cache.lookup(first).await.is_none());
    let rebuilt = objects(&cache, first, data, b"a").await;
    assert_eq!(wire(&rebuilt), wire(&baseline));
    assert_eq!(cache.hits(), 0);
    let entries = cache.entries.lock().unwrap();
    assert!(entries.used <= cache.limit);
    assert_eq!(entries.values.len(), 1);
}

#[tokio::test]
async fn missing_disk_torn_segment_or_bad_frame_integrity_rebuilds() {
    let ctx = context();
    let dir = tempfile::tempdir().unwrap();
    let data: &[&[u8]] = &[&[5; 1024]];
    let key = key(&ctx, "alice", data, Encoding::Zstd);
    let absent = cache(8192, Some(dir.path().join("missing")));
    let baseline = objects(&absent, key, data, b"a").await;
    assert!(absent.entries.lock().unwrap().values.is_empty());
    let cache = cache(8192, Some(dir.path().to_owned()));
    objects(&cache, key, data, b"a").await;
    for damage in 0..6 {
        {
            let mut entries = cache.entries.lock().unwrap();
            let entry = entries.values.get_mut(&key).unwrap();
            match damage {
                0 => entry.wire_digest[0] ^= 1,
                1 => entry.payload_id[0] ^= 1,
                2 => entry.raw_len += 1,
                3 => entry.wire_len += 1,
                4 => entry.locator_generation += 1,
                _ => {
                    let CachedPayload::Disk(segment) = &entry.cached_payload else {
                        panic!("no segment")
                    };
                    segment.truncate(3);
                }
            }
        }
        let rebuilt = objects(&cache, key, data, b"a").await;
        assert_eq!(wire(&baseline), wire(&rebuilt));
        assert_eq!(cache.hits(), 0);
    }
    objects(&cache, key, data, b"a").await;
    assert_eq!(cache.hits(), 1);
}

#[tokio::test]
async fn mixed_meta_chunk_hits_restamp_nonzero_sequences_and_reject_wrong_units() {
    let ctx = context();
    let binding = FrameBinding::new(&ctx, b"deployment", b"");
    let encoding = Encoding::Zstd;
    let cache = cache(65536, None);
    let mut cold = FrameStream::new(99, encoding);
    let page = Page::build(&[Entry::file(EntryKind::Regular, b"f", 4096, [4; 32])]).unwrap();
    let id = page_id(&page);
    let meta = cold.meta(vec![(id, page.clone())]).unwrap();
    let meta_key = binding.clone().key(tf::KIND_META, encoding);
    cache.insert(meta_key, &meta).await;
    let chunk = cold.chunk([3; 32], [4; 32], 8, vec![9; 4096]).unwrap();
    let chunk_key = binding.key(tf::KIND_CHUNK, encoding);
    cache.insert(chunk_key, &chunk).await;
    let mut stream = FrameStream::for_response(&cache, encoding);
    let mut result = stream
        .object(vec![(object_id(b"hello"), b"hello".to_vec())])
        .unwrap();
    assert!(
        stream
            .cached(
                &cache,
                chunk_key,
                |f| matches!(f, Frame::Chunk(c) if c.chunk_index == 7)
            )
            .await
            .is_none()
    );
    result.extend(
        stream
            .cached(
                &cache,
                meta_key,
                |f| matches!(f, Frame::Meta(m) if m.pages == [(id,page)]),
            )
            .await
            .unwrap(),
    );
    result.extend(
        stream
            .cached(
                &cache,
                chunk_key,
                |f| matches!(f, Frame::Chunk(c) if c.chunk_index == 8 && c.chunk_bytes == [9;4096]),
            )
            .await
            .unwrap(),
    );
    result.extend(stream.end(3, 3, 4101, [1; 32]));
    assert_eq!(parse_stream(&result).unwrap().len(), 4);
    assert_eq!(cache.hits(), 2);
}

#[tokio::test]
async fn frame_eviction_reaper_drops_only_the_frame_and_the_next_read_rebuilds() {
    use crate::ceres::snapshot::retention::{
        NodeState, Reaper, RetainedKind, RetentionCoordinator, RetentionNode, RetentionStore,
        mem::InMemoryRetentionStore,
    };

    let ctx = context();
    let data: &[&[u8]] = &[b"payload"];
    let first = key(&ctx, "alice", data, Encoding::Identity);
    let other = key(&ctx, "bob", data, Encoding::Identity);
    let cache = cache(8192, None);
    let baseline = objects(&cache, first, data, b"a").await;
    objects(&cache, other, data, b"b").await;
    let reaper = FrameEvictionReaper::new(cache.clone());
    assert!(reaper.physical());
    // Derived-only reclamation through the coordinator: the unreferenced
    // frame node is collected, which evicts exactly its cached payload.
    let coordinator = RetentionCoordinator::new(InMemoryRetentionStore::default());
    let frame = |key: &CacheKey| RetentionNode {
        id: key.node_id(),
        kind: RetainedKind::Frame,
        state: NodeState::Live,
        bytes: 7,
    };
    coordinator.store().retain(frame(&first), &[], &[]).unwrap();
    coordinator
        .store()
        .retain(
            frame(&other),
            &[],
            &[crate::ceres::snapshot::retention::RetentionRoot::Lease(
                "bob".into(),
            )],
        )
        .unwrap();
    let report = coordinator.collect(&reaper).unwrap();
    assert_eq!(report.reaped, vec![first.node_id()]);
    assert_eq!(cache.try_contains(&first), Some(false));
    assert_eq!(
        cache.try_contains(&other),
        Some(true),
        "a lease keeps its frame"
    );
    // Non-frame kinds are never touched by this reaper.
    reaper
        .reap(&RetentionNode {
            id: other.node_id(),
            kind: RetainedKind::VerifiedObject,
            state: NodeState::Deleting,
            bytes: 0,
        })
        .unwrap();
    assert_eq!(cache.try_contains(&other), Some(true));
    let hits = cache.hits();
    let rebuilt = objects(&cache, first, data, b"a").await;
    assert_eq!(wire(&rebuilt), wire(&baseline));
    assert_eq!(cache.hits(), hits);
    assert_eq!(cache.try_contains(&first), Some(true));
}
