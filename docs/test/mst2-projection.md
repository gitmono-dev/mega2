English · [中文](mst2-projection.zh.md)

# MST/2 fixed projection and composite namespace tests

## Publication boundaries

Apply migrations `m20261222_000200` and `m20261222_000300`. An instance serves the native root until the first composite publication. Pass the complete binding set to `Storage::stage_namespace` through the [trusted writer API](../../src/jupiter/storage/composite_namespace.rs). Use a stable source UUID and `Some(repo_id)` for imports, or the instance UUID and `None` for native checkouts. The commit tree at `scope_path` must match the declared root. The empty `source_subpath` selects that root and other subpaths are relative to it.

Check the candidate with `namespace_readiness`. Pass `None` to `publish_namespace` on the first publication and `Some(current_view_id)` thereafter. Publication rechecks immutable pins. When a source branch advances, explicitly publish a new fixed view. The database retains historical views and their metadata for resolution with `target.kind = "view"` and `target.view_id`. Reads and candidate checks leave the default view unchanged.

## Running tests

Run these commands in Bash at the repository root. The first test command checks projection and range reads in memory. The second runs the [router tests](../../src/api/router/snapshot_issue18_tests.rs) and requires the isolated test database and Redis.

```bash
set -a && source .env.test && set +a
CARGO_BUILD_JOBS=4 cargo test --lib -- ceres::snapshot::namespace:: ceres::snapshot::descriptor:: jupiter::storage::storage_locator:: jupiter::storage::fixed_projection::
CARGO_BUILD_JOBS=4 cargo test --lib issue18::
```

## Acceptance cases

Test names use lowercase IDs with underscores. Several cases share fixed commits and leases.

| IDs | Assertions |
| --- | --- |
| NS-01, NS-02 | Attesting a candidate preserves the native snapshot ID and public capability fields. Unpublished views cannot resolve. |
| NS-03, NS-04 | Apply the source scope and subpath once each. The longest component prefix wins. |
| NS-05, NS-06 | Reject false scope attestations, missing or file subpaths and ancestor file conflicts. |
| NS-07 | List synthetic ancestors and verify all five node classes. |
| NS-08 | Reject removal or replacement of release pins and stale publication preconditions. |
| NS-09, ING-02 | Read an old revision after an update. Compare reused and new page IDs to verify that only the changed branch and ancestors emit new pages. |
| NS-10, ING-03 | Two mounts share pages while their leases and visible paths stay isolated. |
| ING-01, ING-08 | A failed exact range probe prevents map publication. A revoked locator prevents subsequent map and chunk reads. |
| ING-04, ING-05, ING-06, ING-07 | Verify objects, raw bytes, maps, map leaves and exact chunk reads for imported files. |
| ING-09 | Walk every directory and MTP2 radix route. Compare page and proof bytes, entry order and signed cursors with the [on-demand builder](../../src/ceres/snapshot/pages.rs). |
| ING-10 | Serve the fixed snapshot after import tree removal and reject corrupt segment bytes. |
