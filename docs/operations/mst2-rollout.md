# T14 · MST/2 rollout and evaluation

Use an isolated deployment and a fixed client revision. Keep the instance UUID, authorization epoch, storage family and publication policy constant across arms. Follow the [snapshot access guide](../architecture.md#mst2-snapshot-access) for credentials. Record the commit, configuration, backend, dataset root, client revision and operator for each run. Keep tokens and lease IDs out of logs.

## 1. Audit every writer before enabling a canary

| Surface | Required evidence |
| --- | --- |
| HTTP and SSH receive-pack, trunk pushes, review merges and retries | Trace every reachable ref update through the queue, writer epoch fence, expected-old comparison and read-set validation. Demonstrate that two writers racing the same head produce one winner. |
| Product create, edit, move and delete, import attach and detach, bootstrap and administrative repair | Map each entry point to the same publication authority. Disable any unqualified writer. Check direct SQL privileges, triggers, maintenance roles and stale binaries for bypasses. |
| Publication, replay and recovery | Capture old and new fixed roots, operation ID, monotone sequence, durable receipt and outbox row in one committed transition. Replaying a committed operation must return the original receipt. Reject an altered payload or stale epoch. |
| Metadata and content installation | Verify the native certificate, qualified storage route, immutable source facts, page digests, chunk-map receipts and retention handoff. Compare pinned reads before and after a tip change. |

Attach a test, owner and outcome to every row, including disabled paths. Block promotion on any unknown writer or ambiguous outcome. Keep publication changes in a separate rollout.

## 2. Run a mixed crash and GC soak

1. Seed deep and wide trees, moves, empty files, duplicate content, symlinks, small objects and multi-page chunk maps. Save an independent manifest of raw file digests. Open multiple leases on old and new roots.
2. Mix publication retries, concurrent lookups, directory pagination, point reads, full hydration, lease renewal and release, interrupted streams and continuous collection. Include slow consumers retaining response buffers. Run beyond lease expiry, a complete collection cycle and restart recovery.
3. In the test deployment kill one writer after prepare, after object installation, before commit and after commit before acknowledgement. Restart with competing writers and a collector. Repeat with reader loss, storage timeouts, corrupted bytes and a revoked epoch. Retry the same operation ID and reconcile receipts, sequence and outbox delivery.
4. Verify all still-pinned closures against the manifest. Require zero lost live pages, maps or blobs, zero published partial closures, zero stale-authority reads, and zero duplicate commits. Uncertain recovery must retain protection. After owners expire, check eventual reclamation of eligible derived data and the release of queue, stream and byte credits. Record progress or an explicit retryable pause for each promised hydration. A failed verification must have no durable time.

## 3. Canary and rollback

Start with the sample defaults under `[mst2]`.

```toml
scheduling_enabled = false
region_hints_enabled = false
prefetch_streams = 0
hydrate_reserved_streams = 1
```

- Reload the two booleans via the normal configuration watcher. Confirm the applied fields on each replica. Changing stream counts requires a restart. Drain before restarting. Keep one to seven of eight data slots for full hydration. Four slots independently serve interactive metadata. Each demand and hydration data lane has 192 MiB of transport credit, metadata has 64 MiB, and each speculative stream has 8 MiB. Each queue admits up to 2,048 pending items. A full queue or a ten-second admission timeout produces retryable `TEMPORARY_UNAVAILABLE` and a pause log.
- Enable scheduling on one replica with zero speculative streams. Mark committed work with `X-Mega-Work-Class: full-hydrate` on each read. Other reads use the endpoint's demand class. Never label promised work as speculation. Compare identical authenticated requests with the same fixed snapshot, lease, request ID and raw body. With the cache off, require byte-for-byte equality of status, headers, body (including frames and END) and error envelopes. With a warm cache, compare status, headers, errors, exact encoded payloads, flags, lengths, digests, frame order and END request hash and counts. Parse the whole stream and verify a fresh nonzero stream ID per response, the same ID on every frame, and consecutive sequence numbers through END. Check ongoing hydration under sustained interactive load. Monitor queue wait, transfer bytes, pauses and stream errors.
- Test one speculative stream separately, then up to four if justified. A directory read can warm at most 64 strict ancestor metadata routes under a fixed publication lease. There is no speculative file fetch. Legacy projection skips this optimization.
- Enable hints separately. Confirm only the existing `features.region_hints` boolean changes. Read `GET /api/v2/snapshots/{snapshot_id}/region-hints?path=/src` under the lease. Follow the returned cursor as the `cursor` query parameter, retaining the same path. Each small-file region describes a fixed directory root, codec, build state, logical bytes and exact members. Submit member paths and digests as ordinary `objects` items, splitting for the JSON request limit. Recheck scope, ACLs and fixed digests on every request. Ignore stale or missing hints. No region identifier grants content access.
- Promote one cohort at a time only after the writer audit, soak, protocol comparison and agreed latency and resource budgets pass. On mismatch, missing progress, repeated pauses, elevated errors or budget regression, reload both switches to false and stop expansion. Confirm discovery returns false, drain in-flight work, set speculative streams back to zero on restart and replay the baseline. Preserve receipts, leases and retention roots. For integrity or authorization failures, isolate affected replicas and reconcile before restoring traffic.

## 4. Spec 13 ablation record

Run from the repository root in Bash with the isolated test services available.

```bash
set -a && source .env.test && set +a
CARGO_BUILD_JOBS=4 cargo test --lib deterministic_ablation_report -- --nocapture
CARGO_BUILD_JOBS=4 cargo test --lib incr_0
CARGO_BUILD_JOBS=4 cargo test --lib scheduling_off_preserves_protocol_output
CARGO_BUILD_JOBS=4 cargo test --lib anti_starvation
```

The deterministic replay encodes META, OBJECT and CHUNK frames for three small files and one multi-chunk file, verifies received bytes and syncs a temporary file. The link model charges 1 ms per request, 3 ms per backend read and 1 ms per started 64 KiB of wire data, plus 1 ms for durability. Throughput uses wire bytes per simulated second. Tail latency is the maximum of four requests. Wall-clock measurements are separate diagnostics. Collect real p50, p95 and p99 on the canary before drawing performance conclusions.

| Run | Scheduling | Prefetch | Hints | Cache | Throughput B/s | Tail ms | Wire B | Rebuilt B | Retransmitted B | Visited nodes / total | Pauses / failures |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A | off | 0 | off | cold, warm | | | | | | | |
| B | on | 0 | off | cold, warm | | | | | | | |
| C | on | 1 | off | cold, warm | | | | | | | |
| D | on | 1 | on | cold, warm | | | | | | | |

For each arm record `T_mount`, `T_first_useful`, `T_metadata_complete`, `T_content_complete`, `T_durable_complete` in elapsed milliseconds and `failed`. Only the client can establish verified durability. Correlate by request ID with the server's `MST/2 read` debug events. `queue_ms` measures admission and `rpc_ms` covers the remaining operation, including body delivery. Verification and compression spans (`verify_ms`, `compress_ms`) overlap RPC time.

Record `server_rebuild_bytes` for newly materialized metadata (rooted delta bytes or legacy directory root pages). Count `network_retransmit_bytes` at the consumer for previously verified units transferred again. Count `client_traversal_nodes` on each acquisition visit, including reuse boundaries. Run INCR-01 through INCR-07 for cold start, unchanged closure, leaf edit, rename, missing closure records, lost page and server rebuild. Compare traversal with tree size independently of download savings. A warm cache with lost closure records can still require a full walk.
