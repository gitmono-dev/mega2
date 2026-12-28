English · [中文](architecture.zh.md)

# Mega2 Architecture

The original Mega was the first-generation monorepo platform; Mega2 is the second-generation engine built for Agents. Its core capabilities are the Monorepo engine and Agent Traces archive. The recommended Agent setup combines Mega2 with [ScorpioFS](https://github.com/gitmono-dev/scorpiofs), which mounts Monorepo paths as a local filesystem, and [Libra](https://libra.tools), which provides Agent version-control workflows and terminal browsing. This document maps Mega2's modules, storage layers, write path, protocol surfaces, and configuration reload flow. It reflects the source in this checkout; inline `src/...` paths point to the relevant implementation.

> **Scope:** Mega2 defaults to standalone `trunk / storage-only` mode (no built-in Web UI; use Libra's `libra mega2 browser` for terminal browsing), and also supports `review` mode (`push_policy = "review"`) with Change Lists and Cedar authorization for full-stack deployments paired with the open-source [MegaUI](https://github.com/gitmono-dev/megaui) web workspace. The [User Guide](./user-guide.md) covers repository paths, branches, tags, and push behavior; the [Deployment Guide](./deployment.md) covers installation and operations. This page provides an architecture overview and links to implementation references.

## 1. Overview and dependency flow

Mega2 is a second-generation engine for Agent workflows; the first-generation Mega project and this repository are separate codebases. The Monorepo service manages the code tree and Git protocols, while Traces archiving stores and queries Agent session records and operational histories through scoped Git references and dedicated query APIs. Mega2 is a single Cargo package (lib `mega2_core` + binaries; see [`../Cargo.toml`](../Cargo.toml)) and ports and refactors selected parts of the first-generation Mega project; it is not a mirror, and the two repositories do not share identical module boundaries. Evaluate upstream changes against this checkout's code and dependency lockfile before adopting them. Entry point: `src/main.rs` → `cli::parse` → the subcommand registry in `src/commands/mod.rs`. Runtime dependency flow is one-directional: upper layers compose lower layers; lower layers never reference back up.

```
┌────────────────────────────────────────────────────────────┐
│ CLI (src/commands)                                         │
│   service(init/http/ssh/multi) · config · debug · authz-audit │
└───────────────────────────┬────────────────────────────────┘
                            │ assembly (AppContext::new staged bootstrap)
                            ▼
┌────────────────────────────────────────────────────────────┐
│ context::AppContext (composition root, src/context/mod.rs) │
│   Storage · VaultCore · ConfigHandle · redis ConnectionManager │
│   · SharedEntityStore · shutdown tokens                      │
└───────────────────────────┬────────────────────────────────┘
                            │
              ┌─────────────┴─────────────┐
              ▼                           ▼
┌──────────────────────────┐   ┌────────────────────────────┐
│ server::http_server      │   │ server::ssh_server         │
│ (axum router assembly)   │   │ (read-only in storage-only)│
└───────────┬──────────────┘   └───────────┬────────────────┘
            ▼                              │
┌──────────────────────────┐               │
│ api routers / contract:: │◄──────────────┘
│ git_protocol             │
└───────────┬──────────────┘
            ▼
┌──────────────────────────┐
│ ceres (business services:│
│ pack, api_service, lfs…) │
└───────────┬──────────────┘
            ▼
┌────────────────────────────────────────────────────────────┐
│ jupiter storage                                            │
│   ├─ PostgreSQL (sea-orm metadata, callisto entities)      │
│   ├─ object storage (orbit_api contract + orbit backends:  │
│   │    local / S3 / GCS)                                   │
│   └─ Redis (cache / distributed locks)                     │
└────────────────────────────────────────────────────────────┘
```

Key points:

- **`AppContext` is the single composition root** (`src/context/mod.rs:41`). `AppContext::new` bootstraps in stages: `Config::validate` first (fail-closed), then a DB connection → a DB-only `VaultCore` bootstrap → resolution of `vault://` SecretRefs for object storage / Redis → `build_object_storage` → `Storage` → Redis → the notification worker → `init_monorepo` and background tasks (push queue reaper, blob path compensator, tombstone audit). Any stage failing fails startup as a whole.
- **Services do not hold config directly**: `ConfigHandle` (`src/config/reload.rs`) holds the hot-reloadable snapshot, and `AppContext::config()` prefers the snapshot (hot reload in §7).
- **Read-only assembly is a separate path**: read-only ops commands such as `authz-audit` go through `ReadOnlyContext` (`src/context/mod.rs:516`) — a read-only DB connection (no migrations) and a vault opened read-only only when needed, deliberately isolated from the production assembly.

For implementation details, start from the module paths listed in this guide and the development workflow in the Contributing Guide.

## 2. Module responsibilities

| Module (`src/`) | Responsibility |
| --- | --- |
| `commands` | CLI subcommand registry and executors (`service` / `config` / `debug` / `authz-audit`); global flags `--config` / `--profile` (env `MEGA_CONFIG` / `MEGA_PROFILE`). The how-to for adding a subcommand lives in [`contributing.md`](./contributing.md) |
| `common` | Error types (`MegaError` / `MegaResult`), utilities, `canonical_json`, `oci_name` |
| `config` | TOML config pipeline: `loader` (source resolution), `model` (config model), `validate` (startup validation), `secret` (SecretRef), `reload` (hot reload). Note: the config module is `src/config/`, **not** `src/common/config` |
| `context` | The composition root `AppContext` and the read-only assembly `ReadOnlyContext` (see §1) |
| `server` | Service bootstrap: `http_server` (axum router assembly, CORS/session/trace middleware), `ssh_server`, `trace_context` |
| `api` | HTTP handlers and routes: `api_router` (mode-specific `/api/v1` routes), `lfs_router`, `oci_router`, `preview_router`, `tag_router`, `api_write_auth` (product-write auth), `api_doc` (OpenAPI) |
| `api_model` | Request/response DTOs (utoipa schemas) |
| `ceres` | Business services: `protocol` + `pack` (Git smart protocol and pack handling), `api_service` (monorepo read/write core), `lfs`, `oci`, `code_edit`, `snapshot` (MST/2), `github_sync`, `merge_checker` |
| `jupiter` | Storage and service foundation: `storage/` (`*Storage` wrappers), `service/` (`push_queue_service` and friends), `migration/` (sea-orm-migration), `redis/` |
| `callisto` | sea-orm entities, one file per table; re-exported via `pub use crate::callisto::*` in `lib.rs` |
| `orbit_api` + `orbit` | Object-storage contract (traits/config) and backend implementations (local / S3 / GCS), built through `orbit::factory::ObjectStorageFactory` |
| `contract` | Cross-layer contracts: `git_protocol` (smart-protocol mounts and auth context), `policy` (Cedar authorization and entity snapshots), `vault` (product integration layer over libvault), `api` |
| `notification` | Notification dispatch: `NotificationService`, channels (in-app / webhook), triggers |

Detailed layout and conventions (import grouping, error types, comment density) are in [`../AGENTS.md`](../AGENTS.md), sections Project Layout and Code Conventions.

## 3. Storage architecture

Three storage kinds with distinct roles, all accessed through the `jupiter` layer — API/handler code never touches `sea_orm` directly ([`../AGENTS.md`](../AGENTS.md) convention):

1. **Metadata: PostgreSQL + sea-orm** (SQLite for tests). Table entities live in `src/callisto/` (one file per table); above them, one `*Storage` wrapper per domain (`src/jupiter/storage/`: `mono_storage`, `git_db_storage`, `lfs_db_storage`, `push_queue_storage`, `vault_storage`, …), aggregated into `Storage` (`src/jupiter/storage/mod.rs`) over a shared `BaseStorage` connection. Schema evolution goes through the sea-orm-migration migrators in `src/jupiter/migration/`.
2. **Object content: pluggable object storage**. Git objects and LFS object bytes are not stored in the database; `build_object_storage` (`src/jupiter/storage/object_storage.rs`) builds the backend through the orbit factory per `[object_storage].storage_type`: local / S3-compatible / GCS. Contract types live in `src/orbit_api/`, implementations in `src/orbit/`. S3-family credentials accept `vault://` SecretRefs (see §5). Large LFS objects may use FastCDC chunking; the implementation lives under `src/ceres/lfs/`. Traces raw Git objects use their own `traces` namespace and are not stored under `git` or `agent`; the key layout is in [`refactoring/traces.md`](./refactoring/traces.md) §3.
3. **Redis: cache and distributed locks, not a queue**. The git object cache (`GitObjectCache`) and the `RedLock` mutex live in Redis (`src/jupiter/redis/`); the write queue is the Postgres `push_queue` table (see §4) — there is no FIFO/durable queue on the Redis side. The connection is shared via `connection-manager`, and `redis.url` accepts a SecretRef.

Traces raw/staging writes use complete-object conditional creation in the adapter to preserve the first stored content under both upload strategies; the raw layer reads back the bytes to distinguish idempotence from a content conflict. The fixed object limit, retryable conflict classification, memory scope, and qualification of each deployed backend are defined in the [Traces storage contract](./refactoring/traces.md). This preserves the Git/LFS/Artifact/Media upload strategies and does not extend immutability to unused mutable Traces write interfaces.

See the [Configuration Guide](./configuration.md) for storage-related settings and the [Deployment Guide](./deployment.md) for operating the service.

## 4. The write path: MonoWriteQueue

**All writes to `main` are globally serialized by MonoWriteQueue** (`src/jupiter/service/push_queue_service.rs`, backed by the Postgres `push_queue` table + `PushQueueService`). Git push, product API writes (`create-entry` / `delete-entry` / `move-entry` / `edit/save`), CL merges, and import attach share a single tip authority — queue order *is* `main`'s advance order, and no second write path can bypass it. A direct consequence: concurrent pushes land one by one in enqueue order, and conflicts are re-checked against the *current* tip at execution time rather than an enqueue-time snapshot.

**Review and trunk modes share the same queue. They differ in whether a push passes through the CL pipeline first.** In review mode, branch pushes become CLs (`refs/cl/*`) and enter the queue after review and merge. In trunk mode (the default and the mode shipped by this repository), pushes and product API writes enter the queue directly and advance path tips without creating CLs. Mode-switch checks fail closed: Cedar must be off, there must be no open CLs, the queue must be drained, and `push_auth` must be explicit. Violations stop startup; they are not warnings. The [Deployment Guide](./deployment.md) describes the shipped service shape and startup requirements. Both `Config::validate` and `AppContext::new` enforce these checks (`src/context/mod.rs:128`), including service paths that bypass the CLI.

For user-visible push behavior, see the [User Guide](./user-guide.md); deployment requirements are in the [Deployment Guide](./deployment.md).

## 5. Authentication, authorization, and secrets

Authentication, authorization, and secrets serve distinct purposes:

- **Push authentication (authn)**: `git.push_auth = token | none`. Static tokens with constant-time lookup; `paths` prefixes authorize at **component boundaries** (`/project/foo` does not cover `/project/foobar`). Git receive-pack, LFS batch/lock writes, and product API writes share this model; the authenticated identity is separate from the commit author (author is self-declared provenance and takes no part in decisions). The [User Guide](./user-guide.md) explains the available authentication modes and write surfaces.
- **Authorization decisions (authz)**: Cedar (`cedar-policy`; schema `src/contract/policy/mega.cedarschema`, policies `src/contract/policy/mega_policies.cedar`) has three modes: `off / shadow / enforce`. Enforcement applies only in review mode; trunk requires `cedar.enforcement = "off"` and fails startup otherwise. The write path (notify) and read path (guard/push) share one authorization snapshot through `SharedEntityStore` (`src/context/mod.rs:69`). These modes and their scope are summarized here; trunk deployments require `off`.
- **Secrets management**: an embedded Vault — the library comes from the crates.io `libvault` crate (the vendored module was removed on 2026-08-21), and the product integration layer is `src/contract/vault/` (`VaultCore` / `VaultSecretResolver`). Secrets in config are written as `vault://` SecretRefs (`src/config/secret.rs`) for a whitelist of fields — object-storage S3 credentials, `redis.url`, the notification webhook token, storage_events HMAC secrets, etc.; each field is bound to a fixed vault namespace, a resolution failure at startup fails startup, and resolved values are never written back into the config snapshot nor surfaced in error messages. The `config secret` / `config vault` subcommands are its CLI surface.

See the [Configuration Guide](./configuration.md) for SecretRef settings and validation.

### MST/2 snapshot access

`GET /api/v2/snapshots/capabilities` allows anonymous discovery. Generate a high-entropy random token for each deployment and store it in a file readable only by the service account. Set `mst2.auth_token = "${file:/run/secrets/mega2_mst2_token}"` or inject `MEGA_MST2__AUTH_TOKEN`. The token grants deployment-wide snapshot reads. Send it as `Authorization: Bearer <token>` over HTTPS. Review deployments must configure it when enabling MST/2. Only isolated `storage-only` (trunk) labs should omit it, since anyone with network access can then read anonymously.

With `cedar.enforcement = "enforce"`, a website session can also authenticate reads. The service checks `viewRepo` for the requested scope and each absolute repository path derived from a relative request path. The most specific repository ACL applies. Snapshot-bound requests also require the lease returned by resolve in `X-Mega-Snapshot-Lease`. The server rechecks authorization and lease validity before delivery and during streaming.

To rotate credentials, drain traffic, replace the token, change `mst2.authorization_epoch` from its default `"1"` to a new, never-reused nonblank string, and restart all replicas. Update clients and resolve again before resuming traffic. An epoch-only change supports live reload and invalidates outstanding leases. Keep the value consistent across replicas.

For MST/2 cutover or failover (spec 09 §9), stop admitting writes, drain the queue and in-flight transactions, and stop all old writers. Give participating writers a separate database role. Revoke the old role’s direct and inherited write privileges on the registry, refs, queue and publication tables. Verify that the old credentials cannot write. Legacy processes and writers with publication disabled can bypass epoch checks, so shared write credentials leave the cutover incomplete.

Run `mega2 service advance-writer-epoch --yes` without `--namespace` to set the global floor for existing and future namespaces. The default is the current maximum plus one. Use `--epoch <N>` to specify a higher value. Set `mst2.writer_epoch` to the returned `new_epoch` on every new replica and start only publication-enabled writers. A participating stale writer receives `Conflict`, logs `WriterEpochFenced` and increments `mst2_writer_epoch_fenced_total`. Existing valid reader snapshot leases remain unaffected.

## 6. Protocol layer: mount points and switches

`server::http_server::app` assembles the HTTP router for the configured mode (`src/server/http_server.rs:681`). The table lists each surface, its route, and its gate:

| Surface | Mount point | Switch |
| --- | --- | --- |
| Git smart HTTP | `*/info/refs`, `*/git-upload-pack`, `*/git-receive-pack` (catch-all fallback) | always mounted |
| SSH | `service ssh` (dedicated port) | read-only (upload-pack) in storage-only; `git.ssh_receive_pack=false` is mandatory — omitting it refuses startup |
| Git LFS | `/info/lfs` + `/api/v1/lfs` | mounted in both modes; write authorization follows `push_auth` |
| Product API | `/api/v1/*` (status, file/blob, file/tree, preview reads + create-entry/delete-entry/move-entry/edit/save writes + tags) | trunk / storage-only mode |
| Git view URLs (read-only) | `/.filter/<filter_id>.git`, `/.view/<name>.git`, `/.view/<name>@<version>.git` (HTTP and SSH upload-pack) | `[views].enabled` defaults off and requires restart; receive-pack is rejected and LFS under view prefixes returns 404 |
| Views API | `/api/v1/views` (`POST ?wait=true` registration and `GET ?name=&version=`), `GET /api/v1/views/{filter_id}`, `GET /api/v1/views/metrics`; see [views operations](./deploy-trunk.en.md) | `[views].enabled` defaults off and requires restart; mounted only in trunk / storage-only, returns 404 when disabled |
| OCI registry | `/v2/` | `[oci].enabled` and storage-only; fail-closed (not registered) under review |
| OCI user token API | `/api/v1/user/token` (`list`, `generate`, `{key_id}`) | storage-only only when `oci.enabled = true`, `oci.accept_user_tokens = true`, and `[oauth].website_api_base_url` is non-empty (switches to `WebsiteSessionStore`; `oci.enabled` alone keeps anonymous session and omits routes; `accept_user_tokens` does not change `/v2` accepting `access_token`; review keeps `/api/v1/user/ssh`) |
| Traces Git transport | `/.traces/<target_id>.git` (HTTP / SSH `refs/libra/traces`, upload-pack and receive-pack) | `[traces].enabled`, requires operator `server_id` UUID; returns 404 on root namespace when disabled |
| Traces API | `/api/v1/traces/*` (capabilities, targets/resolve, streams, sessions, checkpoints, search) | `[traces].enabled`, mounted only when enabled; included in runtime OpenAPI |
| Legacy Agent Capture (retired) | `/api/v1/agent-capture` (never mounted) | surface and runtime removed; the config loader rejects the legacy section |
| MST/2 snapshot surface | `/api/v2` | nest is static; handlers fail closed unless `[mst2].enabled`; under `review` mode enabling `[mst2]` requires `[mst2].auth_token` (unauthenticated lab mode remains available only under `storage-only`); toggling needs a restart |
| Swagger UI / OpenAPI | `/swagger-ui`, `/api/openapi.json` | always mounted; document content varies by mode |

Ports and container deployment parameters are covered in the [Deployment Guide](./deployment.md); the repo-root `Dockerfile` builds the release image.

For user-facing API and optional service behavior, see the [User Guide](./user-guide.md).

## 7. Configuration and hot reload

The config pipeline lives in `src/config/` (**not** `src/common/config`). Key points:

- **Load order**: `--config` → env `MEGA_CONFIG` → `./config/config.toml` → `$MEGA_BASE_DIR/etc/config.toml` → generated default. A profile (`--profile` / `MEGA_PROFILE`) is a sibling file `config.<profile>.toml` next to the main config, merged before env overrides.
- **Overrides and strictness**: env override pattern `MEGA_<SECTION>__<KEY>`; unknown fields are strictly rejected (leftover keys are errors, not silently ignored). The authoritative list of all config keys is the heavily commented sample [`../config/config.toml`](../config/config.toml); this document does not copy them.
- **Validation timing**: `Config::validate` runs on both the `AppContext::new` and `config validate` paths — service startup and CLI validation apply the same rules.
- **Hot reload**: the service command starts a 5s polling watcher (`CONFIG_RELOAD_POLL_INTERVAL`, `src/commands/service/mod.rs:22`); changes go through `ConfigHandle::reload`: whitelisted fields (`log`, `artifacts_gc`, `buck`, `notification`, `views` except `views.enabled` and `views.allow_anonymous_register`, which require a restart) apply live and notify subscribers, everything else is reported in `restart_required_fields` (`src/config/reload.rs:120`). Candidate configs pass `validate` before applying, and a failed apply can roll back.

See the [Configuration Guide](./configuration.md) for load order, SecretRef, and hot-reload behavior.

## 8. Further reading

- This documentation set: [`quick-start.md`](./quick-start.md) · [`user-guide.md`](./user-guide.md) · [`configuration.md`](./configuration.md) · [`deployment.md`](./deployment.md) · [`contributing.md`](./contributing.md)
- Repository paths, branches, tags, and push behavior: [`user-guide.md`](./user-guide.md)
- Deployment and operations: [`deployment.md`](./deployment.md); local development and testing: [`contributing.md`](./contributing.md)
- Error handling implementation: `crate::common::errors`; repository conventions: [`../AGENTS.md`](../AGENTS.md)
- Contribution flow and code conventions: [`contributing.md`](./contributing.md), [`../AGENTS.md`](../AGENTS.md)
