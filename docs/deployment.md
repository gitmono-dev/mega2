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

**Stop writes before upgrading an existing Redis volume.** If the old instance only saves RDB snapshots, [enable AOF on the running instance](#redis-aof) before running the installer or recreating services with the new template. Switching startup options directly can expose an empty database.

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

The installer recognizes the service list of an older template, but installation and upgrades require both `mega2-data-migrate` and `mega2-snowflake-cutover`. If either job is missing, the installer stops before removing the existing gateway. Update the template first. The installer explicitly runs the cutover job for a verified fresh database. Only `mega2-snowflake-cutover` belongs to the `upgrade` profile. A normal `docker compose up` skips cutover and waits for `mega2-data-migrate` to succeed before starting `mega2`.

When you customize the mega2 image and data directory, the application and migration job share the image and the `/var/lib/mega2` mount. With Linux host networking, changes to PostgreSQL, Redis or Web ports update the relevant application, initialization, cutover and collaboration authorization URLs while preserving paths. On the OrbStack bridge, services still use internal names and container ports such as `megaui-next:7001`. Published ports are for external access only.

#### Gateway files and reinstalling with retained data

Use a template with migration and cutover jobs. Back up project settings, credentials and persistent data first. On Linux the installer adjusts only the root of a newly created, dedicated Mega2 or RustFS data directory after checking that it is empty. Existing directories must be writable by UID 10001. If access fails, check each path component, ownership and ACLs. Remove symlinks from the path and grant directory access to 10001 as needed. For legacy bind mounts verify the dedicated path and key as described in section 3. Migrate only entries owned by root. Never recursively change shared parents or unrelated files.

For external access, keep the source files owned by the installer user with mode `0400` or `0600`. An offline initialization container copies the image configuration, any gateway profile and the required credentials to separate volumes for this deployment. Directories use `0500` and files use `0400`, owned by `10001:10001`. After verifying readability as that user, the app and cutover job mount `/etc/mega2` and `/run/secrets` read-only. The storage-only `push-token` stays out of the application environment. To rotate it, stop writers, back up the source file, atomically replace it with a new 64-character lowercase hexadecimal token at mode `0600` and rerun the installer. Check `/readyz`, HTTPS and existing data. To roll back, stop the app, restore verified files and matching snapshots, then reinstall. Each deployment uses new volumes. The installer checks ownership before removing unused volumes from the previous deployment.

Reinstalling with retained volumes, rotating credentials and rebuilding the application preserve Redis. Keep `~/.mega2/secrets/<project>/snowflake.json`, replacing `~/.mega2` with your deployment directory if customized. If installation fails after shutdown of the previous HTTPS gateway, it stays offline. Correct the issue, reinstall and verify access. Keep the generated override with the 120-second PostgreSQL startup grace period. The installer checks identity before and after stopping writers. It stops writers and blocks startup if the receipt is missing, either the PostgreSQL or Redis container was replaced, a Redis restart changed the `run_id`, a mount changed, or the persistence settings are incompatible. Stop all writers. Follow [Redis AOF](#redis-aof) to verify backups and migrate persistence. Check that PostgreSQL and Redis are healthy in this project. Follow [Snowflake ID allocation](#snowflake-id-allocation) to audit history and wait until all clocks pass the bound. Automatic confirmation requires a verified fresh database.

For explicit recovery, set `MEGA2_DEPLOY_RECOVER_THROUGH_MS="$THROUGH_MS"` **only for this invocation**. The installer passes it to `--recover-snowflake-through`. Subsequent databases joining this generation also need `MEGA2_DEPLOY_JOIN_GENERATION="$GENERATION"` for `--join-snowflake-generation`. This changes ID allocation state. Verify the receipt and read back existing data. Omit both variables on routine reruns.

A manual cutover outside the installer does not update its receipt. Immediately after bounded recovery, keep all writers and ID issuers stopped. If no IDs have been issued and all slots still match the bound, pass both variables above for this reinstall with the same bound and the new generation to register the receipt. If issuance has resumed, the receipt is uncertain or state has changed, stop writes, repeat the history audit and follow the recovery procedure. For manual commands keep the original project name (`-p`), `--project-directory` and all `-f` files in their original order, including the installer overrides.

### 2.1 Evaluation stacks (local trial, recommended entry)

For local CL builds on Linux, see [Orion2, ScorpioFS and Buck2](orion-compose.md).
The optional overlay enables Cedar enforcement. Requiring CI for merges is a separate choice.

The evaluation stack ships in two platform variants; both pull the **official release image from Docker Hub**, `genedna/mega2:latest` (`pull_policy: always`) — no source build. Components: mega2 + Postgres + Redis + RustFS + `rustfs-init` (creates the `mega2` bucket automatically); mega2 initializes the empty Monorepo during service startup, so **no** `service init` bootstrap is needed.

- [`macos-orbstack-storage-only-compose.yml`](../macos-orbstack-storage-only-compose.yml) — macOS with OrbStack. Containers reach RustFS at `http://rustfs:9000` through Compose DNS. Presigned download URLs use `http://mega2-rustfs.orb.local:9000`. Verify that this name resolves on the host.
- [`linux-storage-only-compose.yml`](../linux-storage-only-compose.yml) — Linux Docker. Publishes Postgres/Redis/RustFS on the host loopback and runs mega2 with `network_mode: host`, so `http://127.0.0.1:29000` is reachable from both sides.

The host in a presigned URL is part of the SigV4 signature. Clients need access to that address and must preserve the host in the link. On OrbStack, the service reads and writes objects over the Compose network and signs URLs for host clients using `mega2-rustfs.orb.local`. On Linux both sides use the same loopback address.

Both files are self-contained — images and named volumes only, with no source build or bind mounts — so no checkout of this repository is needed: download the file of the same name from gitmega.ai and start it from any directory.

Use the startup examples below only for a new evaluation stack. For existing data, follow the [Linux](#linux-volume-migration-and-cutover) or [OrbStack](#orbstack-volume-migration-and-cutover) upgrade steps first. With a standalone template, PostgreSQL initialization may outlast its first health check window. Start it separately with `docker compose -f <file> up -d postgres` and check progress with `ps` and `logs postgres` on the same project. Wait for `healthy` before starting the remaining services. If it stays unhealthy, inspect the logs and keep the volumes.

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

When running `linux-megaui-compose.yml` or `macos-orbstack-megaui-compose.yml` directly, use the template, mega2 and all three MegaUI images from the same coordinated release. Keep using the previous stable set until all images are available. The `website-db-init` service runs `node --import tsx /app/packages/database/src/migrate-locked.ts`. It connects to `postgres` via `DATABASE_ADMIN_URL` to create the database under a lock if needed, then connects to `megaui` via `DATABASE_URL` to run migrations under a lock. The collaboration service starts only after initialization succeeds.

Both templates disable the development bypass. The collaboration service asks the website to check document access via `MEGA_COLLAB_AUTHZ_URL`. Linux uses host networking and calls `http://127.0.0.1:7001/api/internal/collab/access`. OrbStack uses the Compose service name and calls `http://megaui-next:7001/api/internal/collab/access`.

On both platforms, the website reads the browser endpoint from `MEGA_COLLAB_BROWSER_URL=ws://127.0.0.1:7002` at runtime. Only the website and collaboration service share `MEGA_COLLAB_INTERNAL_TOKEN`. This value also signs collaboration tickets. The default is public, so tickets signed with it cannot be trusted even on loopback. Set a private random value in the environment before first startup and use the same value for every Compose command. Recreate both services together when rotating the key. Keep it out of browser settings and avoid sharing the rendered configuration.

**Coordinated releases:** mega2 and MegaUI must publish the same stable version. Both repositories need the matching tag and successful latest CI on `main`; `.github/workflows/docker.yml` blocks image publication when either side is missing the tag or has failing or incomplete CI. The same tag (and its minor channel and `latest`) is published to `genedna/mega2`, `genedna/megaui`, `genedna/megaui-db-init`, and `genedna/megaui-collab`.

**Deploy by digest.** The release workflow checks the version tag and then verifies `linux/amd64` and `linux/arm64` again using the manifest digest returned by Buildx at creation. After verification, `mega2-manifest-digest.txt` and the workflow summary contain the same single-line reference, `<namespace>/mega2@sha256:<64 lowercase hex digits>`. Use that line to pin the deployed image. First check `repo`, `workflow`, `ref`, `head_sha`, `run_id` and `run_attempt` in `mega2-manifest-metadata.json` against the repository, workflow, release tag, commit, run and attempt.

Open the GitHub Actions run for the release tag and confirm the attempt succeeded. Download `mega2-manifest-digest-attempt-<run_attempt>` for that attempt. The workflow requests 90 days of retention. After a rerun, select the artifact by the new attempt number and check that the archive contains both files above.

On `main`, `mono-engine-deploy.yml` tags the Harbor deployment image with the full 40-character commit SHA so operators can trace or roll back a branch deployment to a specific commit. The existing `latest` and seven-character SHA tags remain available. The workflow summary shows the build’s `repository@sha256:…` reference so operators can verify the image for that commit. Stable releases still require the `release-gate` in both repositories.

### Linux volume migration and cutover

For either Linux stack, run these commands from the original deployment directory. For standalone templates, use the download directory or the installer’s project directory. No checkout is required. Pin `MEGA2_IMAGE` to the release digest and back up the volume, database and Redis before upgrading. For every command reuse the original project name (`-p`), `--project-directory`, all `-f` files in order, including installer overrides, and the same environment. Check the volume name and endpoints locally with `--profile upgrade config` so you do not mistake a new empty volume for the old one. Keep rendered secrets private.

Stop all writers and ID issuers. Follow [Redis AOF](#redis-aof) and [Snowflake ID allocation](#snowflake-id-allocation) to verify persistence and audit ID history. For existing deployments export `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER=true` before cutover and startup. In both templates the one-time job `mega2-snowflake-cutover` and the application `mega2` require `network_mode: host`. Both services reference `x-mega2-env: &mega2-env` via `*mega2-env` to share PostgreSQL and Redis endpoints and `MEGA_SNOWFLAKE_DOMAIN`. Preserve the original domain identifier and logical database.

For a fresh database with no history, use the default cutover command. These are the arguments to the image entrypoint. Run the Compose command for your template below.

```text
service migrate --confirm-snowflake-cutover
```

`mega2` waits for successful volume migration. Docker can copy initial files from the image into an empty named volume. Existing volumes retain ownership. The offline migration job runs the following command as root and changes only entries owned by UID 0. `chown -h` updates links themselves, preserving ownership of non-root targets. Do not run this command directly on the host. Configure permissions separately for bind mounts and tmpfs.

```sh
find /var/lib/mega2 -uid 0 -exec chown -h 10001:10001 {} +
```

Use only the subsection for your original stack. Both templates use the same host ports, so run only one stack at a time.

#### MegaUI

With writers offline, migrate the volume.

```bash
docker compose -f linux-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-data-migrate
```

Check that PostgreSQL and Redis are healthy. **Choose only one** of the three cutover commands below. Obtain `THROUGH_MS` from the audit and `GENERATION` from the first database's cutover receipt for this generation.

```bash
# Zero history
docker compose -f linux-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover
```

```bash
# With history
docker compose -f linux-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

```bash
# Join generation
docker compose -f linux-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

Compare the database ID and generation in the receipt with Redis. Keep writers offline on any mismatch. After verification start the application, check `/readyz` and read back an existing object.

#### Storage only

With writers offline, migrate the volume.

```bash
docker compose -f linux-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-data-migrate
```

Check that PostgreSQL and Redis are healthy. **Choose only one** of the three cutover commands below. Obtain `THROUGH_MS` from the audit and `GENERATION` from the first database's cutover receipt for this generation.

```bash
# Zero history
docker compose -f linux-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover
```

```bash
# With history
docker compose -f linux-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

```bash
# Join generation
docker compose -f linux-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

Compare the database ID and generation in the receipt with Redis. Keep writers offline on any mismatch. After verification start the application, check `/readyz` and read back an existing object.

### OrbStack volume migration and cutover

For either OrbStack stack, run these commands from the original deployment directory. For standalone templates, use the download directory or the installer’s project directory. No checkout is required. Pin `MEGA2_IMAGE` to the release digest and back up the volume, database and Redis before upgrading. For every command reuse the original project name (`-p`), `--project-directory`, all `-f` files in order, including installer overrides, and the same environment. Check the volume name and endpoints locally with `--profile upgrade config` so you do not mistake a new empty volume for the old one. Keep rendered secrets private.

Stop all writers and ID issuers. Follow [Redis AOF](#redis-aof) and [Snowflake ID allocation](#snowflake-id-allocation) to verify persistence and audit ID history. For existing deployments export `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER=true` before cutover and startup. The one-time job `mega2-snowflake-cutover` must share the Compose network with `postgres` and `redis`. Check the rendered configuration. The job and `mega2` must have the same nonempty set of networks and use service names and container ports for their dependencies. Both services reference `x-mega2-env: &mega2-env` via `*mega2-env` to share PostgreSQL and Redis endpoints and `MEGA_SNOWFLAKE_DOMAIN`. Preserve the original domain identifier and logical database.

For a fresh database with no history, use the default cutover command. These are the arguments to the image entrypoint. Run the Compose command for your template below.

```text
service migrate --confirm-snowflake-cutover
```

`mega2` waits for successful volume migration. Docker can copy initial files from the image into an empty named volume. Existing volumes retain ownership. The offline migration job runs the following command as root and changes only entries owned by UID 0. `chown -h` updates links themselves, preserving ownership of non-root targets. Do not run this command directly on the host. Configure permissions separately for bind mounts and tmpfs.

```sh
find /var/lib/mega2 -uid 0 -exec chown -h 10001:10001 {} +
```

Use only the subsection for your original stack. Both templates use the container name `mega2-rustfs` and host port 9000, so run only one stack at a time.

#### MegaUI

With writers offline, migrate the volume.

```bash
docker compose -f macos-orbstack-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-data-migrate
```

Check that PostgreSQL and Redis are healthy. **Choose only one** of the three cutover commands below. Obtain `THROUGH_MS` from the audit and `GENERATION` from the first database's cutover receipt for this generation.

```bash
# Zero history
docker compose -f macos-orbstack-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover
```

```bash
# With history
docker compose -f macos-orbstack-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

```bash
# Join generation
docker compose -f macos-orbstack-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

Compare the database ID and generation in the receipt with Redis. Keep writers offline on any mismatch. After verification start the application, check `/readyz` and read back an existing object.

#### Storage only

With writers offline, migrate the volume.

```bash
docker compose -f macos-orbstack-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-data-migrate
```

Check that PostgreSQL and Redis are healthy. **Choose only one** of the three cutover commands below. Obtain `THROUGH_MS` from the audit and `GENERATION` from the first database's cutover receipt for this generation.

```bash
# Zero history
docker compose -f macos-orbstack-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover
```

```bash
# With history
docker compose -f macos-orbstack-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

```bash
# Join generation
docker compose -f macos-orbstack-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

Compare the database ID and generation in the receipt with Redis. Keep writers offline on any mismatch. After verification start the application, check `/readyz` and read back an existing object.

### 2.2 Source-built test / lab stack: `docker/docker-compose-storage-only.yml`

[`docker/docker-compose-storage-only.yml`](../docker/docker-compose-storage-only.yml) is the local / lab reference stack that **builds** the image from source (for deployment rehearsals and smoke tests — not the official distribution form): mega2 + Postgres + Redis + RustFS, using [`config/config-storage-only.toml`](../config/config-storage-only.toml). It can coexist with the IT stack `docker/docker-compose.test.yml` (no port conflicts).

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

**Fresh, empty database only.** Use Bash from the repository root. Prepare a local `0600` test token as described in the [Docker guide](../docker/README.md). Use `MEGA2_PUSH_TOKEN_FILE` for a private deployment file. To reuse an existing image, set `MEGA2_IMAGE` and `MEGA2_PULL_POLICY=never` and skip the build. Pin the same image for the application, private delivery and upgrade jobs.

```bash
set -e
bridge=(docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml)
"${bridge[@]}" build mega2
"${bridge[@]}" up -d --wait postgres redis rustfs-init
offline() { "${bridge[@]}" --profile upgrade run --rm --no-deps -T "$@"; }
offline mega2-data-migrate
offline mega2-private-init
offline mega2-private-check
offline mega2-snowflake-cutover
"${bridge[@]}" up -d --no-deps --wait mega2
curl -fsS http://127.0.0.1:9000/readyz
```

The offline root job `mega2-private-init` mounts the host token and configuration read-only and publishes files atomically to separate dedicated volumes. `mega2-private-check` checks directory mode `0500`, file mode `0400` and readability as `10001:10001`. Both application and cutover mount `/etc/mega2` and `/run/secrets` read-only. To initialize an empty repository after successful cutover, run `"${bridge[@]}" exec -T mega2 mega2 --config /etc/mega2/config.toml service init --yes` once. See the [trunk guide](./deploy-trunk.en.md) section 3 for authorized paths.

**Upgrade an existing installation.** Stop all writers. Back up and verify PostgreSQL, Redis, objects and `mega2-trunk-data`. Follow [Redis AOF](#redis-aof) for online RDB conversion on the original Redis volume. Check the AOF manifest, `appendfsync always` and `noeviction` before starting the new Redis. Use the same project and files to start dependencies, migrate ownership, deliver files and verify readability as above. Migration touches only UID 0. Audit history and wait for all clocks to pass the bound per [Snowflake ID allocation](#snowflake-id-allocation). Replace the empty database cutover command with `offline mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"`. Append `--join-snowflake-generation "$GENERATION"` when joining that generation. A Redis restart also requires fencing and explicit recovery. Verify the new receipt before starting mega2 and reading back old objects.

**Rotation and rollback.** Stop writes, back up and replace the source, select a new project-unique `MEGA2_PRIVATE_REVISION`, deliver and verify again, then recreate the application with `--no-deps --force-recreate`. On failure keep it stopped, restore the previous source, revision and matching snapshots, verify and restart. Check the token and retained data. Remove only unreferenced retired configuration and secret volumes labelled for this project. Preserve the data volumes.

Use `export MEGA2_PRIVATE_REVISION=rev02` (example) and `export MEGA2_PUSH_TOKEN_FILE=/absolute/path/to/token`. Persist the revision and source path in a protected deployment environment file, export them in every new shell and keep them consistent across all Compose commands, including smoke tests. Check the running volume names against the intended revision before recreation. Omitting the revision selects `initial` and can reactivate an old token.

### 2.2.1 `push_auth=none` override variant

Use only on an isolated local machine. Anonymous writes also allow anonymous LFS uploads. Never expose this mode publicly. The override changes only the initializer source. Reuse the Bash function above and stop on any error.

```bash
bridge=(docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml)
"${bridge[@]}" stop mega2
bridge+=(-f docker/docker-compose-storage-only.auth-none.yml)
offline mega2-private-init
offline mega2-private-check
"${bridge[@]}" up -d --no-deps --wait --force-recreate mega2
```

To restore token mode, omit the second `-f` and repeat shutdown, delivery, verification and recreation. For `docker/docker-compose-storage-only.views.yml` prepare the isolated `mega2_hp25_views` database first. Use the same overlay, Redis database 1 and `MEGA_SNOWFLAKE_DOMAIN` for migration, cutover and application.

**Preserving old views data.** The old container holds the database’s Vault key under `/tmp/mega2-hp25-views`. Stop writes and save it before removing or recreating the container. Verify project ownership of the old container, database and `mega2-trunk-data` volume. Use the Bash function above and the base `bridge` array without the auth-none overlay. Set `BACKUP_DIR` to an existing private backup directory. Stop if the destination exists, a key is missing or the backup is incomplete. Never overwrite it.

```bash
set -e
umask 077
bridge=(docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml -f docker/docker-compose-storage-only.views.yml)
"${bridge[@]}" stop mega2
old=$("${bridge[@]}" ps -aq mega2)
test -n "$old"
backup=$(mktemp "${BACKUP_DIR:?}/views.XXXXXXXX")
docker cp "$old:/tmp/mega2-hp25-views/." - >"$backup"
tar -tf "$backup" | grep -Eq '^(\./)?vault/core_key\.json$'
"${bridge[@]}" --profile upgrade run --rm -T --no-deps --entrypoint /bin/sh mega2-data-migrate -ec '
  mkdir -m 700 /var/lib/mega2/hp25-views
  tar -xf - -C /var/lib/mega2/hp25-views
  test -s /var/lib/mega2/hp25-views/vault/core_key.json
' <"$backup"
```

Restrict access to the backup because it contains key material. After import run `mega2-data-migrate`, deliver and verify private files, then recover using the audited bound. Verify old objects before retiring the old environment.

### 2.2.2 Object storage switch

RustFS is the default. For local file storage add `--env-file config/compose.env.storage-only.local` to the Compose options throughout this section. RustFS still starts.


Env file contents: [`config/compose.env.storage-only.local`](../config/compose.env.storage-only.local); backend contract: [`architecture.md`](./architecture.md).

### 2.3 Existing volumes in the integration test stack

[`docker/docker-compose.test.yml`](../docker/docker-compose.test.yml) enables `mega2-data-migrate` only in the `app` profile. Starting base dependencies leaves data untouched. Before upgrading an existing stack, stop writers and back up `mega2-data`. The application waits for the one-off job to succeed. The job uses BusyBox from the test stack's Redis image to run `find -user 0` and `chown -h` as root without networking. It transfers entries owned by UID 0 to `10001:10001` without following symlinks, starting Redis or mounting a Redis data volume.

The test stack defaults to local images. In the `app` profile, `mega2` uses `MEGA2_IMAGE` (default `mega2:local`). In the `web` profile, `website-db-init` uses `MEGAUI_DB_INIT_IMAGE` (default `megaui-db-init:local`). Both `MEGA2_PULL_POLICY` and `MEGAUI_PULL_POLICY` default to `never`. To test prebuilt candidates, specify verified local image IDs, keep both policies at `never` and start with `--no-build`. Before building from source, clear the candidate overrides to use local tags.

In the `web` profile, `megaui-next` uses `MEGAUI_IMAGE` (default `megaui-next:local`) and shares `MEGAUI_PULL_POLICY` with `website-db-init`. Database initialization must succeed in the same project before the website starts. The website reads the browser collaboration endpoint from `MEGA_COLLAB_BROWSER_URL` at runtime. The test stack sets it to `ws://127.0.0.1:17002`. If you change the published collaboration port, update this value in the override file and recreate the website container. The image needs no rebuild. Internal requests still use `http://megaui-collab:7002`.

Use a matching Web image that supports the runtime collaboration endpoint. Older images may lose real-time collaboration. Clear candidate image and pull policy overrides before running the [Web reload script](../scripts/reload-megaui-next.sh) as well, so the build uses local tags.

The `megaui-collab` service uses `MEGAUI_COLLAB_IMAGE` (default `megaui-collab:local`). All three MegaUI services share `MEGAUI_PULL_POLICY`, with `pull_policy: never` by default. The test stack removes `MEGA_COLLAB_DEV_ALLOW_AUTHENTICATED`. The collaboration service checks permissions with the website via `MEGA_COLLAB_AUTHZ_URL=http://megaui-next:7001/api/internal/collab/access`. Both services must have the same `MEGA_COLLAB_INTERNAL_TOKEN`. The public test value is for isolated, disposable test data only. Keep it out of shared deployments and logs.

The `website-db-init` service runs `node --import tsx /app/packages/database/src/migrate-locked.ts` from `/app`. It connects to the maintenance database `postgres` via `DATABASE_ADMIN_URL` to create the database under a lock if needed, then connects to the separate `megaui` database via `DATABASE_URL` to run migrations under a lock. Use a matching MegaUI image that includes this script.

MegaUI's `scripts/e2e-live-stack.sh` still builds only `mega2`, `website-db-init`, `megaui-collab` and `megaui-next`. Migration requires no pre-existing local application image tag. Run `bash tests/k8s_test_volume.sh` to check two passes on isolated temporary volumes.

The test stack has no persistent Redis volume. If keeping an existing database after a Redis restart, follow [Snowflake ID allocation](#snowflake-id-allocation) to stop writers, audit history and perform controlled recovery. Use `down -v` and rebuild only for an isolated test project whose ownership you have verified and whose data you can discard in full.

**Running stacks side by side.** Check that PostgreSQL and Redis are running in a dedicated baseline project. Create a fresh `override.yml` for each run. Extend the example below with `!override` port lists for Web and collaboration using `127.0.0.1::7001` and `127.0.0.1::7002` respectively. Check for conflicting project names, containers, networks and volumes before starting. Verify prebuilt image IDs and wait for the current project's initialization container to exit with code 0 before starting the website. Use the Compose `port` command with the same project and override file to discover the assigned ports. Check for HTTP 200 from `/readyz` on mega2 and collaboration and from `/api/livez` on the website. This example covers only test clients that use the discovered endpoints directly.

Avoid browser sign-in on this dynamic port stack. The default collaboration URL in the page could point to another stack. For browser tests, allocate dedicated loopback ports for the project and update `MEGA_COLLAB_BROWSER_URL`, `APP_BASE_URL`, `BETTER_AUTH_URL` and `BETTER_AUTH_TRUSTED_ORIGINS` in the override file. Check the ports and origins before starting the website.

Test room denial separately when integrating all four images. The website authorization endpoint should return 401 without an internal credential and 200 with `allow=false` for a valid internal credential when the user lacks document access. An unauthorized WebSocket connection should fail authentication and remain unsynchronized. After each run, verify ownership against creation records and labels, remove the run's resources and check for leftovers.

**Concurrent application tests.** Run this example from the repository root with a Docker Compose version that supports `!override`. It only renders the `app` profile and base services and removes the temporary file on exit. Give each stack a unique project name and a matching default network name. Use `!override` to clear host ports for PostgreSQL, Redis and RustFS and map mega2 container port 8000 to a dynamic loopback port. Each project runs its own Redis instance. The `/0` suffix selects a logical database and cannot isolate projects on its own. Review other profiles’ ports and mounts before enabling them.

```bash
(
  set -eu
  WORKDIR="$(mktemp -d)"
  trap 'rm -f "$WORKDIR/override.yml"; rmdir "$WORKDIR"' EXIT
  PROJ="it-$(openssl rand -hex 16)"
  cat > "$WORKDIR/override.yml" <<YAML
services:
  postgres:
    ports: !override []
  redis:
    ports: !override []
  rustfs:
    ports: !override []
  mega2:
    ports: !override ["127.0.0.1::8000"]
    environment:
      MEGA_REDIS__URL: redis://redis:6379/0
networks:
  default:
    name: "${PROJ}-net"
YAML
  COMPOSE_PROFILES= docker compose -p "$PROJ" -f docker/docker-compose.test.yml \
    -f "$WORKDIR/override.yml" --profile app config --quiet
)
```

## 3. Binary / container deployment

If you don't want to build from source, use the official release image on Docker Hub, `genedna/mega2:latest` (the same image the evaluation compose stacks pull). To build the binary yourself:

```bash
cargo build --release -p mega2   # artifact: target/release/mega2
```

The [Dockerfile](../Dockerfile) builds with `rust:1.97-bookworm` and runs on `debian:bookworm-slim` as `mega2:mega2` (UID/GID `10001:10001`). The `MEGA2_CARGO_FEATURES` build argument defaults to an empty string. The image declares ports 8000 and 2222 and includes `curl`. The entrypoint is `/usr/local/bin/mega2`. The default command `service http --host 0.0.0.0 -p 8000` starts HTTP only.

The image prepares `/etc/mega2`, `MEGA_BASE_DIR=/var/lib/mega2` and `MEGA_CACHE_DIR=/var/lib/mega2/cache`. Volumes hide the underlying directories. With a read-only root filesystem, mount writable storage at `/tmp` and the data directory and ensure UID 10001 can create the cache. For older root-owned volumes, stop writes, back up and check ownership with the [Linux](#linux-volume-migration-and-cutover) or [OrbStack](#orbstack-volume-migration-and-cutover) volume migration steps. Complete migration before starting the new image.

Before starting HTTP, SSH or both, Linux and macOS check whether the process can write to and traverse the configured `base_dir` (overridable with `MEGA_BASE_DIR`). Only `EACCES` or `EPERM` triggers the permissions diagnostic. A group-writable directory owned by root (for example `0:10001` with mode `2775`) can pass. Missing directories follow normal initialization.

If the official image cannot access a bind mount, stop all writers and take a backup. When using the installer, verify the actual mount source of `/var/lib/mega2`. With `MEGA2_DATA_DIR` set, the dedicated host directory is `$MEGA2_DATA_DIR/mega2`. An explicit `MEGA2_MEGA2_DATA_DIR` takes precedence. Record key checksums and permissions. When ownership needs migration, run `chown -R 10001:10001 <host-data-dir>` only for a dedicated directory entirely owned by root. For mixed ownership use `find <host-data-dir> -user 0 -exec chown -h 10001:10001 {} +` on the host, replacing the placeholder with the verified absolute path. Avoid recursive ownership changes on shared parent directories, Secret mounts and unrelated volumes. Verify key contents and private permissions before restarting and checking `/readyz`.

Verify the `/var/lib/mega2` mount source above before repairing ownership. If `log.print_std` is off and the cache directory is also unwritable, file logging can fail before the permissions check and hide the ownership diagnostic. Temporarily set `MEGA_LOG__PRINT_STD=true` for troubleshooting.

Select a read-only configuration mount using the [configuration precedence rules](configuration.md) and keep the default command. Check the active push policy at `/api/openapi.json`. The value of `.paths["/api/v1/cl/list"]` is `null` for trunk and a non-null object for review. Health probes cannot distinguish these configurations.

Choose the service shape as needed (full CLI surface in `src/commands/mod.rs` and [`AGENTS.md`](../AGENTS.md)):

- `service http --host 0.0.0.0 -p 8000` — HTTP only (Dockerfile default).
- `service ssh` — SSH only (upload-pack).
- `service multi http ssh -p 8000 --ssh-port 2222` — HTTP + SSH in a single process (the compose stack's usage).

Process management: mega2 is a single long-running process; manage it with systemd or a container restart policy. All state lives in the external dependencies (Postgres / Redis / object storage) and the `MEGA_BASE_DIR` data directory. Config hot reload is a 5-second polling watcher; only whitelisted fields apply live, everything else reports `restart_required` (see [`src/config/reload.rs`](../src/config/reload.rs)) — watch the logs after config edits and restart when required.

On Unix, send `SIGTERM` or `SIGINT` directly to the mega2 service process. During startup, the signal cancels database or Vault initialization and any wait for the HTTP queue lock or SSH host key before binding. The command exits with a nonzero status. This also applies to `service multi`. Once listening, HTTP shuts down gracefully and SSH stops listening with a bounded wait for its task to finish. One-shot commands exit with 143 on `SIGTERM` and 130 on `SIGINT`. On `SIGINT`, `import-repo` performs interrupt cleanup first. See the [user guide](user-guide.md) for recovery steps. `SIGHUP` retains its default OS behavior.

### Redis AOF

The four official evaluation templates reuse the existing Redis named volume at `/data`. Give each Snowflake allocation domain a dedicated Redis instance with a single writable primary, synchronous writes and no eviction. Disable automatic failover. Keep other writers out of the domain and never import a snapshot while the service is running. Flushing each write adds latency to writes and lease renewals. Monitor free space, write errors and renewal times.

**Convert an RDB-only volume to AOF.** Run the Redis commands below in `redis-cli` on the original instance. Keep the same Compose project, files, overrides and volume throughout. If the old instance is offline, first restore it in isolation using the original command and a verified backup. Keep writers stopped and avoid `down -v`.

1. Disable automatic restarts, stop all issuers and other writers in the domain and wait for leases to drain. Check the instance, key count, sentinel values and historical upper bounds. Run `SAVE`, back up `dump.rdb` outside the volume, record its checksum and verify the backup with `redis-check-rdb`.
2. On the live instance, run `CONFIG SET appendfsync always maxmemory-policy noeviction`, then `CONFIG SET appendonly yes`. Wait for `INFO persistence` to confirm that this rewrite finished. Check that `aof_enabled=1`, both `aof_rewrite_in_progress` and `aof_rewrite_scheduled` are 0, and both `aof_last_bgrewrite_status` and `aof_last_write_status` are `ok`. Verify the key count and sentinels. On error, keep writes stopped and retain the original volume and backup.
3. While writes and rewrites are idle, back up the entire `appendonlydir`, including the manifest and every file it references. Compare checksums for each file and run `redis-check-aof appendonlydir/appendonly.aof.manifest` on the backup. Only after verification, stop the old instance and recreate Redis alone with the new template. The temporary `CONFIG SET` settings still require persistent startup options.
4. Use `CONFIG GET appendonly appendfsync maxmemory-policy` to verify the respective values `yes`, `always` and `noeviction`. Recheck sentinels, upper bounds and persistence status. If `dump.rdb` or the AOF directory exists, the template refuses to start with a missing or empty manifest. Verify data integrity even when the manifest exists. Never create an empty manifest or delete old files to proceed.

Restarting Redis changes its `run_id`. Even with intact high-water marks the old generation refuses to issue IDs, and ordinary confirmation cannot restore it. Follow the audited bound recovery procedure below to start a new generation, then register every database before starting issuers. See the [Redis persistence guide](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/).

### Snowflake ID allocation

Allow automatic registration only if you can establish that the namespace has never issued IDs. For existing deployments, restores and clones, set `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER=true` before first startup for all processes that create the full application context. Include service replicas and one-off jobs running `authz bootstrap-admin` or `debug storage-smoke`. This setting preserves validated bindings.

With `database.auto_migrate` enabled and automatic registration allowed, only the process that built the full application context, observed an empty catalog under the migration lock and completed the first migration may register. Before claiming a lease it checks the Redis instance, generation, all 64 slots and their leases. A new domain starts with zero reservations. An existing healthy domain keeps its generation and bounds and gains only the new database binding. If another replica is denied during registration, verify both the marker and generation for the same database before retrying. If registration is interrupted after migration commits, restarting will not recreate the marker. Stop writers, verify the issuance history and perform explicit cutover. Never delete migration history to trigger registration.

Admission is per database. Stop and drain old writers, migrate and complete explicit cutover for that database before running `service init --yes`. Repeated initialization and `--commit-time` require admission too. Standalone initialization never writes the cutover marker. The service and `import-repo remove` must pass the same check.

Automatic registration requires the full application to migrate the empty catalog first. If another command performs the migration, the service loses that opportunity. This includes `service init`, plain `service migrate`, `config secret set/rotate/check`, `config validate --resolve-secrets` and `config vault reset/rekey/restore`. Plain migration does not connect to Redis.

**Explicit confirmation.** Stop all writers and check that Redis is ready. For an unbound database, verify the namespace, database digest, creation time, issuance history and owner against creation and change records outside the deployment. Confirm that no IDs have ever been issued. Treat missing records as prior issuance. Empty tables or a new Redis instance cannot prove that the database has no history. Use the same configuration as the service with a resolved direct Redis URL and run these commands in order.

**Using a Vault reference.** Migration never opens Vault. Store the secret first as described in the [configuration guide](configuration.md). Storing a secret can already run migrations and does not authorize issuance. Explicit confirmation returns `snowflake_redis_override_required` for an unresolved `redis.url`. Use a secure secret injection channel to set `MEGA_REDIS__URL` for the first command below only. Verify that it addresses the same Redis instance, port and logical database as the reference. The command cannot compare them without reading Vault. Keep connection values out of command lines, tickets and logs. Remove the override when the command exits, then initialize and start the service with the original reference.

```bash
mega2 --config /etc/mega2/config.toml service migrate --confirm-snowflake-cutover
mega2 --config /etc/mega2/config.toml service init --yes
```

The first command applies migrations and writes `snowflake_db_id=<digest> snowflake_generation=<generation>` to stdout on success. Check for a zero exit status and verify the receipt before running the second command or starting the service. If closing the connection or writing the receipt fails, the binding may already exist. Keep writers stopped, check the binding and repeat confirmation to retrieve the receipt. Repeating confirmation for a healthy binding in the current generation preserves bounds and leases. Recheck identity and history after any database endpoint change.

- `snowflake_migration_failed` indicates a database connection or migration failure. Keep writers stopped and run plain `service migrate` in a controlled terminal for diagnostics. It may apply pending migrations and does not access Redis or Vault. Correct the problem before confirming again.
- `snowflake_database_close_failed` indicates a failure closing the database connection. Check the recorded binding and repeat confirmation with the same configuration. For Vault references, inject a fresh temporary override for each confirmation and remove it afterward.
- `legacy_lease` indicates an old lease. Verify all legacy processes have stopped and wait for expiring leases to lapse. Persistent keys never expire. Verify history and ownership before an operator removes individual abandoned keys against the records. Removing a lease does not establish issuance history.
- `snowflake_history_bound_required` indicates business data, a failed query or a damaged domain. Check database privileges, locks and domain health. If zero history cannot be proven, keep writers stopped and recover using an audited historical upper bound. For Redis unavailability, repair connectivity first.
- Before reverting to an older binary, drain new processes and run `DEL mega2:snowflake:allocator_version:<db_id>` only for the database in the receipt. Preserve persisted bounds and never flush the domain. Audit bounds again before upgrading. Redis restarts require explicit recovery even with an intact volume.

**Recover an allocation domain using an audited bound.** Use this when rebuilding a historical binding, after a Redis restart or snapshot restore, or when upgrading again after a rollback. Recovery rotates the generation for the entire Redis allocation domain and binds only the current database. For a shared domain, run this step on the first database only. Keep all databases offline and join the others as described below.

1. Disable scheduling, isolate old and new instances for all databases in the domain and stop background and one-off jobs. Account for unregistered processes and legacy fixed workers without leases. Verify that they have exited and cannot write, then wait for all leases to drain.
2. Audit the logical time of every issued ID. For the current 6+8 layout, `1582136402000 + (id >> 14)` gives UTC Unix milliseconds. For older versions, check persisted IDs and outbound records using the actual layout. Cover every database, gaps in backups, logical clock advances, downtime clock skew and all readable reservations. Never substitute the current time. Keep writers offline if you cannot prove the bound.
3. Wait until both application time and Redis `TIME` strictly exceed the bound. Set `AUDITED_EPOCH_MS` to the audited decimal millisecond value and run once with the direct connection or temporary override described above.

```bash
mega2 --config /etc/mega2/config.toml service migrate --confirm-snowflake-cutover --recover-snowflake-through "${AUDITED_EPOCH_MS:?}"
```

Check for exit code zero, verify the digest and `snowflake_generation` in the receipt and check all 64 bounds. In an exclusive domain, confirm the generation changed before initialization or startup. Shared domains must also complete registration for every database. Recheck healthy bindings with `--confirm-snowflake-cutover` alone. Repeating recovery rotates the generation again. Never delete the high-water marks. A generic unavailable error may also mean insufficient Redis write permissions or a host clock before the generator epoch. When the outcome is unclear, keep writers stopped and check clocks, permissions and the actual binding before retrying.

**Join databases to the same generation.** Serialize initial domain creation and offline registration by database. If another creator finished first, keep writers stopped and recheck the current generation, bindings and bounds. Check that the same audit covers every database. The Redis `recovery_through` and slot values are relative milliseconds. Adding `1582136402000` to each should give `AUDITED_EPOCH_MS`. Supply decimal UTC milliseconds without leading zeros. Set `RECOVERY_GENERATION` to the lowercase hyphenated UUID from the first receipt. Select the next database's configuration each time, verify the same Redis instance and logical database and follow the temporary override rules above.

```bash
mega2 --config /etc/mega2/peer.toml service migrate --confirm-snowflake-cutover \
  --recover-snowflake-through "${AUDITED_EPOCH_MS:?}" \
  --join-snowflake-generation "${RECOVERY_GENERATION:?}"
```

Verify exit code zero, the expected database digest and the first database's generation on each receipt. The log field `outcome` distinguishes `confirmed`, `recovered` and `joined`. Keep all issuers stopped until every member is verified. The first successful lease claim permanently closes the window for that generation, even after release.

- `snowflake_recovery_app_clock` and `snowflake_recovery_redis_clock` indicate an invalid or insufficiently advanced application or Redis clock respectively. Check both clocks and wait until both strictly exceed the bound.
- `snowflake_recovery_busy` indicates a worker key. Check isolation and draining across the domain.
- `snowflake_recovery_bound` indicates a malformed reservation or one exceeding the bound. Recheck the audit scope and reservations.
- `snowflake_join_rejected` indicates a mismatch in instance, generation, bound, slots, window or leases. Keep writers stopped and investigate. After a lease claim or Redis restart, drain and audit again, then repeat full domain recovery with a fresh generation. Never reopen the window manually.

**Kubernetes and single-host Compose cutover.** The Kubernetes cutover Job, the single-host `mega2-snowflake-cutover` service and the target application Pod or service must use the same normalized PostgreSQL `host:port/dbname`, current schema, `MEGA_SNOWFLAKE_DOMAIN` and Redis logical database. Never connect the Job directly to the primary while the Pod uses PgBouncer or a different alias. Even when both reach the same database, the resulting `snowflake_db_id` values differ and the Pod refuses to issue IDs.

Disable scheduling, isolate legacy instances and drain all databases and slots `0..=63` across the domain, including unregistered writers. Set `MEGA_CONFIG` to the target configuration file in each Job. Select one command per operation. Disable automatic retries for generation rotation.

For a new database with verified zero issuance history, confirm normally.

```bash
mega2 service migrate --confirm-snowflake-cutover
```

Rotate once on the first database when moving from a pre-v2 release, upgrading after rollback, restarting Redis, changing database identity or recovering history. For routine updates with a healthy binding to the same generation and intact history, plain confirmation suffices. Set `THROUGH_MS` to the audited `AUDITED_EPOCH_MS` above.

```bash
mega2 service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

Check that the audit covers each remaining database. Select each configuration in turn, keeping the same bound and setting `GENERATION` to the `snowflake_generation` field from the first receipt (the value of `RECOVERY_GENERATION` above).

```bash
mega2 service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

The following commands assume the original project and configuration are selected. For every `docker compose` command, reuse the original `--project-directory`, project name (`-p`), environment and all `-f` files in order, including installer overrides. On a single host, verify that `docker compose --profile upgrade config --services` lists `mega2-snowflake-cutover` and that PostgreSQL and Redis are ready. If the service is absent, use the binary procedure only where you can match the application container's normalized database endpoint, Redis address and logical database, current schema and `MEGA_SNOWFLAKE_DOMAIN`. Otherwise stop the cutover. In repository-root Compose templates providing this service, the default command is only for new databases with verified zero issuance history.

```bash
docker compose --profile upgrade run --rm --no-deps mega2-snowflake-cutover
```

For routine updates with a healthy binding to the same generation and intact history, explicitly recheck with `docker compose --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover`. On the first database, override the default and supply a bound when moving from a pre-v2 release, upgrading after rollback, restarting Redis, changing database identity or recovering history.

```bash
docker compose --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

Select each remaining database configuration in turn and join explicitly.

```bash
docker compose --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

**Migration, cloning and rollback.** Compare identity inputs in the [configuration guide](configuration.md). Keep audit evidence and redacted receipts in controlled storage. Omit connection addresses, credentials and query parameters. Recheck the target digest in each case below. An unchanged digest alone cannot establish complete history.

- A `pg_dump` / `pg_restore` into a new database can change the database OID. Restoring in place can preserve it.
- A pre-PostgreSQL 15 `pg_upgrade` can change the database OID. The [PostgreSQL 15 release notes](https://www.postgresql.org/docs/15/release-15.htm) document the change to preserve database OIDs. Check other fields after the upgrade.
- Renaming the database changes the actual name and connection path. Check host, port and path when moving endpoints. Switching to a host alias that differs after normalization changes `snowflake_db_id` even if it points to the same database.
- A physical clone can retain catalog data. When independent clusters share Redis and the same endpoint names, set a distinct stable `MEGA_SNOWFLAKE_DOMAIN` for the clone to prevent reuse of source bindings.

Fence, drain and recover the target as above, then join the remaining databases to that generation. Verify every receipt. If a retired digest differs from all active ones, you may use its saved `snowflake_db_id` to run only `DEL mega2:snowflake:allocator_version:<db_id>`. Keep the domain's persistent high-water marks and start the new instances. Before reverting to an old version, drain new processes and revoke the version marker for the database being rolled back. On re-upgrade, isolate old processes again, audit the entire downtime and rollback interval, and recover with a newly verified bound.

Specify the host, port and database in the PostgreSQL URL authority and path. Snowflake admission rejects `host`, `hostaddr`, `port` and `dbname` query parameters because they can override the connection target. With no explicit port, SQLx uses a valid `PGPORT` or falls back to 5432. Set the same explicit port for cutover and runtime.

Successful admission logs the digest once. In rejection logs, `reason=marker_missing` means that the expected key `mega2:snowflake:allocator_version:<db_id>` is absent or does not contain `v2`. Verify that `mega2:snowflake:generation:<db_id>` matches the high-water mark generation and that none of the 64 slots has a legacy lease. Failure prevents ID issuance. Never fill in keys or delete conflicting slots by hand.

Each writer sharing a Redis logical database needs an exclusive worker lease. Replicas without `MEGA_ID_GENERATOR_WORKER_ID` claim only slots `0..=47`. Count old and new replicas, temporary jobs, and unexpired leases from crashed processes against the limit of 48 dynamic workers at peak rollout. Leases last 30 seconds and normally renew every 15 seconds. After a crash, also allow time for the reservation to expire.

Fixed IDs must be in `48..=63` and require exclusive Redis leases too. Assign a distinct unused reserved ID to each one-shot Job running alongside active pods. Set `MEGA_ID_GENERATOR_WORKER_ID` on that Job alone. Sharing a fixed ID across replicas, using non-digits or an out-of-range value, exhausting the dynamic pool, or losing access to Redis prevents startup. Production has no hash fallback. Stop writes and drain old processes before upgrading, especially older fixed-ID processes that never registered a lease.

The Redis host, port, logical database and fixed `mega2:snowflake:` prefix define the allocation domain. All writers to a given application database must use the same domain. One process may connect to multiple independently admitted PostgreSQL databases but shares a single worker across them. It cannot change domains or fixed IDs. A dedicated thread renews the lease independently of individual application contexts.

Use a single dedicated Redis primary with `appendonly yes`, `appendfsync always` and `maxmemory-policy noeviction`. Persist its data directory and verify backups. Disable automatic failover and never restore snapshots while writers are active. The allocator reads `INFO server` and executes Lua on the same connection. It requires the instance `run_id`, generation and all 64 upper bounds in `mega2:snowflake:hwm:v2`. Missing metadata or mismatched generations prevent admission. After a restart, restore or primary change, stop all writes, prevent rescheduling, drain every writer in the domain and verify backups and the historical issuance bound before repeating cutover. Follow the [domain recovery procedure](#snowflake-id-allocation). Keep the same Redis instance during regular application rebuilds and redeployments. Never delete the high-water marks or fill gaps with zeros.

Each claim or renewal reserves 31 seconds of logical time from the local clock, including up to one second of advance. Graceful release keeps the highest millisecond issued or the previous bound if no IDs were issued. A crash or uncertain outcome retains the full reservation. The next process must advance past this bound even if the lease has expired. Dynamic allocation tries another slot, while a fixed worker waits at most one second. Include clock skew and outstanding reservations in rollout capacity planning. Synchronize clocks across nodes. A detected rollback stops issuance for the current lease.

Renewal uses a single request with a shared budget of at most eight seconds for connection setup, validation and the Redis script. A late wake-up shortens the budget to the earlier of the two existing deadlines. Only the confirmed reply advances the deadline. An uncertain write is never retried. Slow renewals log the elapsed time and budget in milliseconds. Failures also identify the phase.

Each claim or renewal starts a 25-second deadline before the request is sent. Both monotonic and wall clocks must stay below their deadlines, and the wall clock must not go backwards. A failed renewal, timeout or failed ID check permanently stops issuance, cancels the service and causes exit code 1. An independent watchdog terminates a stalled service before the 30-second lease expires. If the entire process or VM is suspended, it must recheck the deadlines on resumption. Let the orchestrator restart the process. Never reclaim a slot in the same process.

On a normal stop, after service cleanup, the process closes ID issuance and saves the exit code before stopping renewal. The total wait for process lease cleanup is at most one second. Release requires the clock to advance beyond the last issued millisecond and both the token and reservation ceiling to match. If release is uncertain, plan restarts as if the lease and reservation were still occupied.

## 4. External dependencies & minimum requirements

For small pods, lower `pack_decode_mem_size` under `[pack]` explicitly. The default `"4G"` does not shrink automatically. You can also set a percentage as described in the [configuration guide](configuration.md). On Linux, the decoder uses the smallest of host RAM and all visible limits in the cgroup hierarchy. With an effective limit of 1 GiB, `"25%"` gives each decode 256 MiB. Leave room for concurrent pushes and other process overhead.

| Dependency | Notes |
| --- | --- |
| PostgreSQL | Required. The compose stack uses 18.x. Extension setup, the bootstrap script, and index recovery for traces search are in the PostgreSQL notes after this table. |
| Redis | Required. The compose stack uses 8.x. |
| Object storage | Required, one of: local filesystem (`storage_type="local"`, single node only), S3-compatible (default; RustFS / MinIO / cloud S3), GCS. Built via `build_object_storage` per [`architecture.md`](./architecture.md). |
| Vault | No external service: the embedded Vault comes from crates.io `libvault` + [`src/contract/vault/`](../src/contract/vault/), see [`architecture.md`](./architecture.md). |

**First Vault initialization**

Start one replica with an exclusive, writable key directory. Vault opens a separate PostgreSQL connection outside the pool and takes session lock `(1297043025, 1229867351)` before inspecting storage. The pool acquisition timeout bounds connecting and waiting for the lock separately. A timeout or shutdown signal while waiting prevents initialization. A reset takes the same lock and deletes data. Never use a reset to retry startup.

Only when storage and claims are both empty does the owner persist a random identifier in `core_key.json.owner` and register it in the database. After initialization, unsealing, runtime token creation and root token revocation, the service writes a `0600` temporary file in the same directory, syncs it, renames it atomically to `core_key.json` and syncs the parent directory. Preserve the original disk and owner file. Never remove markers by hand or take over from an empty disk. If an existing store lacks its key, startup fails. Restore a backup matching the database.

After the rename, Vault records the commit and removes the initialization and owner markers in one transaction, then removes the local owner file. If startup stops midway, retry with one replica on the original disk. Preserve the contents of the regular file `core_key.json.owner` and its Unix mode `0600`, including across volume mounts. Vault clears unfinished initialization data and retries only if the local identifier matches the sole registered owner, the key is absent and the cleanup transaction confirms there are no other claims. After a rename, Vault unseals with the existing key and finishes the transaction. The next successful open removes a valid owner file left behind after commit.

Every writable Vault open takes the lock, including warm starts, configuration commands and replicas with automatic migrations disabled. Use direct connections or session pooling, reserve extra connections and size `database.acquire_timeout` for concurrent replica startup. If initialization is incomplete or the owner file is invalid, stop other replicas, preserve the key directory and database, and verify the original disk, permissions and backups. Clearing only the `vault` table leaves claims in `vault_create_once`. Use `config vault reset --force` for a planned reset only after backing up and explicitly accepting data loss. Reset refuses to proceed during initialization, with an outstanding owner file, when the key path exists but is not a regular file, or when the target mount is read-only. Reset also stops before clearing storage if the existing key cannot be read or the mount cannot be inspected.

If a volume mount changes the mode of a leftover owner file, for example through `fsGroup`, startup can fail even after the database commit. Stop all replicas, back up the database and original disk, and verify the original regular file has one hard link and unchanged contents. Prevent the mount policy from changing the mode again, restore the file mode to `0600` and retry with one replica. If the original disk is lost during initialization, even `--force` on an empty disk is refused. Restore the database and key directory from the same recovery point. Without matching backups, preserve the installation and avoid manual table cleanup. If you have decided to abandon all existing data, deploy afresh with a separate new database and disk.

**Mounting a read-only key for initialized replicas**

Use an exclusive writable directory for the first start. To keep `fsGroup` from changing the mode of `core_key.json.owner`, provision a dedicated directory owned by UID/GID 10001 and avoid recursive group permission changes on the original disk during initialization. After commit and a secure backup, store the `core_key.json` matching the database under that same key in a Secret. Keep it out of images and source control. Merge this Pod fragment into the actual container definition. It assumes `MEGA_BASE_DIR=/var/lib/mega2`.

```yaml
spec:
  securityContext:
    runAsUser: 10001
    runAsGroup: 10001
    fsGroup: 10001
  containers:
    - name: mega2
      volumeMounts:
        - name: vault-key
          mountPath: /var/lib/mega2/vault
          readOnly: true
  volumes:
    - name: vault-key
      secret:
        secretName: mega2-vault
        defaultMode: 0400
```

The example uses the default path. If you mount the Secret at `/run/secrets/mega2` instead, set `MEGA_VAULT__CORE_KEY_PATH` to `/run/secrets/mega2/core_key.json` in the container or set `core_key_path` under `[vault]` to the same file. The environment variable overrides the file setting. Maintenance commands that support `--key-path` give it first priority. Restart all replicas after changing the path. See the [configuration guide](configuration.md).

For an existing key, the writable data directory can use `0:10001 2775` with a separate read-only Secret mount and a `0:10001 0440` key file. At startup, the service resolves `core_key.json → ..data/core_key.json → timestamp directory/core_key.json` and opens the target read-only to check access. The check leaves the key unchanged and accepts any owner with suitable access. If you see `vault core key: permission denied`, check group read access on the target, process groups and traversal permissions on parent directories. Correct the Secret and Pod settings. Avoid recursive ownership changes on the read-only mount. A missing key passes this check. First initialization still requires a single owner.

After kubelet applies `fsGroup`, `defaultMode: 0400` may become `0440`. Ensure UID 10001 can read the file. The service opens the target through `..data`, checks the read-only filesystem flag and reads the key on that same descriptor. The mount directory may remain `1777`. A read-only key must deny group writes and all permissions for others. It must already contain all runtime tokens and no root token. To issue new tokens or update the key, stop the replicas, perform maintenance on the controlled writable disk, update the Secret and restart the replicas. Writable directories and files still use `0700` and `0600` respectively. See the [error guide](errors.en.md).

**PostgreSQL notes:**

- **Concurrent startup migrations**. Each migrating replica opens one extra PostgreSQL connection outside the pool. It holds the session advisory lock `(1297043025, 1229867350)` while applying migrations, seeding queue control and verifying or creating the metadata table family. Reserve one additional connection per starting replica and use a direct connection or session pooling. Startup fails if the lock wait exceeds `database.acquire_timeout` seconds. Retry after other replicas finish. This limit applies only to the lock session and does not time out migration SQL. Production replicas share the lock within a database. Unit tests isolate it by current schema and must retain their own `search_path`.
- **Lock scope**. Automatic migration is on by default. Ordinary startup with no pending migrations, `service init` and Vault configuration commands using the same database initialization path also take the lock. For multiple replicas, size `database.acquire_timeout` for measured upgrade times and consider the effect on the pool. The lock backend must support `client_connection_check_interval`.
- **Separate database roles**. Before creating tables, set default privileges on objects created by the migration role so the runtime role can use schemas and sequences and read and write tables. The metadata family checks permission fingerprints. Changing grants directly on protected objects after provisioning can invalidate them. Initialize or upgrade with the migration role, then start the runtime role without table creation privileges using `database.auto_migrate = false` or `MEGA_DATABASE__AUTO_MIGRATE=false`. This path checks history, the seed and the table family in a read-only transaction. If anything is missing, repair it with the migration role and restart. Keep normal runtime connections writable. A pending migration report may also indicate that the runtime role cannot see the migration history. First check its read access to `seaql_migrations`.

This example applies only to a new database before any tables are created. Create `mega_runtime` without table creation privileges. Before the first migration, have the schema owner execute the first statement and verify that the runtime role inherits no other creation privileges. Run the remaining statements in the target database as the migration role that will create the objects. Restricting defaults to `public` would omit dynamically named `mst2q_*` schemas. Default privileges do not affect existing objects. For an existing database, validate the upgrade on a copy before changing grants on protected tables.

```sql
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
ALTER DEFAULT PRIVILEGES GRANT USAGE ON SCHEMAS TO mega_runtime;
ALTER DEFAULT PRIVILEGES GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO mega_runtime;
ALTER DEFAULT PRIVILEGES GRANT USAGE, SELECT ON SEQUENCES TO mega_runtime;
```

**Pre-upgrade migration Job**

Back up the database. Run a one-shot Job with the target image and an existing configuration file. Supply the migration role's connection details only to the Job. Keep these credentials out of the application replicas. Run the following command.

```bash
mega2 --config /etc/mega2/config.toml service migrate
```

Even with `database.auto_migrate = false`, this command holds the lock described above while applying pending migrations, restoring the `queue_control` singleton and provisioning or verifying the rooted metadata family. It leaves the configuration file unchanged and starts no Vault, Redis, HTTP or SSH services. Continue the rollout only after exit code `0`. On Unix, SIGTERM produces exit code `143`. If the Job fails or is interrupted, pause the rollout, check the database state, resolve the issue and rerun the same command.

**Trace search extension**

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

- For both `trunk` and `review` deployments, point the liveness probe at `GET /healthz`. With a healthy lease it returns `200 {"status":"alive"}` without contacting PostgreSQL or Redis.
- Point the readiness probe at `GET /readyz` and set Kubernetes `timeoutSeconds` to at least `3`. The service allows two seconds in total to acquire a connection and check PostgreSQL. It returns `200 {"status":"ready"}` on success or `503 {"status":"unavailable"}` on failure or timeout. A database outage can then take a replica out of service without triggering a container restart.
- After a Snowflake lease loss, both `GET /healthz` and `GET /readyz` return `503` while the listener can still respond. The process may exit before the next probe. Liveness stays at `200` during ordinary signal-driven shutdown or a PostgreSQL-only outage.
- Both probes accept anonymous requests. Omit the bot assertion header. A forged assertion returns `401`. The existing `GET /api/v1/status` still returns a static response. The Compose `GET /api/openapi.json` check targets the documentation endpoint.
- Readiness uses the same database pool as application requests. Keep probes off public Ingress routes. Sustained pool saturation can take several replicas out of service together. Start with `periodSeconds: 2` and `failureThreshold: 2`, then adjust for how quickly your cluster stops routing traffic. Check kubelet events, pool utilization and database health when troubleshooting.
- For `service http` and `service multi`, `--shutdown-readiness-delay-secs` takes precedence over `MEGA_SHUTDOWN_READINESS_DELAY_SECS`. The default is `0` seconds. Start with `5` on Kubernetes. On shutdown the listener stays open for this interval, `GET /readyz` immediately returns `503 {"status":"draining"}` and `GET /healthz` still returns `200`. The server then stops accepting connections and drains existing requests. Allow time for consecutive probe failures and endpoint updates to propagate. Include the delay in the Pod termination grace period.
- HTTP shutdown allows up to `delay + 10 + 30 + 30 + storage_events.shutdown_grace_seconds + 5` seconds. After the readiness delay (`delay`), the budget covers authorization sync, connection draining, parallel worker joins, storage event draining and five seconds of slack. With the default five seconds for storage events, this totals 80 seconds at `delay=0` or 85 seconds at `delay=5`. `service multi` uses this limit when waiting for HTTP and returns as soon as shutdown completes.
- Set `terminationGracePeriodSeconds >= max(120, 100 + delay, 75 + storage_events.shutdown_grace_seconds + delay + T_multi)` in seconds. `T_multi=21` allows five seconds each for SSH, the configuration watcher, the projection sink and cleanup after a forced abort, plus one second for process lease release. The recommended example of `120` assumes `delay=5` and five seconds for storage events. Recalculate after changing either setting. A 35-second delay with ten seconds for storage events requires at least 141 seconds.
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
