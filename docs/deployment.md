English · [中文](deployment.zh.md)

# Mega2 Deployment Guide

Mega2 is the second-generation Mega engine built for Agents. Its Monorepo service is a core capability; the Agent Traces archive is an optional service surface (the legacy Agent Session Capture API is retired). Mega2 defaults to **trunk / storage-only** mode for standalone Git/API hosting (no built-in Web UI; Libra's `libra mega2 browser` provides basic terminal directory browsing and supported tag operations). For a full browser workspace with Change Lists, Issues, collaborative documents, chat, and agent sessions, deploy Mega2 in `review` mode alongside the open-source [MegaUI](https://github.com/gitmono-dev/megaui) workspace (see §2.1). This guide covers installation, runtime behavior, authentication, and mode changes. Repository and push behavior is summarized in the [User Guide](./user-guide.md). The commented [`config.toml`](../config/config.toml) lists the configuration keys.

## 1. Deployment shape

The default standalone deployment shape is trunk / storage-only (for full-stack MegaUI + Change List deployments, use `push_policy = "review"` as configured in [`config/config-review.toml`](../config/config-review.toml) and `*-megaui-compose.yml`):

- Single public branch `main`; all writes (git push and product API writes) are globally serialized through the MonoWriteQueue and share tip authority; no CL / issue / reviewer / OAuth user routes are registered.
- HTTP surface: Git smart HTTP (`info/refs`, `git-upload-pack`, `git-receive-pack`), LFS (`/info/lfs`, `/api/v1/lfs`), storage-only `/api/v1/*` (status, file/blob, file/tree, preview reads; create-entry / delete-entry / move-entry / edit/save, tags writes), optional OCI `/v2` (`[oci].enabled`), optional narrow user access-token CRUD `/api/v1/user/token` (`list` / `generate` / `{key_id}`, mounted in storage-only only when `oci.enabled = true`, `oci.accept_user_tokens = true`, and `[oauth].website_api_base_url` is non-empty; enabling `oci.enabled` alone does not mount these routes or switch sessions, and `accept_user_tokens` does not change whether `/v2` accepts `access_token`; review mode keeps `/api/v1/user/ssh`), the legacy Agent Session Capture HTTP surface `/api/v1/agent-capture` is retired (its routes are never mounted; session history is uploaded through scoped traces Git and queried through `/api/v1/traces`), Swagger UI `/swagger-ui`, OpenAPI `/api/openapi.json`.
- SSH is upload-pack only (clone / fetch / pull); `ssh_receive_pack` must be explicitly `false` — omitting it refuses startup.
- Write auth: `git.push_auth = "token"` (recommended) or `"none"` (controlled networks only). Configure authentication and SSH as described in sections 3–5 of this guide.

## 2. Compose deployment

The Compose files at the repository root fall into two groups: the **official evaluation stack** and the **test / lab stacks**.

### Installer and LAN HTTPS

From this checkout run `./deploy-local.sh ./macos-orbstack-megaui-compose.yml`. On Linux use `./linux-megaui-compose.yml`; for Mega2 storage services only choose the corresponding `*-storage-only-compose.yml`. Without an argument the installer offers a menu and downloads the selected configuration. Choose Simplified Chinese or English at startup, or set `MEGA2_DEPLOY_LANG=en` or `zh` to skip the language menu. Select with arrow keys or a number, press Enter to confirm, or press q in a menu to exit. Invalid input is flagged in place and asked again. During installation each step shows its progress; the full output goes to `~/.mega2/logs/deploy-local-<time>.log` (under `logs/` in `MEGA2_DEPLOY_DIR` when set), and a failure shows the end of the log. Terminals narrower than 60 columns, `TERM=dumb` and non-interactive terminals get line-by-line output; set `NO_COLOR` to turn off colors.

1. **Deployment**. Choose whether to include the MegaUI Web workspace or deploy Mega2 storage services only. A supplied file or mode preselects the stack. The installer shows and asks for confirmation of images and pull policy, application settings, and volumes in sequence; each can be edited or you can return to deployment settings. Volumes can use default Docker named volumes, a shared host root, or separate host directories for the four services. Changing directories does not migrate existing data. Existing volumes default to keep; wiping requires typing `wipe` and does not delete files in host bind directories. Next choose whether to enable the Mega2 OCI Registry. The prompt defaults to the current configuration. Official configurations enable the registry at `/v2/` on the Git/API port. Choose "Enable and change the layer limit" to set the largest pushable image layer (default 1G, `[oci].max_upload_chunk_bytes`; preset it with `MEGA2_OCI_MAX_LAYER_SIZE`, for example `4G`). Upload bodies up to that size are buffered in memory, so size it to the available RAM. The next prompt independently controls repository artifact storage. It defaults to enabled. Disabling it removes the artifact API and preserves existing objects.
2. **Access**. New installations default to this device only. To share, choose a host interface and an optional DNS name. The installer reads the Nginx image and HTTPS ports from `x-mega-gateway` in the selected Compose file.
3. **Confirm installation**. Review the project, volume action and endpoints. Open the details or return to either earlier step to edit. Changes take effect on explicit confirmation. For container recreation and volume deletion, the default selection is exit.

For access from other devices, select a host IPv4 interface. New deployments default to the private name `workspace.mega2.internal`; enter another name or `-` to use the IP. Reinstallation retains the previous choice. **The installer does not configure name resolution**: configure DNS or hosts on each client to resolve the chosen name to the selected interface's IP. The default HTTPS ports are 8443 for Web, 9443 for Git/API and 10443 for the object API. Storage-only deployments omit Web. The installer accepts alternate ports. WebSocket collaboration uses the Web origin at `/collab`. Only Nginx binds the selected interface. The object proxy preserves the signed Host and path and retains the storage access policy.

After confirmation the installer creates a private CA and a 397-day server certificate with the IP and optional DNS name in its SAN. Distribute the displayed `ca/ca.crt` through a trusted channel and trust it on each client. The CA key stays on the host. Nginx mounts only the server certificate and its key. Re-running the installer retains the project CA and issues a new leaf certificate; rerun before expiry to renew it. The procedure works without public DNS or ACME. Protect the keys and tokens when backing up `~/.mega2/secrets/<compose-project>/`.

Shared storage-only deployments authenticate with the persistent `push-token` file. MegaUI uses review mode, website sessions and its existing workspace document ACL, including explicit read-only grants. Web and collab images must support `MEGA_COLLAB_BROWSER_URL` and `MEGA_COLLAB_AUTHZ_URL`. The installer checks private health and image compatibility before opening ingress. To withdraw ingress, rerun the installer, select local access and confirm recreation; select keep to retain data volumes.

For a local integration build, build the Web, collab and database-init images from the same MegaUI checkout using a shared tag other than latest. Set `MEGA2_DEPLOY_PULL_POLICY=missing` before invoking the installer and enter the tag under image settings in step one. The default policy is `always`.

Run `./deploy-local.sh --self-test-gateway` from the repository to validate the Compose, certificate and binding configuration for both platforms and deployment modes. This offline check requires Docker Compose CLI, Python 3 and OpenSSL. Starting the stack requires a Docker engine.

### 2.1 Evaluation stacks (local trial, recommended entry)

The evaluation stack ships in two platform variants; both pull the **official release image from Docker Hub**, `genedna/mega2:latest` (`pull_policy: always`) — no source build. Components: mega2 + Postgres + Redis + RustFS + `rustfs-init` (creates the `mega2` bucket automatically); mega2 initializes the empty Monorepo during service startup, so **no** `service init` bootstrap is needed.

- [`macos-orbstack-storage-only-compose.yml`](../macos-orbstack-storage-only-compose.yml) — macOS with OrbStack. Uses OrbStack's `*.orb.local` DNS so that the RustFS endpoint (`http://mega2-rustfs.orb.local:9000`) resolves both on the host and inside containers.
- [`linux-storage-only-compose.yml`](../linux-storage-only-compose.yml) — Linux Docker. Publishes Postgres/Redis/RustFS on the host loopback and runs mega2 with `network_mode: host`, so `http://127.0.0.1:29000` is reachable from both sides.

The two variants exist because artifact **presigned URLs** carry the object-storage endpoint host in their SigV4 signature: one address must serve both the mega2 process (SDK + presigning) and clients on the host (direct blob download), and each platform provides a different mechanism for that shared name.

Both files are self-contained — images and named volumes only, with no source build or bind mounts — so no checkout of this repository is needed: download the file of the same name from gitmega.ai and start it from any directory.

```bash
# Download the file for your platform (no checkout needed), then run docker compose from the same directory
curl -fsSLO https://gitmega.ai/macos-orbstack-storage-only-compose.yml   # macOS + OrbStack
curl -fsSLO https://gitmega.ai/linux-storage-only-compose.yml            # Linux Docker
docker compose -f <file> up -d --wait
docker compose -f <file> logs -f mega2
docker compose -f <file> down      # named volumes keep the data; down -v wipes it
```

Both stacks are a **local-only, anonymous setup**: `push_auth=none`, anonymous reads and writes, and HTTP bound to `127.0.0.1:9000`. Do not rebind to `0.0.0.0` or expose the service through a reverse proxy. For a shared deployment, start from the token-authenticated lab stack below and configure networking and TLS for your environment; for public deployment, use your own orchestration. Start with the [Quick Start](./quick-start.md), then try the [usage recipes](./recipes.md).

For the full mega2 + [MegaUI](https://github.com/gitmono-dev/megaui) workspace, use [`macos-orbstack-megaui-compose.yml`](../macos-orbstack-megaui-compose.yml) or [`linux-megaui-compose.yml`](../linux-megaui-compose.yml). These files keep the storage-only variants unchanged, run mega2 in `review` mode (`config-review.toml`, enabling Change Lists), add `megaui-next`, `megaui-collab`, and `website-db-init`, and create separate `mega2` and `megaui` databases on the shared PostgreSQL service. Both stacks pull their release images from Docker Hub with `pull_policy: always`: mega2 defaults to `genedna/mega2:latest`, and MegaUI uses `genedna/megaui:latest`, `genedna/megaui-db-init:latest`, and `genedna/megaui-collab:latest`. Start them from the mega2 repository root with `docker compose -f <file> up -d --wait`. Web is at `http://127.0.0.1:7001/en/signin`, mega2 API at `http://127.0.0.1:9000`, and collab at `http://127.0.0.1:7002`.

**Coordinated releases:** mega2 and MegaUI must publish the same stable version. Both repositories need the matching tag and successful latest CI on `main`; `.github/workflows/docker.yml` blocks image publication when either side is missing the tag or has failing or incomplete CI. The same tag (and its minor channel and `latest`) is published to `genedna/mega2`, `genedna/megaui`, `genedna/megaui-db-init`, and `genedna/megaui-collab`.

### 2.2 Source-built test / lab stack: `docker/docker-compose-storage-only.yml`

[`docker/docker-compose-storage-only.yml`](../docker/docker-compose-storage-only.yml) is the local / lab reference stack that **builds** the image from source (for deployment rehearsals and smoke tests — not the official distribution form): mega2 + Postgres + Redis + RustFS, mounting [`config/config-storage-only.toml`](../config/config-storage-only.toml). It can coexist with the IT stack `docker/docker-compose.test.yml` (no port conflicts).

Services and host ports (authoritative source is the compose file):

| Service | Container port | Host publish | Notes |
| --- | --- | --- | --- |
| mega2 HTTP | 8000 | `127.0.0.1:9000` | Git smart HTTP + LFS + storage-only API + Swagger UI |
| mega2 SSH | 2222 | `127.0.0.1:2222` | upload-pack only (receive-pack disabled via config) |
| postgres | 5432 | `127.0.0.1:25432` | |
| redis | 6379 | `127.0.0.1:26379` | |
| rustfs API | 9000 | `127.0.0.1:29000` | default S3-compatible object store |
| rustfs console | 9001 | `127.0.0.1:29001` | |
| git-smoke | — | no published ports | `--profile smoke` black-box smoke (see [Observability](#7-observability)) |

First start and bootstrap:

```bash
# First build (context = repo root)
docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml build mega2

# Start (default RustFS; do NOT add --env-file)
docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml up -d --wait

# Empty-volume bootstrap (one-shot; creates the initial graph, starts no listeners)
docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml exec -T mega2 \
  mega2 --config /etc/mega2/config.toml service init --yes
```

**Push token secret**: compose mounts the token file as `/run/secrets/mega2-push-token`, defaulting to `./secrets/mega2-push-token.local` (`secrets/` is gitignored — create it yourself). For real deployments point `MEGA2_PUSH_TOKEN_FILE=/path/to/secret` at the real secret file; never commit plaintext. See the [User Guide](./user-guide.md) for the write-auth model and path-scoped token behavior.

### 2.2.1 `push_auth=none` override variant

[`docker/docker-compose-storage-only.auth-none.yml`](../docker/docker-compose-storage-only.auth-none.yml) is an opt-in override: compose it with the base file via two `-f` flags to remount mega2's config as `config/config-storage-only.none.toml`, and `--force-recreate mega2`:

```bash
docker compose -p mega2-trunk \
  -f docker/docker-compose-storage-only.yml \
  -f docker/docker-compose-storage-only.auth-none.yml \
  up -d --wait --force-recreate mega2
```

> **Warning**: `push_auth=none` means anonymous receive-pack **and anonymous LFS upload**. It is only suitable for controlled internal networks, loopback, or deployments behind a Unix socket front. Never expose it publicly. To revert to token auth: drop the second `-f` and `--force-recreate mega2` again.

### 2.2.2 Object storage switch

The default backend is RustFS (`s3compatible`) — plain `up` works. Add `--env-file` only when switching mega2 to the local filesystem backend (the RustFS container still starts; only mega2's `storage_type` changes):

```bash
docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml \
  --env-file config/compose.env.storage-only.local up -d --wait
```

Env file contents: [`config/compose.env.storage-only.local`](../config/compose.env.storage-only.local); backend contract: [`architecture.md`](./architecture.md).

## 3. Binary / container deployment

If you don't want to build from source, use the official release image on Docker Hub, `genedna/mega2:latest` (the same image the evaluation compose stacks pull). To build the binary yourself:

```bash
cargo build --release -p mega2   # artifact: target/release/mega2
```

[`Dockerfile`](../Dockerfile) containerizes the same artifact: two stages (`rust:1.97-bookworm` builder → `debian:bookworm-slim` runtime), config copied to `/etc/mega2/config.toml`, `MEGA_BASE_DIR=/var/lib/mega2`, `EXPOSE 8000`, `ENTRYPOINT` is mega2, default `CMD` is `service http --host 0.0.0.0 -p 8000`.

Choose the service shape as needed (full CLI surface in `src/commands/mod.rs` and [`AGENTS.md`](../AGENTS.md)):

- `service http --host 0.0.0.0 -p 8000` — HTTP only (Dockerfile default).
- `service ssh` — SSH only (upload-pack).
- `service multi http ssh -p 8000 --ssh-port 2222` — HTTP + SSH in a single process (the compose stack's usage).

Process management: mega2 is a single long-running process; manage it with systemd or a container restart policy. All state lives in the external dependencies (Postgres / Redis / object storage) and the `MEGA_BASE_DIR` data directory. Config hot reload is a 5-second polling watcher; only whitelisted fields apply live, everything else reports `restart_required` (see [`src/config/reload.rs`](../src/config/reload.rs)) — watch the logs after config edits and restart when required.

## 4. External dependencies & minimum requirements

| Dependency | Notes |
| --- | --- |
| PostgreSQL | Required. The compose stack uses 18.x. Extension setup, the bootstrap script, and index recovery for traces search are in the PostgreSQL notes after this table. |
| Redis | Required. The compose stack uses 8.x. |
| Object storage | Required, one of: local filesystem (`storage_type="local"`, single node only), S3-compatible (default; RustFS / MinIO / cloud S3), GCS. Built via `build_object_storage` per [`architecture.md`](./architecture.md). |
| Vault | No external service: the embedded Vault comes from crates.io `libvault` + [`src/contract/vault/`](../src/contract/vault/), see [`architecture.md`](./architecture.md). |

**PostgreSQL notes:**

- **Extension setup:** A fresh storage-only database runs [`docker/traces_pg_trgm_init.sql`](../docker/traces_pg_trgm_init.sql), which installs `pg_trgm` 1.6 in schema `mega2_extensions`, owned by the NOLOGIN role `mega2_traces_ext_owner`. An existing volume does not rerun that init. [`docker-compose-storage-only.auth-none.yml`](../docker/docker-compose-storage-only.auth-none.yml) does not replace the Postgres service, so it keeps the init mount.
- **Bootstrap script:** Set `MEGA2_TRACES_PG_ADMIN_URL` to the target database and `MEGA2_TRACES_PG_APP_ROLE` to the application role, then run `scripts/traces_pg_trgm_bootstrap.sh --check` or `--apply`. `--apply` grants that role `USAGE` on the schema and `EXECUTE` on its functions. It does not grant `CREATE` or ownership. If `pg_trgm` is already in another schema, the script stops with `wrong_namespace` and does not move or drop it. The views database `mega2_hp25_views` is separate: point the admin URL at that database and run the same script.
- **Search index:** The trace fragment GIN index is built by a background task after startup, not by the ordinary migration: a missing or wrong-namespace extension, or a role that cannot create the index, leaves search unavailable but does not stop ordinary startup or traces Git publication. After the operator completes the extension setup, the same running service picks up a valid catalog on its next 60-second check.
- **Controlled recovery:** Run `mega2 --config "$MEGA2_TRACES_CONFIG" traces search-index --action inspect --descriptor-file "$MEGA2_TRACES_GIN_DESCRIPTOR"` with `MEGA2_TRACES_PG_ADMIN_URL` pointing at the target database, then `--action repair --execution-timeout 1800` (allowed range 60..7200 seconds). `repair` rebuilds only a missing index or an exact own invalid index; an unknown or mismatched object is never dropped.

Resource sizing scales with repository size and push concurrency; the write path is globally serialized (MonoWriteQueue), and read-path horizontal scaling is bounded by Postgres / object storage. Validate configuration before deploying with `mega2 --config <path> config validate` (optionally `--show-sources` / `--deny-warnings`); see [`configuration.md`](./configuration.md).

## 5. Production hardening checklist

- [ ] `push_auth = "token"`, with `[[git.push_tokens]]` `paths` narrowed to the minimum component boundaries; **never** expose `push_auth=none` publicly (see the §2.1 warning).
- [ ] Inject credentials via `${file:...}` file mounts or Vault SecretRefs; the committed `config.toml` contains no plaintext (sample: [`config/config.toml`](../config/config.toml)).
- [ ] Terminate TLS at a reverse proxy; point `MEGA_HTTP__PUBLIC_BASE_URL` and the LFS URLs at the external https address (plaintext HTTP registries need an insecure-registry client config; see [`user-guide.md`](./user-guide.md)).
- [ ] `log.print_std = false` so logs land under `mega_cache()/logs`; the compose stack's `print_std=true` suits containers only.
- [ ] Bind host ports to loopback / internal addresses; open only what is needed.
- [ ] Keep `cedar.enforcement` at `off` (a trunk-mode startup requirement; see the [Deployment shape](#1-deployment-shape)).
- [ ] Enable OCI `/v2` explicitly, only when needed (not mounted by default). The legacy `[agent_capture]` section is rejected at startup; remove it from old configs.
- [ ] Leave `[traces].enabled` false until an operator writes a persistent `server_id` UUID. The process does not generate that id. A reload or a new process keeps it. TLS certificate rotation and credential rotation do not replace it.
- [ ] Backups, three parts: Postgres dump, object storage bucket, `mega2 --config <path> config vault backup <destination>` (Vault core key; restore with `config vault restore`, see [`src/commands/config.rs`](../src/commands/config.rs)).

**HTTP traces admission:** HTTP traces permits one receive request and one fetch per process; overload returns a retryable 503. A cancelled receive keeps its permit until the actual decoder worker exits.

**Memory and disk:** Reserve at least 4 GiB of available memory for the process and qualify deployment capacity against measured RSS at the maximum allowed push size; this reservation is not proof of production qualification. Give `TMPDIR` a dedicated writable filesystem, provision for the full history’s bytes and approximately 4–5 inodes per object, and monitor free space and inodes.

**Fetch cost:** Fetch does not truncate history at a fixed size or 300 seconds; full-tip closure reads, synchronous compression, file IO and cleanup can still occupy the runtime. Each fetch negotiation round without `done` also reads and spools the full tip closure to validate want reachability before returning NAK; clients with existing history may incur that cost repeatedly.

**Database waits:** An existing publication lock wait or stuck rollback can retain the sole receive permit, causing all other pushes to receive 503. Monitor database locks and active transactions and resolve the occupancy before restoring traffic. Admission limits do not resolve that database wait automatically.

See the [traces protocol](./refactoring/traces.md) for fixed protocol limits and object-store conditional-create qualification.

## 6. Upgrades and mode changes

- Upgrades: swap the image / binary and restart. Config changes marked `restart_required` take effect only after a restart.
- Switching modes (`review ↔ trunk`) requires startup checks (no open CLs, no active rows in `push_queue`, and explicit `push_auth`) and an index watermark reset. See the [Deployment shape](#1-deployment-shape) and this section for the startup prerequisites.

## 7. Observability

- Health: `GET /api/v1/status`; the compose healthcheck uses `GET /api/openapi.json`.
- Logs: hourly rolling files under `mega_cache()/logs` (stdout when `log.print_std=true`, as in the compose stack).
- API catalog: Swagger UI `/swagger-ui`, OpenAPI JSON `/api/openapi.json`.
- Stack-level smoke: `scripts/git_protocol_smoke_storage_only.sh` (Git protocol) and `scripts/api_write_smoke_storage_only.sh` (API write → Git visibility), Run the smoke scripts from the repository root after bringing up the stack; OCI coverage is included in the deployment stack when enabled.

## 8. Further reading

- Guides for use and development: [`quick-start.md`](./quick-start.md) · [`recipes.md`](./recipes.md) · [`user-guide.md`](./user-guide.md) · [`configuration.md`](./configuration.md) · [`architecture.md`](./architecture.md) · [`contributing.md`](./contributing.md)
- [`deploy-trunk.en.md`](./deploy-trunk.en.md) — the trunk / storage-only operations reference (authentication, SSH, LFS, mode changes, OCI, smoke tests).
- [`test/install-integration-test.md`](./test/install-integration-test.md) — Mega2 & MegaUI installation and full-feature integration testing guide using `deploy-local.sh`.
- [`user-guide.md`](./user-guide.md) — repository paths, branch and tag behavior, and push workflows.
- [`development.en.md`](./development.en.md) — local development and testing.
- [`config/config.toml`](../config/config.toml) + [`refactoring/config.md`](./refactoring/config.md) — configuration keys and their loading / validation semantics.
- [`refactoring/orbit.md`](./refactoring/orbit.md), [`refactoring/vault.md`](./refactoring/vault.md), [`refactoring/oci.md`](./refactoring/oci.md), [`refactoring/agent-capture.md`](./refactoring/agent-capture.md) — subsystem contracts.

### Legacy Capture role preparation

Before the legacy writer fence is activated, the deployment DBA runs the role preparation against the maintenance connection: the old app role must be a plain role (no SUPERUSER, no BYPASSRLS, no CREATEROLE) and distinct from the maintenance role, ownership of the 12 legacy tables and `trace_legacy_write_fence()` moves to the maintenance role, and the app role is proved unable to ALTER those tables or disable their triggers.

DML revocation and fence activation stay separate steps: the revocation removes INSERT/UPDATE/DELETE from the app role and PUBLIC on all 12 tables, fails on an inherited grant, and proves the result with a refused write while no fence is active.

The legacy purge inventory step lists only the frozen manifest prefixes and stores one journal item per object. It requires the journal's active writer fence and does not migrate the database; a cloud backend must prove its native version inventory before the step can pass.

## 9. Installer option schema and read-only config exports (DL-04)

`scripts/deploy_local/py/options_schema.py` is the single declarative source for the
installer options. Every dotted key (`ui.lang`, `compose.*`, `deployment.*`,
`images.*`, `paths.*`, `ports.*`, `access.*`, `features.*`, `oci.*`, `ssh.*`,
`test.*`, `megaui.*`, `ai.*`, `gateway.*`, `database.*`, `feishu.*`, `secrets.*`)
declares its type, default, environment mapping, derivation rule, validator
metadata, `secret` and `persist` flags and an `aliases` list. The global boolean
`deployment.accept_image_drift` is preregistered with the `--accept-image-drift`
CLI spelling so later cards can parse it without touching the schema.
`deployment.accept_image_drift`, `deployment.non_interactive`, `deployment.dry_run`
and `deployment.confirm_wipe` are one-shot operational flags (`persist=false`) and
are never reloaded from saved state.

Each scalar carries a `value_states` label: `unset`, `explicit`, `explicit-empty`
or `auto`. Only `explicit` and `explicit-empty` values of `persist=true` keys are
written to the saved state; auto-derived URLs and paths are never frozen into the
saved JSON and are recomputed on every load. `paths.*` covers the shared data root,
the per-service bind directories and `paths.secrets_dir`, which resolves to
`$DEPLOY_DIR/secrets/$PROJECT` unless it is explicitly overridden. When `config show`
or `--print-config` runs, `deployment.deploy_dir` expands `~` and relative paths
against `HOME`/working directory (default `$HOME/.mega2`), `compose.base_url` derives
from `compose.ref`, empty fallback `MEGA2_*` environment variables (`${VAR:-}`) fall back
to defaults, while the six `${VAR+x}` variables (`MEGA2_RUSTFS_DIR`, `MEGA2_POSTGRES_DIR`,
`MEGA2_REDIS_DIR`, `MEGA2_MEGA2_DATA_DIR`, `MEGA2_TEST_PASSWORD`, `MEGA2_TEST_SSH_PUBKEY`)
preserve explicit empty values (`explicit-empty`, selecting managed Docker volumes for those
service directories even when `MEGA2_DATA_DIR` is set).

Inspection reports a `provenance` label for every scalar. The six precedence
layers are `schema defaults < saved explicit state < --config < MEGA2_* env <
CLI flags/--set/--secret-* < TUI edits`; the winning labels are `default`,
`saved`, `config`, `env`, `secret-file`, `secret-fd`, `cli` and `tui`, and the three
CLI/secret inputs share one precedence tier.

```bash
./deploy-local.sh config defaults
./deploy-local.sh --dump-defaults       # byte-identical to config defaults
./deploy-local.sh config show
./deploy-local.sh --print-config        # same document as config show
```

`config defaults` emits the JSON Schema; `config show` emits deterministic JSON with
`values`, `provenance`, `value_states` and the resolved `paths` object. Both commands
are read-only, write no state file and never open the interactive terminal.

## 10. Strict CLI dispatch, lifecycle gates and legacy environment aliases (DL-42)

The installer CLI accepts only registered commands and arguments. Unknown input
exits non-zero before any deployment-state writes, wizard interaction, Docker,
database or storage operations (CLI dispatch unpacks and cleans up a private
temporary runtime directory when `python3` is available, while missing `python3`
stops before unpacking);
unknown flags and unregistered `config` actions (such as bare `config`,
`config unknown`, or `config frobnicate`, matching the `DL-04` read-only config
export contract) answer `UNKNOWN_ARGUMENT`, while unknown top-level or
lifecycle subcommands (such as `not-a-command`, bare `migrate`,
`migrate frobnicate`, `backup frobnicate`, `update frobnicate`, or bare `test`)
answer `UNKNOWN_SUBCOMMAND`. Lifecycle routes validate arguments before
evaluating their gates: an unregistered subcommand, flag or missing option value
(for example `migrate frobnicate`, bare `migrate`, `migrate --bogus`,
`backup --bogus`, or a value option followed directly by another flag) is
rejected with the structured code and exit status 2. `--accept-image-drift` requires a registered
non-lifecycle export/action such as `--print-config` or `config show` and sets
`deployment.accept_image_drift` with `cli` provenance (duplicate or bare
`--accept-image-drift` fails closed with exit 2). `--print-config` and
`config show` replace every `secret=True` value with `"<redacted>"`, including a
password inherited through `MEGA2_TEST_PASSWORD` from the environment. Invoking
the installer without the new automation flags keeps the traditional
interactive wizard and its positional mode (`megaui`, `MegaUI`, `MEGAUI`,
`storage`, `storage-only`, `STORAGE`, `STORAGE-ONLY`, including leading/trailing
ASCII spaces/tabs, or empty `""`), Compose file (`.yml`/`.yaml` without control
characters), and valid hostful HTTP(S) URL (including valid IDN hostnames,
with case-insensitive `http://` / `https://` scheme normalized prior to wizard
resolution) 100% compatible; malformed HTTP(S) URLs (missing host, malformed
IPv6 brackets, whitespace, control characters, empty or invalid port such as
`[::1]:` or `host:`, even if ending in `.yml`/`.yaml`) and invalid
split (`--flag val`) or inline (`--flag=val`) empty/`-`-prefixed operands fail
closed with exit status 2. Non-wizard invocations and HTTP(S) URL validation
require `python3`; when `python3` is missing from `PATH`, dispatch fails closed
before unpacking or terminal access with exit status 2 and error code
`MISSING_PREREQUISITE`.

Thirteen lifecycle gates are centralized and follow the plan delivery order
(`DL-128 -> DL-131 -> DL-115 -> DL-136 -> DL-32 -> DL-77 -> DL-93 -> DL-114 -> DL-94 -> DL-95 -> DL-112 -> DL-154`),
failing closed with exit status 78 until their designated closure is delivered
(and returning `ROUTE_HANDLER_NOT_REGISTERED` if an unlocked route lacks a
handler). Unit tests can inject an isolated delivery stage or explicit closure
set (`stage=` tests stay isolated from future `DELIVERED_CLOSURES`) to keep
initial all-locked assertions valid, while release integration evaluates
delivered closures (`stage=None`) dynamically.

| Locked route | Machine error | Unlock |
| --- | --- | --- |
| `test --mode=reversible-write` | `REVERSIBLE_WRITE_NOT_YET_ENABLED` | DL-128 |
| `backup` | `BACKUP_NOT_YET_ENABLED` | DL-131 |
| `backup verify`, `--trial-restore` | `BACKUP_VERIFY_NOT_YET_ENABLED` | DL-115 |
| `restore --confirm-destroy` | `RESTORE_NOT_YET_ENABLED` | DL-136 |
| `update --check` | `UPDATE_CHECK_NOT_YET_ENABLED` | DL-32 |
| `update` | `UPDATE_NOT_YET_ENABLED` | DL-77 |
| `migrate unfreeze` | `MIGRATE_UNFREEZE_NOT_YET_ENABLED` | DL-93 |
| `migrate export --intent=drill` | `MIGRATE_EXPORT_NOT_YET_ENABLED` | DL-114 |
| `migrate unfreeze --revoke-receipt` | `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED` | DL-94 |
| `migrate import --intent=drill`, `migrate drill-cleanup` | `MIGRATE_DRILL_NOT_YET_ENABLED` | DL-95 |
| `migrate prepare-target` | `MIGRATE_TARGET_NOT_YET_ENABLED` | DL-112 |
| `migrate revoke-cutover` | `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED` | DL-112 |
| `migrate export --intent=cutover`, `migrate authorize-cutover`, `migrate import --intent=cutover` | `MIGRATE_CUTOVER_NOT_YET_ENABLED` | DL-154 |

All 19 legacy `usage()` environment variables remain validated inputs (using the
same strict installer rules for `MEGA2_TEST_USER`, `MEGA2_TEST_EMAIL`,
`MEGA2_TEST_PASSWORD`, `MEGA2_SSH_PORT`, and `MEGA2_OCI_MAX_LAYER_SIZE`) and are
registered as Schema aliases:

| Variable | Canonical key |
| --- | --- |
| `MEGA2_DEPLOY_LANG` | `ui.lang` |
| `NO_COLOR` | `ui.no_color` (any non-empty value sets `true`, matching `-z "${NO_COLOR:-}"`; empty string keeps default `false`) |
| `MEGA2_COMPOSE_REF` | `compose.ref` |
| `MEGA2_COMPOSE_BASE_URL` | `compose.base_url` |
| `MEGA2_DEPLOY_DIR` | `deployment.deploy_dir` |
| `MEGA2_DEPLOY_PULL_POLICY` | `images.pull_policy` |
| `MEGA2_DATA_DIR` | `paths.data_dir` |
| `MEGA2_RUSTFS_DIR` | `paths.rustfs_dir` |
| `MEGA2_POSTGRES_DIR` | `paths.postgres_dir` |
| `MEGA2_REDIS_DIR` | `paths.redis_dir` |
| `MEGA2_MEGA2_DATA_DIR` | `paths.mega2_data_dir` |
| `MEGA2_TEST_ACCOUNT` | `test.account` |
| `MEGA2_TEST_USER` | `test.user` (`1..64` `[A-Za-z0-9._-]`, rejecting `__anonymous__` and `fs_*`) |
| `MEGA2_TEST_EMAIL` | `test.email` (strictly scoped to `test.email`: single lowercase ASCII email <= 320 chars, no `..` domain labels; generic `email` fields such as `megaui.email_from` retain their existing schema contract) |
| `MEGA2_TEST_PASSWORD` | `test.password` (`""` or 8-128 chars, secret, redacted in every output) |
| `MEGA2_TEST_SSH_PUBKEY` | `test.ssh_pubkey` |
| `MEGA2_SSH_ENABLED` | `ssh.enabled` |
| `MEGA2_SSH_PORT` | `ssh.port` (strict decimal integer `1024..65535`, no surrounding whitespace) |
| `MEGA2_OCI_MAX_LAYER_SIZE` | `oci.max_upload_chunk_bytes` (`oci.max_layer_size` mirrors the canonical value, provenance and value state; accepts exact integer-scaled integer/decimal/unit spellings such as `1.5G`, `1 G`, `1048576B`, `01048576`, `1048576.0` within `1M..64G`) |

Unless explicitly overridden, `paths.secrets_dir` resolves to
`$DEPLOY_DIR/secrets/$PROJECT`.

## 11. External configuration and generic overrides (DL-05)

`scripts/deploy_local/py/config_loader.py` implements the non-interactive inputs.
`--config PATH` accepts a nested JSON object or a dotenv file. Config files must be
regular files: symlinked targets (or ancestors), directories, devices and FIFOs are
refused without blocking (`UNSAFE_PATH`), reads are bounded to one MiB and decoded as
UTF-8. JSON keys and value types are validated against `options_schema.py`: empty
JSON objects on declared scalar leaves fail with `INVALID_VALUE`, undeclared
namespaces fail with `UNKNOWN_OPTION`, and non-standard constants (`NaN`,
`Infinity`) or duplicate/conflicting keys fail with `INVALID_JSON` /
`DUPLICATE_CONFIG_KEY` and exit status 2 before any state is written. Dotenv accepts
only literal `MEGA2_*` string assignments (plus the legacy `NO_COLOR` alias) with
optional `export` and `#` comments (`#` starts a comment only at line start or
after a space/tab, so unquoted values like `longpassword#1`, `#longpassword` or URL
fragments stay literal). Single-quoted strings are taken literally; double-quoted
strings accept only `\"` and `\\` escapes (other backslash escapes fail closed with
`UNSAFE_DOTENV`). A static Python AST whitelist validates every assignment:
variable expansion, command substitution, shell operators, triple quotes, implicit
string concatenation, duplicate names and malformed lines or separators are rejected,
and the file is never executed with `source`.

```bash
./deploy-local.sh --config ./deploy.json --print-config
./deploy-local.sh --config ./deploy.env --set ui.lang=en --print-config
./deploy-local.sh --unset mega2.public_url --print-config
./deploy-local.sh --unset mega2.public_url
```

`--set KEY=VALUE` creates an `explicit` value with `cli` provenance (an empty value
is `explicit-empty`). Any `secret=True` key is rejected with
`SECRET_PLAINTEXT_FORBIDDEN` before processing or persistence; use `--secret-file`,
`--secret-fd`, a legacy environment alias or the no-echo TTY prompt instead.
`--unset KEY` clears the manual or configured override in memory and reactivates
schema derivation. The target saved-state file `<deploy_dir>/deploy-state.json`
is resolved from CLI `--set deployment.deploy_dir`, else `MEGA2_DEPLOY_DIR`, else
`--config` `deployment.deploy_dir`, else `~/.mega2` (`--unset deployment.deploy_dir`
clears the key inside that selected state file rather than switching the target
to `~/.mega2`). `--print-config` / `config show` reads `<deploy_dir>/deploy-state.json`
read-only without modifying disk, while invoking `--unset KEY` without an export
action validates all inputs first and atomically removes that key (unless a later
`--set` re-establishes it) from `<deploy_dir>/deploy-state.json`, leaving unrelated
saved overrides intact. When `deploy-state.json` does not exist on disk, symlinked
`HOME` or deploy directories do not block read-only exports, validation or `--unset`;
when `deploy-state.json` exists, it must be a non-symlink regular file without
symlinked ancestors and readable by the caller (otherwise failing with
`UNSAFE_PATH`), while an unsearchable deploy directory (lacking search/`x`
permission so `lstat` lookup fails with `EACCES` or another non-absence I/O error)
fails closed with `CONFIG_READ_FAILED` (exit `2`) before any read or write rather
than treating the state file as missing. A non-listable directory that still grants
search permission (such as owner mode `0100` or `0300`) permits `lstat` lookup and
read-only access, whereas persisting `--unset` fails with `OPERATION_FAILED`
(exit `2`): before replacing the file when the directory is not writable (e.g.
`0100`), or after atomic replacement when opening the parent directory read-only or
calling `fsync` for durability fails (e.g. `0300`). In general, pre-write
validation errors and pre-rename I/O failures leave `deploy-state.json`
byte-for-byte unchanged, whereas a post-rename parent-directory open or `fsync`
durability error exits `2` (`OPERATION_FAILED`) after the atomic rename has already
committed the updated file (preserving unrelated sibling keys, with no post-rename
rollback). All `--set`, `--unset` and `--accept-image-drift`
flags execute in exact CLI argument order. Passing `--config`/`--set` without `--print-config`/
`config show` validates inputs and exits 0/2 without writing state; combining
override inputs with `--dump-defaults`/`config defaults`, passing duplicate
`--config`, or repeating/mixing export actions fails with `CONFLICTING_ARGUMENT`
(empty/`-`-prefixed operands and trailing non-option tokens after export actions
fail with `UNKNOWN_ARGUMENT`). The resolution order stays
`schema defaults < saved explicit state < --config < MEGA2_* env < CLI flags/--set/--unset/--secret-* < TUI edits`.
Invoking the installer without these automation flags keeps the original interactive
wizard and positional Compose/mode entry unchanged.

## 12. Out-of-band secret channels, non-interactive preflight and wipe confirmation (DL-35)

Use out-of-band channels for `secret=True` options:

```bash
./deploy-local.sh --secret-file test.password=/run/secrets/mega2-test-password --print-config
./deploy-local.sh --secret-fd test.password=3 --print-config 3</run/secrets/mega2-test-password
```

`--secret-file KEY=PATH` requires a regular file owned by the effective user with
no group, other or special mode bits (`0o7077` mask is zero, e.g. `0600` or `0400`,
rejected otherwise with `INSECURE_SECRET_FILE`) and no symlink on the file or any
ancestor directory (`UNSAFE_PATH`). Files are opened with
`O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK` and checked via `fstat`
(`S_ISREG`) before reading, so a FIFO, device or directory fails immediately with
`INVALID_SECRET_FILE` without blocking. `--secret-fd KEY=FD` accepts an
already-open readable regular file or pipe descriptor (`0` or `3..2147483647`;
`1` and `2`, negative/non-decimal/out-of-range descriptors, write-only
descriptors, duplicates and other FD types fail with `INVALID_SECRET_FD` /
`CONFLICTING_ARGUMENT`). When the descriptor refers to a regular file (including
shell redirections such as `3<file`), it enforces the same effective-user
ownership and permission-mode check (`mode & 0o7077 == 0`, rejecting violations
with `INSECURE_SECRET_FILE`); pipe descriptors bypass regular-file
ownership/mode checks and are read via bounded `selectors` polling with a default
5 s timeout (`SECRET_FD_TIMEOUT`) and full nonblocking-pipe support. Both channels
reject unknown options (`UNKNOWN_OPTION`), non-secret keys
(`NOT_A_SECRET_OPTION`), empty references (`INVALID_SECRET_REFERENCE`), payloads
exceeding 64 KiB (`SECRET_TOO_LARGE`) and invalid/multiline/control-character UTF-8
(`INVALID_SECRET_ENCODING`, stripping at most one trailing `\n` or `\r\n`). Secret
values never appear in `argv`, inherited environment variables, errors,
`--print-config` or `config show`; their provenance label is `secret-file` or
`secret-fd`.

`--non-interactive` never opens `/dev/tty`. Independently detectable CLI
overrides (including empty `--set KEY=` strings, invalid `--mode`, unknown
keys, control characters or surrogates in raw `--secret-file` paths, malformed
`--secret-*` references and CLI-withdrawn confirmation or `--unset
deployment.project_name` on `wipe`) and `MEGA2_*` environment values are
pre-validated in memory before probing or opening `deploy-state.json` (zero
pre-rejection state probes or opens for those errors; external `--config`,
`--secret-file` and `--secret-fd` I/O checks run during state resolution prior
to any disk write or Docker call). Full state/path (`saved_state_exists`)
preflight runs once before any state-file write or Docker operation (when
standalone `--unset KEY` commits changes to an existing `deploy-state.json`,
commit-time `unset_saved_values` performs its standard pre-write existence check
and reread); any error exits `2` with zero continuation and zero state mutation.
Invoking `--non-interactive --mode=...` without an action validates inputs and
exits `0` without deploying; leaving `--non-interactive` unset keeps the existing
interactive wizard behavior unchanged.

`--yes` answers ordinary confirmations only and never authorizes destructive
deletion (`WIPE_CONFIRMATION_REQUIRED`, exit `2`). Deleting existing Compose volumes
requires passing explicit `--confirm-wipe`, and a later CLI `--set
deployment.confirm_wipe=false` or `--unset deployment.confirm_wipe` withdraws that
confirmation (`WIPE_CONFIRMATION_REQUIRED`, exit `2`). To protect both legacy YAML-named
installs (`mega2-megaui-linux`, `mega2-linux`, `mega2-megaui-macos`, `mega2-macos`) and
unified logical projects (`mega2` or custom names), `wipe --confirm-wipe` requires an
explicit non-default `deployment.project_name` (`--set`, `--config`, or saved
`deploy-state.json`; an explicit `--set deployment.project_name=mega2` is accepted),
failing closed with `WIPE_PROJECT_REQUIRED` (exit `2`) when only schema default
provenance is present:

```bash
./deploy-local.sh wipe --confirm-wipe --set deployment.project_name=mega2
```

When confirmed, `wipe` performs a single preflight (consuming any `--secret-fd`
input once) resolving `deployment.project_name` and `deployment.dry_run` in exact
`<deploy_dir>/deploy-state.json < --config < MEGA2_* < CLI --set/--unset` order
(failing closed with `CONFIG_READ_FAILED` if an unsearchable directory blocks
probing), then invokes `docker compose -p <project> down -v` with
`COMPOSE_DISABLE_ENV_FILE=1` and declared secret environment aliases stripped
(ignoring caller-directory `.env` files), and verifies no containers or named
volumes labeled `com.docker.compose.project=<project>` remain. Child output is
decoded with UTF-8 replacement and never forwarded verbatim: Docker failures fail
closed with `WIPE_FAILED` (exit `2`) using only bounded safe diagnostic
categories; if Compose reports `"No resource found to remove"`, `wipe` fails
closed with `WIPE_PROJECT_NOT_FOUND` (exit `2`); if Compose reports `"still in
use"` or project containers/volumes remain after `down -v`, `wipe` fails closed
with `WIPE_INCOMPLETE` (exit `2`) instead of exiting `0`. If `dry_run` is active
(`--set` / config / env `DL45_DRY_RUN` set to `1`/`true`/`yes`/`on`), mutating
Docker verbs fail closed before invocation with
`DRY_RUN_CONTAINER_MUTATION_FORBIDDEN` (exit `78`). Managed `wipe` never deletes
host bind directories or their files: nonempty bind data remains intact,
including `schema=0` host bind ownership markers —
`$AUTHORITY_ROOT/.mega2-scope.json` and sibling `.mega2-owner-*` files outside
`PGDATA`.

## 13. Zero-persistence dry-run previews (DL-45)

```bash
./deploy-local.sh --dry-run --non-interactive --mode=storage-only
```

`--dry-run` validates and renders configuration inside a single shell-owned,
current-user-owned `mktemp` preview directory (`$TMPDIR/mega2-preview.*`) with
mode `0700` holding `0600` files (`config.json` and `stdout.json`). Secret
values remain redacted in preview output (`<redacted>`). Combining `--dry-run`
with `--set deployment.dry_run=false` or `--unset deployment.dry_run` is rejected
before any state probe with `CONFLICTING_ARGUMENT` (exit `2`).

The real `$DEPLOY_DIR` / `secrets/$PROJECT` tree and any existing
`deploy-state.json` are never created or modified (even if `--unset KEY` is
passed alongside `--dry-run`), and no persistent key, manifest, lock, or copied
certificate file is generated. Missing preview parents fail closed with
`PREVIEW_PARENT_MISSING` (exit `2`); unsafe parent ownership/permissions or
parents equal to or inside any effective `$DEPLOY_DIR` or saved-state root
(resolved canonically via the loader from defaults, saved `deploy-state.json`,
`--config` JSON/dotenv, `MEGA2_DEPLOY_DIR`, and `--set`/`--unset` before the first
preview or runtime directory write, including indirect
`--set deployment.dry_run=true` invocations) fail closed with `INSECURE_PREVIEW`
(exit `2`) without touching `$DEPLOY_DIR`.

A strict read-only Docker allowlist skips documented global flags (including
`-c`, `-H`, `--host`, `--context`, `--config`, `-l`, `--tls*` with validated
boolean values, `-D`, and combined short flags such as `-Dc` or `-DH`) and
permits only known read-only verbs (`version`, `info`, `ps`, `images`, `inspect`,
`logs`, `volume ls`, `image ls`, etc.) or trailing `--help`/`-h` after a
management group. Every other command, alias (`rmi`, `login`, `manifest`, `node`,
`checkpoint`, `compose`, unknown verbs, or malformed/unknown flags before or
inside a management group) fails closed with
`DRY_RUN_CONTAINER_MUTATION_FORBIDDEN` (exit `78`). `wipe --confirm-wipe --dry-run`
fails closed with exit `78` before container mutation even if saved
`deploy-state.json` is malformed. Read-only rendering never contacts the Docker
daemon.

An `EXIT` trap removes the complete private preview directory tree (including
Python's `config.json`) after normal success or error exit. `SIGINT` (`130`)
and `SIGTERM` (`143`) handlers use atomic deferred-signal handoff around
`mktemp -d` allocation and run through the same `cleanup_tmp` path (masking
nested `INT`/`TERM` signals while removing both `mega2-preview.*` and
`deploy-local-py.*`); direct Python `DryRunPreview` (`--set deployment.dry_run=true`)
also maintains continuous `SIGINT`/`SIGTERM` protection from directory creation
through `BaseException`, `SIGTERM`, and `atexit`. Zero secret-bearing residue
remains.

## 14. Project scope before secrets (DL-06)

`MEGA2_DEPLOY_DIR`, `deployment.project_name` (from saved `$DEPLOY_DIR/deploy-state.json`,
matching `--print-config`, `config show`, and `wipe`), and Compose v2 project naming
rules (`[a-z0-9][a-z0-9_-]{0,62}`, disallowing `.`) are resolved through a single
normalized path-preserving resolver before any path under `$DEPLOY_DIR/secrets/$PROJECT`
is opened. Symlinked `$HOME` or `$MEGA2_DEPLOY_DIR` roots are allowed when `deploy-state.json`
is absent (whereas saved `deploy-state.json` under a symlinked deploy root fails closed
with `UNSAFE_PATH` exit `2` in both `--print-config` and the installer), while `secrets`,
`secrets/$PROJECT`, and `.mega2-scope.json` strictly forbid symlinks and canonical physical
`authority_root` paths agree across Compose labels, `.mega2-scope.json`, and owner markers.
Standalone CLI `-p` flag / non-interactive install dispatch lives outside `DL-06` and
is wired by subsequent CLI-install cards.

The Compose YAML `name` (`mega2-linux`, `mega2-megaui-linux`, `mega2-macos`,
`mega2-megaui-macos`) is not the logical project name; the unified default for fresh
installs is `mega2`. To protect pre-`DL-06` default installs and prevent collisions
between `megaui` and `storage-only` stacks using structured Compose service-key
detection on `scope-labels.yml` / service containers (unaffected by directory names,
label values, or partial overrides that only touch shared `mega2` settings): when
`deployment.project_name` is at schema default and matching-mode legacy YAML-named
state exists alone or alongside a different stack mode at `mega2`, the installer adopts
the legacy YAML project name; if the other stack mode already occupies `mega2`, a fresh
second stack mode isolates under its YAML project name; if both names hold conflicting
stack modes (`STACK_MODE_MISMATCH`) or ambiguous/unrecognized same-mode state
(`AMBIGUOUS_LEGACY_PROJECT`), it fails closed with exit `2` (resolved by setting a
distinct explicit `deployment.project_name` in `$DEPLOY_DIR/deploy-state.json`; changing
`MEGA2_DEPLOY_DIR` alone does not disambiguate Docker Compose projects on the same
daemon unless `deployment.project_name` also differs). Explicit non-default projects fail
closed with `STACK_MODE_MISMATCH` on mode conflicts, stay strictly isolated in
`$DEPLOY_DIR/secrets/$PROJECT`, and never inherit settings or bind paths from legacy
directories.

Services, the default network, and the named volumes `mega2-postgres`, `mega2-redis`,
`mega2-rustfs`, and `mega2-data` receive `com.mega2.project` and
`com.mega2.authority_root` (canonical physical path) before the manifest exists, escaped
(`$$`) against Compose variable interpolation and persisted under
`$AUTHORITY_ROOT/scope-labels.yml` (`0600`). Pre-existing named volumes keep their data
without new labels on upgrades (answer `no` if invoking `docker compose up` manually with
`scope-labels.yml`), and any unrelated container attached to an existing project network
must be detached if Compose recreates that network to apply labels. Forbidden
pre-manifest labels (`com.mega2.deployment_id`, `authority_schema`,
`com.mega2.authority_schema`) are rejected in Compose inputs and verified absent on the
merged final configuration (`final.json`) before containers start.

When host bind mounts are configured (and for any `$DEPLOY_DIR` / `$AUTHORITY_ROOT`
placement check even with named volumes), preflight validation runs before
`install.lock` creation, setting writes, destructive wipes (`down -v`), or directory
creation, and is re-verified physically before any ownership evidence is published:
dangling intermediate symlinks (`UNSAFE_PATH`), uncreatable missing bind ancestors
(`BIND_PATH_UNCREATABLE`), incomplete/unreadable (`0111`) or traversal-capped subtrees inside
an unowned bind target (`BIND_INSPECTION_INCOMPLETE`; already-owned directories and
pre-`DL-06` saved bind upgrades permit private container subfolders such as `PGDATA` and
large data trees while still rejecting any visible nested marker), cross-role or cross-project
overlap/nesting inside or enclosing another bind such as `PGDATA` or `$AUTHORITY_ROOT`
(including absent or existing filesystem case, NFD Unicode, and symlink aliases, as well
as ancestor and descendant evidence scans), and foreign-owner marker conflicts or
inaccessible sibling scope directories under the same `secrets` root
(`BIND_OWNERSHIP_CONFLICT`, naming the conflicting owner and marker for recovery while
skipping unreadable unrelated markers in shared parents and allowing same-owner renamed
directories), as well as same-project cross-role nesting/reuse and cross-parent moved
binds recorded under `.mega2-scope.json`, fail closed beforehand. Device-number (`st_dev`)
renumbering on remount/reboot keeps same-path ownership continuity by inode (`st_ino`),
while genuine directory replacements or restores (changed inode) fall back to strict
inspection and name the stale marker / `.mega2-scope.json` evidence to remove if
intentionally replaced. Directory inode/creation-time identity (`birth`) and persistent volume UUIDs (macOS APFS/HFS+
`vol:`, Linux `/dev/disk/by-uuid`, or ext4/Btrfs `fsid`) preserve protection across
moved-and-remounted directories while avoiding false conflicts on freed inodes or sequential
disks where creation time is recorded (legacy formats without creation time, such as deprecated
128-byte-inode ext4, require clearing stale evidence named in the error if a freed inode is reused);
filesystems or builds lacking both creation time and a persistent volume UUID keep
same-path remount and same-device move protection while moved-and-remounted directories
require owner republication or manual cleanup. `.mega2-scope.json` also retains
un-markered active path reservations and historical physical identities
(`retained_binds`) across disjoint or path-reused updates up to `256` entries, failing closed
(`BIND_OWNERSHIP_CONFLICT`) rather than silently evicting potentially live moved data once
that limit is reached while keeping unrelated projects usable until stale entries are reconciled. When `bind_parent` is writable, sibling ownership
markers `{bind_parent}/.mega2-owner-{role}-{sha256(realpath)[:12]}.json` (`0600`) are
written outside every bind directory beside `$AUTHORITY_ROOT/.mega2-scope.json` (`0600`,
`authority_schema: 0`, `{role, realpath, dev, ino}`); if `bind_parent` is not writable
(e.g. a root-owned mount point), `.mega2-scope.json` still records the bind within that
`$DEPLOY_DIR` while the sibling marker is omitted with a logged warning (note:
cross-`MEGA2_DEPLOY_DIR` ownership detection is unavailable without a sibling marker).
Neither file is written during dry-run previews or when no host bind mounts are
configured.

On macOS OrbStack first installs (`RECREATE != 1`), `.orb.local` DNS resolution is
verified before any wipe or stack startup through a dedicated temporary probe container
with a bounded DNS-safe name (`mega2-orb-probe-{sha256(project)[:12]}-{pid}` probing its
own `.orb.local` hostname using the stack's `redis:8.10.1-alpine3.23` image and
`MEGA2_DEPLOY_PULL_POLICY`), preserving exit code `2` (`ORB_DNS_PROBE_FAILED`) on failure
without blocking on the uncreated RustFS target container. During Compose rendering on
macOS, the installer resolves each project's Orb identity from its persisted
`$AUTHORITY_ROOT/scope-labels.yml` (which records both the effective RustFS
`container_name` and whether the project uses default/legacy preservation or isolated
mode, so an adopted legacy install whose custom container name happens to equal
`{project}-rustfs` still preserves its custom URL scheme and port across reruns) and
existing container state rather than solely from how the project name was chosen: the
default `mega2` project — as well as an adopted pre-`DL-06` legacy default install
(`mega2-macos` or `mega2-megaui-macos` that owns `mega2-rustfs` or its own custom
RustFS container, whether auto-adopted or named explicitly via `deployment.project_name`) —
preserves `container_name: mega2-rustfs` (or its custom user container name) and matching
`.orb.local` addresses (with `/mega2` on MegaUI `S3_PUBLIC_URL`) so existing saved object
URLs continue to work, provided no other project owns that target container. When a
second stack mode is added alongside either an existing unified `mega2` install or an
existing legacy `mega2-macos` / `mega2-megaui-macos` install that owns `mega2-rustfs`,
the new stack automatically isolates to `{project}-rustfs` (`mega2-megaui-macos-rustfs`
or `mega2-macos-rustfs`) and retains that isolated identity across every subsequent
rerun; before wiping or starting containers, the installer checks both the effective
target RustFS container name and its canonical case-insensitive `.orb.local` hostname
(catching mixed-case clashes such as `My-RustFS` versus `my-rustfs`) against existing
Docker containers and recorded `scope-labels.yml` assignments across projects (if any Docker
container/volume lookup fails even after retry, or if multiple regular `rustfs` containers
ambiguously match one project, preflight stops with exit code `2`,
`ORB_CONTAINER_CHECK_FAILED` — remove any stale duplicate `rustfs` container(s) before
retrying — rather than treating failed or ambiguous queries as absent), allowing container
reuse only for a regular (non-one-off) container owned by the same Compose project and
`rustfs` service and stopping with exit code `2` (`ORB_CONTAINER_CONFLICT`) on Compose one-off
containers (`com.docker.compose.oneoff=True`, even with matching project/service),
standalone unlabeled containers, wrong-service occupants, or cross-project conflicts (choose a distinct
`deployment.project_name` to keep both stacks side by side without touching existing data;
archiving or moving aside only the retired stack's
`$DEPLOY_DIR/secrets/<project>/scope-labels.yml` clears a retired recorded custom claim —
such as `my-rustfs` on `mega2-macos`, whose target name differs from the sibling's
inferred default `mega2-rustfs` — as well as switching between two existing stacks that
already share a claim, without deleting data or volumes, though any live container using
that target name still blocks until removed; residual state such as
`$DEPLOY_DIR/secrets/<project>/deploy-local.compose.yml` or leftover containers/volumes
matters when its inferred name matches the target, e.g. stock `mega2-rustfs` for a new
project without an existing claim, in which case move `$DEPLOY_DIR/secrets/<project>`
outside `$DEPLOY_DIR/secrets/` and remove obsolete containers/volumes only after backing
up any needed data; leftover stopped volumes from an un-adopted stack never block an
existing project's own claim, and retained volumes of a retired stack do not block a
non-matching custom target name). Any non-default
isolated project sets `rustfs.container_name` to `{project}-rustfs` (enforcing project
names of at most 56 bytes so `{project}-rustfs` fits the 63-byte DNS label limit), keeps
container-internal `http://rustfs:9000` endpoints untouched (`rustfs-init`, and
`MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL` / `S3_ENDPOINT` in MegaUI), and
canonicalizes/rewrites managed `.orb.local` S3 endpoints (including trailing-dot absolute
DNS spellings such as `mega2-rustfs.orb.local.`, both `http://` and `https://`, and
remapped ports on `MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL` in storage-only and
`MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL` / `S3_PUBLIC_URL` in MegaUI) to
`http://{project}-rustfs.orb.local:9000` (preserving `/mega2` and leaving non-S3 settings
such as `AI_BASE_URL` untouched). Custom user-supplied Compose files that set their own
non-default RustFS container name (e.g. `my-rustfs`, preserving custom/port-less URLs across
default and adopted legacy reruns while canonicalizing trailing dots), non-S3 storage
backends (`STORAGE_TYPE=local`, AWS S3 without an endpoint, or GCS), or intentionally
shared `.orb.local` endpoints (including trailing-dot spellings) preserve those
customizations for default/legacy-default installs (and keep external/shared remote
endpoints intact across projects), while rewriting custom container routes cleanly for
isolated non-default projects. Internal `.orb.local` URLs always retain container port
`9000` even when host S3 port bindings (`ports.rustfs_api`) are remapped, while explicit
`https://` gateway domains (e.g. `https://example.test:10443`) override public endpoints
without being rewritten. For example, two parallel macOS projects `team-a` and `team-b`
render isolated containers `team-a-rustfs` / `team-b-rustfs` and distinct endpoints
`http://team-a-rustfs.orb.local:9000` / `http://team-b-rustfs.orb.local:9000` with zero
cross-project interference. The four root `*-compose.yml` templates remain unmodified.

## 15. Port role matrix and Compose `!override` rendering (DL-25)

All installer port options are registered declaratively in `options_schema.py` (`PORT_ROLE_KEYS`, `PORT_ROLES`, and `json_schema()["x-port-roles"]`) covering the 11 logical port roles across 12 `ports.*` configuration keys (plus the legacy `ssh.port` / `MEGA2_SSH_PORT` alias), with bounds `1024..65535` (rejecting `< 1`, `0`, `< 1024`, or `> 65535` pre-write with `INVALID_VALUE`, exit code `2`). Internal services (`mega2` HTTP, `mega2` SSH, Web, Collab, PostgreSQL, Redis, RustFS API, RustFS Console) always bind loopback `127.0.0.1` by default and never default to `0.0.0.0`, while gateway ports bind `access.bind_ip` (defaulting to `127.0.0.1` until explicitly configured for LAN/`0.0.0.0` access under `access.scope=external`).

| Option key | Service | Host default | Container port | Bind interface | Activation (`mode` / `scope` / `ssh`) |
|---|---|---|---|---|---|
| `ports.mega2_http` | `mega2` | `9000` | `8000` (bridge) / `host` (`-p`) | `127.0.0.1` | `megaui`, `storage-only` / `local`, `external` |
| `ports.mega2_ssh` | `mega2` | `2222` (`12222` when `external`) | `2222` (bridge) / `host` (`--ssh-port`) | `127.0.0.1` | `megaui`, `storage-only` / `local`, `external` / `ssh.enabled=true` |
| `ports.web` | `megaui-next` | `7001` | `7001` (bridge) / `host` (`PORT`) | `127.0.0.1` | `megaui` / `local`, `external` |
| `ports.collab` | `megaui-collab` | `7002` | `7002` (bridge) / `host` (`MEGA_COLLAB_PORT`) | `127.0.0.1` | `megaui` / `local`, `external` |
| `ports.postgres` | `postgres` | `15433` | `5432` | `127.0.0.1` | `linux` default; `macos` when explicitly set |
| `ports.redis` | `redis` | `16380` | `6379` | `127.0.0.1` | `linux` default; `macos` when explicitly set |
| `ports.rustfs_api` | `rustfs` | `29000` | `9000` | `127.0.0.1` | `linux` default; `macos` when explicitly set |
| `ports.rustfs_console` | `rustfs` | `29001` | `9001` | `127.0.0.1` | `local` when explicitly published |
| `ports.gateway_web` | `nginx` | `8443` | matches host port | `access.bind_ip` | `megaui` / `external` |
| `ports.gateway_git` | `nginx` | `9443` | matches host port | `access.bind_ip` | `megaui`, `storage-only` / `external` |
| `ports.gateway_object` | `nginx` | `10443` | matches host port | `access.bind_ip` | `megaui`, `storage-only` / `external` |
| `ports.gateway_ssh` | `nginx` | `2222` | matches host port | `access.bind_ip` | `megaui`, `storage-only` / `external` / `ssh.enabled=true` |

When `access.scope=local` and `ssh.enabled=true`, `mega2` exposes/listens on `ports.mega2_ssh` (default `2222` on `127.0.0.1`). When `access.scope=external` and `ssh.enabled=true`, `nginx` terminates external SSH stream ingress on `access.bind_ip:ports.gateway_ssh` while `ports.mega2_ssh` automatically separates internal loopback SSH to `12222` (or `12223` when `ports.gateway_ssh == 12222`) unless explicitly overridden.

`compose_gen.py` renders bridge-published overrides using Compose's `ports: !override` YAML tag so modified host mappings (for example `127.0.0.1:25433:5432`) replace the base template sequence cleanly instead of merging alongside default ports (`15433`), while Linux `network_mode: host` services (`mega2`, `megaui-next`, `megaui-collab`) omit `ports:` and update `command` (`--host`/`-p`/`--ssh-port`), `PORT`/`MEGA_COLLAB_PORT`, and `healthcheck.test` instead. Before writing any override or state file, static `(bind_ip, port)` collision checking rejects conflicting active roles (including `0.0.0.0` wildcard overlap) with `PORT_CONFLICT` naming the conflicting option keys, while excluding inactive roles (such as `ports.web`/`ports.collab`/`ports.gateway_web` in `storage-only`, `ports.gateway_*` in `local`, SSH roles when `ssh.enabled=false`, and unconfigured DB/Redis/RustFS bridge ports on macOS). Active host TCP conflict probing and dependent `auto` URL recomputation belong to `DL-83`.

