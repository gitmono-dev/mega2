//! Reproducible Spec 13 evaluation. Count actual canonical page builds,
//! transfers and decoded nodes independently, including fallback walks.

use std::{
    collections::{HashMap, HashSet},
    io::Write,
};

use mst2_codec::{
    metapage::{Entry, EntryKind, Page, page_id},
    treeframe::{Frame, parse_stream},
};
use serde_json::json;
use sha2::{Digest, Sha256};

use super::*;
use crate::{
    ceres::snapshot::{
        frame_stream::{Encoding, FrameStream},
        scheduler::{Scheduler, WorkClass, batch_len},
    },
    config::Mst2Config,
};

type Id = [u8; 32];
const WIDTH: u8 = 8;
const NODES: u64 = 1 + 2 * WIDTH as u64;

#[derive(Default)]
struct Replay {
    server: HashMap<Id, Vec<u8>>,
    client: HashMap<Id, Vec<u8>>,
    closures: HashSet<Id>,
    transferred: HashSet<Id>,
    meters: IncrementalMeters,
}

impl Replay {
    fn build(&mut self, entries: &[Entry]) -> Id {
        let page = Page::build(entries).unwrap();
        self.meters.rebuild(page.len() as u64);
        let id = page_id(&page);
        self.server.insert(id, page);
        id
    }

    fn branch(&mut self, value: u8) -> Id {
        let leaf = self.build(&[Entry::file(
            EntryKind::Regular,
            b"file",
            1,
            Sha256::digest([value]).into(),
        )]);
        self.build(&[Entry::dir(b"sub", leaf)])
    }

    fn root(&mut self, branches: &[Id], renamed: bool) -> Id {
        let entries: Vec<_> = branches
            .iter()
            .enumerate()
            .map(|(i, id)| {
                let name = if renamed && i == 0 {
                    b'a'
                } else {
                    b'b' + i as u8
                };
                Entry::dir(&[name], *id)
            })
            .collect();
        self.build(&entries)
    }

    fn walk(&mut self, id: Id) {
        self.meters.visit();
        if self.closures.contains(&id) {
            return;
        }
        let bytes = self.client.entry(id).or_insert_with(|| {
            let raw = self.server[&id].clone();
            self.meters
                .receive(raw.len() as u64, !self.transferred.insert(id));
            raw
        });
        assert_eq!(page_id(bytes), id);
        let Page::Leaf { entries } = Page::decode(bytes).unwrap().0 else {
            panic!("small fixture")
        };
        for entry in entries {
            if entry.is_dir() {
                self.walk(entry.child_root);
            }
        }
        self.closures.insert(id);
    }

    fn warm() -> (Self, Vec<Id>, Id) {
        let mut run = Self::default();
        let branches: Vec<_> = (0..WIDTH).map(|n| run.branch(n)).collect();
        let root = run.root(&branches, false);
        run.walk(root);
        run.meters = IncrementalMeters::default();
        (run, branches, root)
    }
}

#[test]
fn incr_01_cold_tree() {
    let mut run = Replay::default();
    let branches: Vec<_> = (0..WIDTH).map(|n| run.branch(n)).collect();
    let root = run.root(&branches, false);
    run.walk(root);
    assert_eq!(
        run.meters.server_rebuild_bytes,
        run.server.values().map(|p| p.len() as u64).sum::<u64>()
    );
    assert_eq!(run.meters.network_retransmit_bytes, 0);
    assert_eq!(run.meters.client_traversal_nodes, NODES);
}

#[test]
fn incr_02_identical_verified_closure() {
    let (mut run, _, root) = Replay::warm();
    run.walk(root);
    assert_eq!(run.meters.server_rebuild_bytes, 0);
    assert_eq!(run.meters.network_retransmit_bytes, 0);
    assert_eq!(run.meters.client_traversal_nodes, 1);
}

#[test]
fn incr_03_leaf_edit_stops_at_unchanged_subtrees() {
    let (mut run, mut branches, old) = Replay::warm();
    let old_ids = run.transferred.clone();
    branches[0] = run.branch(99);
    let root = run.root(&branches, false);
    assert_ne!(root, old);
    run.walk(root);
    let delta: u64 = run
        .transferred
        .difference(&old_ids)
        .map(|id| run.server[id].len() as u64)
        .sum();
    assert!(delta > 0);
    assert_eq!(run.meters.server_rebuild_bytes, delta);
    assert_eq!(run.meters.network_retransmit_bytes, 0);
    assert_eq!(run.meters.client_traversal_nodes, 2 + u64::from(WIDTH));
    assert!(run.meters.client_traversal_nodes < NODES);
}

#[test]
fn incr_04_rename_reuses_directory_root() {
    let (mut run, branches, old) = Replay::warm();
    let root = run.root(&branches, true);
    assert_ne!(root, old);
    run.walk(root);
    assert_eq!(
        run.meters.server_rebuild_bytes,
        run.server[&root].len() as u64
    );
    assert_eq!(run.meters.network_retransmit_bytes, 0);
    assert_eq!(run.meters.client_traversal_nodes, 1 + u64::from(WIDTH));
}

#[test]
fn incr_05_no_redownload_can_still_mean_full_traversal() {
    let (mut run, _, root) = Replay::warm();
    run.closures.clear();
    run.walk(root);
    assert_eq!(run.meters.server_rebuild_bytes, 0);
    assert_eq!(run.meters.network_retransmit_bytes, 0);
    assert_eq!(run.meters.client_traversal_nodes, NODES);
}

#[test]
fn incr_06_evicted_page_retransmits_only_the_missing_unit() {
    let (mut run, branches, root) = Replay::warm();
    run.closures.remove(&root);
    run.closures.remove(&branches[0]);
    let lost = run.client.remove(&branches[0]).unwrap();
    run.walk(root);
    assert_eq!(run.meters.server_rebuild_bytes, 0);
    assert_eq!(run.meters.network_retransmit_bytes, lost.len() as u64);
    assert_eq!(run.meters.client_traversal_nodes, 2 + u64::from(WIDTH));
}

#[test]
fn incr_07_server_rebuild_with_warm_client() {
    let (mut run, branches, root) = Replay::warm();
    let old = run.server.remove(&root).unwrap();
    assert_eq!(run.root(&branches, false), root);
    run.walk(root);
    assert_eq!(run.meters.server_rebuild_bytes, old.len() as u64);
    assert_eq!(run.meters.network_retransmit_bytes, 0);
    assert_eq!(run.meters.client_traversal_nodes, 1);
}

#[test]
fn verification_failure_permanently_withholds_durable_time() {
    let mut timings = PhaseTimings::default();
    timings.mounted(1);
    timings.first_useful(2);
    timings.first_useful(9);
    timings.metadata_complete(3);
    timings.content_complete(4);
    timings.finish(5, true);
    assert_eq!(
        serde_json::to_value(&timings).unwrap(),
        json!({
            "T_mount":1,"T_first_useful":2,"T_metadata_complete":3,
            "T_content_complete":4,"T_durable_complete":5,"failed":false
        })
    );
    timings.finish(6, false);
    timings.finish(7, true);
    let json = serde_json::to_value(&timings).unwrap();
    assert_eq!(json["failed"], true);
    assert!(json.get("T_durable_complete").is_none());
}

// Fixed virtual link costs keep the comparison reproducible on shared CI.
// The real frame encoders, admission, digest verification and fsync run in
// both arms. The wall-clock observations are reported separately.
#[derive(Default)]
struct Link {
    elapsed: u64,
    bytes: u64,
    latency: Vec<u64>,
    source_reads: usize,
}

impl Link {
    fn deliver(&mut self, wire: &[u8], reads: usize) -> Vec<Frame> {
        let duration = 1 + 3 * reads as u64 + (wire.len() as u64).div_ceil(65536);
        self.latency.push(duration);
        self.elapsed += duration;
        self.bytes += wire.len() as u64;
        self.source_reads += reads;
        verify(|| parse_stream(wire)).unwrap()
    }
}

async fn workload(enabled: bool) -> serde_json::Value {
    use mst2_codec::chunkmap::CHUNK_SIZE;

    use crate::ceres::snapshot::chunks::ChunkProjection;

    let start = Instant::now();
    let metrics = Arc::new(RequestMetrics::default());
    CURRENT
        .scope(metrics.clone(), async {
            let scheduler = Scheduler::new(&Mst2Config {
                scheduling_enabled: enabled,
                ..Default::default()
            });
            let admit = |class, items, bytes| {
                let scheduler = &scheduler;
                async move {
                    if !enabled {
                        return None;
                    }
                    let queued = Instant::now();
                    let permit = scheduler.admit(class, items, bytes).await.unwrap();
                    record_queue(queued.elapsed());
                    Some(permit)
                }
            };
            let mut link = Link::default();
            let mut timings = PhaseTimings::default();
            let mut output = tempfile::tempfile().unwrap();
            let mut entries = Vec::new();
            let mut small = Vec::new();
            for (name, size) in [("a", 4000), ("b", 1000), ("c", 65000)] {
                let data = vec![name.as_bytes()[0]; size];
                let digest = Sha256::digest(&data).into();
                entries.push(Entry::file(
                    EntryKind::Regular,
                    name.as_bytes(),
                    size as u64,
                    digest,
                ));
                small.push((digest, data));
            }
            let raw: Vec<u8> = (0..2 * CHUNK_SIZE as usize + 113)
                .map(|i| (i % 251) as u8)
                .collect();
            let cid = Sha256::digest(&raw).into();
            entries.push(Entry::file(
                EntryKind::Regular,
                b"large",
                raw.len() as u64,
                cid,
            ));
            let projection = ChunkProjection::build(cid, raw.clone()).unwrap();
            {
                let _permit = admit(WorkClass::MetadataDemand, 1, 16384).await;
                let page = Page::build(&entries).unwrap();
                record_rebuild(page.len() as u64);
                let id = page_id(&page);
                let len = page.len() as u64;
                let mut stream = FrameStream::new(1, Encoding::Identity);
                let mut wire = stream.meta(vec![(id, page)]).unwrap();
                wire.extend(stream.end(1, 1, len, [1; 32]));
                let frames = link.deliver(&wire, 1);
                let Frame::Meta(meta) = &frames[0] else {
                    panic!("missing META")
                };
                assert_eq!(page_id(&meta.pages[0].1), id);
                timings.mounted(link.elapsed);
                timings.metadata_complete(link.elapsed);
            }
            // The first interactive miss is never delayed to fill a batch.
            for (class, items) in [
                (WorkClass::ContentDemand, &small[..1]),
                (WorkClass::FullHydrate, &small[1..]),
            ] {
                let size: usize = items.iter().map(|(_, data)| data.len()).sum();
                let _permit = admit(class, items.len(), size).await;
                let mut stream = FrameStream::new(2, Encoding::Zstd);
                let mut wire = stream.object(items.to_vec()).unwrap();
                wire.extend(stream.end(
                    items.len() as u32,
                    items.len() as u32,
                    size as u64,
                    [2; 32],
                ));
                let frames = link.deliver(&wire, items.len());
                let Frame::Object(objects) = &frames[0] else {
                    panic!("missing OBJECT")
                };
                assert_eq!(objects.objects, items);
                for (_, data) in &objects.objects {
                    output.write_all(data).unwrap();
                }
                timings.first_useful(link.elapsed);
            }
            let _permit = admit(WorkClass::FullHydrate, 3, raw.len()).await;
            let mut stream = FrameStream::new(3, Encoding::Identity);
            let mut wire = Vec::new();
            let mut index = 0;
            let mut reads = 0;
            while index < projection.map.chunk_count {
                let count = if enabled {
                    batch_len((index..projection.map.chunk_count).map(|i| {
                        (
                            projection.map_id,
                            i,
                            projection.map.chunk_len(i).unwrap() as usize,
                        )
                    }))
                } else {
                    1
                };
                assert!(count > 0);
                let offset = index as usize * CHUNK_SIZE as usize;
                let end = (offset + count * CHUNK_SIZE as usize).min(raw.len());
                let range = &raw[offset..end];
                reads += 1;
                for chunk in range.chunks(CHUNK_SIZE as usize) {
                    verify(|| projection.verify_chunk(index, chunk)).unwrap();
                    wire.extend(
                        stream
                            .chunk(projection.map_id, cid, index, chunk.to_vec())
                            .unwrap(),
                    );
                    index += 1;
                }
            }
            wire.extend(stream.end(3, 3, raw.len() as u64, [3; 32]));
            let frames = link.deliver(&wire, reads);
            let mut digest = Sha256::new();
            for frame in frames {
                if let Frame::Chunk(chunk) = frame {
                    digest.update(&chunk.chunk_bytes);
                    output.write_all(&chunk.chunk_bytes).unwrap();
                }
            }
            timings.content_complete(link.elapsed);
            let verified = <Id>::from(digest.finalize()) == cid;
            assert!(verified);
            output.sync_all().unwrap();
            timings.finish(link.elapsed + 1, verified);
            let actual = metrics.timings(start.elapsed());
            json!({
                "scheduling_enabled":enabled,
                "throughput": link.bytes * 1000 / link.elapsed,
                "tail_latency_ms": link.latency.iter().max().unwrap(),
                "bytes_transferred": link.bytes, "source_reads":link.source_reads,
                "server_rebuild_bytes":actual.server_rebuild_bytes,
                "phases":timings, "measured_server_ms":actual
            })
        })
        .await
}

#[tokio::test]
async fn deterministic_ablation_report() {
    let off = workload(false).await;
    let on = workload(true).await;
    assert_eq!(off["bytes_transferred"], on["bytes_transferred"]);
    assert_eq!(off["server_rebuild_bytes"], on["server_rebuild_bytes"]);
    assert!(off["server_rebuild_bytes"].as_u64().unwrap() > 0);
    assert_eq!(
        off["phases"]["T_first_useful"],
        on["phases"]["T_first_useful"]
    );
    assert_eq!(off["source_reads"], 7);
    assert_eq!(on["source_reads"], 5);
    for arm in [&off, &on] {
        assert!(arm["phases"]["T_durable_complete"].is_u64());
        assert_eq!(arm["phases"]["failed"], false);
    }
    println!(
        "{}",
        json!({"model":"fixed link, bytes/s, max latency","off":off,"on":on})
    );
}
