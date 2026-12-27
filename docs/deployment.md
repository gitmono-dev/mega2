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

After confirmation, default `tls.mode=auto-ca` creates a private CA and a 397-day server certificate with the IP and optional DNS name in its SAN. Distribute the displayed `ca/ca.crt` through a trusted channel and trust it on each client. The CA key stays on the host. Nginx mounts only the server certificate and its key. Re-running the installer retains the project CA and issues a new leaf certificate; rerun before expiry to renew it. The procedure works without public DNS or ACME. Protect the keys and tokens when backing up `~/.mega2/secrets/<compose-project>/`. To supply your own certificate instead, set `tls.mode=custom` as described in §22.

Shared storage-only deployments authenticate with the persistent `push-token` file. MegaUI uses review mode, website sessions and its existing workspace document ACL, including explicit read-only grants. Web and collab images must support `MEGA_COLLAB_BROWSER_URL` and `MEGA_COLLAB_AUTHZ_URL`. The installer checks private health and image compatibility before opening ingress. To withdraw ingress, rerun the installer, select local access and confirm recreation; select keep to retain data volumes.

For a local integration build, build the Web, collab and database-init images from the same MegaUI checkout using a shared tag other than latest. Set `MEGA2_DEPLOY_PULL_POLICY=missing` before invoking the installer and enter the tag under image settings in step one. The default policy is `always`.

Run `./deploy-local.sh --self-test-gateway` from the repository to validate the Compose, certificate and binding configuration for both platforms and deployment modes. This offline check requires Docker Compose CLI, Python 3 and OpenSSL. Starting the stack requires a Docker engine.

### Docker engine preflight (DL-09)

`dl_engine_snapshot` resolves the active Docker endpoint from `DOCKER_HOST` and `DOCKER_CONTEXT`. Setting only one of them uses that selector; setting neither falls back to `docker context inspect`. Because the Docker CLI lets an explicit `DOCKER_CONTEXT` override `DOCKER_HOST`, the snapshot resolves **both** selectors whenever both are set and fails closed with `ENGINE_SELECTOR_CONFLICT` when they resolve to different endpoints. Only local Unix sockets serving Linux containers are accepted; a selected context whose endpoint is remote is refused with `REMOTE_ENGINE`. Keep the returned endpoint, `DaemonID`, `ServerAPIVersion` and mode together for the operation. Pass that JSON to `dl_engine_check` and pin Docker/Compose invocations to that endpoint (`--host`) before every mutation. Stop on drift and start a fresh preflight. Never retarget an in-progress install.

Linux distinguishes rootful, rootful with `userns-remap`, and rootless. Unknown or conflicting security options block the operation. On macOS, select OrbStack and confirm `orbctl status` reports Running. The probe uses `busybox:1.36` and pulls it **only when it is missing locally**: `MEGA2_DEPLOY_PULL_POLICY=never` refuses instead and asks you to preload `busybox:1.36`, and `MEGA2_DEPLOY_PULL_POLICY=always` forces a refresh even when the image is cached. A pull is allowed up to 45 seconds. The probe then starts a short-lived container without pulling during run, resolves its unique `.orb.local` name from **inside that container** with three attempts, and removes the container. If a missing-image pull fails, the local `busybox:1.36` image cache may already have changed unless `MEGA2_DEPLOY_PULL_POLICY=never` is set. If resolution fails, check the OrbStack DNS settings and VPN resolver order.

The installer host check runs `dl_engine_snapshot` (`run_py platform snapshot`) before any mutation and re-verifies with `dl_assert_engine_pin` immediately before every mutating boundary: each `docker rm -f`, `docker compose down -v`, every `up`, every `restart`, every iteration of a legacy-container removal loop, and before host file publication. A `DaemonID` or endpoint change aborts cleanly **before** the mutation. Docker and Compose commands are pinned to the saved endpoint, and the credential and running-port helpers run with `DOCKER_HOST` exported to that endpoint and `DOCKER_CONTEXT` unset, so no helper can drift onto a different context between two checks. `MEGA2_DEPLOY_HOST_OS` (`Linux` or `Darwin`) overrides the detected host operating system for the probe, which is how the same checks run under a fake engine on either platform. Operators can repeat the same pin with `./deploy-local.sh platform snapshot`, and pass the saved JSON on stdin to `./deploy-local.sh platform check`. A failed probe prints `PLATFORM_PREFLIGHT`, `ENGINE_DRIFT`, `ENGINE_SELECTOR_CONFLICT`, `REMOTE_ENGINE` or `UNKNOWN_UID_MAP` and leaves the host unchanged except for a possible `busybox:1.36` cache update after a failed missing-image pull. `./deploy-local.sh platform snapshot --dry-run` reads context and info only. Resource and Compose checks are dispatched as `platform-preflight` and `platform compose` (DL-59 below). Writable bind probes are `platform volumes` (DL-10 below).

### Resource and Compose checks (DL-59)

`dl_resources` (`./deploy-local.sh platform-preflight`) accepts a JSON budget request on stdin. Set `working_bytes` to the working memory per generation excluding uploads and `generation_bytes` to one full generation on disk. `storages` lists every active host path: `VOL_DIR_RUSTFS`, `VOL_DIR_MEGA2`, `VOL_DIR_POSTGRES`, `VOL_DIR_REDIS` and `STATE_DIR` (`storage` remains the first path for older callers). The minimum available RAM is `2 × (working_bytes + oci.max_upload_chunk_bytes)`. The minimum free disk space is `2 × generation_bytes` on **each** distinct backing filesystem (`st_dev`). A roomy disk does not excuse an exhausted one, and the check runs before `install.lock`. Host availability, Linux ancestor cgroup headroom, engine memory and OrbStack VM availability constrain RAM. When the installer runs locally, host `/proc/meminfo` and the installer process cgroup apply; a remote `ENGINE_ENDPOINT` does not make those local measurements describe the remote host. Confirmed unlimited (`max`) or an inactive memory controller is treated as unconstrained. Missing or unresolved nested membership such as `0::/child` fails closed. `check_host` prints `platform_probe.warnings` (`diagnostics degraded:` for missing `ip`, `ifconfig`, `ss` or `lsof` when `access.scope=external`) **before** it aborts if both `ss` and `lsof` are absent. The port check stays mandatory.

Compose must be at least 2.24.4 and actually clear both `env_file: !override []` and `environment: !override {}`. The snapshot records `pull --policy`, `up` and `run` flags separately. Only `MEGA2_DEPLOY_PULL_POLICY=always` resolves every rendered image online and may pin it to a registry digest. `missing` runs `docker image inspect` first: a tag that already exists locally, including an unpublished `dev-local` tag or a locally rebuilt tag that also exists in a registry, is left untouched and is never repinned to a remote digest. Online resolution runs only for images that are absent locally. `never` does not contact a registry. Resolution tries Buildx, Docker manifest inspection and HTTPS Registry v2 with Docker config Basic auth and Bearer token exchange. Retain the index and platform digests separately. Failure to resolve an image that must be fetched blocks the install.

The rendered service `pull_policy` is the selected `images.pull_policy` (`always`, `missing` or `never`). It is not forced to `never` for a normal install. Where `up --help` advertises `--dry-run`, the installer proves the CLI override without starting containers: `docker compose --dry-run up --no-start --pull always` against a sample service whose `pull_policy` is `never`. A planned `Pulling` line shows that `--pull` wins over the service policy, which is why local-only restarts pass `--pull never` when the flag exists. If `up --pull` or `run --pull` is missing (`COMPOSE_UP_PULL=0` / `COMPOSE_RUN_PULL=0`), the local-only operations (`start_gateway`, the Cedar restart, and the Redis `run` inside `prepare_host_volume_dirs` when the policy is `never`) apply a service-level `pull_policy: never` override and verify it with `docker compose config` before the command. If that override cannot be verified, the installer stops. The initial online `up` keeps the requested policy and does not inherit that local-only override.

`--dry-run` on `platform snapshot` permits context and info reads only. The API version can come from the `/info` response header. `./deploy-local.sh platform-preflight --dry-run` and `./deploy-local.sh platform compose --dry-run` start no probe containers. A budget or Compose failure prints `RESOURCE_EXHAUSTED` or `COMPOSE_UNSUPPORTED` and stops before `install.lock`.



### Bind permissions (DL-10)

Send the pinned `engine`, rendered Compose `services`, and `pull_policy` to `dl_volumes` (`run_py platform volumes`). Named volumes are unchanged. The busybox `busybox:1.36` helper and each service image follow that pull policy: `never` does not pull, `always` pulls even when the image is cached, and an omitted policy keeps the DL-09 helper default of `missing`. Compose `user` takes precedence over image `Config.User`. Account lookup and `group_add` determine the UID, GID and supplementary groups. The official root entrypoints drop to postgres (`gosu postgres`) or redis. The Postgres probe writes inside the relative `PGDATA`. Verify Redis overrides such as `999:1000` and RustFS `10001:10001` against the actual image. Mega2 uses `0:0` with the current root runtime and `10001:10001` for a KRD-11 image that declares it.

Rootful IDs map directly, and any rootful UID or GID map other than `0 0 4294967295` is refused. Remapped IDs use the subordinate range. Rootless container ID zero maps to the owner and ID one starts the subordinate range. Unknown UID or GID maps stop the check before any parent or data directory is created. `ENGINE_DRIFT` stays `ENGINE_DRIFT` during a write probe; it is not relabeled `VOLUME_DENIED`. Validated missing parent directories are created before leaf binds while tracking leaf freshness separately. The writer creates, renames and unlinks a temporary file at the mount and inside `PGDATA`. Only a newly created, empty, exclusive directory under a protected parent is repaired, and only after the repair container sees a token written through the held directory descriptor. A swapped path gets no `chown`. The repair is not recursive. `/var/lib`, `/var/log`, `/var/cache`, `/var/spool` and `/private/var` themselves are refused; a dedicated subdirectory is allowed.

Host audit lines are read from the position recorded before the probe. Only new AppArmor or SELinux denials that name the probe path, the `docker-default` profile, or the busybox process are reported as confirmed. An unrelated denial does not block a fresh-directory repair and is not called confirmed. If AppArmor or SELinux is enabled and no audit log is readable, the probe fails closed as ambiguous and does not repair.

`compose_gen.apply_volume_mounts` merges `:Z`, `:z` or `:ro` onto the bind with the same role, target and source, preserving existing mount options. A stale, duplicate, missing or unmatched row is refused and does not mark a different directory as checked. The service image is not replaced by an image id. With SELinux Enforcing, exclusive writable mounts receive `:Z` and shared ones receive `:z`. Read-only keys, certificates and configuration always receive only `:ro`. A writable tree mixed with a read-only mount of the same tree is refused.

After Compose is rendered and digests are resolved, `apply_stack` pipes the pinned engine and `services` to `dl_volumes` (`./deploy-local.sh platform volumes`), merges the returned labels into the final Compose file, and validates it before publication or startup. A failing probe publishes nothing and does not start services. The fixed `chown 10001:10001` RustFS path does not run on that install path. Unknown UID or GID maps print `UNKNOWN_UID_MAP` before any bind is created. A denied write prints `VOLUME_DENIED` and names AppArmor or SELinux only when a new correlated audit entry confirms them. `./deploy-local.sh platform volumes --dry-run` prints `DRY_RUN_FORBIDDEN` and starts no probe container.

### Project credentials and service isolation

`MEGA2_DEPLOY_DIR` sets `$DEPLOY_DIR`. Check `paths.secrets_dir` with `./deploy-local.sh --set deployment.project_name="$PROJECT" --print-config` (non-dry `--print-config` ensures `$DEPLOY_DIR/secrets/$PROJECT/` exists with `0700` only when `--secret-file` / `--secret-fd` inputs are supplied, rejecting an empty `paths.secrets_dir`; plain `--print-config`, `--dry-run`, and `config show` remain strictly read-only). On first install each unspecified credential gets 32 independent random bytes. Each service reads only its own `0600` file under `$DEPLOY_DIR/secrets/$PROJECT/` (`0700`). Back up the whole directory and restrict access. All CLI `--print-config` / `config show` outputs replace secret values (including `database.password`, `secrets.*`, and `database.external_*_url`) with `"<redacted>"` (and JSON keys under `secrets.*` escape underscores as `\u005f`, e.g. `"secrets.rustfs\u005fsecret\u005fkey"`, so JSON parsers decode the exact key while preventing raw-text substring collisions with template defaults), and the interactive install summary panel likewise masks the provisioned test-account password and HTTP token to `"<redacted>"` while displaying the private `test-account.json` path. Standalone `./deploy-local.sh --secret-file database.password=/private/pg` validates the owner-only `0600` credential file and applies any `--unset` operations without running Docker or provisioning `$DEPLOY_DIR/secrets/$PROJECT/`; interactive installation (`./deploy-local.sh`) provisions `$DEPLOY_DIR/secrets/$PROJECT/` under the install lock (or preserves existing managed `*.env` files).

Use Docker Compose v2.30+ (with `env_file` `format: raw` support). Load only the generated `deploy-local.compose.yml`. Merging in the original template lets explicit `environment` defaults override the private settings. The installer URI-encodes the PostgreSQL password once when building a DSN. For example, `$%@` becomes `%24%25%40`. Control characters fail validation before writing. RustFS and S3 clients receive the raw key. Redis, Nginx and RustFS receive no PG password. When a retained populated host or template bind mount (for example a PostgreSQL data directory containing `PG_VERSION`, a non-empty RustFS bind mount, or a Compose long-form local bind `volume.subpath` resolved to `device/subpath`, where invalid or symlinked subpaths fail closed with `UNMANAGED_VOLUME`/`UNSAFE_BIND`) has existing data: managed `keep` reuse is permitted when the complete saved volume-bound key set and consistent DSNs exist under `$DEPLOY_DIR/secrets/$PROJECT/` (partial or missing saved keys fail closed with `UNMANAGED_VOLUME`, inconsistent DSNs fail with `CREDENTIAL_CONFLICT`, and unmanaged `create` against a populated bind refuses with `UNMANAGED_VOLUME`); `wipe` always refuses retained populated bind mounts (`UNMANAGED_VOLUME`) because `docker compose down -v` does not clear host bind directories—stop and locate the original credentials, or clean the bind directory explicitly before a fresh install. External volumes (`external: true`, e.g., from an `EXTRA_COMPOSE_FILE` or override) are likewise never removed by `docker compose down -v`, so `wipe` always refuses them with `UNMANAGED_VOLUME` and a fresh `create` treats them as existing data (remove the external volume or supply its original saved credentials). If an unmanaged named Docker volume contains data, stop and locate its original credentials, or confirm `wipe` to preflight all existing live credential files (including `website-db-init.env`), stage and validate the full candidate generation privately before removing named volumes (`docker compose down -v`), verify volume absence, and then publish the validated generation via per-file atomic replacement under the installer locks and retire obsolete service env files (with rollback on handled errors or `INT`/`TERM` covering `FINAL_COMPOSE_FILE`, `tls/`, and newly created `ca`/`gateway-*` releases while preserving pre-existing CA/releases, and releasing unreferenced `tls-releases/<id>/` reservations for cleanup on the next successful `prune-releases`; if rollback is incomplete, a verified private recovery backup is preserved outside `TMP_DIR` cleanup—transferred to `$STATE_DIR/.dl07-recovery.*` or, if that transfer fails, retained at the original `dl07-bak.*` directory; after an abrupt interruption such as power loss or `SIGKILL`, verify the complete generation and any preserved recovery backup before retrying); within the secrets helper (`ensure_project_secrets`), upgrading `storage-only` to `megaui` generates the new Web credentials while keeping volume-bound PG and RustFS guards intact (the interactive wizard itself enforces `STACK_MODE_MISMATCH` isolation for existing projects). Keep the secrets directory intact.

### Adopting legacy volumes

Both a normal rerun and `keep` retain working credentials, and generation completion tracking prevents a partial `.env` write (or failed credential rollback) from suppressing legacy conflict checks on retry. For first adoption preserve the historical base Compose template, `deploy-local.compose.yml`, `gateway.json`, `test-account.json`, and random key files (`rustfs-secret`, `rustfs-access`, `postgres-password`, `admin-token`, `auth-secret`, `collab-token`, `mail-token`, `push-token`). Before writing `0600` `.env` files, the installer compares resolved effective sources (including refusing conflicting Compose `environment` website credentials against verified values), runs a non-loopback PostgreSQL read-only login verifying password authentication in `pg_hba_file_rules` (rejecting loopback `trust` and indeterminate rules such as unverified `hostssl`/`hostnossl`/`hostgssenc`/`hostnogssenc` entries), authenticates RustFS with the collected `(access, secret)` pair against the project endpoint without mutating persistent client aliases, and verifies applicable container/auxiliary credentials (`push-token` and `test-account.json`, using read-only scrypt verification in PostgreSQL without creating login sessions). Missing sources, ambiguous baselines, conflicting values, or failed probes stop adoption. Restore trusted files and the original services before retrying. `wipe` leaves host data in place and does not prove host directories or external volumes are empty. Top-level `./deploy-local.sh` wires `--non-interactive --dry-run` through `app.py` (running the read-only legacy adoption probe when `paths.secrets_dir` or legacy deployment state exists with zero writes to `secrets/`, while leaving clean `--dry-run` previews without legacy artifacts unblocked) and wires `--non-interactive --regenerate-secrets` (also available via standalone `python3 -I -B scripts/deploy_local/py/secrets_mgr.py` scoped to `--regenerate-secrets`, `--dry-run`, and `--print-config`). Both paths refuse contradictory dry-run arguments (`--dry-run` vs `--set deployment.dry_run=false` in either order) before creating directories or `install.lock`, and never create the project directory on `--dry-run` or `--print-config`. `--regenerate-secrets` resolves saved `deploy-state.json` storage paths alongside CLI/env inputs, checks all effective storage (including named volumes with `driver`/`driver_opts` bind devices) under `install.lock`, requires empty disposable volumes (refusing retained data with `ROTATION_REQUIRED`), preserves saved non-random `WEB_SECRETS` in `megaui` mode, and atomically retires obsolete MegaUI `.env` files when regenerating in `storage-only` mode.

### Rotating PostgreSQL credentials with retained data

Changing `POSTGRES_PASSWORD` has no effect on nonempty `PGDATA`. Schedule maintenance and retain the original project, mode and paths. PostgreSQL must be running and enforcing password authentication (non-`trust`) during live rotation, which applies only to retained host-bind `PGDATA` (backing the container's `PGDATA` path, respecting explicit `PGDATA` and nested mounts without letting a parent bind override a nested named volume) or external PostgreSQL (nonempty named volumes or retained non-`PGDATA` binds refuse with `ROTATION_REQUIRED`). All required local service consumer files (`postgres.env`, `mega2.env`, plus `megaui-next.env` and `website-db-init.env` in `megaui` mode) must be present and consistent before rotation starts. External loopback targets are rejected if `postgres.env` still exists for the project so a managed local generation cannot be split. When `postgres.env` is absent alongside a saved business DSN (including loopback or external endpoints), pass the explicit target business DSN via `--secret-file` so fresh rotation never silently selects a target by file order or overwrites it offline. Before writing `secrets-rotation.pending.json` or issuing `ALTER ROLE`, a first run verifies reachability, old-credential login, password-auth enforcement, and any supplied external admin connection. Explicit rotation syncs the `0600` file `secrets-rotation.pending.json` and its parent before `ALTER ROLE` (with a client-side SCRAM-SHA-256 verifier, never sending the plaintext password in SQL). Once a password-authenticated direct login succeeds with the new password (distinguishing authentication rejection from inconclusive transport errors, which keep the journal intact without retrying `ALTER`), the installer atomically replaces each service file (preserving adoption metadata across recovery), then removes the pending record. `--dry-run` and `--print-config` redact all secret values, write no journal, and change no password (`--dry-run` cannot be disabled with `--set deployment.dry_run=false`, and missing option values before another switch fail immediately before directory creation). For retained macOS OrbStack (`postgres:5432`) or custom-port Linux projects, `secrets_mgr.py` resolves the effective saved endpoint from `deploy-local.compose.yml`; use explicit `--set deployment.platform=macos|linux`, `--set ports.postgres=<port>`, or `--set compose.file=<path>` overrides when validating or targeting a specific deployment configuration. Top-level `./deploy-local.sh --non-interactive --regenerate-secrets` wires initial rotation via `app.py`, while standalone `secrets_mgr.py` also supports resuming an interrupted rotation journal (omit `--regenerate-secrets` during recovery); run from the repository root:

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE" --regenerate-secrets
```

For external PostgreSQL, pass the target business DSN (and optional admin DSN with `CREATEROLE` or superuser privileges) via `0600` `--secret-file` files from the repository root so only the matching `(role, host:port)` targets are rotated:

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE" --regenerate-secrets \
  --secret-file database.external_mega2_url=/private/external-mega2-dsn \
  --secret-file database.external_admin_url=/private/external-admin-dsn
```

After interruption following a commit, keep the pending file and repeat the matching `secrets_mgr.py` command above from the repository root with the same `-p "$PROJECT"`, `--mode "$MODE"`, `MEGA2_DEPLOY_DIR`, and external `--secret-file` options (if used; omit `--regenerate-secrets` during recovery). If an interrupted pre-commit retry finds neither the pending password nor the old business password works (for example, an external maintenance change), recovery refuses with `CREDENTIAL_CONFLICT` without issuing another `ALTER` (and rechecks any admin connection before retrying). Confirm the record is gone before recreating clients with the updated settings, and securely synchronize the caller’s business DSN with the published `mega2.env` before subsequent deployments. Never print the pending record or reset the backend to its old password.

Adopted pre-`DL-06` named volumes remain unlabelled until a deliberate `wipe`: `apply_stack` invokes `docker_compose up` with stdin redirected from `</dev/null` (and never passes `--yes` or `-y`), so Compose's volume-label mismatch prompt (`"Recreate (data will be lost)?"`) safely defaults to **No** without hanging. Operators manually running `docker compose -f deploy-local.compose.yml up` in a TTY must likewise answer **No** (`n`) or redirect `</dev/null` to avoid recreating unlabelled volumes. In addition, adopting a pre-`DL-06` stack recreates the Compose default network and `postgres` container (due to scope labels, `env_file`, and restart-policy updates); because `mega2` pins its storage-route primary core schema to `inet_server_addr()`, a changed `postgres` container IP can cause `mega2` startup to fail with `qualified family requires its registered primary core schema` while volumes and credentials remain intact (recover by keeping or restoring the registered `postgres` container IP or awaiting `DEFER-DL-04`). When `--regenerate-secrets` targets a legacy partial `deploy-local.compose.yml` overlay whose standalone `docker compose ... config --format json` fails, `retained_project` resolves its base template and evaluates the merged configuration via `_resolve_base_compose` (using the CLI-resolved `source` template, `--set compose.file=<template>`, or official templates in `$DEPLOY_DIR`, still failing closed with `ROTATION_REQUIRED` when volumes are retained or base resolution/rendering fails, and refusing unpreserved legacy YAML tags such as non-default `ports: !override` with `UNSUPPORTED_LEGACY_FORMAT`, in which case use a fresh install on confirmed-empty volumes).

### External PostgreSQL connections

Install `psql` on the installer host (a missing `psql` binary refuses fail-closed with `PSQL_NOT_FOUND` before creating project files). Use `--non-interactive --set database.mode=external`. Supply each DSN through its own `--secret-file`. Existing query parameters and percent escapes are preserved. `database.sslmode` (`disable`, `allow`, `prefer`, `require`, `verify-ca`, or `verify-full`) fills in a missing `sslmode` only and is validated even when the DSN already specifies one. All URLs have `secret=True`. `database.external_admin_url` is marked `required_external=True` and enforced at the schema layer across every mode (including `storage-only`). External mode removes the internal `postgres` service, its dependencies, and top-level volumes exclusive to removed services (refusing ambiguous shared-volume ownership between removed and active services) from the startup graph, and generates no local database password.

| Setting | Purpose |
|---|---|
| `database.external_mega2_url`, `database.external_views_url` | Required application database and optional separate views database |
| `database.external_admin_url`, `database.external_export_url` | Control and restore identity required in every mode, including `storage-only`. The optional exporter defaults to the control identity |
| `database.external_megaui_url`, `database.external_migrator_url` | Website application and migration identities required only for `megaui` |
| `database.external_db_init_admin_url` | Database creation by `website-db-init` when `database.external_prebuilt=false`. If the website target database does not exist yet, preflight confirms its absence via `pg_database` using this identity so `website-db-init` can create and migrate it. Set `--set database.external_prebuilt=true` to omit `website-db-init` and probe all business targets directly |
| `database.external_mega2_migrator_url`, `database.external_object_owner_role` | Dedicated DSN for engine migration and optional website object owner role name |

```bash
./deploy-local.sh --non-interactive --set deployment.project_name="$PROJECT" --mode storage-only \
  --set database.mode=external --secret-file database.external_mega2_url="$PRIVATE/app" \
  --secret-file database.external_admin_url="$PRIVATE/control" --print-config
```

Top-level `./deploy-local.sh` (`app.py`) enforces `EXTERNAL_PG_MISSING_ADMIN_URL` and inspects configuration (`--print-config` / `--dry-run`), while full non-interactive external PostgreSQL execution (probing `admin`, optional `export`, and business targets via `psql`, validating the Compose service graph and volume ownership against mode and `database.external_prebuilt`, rendering the filtered Compose graph, and running `docker compose up -d --wait`) lives on `secrets_mgr.py` pending top-level `app.py` wiring (do not expect non-dry `./deploy-local.sh` without `--print-config` to provision external PostgreSQL yet):

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode storage-only \
  --set database.mode=external --secret-file database.external_mega2_url="$PRIVATE/app" \
  --secret-file database.external_admin_url="$PRIVATE/control"
```

Each business connection probes its own target database (with `website-db-init` handling initial creation of an absent `megaui` target when `external_prebuilt=false`). All enabled databases must share one instance.

### External PostgreSQL roles and precheck

Business logins form `$managed_roles`. Keep them separate from the administrators, exporters, initializers, migrators and designated owner in `$control_and_migrator_roles`. Split shared logins before proceeding. Use non-superusers. The administrator must own existing managed databases and hold `CREATEROLE` plus unconditional administration-only (`ADMIN OPTION` with inheritance disabled, `NOINHERIT` / `INHERIT FALSE`) grants over every managed role, regardless of unrelated databases. Grant every control and migration role direct `CONNECT` on each existing managed database. Grants to `PUBLIC` and unrelated roles fail validation. Business roles need `CREATE` in the `public` target schema of existing managed databases. Each existing managed database must also contain a `public` schema, all relation owners in existing managed databases must be non-superusers, and existing website relation owners are treated as `$control_and_migrator_roles` (disjoint from `$managed_roles`, holding direct `CONNECT` on all existing managed databases, reachable from the website migrator by effective inheritance, SET ROLE, or admin option, and allowed to lack `LOGIN` only when not used as a configured DSN identity). Allow at least four engine migrator connections or an unlimited connection count. When `database.external_prebuilt=false` and `database.external_db_init_admin_url` confirms via `pg_database` that the website target database does not exist yet, preflight skips per-database ownership, `CONNECT`, ACL, `CREATE`, and `REVOKE CONNECT` checks for that absent database and records it in `absent_dbs`, while still checking all existing managed databases, all configured roles, and database B isolation.

Across the sampling window, the installer uses separate read-only queries to verify sample-point consistency of roles, memberships (including effective inheritance), dependencies, ACLs and sessions—and re-reads roles, memberships, and databases after the per-database ACL re-reads—to rule out shared logins, member logins of groups granted access, or inherited groups in unrelated database B (excluding the maintenance database `postgres`). `external_pg_lock_state` captures database ACLs, settings, role connection limits, schema and table ACLs, and `absent_dbs`. The sole planned connection fence uses `REVOKE CONNECT` on existing managed databases. Preflight leaves it unexecuted and preserves the maintenance database `postgres`.

The administrator must also hold `pg_signal_backend` membership (`USAGE`, inheritable on PostgreSQL 16+; on PostgreSQL 15 and earlier, `MEMBER` when using `NOINHERIT`, activating it with `SET ROLE pg_signal_backend` before signaling backends). Missing usable `pg_signal_backend` privilege, inherited-only migrator `CONNECT`, or granting a managed role to any role outside the managed set and the designated administrator (including logins used in unrelated database B) stops the operation before writes. On PostgreSQL 16+, if another `CREATEROLE` role created a managed role, revoke its stale creator grant or recreate the role through the designated administrator; ask the database administrator to separate logins and confirm direct grants before retrying.

### Export and restore preflight

`database.external_admin_url` is required even in `storage-only` mode. Optional `database.external_export_url` sets a dedicated read-only export role. Before `REVOKE CONNECT`, each existing managed database (including `views` when enabled) runs export schema, table, lock, and RLS checks inside one `BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY` transaction that rolls back (`ROLLBACK`) (the explicit `READ COMMITTED` isolation level overrides any stricter session default such as `REPEATABLE READ` so the post-lock re-read observes concurrently committed DDL): verifying `USAGE` on every non-system schema (always including `public`), `SELECT` on every table, partitioned table, and materialized view, `ACCESS SHARE` (`NOWAIT`) `LOCK TABLE` on every managed table and partitioned table, `SELECT ... LIMIT 0` (which acquires `AccessShareLock` under `lock_timeout='2s'`) on populated materialized views, `pg_catalog.pg_relation_size(c.oid)` (which acquires `AccessShareLock` under `lock_timeout='2s'` without scanning rows) on unpopulated materialized views, post-lock OID, population state (`c.relispopulated`), permission and RLS consistency, and exact schema and eligible relation (`r`/`p`/`m`, excluding non-table/materialized-view kinds) parity against the administrator catalog inventory (while preserving valid schemas with zero eligible tables). PostgreSQL rejects `LOCK TABLE` on materialized views and rejects `SELECT ... LIMIT 0` on unpopulated materialized views, so probing unpopulated materialized views via `pg_relation_size` plus comparing `c.relispopulated` across the pre-lock and post-lock snapshots verifies lockability and rejects concurrent population drift. RLS tables require `BYPASSRLS` or an exact table owner (`c.relowner = r.oid`, without relying on inherited role privileges) exporting a table without forced RLS. Never use `--enable-row-security` (including abbreviated forms such as `--enable-row-sec`), which can silently omit rows (`precheck(..., dump_args=...)` validates any supplied `dump_args`; `pg_dump` invocation itself and runtime `--enable-row-security` enforcement wiring remain bound in `DL-105`). Then the separate restore and sequence probes run.

After the exporter transaction rolls back, separate read-only queries verify both restore authority and sequence access per existing managed database: the administrator checks database `CREATE` — which is what PostgreSQL requires of the *current* role when replaying `ALTER SCHEMA ... OWNER TO`, so schema owners themselves need no database `CREATE` — plus object ownership (`SET` membership on PostgreSQL 16+, or `MEMBER` membership on PostgreSQL < 16, for the database owner and every non-system schema, non-extension relation (`pg_class`, including composite type backing relations), routine (`pg_proc`), standalone non-array type (`pg_type` with `typrelid = 0`), foreign data wrapper (`pg_foreign_data_wrapper`), foreign server (`pg_foreign_server`; for every non-extension server, both the administrator and the target `srvowner` must also hold effective `USAGE` on the referenced foreign-data wrapper via `srvfdw`, including an extension-owned wrapper such as `postgres_fdw` with a default NULL `fdwacl`), event trigger (`pg_event_trigger`), publication (`pg_publication`, whose owner must also hold effective `CREATE` on the current database), non-builtin/non-extension language (`pg_language` with `oid >= 16384`), and non-system-schema extended statistic (`pg_statistic_ext`), collation (`pg_collation`), conversion (`pg_conversion`), operator (`pg_operator`), operator class (`pg_opclass`), operator family (`pg_opfamily`), and text search configuration/dictionary (`pg_ts_config`, `pg_ts_dict`) owner including empty schemas, plus `USAGE` and `CREATE` for the administrator and `CREATE` for each schema-qualified object owner on the containing populated schema), ACL restoration privileges (for any object — `pg_database`, non-system `pg_namespace`, `pg_class`, live non-dropped `pg_attribute.attacl`, non-system `pg_proc`, standalone/composite non-array `pg_type` (`typrelid = 0` or backed by a `pg_class` row with `relkind = 'c'`, excluding ordinary relation rowtypes and companion array types), `pg_foreign_data_wrapper.fdwacl`, `pg_foreign_server.srvacl`, or `pg_language.lanacl` — carrying a non-NULL ACL, and for any database-wide (`defaclnamespace = 0`) or non-system-schema `pg_default_acl` entry (`defaclrole`), the administrator must hold `USAGE` membership in the object owner or `defaclrole`, plus `USAGE` on the containing schema for any schema-qualified object (`pg_class`, `pg_attribute`, `pg_proc`, `pg_type`, including extension members) or schema-scoped default ACL, and any `aclitem` whose grantor is neither `current_user` nor that owner/`defaclrole` is refused outright because `pg_dump`/`pg_restore` replays delegated grantors via `SET SESSION AUTHORIZATION`, which requires a superuser session user), and absence of PostgreSQL large objects (`pg_largeobject_metadata` is unsupported and refused if any exist), while the exporter checks both `USAGE` and `SELECT` on every non-system sequence. Because `admin -> managed` uses `ADMIN OPTION` with `INHERIT FALSE` (giving `SET`/`MEMBER` without `USAGE`; on PostgreSQL 16+ the default `SET` membership option must be preserved so `RESTORE` object ownership checks can pass), an exporter cannot hold `USAGE` on a managed-role-owned sequence without an unreplayable non-NULL ACL (`relacl` grantor check). On PostgreSQL 16+, per-grant membership options allow the administrator to hold `ADMIN OPTION` + `INHERIT FALSE` on `$managed_roles` alongside `SET` + `USAGE` on a separate non-managed owner role (such as `mega2_migrator` or a designated owner role) that owns all tables, `SERIAL`/identity sequences, routines, types, and any objects carrying non-NULL ACLs or `pg_default_acl` entries, with `USAGE, SELECT` granted on all non-system sequences to the dedicated export role. On PostgreSQL 15, however, `INHERIT` / `NOINHERIT` is a role-level attribute that applies uniformly to all direct memberships rather than per-grant `WITH INHERIT`, and the SQL `MEMBER` fallback only satisfies ownership checks for objects without non-NULL ACLs: a `NOINHERIT` administrator cannot hold `USAGE` on another role, while an `INHERIT` administrator fails the `admin -> managed` non-inherited check. A realizable PostgreSQL 15 configuration therefore requires the administrator role (`database.external_admin_url`) itself to own all objects carrying non-NULL ACLs or `pg_default_acl` entries — in practice, having the administrator own the tables, `SERIAL`/identity sequences, routines, and types directly, with `USAGE, SELECT` granted on all non-system sequences to the dedicated export role. Extension member objects (`pg_depend.deptype = 'e'`, such as `pg_trgm` functions) are excluded from the owner check because `pg_dump` does not emit `ALTER ... OWNER TO` for them, whereas any non-NULL ACL on an extension member (not only custom ACLs) is still refused when the administrator lacks `USAGE` on the object owner or encounters a delegated grantor — including superuser-owned extension member `EXECUTE` grants applied by `scripts/traces_pg_trgm_bootstrap.sh --apply`, because the non-superuser `admin` lacks `USAGE` on the bootstrap superuser. On PostgreSQL 14 and earlier, the default `public` schema is owned by the bootstrap superuser and cannot pass non-superuser ownership/ACL restore checks unless re-owned (or using PostgreSQL 15+). Once all export and restore batches complete, the administrator connection re-verifies the managed database inventory in `pg_database` (including expected absence of any database recorded in `absent_dbs`). Investigate missing privileges, large objects, or snapshot drift on `BACKUP_CONSISTENCY_UNPROVABLE`. Separately on `postgres` before and after the per-database checks, the administrator queries `pg_prepared_xacts WHERE database = ANY($managed_dbs)` — bound to the full managed database list, including any database recorded in `absent_dbs`; a prepared transaction in a managed database yields `EXTERNAL_PG_PREPARED_XACTS_PRESENT`. Confirm the outcome with the transaction coordinator before retrying. Prepared transactions in unrelated database B leave preflight unaffected.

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


### Project credentials and service isolation

`MEGA2_DEPLOY_DIR` sets `$DEPLOY_DIR`. Check `paths.secrets_dir` with `./deploy-local.sh --set deployment.project_name="$PROJECT" --print-config` (non-dry `--print-config` ensures `$DEPLOY_DIR/secrets/$PROJECT/` exists with `0700` only when `--secret-file` / `--secret-fd` inputs are supplied, rejecting an empty or non-matching `paths.secrets_dir` outside the derived `$DEPLOY_DIR/secrets/$PROJECT/` target; plain `--print-config`, `--dry-run`, and `config show` remain strictly read-only). On first install each unspecified credential gets 32 independent random bytes. Each service reads only its own `0600` file under `$DEPLOY_DIR/secrets/$PROJECT/` (`0700`). Back up the whole directory and restrict access. All CLI `--print-config` / `config show` outputs replace secret values (including `database.password`, `secrets.*`, and `database.external_*_url`) with `"<redacted>"`, and the interactive install summary panel likewise masks the provisioned test-account password and HTTP token to `"<redacted>"` while displaying the private `test-account.json` path. Standalone `./deploy-local.sh --secret-file database.password=/private/pg` validates the owner-only `0600` credential file and applies any `--unset` operations without running Docker or provisioning `$DEPLOY_DIR/secrets/$PROJECT/`; interactive installation (`./deploy-local.sh`) provisions `$DEPLOY_DIR/secrets/$PROJECT/` under the install lock (or preserves existing managed `*.env` files).

Use Docker Compose v2.30+ (with `env_file` `format: raw` support). Load only the generated `deploy-local.compose.yml`. Merging in the original template lets explicit `environment` defaults override the private settings. The installer URI-encodes the PostgreSQL password once when building a DSN. For example, `$%@` becomes `%24%25%40`. Control characters fail validation before writing. RustFS and S3 clients receive the raw key. Redis, Nginx and RustFS receive no PG password. When a retained populated host or template bind mount (for example a PostgreSQL data directory containing `PG_VERSION` or a non-empty RustFS bind mount) has existing data: managed `keep` reuse is permitted when the complete saved volume-bound key set and consistent DSNs exist under `$DEPLOY_DIR/secrets/$PROJECT/` (partial or missing saved keys fail closed with `UNMANAGED_VOLUME`, inconsistent DSNs fail with `CREDENTIAL_CONFLICT`, and unmanaged `create` against a populated bind refuses with `UNMANAGED_VOLUME`); `wipe` always refuses retained populated bind mounts (`UNMANAGED_VOLUME`) because `docker compose down -v` does not clear host bind directories—stop and locate the original credentials, or clean the bind directory explicitly before a fresh install. External volumes (`external: true`, e.g., from an `EXTRA_COMPOSE_FILE` or override) are likewise never removed by `docker compose down -v`, so `wipe` always refuses them with `UNMANAGED_VOLUME` and a fresh `create` treats them as existing data (remove the external volume or supply its original saved credentials). If an unmanaged named Docker volume contains data, stop and locate its original credentials, or confirm `wipe` to preflight all existing live credential files (including `website-db-init.env`), stage and validate the full candidate generation privately before removing named volumes (`docker compose down -v`), verify volume absence, and then atomically publish the validated generation and retire obsolete service env files (with rollback covering `FINAL_COMPOSE_FILE`, `tls/`, and newly created `ca`/`gateway-*` releases while preserving pre-existing CA/releases, and releasing unreferenced `tls-releases/<id>/` reservations for cleanup on the next successful `prune-releases`; if rollback is incomplete on error or `INT`/`TERM`, a verified private recovery backup is preserved outside `TMP_DIR` cleanup—transferred to `$STATE_DIR/.dl07-recovery.*` or, if that transfer fails, retained at the original `dl07-bak.*` directory); within the secrets helper (`ensure_project_secrets`), upgrading `storage-only` to `megaui` generates the new Web credentials while keeping volume-bound PG and RustFS guards intact (the interactive wizard itself enforces `STACK_MODE_MISMATCH` isolation for existing projects). Keep the secrets directory intact.

### Adopting legacy volumes

Both a normal rerun and `keep` retain working credentials, and generation completion tracking prevents a partial `.env` write (or failed credential rollback) from suppressing legacy conflict checks on retry. For first adoption preserve the historical base Compose template, `deploy-local.compose.yml`, `gateway.json`, `test-account.json`, and random key files (`rustfs-secret`, `rustfs-access`, `postgres-password`, `admin-token`, `auth-secret`, `collab-token`, `mail-token`, `push-token`). Before writing `0600` `.env` files, the installer compares resolved effective sources (refusing conflicting Compose `environment` website credentials against verified values, and rejecting base-template `env_file` entries that point out of tree, lack a `.env` name, or are group-/world-writable with `UNSAFE_CREDENTIAL_FILE`, or use quoted/`$` values in a non-raw file with `UNSUPPORTED_LEGACY_FORMAT`), runs a non-loopback PostgreSQL read-only login verifying password authentication in `pg_hba_file_rules` (rejecting loopback `trust` and indeterminate rules such as unverified `hostssl`/`hostnossl`/`hostgssenc`/`hostnogssenc` entries), authenticates RustFS with the collected `(access, secret)` pair against the project endpoint without mutating persistent client aliases, and verifies applicable container/auxiliary credentials (`push-token` and `test-account.json`, requiring a complete `username`/`email`/`password`/`http_token` record when `test-account.json` is present during first `megaui` adoption and verifying inside `BEGIN READ ONLY` PostgreSQL queries with zero persistent writes or login sessions that both `password` via `megaui` `user`/`account` scrypt and `http_token` via `mega2` `access_token` active non-expired rows resolve to the same non-banned user—`name`, else the email local part before `@`—while refusing tokens shared across multiple users with `LEGACY_AUTH_UNPROVEN`). Every saved `.env`, inline Compose, `gateway.json`, and runtime DSN must target that service's own database (`mega2`, `megaui`, or `postgres`) and expected port (the published Postgres port for loopback hosts, or `5432` for `postgres`), otherwise failing closed with `CREDENTIAL_CONFLICT`. Missing sources (`LEGACY_CREDENTIAL_MISSING`), ambiguous baselines, conflicting values (`CREDENTIAL_CONFLICT`), or failed probes (`LEGACY_AUTH_UNPROVEN`, including incomplete `test-account.json` records during first `megaui` adoption or unverified `pg_hba_file_rules` / RustFS / `test-account.json` authentication checks) stop adoption. Restore trusted files and the original services before retrying. `wipe` leaves host data in place and does not prove host directories or external volumes are empty. Top-level `./deploy-local.sh` wires `--non-interactive --dry-run` through `app.py` (running the read-only legacy adoption probe when `paths.secrets_dir` or legacy deployment state exists with zero writes to `secrets/`, while leaving clean `--dry-run` previews without legacy artifacts unblocked) and wires `--non-interactive --regenerate-secrets` (also available via standalone `python3 -I -B scripts/deploy_local/py/secrets_mgr.py` for `--regenerate-secrets`, interrupted WAL recovery, `--dry-run`, and `--print-config`; omitting `--non-interactive` on non-dry `--regenerate-secrets` refuses with `NON_INTERACTIVE_REQUIRED`, and setting `deployment.regenerate_secrets=true` via `--config`, `deploy-state.json`, or environment without passing `--regenerate-secrets` refuses with `CLI_FLAG_REQUIRED`). Both paths refuse contradictory dry-run arguments (`--dry-run` vs `--set deployment.dry_run=false` in either order) and combining `--regenerate-secrets` with `--set deployment.regenerate_secrets=false` with `CONFLICTING_ARGUMENT` (exit `2`) before creating directories or `install.lock`; top-level `./deploy-local.sh` (`app.py`) additionally refuses combining `wipe` with `--regenerate-secrets` or `--regenerate-secrets` with `--unset deployment.regenerate_secrets` with `CONFLICTING_ARGUMENT` (exit `2`), whereas standalone `secrets_mgr.py` rejects unsupported `wipe` subcommands or `--unset` flags with `UNKNOWN_ARGUMENT` (exit `2`), and neither path ever creates the project directory on `--dry-run` or plain `--print-config` (non-dry `--print-config` ensures `$DEPLOY_DIR/secrets/$PROJECT/` with `0700` only when `--secret-file` or `--secret-fd` inputs are supplied, as noted above). If a fresh install with zero retained volumes, containers, bind data, or legacy artifacts is interrupted mid-publish leaving an incomplete `.generation.json`, the installer treats that incomplete marker as disposable and re-stages on retry; if an install or `keep` rerun is interrupted between `commit-staged` and `finalize-staged` leaving `.generation.json` with `"complete": false` and `"publication_pending": true`, a subsequent managed `keep` retry against an already canonical `deploy-local.compose.yml` finishes recovery via `finalize-staged` without re-probing or marking the generation adopted (preserving verified unchanged regular gateway key files whose SHA-256 digests were recorded in `managed_push_token_sha256` for `push-token` and `managed_gateway_keys_sha256` for `rustfs-secret`, `admin-token`, `auth-secret`, `collab-token`, and `mail-token`, while refusing or requiring adoption for unrecorded, modified, or symlinked gateway key files or other legacy files, and refusing active `.env` byte drift via `pending_env_sha256`), whereas an interrupted first adoption or pre-compose write without a canonical `deploy-local.compose.yml` stays incomplete until trusted legacy sources re-verify; for a blocked directory where you have explicitly confirmed zero retained data, remove `.generation.json` only after verifying no data remains. `paths.secrets_dir` must always match the derived `$DEPLOY_DIR/secrets/$PROJECT` path: any non-matching override fails closed with `UNSAFE_PATH` (exit `2`) across all `app.py` commands including `--print-config`, `config show`, and `--dry-run` (clear any legacy saved override first with `--unset paths.secrets_dir`). Non-dry `--regenerate-secrets` default-project selection requires Docker container/volume inventory and fails closed with `PROBE_FAILED` if Docker inventory probing fails; `--regenerate-secrets` resolves saved `deploy-state.json` storage paths alongside CLI/env inputs (combining `--regenerate-secrets` with `--unset` for a key currently persisted in `deploy-state.json` refuses with `CONFLICTING_ARGUMENT` exit `2` before probing or writes—run `--unset` separately first), checks both prior and candidate effective storage (including named volumes with `driver`/`driver_opts` bind devices) under `install.lock`, requires empty disposable volumes for offline regeneration (refusing retained data such as nonempty named volumes or retained non-`PGDATA` binds with `ROTATION_REQUIRED`, and likewise failing closed with `ROTATION_REQUIRED` when regenerating across modes without saved state, `deploy-local.compose.yml`, or the prior-mode template, whereas running nonempty host-bound `PGDATA` or external PostgreSQL is handled by [live online rotation](#rotating-postgresql-credentials-with-retained-data)), preserves non-random `WEB_SECRETS` and user-customized non-secret service fields/overrides across saved `megaui-next.env`, `deploy-local.compose.yml`, and `gateway.json` in `megaui` mode (isolating user Compose overrides from the prior-mode template render so cross-mode regeneration neither leaks prior-mode defaults nor raises false conflicts, while failing closed with `CREDENTIAL_CONFLICT` or `UNSUPPORTED_LEGACY_FORMAT` on conflicting values, lossy overrides, or Compose `extends`, `include`, and YAML `<<` merge keys before replacing `deploy-local.compose.yml`), atomically retires obsolete MegaUI `.env` files and prior-mode Compose defaults when regenerating offline in `storage-only` mode, and sanitizes any legacy credential-bearing JSON `gateway.json` atomically alongside updated credentials (preserving unrelated gateway metadata, refusing non-JSON credential-bearing `gateway.json` files with `UNSUPPORTED_LEGACY_FORMAT`, and leaving a `ROLLBACK_FAILED` incomplete `.generation.json` marker if credential rollback fails). Successful non-dry-run `--regenerate-secrets` also atomically retires superseded legacy random key files (`postgres-password`, `rustfs-access`, `rustfs-secret`, `admin-token`, `auth-secret`, `collab-token`, and `mail-token`) within the same rollback-protected publication transaction (rotating `push-token` in `storage-only` mode when present), so no stale historical key file remains on disk to raise `CREDENTIAL_CONFLICT` and any subsequent interrupted `keep` run recovers cleanly via `finalize-staged`. Completed `external` `storage-only` generations also persist `persistent_push_token_sha256` (and inspect prior gateway/Compose mounts referencing `/run/secrets/mega2-push-token`), refusing missing or mismatched `push-token` on `keep` before gateway generation runs instead of silently replacing it.

### Rotating PostgreSQL credentials with retained data

Changing `POSTGRES_PASSWORD` has no effect on nonempty `PGDATA`. Schedule maintenance and retain the original project, mode and paths. PostgreSQL must be running and enforcing password authentication (non-`trust`) during live rotation (`--regenerate-secrets`), which applies only to retained host-bind `PGDATA` (backing the container's `PGDATA` path, respecting explicit `PGDATA` and implicit PostgreSQL 18+ `/var/lib/postgresql/<major>/docker` defaults and nested mounts without letting a parent bind or volume hide a nested mount—for versionless image tags such as `postgres:alpine` without explicit `PGDATA`, live rotation resolves `PGDATA` from the single running project container's `Config.Env` or image tag fallback before selecting the longest matching mount, and refuses with `ROTATION_REQUIRED` when offline—and checking only the resolved `PGDATA` subdirectory beneath a parent bind) or external PostgreSQL (nonempty named volumes or retained non-`PGDATA` binds refuse with `ROTATION_REQUIRED` unless a retained `PGDATA` bind is being rotated). All required local service consumer files (`postgres.env`, `mega2.env`, plus `megaui-next.env` and `website-db-init.env` in `megaui` mode) must be present and consistent—and every selected saved consumer DSN (`mega2.env`, `megaui-next.env`, `megaui-collab.env`, `website-db-init.env`) must be free of conflicting `user`/`password`/`passfile` or libpq routing (`hostaddr`/`host`/`port`/`service`) query parameters (`INVALID_PG_ADDRESS`), and every prospective serialized `.env` payload must stay within the `1,048,576`-byte credential file limit (`UNSAFE_CREDENTIAL_FILE`)—before rotation starts and on recovery. Live rotation also requires active Compose consumers (`deploy-local.compose.yml` and `gateway.json`) to consume rotated database credentials via managed `.env` files rather than inline `environment` overrides or unsupported YAML syntax (failing closed with `CREDENTIAL_CONFLICT` or `UNSUPPORTED_LEGACY_FORMAT` before `ALTER`, and before clearing the WAL on resume; before a journal exists you may re-run the normal installer first to regenerate canonical `deploy-local.compose.yml` / `gateway.json` and then rotate—and if a prior install or `keep` stopped mid-publication (`UNMANAGED_VOLUME` on `--regenerate-secrets`), re-run the normal installer first without `--regenerate-secrets` and then rotate—whereas if `secrets-rotation.pending.json` is already pending—because the normal installer is blocked while a WAL exists—retain the journal and restore the verified canonical managed-`.env` consumer bindings in `deploy-local.compose.yml` / `gateway.json` for that same project and storage before rerunning recovery). External loopback targets are rejected if `postgres.env` still exists for the project so a managed local generation cannot be split. When `postgres.env` is absent alongside a saved business DSN (including loopback or external endpoints), pass the explicit target business DSN via `--secret-file` so fresh rotation never silently selects a target by file order or overwrites it offline. External PostgreSQL targets must report authentication failures in English (`lc_messages` = `C`/`en_US.utf8`) or one of the supported locales so rejected logins are distinguished from transport failures (`PROBE_FAILED`). Before writing `secrets-rotation.pending.json` or issuing `ALTER ROLE`, a first run verifies reachability, old-credential login, password-auth enforcement, container `PGDATA`/mount identity (for local rotation), and any supplied external admin connection. Explicit rotation syncs the `0600` file `secrets-rotation.pending.json` (which records a fixed `'stage': 'pre-alter'` schema tag, while resume distinguishes pre-commit vs post-commit purely by probing `pending_new_secret`) and its parent before `ALTER ROLE` (with a client-side SCRAM-SHA-256 verifier, never sending the plaintext password in SQL). Once a password-authenticated direct login succeeds with the new password (distinguishing authentication rejection from inconclusive transport errors, which keep the journal intact without retrying `ALTER`), the installer atomically replaces each service file (preserving adoption metadata across recovery), then removes the pending record. `--dry-run` and `--print-config` redact all secret values, write no journal, and change no password (`--dry-run` cannot be disabled with `--set deployment.dry_run=false`, and missing option values before another switch fail immediately before directory creation). For retained macOS OrbStack (`postgres:5432`) or custom-port Linux projects, `secrets_mgr.py` resolves the effective saved endpoint from `deploy-local.compose.yml` (and refuses with `CREDENTIAL_CONFLICT` before `ALTER`—retaining any pending WAL on recovery—if a host-network consumer DSN port differs from PostgreSQL's published host port); use explicit `--set deployment.platform=macos|linux`, `--set ports.postgres=<port>`, or `--set compose.file=<path>` overrides when validating or targeting a specific deployment configuration. Top-level `./deploy-local.sh --non-interactive --regenerate-secrets` wires initial rotation (and bundle-only / pipe-mode recovery when paired with `--set deployment.resume_secrets_rotation=true` if no repository checkout is present, safely resuming `pending_new_secret` under `install.lock` and exiting as a no-op if the WAL was already cleared without generating a third password) via `app.py`, while standalone `secrets_mgr.py` from a repository checkout also supports resuming an interrupted rotation journal without `--regenerate-secrets` (if another caller already completed recovery or the WAL is already cleared with a complete local or external generation before `install.lock` is acquired, rerunning the `--non-interactive` recovery-only invocation exits cleanly as a no-op without generating another password or issuing `ALTER ROLE`); run from the repository root:

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE" --regenerate-secrets
```

For external PostgreSQL, pass the target business DSN (and optional admin DSN with `CREATEROLE` or superuser privileges) via `0600` `--secret-file` files from the repository root so only the matching `(role, host:port)` targets are rotated:

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE" --regenerate-secrets \
  --secret-file database.external_mega2_url=/private/external-mega2-dsn \
  --secret-file database.external_admin_url=/private/external-admin-dsn
```

After interruption following a commit, keep the pending file and repeat the matching `secrets_mgr.py` command above from the repository root with the same `-p "$PROJECT"`, `--mode "$MODE"`, `MEGA2_DEPLOY_DIR`, and external `--secret-file` options (if used; omit `--regenerate-secrets` during checkout recovery, or in bundle-only / pipe mode rerun `./deploy-local.sh --non-interactive --regenerate-secrets --set deployment.resume_secrets_rotation=true --set deployment.project_name="$PROJECT" --mode "$MODE"` with the same `MEGA2_DEPLOY_DIR` and external `--secret-file` options). If an interrupted pre-commit retry finds neither the pending password nor the old business password works (for example, an external maintenance change), recovery refuses with `CREDENTIAL_CONFLICT` without issuing another `ALTER` (and rechecks any admin connection before retrying). Confirm the record is gone before recreating clients with the updated settings, and securely synchronize the caller’s business DSN with the published `mega2.env` before subsequent deployments. Never print the pending record or reset the backend to its old password.

### External PostgreSQL connections

Install `psql` on the installer host (a missing `psql` binary refuses fail-closed with `PSQL_NOT_FOUND` before creating project files). Use `--non-interactive --set database.mode=external`. Supply each DSN through its own `--secret-file`. Existing query parameters and percent escapes are preserved (accepted libpq query keys: `sslmode`, `sslrootcert`, `sslcert`, `sslkey`, `application_name`, `connect_timeout`, `channel_binding`, `target_session_attrs`; unsupported keys fail closed with `INVALID_EXTERNAL_DSN`). `database.sslmode` (`disable`, `allow`, `prefer`, `require`, `verify-ca`, or `verify-full`) fills in a missing `sslmode` only and is validated even when the DSN already specifies one. All URLs have `secret=True`. `database.external_admin_url` is marked `required_external=True` and enforced at the schema layer across every mode (including `storage-only`, failing closed with `EXTERNAL_PG_MISSING_ADMIN_URL`). On a persisted external install (`database.mode=external` in `deploy-state.json` without `postgres.env`), `wipe`, `--regenerate-secrets`, pending-WAL resume, and non-dry-run `config show` do not require re-supplying `database.external_admin_url` (whereas `--print-config`, `--dry-run`, reprovisioning, and admin-assisted rotation still require it). External mode removes the internal `postgres` service, its dependencies, and top-level volumes exclusive to removed services (refusing ambiguous shared-volume ownership between removed and active services) from the startup graph, and generates no local database password.

| Setting | Purpose |
|---|---|
| `database.external_mega2_url`, `database.external_views_url` | Required application database and optional separate views database |
| `database.external_admin_url`, `database.external_export_url` | Control and restore identity required in every mode, including `storage-only`. The optional exporter defaults to the control identity |
| `database.external_megaui_url`, `database.external_migrator_url` | Website application identity (required for `megaui`) and website migration identity (required only for `megaui` when `database.external_prebuilt=false`; omitted when `database.external_prebuilt=true`) |
| `database.external_db_init_admin_url` | Database creation by `website-db-init` when `database.external_prebuilt=false`. If the website target database does not exist yet, preflight confirms its absence via `pg_database` using this identity so `website-db-init` can create and migrate it. Set `--set database.external_prebuilt=true` when the database is already prebuilt and migrated to omit `website-db-init` (and `database.external_migrator_url`) and probe all business targets directly; in prebuilt mode the installer runs NO MegaUI schema migrations (neither on first install nor on later image upgrades), so the operator must pre-create and migrate the schema |
| `database.external_mega2_migrator_url`, `database.external_object_owner_role` | Dedicated DSN for engine migration (when supplied, persisted in `mega2-migrator.env` for forward-compatible / custom `mega2-migrator` Compose services and retired when omitted; required whenever the active Compose graph declares `mega2-migrator`, failing with `EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL` across `--print-config`, `--dry-run`, and install and probed during `--dry-run`; preflight requires `CONNECTION LIMIT` `-1` or `>= 4` and otherwise refuses with `EXTERNAL_PG_MIGRATOR_CONNLIMIT_LOW`) and optional website object owner role name |

```bash
./deploy-local.sh --non-interactive --set deployment.project_name="$PROJECT" --mode storage-only \
  --set database.mode=external --secret-file database.external_mega2_url="$PRIVATE/app" \
  --secret-file database.external_admin_url="$PRIVATE/control" --print-config
```

Both top-level `./deploy-local.sh --non-interactive --set database.mode=external ...` (`app.py`) and standalone `secrets_mgr.py` execute full non-interactive external PostgreSQL provisioning (enforcing `EXTERNAL_PG_MISSING_ADMIN_URL` at the schema layer, probing `admin`, optional `export`, and business targets via `psql`, validating the Compose service graph, volume ownership against the full excluded-service set using the explicit project name, and inspecting storage on the non-excluded graph, reconciling any confirmed project-owned excluded-service containers, applying image/pull/port/bind overrides and refusing unsupported `access.scope=external` gateway overrides, rendering the filtered Compose graph without local `POSTGRES_PASSWORD`, and running `docker compose up -d --wait`), while plain `--print-config` validates the external plan and DSN configuration and outputs a redacted result without reading retained `secrets/` state, and `--dry-run` (as well as `--print-config --dry-run`) runs read-only external plan, credential, and retained-state validation on fresh or retained state without false local-host conflicts (requiring a reachable Docker daemon to inspect live volumes via `docker volume ls`, failing with `DOCKER_UNAVAILABLE` if unavailable; `UNMANAGED_VOLUME` / `EXTERNAL_PG_STATE_CONFLICT` also block switching over existing local `postgres.env`, a pending rotation WAL, unresolved active publication journals, or incomplete install state during `--dry-run` or rotation/resume (while valid already-committed `.install-publish.pending.json` journals reconcile cleanly, malformed `.install-publish.pending.json` records refuse with `INVALID_PUBLISH_RECORD`, and live external provisioning reconciles valid journals under `install.lock`), and the interactive wizard `apply_stack` refuses `database.mode=external` fail-closed with `DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED`):

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
./deploy-local.sh --non-interactive --set deployment.project_name="$PROJECT" --mode storage-only \
  --set database.mode=external --secret-file database.external_mega2_url="$PRIVATE/app" \
  --secret-file database.external_admin_url="$PRIVATE/control"
# Or via standalone secrets_mgr.py:
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode storage-only \
  --set database.mode=external --secret-file database.external_mega2_url="$PRIVATE/app" \
  --secret-file database.external_admin_url="$PRIVATE/control"
```

Each business connection probes its own target database (with `website-db-init` handling initial creation of an absent `megaui` target when `external_prebuilt=false`). All enabled databases must share one instance.

> Note on non-prebuilt `website-db-init` commands: When `database.external_prebuilt=false` in `megaui` mode, `website-db-init` must run the stock migration entrypoint (failing closed with `INVALID_WEBSITE_DB_INIT_COMMAND` on customized `website-db-init` commands in both `--dry-run` and install).

> Note on external lifecycle scope: Non-interactive `database.mode=external` installations publish the Compose graph and finish via `docker compose up -d --wait`, without running the interactive local `apply_stack` post-start hooks (legacy local `website-next` container removal, dev test-account/Cedar bootstrap, or `MEGA2_DEPLOY_PULL_POLICY` image-pull preflight).

### External PostgreSQL roles and precheck

Business logins form `$managed_roles`, along with any `LOGIN`-capable `database.external_object_owner_role` or existing website relation owner that is distinct from the configured control and migration identities. Keep business logins separate from the administrators, exporters, initializers, and migrators in `$control_and_migrator_roles`. Split shared logins before proceeding. Use non-superusers. The administrator must own existing managed databases and hold `CREATEROLE` plus unconditional administration-only (`ADMIN OPTION` with inheritance disabled, `NOINHERIT` / `INHERIT FALSE`) grants over every managed role, regardless of unrelated databases. Grant every role in `$control_and_migrator_roles` direct `CONNECT` on each existing managed database (checked by role OID against nonzero `aclexplode` grantees alongside explicit `grantee = 0` `PUBLIC` separation, so even a role literally named `"PUBLIC"` is verified independently). Grants to SQL `PUBLIC` and unrelated roles fail validation. Business roles need `CREATE` in the `public` target schema of existing managed databases; additionally, when `database.external_prebuilt=false` with an existing website target database, the website migrator must hold `CREATE` on that target database (`EXTERNAL_PG_DB_CREATE_REQUIRED`, used by `drizzle-kit migrate` to initialize schema `drizzle`), the `megaui` login, website migrator, and any configured `database.external_object_owner_role` must all hold both `USAGE` and `CREATE` on schema `public` (`EXTERNAL_PG_SCHEMA_PRIV_REQUIRED`, checked at preflight before publication and re-verified at container startup alongside effective `CONNECT` for the `megaui` login), and the DBA must grant the `megaui` login DML privileges (`SELECT, INSERT, UPDATE, DELETE` on tables and `USAGE, SELECT` on sequences created by the migrator or optional/inferred owner, via `ALTER DEFAULT PRIVILEGES` — verified at preflight as `EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED` and on any existing tables/sequences). Each existing managed database must also contain a `public` schema, and all relation owners in existing managed databases must be non-superusers. When `database.external_prebuilt=false` (where the website migrator is active; `external_prebuilt=true` omits the website migrator and skips owner inference and owner-reachability checks), existing website relation owners and any designated `database.external_object_owner_role` are classified after the `pg_roles` lookup: a distinct `LOGIN` owner joins `$managed_roles` (so it is fenced by `REVOKE CONNECT ... FROM PUBLIC, <managed_roles>`, terminated on drain, requires administrator `ADMIN OPTION` with `NOINHERIT`, and must stay isolated from unrelated database `B`), whereas a `NOLOGIN` owner or an owner aliasing a configured control/migration identity belongs to `$control_and_migrator_roles` (requiring direct `CONNECT` on all existing managed databases, and allowed to lack `LOGIN` only when not used as a configured DSN identity); in every case, owners must remain disjoint from business DSN logins and be held directly or via effective inheritance (`INHERIT=true`) from the website migrator (`SET ROLE`-only chains are rejected because Drizzle runs its migration session without automatic `SET ROLE`). Note: when `database.external_prebuilt=false`, if `database.external_mega2_url` and `database.external_megaui_url` share the same database, all relation owners in that shared database are classified into `$managed_roles` or `$control_and_migrator_roles`, so creating `mega2`-owned engine tables will cause `EXTERNAL_PG_ROLE_OVERLAP` on subsequent runs; use separate databases for `mega2` and `megaui`. Allow at least four engine migrator connections (`-1` unlimited or `>= 4`).

When `database.external_prebuilt=false` and `database.external_db_init_admin_url` confirms via `pg_database` that the website target database does not exist yet, preflight skips per-database ownership, `CONNECT`, database `CREATE`, ACL, schema `CREATE`/`USAGE`, and `REVOKE CONNECT` checks for that absent database and records it in `absent_dbs`, while still checking all existing managed databases, all configured roles, and database B isolation, and requiring `db_init_admin` to hold `CREATEDB` (`EXTERNAL_PG_CREATEDB_REQUIRED`), `db_init_admin`, the website `migrator`, and the `megaui` login to allow `CONNECTION LIMIT` `-1` or `>= 1` (`EXTERNAL_PG_MIGRATOR_CONNLIMIT_LOW`), plus, when `db_init_admin` differs from `admin`, `SET ROLE` reachability to `admin` (`EXTERNAL_PG_OWNER_TRANSFER_REQUIRED`). On container startup, before creating a database, granting privileges, or running migrations, `website-db-init` verifies that every role in `$managed_roles` and `$control_and_migrator_roles` exists in `pg_roles` with `rolsuper = false` and `rolcanlogin` matching its preflight-verified login state (`true` for configured roles and `LOGIN` owners, `false` for `NOLOGIN` owner-only roles; `WEBSITE_DB_UNEXPECTED_STATE` otherwise, requiring a fresh precheck on drift). Next, if `rowCount === 0` (`CREATE DATABASE "<target>" WITH ALLOW_CONNECTIONS false`), `website-db-init` verifies the target was expected absent (`WEBSITE_DB_MISSING_AFTER_PRECHECK` otherwise), transfers ownership FIRST when `db_init_admin` differs from `admin` (`ALTER DATABASE "<target>" OWNER TO "<admin>"` followed by `SET ROLE "<admin>"`, because PostgreSQL's `aclnewowner` rewrites old owner ACLs on transfer), then executes `REVOKE CONNECT ON DATABASE "<target>" FROM PUBLIC`, `GRANT CONNECT ON DATABASE "<target>" TO <control_and_migrator_roles + megaui_role>` (strictly the verified `$control_and_migrator_roles` plus `<megaui_role>`, omitting any distinct `LOGIN` `database.external_object_owner_role`), `GRANT CREATE ON DATABASE "<target>" TO "<migrator>"`, stamps `COMMENT ON DATABASE "<target>" IS 'mega2:website-db-init:<project>:<target>'`, and ONLY AFTER all database-level ACLs succeed executes `ALTER DATABASE "<target>" WITH ALLOW_CONNECTIONS true` (calling `RESET ROLE` in `finally` on exit or error), closes that maintenance connection before opening the target-database connection so roles with `CONNECTION LIMIT 1` never exceed one concurrent session, inside `<target>` runs `GRANT USAGE, CREATE ON SCHEMA public TO <megaui_role + migrator [+ owner]>` (and default table/sequence DML privileges `FOR ROLE <admin>` when distinct, resetting role in `finally`), closes that connection, and as `<migrator>` runs `ALTER DEFAULT PRIVILEGES FOR ROLE <migrator>` (plus `FOR ROLE <owner>` when configured and distinct) in schema `public` granting `SELECT, INSERT, UPDATE, DELETE ON TABLES` and `USAGE, SELECT ON SEQUENCES` to `<megaui_role>`, closing the `<migrator>` session before the verification probes (and closing the verification maintenance session before connecting to `<target>` for schema/default-privilege/relation-owner checks or running `drizzle-kit migrate`). Before invoking `drizzle-kit migrate`—on initial bootstrap, repeat `docker compose up` restarts when `absent_dbs` recorded the database absent, AND pre-existing website targets—`website-db-init` validates the target database identity (`pg_database.oid` matching the preflight-verified `website_db_oid` on existing targets, or matching the `mega2:website-db-init:<project>:<target>` `shobj_description` comment on bootstrapped/absent-mode targets), `datallowconn = true`, the target database owner, non-`PUBLIC` direct `CONNECT` grants (strictly verified control/migrator roles plus `megaui` login for bootstrapped targets; verified control/migrator/NOLOGIN-owner set and allowed `$managed_roles` subset including any verified `LOGIN` owner for pre-existing targets), effective `CONNECT` for the `megaui` login (`has_database_privilege`), `migrator` `CREATE ON DATABASE`, `USAGE, CREATE ON SCHEMA public` for `<megaui_role + migrator [+ owner]>`, and `pg_default_acl` table (`SELECT, INSERT, UPDATE, DELETE`) / sequence (`USAGE, SELECT`) default DML grants for the `megaui` login on schema `public`, and non-system relation owners in the website target database (refusing any business login, superuser, unverified role, or owner lacking effective `USAGE` inheritance from `<migrator>` via `pg_has_role`, while permitting verified `NOLOGIN` or `LOGIN` object owners—where a distinct `LOGIN` owner joins `$managed_roles` for `REVOKE`/drain/`ADMIN OPTION`+`NOINHERIT`/B-isolation and is omitted from bootstrap `GRANT CONNECT`, yet remains allowed as a relation owner when verified owner membership and default grants hold—within `<migrator>`, `<admin>`, and optional `<external_object_owner_role>` on bootstrapped targets, or `<migrator>` plus preflight-verified `<external_object_owner_role>` / inferred owners on pre-existing targets), failing closed (`WEBSITE_DB_UNEXPECTED_STATE`) before `drizzle-kit migrate` on any unexpected state, closed interrupted database (`datallowconn = false`), incomplete interrupted bootstrap, business-login/unverified/superuser/uninheritable relation owner, or post-preflight drift. If a bare `CREATE DATABASE` or interrupted initialization leaves the database closed (`datallowconn = false`), owned by the wrong role, open to `PUBLIC`, lacking migrator database `CREATE` or `public` schema `USAGE`/`CREATE` privileges, missing default DML privileges, or holding tables/sequences owned by a business login, superuser, or unverified role, installer re-runs against a closed website target database fail closed with `EXTERNAL_PG_BUSINESS_UNREACHABLE` (before role preflight runs), while existing-target installer re-runs and `docker compose up` restarts fail closed with `EXTERNAL_PG_REVOKE_AUTHORITY_REQUIRED`, `EXTERNAL_PG_DIRECT_CONNECT_REQUIRED`, `EXTERNAL_PG_DB_CREATE_REQUIRED`, `EXTERNAL_PG_SCHEMA_PRIV_REQUIRED`, `EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED`, or `WEBSITE_DB_UNEXPECTED_STATE`; a DBA can recover with the statements below (and reassign any business-login, superuser, or unverified relation owners via `ALTER TABLE ... OWNER TO` / `REASSIGN OWNED BY ... TO`, noting that restarting the already-rendered `docker compose up` configuration with `expectAbsent=true` requires both `<migrator>` and `<admin>` default grants plus any `<external_object_owner_role>` default grants, whereas re-running installer preflight reclassifies the database as existing and requires `<migrator>` plus any `<external_object_owner_role>` / inferred-owner default grants):

```sql
ALTER DATABASE "<target>" OWNER TO "<admin>";
REVOKE CONNECT ON DATABASE "<target>" FROM PUBLIC;
GRANT CONNECT ON DATABASE "<target>" TO "<control_and_migrator_roles>", "<megaui_role>";
GRANT CREATE ON DATABASE "<target>" TO "<migrator>";
-- Also set this database comment when restarting a persisted expectAbsent=true Compose config:
COMMENT ON DATABASE "<target>" IS 'mega2:website-db-init:<project>:<target>';
ALTER DATABASE "<target>" WITH ALLOW_CONNECTIONS true;
\c "<target>"
GRANT USAGE, CREATE ON SCHEMA public TO "<megaui_role>", "<migrator>" /* , "<external_object_owner_role>" if configured */;
ALTER DEFAULT PRIVILEGES FOR ROLE "<migrator>" IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "<megaui_role>";
ALTER DEFAULT PRIVILEGES FOR ROLE "<migrator>" IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "<megaui_role>";
-- Required when restarting the persisted expectAbsent=true Compose config with admin != migrator:
ALTER DEFAULT PRIVILEGES FOR ROLE "<admin>" IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "<megaui_role>";
ALTER DEFAULT PRIVILEGES FOR ROLE "<admin>" IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "<megaui_role>";
-- Required for both installer preflight rerun and compose retry when database.external_object_owner_role is configured:
/* ALTER DEFAULT PRIVILEGES FOR ROLE "<external_object_owner_role>" IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "<megaui_role>"; */
/* ALTER DEFAULT PRIVILEGES FOR ROLE "<external_object_owner_role>" IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "<megaui_role>"; */
-- If a business login, superuser, or unverified role owns existing tables/sequences in "<target>":
/* ALTER TABLE "<schema>"."<table>" OWNER TO "<migrator>"; */
/* REASSIGN OWNED BY "<unexpected_owner>" TO "<migrator>"; */
```

Across the sampling window, the installer uses batched read-only `BEGIN READ ONLY ... ROLLBACK` `psql` sessions (one batched query per `(identity, database)` sample) to verify sample-point consistency of roles, memberships (capturing `grantor_oid` and version-appropriate direct `inherit`/`set` options `direct_inherit` and `direct_set` alongside effective `inherit` and `set_option`), dependencies, per-database role settings (`pg_db_role_setting` nonzero `setrole` resolved via `pg_roles.oid`, keeping database-wide `setrole = 0` defaults separate), ACLs, `pg_default_acl`, and sessions—and re-reads roles, memberships, default ACLs, and databases after the per-database ACL re-reads—to rule out shared logins, member logins of groups granted access, or inherited groups in unrelated database B (excluding the maintenance database `postgres`). Note that default `PUBLIC CONNECT` on unrelated database B is permitted (as refusing PostgreSQL's cluster-default `PUBLIC` grant on unrelated databases would block standard clusters), and non-inheriting (`inherit=false`) `admin -> managed` edges (including PostgreSQL 16+ `createrole_self_grant='set'` rows where `admin=false, inherit=false`) are excluded from unrelated-B expansion when `admin` owns or accesses B; only managed roles, shared groups, or role settings linked to B fail isolation. `external_pg_lock_state` captures the full read-only preimage (`orig_managed_db_acl` for `datacl`, `orig_managed_db_settings` for `pg_db_role_setting`, `orig_connlimit` for per-database `datconnlimit`, `orig_schema_table_acl`, `orig_default_acl`, `orig_role_connlimits`, `orig_role_privs`, `orig_role_memberships`, `absent_dbs`, `lock_phase="unmodified"`, and `apply_order`). The sole planned connection fence uses `REVOKE CONNECT` on existing managed databases. Preflight leaves it unexecuted and preserves the maintenance database `postgres`.

Redacted precheck refusal codes: `EXTERNAL_PG_BUSINESS_UNREACHABLE` (unreachable business target, including an existing website target database left closed with `datallowconn = false` during installer re-runs), `EXTERNAL_PG_ROLE_OVERLAP` (role set or membership overlap), `EXTERNAL_PG_SUPERUSER_FORBIDDEN` (managed, control, or relation-owner superuser), `EXTERNAL_PG_LOGIN_REQUIRED` (non-owner-only role lacks `LOGIN`), `EXTERNAL_PG_CREATEROLE_REQUIRED` (`admin` lacks `CREATEROLE`), `EXTERNAL_PG_ADMIN_OPTION_REQUIRED` (`admin` lacks `ADMIN OPTION` on a managed role), `EXTERNAL_PG_ADMIN_INHERIT_FORBIDDEN` (`admin` holds inheritance-enabled grant on a managed role), `EXTERNAL_PG_SIGNAL_BACKEND_REQUIRED` (`admin` lacks usable `pg_signal_backend` privilege), `EXTERNAL_PG_MIGRATOR_CONNLIMIT_LOW` (`mega2_migrator` connection limit is `0..3`), `EXTERNAL_PG_CREATEDB_REQUIRED` (`db_init_admin` lacks `CREATEDB` when website DB is absent), `EXTERNAL_PG_OWNER_TRANSFER_REQUIRED` (`db_init_admin` cannot `SET ROLE` to `admin`), `EXTERNAL_PG_PUBLIC_SCHEMA_REQUIRED` (managed DB lacks `public` schema), `EXTERNAL_PG_OWNER_UNREACHABLE` (website owner not directly held or effectively inherited by migrator), `EXTERNAL_PG_REVOKE_AUTHORITY_REQUIRED` (managed DB not owned by `admin`), `EXTERNAL_PG_MIGRATOR_CONNECT_REQUIRED` (migrator lacks direct `CONNECT` on an existing managed DB), `EXTERNAL_PG_DIRECT_CONNECT_REQUIRED` (missing direct control/migrator `CONNECT`, `PUBLIC` `CONNECT`, or extra direct `CONNECT` grants), `EXTERNAL_PG_SCHEMA_CREATE_REQUIRED` (business role lacks `CREATE` on `public`), `EXTERNAL_PG_DB_CREATE_REQUIRED` (website migrator lacks `CREATE` on existing website target DB), `EXTERNAL_PG_SCHEMA_PRIV_REQUIRED` (`megaui` login, website migrator, or optional `database.external_object_owner_role` lacks `USAGE` or `CREATE` on schema `public` of existing website target DB), `EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED` (existing non-prebuilt website target DB lacks default `public` schema table/sequence DML grants for `megaui`), `EXTERNAL_PG_SHARED_ROLE` (role/group/setting link to unrelated DB `B`), `EXTERNAL_PG_CATALOG_CHANGED` (drift across sampling window), `EXTERNAL_PG_CATALOG_UNREADABLE` (malformed catalog output), `BACKUP_CONSISTENCY_UNPROVABLE` (export/restore precheck cannot prove a lockable, readable, consistent backup preimage), `EXTERNAL_PG_PREPARED_XACTS_PRESENT` (pending 2PC prepared transaction in a managed database), and `EXTERNAL_PG_ROLE_PRECHECK_FAILED` (missing/unregistered role such as an unknown `database.external_object_owner_role` or missing database row).

The administrator must also hold `pg_signal_backend` membership (`USAGE`, inheritable on PostgreSQL 16+; on PostgreSQL 15 and earlier, `MEMBER` when using `NOINHERIT`, activating it with `SET ROLE pg_signal_backend` before signaling backends). Missing usable `pg_signal_backend` privilege, inherited-only migrator `CONNECT`, or granting a managed role to any role outside the managed set and the designated administrator (including logins used in unrelated database B, and limiting website migrator owner-reachability grants to object owners rather than business DSN logins) stops the operation before writes. On PostgreSQL 16+, if another `CREATEROLE` role created a managed role, revoke its stale creator grant or recreate the role through the designated administrator; ask the database administrator to separate logins and confirm direct grants before retrying.

### Export and restore preflight

`database.external_admin_url` is required even in `storage-only` mode. Optional `database.external_export_url` sets a dedicated read-only export role. Before `REVOKE CONNECT`, each existing managed database (including `views` when enabled) runs export schema, table, lock, and RLS checks inside one `BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY` transaction that rolls back (`ROLLBACK`) (the explicit `READ COMMITTED` isolation level overrides any stricter session default such as `REPEATABLE READ` so the post-lock re-read observes concurrently committed DDL): verifying `USAGE` on every non-system schema (always including `public`), `SELECT` on every table, partitioned table, and materialized view, `ACCESS SHARE` (`NOWAIT`) `LOCK TABLE` on every managed table and partitioned table, `SELECT ... LIMIT 0` (which acquires `AccessShareLock` under `lock_timeout='2s'`) on populated materialized views, `pg_catalog.pg_relation_size(c.oid)` (which acquires `AccessShareLock` under `lock_timeout='2s'` without scanning rows) on unpopulated materialized views, post-lock OID, population state (`c.relispopulated`), permission and RLS consistency, and exact schema and eligible relation (`r`/`p`/`m`, excluding non-table/materialized-view kinds) parity against the administrator catalog inventory (while preserving valid schemas with zero eligible tables). PostgreSQL rejects `LOCK TABLE` on materialized views and rejects `SELECT ... LIMIT 0` on unpopulated materialized views, so probing unpopulated materialized views via `pg_relation_size` plus comparing `c.relispopulated` across the pre-lock and post-lock snapshots verifies lockability and rejects concurrent population drift. RLS tables require `BYPASSRLS` or an exact table owner (`c.relowner = r.oid`, without relying on inherited role privileges) exporting a table without forced RLS. Never use `--enable-row-security` (including abbreviated forms such as `--enable-row-sec`), which can silently omit rows (`precheck(..., dump_args=...)` validates any supplied `dump_args`; `pg_dump` invocation itself and runtime `--enable-row-security` enforcement wiring remain bound in `DL-105`). Then the separate restore and sequence probes run. For existing external PostgreSQL deployments, configure a dedicated read-only `database.external_export_url` role granted `pg_read_all_data` plus `USAGE` on all non-system sequences (or `USAGE` on every non-system schema plus `SELECT` on all managed tables, partitioned tables, and materialized views, plus `USAGE` and `SELECT` on all non-system sequences) and `BYPASSRLS` (or direct ownership without `FORCE ROW LEVEL SECURITY` on any RLS-protected tables).

After the exporter transaction rolls back, separate read-only queries verify both restore authority and sequence access per existing managed database: the administrator checks database `CREATE` — which is what PostgreSQL requires of the *current* role when replaying `ALTER SCHEMA ... OWNER TO`, so schema owners themselves need no database `CREATE` — plus object ownership (`SET` membership on PostgreSQL 16+, or `MEMBER` membership on PostgreSQL < 16, for the database owner and every non-system schema, non-extension relation (`pg_class`, excluding indexes `relkind IN ('i', 'I')` which follow their parent table's owner, and including composite type backing relations `relkind = 'c'` except when their `pg_type` row `c.reltype` carries `deptype = 'e'`), routine (`pg_proc`, which must not be marked `LEAKPROOF` (`proleakproof = true`) or declare a planner `SUPPORT` function (`prosupport::oid <> 0::oid`), and whose language `pg_language` must also be trusted with `lanpltrusted = true` and grant `USAGE` to the administrator, except aggregates `prokind = 'a'` which record `prolang = internal` even when user-defined and still verify `proleakproof`, `prosupport`, owner, and schema checks), standalone non-array type (`pg_type` with `typrelid = 0`), foreign server (`pg_foreign_server`; for every non-extension server, both the administrator and the target `srvowner` must also hold effective `USAGE` on the referenced foreign-data wrapper via `srvfdw`, including an extension-owned wrapper such as `postgres_fdw` with a default NULL `fdwacl`), foreign table (`pg_foreign_table`; for every non-extension foreign table `relkind = 'f'`, the administrator must hold effective `USAGE` via `has_server_privilege` on the referenced `pg_foreign_server` `ftserver`, including an extension-owned server), user mapping (`pg_user_mapping`, read via the public `pg_user_mappings` view inspecting only existence/identity `umid`, `srvid`, and `umuser` without reading `umoptions`/credentials; for every non-extension mapping joined to `pg_foreign_server`, `PUBLIC` (`umuser = 0`) and third-party mappings require effective inherited `USAGE` on `srvowner`, while self mappings for `current_user` require effective `USAGE` on the server via `has_server_privilege` or effective `USAGE` on `srvowner`), publication (`pg_publication`; each non-extension publication's owner must also hold effective `CREATE` on the current database, and for ordinary `FOR TABLE` publications (`pg_publication_rel`), the administrator must hold effective `USAGE` on both the publication owner (`pub.pubowner`) and the owner of every published table (`c_pub.relowner`), while `FOR ALL TABLES` and PostgreSQL 15+ schema-wide `FOR TABLES IN SCHEMA` publications are refused), and non-system-schema extended statistic (`pg_statistic_ext`), collation (`pg_collation`), conversion (`pg_conversion`), operator (`pg_operator`), and text search configuration/dictionary (`pg_ts_config`, `pg_ts_dict`) owner including empty schemas; furthermore, under non-superuser `pg_restore` replay (`COPY ... FROM stdin`, `ADD CONSTRAINT`, `CREATE TRIGGER`, `ALTER ... ALTER COLUMN ... SET DEFAULT`, `COMMENT ON ...`, `SECURITY LABEL ON ...`, `REFRESH MATERIALIZED VIEW`, `setval`, `CREATE INDEX`, `CREATE STATISTICS`, and `CREATE USER MAPPING` execute as `current_user` after `ALTER ... OWNER TO`), the administrator must ALSO hold effective inherited ownership (`pg_has_role(..., 'USAGE')`) on every non-extension relation with `relkind IN ('r', 'p', 'm', 'S')`, on every non-extension view (`relkind = 'v'`) that carries a non-`_RETURN` `pg_rewrite` rule, a `_RETURN` `pg_rewrite` rule with a comment or security label, a non-extension, non-internal `pg_trigger` trigger (such as `INSTEAD OF` triggers), a column default (`pg_attrdef`), or participates in a rewrite/object dependency cycle (`pg_rewrite`/`pg_depend`, where `pg_dump` can emit a dummy view and deferred `CREATE OR REPLACE VIEW`), on every non-extension foreign table (`relkind = 'f'`) that is a partition (`relispartition = true`) or `pg_inherits` inheritance child (and on each `pg_inherits` parent's owner `par.relowner` via `inhparent`, including extension-owned parents) or carries a non-extension, non-internal `pg_trigger` trigger, a column default (`pg_attrdef`), or an unvalidated (`NOT VALID` / `convalidated = false`), commented/security-labeled, or dependency-cycle-participating `pg_constraint` constraint (`pg_depend` through routines/internal types back to the foreign table, where `pg_dump` defers `ALTER FOREIGN TABLE ... ADD CONSTRAINT` after `ALTER ... OWNER TO`, whereas acyclic foreign tables with ordinary inline validated checks still require only `SET`/`MEMBER`), on any non-extension standalone domain (`pg_type` with `typrelid = 0`) that carries an unvalidated (`NOT VALID` / `convalidated = false`) `pg_constraint` row (via `contypid`) or participates via a domain constraint or default in a dependency cycle (`pg_depend` through routines/internal types back to the domain, where `pg_dump` defers `ALTER DOMAIN` after `ALTER ... OWNER TO`, whereas acyclic domains with ordinary inline validated checks still require only `SET`/`MEMBER`), on any non-extension database (`pg_database`), non-system schema (`pg_namespace`), relation/column (`pg_class` with `relkind IN ('v', 'f', 'c')`, including `objsubid > 0` columns), composite type (`pg_type` via `c.reltype` for `relkind = 'c'`), or checked catalog object (`pg_type` with `typrelid = 0` including domain `pg_constraint` rows via `contypid`, `pg_proc`, `pg_statistic_ext`, `pg_collation`, `pg_conversion`, `pg_operator`, `pg_ts_config`, `pg_ts_dict`, `pg_foreign_server`, `pg_publication`) that carries a comment (`pg_description`/`pg_shdescription`) or security label (`pg_seclabel`/`pg_shseclabel`), on the parent table's owner (`parent.relowner`) through `pg_index.indrelid` for non-extension indexes (`relkind IN ('i', 'I')` whose parent table is not an extension member), and on the parent table's owner (`parent.relowner`) through `pg_statistic_ext.stxrelid` for non-extension extended statistics (`pg_statistic_ext`), and on `srvowner` for non-extension `PUBLIC` (`umuser = 0`) or third-party `pg_user_mapping` entries (or `has_server_privilege` / `srvowner` `USAGE` for self mappings); for every populated non-system schema containing checked objects, the administrator itself must hold `USAGE` and `CREATE` on that schema, and each checked object's owner must hold `CREATE` on it, and for every populated non-`public` custom schema (`n.nspname <> 'public'`) containing checked non-extension relations (`pg_class`), standalone types (`pg_type`), routines (`pg_proc`), or other checked schema objects (`pg_statistic_ext`, `pg_collation`, `pg_conversion`, `pg_operator`, `pg_ts_config`, `pg_ts_dict`), both the administrator (`pg_has_role(current_user, n.nspowner, 'USAGE')`) and each checked object's owner (`pg_has_role(owner, n.nspowner, 'USAGE')`) must also hold effective `USAGE` membership in the schema owner (`n.nspowner`) because `pg_dump` emits `CREATE SCHEMA` and `ALTER SCHEMA ... OWNER TO` before schema ACLs and an empty target does not pre-create custom schemas — while any non-extension base/shell type (`pg_type.typtype IN ('b', 'p')`), routine in an untrusted language, marked `LEAKPROOF` (`pg_proc.proleakproof`), or declaring a planner `SUPPORT` function (`pg_proc.prosupport::oid <> 0::oid`), foreign data wrapper (`pg_foreign_data_wrapper`), event trigger (`pg_event_trigger`), non-builtin access method (`pg_am` with `oid >= 16384`), non-builtin procedural language (`pg_language` with `oid >= 16384`), `FOR ALL TABLES` (`puballtables`) or PostgreSQL 15+ schema-wide (`pg_publication_namespace`) publication, or non-system-schema operator class (`pg_opclass`), operator family (`pg_opfamily`), or text search parser/template (`pg_ts_parser`, `pg_ts_template`) is refused outright because PostgreSQL requires superuser authority to create or alter them under a non-superuser control role; extension-member rows (`deptype = 'e'`, and internal `deptype = 'i'` range-type constructors for `pg_proc`) remain exempt), ACL restoration privileges (any non-NULL ACL on an extension-member object — `pg_depend.deptype = 'e'`, including `pg_type` backed by an extension-owned `pg_class` via `typrelid`, plus internal `deptype = 'i'` range-type constructors for `pg_proc` — regardless of schema, including extensions installed in `pg_catalog` or `information_schema`, while `pg_dump`-skipped non-extension `information_schema` / `pg_toast*` / `pg_temp*` objects and unchanged non-extension `pg_catalog` built-ins (whose effective ACL matches `pg_init_privs` with `privtype = 'i'` — keyed under `pg_class` + `objsubid = attnum` for column ACLs — or, when absent from `pg_init_privs`, `acldefault(...)` — or `'{}'::aclitem[]` for `pg_attribute`) remain exempt, is conservatively refused outright with `BACKUP_CONSISTENCY_UNPROVABLE` even if its source owner was changed to `admin` or a non-superuser role `admin` inherits, because `pg_dump` omits `ALTER ... OWNER TO` for extension members and a fresh target `CREATE EXTENSION` recreates them under the target bootstrap owner; for any non-extension object — `pg_database`, non-system `pg_namespace`, `pg_class`, live non-dropped `pg_attribute.attacl`, non-system `pg_proc`, standalone/composite non-array `pg_type` (`typrelid = 0` or backed by a `pg_class` row with `relkind = 'c'`, excluding ordinary relation rowtypes and companion array types), `pg_foreign_data_wrapper.fdwacl`, `pg_foreign_server.srvacl`, or `pg_language.lanacl` — carrying a non-NULL ACL, as well as any non-extension `pg_catalog` built-in (`pg_namespace`, `pg_class`, `pg_attribute`, `pg_proc`, `pg_type`) whose effective ACL (`COALESCE(acl, default)`) differs from its `pg_init_privs` (`privtype = 'i'`, with column privileges keyed under `pg_class` + `objsubid = attnum`) or `acldefault(...)` (`'{}'::aclitem[]` for `pg_attribute`) initial privilege (while non-extension `information_schema`, `pg_toast*`, and `pg_temp*` objects are skipped by `pg_dump` and thus exempt), and for any database-wide (`defaclnamespace = 0`) or non-system-schema `pg_default_acl` entry (`defaclrole`), the administrator must hold `USAGE` membership in the object owner or `defaclrole`, plus `USAGE` on the containing schema for any schema-qualified object (`pg_class`, `pg_attribute`, `pg_proc`, `pg_type`) or schema-scoped default ACL, and any `aclitem` whose grantor is neither `current_user` nor that owner/`defaclrole` is refused outright because `pg_dump`/`pg_restore` replays delegated grantors via `SET SESSION AUTHORIZATION`, which requires a superuser session user), and absence of PostgreSQL large objects (`pg_largeobject_metadata` is unsupported and refused if any exist), while the exporter checks both `USAGE` and `SELECT` on every non-system sequence and verifies that every returned `(schema, name)` sequence identity is unique and matches the administrator catalog `kind = 'S'` sequence inventory. Because `admin -> managed` uses `ADMIN OPTION` with `INHERIT FALSE` (giving `SET`/`MEMBER` without `USAGE`; on PostgreSQL 16+ the default `SET` membership option must be preserved so `RESTORE` object ownership checks can pass), an exporter cannot hold `USAGE` on a managed-role-owned sequence without an unreplayable non-NULL ACL (`relacl` grantor check). Any non-extension `r`/`p`/`m`/`S` relation (table, partitioned table, materialized view, or sequence) or other checked object whose non-NULL ACL or post-transfer operations require inherited owner `USAGE` (such as views with non-`_RETURN` rules, triggers, defaults, comments, security labels, or rewrite/object dependency cycles) owned directly by a business login role (`external_mega2_url`, `external_views_url`, `external_megaui_url`) therefore refuses with `BACKUP_CONSISTENCY_UNPROVABLE` because `admin` has `INHERIT FALSE` on managed roles (by contrast, an acyclic plain uncommented, unlabeled `public` view without non-`_RETURN` rules, triggers, or column defaults and with NULL `relacl` only requires `SET`/`MEMBER` in `storage-only` mode, while `megaui`/`views` mode website role-overlap checks are enforced earlier by role precheck) — transfer ownership of such objects to a separate non-managed owner/migrator role inherited by `admin` on PostgreSQL 16+, or to `admin` on PostgreSQL 15. On PostgreSQL 16+, per-grant membership options allow the administrator to hold `ADMIN OPTION` + `INHERIT FALSE` on `$managed_roles` alongside `SET` + `USAGE` on a separate non-managed owner role (such as `mega2_migrator` or an unconfigured `NOLOGIN` owner role) that owns all tables, `SERIAL`/identity sequences, routines, types, and any objects carrying non-NULL ACLs or `pg_default_acl` entries, with `USAGE, SELECT` granted on all non-system sequences to the dedicated export role; for stock Compose external deployments (which have no `mega2-migrator` service so `mega2` runs automatic migrations over its business DSN), use the sustainable PostgreSQL 16+ `NOLOGIN` owner topology `CREATE ROLE mega2_owner NOLOGIN; GRANT mega2_owner TO <admin>, <app> WITH SET TRUE, INHERIT TRUE; ALTER ROLE <app> IN DATABASE <db> SET role = mega2_owner; GRANT CREATE ON SCHEMA public TO mega2_owner; ALTER DEFAULT PRIVILEGES FOR ROLE mega2_owner IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO <export_role>;` (and the same for any separate `views` database if configured) so `mega2` migrations create objects owned by `mega2_owner` with replayable default sequence privileges and both initial installs and subsequent installer re-runs pass without hitting `BACKUP_CONSISTENCY_UNPROVABLE` or `EXTERNAL_PG_ROLE_OVERLAP`. On PostgreSQL 15, however, `INHERIT` / `NOINHERIT` is a role-level attribute that applies uniformly to all direct memberships rather than per-grant `WITH INHERIT`, and the SQL `MEMBER` fallback does not satisfy `r/p/m/S` relations, views with replayable or commented/security-labeled `pg_rewrite` rules, non-internal triggers, column defaults (`pg_attrdef`), or rewrite/object dependency cycles (`pg_rewrite`/`pg_depend`), foreign tables (`relkind = 'f'`) that are partitions (`relispartition = true`) or `pg_inherits` inheritance children (whose `pg_inherits` parent owners `par.relowner` must also hold effective `USAGE`), or carry non-extension, non-internal triggers, column defaults (`pg_attrdef`), or unvalidated (`NOT VALID` / `convalidated = false`), commented/security-labeled, or dependency-cycle-participating `pg_constraint` constraints, standalone domains (`pg_type` with `typrelid = 0`) with unvalidated (`NOT VALID` / `convalidated = false`) `pg_constraint` rows or constraint/default dependency cycles (`pg_depend`), any non-extension database, schema, relation/column, composite type (`pg_type` via `c.reltype`), or checked catalog object (including domain `pg_constraint` rows) carrying a comment (`pg_description`/`pg_shdescription`) or security label (`pg_seclabel`/`pg_shseclabel`), `pg_index.indrelid` indexes, `pg_statistic_ext.stxrelid` extended statistics, non-extension `PUBLIC` (`umuser = 0`) or third-party `pg_user_mapping` entries (which require `srvowner` `USAGE`; self mappings require `has_server_privilege` or `srvowner` `USAGE`), or objects carrying non-NULL ACLs (all of which require `USAGE`; acyclic plain uncommented, unlabeled views without non-`_RETURN` rules, triggers, or column defaults, acyclic unattached non-inherited foreign tables, acyclic domains including those with ordinary inline validated checks, and other non-table objects without those clauses, dependency cycles, or `NOT VALID` constraints require `SET` on PostgreSQL 16+ / `MEMBER` on PostgreSQL <= 15): a `NOINHERIT` administrator cannot hold `USAGE` on another role, while an `INHERIT` administrator fails the `admin -> managed` non-inherited check. A realizable PostgreSQL 15 configuration therefore requires migrations to run as the administrator role (`database.external_admin_url`) itself — or object ownership to be transferred to `admin` before any installer re-run — so `admin` owns all `r/p/m/S` tables, partitioned tables, materialized views, `SERIAL`/identity sequences, and any objects carrying non-NULL ACLs or `pg_default_acl` entries (in practice, having `admin` own the tables, `SERIAL`/identity sequences, routines, and types directly, with `USAGE, SELECT` granted on all non-system sequences to the dedicated export role; PostgreSQL 16+ is recommended for stock external deployments). Extension member objects (`pg_depend.deptype = 'e'`, such as `pg_trgm` functions and extension-owned composite types `relkind = 'c'` via `c.reltype`, plus `deptype = 'i'` internal range-type constructors for `pg_proc`) are excluded from the owner check because `pg_dump` does not emit `ALTER ... OWNER TO` for them (note that the superuser relation-owner rule above still refuses any superuser-owned relation, extension members included), whereas ANY non-NULL ACL on an extension-member object (`pg_depend.deptype = 'e'`, plus internal `deptype = 'i'` for `pg_proc`, including `EXECUTE` grants applied by `scripts/traces_pg_trgm_bootstrap.sh --apply`) regardless of schema (including extensions installed in `pg_catalog` or `information_schema`, while `pg_dump`-skipped non-extension `information_schema` / `pg_toast*` / `pg_temp*` objects and unchanged non-extension `pg_catalog` built-ins matching `pg_init_privs` — keyed under `pg_class` + `objsubid = attnum` for column privileges — or `acldefault` remain exempt, whereas modified `pg_catalog` built-in ACLs require replayable owner `USAGE` and grantor authority) — even if its source owner was changed to a non-superuser role `admin` inherits — is conservatively refused outright with `BACKUP_CONSISTENCY_UNPROVABLE` because `pg_dump` omits `ALTER ... OWNER TO` for extension members and a fresh target `CREATE EXTENSION` recreates them under the target bootstrap owner (default/stock extension members with `acl IS NULL`, such as untouched `pg_trgm` with schema `USAGE` and `proacl IS NULL`, pass cleanly). On PostgreSQL 14 and earlier, the default `public` schema is owned by the bootstrap superuser and cannot pass non-superuser ownership/ACL restore checks unless re-owned (or using PostgreSQL 15+). Each `RESTORE` query embeds the normalized `pg_namespace`/`pg_class` ACL inventory (`acls`) and `pg_default_acl` inventory (`default_acls`) alongside `create_db`, `owners`, `acl`, and `no_large_objects` inside one single PostgreSQL statement snapshot and compares `acls` and `default_acls` against the saved preimages (`EXTERNAL_PG_CATALOG_CHANGED` on any drift); once all export and initial sequence batches complete, the exporter connection re-verifies `USAGE`, `SELECT`, and `(schema, name)` inventory parity across `SEQUENCES` for every existing managed database first, and after all final exporter sequence probes finish, the administrator connection re-runs that single-statement `RESTORE` + `acls` + `default_acls` snapshot check per managed database and re-compares the `pg_auth_members` role-membership snapshot against the validated initial role-check preimage both before and after the export/sequence probes (`EXTERNAL_PG_CATALOG_CHANGED` on any drift) before re-verifying the managed database inventory in `pg_database` (including expected absence of any database recorded in `absent_dbs`). Note that superuser-only `FOR ALL TABLES` / `FOR TABLES IN SCHEMA` publications and standalone non-extension `pg_language` (`oid >= 16384`) are refused outright in `RESTORE.owners`, while untrusted extensions (`pg_extension`, such as `postgres_fdw`, which require superuser authority for `CREATE EXTENSION` on a fresh target unless pre-installed, whereas `pg_trgm` used by Mega2 is trusted), user-defined casts (`pg_cast`), transforms (`pg_transform`), and logical replication subscriptions (`pg_subscription`) remain outside the non-superuser restore scope. Furthermore, schema `CREATE` checks inspect the source database; because `pg_dump` emits schema ACLs after `ALTER ... OWNER TO`, restoring into a new empty target database requires pre-granting schema `CREATE` (such as `GRANT CREATE ON SCHEMA public TO <owner>`) on the pre-existing `public` schema when objects in `public` are owned by another non-managed role, whereas populated non-`public` custom schemas (which do not exist in a fresh empty target before `pg_dump` creates them) require both `current_user` and each checked object's owner to hold effective `USAGE` membership in `n.nspowner` (`pg_has_role(current_user, n.nspowner, 'USAGE')` and `pg_has_role(owner, n.nspowner, 'USAGE')`) rather than relying on source-only schema `GRANT` ACLs. Because preflight runs independent per-database read-only (`ROLLBACK`) probes and leaves `REVOKE CONNECT` unexecuted, multi-database export, sequence, and restore checks establish pre-cutover sample-point consistency rather than an atomic cross-database snapshot; live cross-database quiescence and cutover revalidation are enforced by the actual fence in `DL-105`+. Investigate missing privileges, large objects, or snapshot drift on `BACKUP_CONSISTENCY_UNPROVABLE`. Separately on `postgres` before and after the per-database checks, the administrator queries `pg_prepared_xacts WHERE database = ANY($managed_dbs)` — bound to the full managed database list, including any database recorded in `absent_dbs`; a prepared transaction in a managed database yields `EXTERNAL_PG_PREPARED_XACTS_PRESENT`. Confirm the outcome with the transaction coordinator before retrying. Prepared transactions in unrelated database B leave preflight unaffected.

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
- **Bootstrap script:** Set `MEGA2_TRACES_PG_ADMIN_URL` to the target database and `MEGA2_TRACES_PG_APP_ROLE` to the application role, then run `scripts/traces_pg_trgm_bootstrap.sh --check` or `--apply`. `--apply` grants that role `USAGE` on the schema and `EXECUTE` on its functions. It does not grant `CREATE` or ownership. If `pg_trgm` is already in another schema, the script stops with `wrong_namespace` and does not move or drop it. The views database `mega2_hp25_views` is separate: point the admin URL at that database and run the same script. Note that the external export preflight conservatively refuses ANY non-NULL ACL on ANY extension-member object (`pg_depend.deptype = 'e'`, plus internal `deptype = 'i'` for `pg_proc`, including those `EXECUTE` grants added by `--apply`) with `BACKUP_CONSISTENCY_UNPROVABLE` — even if its source owner was changed to `admin` or another non-superuser role `admin` inherits — because `pg_dump` omits `ALTER ... OWNER TO` for extension members and a fresh target `CREATE EXTENSION` recreates them under the target bootstrap owner. Because PostgreSQL materializes default privileges into a non-NULL `proacl` array on the first `GRANT`/`REVOKE` and subsequent `REVOKE` statements keep `proacl` non-NULL, neither revoking the app role nor source-side `ALTER FUNCTION ... OWNER TO` can restore `proacl IS NULL` or prove target ACL replay authority. On an external database where `--apply` already ran as a superuser (materializing `proacl`), note that `DROP EXTENSION pg_trgm` defaults to `RESTRICT` and fails if any dependent objects exist; operators must inventory all dependencies in `pg_depend` first and prepare an explicit recovery plan for every dependent object before running `DROP EXTENSION pg_trgm CASCADE` and recreating `pg_trgm` cleanly in `mega2_extensions` without per-function `GRANT EXECUTE` (schema `USAGE` plus default `proacl IS NULL` suffices, and `Controlled recovery` below rebuilds only the application's own trace fragment GIN index and cannot recover arbitrary unrelated objects removed by a cascading drop).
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
`test.*`, `megaui.*`, `ai.*`, `gateway.*`, `runtime.*`, `database.*`, `feishu.*`, `secrets.*`)
declares its type, default, environment mapping, derivation rule, validator
metadata, `secret` and `persist` flags and an `aliases` list. The global boolean
`deployment.accept_image_drift` is preregistered with the `--accept-image-drift`
CLI spelling so later cards can parse it without touching the schema.
`deployment.accept_image_drift`, `deployment.non_interactive`, `deployment.dry_run`,
`deployment.confirm_wipe`, and `deployment.regenerate_secrets` (accepted only
through the `--regenerate-secrets` CLI flag) are one-shot operational flags
(`persist=false`) and are never reloaded from saved state.

Each scalar carries a `value_states` label: `unset`, `explicit`, `explicit-empty`
or `auto`. Only `explicit` and `explicit-empty` values of `persist=true` keys are
written to the saved state; auto-derived URLs and paths are never frozen into the
saved JSON and are recomputed on every load. `paths.*` covers the shared data root,
the per-service bind directories and `paths.secrets_dir`, which must match the derived
`$DEPLOY_DIR/secrets/$PROJECT` path (any non-matching override is rejected with
`UNSAFE_PATH`, exit `2`, including `--print-config`, `config show`, and `--dry-run`; clear
legacy saved overrides with `--unset paths.secrets_dir`). When `config show`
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
`saved`, `config`, `env`, `secret-file`, `secret-fd`, `cli`, `tui` and
`generated` (assigned when `traces.server_id` is auto-generated on first
enable), and the three CLI/secret inputs share one precedence tier.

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

`paths.secrets_dir` must match the derived `$DEPLOY_DIR/secrets/$PROJECT` path
(any non-matching override fails closed with `UNSAFE_PATH`, exit `2`, including
`--print-config`, `config show`, and `--dry-run`; clear legacy saved overrides with
`--unset paths.secrets_dir`).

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
to `~/.mega2`). `config show` and plain or `--dry-run` `--print-config` read
`<deploy_dir>/deploy-state.json` read-only without modifying disk (never writing
`deploy-state.json`, Compose fragments, or `*.env` files; non-dry `--print-config`
with `--secret-file` / `--secret-fd` only ensures `$DEPLOY_DIR/secrets/$PROJECT/`
exists with mode `0700` while still writing no state file, Compose fragment, or
secret file), while invoking `--unset KEY` without an export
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
before any state probe with `CONFLICTING_ARGUMENT` (exit `2`), as is combining
`--regenerate-secrets` with `--unset` for a setting currently persisted in
`deploy-state.json` (run `--unset` separately first).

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
daemon, except during `--non-interactive --dry-run` (when legacy evidence,
incomplete local state, or omitted default-project auto-detection applies)
or `--regenerate-secrets --dry-run`: plain `--non-interactive --dry-run` on an
already-complete local generation (whether recorded in `.generation.json` or
holding a complete marker-less DL-07-era `.env` set with canonical
`deploy-local.compose.yml`, including installer-written `test-account.json`)
uses the offline fast path with zero Docker calls when the project is
explicitly named via `--set deployment.project_name=<project>` on top-level
`./deploy-local.sh` (where `-p` is not a `./deploy-local.sh` flag) or
`-p <project>` on standalone `secrets_mgr.py`, or unambiguously resolved from
saved `deploy-state.json` (or when only unified `mega2` disk state matching the
requested mode exists)—whereas omitting explicit project selection
(`--set deployment.project_name=<project>` on `./deploy-local.sh` or
`-p <project>` on standalone `secrets_mgr.py`) with no saved project (including
when legacy YAML-named state exists on disk such as `secrets/mega2-linux`)
performs read-only `docker ps -aq` / `docker volume ls` discovery to guard
against legacy/unified project ambiguity before reaching `generation_complete`, and a non-canonical
`deploy-local.compose.yml`, a secret-bearing `gateway.json`, `test-account.json`
without canonical `deploy-local.compose.yml`, legacy credential evidence, or
incomplete local state routes back through legacy probing and runs strictly
read-only `docker volume ls`, `docker ps -aq` / `docker ps -q`, container
`docker inspect`, or `docker exec` checks directly via Python. Separately, `--regenerate-secrets
--dry-run` evaluates checks in stages—running `docker compose config` to
resolve Compose models (unless it exits early with `ROTATION_REQUIRED` on
retained host binds) and checking existing project containers/volumes via
`docker ps -aq` and `docker volume ls` (refused up front during staged checks if present) before any applicable live checks, or
proceeding to read-only live rotation checks as needed—and external
`--regenerate-secrets --dry-run` validates
eligibility and returns before Compose, volume, or container checks—without
mutating containers, volumes, client aliases, or `secrets/`.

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

`compose_gen.py` renders bridge-published overrides using Compose's `ports: !override` YAML tag so modified host mappings (for example `127.0.0.1:25433:5432`) replace the base template sequence cleanly instead of merging alongside default ports (`15433`), while Linux `network_mode: host` services (`mega2`, `megaui-next`, `megaui-collab`) omit `ports:` and update `command` (`--host`/`-p`/`--ssh-port`), `PORT`/`MEGA_COLLAB_PORT`, and `healthcheck.test` instead. Before writing any override or state file, static `(bind_ip, port)` collision checking rejects conflicting active roles (including `0.0.0.0` wildcard overlap) with `PORT_CONFLICT` naming the conflicting option keys, while excluding inactive roles (such as `ports.web`/`ports.collab`/`ports.gateway_web` in `storage-only`, `ports.gateway_*` in `local`, SSH roles when `ssh.enabled=false`, and unconfigured DB/Redis/RustFS bridge ports on macOS). See Section 16 for active host TCP conflict probing, reinstall exemption, and dependent URL recomputation.

## 16. Active host port conflict probing, reinstall exemption, and dependent URL recomputation (DL-83)

Before `docker compose up` (or gateway removal / volume mutations) runs via `main()` (`apply_stack --probe-ports`), `compose_gen.py probe-ports` reconciles `--base-json $TMP_DIR/final.json` (both matching exact normalized `(service, tcp, target, bind_ip, published)` bridge endpoints after expanding port ranges—deriving TCP probing strictly from services and published TCP targets present in the Compose config (excluding schema roles whose owning service is absent from `services` or carries empty `ports: []` / UDP-only entries before overlap checking, validation, probing, and avoidance allocation—matching empty publications in strict/`--auto-avoid` modes while rejecting absent or unpublished schema-active roles with `INVALID_VALUE` under `--apply-avoidance`, and preserving schema-only probing when no Compose config is supplied), preserving exact matches for explicit roles, calibrating non-explicit bridge roles deterministically to the first declared publication per target while deferring cross-role schema validation whenever partial `< 1024` or unpublished roles exist so former default port reuse never causes false `PORT_CONFLICT`, and probing/reserving all extra or alternative publications including retained TCP endpoints down to port `1` and active schema rules such as `ports.rustfs_console` under `local`—and calibrating non-explicit `network_mode: host` services including `mega2`, `megaui-next`, `megaui-collab`, and labeled `nginx` gateway ports/bind address to the Compose `command`/environment/labels while keeping distinct multi-service endpoints separate and treating publications for roles inactive in the selected mode/scope as unmanaged retained endpoints that refuse `--apply-avoidance`, carrying all calibrated roles and recomputed `auto` URLs—including all host-dependent `auto` URLs whenever calibrating `access.bind_ip` changes the effective host, while preserving `explicit` and `explicit-empty` overrides—into `--apply-avoidance` state (and preserving an already-probed implicit `ports.mega2_ssh` at `12222` or `12223` (recorded as explicit) whenever `ports.gateway_ssh` avoidance alone moves across `12222` on a non-overlapping `access.bind_ip`) while verifying every active `(role, bind_ip, port)` round-trip matches its probed or re-probed avoided endpoint and rejecting contradictory explicit selections with `PORT_CONFLICT` and unrepresentable `< 1024` ports, non-loopback internal service bind addresses, or split gateway bind addresses with `INVALID_VALUE` instead of returning a stale default port, bind IP, or URL unless replaced with a `1024..65535` avoidance port) and performs a live IPv4 TCP `bind()` probe on every active host `(bind_ip, host_port)` pair while ignoring inactive schema-only defaults (`storage-only`, `local`, disabled SSH, or unconfigured macOS internal bridge ports). For retained privileged TCP ports (`< min(1024, ip_unprivileged_port_start)`) when invoked by a non-root caller whose unprivileged `bind()` receives `EACCES` (never `EPERM`, never `root`, and never ports `>= 1024`, whereas Docker daemon / OrbStack can publish privileged ports), `probe-ports` requires an affirmative privilege-independent availability/listener check (on Linux, a succeeding `ss` exit `0` or readable `/proc/net/tcp{,6}` scan rather than binary presence alone; on macOS/BSD, `INADDR_ANY` kernel bind probing plus `netstat -an -p tcp` merged with `lsof` so root daemons such as `cupsd` are detected even when non-root `lsof` or `netstat` cannot list them) and project reinstall exemption (`exempt_self` for owned containers, `PORT_IN_USE` with `>= 1024` suggestions for foreign listeners, non-blocking `available` when privilege-independent inspection confirms no conflicting listener, and fail-closed `PORT_EXEMPTION_CHECK_FAILED` if privilege-independent inspection fails or is unavailable), whereas `EPERM` or `EACCES` on unprivileged ports (`>= 1024`) or as `root` always fails closed with `PORT_BIND_PERMISSION_DENIED`. Interactive `assign_ports` / `choose_port` tracks reservations by normalized `(bind_ip, port)` (preserving distinct specific IP bindings while rejecting wildcard overlaps and forwarding original `ip:port` reservations to `dl83_suggest_port`) and shares `compose_gen.py check-port` (`dl83_check_port`) for address-aware and project-aware availability checks BEFORE any bare-port `OUR_PORTS` fallback—even when `lsof`/`ss` return empty output or fail (using process listings for blocker diagnostics), failing closed on `BIND_ADDRESS_UNAVAILABLE` (exit code `3`) and unexpected non-zero probe errors while keeping exit code `4` for deferred strict pre-start verification—and strict pre-up `apply_stack --probe-ports` always enforces final ownership before teardown or volume changes. Probing avoids false positives on kernel `TIME_WAIT`-only ports (using `SO_REUSEADDR` on Linux, and `SO_REUSEADDR` + peer `0.0.0.0`/`127.0.0.1` + listener disambiguation on `EADDRINUSE` on macOS) without ever enabling `SO_REUSEPORT` or `listen()`, and immediately closes every probe socket (both host-network pre-start extraction, bridge target resolution in reconciliation/rendering, `ports_override_model` command rewriting, and reinstall discovery combine container `entrypoint` and `command` into the effective `mega2` argv via the same `mega2` CLI parser for `service http`, `service ssh`, and `service multi <services...>`—peeling recognized init/env wrappers such as `tini`, `dumb-init`, `docker-init`, `catatonit`, and `env` (excluding `env -S` and `--split-string`, including GNU long-option prefix abbreviations such as `--split=`/`--s=`) while keeping host-network `mega2` invocations with unrecognized wrappers (like `/bin/sh -c` or `env -S`), unknown subcommands, absent/`null` `command` with no resolving `entrypoint` (inherited image default), or `volumes`/`configs`/`secrets`/`tmpfs`/`volumes_from` mounts covering or replacing the resolved executable, wrapper binary, or inherited `/usr/local/bin/mega2` entrypoint fail-closed—still probing retained active schema roles so proven conflicts on known endpoints surface as `PORT_IN_USE`, and rejecting with keyed `INVALID_CONFIG` (`compose.mega2`) before reporting `ok=True` (without executing wrapper text or granting reinstall exemptions, while bridge `mega2` and no-Compose schema-only calls remain unaffected)—resolving Clap defaults such as `127.0.0.1:8000` for HTTP and `127.0.0.1:2222` for SSH when `--host`/`-p`/`--port`/`--ssh-port` are omitted, activating HTTP/SSH strictly from the selected service subcommand or positional service list so an unused `--ssh-port` on HTTP-only `service multi http` neither falsely blocks startup nor falsely claims reinstall ownership, excluding unselected schema roles when a host-network `mega2` command explicitly selects a subset such as standalone `service ssh` or HTTP-only `service http`/`service multi http` with `ssh.enabled=true`, preserving `entrypoint` boundaries across `ports_override_model` command rewrites, and rejecting unrepresentable absent roles or unrewritable `entrypoint` splits with `INVALID_VALUE` before `--apply-avoidance` returns; likewise, host-network `nginx` resolves its effective root configuration file, relative `include` prefix (`dirname(root_conf)`), and last `-g` global directive from container `entrypoint`/`command` (peeling recognized init/env wrappers and `/docker-entrypoint.sh`, supporting `nginx`/`nginx-debug` with last-wins `-c`/`-p`/`-g` and `-e`, ignoring an inactive default `/etc/nginx/nginx.conf` when `-c` selects another root, and rejecting entrypoint-only overrides without a resolved command, unsupported binaries/wrappers/flags, or unresolved `-c` targets with `INVALID_CONFIG` `compose.nginx` before mutation) and always reconciles supported mounted configs (that effective root config resolved across declared file, `configs`, and directory container mounts honoring Docker longest-prefix bind-mount precedence—following an explicit root's `include` graph exclusively via bounded, symlink-safe `include` resolution matching `glob(3)` components (including directory wildcard components across mixed directory and file mounts, while preserving longest-mount precedence) without crossing `/` or matching leading `.` unless specified, rejecting matched symlinks, directory walks exceeding the bounded depth limit, directory mounts that shadow `/etc/nginx/nginx.conf` without a readable root config, or non-bind/opaque mounts (such as named volumes, `tmpfs`, `secrets`, `volumes_from`, or inline/external `configs` without a local `file` path) that shadow an active config or `include` path with `INVALID_CONFIG` `compose.nginx`, and falling back to `/etc/nginx/conf.d/*.conf` only when the image root is inherited, while ignoring standard non-listener built-ins such as `/etc/nginx/mime.types` only when uncovered by any declared container mount; resolving an `http { server { ... } }` block that has no explicit `listen` directive directly or via nested `include` to its startup-identity default wildcard TCP listener `0.0.0.0:80` for root/omitted Compose `user` (including zero-padded UID `0` such as `00`) or `0.0.0.0:8000` for positive ASCII numeric UIDs while rejecting ambiguous named startup users with `INVALID_CONFIG` `compose.nginx` and never adding implicit listeners to `stream` blocks or `server` blocks with any explicit `listen`, supporting `include` directives across `http`/`stream`/`mail`/`server` contexts, and collapsing same-protocol/address-family wildcard and specific-address `listen` entries onto the single `0.0.0.0:<port>` socket unless socket-level options such as `bind` or `backlog=` require a separate bind while keeping `[::]:port ipv6only=off` distinct from IPv4 `listen` entries) alongside any `ai.gitmega.*` labels and active schema gateway roles by normalized `(bind_ip, port)` so matching endpoints count once, extra retained `listen` ports are probed under distinct `compose.nginx.port.<port>` keys, and cross-protocol, explicit-bind, or cross-service bind-address contradictions fail closed with `PORT_CONFLICT`—parsing complete Nginx directives across newlines, quotes, escapes, and `#` comments in `server` or top-level context, ignoring non-TCP (`udp`, `quic`, `unix:`) and IPv6-only listeners while counting dual-stack `[::]:port ipv6only=off` and IPv4-mapped `[::ffff:ipv4]:port ipv6only=off` (normalized to that exact IPv4 address), accepting dotted-quad IPv4 (`ip:port` or bare `ip` defaulting to `80`), `*:port`, port-only, and `< 64`-port ranges, and rejecting hostnames, `$` variables, bare `*`, non-standard/shorthand IPv4, IPv4-mapped IPv6 without `ipv6only=off`, `>= 64`-port ranges, unresolved listener-bearing `include` directives, or malformed TCP `listen` directives with `INVALID_CONFIG` (`compose.nginx`) before mutation—also rejecting with `INVALID_CONFIG` (`compose.nginx`) any host-network `nginx` (even when `ai.gitmega.*-port` labels are set) whose inherited root or active `include` glob still leaves the image's unmounted `/etc/nginx/conf.d/default.conf` reachable instead of mounting/overriding `default.conf`, `/etc/nginx/conf.d`, or a root/include set excluding it, or whose default `/docker-entrypoint.sh` (honoring `env -i`/`-`/`--ignore-environment`, `-u`/`--unset`, `-C`/`--chdir`, and `NAME=VALUE` wrapper assignments) mounts `${NGINX_ENVSUBST_TEMPLATE_DIR:-/etc/nginx/templates}` while `${NGINX_ENVSUBST_OUTPUT_DIR:-/etc/nginx/conf.d}` is not covered read-only, or mounts `/docker-entrypoint.d` (directly, as a child, `tmpfs`/non-bind, or via an ancestor mount) or overrides `/docker-entrypoint.sh` (whereas a direct `nginx`/`nginx-debug` entrypoint bypasses startup hooks and is accepted), while omitting raw command/entrypoint argv text from `compose.mega2` and `compose.nginx` error diagnostics—and, when the effective mounted configuration is completely resolved (with no unmounted envsubst templates), excluding unclaimed non-explicit `ports.gateway_*` defaults from probing while refusing `--apply-avoidance` with `INVALID_VALUE` and still probing explicit gateway roles—while sharing resolved mounted/`include` endpoints cleanly and failing closed without fabricating exemptions during reinstall discovery):

- **External listener blocking & auto-avoidance**: If an active `(bind_ip, port)` is held by a live listener and is not exempted, strict `probe-ports` and `probe-ports --auto-avoid` fail closed with exit code `2` and structured JSON `PORT_IN_USE` identifying every conflicting key (and attaching `suggestions` under `--auto-avoid`), while `--auto-avoid --apply-avoidance` resolves schema-managed conflicts and returns exit code `0`. `compose_gen.py suggest-port` (used by wizard conflict prompts via `dl83_suggest_port`) finds free TCP ports on that `bind_ip` while respecting reserved active bindings (including `0.0.0.0` wildcard overlap). Unassignable bind addresses fail closed immediately with `BIND_ADDRESS_UNAVAILABLE`. Services scaled to zero replicas (`scale: 0` / `deploy.replicas: 0`) are excluded from both port probing and mode/network inference, whereas services with more than one replica sharing a fixed host endpoint (bridge or `network_mode: host`) fail closed with `PORT_CONFLICT`. Host-network `megaui-next`/`website-next` and `megaui-collab` services resolve `env` wrapper mutations (`-i`/`-`/`--ignore-environment`, `-u`/`--unset`, `-C`/`--chdir`, `NAME=VALUE`) onto their effective container environment only when launched with supported service-specific invocations (`node`/`nodejs` with `server.js` or `apps/web/server.js`, `next start` (which ignores `HOSTNAME`, always binds wildcard `0.0.0.0`, and fails closed with `INVALID_CONFIG` unless a non-empty `PORT` is explicitly set), `megaui-collab`/`collab`, or `docker-entrypoint.sh pnpm --filter @megaui/collab-server start`) inside supported working directories (`/app`, `/app/apps/web`, `/app/apps/collab-server`) whose runtime entry scripts, packages, and interpreter binaries are not shadowed/replaced by Compose `configs`, `volumes`, `volumes_from`, `secrets`, `tmpfs`, or container mounts (and where neither Compose `environment` nor an `env` wrapper leaves the required port variable blank or unsets it, nor cross-binds `PORT` via `env` on `megaui-collab` without `MEGA_COLLAB_PORT`), unconditionally resolving and enforcing recognized image default endpoints (`0.0.0.0:7001` for web, `0.0.0.0:7002` from the collab image `ENV`, falling back to `127.0.0.1` when `MEGA_COLLAB_BIND` is explicitly blank or unset via `env -i`/`-u`) when listener environment variables are omitted so pre-start probing and reinstall discovery reject held defaults (`PORT_IN_USE`) and contradictory explicit `--set` ports (`PORT_CONFLICT`), drop host listener probing and schema defaults for recognized non-listening jobs (`node -v`/`--version`/`-h`/`--help`, `megaui-collab`/`collab` version/help flags, `true`/`false`, and safe `prisma`/`drizzle-kit` maintenance subcommands such as `migrate`/`generate`/`db push`, while refusing `studio`/`dev`), reject custom, ambiguous, shadowed, or `env -S` overrides (and blank/unset port values, non-standard `working_dir`/`-C` contexts, or unsupported `NODE_OPTIONS` listener/preload/env-file flags such as `--inspect*`, `--debug*`, `-r`/`--require`, `--import`, `--loader`, `--experimental-loader`, `--env-file*`, or malformed quoting) with `INVALID_CONFIG` (`compose.<service>`) without leaking argv text and without granting reinstall exemptions, and refuse `--apply-avoidance` with `INVALID_VALUE` when an `env` wrapper overrides listener environment variables away from the avoided port. Interactive port selection and override generation likewise treat host-network `web`/`collab` ports fixed by an `env` command wrapper (`PORT` / `MEGA_COLLAB_PORT`) as non-reassignable (failing closed if changed or unavailable), while bind-only wrappers (`HOSTNAME` / `MEGA_COLLAB_BIND`) still allow port avoidance. Interactive port selection (`assign_ports`) and `validate-ports` also exclude non-`mega2` zero-replica and unpublished bridge roles (omitted `ports`, `ports: []`, or UDP-only entries) so they neither reserve host ports nor trigger false `PORT_CONFLICT` errors, while an unpublished bridge `mega2` or host-network SSH-only `mega2` (`service ssh` / `service multi ssh`, or unrewritable SSH-only entrypoints) fails closed pre-start naming `ports.mega2_http` when `ssh.enabled=false` (or when the entrypoint cannot be rewritten) and reserves/publishes its preset or target HTTP port when rewritable under `ssh.enabled=true` (matching `build-override` to `service multi http ssh`), and `apply_stack` omits post-up health checks and displayed URLs for inactive optional `web`/`collab` roles in `megaui` (`ports: []`, UDP-only, or zero replicas) while failing closed pre-mutation naming `ports.web` or `ports.collab` whenever required by `access.scope=external` or test-account provisioning, and both fail closed with the canonical option key (`ports.*`) when a fixed wrapper port or invalid/unavailable bind address conflicts. Active host-network `website-db-init` (excluded when `scale: 0` / `replicas: 0`) is admitted only for its unshadowed shipped database-bootstrap/migration script, omitted image default, or recognized non-listening maintenance commands in supported working directories, rejecting overridden or custom commands (and any unrecognized active `network_mode: host` service, or any active service joining an unresolved `network_mode: container:...` or `service:...` namespace regardless of whether another local host-mode service exists) with `INVALID_CONFIG` (`compose.<service>`) before startup or mutation without leaking raw argv text—while recognized managed services joining an active host-network service via `network_mode: service:<host_service>` are accepted and probed/rendered as host-network listeners.
- **Self-owned active reinstall exemption**: During an in-place reinstall or upgrade (`RECREATE=1`, `--exempt-project <project>`), `discover_project_active_ports()` inspects non-restarting, non-dead running containers belonging to that exact `com.docker.compose.project` (excluding stopped/restarting containers, `com.docker.compose.oneoff=true`, mismatched `com.mega2.authority_root`, UDP-only ports, and foreign projects) across both Docker bridge `NetworkSettings.Ports` (requiring affirmative runtime IPv4 publication evidence with explicit non-empty IPv4 `HostIp` strings—never defaulting missing, null, empty, or non-string `HostIp` values to `0.0.0.0`—and never crediting IPv6 `::` entries or `HostConfig.PortBindings` alone) and Linux `network_mode: host` listeners (`mega2` via the shared `service http`/`ssh`/`multi` CLI parser combining `Entrypoint` and `Cmd`/`command` identically to pre-start extraction and peeling recognized init/env wrappers such as `tini`, `dumb-init`, `docker-init`, `catatonit`, and `env` (excluding `env -S` and `--split-string`, including GNU long-option prefix abbreviations) so custom init-wrapped `images.mega2` containers retain reinstall exemption and split invocations match, omitted flags resolve Clap defaults `127.0.0.1:8000`/`2222`, unused `--ssh-port` on `service multi http` never claims SSH ownership, and unrecognized shell/script wrappers fail closed without granting exemptions, `megaui-next`, `megaui-collab`, and bounded safely opened mounted/`include` `nginx` configs resolved from the same `entrypoint`/`command` root, last `-g` directive, implicit `http` `server` default, and same-protocol wildcard socket normalization, failing closed without fabricating exemptions when wrapper/flag selection or startup user identity is uncertain, `-c` targets are unmounted, depth bounds trigger, or shadowing non-bind mounts hide content). Host-network exemptions require `State.Pid > 0` and affirmative ownership proof across merged `lsof`, `ss -H -ltnpe`, and `/proc/net/tcp{,6}` records (so partial `lsof` visibility on another address never hides a socket): when listener PIDs are visible, every overlapping `LISTEN` socket must descend from `State.Pid` (failing closed with `PORT_IN_USE` on any foreign or mixed-PID set); when PIDs are hidden from an unprivileged `docker`-group installer, `ss -H -ltnpe` / `/proc/net/tcp{,6}` must match a UID in the container PID subtree AND prove container-namespace socket inode ownership via `docker exec` (running as the container default user first so single non-root images like `megaui-next` uid `1001` succeed directly, then retrying `--privileged -u 0` when multi-UID `fd` reads require privilege, and distinguishing proven absence `PORT_IN_USE` from unreadable or unavailable verification `PORT_EXEMPTION_CHECK_FAILED`). Narrowing `0.0.0.0 -> 127.0.0.1` is exempted, whereas widening `127.0.0.1 -> 0.0.0.0` or switching onto an externally held port is still blocked. Docker/inspect failures fail closed with `PORT_EXEMPTION_CHECK_FAILED`.
- **Selective dependent `auto` URL recomputation**: Whenever port mappings change (`options_schema.recompute_port_dependent_urls` / `apply_port_updates` / `compose_gen.py recompute-urls`), only `auto` (`value_states == "auto"` or `"unset"`) derived URLs tied to the changed port (`mega2.public_url`, `megaui.app_url`, `megaui.auth_url`, `megaui.trusted_origins`, `megaui.collab_url`, `megaui.collab_public_url`, `mega2.object_storage_url`, `gateway.*_url`) are recomputed—for example keeping macOS `local` `mega2.object_storage_url` pinned to `.orb.local:9000`—while every `explicit` / `explicit-empty` override and all unrelated fields remain untouched. Invalid or lower-precedence updates fail atomically without mutating state. Likewise, `app.py build-override` rewrites only exact automatic loopback URLs per key (`http://`/`ws://` origin, comma-separated origin lists including `BETTER_AUTH_TRUSTED_ORIGINS` and `MEGA_OAUTH__ALLOWED_CORS_ORIGINS`, single-segment `S3_PUBLIC_URL`, and loopback `postgres`/`postgresql`/`redis` authorities whose path and query text are preserved while updating the port) while leaving explicit custom hosts, fragments, non-matching schemes, and custom origin paths/queries unchanged.

## 17. Images and restart policy (DL-26)

Nine canonical image keys are maintained in sync with the four root Compose files (extracted and drift-checked against those templates at build/test time and embedded for standalone `deploy-local.sh` execution): `images.mega2`, `images.postgres`, `images.redis`, `images.rustfs`, `images.rustfs_init`, `images.megaui_next`, `images.megaui_collab`, `images.website_db_init`, and `images.nginx`. Digests and registry hosts are preserved until an operator sets `images.tag`.

A non-empty explicit `images.tag` must satisfy the OCI tag grammar (`[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}`), rewrites the tag of **every** rendered service reference (including third-party images such as `postgres`, `redis`, `rustfs`, `rustfs-init`, and `nginx`), preserves any private registry `host:port` and repository prefix, and drops a trailing `@sha256` digest. Use `images.tag` when mirroring/tagging all rendered services under one uniform tag, or set individual `images.<service>` keys otherwise. `images.pull_policy` accepts `always`, `missing`, or `never`; every rendered service—including the active HTTPS gateway `nginx` under `access.scope=external` (with or without SSH)—receives that policy and the resolved image, and startup/ancillary Compose pulls use the same validated effective policy.

Worked private-registry prefix + `images.tag` example (`images.mega2` = `registry.example:5000/team/mega2:latest` and `images.tag` = `rc1` render `registry.example:5000/team/mega2:rc1`):

```bash
./deploy-local.sh \
  --set images.mega2=registry.example:5000/team/mega2:latest \
  --set images.tag=rc1 \
  --set images.pull_policy=never \
  --set runtime.restart_policy=on-failure \
  --print-config
```

`--print-config` emits a flat-key document with `paths`, `provenance`, `value_states`, and `values` (excerpt):

```json
{
  "provenance": {
    "images.mega2": "cli",
    "images.pull_policy": "cli",
    "images.tag": "cli",
    "runtime.restart_policy": "cli"
  },
  "value_states": {
    "images.mega2": "explicit",
    "images.pull_policy": "explicit",
    "images.tag": "explicit",
    "runtime.restart_policy": "explicit"
  },
  "values": {
    "images.mega2": "registry.example:5000/team/mega2:latest",
    "images.pull_policy": "never",
    "images.tag": "rc1",
    "runtime.restart_policy": "on-failure"
  }
}
```

`runtime.restart_policy` accepts `no`, `on-failure`, `always`, or `unless-stopped` (default `unless-stopped`) on long-running services, including `rustfs-init` and active `nginx`. `website-db-init` always stays `restart: "no"`. `storage-only` output omits `megaui-next`, `megaui-collab`, and `website-db-init`, and `access.scope=local` omits `nginx`.

Legacy key overlap: `images.megaui`, `images.megaui_db_init`, and `images.gateway` are deprecated aliases normalized to `images.megaui_next`, `images.website_db_init`, and `images.nginx` (including when reading saved `deploy-state.json`), while `images.restart_policy` remains a nullable legacy fallback applied only when `runtime.restart_policy` is not set at equal or higher precedence. Invalid OCI tags, control characters (including in environment variables before trimming), or missing state keys are rejected before any file is written, and the four root Compose files remain unmodified.

`--print-config` prints resolved values and never writes `deploy-state.json`, Compose fragments, or `*.env` secret files; plain and `--dry-run` `--print-config` stay strictly read-only, while non-dry `--print-config` combined with `--secret-file` / `--secret-fd` only ensures `$DEPLOY_DIR/secrets/$PROJECT/` exists with mode `0700` (without persisting `deploy-state.json` or Compose files). Wizard `apply_stack` is the render boundary that writes `dlwb-override.yml` from saved `deploy-state.json`, `MEGA2_CONFIG`, `MEGA2_DEPLOY_PULL_POLICY`, and wizard selections. A public `--set` invocation without entering the wizard does not itself render that override.

When `apply_stack` publishes a downloaded base Compose file into `$STATE_DIR` (or reads a base Compose file residing in `$STATE_DIR` or alongside an existing lock file), concurrent processes coordinate on a sibling `0600` non-symlink lock file `.dl26-compose-<sha16>.lock` (named from the first 16 hex digits of the SHA-256 of the base filename—case-folded on case-insensitive filesystems such as macOS APFS, detected via Darwin `_PC_CASE_SENSITIVE` `pathconf` with zero-write alias fallback, so case-variant aliases and initially absent or renamed targets share one lock—in its canonical case-preserving parent directory; `--dry-run` and `--print-config` never create this lock file). Writers hold an exclusive `flock` across snapshot, marker-guarded atomic base publication, override publishing, and startup Compose reads (keeping publication tied to the destination regular file without following symlinks), while concurrent readers hold a shared `flock`; non-blocking contention fails closed without modifying overrides, containers, or volumes (`Shared base Compose file is locked by another installation: ...` / `Shared base Compose file is locked by another writer: ...`). For symlinked or case-variant base Compose inputs, readers resolve the canonical regular target file first (including on-disk directory and filename case via `F_GETPATH` or directory-entry matching when present, failing closed if resolution fails) for canonical `$STATE_DIR` classification and `.dl26-compose-<sha16>.lock` selection, revalidate the symlink binding and target identity under that shared lock, and read the validated regular target while preserving `--project-directory`. In addition, `load_rendered_config` verifies the base Compose file's `dev:ino:size:sha256` identity (resolving symlinks to their target regular file, or `ABSENT`) before and after preview reads—taking a shared `.dl26-compose-<sha16>.lock` on the resolved target when reading a managed `$STATE_DIR` base or when a sibling lock exists (never creating locks during `--dry-run` / `--print-config`)—to bind the wizard's cached `config.json` preview snapshot, and `apply_stack` re-verifies that link binding and target identity under the active locks (the sibling `.dl26-compose-<sha16>.lock` when managed/present, plus the installation lock) before consuming cached inputs or reading the validated regular target, failing closed on drift (`Base Compose file changed during preview: ...` / `Base Compose file changed after preview: ... Run a fresh preview before applying.`) rather than silently overwriting a newer shared base.

## 18. Traces server identity and Cedar policy switches (DL-08)

`options_schema.py` registers the Traces and Cedar switches consumed by the
installer and by `compose_gen.py`:

| Option | Type | Default | Notes |
| --- | --- | --- | --- |
| `traces.enabled` | boolean | `false` | Enables the Traces archive service. |
| `traces.server_id` | string | generated | Canonical non-nil UUID; generated on first enable and persisted. |
| `traces.scope` | string | unset | Optional non-empty scope label injected as `MEGA_TRACES__SCOPE`. |
| `cedar.enforcement` | enum | `off` (`enforce` in external `megaui`) | `off`, `shadow` or `enforce`; anything but `off` requires `megaui` mode and `monorepo.push_policy=review`. With `megaui` + `access.scope=external` (local PostgreSQL), defaults to and requires `enforce` (explicit `off`/`shadow` is refused with `CEDAR_POLICY_CONFLICT`). |
| `cedar.policy_path` | path | unset | Optional host Cedar policy file; when set while enforcement is not `off` (or `--non-interactive`), must exist as a readable regular file. The installer checks that file locally and does not mount it. `mega2` reads `/.mega_cedar.json` and does not load `/run/mega2/cedar-policy.cedar`. |
| `monorepo.push_policy` | enum | mode-aware (`review` / `trunk`) | `trunk` or `review`; defaults to `review` in `megaui` and is fixed to `trunk` in `storage-only` (`review` is refused because `/etc/mega2/config.toml` sets `git.push_auth = "none"`). |

A mutating `./deploy-local.sh --set traces.enabled=true` (or `--set=traces.enabled=true`)
generates a non-nil version 4 UUID, marks it explicit (`provenance: "generated"`),
and commits it once post-validation under the shared `deploy-state.json.lock`
(`locked_saved_state`) in the resolved `deployment.deploy_dir` so a later command
reuses the same `traces.server_id` without cross-directory contamination.
Commits also maintain a sibling `0600` generation counter file `.dl08-traces-gen`
alongside `deploy-state.json` for lock-coordinated rollback verification
(omitted when no Traces state is committed).
Concurrent first-enable callers adopt the winner, and concurrent scope-only
updates preserve the newer locked `traces.server_id` by merging only intentional
edits into the locked snapshot. `derive_values`, `state-from-env` (used by wizard
seeding before confirmation), `--print-config`, `config show`, and `--dry-run`
stay pure/read-only and do not create `deploy-state.json.lock` or write
`deploy-state.json` (so any previewed `generated` `traces.server_id` is ephemeral
until a mutating save persists it). Only `traces.enabled`, `traces.server_id`, and
`traces.scope` auto-persist on mutating CLI invocations; `--set cedar.*` and
`--set monorepo.push_policy=...` follow standard non-persisting CLI `--set`
semantics (validating and printing via `--print-config` / `--dry-run` without
auto-saving `deploy-state.json`). In the interactive wizard (`apply_stack`),
`commit-traces-identity` resolves and commits the Traces identity under
`deploy-state.json.lock` after confirmation and before publishing
`dlwb-override.yml` (skipping `deploy-state.json` and `.dl08-traces-gen`
creation when Traces is disabled and no Traces keys are persisted; subsequent
`dl08-state-check` / publication checks still create the `0600`
`deploy-state.json.lock` file for publication serialization even when disabled
and empty, while `deploy-state.json` remains absent and the `.lock` file is
unlinked on lock release when `deploy-state.json` does not exist), re-rendering
the override if a concurrent writer committed a different UUID and keeping
`dl07` rollback armed until both `deploy-state.json` and `dlwb-override.yml`
agree.

An invalid UUID for `traces.server_id` is rejected before any state is written
with `INVALID_TRACES_SERVER_ID`, and an explicitly supplied empty or null
`traces.server_id` (`--set 'traces.server_id='` or JSON `null`) is rejected with
`TRACES_SERVER_ID_REQUIRED` regardless of `traces.enabled` (omitted values
continue to generate on enable; `--unset traces.server_id` removes a saved
ID when Traces is disabled and rotates it to a new generated UUID when Traces
is enabled). Whitespace-only `traces.scope` values are rejected before
write with `INVALID_VALUE`, and `$` characters in `traces.scope` are
escaped to `$$` at the Compose YAML output boundary. When
`traces.enabled` is true, `compose_gen.py` injects `MEGA_TRACES__ENABLED`,
`MEGA_TRACES__SERVER_ID` and optional `MEGA_TRACES__SCOPE` into `mega2` only
(across both full and `images_only` override renders). When `cedar.enforcement`
is `shadow` or `enforce`, `compose_gen.py` injects `MEGA_CEDAR__ENFORCEMENT` and
`MEGA_MONOREPO__PUSH_POLICY=review` into `mega2` (requiring
`monorepo.push_policy=review` and `deployment.mode=megaui`, otherwise refusing
before any write with `CEDAR_POLICY_CONFLICT`). Because the `storage-only`
templates use `/etc/mega2/config.toml` (which sets `git.push_auth = "none"`),
`storage-only` with `monorepo.push_policy=review` or active Cedar (`shadow` /
`enforce`) is refused at the schema layer with `CEDAR_POLICY_CONFLICT` to match
`validate.rs` (`git.push_auth="none" requires monorepo.push_policy="trunk"`).
Conversely, switching `megaui` to `monorepo.push_policy=trunk` requires pairing
an explicit `git.push_auth` (`DL-44`). When `deployment.mode=megaui` and `access.scope=external` (with local PostgreSQL),
`cedar.enforcement` defaults to `enforce` instead of downgrading the gateway's
`enforce` setting, and any explicit `cedar.enforcement` other than `enforce`
is rejected during derivation with `CEDAR_POLICY_CONFLICT`; `compose_gen.py`
never emits `shadow` or `off` for external `megaui` (across both full and
`images_only` renders), and `dl08_cedar_install_guard` requires merged
`MEGA_CEDAR__ENFORCEMENT=enforce` before publication (while keeping
`access.scope=local` `shadow` support intact). When `database.mode=external`, explicitly
enabling any DL-08 feature (`traces.enabled=true`, `cedar.enforcement` other
than `off`, or explicit `monorepo.push_policy=trunk`)
fails closed before any state mutation or UUID generation with
`UNSUPPORTED_EXTERNAL_OVERRIDE` (default-off external PostgreSQL installs remain
supported). `mega2` reads its Cedar policy from
`/.mega_cedar.json` in the repository and does not accept
`MEGA_CEDAR__POLICY_PATH`, so `compose_gen.py` never injects
`MEGA_CEDAR__POLICY_PATH`. When an operator explicitly sets a non-empty
`cedar.policy_path` while `cedar.enforcement` is not `off` or under `--non-interactive`,
`options_schema.py` fails closed with `CEDAR_POLICY_FILE_MISSING` if it is not an
existing readable regular file (and under `--non-interactive`, a later
`--set deployment.non_interactive=false` cannot skip the check). Symlinks (including
symlinked parent directories) are refused for `cedar.policy_path` with `UNSAFE_PATH`
(`key: "cedar.policy_path"`). `compose_gen.py` does not bind-mount that host file,
and `mega2` does not load `/run/mega2/cedar-policy.cedar`. Disabled switches
inject nothing into any container environment, with two deliberate `mega2`-only
exceptions: external-access `megaui` with local PostgreSQL pins
`MEGA_CEDAR__ENFORCEMENT="enforce"` and `MEGA_MONOREPO__PUSH_POLICY="review"` on
`mega2` to match the base gateway contract, and an explicitly set
`monorepo.push_policy` injects `MEGA_MONOREPO__PUSH_POLICY` into `mega2` even
when Traces and Cedar are off. The install guard
`dl08_cedar_install_guard` merges base and override Compose environments before
publication (supporting block map, inline YAML map, list syntax, and rendered
`final.json`), resolves Compose variable substitutions (`${VAR:-default}`,
`${VAR-default}`, `${VAR:+alt}`, `${VAR:?err}`, `$VAR` while keeping `$$`
escaped) before inspecting every `MEGA_CEDAR__ENFORCEMENT` entry across
services (rejecting empty `""` or invalid values), requires
`MEGA_CEDAR__ENFORCEMENT=enforce` when `MODE=megaui`
and `ACCESS=external`, rejects `MEGA_MONOREPO__PUSH_POLICY=review`
paired with `MEGA_GIT__PUSH_AUTH=none`, `MEGA_GIT__PUSH_AUTH=token`, or a `storage-only` base
(`GIT_PUSH_AUTH_CONFLICT`), rejects effective `MEGA_GIT__PUSH_AUTH` (`token` or `none`, including
`storage-only`'s implicit `none`) paired with `MEGA_GIT__SSH_RECEIVE_PACK=true`
(`GIT_PUSH_AUTH_CONFLICT`), rejects effective `MEGA_GIT__PUSH_AUTH=none` (including `storage-only`'s implicit
`none`) paired with `MEGA_GIT__ANONYMOUS_ACCESS=false` in merged post-override
checks with `GIT_PUSH_AUTH_CONFLICT` (requiring `--set git.anonymous_access=true`
to override a private Compose `MEGA_GIT__ANONYMOUS_ACCESS: "false"`), rejects
trunk mode (or `storage-only` with empty `MEGA_MONOREPO__PUSH_POLICY`) paired
with `MEGA_GIT__PUSH_AUTH=token` without provisioned `[[git.push_tokens]]`
(from `MEGA_GIT__PUSH_TOKENS*`, a verified `MEGA_PROFILE=gateway` bind mount
such as `/etc/mega2/config.gateway.toml` in external `storage-only`, or a
verified bind-mounted custom `MEGA_CONFIG` regular file; an explicit empty or
invalid `MEGA_GIT__PUSH_TOKENS*` always takes precedence and fails) with `GIT_PUSH_AUTH_CONFLICT`,
rejects disabled OCI (`MEGA_OCI__ENABLED` empty or `"false"`/`"0"`/`"no"`/`"off"`)
paired with `MEGA_OCI__ACCEPT_USER_TOKENS=true` with `OCI_FLAG_CONFLICT`
(requiring `--set oci.accept_user_tokens=false` or enabling OCI), verifies
`services.mega2`'s `MEGA_MONOREPO__PUSH_POLICY=review` without cross-service
leakage when active, allows `cedar.policy_path` to be omitted, and when a state
policy path is present, verifies that the host file exists as a readable regular
file. A leftover Compose override that still names
`/run/mega2/cedar-policy.cedar` is decoded from `$$` to `$` and checked the
same way; that mount is not loaded by `mega2`. Active Cedar in a custom Compose
requires an explicit `MEGA_MONOREPO__PUSH_POLICY: review`.

```bash
./deploy-local.sh --set traces.enabled=true
./deploy-local.sh --set=traces.enabled=true --print-config
./deploy-local.sh --set cedar.enforcement=shadow --print-config
# Requires an existing readable /etc/mega2/team.cedar (file must exist):
./deploy-local.sh --mode megaui --set cedar.enforcement=shadow \
  --set monorepo.push_policy=review --set cedar.policy_path=/etc/mega2/team.cedar --print-config
```

## 20. OCI, artifact and Git write-policy switches (DL-44)

`options_schema.py` registers every write-policy switch with strong typing, and
`compose_gen.py` renders the resolved decisions into the `mega2` service:

| Option | Type | Default | Rendered variable |
| --- | --- | --- | --- |
| `oci.enabled` | boolean | `true` | `MEGA_OCI__ENABLED` (`"true"` or `"false"` in full renders; in the images-only DLWB override only when explicitly set so unset defaults preserve private Compose values) |
| `oci.accept_user_tokens` | boolean | `false` | `MEGA_OCI__ACCEPT_USER_TOKENS` (in full renders when OCI is enabled, or whenever explicitly set—even when `oci.enabled=false`, where explicit `false` is emitted to clear an inherited `true` while omission preserves the inherited value) |
| `oci.max_upload_chunk_bytes` | size | `1073741824` | `MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES` in bytes (when OCI is enabled: always in full renders, or in the images-only DLWB override only when explicitly set) |
| `artifacts.enabled` | boolean | `true` | `MEGA_ARTIFACTS__ENABLED` (canonical key; legacy `features.artifacts_enabled` reconciles into it; always in full renders, or in the images-only DLWB override only when explicitly set) |
| `git.push_auth` | enum `token`/`none` | `none` (`storage-only` local) / `token` (`storage-only` `external`) / omitted (`megaui` review) | `MEGA_GIT__PUSH_AUTH` (local trunk when explicitly set, and omitted under `external` gateway and `review` morphology) |
| `git.anonymous_access` | boolean | `true` (`local`) / `false` (`external`) | `MEGA_GIT__ANONYMOUS_ACCESS` (local scope in full renders, or in the images-only DLWB override when explicitly set; omitted under `external` gateway so `gateway.json` `"false"` applies) |

`oci.max_upload_chunk_bytes` accepts byte counts or fractional/unit-suffixed
forms such as `1.5G`, `1GB`, and `1GiB`—all interpreted as case-insensitive
binary multiples (`K` = `KB` = `KiB` = `1024`, `M` = `MB` = `MiB` = `1024²`,
`G` = `GB` = `GiB` = `1024³`, `T` = `TB` = `TiB` = `1024⁴`)—within `1 MiB` (`1048576`
bytes) through `64 GiB` (`68719476736` bytes) inclusive, so `1G` resolves to
`1073741824` and `64G` is accepted while `65G` or `1T` exceeds the `64 GiB`
bound and raises `INVALID_VALUE`. The legacy
`oci.max_layer_size` spelling and the `MEGA2_OCI_MAX_LAYER_SIZE` environment
alias normalize to `oci.max_upload_chunk_bytes`. An illegal unit such as `1Q`
is refused with `INVALID_VALUE` before any state file or deployment directory
is modified, including in `--non-interactive` mode and mutating invocations
(`wipe` without `--confirm-wipe`/`--yes` still reports
`WIPE_CONFIRMATION_REQUIRED` first).
`MEGA_OCI__ENABLED` is explicitly emitted as `"false"` when `oci.enabled=false`
(overriding the root Compose `"true"` default) while omitting
`MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES`; explicit `oci.accept_user_tokens=false` is
still emitted as `"false"` even when `oci.enabled=false` so it clears any
inherited `"true"` in a private Compose file, whereas omitting
`oci.accept_user_tokens` preserves the inherited value (and any remaining
`"true"` triggers `OCI_FLAG_CONFLICT` in the pre-publication merged guard). Only canonical `artifacts.enabled` is persisted to
`deploy-state.json` (never mirroring `features.artifacts_enabled` as explicit
persisted state), and `--unset` on either key resets cleanly to `true`.

Effective morphology defaults to `review` in `megaui` and `trunk` in
`storage-only`; `storage-only` with `monorepo.push_policy=review` is refused
with `CEDAR_POLICY_CONFLICT` (aligned with §18, because `/etc/mega2/config.toml`
sets `git.push_auth = "none"`). Switching `megaui` to `monorepo.push_policy=trunk`
requires both an explicit `git.push_auth` and `ssh.enabled=false` (otherwise
`GIT_PUSH_AUTH_CONFLICT`); when `git.push_auth` is active (`"token"` or `"none"`),
`compose_gen.py` emits `MEGA_GIT__SSH_RECEIVE_PACK: "false"` to satisfy
`validate.rs` (`git.push_auth` requires `ssh_receive_pack=false`). Full
`build_model` renders emit `MEGA_OCI__ENABLED`, `MEGA_ARTIFACTS__ENABLED`,
`MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES` (when OCI is enabled), `MEGA_GIT__ANONYMOUS_ACCESS`
(in `local` scope), and `MEGA_OCI__ACCEPT_USER_TOKENS` (when OCI is enabled),
whereas the images-only DLWB override (`_wave1d_overlay_feature_model`) omits
non-explicit defaults for `oci.enabled`, `oci.max_upload_chunk_bytes`,
`artifacts.enabled`, `git.anonymous_access`, and `oci.accept_user_tokens` so
private Compose settings (`MEGA_OCI__ENABLED: "false"`,
`MEGA_ARTIFACTS__ENABLED: "false"`, custom `MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES`,
`MEGA_OCI__ACCEPT_USER_TOKENS: "true"`, and `MEGA_GIT__ANONYMOUS_ACCESS: "false"`
under `megaui`) are preserved unless explicitly overridden; in local
`storage-only`, a private Compose setting `MEGA_GIT__ANONYMOUS_ACCESS: "false"`
(effective `git.push_auth=none` + `git.anonymous_access=false`) is refused
pre-publication with `GIT_PUSH_AUTH_CONFLICT` unless overridden with
`--set git.anonymous_access=true`. `MEGA_GIT__PUSH_AUTH` defaults to
`none` in `storage-only` (preserving root Compose `none`) and is omitted in
`review` morphology. At schema validation, explicit `--set git.push_auth=token`
is supported only for external `storage-only` (`access.scope=external` and
`deployment.mode=storage-only`, where the gateway provisions `[[git.push_tokens]]`),
and is always refused in `local` scope (or `megaui` `trunk`) with
`GIT_PUSH_AUTH_CONFLICT`. Locally provisioned `[[git.push_tokens]]` (via
`MEGA_GIT__PUSH_TOKENS*` or a custom `MEGA_CONFIG` regular file resolved against
the most specific covering container bind mount, ignoring unmounted host paths)
must instead be configured in a private Compose file (`MEGA_GIT__PUSH_AUTH: token`)
with `git.push_auth` left unset in the installer; in the pre-publication merged
Compose guard, effective `MEGA_GIT__PUSH_AUTH=token` in trunk mode (or
`storage-only` with empty `MEGA_MONOREPO__PUSH_POLICY`) without provisioned
`[[git.push_tokens]]` (from `MEGA_GIT__PUSH_TOKENS*`, a verified
`MEGA_PROFILE=gateway` bind mount such as `/etc/mega2/config.gateway.toml` in
external `storage-only`, or a verified bind-mounted custom `MEGA_CONFIG` regular
file; an explicit empty or invalid `MEGA_GIT__PUSH_TOKENS*` always takes
precedence) raises `GIT_PUSH_AUTH_CONFLICT`.
In `external` scope, `storage-only` preserves `gateway.json`'s `token` / `false`
settings and `megaui` (`review`) preserves `gateway.json`'s `false` without
`MEGA_GIT__PUSH_AUTH` (the DLWB override omits `MEGA_GIT__ANONYMOUS_ACCESS` and
`MEGA_GIT__PUSH_AUTH`, and explicit `git.anonymous_access=true` or
`git.push_auth=none` raises `GIT_PUSH_AUTH_CONFLICT`). Combining `megaui` with
`monorepo.push_policy=trunk` under `access.scope=external` is always refused
(`git.push_auth=none` is refused under `external` scope, and
`git.push_auth=token` requires provisioned `[[git.push_tokens]]` that only
external `storage-only` supplies). Effective `git.push_auth=none` with `git.anonymous_access=false`, explicit
`git.push_auth` (`token` or `none`) in `review` morphology, effective
`git.push_auth` (`token` or `none`) with `MEGA_GIT__SSH_RECEIVE_PACK=true`,
unprovisioned trunk `git.push_auth=token`, or `MEGA_OCI__ACCEPT_USER_TOKENS=true`
while OCI is disabled raises `GIT_PUSH_AUTH_CONFLICT` or `OCI_FLAG_CONFLICT`
(pass `--set oci.accept_user_tokens=false` or enable OCI). When
`database.mode=external`, explicitly setting any DL-44 switch (`oci.enabled`,
`oci.accept_user_tokens`, `oci.max_upload_chunk_bytes`, `artifacts.enabled`,
`git.push_auth`, or `git.anonymous_access`, including legacy aliases
`oci.max_layer_size` and `features.artifacts_enabled`, and ambient env alias
`MEGA2_OCI_MAX_LAYER_SIZE`) fails closed before any deployment-state
mutation (`deploy-state.json` or non-secret artifacts) with `UNSUPPORTED_EXTERNAL_OVERRIDE` (default-off
external PostgreSQL installs remain supported). If an existing state file
already persisted one of those keys before moving to external database mode,
pass `--unset <key>` (for example `--unset oci.max_upload_chunk_bytes`) and
clear any matching environment override such as `MEGA2_OCI_MAX_LAYER_SIZE`
to revert it to its default.

```bash
./deploy-local.sh --set oci.max_upload_chunk_bytes=1G --print-config
./deploy-local.sh --set deployment.mode=storage-only --set git.push_auth=none --print-config
```

## 21. MegaUI automation options and Feishu SSO (DL-28)

`options_schema.py` registers 10 new MegaUI / Feishu options and equips the 16
previously TUI-only MegaUI options with explicit `MEGA2_*` environment aliases
(never unprefixed ambient shell names such as `AI_API_KEY`, `SMTP_PORT`, or
`AUTH_MODE`) alongside the Feishu variables `FEISHU_ENABLED`, `FEISHU_APP_ID`,
`FEISHU_APP_SECRET`, and `ENTERPRISE_OTP_HMAC_KEY` (and their `MEGA2_FEISHU_*` /
`MEGA2_ENTERPRISE_OTP_HMAC_KEY` / `MEGA2_MEGAUI_SYSTEM_ADMIN_EMAILS` aliases).
Wizard `DL_*` selections feed `compose_gen.state_from_env` with higher
precedence so TUI choices are never overwritten by schema defaults or ambient
shell variables, and wizard reruns / wipe rebuilds automatically restore saved
`FEISHU_APP_ID` / `FEISHU_APP_SECRET` from `megaui-next` (or `megaui-next.env`)
without requiring re-export. When Feishu is later disabled, `secrets_mgr.py`
drops `FEISHU_APP_ID`, `FEISHU_APP_SECRET`, and `ENTERPRISE_OTP_HMAC_KEY` from
`megaui-next.env` while keeping `$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY`
intact on disk so re-enabling later preserves identity bindings.
`compose_gen.dl28_megaui_env` emits only options with non-default provenance into
`megaui-next`.

Because `megaui.feishu.enabled=true` is persisted to `deploy-state.json` while
`megaui.feishu.app_id` and `megaui.feishu.app_secret` are non-persisted secrets,
non-interactive reruns, standalone `wipe`, and `--print-config` against a
Feishu-enabled saved state require re-supplying Feishu credentials (for example
via `FEISHU_APP_ID` / `FEISHU_APP_SECRET` or `--secret-file` / `--secret-fd`)
or passing `--set megaui.feishu.enabled=false` (unlike the interactive wizard
rerun/wipe path, which recovers credentials automatically via
`dl28_load_saved_feishu_creds`).

| Option | Type | Default | Env Aliases | Secret / Persist | Notes |
| --- | --- | --- | --- | --- | --- |
| `megaui.feishu.enabled` | boolean | `false` | `FEISHU_ENABLED`, `MEGA2_FEISHU_ENABLED` | non-secret, persisted | Requires `megaui.feishu.app_id` and `megaui.feishu.app_secret`; otherwise `FEISHU_CREDENTIALS_REQUIRED` (including on `updates=`). Normalization in `storage-only` mode (which has no `megaui-next` service): ambient `env` (`FEISHU_ENABLED` / `MEGA2_FEISHU_ENABLED`) and `saved` (`deploy-state.json`) `true` values are ignored and normalized to inactive `false` before output and persistence without requiring credentials, while explicit `cli`/`config`/`tui`/`secret-file`/`secret-fd` `true` without credentials still refuses with `FEISHU_CREDENTIALS_REQUIRED`. |
| `megaui.feishu.app_id` | string | unset | `FEISHU_APP_ID`, `MEGA2_FEISHU_APP_ID` | `secret`, not persisted | Published by `secrets_mgr.write_model` into `0600` `megaui-next.env` as `FEISHU_APP_ID` (`megaui-next` only; stripped from inline compose by `secure_compose`). |
| `megaui.feishu.app_secret` | string | unset | `FEISHU_APP_SECRET`, `MEGA2_FEISHU_APP_SECRET` | `secret`, not persisted | Published by `secrets_mgr.write_model` into `0600` `megaui-next.env` as `FEISHU_APP_SECRET` (`megaui-next` only; stripped from inline compose by `secure_compose`). |
| `megaui.feishu.otp_hmac_key` | string | generated (unset) | `ENTERPRISE_OTP_HMAC_KEY`, `MEGA2_ENTERPRISE_OTP_HMAC_KEY` | `secret`, not persisted | Canonical unpadded base64url of 32 bytes (published to `megaui-next.env` as `ENTERPRISE_OTP_HMAC_KEY`); non-canonical or invalid input fails with `INVALID_OTP_HMAC_KEY`. |
| `megaui.auth.mode` | enum `legacy`/`enterprise` | `legacy` | `MEGA2_AUTH_MODE` | non-secret, persisted | Emitted only when explicitly configured (`legacy`), forced to `enterprise` with `AUTH_PROVIDER=feishu` while Feishu is enabled, or emitted as `AUTH_MODE=legacy` with `AUTH_PROVIDER=""` when Feishu is explicitly disabled (when `megaui.auth.mode` provenance is `default` or would otherwise be `enterprise`) to neutralize inherited `AUTH_MODE=enterprise` in compose overlays; explicit non-`saved` `enterprise` without `megaui.feishu.enabled=true` is rejected with `INVALID_VALUE`, and disabled-Feishu rendering/publication strips stale `AUTH_MODE=enterprise`, invalid values such as `"standard"`, and `AUTH_PROVIDER=feishu`. Note that `--print-config` continues to report the un-overridden `megaui.auth.mode` schema value (defaulting to `"legacy"`), while Compose rendering emits `AUTH_MODE=enterprise` whenever Feishu is active. |
| `megaui.email.enabled` | boolean | `false` | `MEGA2_EMAIL_ENABLED` | non-secret, persisted | Enables MegaUI email delivery (`EMAIL_ENABLED`). |
| `megaui.oauth.enabled` | boolean | `false` | `MEGA2_OAUTH_ENABLED` | non-secret, persisted | Enables MegaUI OAuth providers (`OAUTH_ENABLED`). |
| `megaui.sms.enabled` | boolean | `false` | `MEGA2_SMS_ENABLED` | non-secret, persisted | Enables MegaUI SMS delivery (`SMS_ENABLED`). |
| `megaui.sms.account_id` | string | unset | `MEGA2_SMS_ACCOUNT_ID` | non-secret, persisted | SMS provider account ID (`SMS_ACCOUNT_ID`). |
| `megaui.sms.auth_token` | string | unset | `MEGA2_SMS_AUTH_TOKEN` | `secret`, not persisted | Published into `0600` `megaui-next.env` as `SMS_AUTH_TOKEN` (`megaui-next` only; stripped from inline compose). |
| `megaui.site_name` | string | `"Mega"` | `MEGA2_SITE_NAME` | non-secret, persisted | Emits `MEGA_SITE_NAME` and `MEGA_WORKSPACE_NAME` when non-default. |
| `megaui.admin_emails` | string | unset | `MEGA2_ADMIN_EMAILS`, `MEGA2_MEGAUI_SYSTEM_ADMIN_EMAILS` | non-secret, persisted | Comma-separated initial administrator emails (`MEGAUI_SYSTEM_ADMIN_EMAILS`). |
| `megaui.email_provider` | enum `test`/`smtp`/`resend` | `"test"` | `MEGA2_EMAIL_PROVIDER` | non-secret, persisted | Selects MegaUI email provider (`EMAIL_PROVIDER`). |
| `megaui.email_from` | email | `"noreply@mega2-local.test"` | `MEGA2_EMAIL_FROM` | non-secret, persisted | Sender address (`EMAIL_DEFAULT_FROM`). |
| `megaui.smtp_host` | string | unset | `MEGA2_SMTP_HOST` | non-secret, persisted | SMTP server hostname (`SMTP_HOST`). |
| `megaui.smtp_port` | integer (`1..65535`) | `587` | `MEGA2_SMTP_PORT` | non-secret, persisted | SMTP server port (`SMTP_PORT`). |
| `megaui.smtp_user` | string | unset | `MEGA2_SMTP_USER` | non-secret, persisted | SMTP username (`SMTP_USER`). |
| `megaui.smtp_password` | string | unset | `MEGA2_SMTP_PASS` | `secret`, not persisted | Published into `0600` `megaui-next.env` as `SMTP_PASS`. |
| `megaui.resend_key` | string | unset | `MEGA2_RESEND_API_KEY` | `secret`, not persisted | Published into `0600` `megaui-next.env` as `RESEND_API_KEY`. |
| `megaui.google_id` | string | unset | `MEGA2_GOOGLE_CLIENT_ID` | non-secret, persisted | Google OAuth client ID (`GOOGLE_CLIENT_ID`). |
| `megaui.google_secret` | string | unset | `MEGA2_GOOGLE_CLIENT_SECRET` | `secret`, not persisted | Published into `0600` `megaui-next.env` as `GOOGLE_CLIENT_SECRET`. |
| `megaui.github_id` | string | unset | `MEGA2_GITHUB_CLIENT_ID` | non-secret, persisted | GitHub OAuth client ID (`GITHUB_CLIENT_ID`). |
| `megaui.github_secret` | string | unset | `MEGA2_GITHUB_CLIENT_SECRET` | `secret`, not persisted | Published into `0600` `megaui-next.env` as `GITHUB_CLIENT_SECRET`. |
| `ai.base_url` | url | unset | `MEGA2_AI_BASE_URL` | non-secret, persisted | OpenAI-compatible API base URL (`AI_BASE_URL`). |
| `ai.api_key` | string | unset | `MEGA2_AI_API_KEY` | `secret`, not persisted | Published into `0600` `megaui-next.env` as `AI_API_KEY`. |
| `ai.model` | string | unset | `MEGA2_AI_MODEL` | non-secret, persisted | AI model name (`AI_MODEL`). |

Deprecated aliases `feishu.enabled`, `feishu.client_id`, `feishu.client_secret`,
and `feishu.otp_hmac_key` normalize to `megaui.feishu.enabled`,
`megaui.feishu.app_id`, `megaui.feishu.app_secret`, and
`megaui.feishu.otp_hmac_key`, so they enforce the exact same credential, OTP key,
non-persistence, and redaction rules. Because `megaui.feishu.app_id` is now a
non-persisted secret, passing `--set feishu.client_id=...` or setting
`feishu.client_id` in `--config` is now rejected with
`SECRET_PLAINTEXT_FORBIDDEN`; migrate CLI/config callers to
`--secret-file megaui.feishu.app_id=...`, `--secret-fd megaui.feishu.app_id=...`,
or `FEISHU_APP_ID`. Existing `deploy-state.json` files from earlier versions
that still hold a persisted `feishu.client_id` string are accepted on read and
migrated in memory to `megaui.feishu.app_id` at `saved` provenance (higher-precedence
layers still win, `--print-config` redacts it as `"<redacted>"`, and the next
saved state write drops `feishu.client_id`).

`compose_gen.build_model` and `compose_gen.render_state` stay pure without
writing files (if a crashed `.otp-commit.pending.json` journal is present,
`_dl28_resolve_otp_key` recovers it under the private directory lock or refuses
if read-only). During `prepare` / `commit_*` (including `--images-only` overrides
used by `apply_stack`), once destination, credential, existing
key file, and port checks succeed, `compose_gen.py` stages both the override and
`$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY` (`0600` via `fchmod`, 32-byte
`secrets.token_bytes` encoded with `urlsafe_b64encode` without `=` padding),
persists a `.otp-commit.pending.json` journal containing `phase` (`committing` vs
`rolling_back`), expected new digests for both files, and verified-digest durable prior backups
(storing the prior override in `.otp-commit.prior-override.bak` within bounded size limits)
for both the OTP key and the override, and performs the two swaps under the
private directory lock. On any failure (including directory `fsync` or mid-swap
interruption), rollback marks `phase = "rolling_back"` before touching targets
and restores both prior files idempotently, unlinking the journal only after
both outputs are verified and fsynced; `apply_stack` also snapshots
`private/ENTERPRISE_OTP_HMAC_KEY` in its rollback manifest and performs rollback
checks, restoration, fsync, and verification under one lock-held Python operation. An existing valid
key file is reused without rewriting, so a normal `wipe` rebuild preserves
identity bindings. Providing an explicit OTP key via an environment variable (`ENTERPRISE_OTP_HMAC_KEY` or `MEGA2_ENTERPRISE_OTP_HMAC_KEY`), `--secret-file`, or `--secret-fd` replaces the existing stored key. Dollar signs in secret values are escaped as `$$` for Compose interpolation, `secrets_mgr.py` owns publishing `FEISHU_APP_ID`,
`FEISHU_APP_SECRET`, `ENTERPRISE_OTP_HMAC_KEY`, and `SMS_AUTH_TOKEN` into `0600`
`megaui-next.env` (`megaui-next` only) while `secure_compose` and `apply_stack` strip them from
inline `environment` before persisting `deploy-local.compose.yml` and `$GATEWAY_DIR/dlwb-override.yml`, `--print-config` (`options_schema.state_document`) redacts
secrets to `"<redacted>"`, and streaming `tui_run` / `dl28_run_stderr_to_log` /
install-log capture redact unquoted, single/double-quoted, JSON (including JSON string-escaped), generated OTP,
state-provided, and overlapping secret values in a single span pass against each
original line before writing `$TUI_LOG`.

On the non-interactive external-PostgreSQL path (`--non-interactive --set database.mode=external --set deployment.mode=megaui`), `secrets_mgr.py` (`_apply_external_compose_overrides` and `install_external_from_state`) applies the same MegaUI / Feishu overrides, manages the `0600` `$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY` lifecycle with lock-held generation checks and rollback, publishes web secrets into `0600` `megaui-next.env`, and strips inline secrets from `deploy-local.compose.yml`. Updating a `WEB_SECRETS` value on an external-PostgreSQL rerun publishes the new value directly rather than refusing with `ROTATION_REQUIRED`. Because external-PostgreSQL mode persists only non-secret topology metadata (`database.mode`, `deployment.project_name`, `deployment.mode`, `database.external_prebuilt`, `database.sslmode`) into `deploy-state.json`, an external rerun where `megaui.feishu.enabled` is effectively `false` (whether omitted at default `false` or set to `megaui.feishu.enabled=false`) strips any inherited `AUTH_PROVIDER=feishu` and stale `AUTH_MODE=enterprise` (or invalid `AUTH_MODE`) from the source Compose file and drops `FEISHU_APP_ID`, `FEISHU_APP_SECRET`, and `ENTERPRISE_OTP_HMAC_KEY` from `megaui-next.env`, while keeping `$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY` intact so re-enabling on a later run restores identity bindings; supply MegaUI/Feishu inputs again on every non-interactive external run.

On external-PostgreSQL previews and interrupted-publication reconciliation, a legacy v1 `$AUTHORITY_ROOT/.install-publish.pending.json` journal that lacks `publication_id` alongside a completed `.generation.json` (`complete` set to `true`) and live `deploy-local.compose.yml` (other than a clean legacy `first-install` record with `compose_present` set to `false`, empty `file_digests`, and no `publication_id` in `.generation.json`) fails closed with `INVALID_PUBLISH_RECORD` (`"Ambiguous legacy v1 publication record lacks publication_id; refusing automatic reconciliation."`) and leaves all live files and snapshot artifacts untouched. To recover manually: back up `$AUTHORITY_ROOT`, inspect `.install-publish.pending.json`, `.generation.json`, `deploy-local.compose.yml`, `*.env`, `.install-publish.compose.snapshot`, and `.install-publish.snaps/`, and determine which generation is actually active. If the live files already represent the intended committed generation, remove only `.install-publish.pending.json`, `.install-publish.compose.snapshot`, and `.install-publish.snaps` and rerun; otherwise restore `.install-publish.compose.snapshot` to `deploy-local.compose.yml` and the files from `.install-publish.snaps/` into `$AUTHORITY_ROOT` at mode `0600`, remove `.install-publish.pending.json`, `.install-publish.compose.snapshot`, and `.install-publish.snaps`, and rerun.

```bash
./deploy-local.sh --set megaui.feishu.enabled=true \
  --secret-file megaui.feishu.app_id=/run/secrets/feishu-app-id \
  --secret-file megaui.feishu.app_secret=/run/secrets/feishu-app-secret --print-config
```


## 22. Custom TLS certificates and the public-CA path (DL-29)

`options_schema.py` registers `tls.mode` (`auto-ca` by default, or `custom`),
`tls.cert_file`, `tls.key_file` and `tls.ca_file` with the `MEGA2_TLS_MODE`,
`MEGA2_TLS_CERT_FILE`, `MEGA2_TLS_KEY_FILE` and `MEGA2_TLS_CA_FILE` aliases.
`tls_gateway.py` resolves `tls.*` from saved state, `--config`, `DL_CONFIG_FILE`
or `MEGA2_CONFIG`, environment aliases and `DL_SET_OPS_JSON` when that variable
is exported, before any install directory or credential state is touched, so
invalid modes (such as `customm`) fail with `INVALID_VALUE` and
`tls.mode=custom` without both `tls.cert_file` and `tls.key_file` fails with
`TLS_CUSTOM_FILES_REQUIRED` before any state is written. The interactive wizard (`./deploy-local.sh` with no `--set` or `--config`
flags) reads saved state, `DL_CONFIG_FILE` or `MEGA2_CONFIG`, and
`MEGA2_TLS_*` aliases; it does not currently export `DL_SET_OPS_JSON`. Note that
`deploy-local.sh` does not persist `tls.*` paths or `tls.mode` into
`deploy-state.json` during custom installs, so on every wizard install or rerun
(including upgrades or certificate renewals), invoke `./deploy-local.sh` with
`MEGA2_TLS_*` exported or `DL_CONFIG_FILE` / `MEGA2_CONFIG` pointing at the
config file to avoid reverting to `auto-ca`. Passing `--print-config`, `config show`, or `--dump-defaults` directly to
`./deploy-local.sh` routes to `app.py cli` for **read-only inspection** without
running `apply_stack` or installing/renewing certificates. Separately, passing
`--config` or `--set` override flags directly to `./deploy-local.sh` also routes
to `app.py cli` and does not enter wizard `apply_stack` TLS installation or
renewal (though without `--print-config` or `--dry-run`, non-interactive
`database.mode=external` overrides can execute external PostgreSQL setup via
`install_external_from_state`). TLS resolution skips unrelated port-role
conflict checks so local or storage-only installs are not reported as invalid
TLS; however, `dl29_resolve_tls` runs in `apply_stack` before the `local` /
`external` branch, so invalid `tls.mode` values (`INVALID_VALUE`) and
`tls.mode=custom` with missing `tls.cert_file` or `tls.key_file` settings
(`TLS_CUSTOM_FILES_REQUIRED`) fail closed even on a `local` install, whereas
file readability, key-permission, pairing, SAN, and chain-trust preflight
(`custom-preflight` / `custom-gateway`) are enforced in `external` mode and
direct custom CLI invocations. A public-CA certificate
must still cover the bound IP in its SAN; a certificate issued only for a public
DNS name usually cannot cover a private LAN bind address. If your certificate or
key paths are symlinks (for example, Let's Encrypt `live/` symlinks into
`archive/`), copy the real target files to non-symlink regular files and supply
the fullchain certificate PEM (not a leaf-only certificate) because symlinks
are rejected and AIA intermediates are not fetched.

`scripts/deploy_local/py/tls_gateway.py` copies and validates the supplied
material inside a private staging directory before Nginx is mounted, then
publishes only those immutable staged bytes:
the certificate public key must match the private key public key
(`TLS_CERT_KEY_MISMATCH`), the certificate must be within its validity window
(`TLS_CERT_NOT_YET_VALID` / `TLS_CERT_EXPIRED`), its SAN must cover the
externally bound IP and optional DNS name including single-label wildcards
(`TLS_SAN_MISSING`), the private key must have mode `0600` or `0400` with no
group/other or execute bits (`TLS_KEY_PERMISSIONS`), and all inputs must be
readable non-symlink regular files (`TLS_FILE_UNREADABLE`). Trust is always
verified with `openssl verify -purpose sslserver` (with `-untrusted`
intermediates extracted from a fullchain certificate PEM): when `tls.ca_file` is
absent, verification runs against the system default trust store (`chain=system`,
refusing untrusted self-signed leaves with `TLS_CHAIN_INVALID`); when
`tls.ca_file` is supplied, verification runs against that CA only
(`chain=provided`), using `-no-CApath` and `-no-CAstore` when OpenSSL supports
those flags.

| Refusal code | Meaning |
| --- | --- |
| `TLS_CUSTOM_FILES_REQUIRED` | `tls.mode=custom` without certificate/key paths. |
| `TLS_FILE_UNREADABLE` | Missing, unreadable, symlinked or non-regular input. |
| `TLS_KEY_PERMISSIONS` | Private key mode is not `0600` or `0400` (for example group/other, execute, or special mode bits). |
| `TLS_CERT_INVALID` / `TLS_KEY_INVALID` | Unparseable certificate or private key (including encrypted keys). |
| `TLS_CERT_KEY_MISMATCH` | Certificate and private key do not match. |
| `TLS_CERT_EXPIRED` / `TLS_CERT_NOT_YET_VALID` | Certificate expired or not yet valid. |
| `TLS_BIND_ADDRESS_INVALID` | Bound external IP is invalid. |
| `TLS_SAN_MISSING` | SAN does not cover the bound IP or DNS name. |
| `TLS_CHAIN_INVALID` | Certificate fails `sslserver` trust verification against system or supplied CA. |
| `TLS_PREFLIGHT_MISMATCH` | Staged or copied TLS material digests differ from the validated preflight digests; publication refuses before activation. |
| `TLS_GATEWAY_BUSY` | Another installer or TLS gateway operation holds `install.lock` or the gateway lock; wait for the active run to finish before retrying. |
| `TLS_RECOVERY_JOURNAL_INVALID` | `$GATEWAY_DIR/.tls-activation.pending.json` is malformed, incomplete, or fails path/digest validation; installation stops fail-closed without mutating `tls/` or Compose overlays. |
| `TLS_RECOVERY_FAILED` | Pending activation recovery, backup restoration, or release pruning could not verify or reconcile `tls/`, `tls-releases/`, or the durable Compose overlay (including missing or conflicting `--overlay` / `--release` inputs). |
| `TLS_ACTIVATION_JOURNAL_MISSING` | `finalize-gateway` was invoked when no pending activation journal (`.tls-activation.pending.json`) exists. |
| `TLS_COMMITTED_STATE_INVALID` | `$GATEWAY_DIR/.tls-committed.json` is malformed or contains invalid release fields; pruning refuses without deleting any `tls-releases/` generation. |
| `TLS_ARGUMENT_INVALID` | Invalid or missing CLI/API argument (such as empty `--gateway-dir`, missing `--durable-dest` with `--defer-finalize`, missing `--overlay` on `prune-releases`, or invalid restore action). |
| `TLS_COMMAND_UNKNOWN` | `tls_gateway.py` CLI invoked with a missing or unrecognized subcommand. |
| `TLS_MODE_INVALID` | `resolve_tls()` received an unsupported `tls.mode` value other than `auto-ca` or `custom`. |

With `tls.mode=custom`, private CA generation (`$GATEWAY_DIR/ca/`) is skipped
completely. `custom-preflight` validates the supplied material and emits JSON
metadata (certificate summary, SANs, trust-chain mode, advisory host-source
`mounts`, and temporary `staged_*` paths); it does not write or activate
`$GATEWAY_DIR/tls/` and does not create a `tls-releases/` generation. Those
temporary staged files are cleaned up when the CLI process exits, so
`custom-gateway` independently rereads and revalidates the original inputs. Only
`custom-gateway` writes one new immutable release under
`$GATEWAY_DIR/tls-releases/` (`key.pem` mode `0600`) and activates it. Non-certificate
PEM blocks (such as private keys embedded in a combined cert+key bundle) are
rejected in `cert_file` and `ca_file`, and only validated certificate blocks are
written to `server.crt` and `ca.crt`. The Nginx overlay mounts that release
read-only (`:ro`) at `/etc/mega-tls/server.crt` and `/etc/mega-tls/key.pem`.
Before moving `$GATEWAY_DIR/tls/` or replacing the overlay JSON, `tls_gateway.py`
writes and syncs the sibling temporary overlay file and a strictly validated
durable pending activation record (`$GATEWAY_DIR/.tls-activation.pending.json`,
including version, transaction ID, `phase` `activating`/`rolling_back`, explicit
`pre_exists`, expected digests, and durable destination/prior backup metadata)
under lock. In `apply_stack`, the pending record stays alive across
`custom-gateway` until durable Compose publication (`$OVERRIDE_FILE`) is synced
and finalized via `finalize-gateway`. Ordinary failures mark `phase="rolling_back"`,
restore `tls/` via staged atomic swap without deleting live `tls/` before the
replacement is synced, and unlink the journal only after both destinations are
verified and synced; if an abrupt termination interrupts mid-activation or
mid-rollback (or immediately after `custom-gateway` before durable Compose
publication), restart reconciliation (`recover-gateway`) under `install.lock` /
the gateway lock reconciles against the durable overlay, rejects malformed
journals fail-closed, and rolls both `tls/` and the overlay back cleanly. Committed release identity (`current` and `previous` in
`.tls-committed.json`) is updated only on commit after a successful gateway
start, so a failed candidate rollback cannot displace the last committed
rollback generation when a later retry succeeds. Older releases are pruned only
after that successful start, keeping the active generation, the last committed
rollback generation, and any path still referenced by the live overlay.

If `TLS_GATEWAY_BUSY` is reported, wait for the active installer to exit. For
`TLS_RECOVERY_FAILED` caused by transient permissions or disk errors, fix the
host condition and run `python3 -I -B scripts/deploy_local/py/tls_gateway.py
recover-gateway --gateway-dir <GATEWAY_DIR>` (or rerun `./deploy-local.sh`).
If a corrupted `.tls-activation.pending.json` (`TLS_RECOVERY_JOURNAL_INVALID`)
or `.tls-committed.json` (`TLS_COMMITTED_STATE_INVALID`) blocks subsequent
installs, do not delete `tls-releases/` blindly: inspect
`$GATEWAY_DIR/deploy-local.compose.yml` to see which `tls-releases/<id>/`
certificate and key Nginx currently mounts, confirm `$GATEWAY_DIR/tls/` matches
that pair (with `key.pem` at `0600`), back up and remove only the corrupted
journal/ledger file, and rerun `./deploy-local.sh`. `prune-releases` runs after
every external gateway start in both `tls.mode=custom` and `tls.mode=auto-ca`,
pruning superseded `tls-releases/<id>/` generations via `.tls-committed.json`
while preserving the active generation referenced by
`$GATEWAY_DIR/deploy-local.compose.yml`, any active in-flight reservations, and
the last committed rollback generation (`previous`). Do not delete
`$GATEWAY_DIR/tls/`, `$GATEWAY_DIR/tls-releases/`, or
`$GATEWAY_DIR/.tls-committed.json` manually after switching to
`tls.mode=auto-ca`, because the active `auto-ca` Nginx gateway mounts its leaf
pair directly from `$GATEWAY_DIR/tls-releases/<id>/` and relies on
`$GATEWAY_DIR/tls/` and `$GATEWAY_DIR/.tls-committed.json` for reload and
rollback state. Wizard
rollback snapshots also restore the active `tls/` release. TLS entries written to
`$TUI_LOG` are restricted to certificate fingerprints and validity windows
(never key paths, staged key paths, SANs, or release paths). The post-start
HTTPS health check and install summary follow the resolved mode: system trust
without `--cacert` when `tls.ca_file` is omitted, `--cacert` with the supplied
CA when provided, and `$GATEWAY_DIR/ca/ca.crt` only for `auto-ca`. Note that
when `tls.ca_file` is omitted, preflight uses OpenSSL's default trust store
(`SSL_CERT_FILE` / `SSL_CERT_DIR`), whereas the post-start `curl` health check
uses `curl`'s compiled-in CA bundle without `--cacert`; if those stores differ
on the host, preflight can pass while the health check fails closed and closes
the gateway. The summary
labels the leaf certificate (`tls/server.crt`) and, when a CA file is supplied,
the CA certificate (`tls/ca.crt`) with separate SHA-256 fingerprints.

```bash
# Install or renew via the wizard using MEGA2_TLS_* environment variables:
MEGA2_TLS_MODE=custom \
MEGA2_TLS_CERT_FILE=/etc/mega2/tls/server.crt \
MEGA2_TLS_KEY_FILE=/etc/mega2/tls/key.pem \
./deploy-local.sh

# Or point the wizard at a JSON config file via DL_CONFIG_FILE / MEGA2_CONFIG:
DL_CONFIG_FILE=/etc/mega2/deploy.json ./deploy-local.sh

# Read-only inspection (--print-config does NOT enter wizard TLS install/renewal):
MEGA2_TLS_MODE=custom MEGA2_TLS_CERT_FILE=/etc/mega2/tls/server.crt \
MEGA2_TLS_KEY_FILE=/etc/mega2/tls/key.pem ./deploy-local.sh --print-config
```

## 23. Private CA lifecycle, 398-day gate and 397-day leaf (DL-86)

`scripts/deploy_local/py/tls_gateway.py` owns the `tls.mode=auto-ca` lifecycle. The
private CA directory `ca/` is kept at mode `0700` (`TLS_CA_DIR_PERMISSIONS` otherwise)
with root certificate `ca/ca.crt` and private key `ca/key.pem` kept at mode `0600`
(`TLS_CA_KEY_PERMISSIONS` otherwise). A conflicting `ca/ca.key` entry (including a
dangling symlink) aborts immediately with `TLS_CA_KEY_CONFLICT`, and an incomplete CA
state where only one of `ca/ca.crt` or `ca/key.pem` exists is refused with
`TLS_CA_INCOMPLETE` without rotating the trust root. Both `apply_stack` and direct
`app.py gateway` generation run a read-only preflight/conflict check before creating
the project directory, tightening permissions (`chmod 700`), writing `install.lock`,
or creating staging directories, and `ensure_auto_ca` re-checks under its gateway lock.

Root ancestors such as a symlinked `$HOME` or `$MEGA2_DEPLOY_DIR` are resolved before
the project directory is checked. Symlinks from `secrets/$PROJECT` downward
(including a symlinked `tls-releases/` directory) and non-directory paths at
`tls-releases/` are refused in both `--dry-run` preview and live execution. Unowned
entries inside `$GATEWAY_DIR/tls/` (anything outside `server.crt`, `key.pem`, or `ca.crt`, or an
unrelated pre-existing `tls/` directory lacking `server.crt` and `key.pem`) are also
refused before staging or directory exchange in both preview and live paths, while
preserving valid custom-to-auto TLS transitions.

If an existing `ca/key.pem` has permissions other than `0600` (for example after
manual edits, external creation, or creation by an earlier `deploy-local`
version using macOS LibreSSL), re-runs refuse that key with
`TLS_CA_KEY_PERMISSIONS` because a group- or world-readable CA key may already have
been exposed. After checking for exposure, tighten it with
`chmod 600 "$GATEWAY_DIR/ca/key.pem"`, or rotate the CA. Dry-run reports the same
refusal and does not rewrite the key.

Before any issuance the existing CA certificate and `ca/key.pem` must pair
(`TLS_CA_KEY_MISMATCH` otherwise). The remaining CA validity is measured: with less
than `398` days left (including expired CAs with `remaining_days <= 0`) the structured warning `TLS_CA_EXPIRY_WARNING` (remaining days,
required days and CA path) is emitted and automatic renewal is blocked with
`TLS_CA_RENEWAL_BLOCKED` (to recover, back up and remove `ca/` so the next run
re-initializes the trust root, then redistribute the new `ca/ca.crt` to clients), while not-yet-valid CAs (`notBefore` in the future) raise `TLS_CA_INVALID`. With at least `398` days remaining a `397`-day leaf
certificate with a unique positive serial is staged and verified as a complete pair
in `$GATEWAY_DIR/tls-releases/<id>/`, replicated to a staging sibling and atomically
exchanged with `$GATEWAY_DIR/tls/` (requiring filesystem/libc atomic directory
exchange: `renameat2(..., RENAME_EXCHANGE)` on Linux or `renameatx_np(..., RENAME_SWAP)`
on macOS, failing closed with `TLS_LEAF_CREATE_FAILED` without a non-atomic
fallback when unavailable) so readers never observe a missing `tls/`
directory, and pinned at `$GATEWAY_DIR/tls-releases/<id>/` for the generated Nginx
gateway overlay `/etc/mega-tls` mount. Because each gateway overlay pins its own
immutable `$GATEWAY_DIR/tls-releases/<id>/` directory (and a deployment-owned reservation is
retained across overlay rendering until `prune-releases` commits or rollback/release
runs—requiring standalone `gateway_overlay` / `app.py gateway` callers whose
reservation must outlive the renderer process to pass `DL86_GATEWAY_OWNER_PID`
set to the live owner PID, since an omitted owner PID defaults to the renderer
process PID and is reaped once that process exits—while stale staging sweeps only remove `.ca-stage-*`, `.tls-stage-*`, and
`.tls-next-*` directories carrying a verified `.tls-staging.json` disposable-staging
marker), later `ensure_auto_ca` or `prune_tls_releases` runs cannot mutate
or empty an existing, rendered, or in-flight overlay's mount source; older releases
(including legacy unmarked custom releases recorded in `.tls-committed.json`) are
pruned only after a successful gateway start via committed-release tracking while
preserving active, reserved, and rollback generations. Legacy pre-upgrade
`gateway-<id>/tls/key.pem` files outside `tls-releases/` are not removed by
`prune-releases` and may be removed manually once upgraded. Before atomic directory
exchange, auto-CA publication records a durable `.tls-auto-ca.pending.json`
recovery journal; pre-commit rollback reconciles actual on-disk live `tls/` and
displaced generation digests against `.tls-auto-ca.pending.json` (so even a
mid-swap interruption such as `KeyboardInterrupt` restores the prior `tls/` pair
and verifies its digests before deleting the journal or staging directory), and
if restoration fails or cannot be confirmed, `.tls-auto-ca.pending.json` and both
generation directories are preserved and new issuance is refused (`TLS_ACTIVATION_PENDING`)
until recovered. Otherwise a pre-commit failure restores
the previous `tls/` pair so the key and certificate cannot diverge, and returns a
structured refusal (`TLS_LEAF_CREATE_FAILED` / `TLS_CA_CREATE_FAILED`) on CLI
boundaries. Once `tls/` is swapped and parent-directory `fsync` (and post-publication
verification) succeeds, the new leaf pair is durably committed: if post-commit
journal `unlink`, parent-directory `fsync`, or displaced staging directory cleanup
raises `OSError`, `auto-ca` still returns the committed `issued` result and attaches
a `TLS_CLEANUP_WARNING` entry in `warnings` (preserving the displaced rollback pair
and reporting recovery status/command whenever journal `unlink` or parent `fsync` did
not finalize, and allowing subsequent `auto-ca` / `recover-gateway` runs to finalize
an already-committed forward journal when live `tls/` matches `expected_new_digests`
rather than blocking with `TLS_ACTIVATION_PENDING`). Wizard
rollback snapshots also restore `$GATEWAY_DIR/tls/`.

If `ca/` exists without `ca/ca.crt` and `ca/key.pem` but is not empty, both dry-run
and live mode refuse with `TLS_CA_INVALID` and leave the unrelated contents in place.

| Refusal code | Meaning |
| --- | --- |
| `TLS_CA_KEY_CONFLICT` | A conflicting `ca/ca.key` entry exists. |
| `TLS_CA_DIR_PERMISSIONS` | Existing `ca/` directory is not mode `0700`. |
| `TLS_CA_INCOMPLETE` | Only one of `ca/ca.crt` or `ca/key.pem` exists. |
| `TLS_CA_KEY_PERMISSIONS` | `ca/key.pem` is not mode `0600`. |
| `TLS_CA_KEY_MISMATCH` | CA certificate and `ca/key.pem` do not pair. |
| `TLS_CA_RENEWAL_BLOCKED` | Remaining CA validity is below 398 days, including expired CAs (`remaining_days <= 0`); warning `TLS_CA_EXPIRY_WARNING` emitted. |
| `TLS_CA_INVALID` | CA directory, certificate or key is unusable, including a not-yet-valid CA (`notBefore` in the future) or a nonempty `ca/` that has no CA pair. |
| `TLS_CA_CREATE_FAILED` | Creating the private CA failed. |
| `TLS_LEAF_CREATE_FAILED` | Creating, publishing or restoring the leaf pair failed, or `tls/` / `tls-releases/` has unowned or non-directory entries. |
| `TLS_ROOT_REQUIRED` | The gateway root path is missing. |
| `TLS_ROOT_INVALID` | The gateway root path exists as a non-directory, is a filesystem root/anchor (or resolves to one), or contains control characters or invalid UTF-8. |
| `TLS_COMMAND_UNKNOWN` | The `tls_gateway.py` subcommand is missing or unknown. |
| `TLS_ARGUMENT_INVALID` | The `tls_gateway.py` command line is invalid. |
| `TLS_BIND_ADDRESS_INVALID` | The bind IP is missing or invalid. |
| `TLS_DOMAIN_INVALID` | The optional DNS name is invalid. |
| `TLS_ACTIVATION_PENDING` | A `.tls-activation.pending.json` journal or an unfinalized or `rolling_back` `.tls-auto-ca.pending.json` journal (or one whose live `tls/` does not match `expected_new_digests`) is present; direct `ensure_auto_ca` / `gateway_overlay` / dry-run preview refuses until recovered (wizard live `apply_stack` runs `recover-gateway` first before issuance, and an already-committed forward `.tls-auto-ca.pending.json` whose live `tls/` matches `expected_new_digests` does not block subsequent `auto-ca` runs). |
| `TLS_RECOVERY_JOURNAL_INVALID` | `.tls-auto-ca.pending.json` or `.tls-activation.pending.json` is malformed or fails path/digest validation. |
| `TLS_RECOVERY_FAILED` | Pending auto-CA/activation recovery, overlay publication rollback, or release pruning could not verify or reconcile `tls/`, `tls-releases/`, `.tls-reservations`, or the destination overlay. |
| `TLS_FILE_UNREADABLE` | A reservation JSON, `.tls-release.json` marker, overlay file, or destination path is missing, unreadable, symlinked, or non-regular. |
| `TLS_CLEANUP_WARNING` | Structured `warnings` entry emitted when post-commit journal `unlink`, parent `fsync`, or displaced directory cleanup fails after `tls/` swap; the committed `issued` result is preserved. |
| `UNSAFE_PATH` | A symlinked project directory, `ca/`, `tls/`, `tls-releases/`, or `.tls-reservations` (or a non-directory `.tls-reservations`), or a symlinked/non-regular file inside `tls/` was detected. |

`tls_gateway.py auto-ca --dry-run` reports `would-initialize` when the CA is absent
and `validated` when an existing CA passes. `./deploy-local.sh --dry-run` and
`./deploy-local.sh --print-config --dry-run` perform the same read-only check for
external `auto-ca` projects and keep stdout as a single JSON document with an
`auto_ca_status` field of `would-initialize` or `validated`. Plain
`--print-config` remains read-only and does not create the project secrets
directory. For CLI/schema invocations, use `--dry-run` or `deployment.dry_run`;
`MEGA2_TLS_DRY_RUN` is not a registered `options_schema.py` option—it is only a
wizard `apply_stack` environment hook (alongside `DL45_DRY_RUN`) that stops
before any signer or persistent write into `ca/` and prints the same status on
stdout (or an explicit `dry-run-noop` JSON status line for non-external or custom scope).
None of these preview paths write `ca/`.

```bash
python3 -I -B scripts/deploy_local/py/tls_gateway.py auto-ca \
  --root ~/.mega2/secrets/mega2 --bind 192.0.2.10 --dry-run
```

#### NDJSON v1 event bus (DL-11)

One Python writer assigns a contiguous non-bool integer `seq` starting at 1 with no gaps, `schema_version` 1, a UTC `ts`, one immutable `run_id`, and a finite numeric `elapsed`. Every record also requires non-blank string fields `phase`, `event`, `status`, and `message`. `total` is a JSON integer or null; it is null when Content-Length is absent, and `percent` is omitted unless `total` is known. `NaN` and infinity are rejected before `seq` advances. Nested dict and list values are redacted, and so are mapping keys; a key that redacts onto a reserved or duplicate name is rejected instead of being stored. Before a field is queued or appended, each registered secret of at least 4 characters is matched on the raw text and on every percent-decoding layer. A `+` to space view is searched as well and never replaces the plain decode, so a secret that itself contains `+` or `%` still matches a single encoding such as `%2B` or `%25`. The same pass redacts `password`/`passwd`/`secret`/`token`/`api_key`/`access_key`/`bearer` assignments, `https://user:secret@host` userinfo, and `postgres://` URLs. A proper prefix at the end of a field or a proper suffix at the start, including an incomplete `%` escape of the secret or of its percent-encoding, is masked, so concatenating message fields cannot rebuild the value. On this slice, `--secret-file` values shorter than 4 characters are refused with `SECRET_TOO_SHORT` and are not stored in the clear; the installer keeps its own credential rules. The archive is `$DEPLOY_DIR/secrets/$PROJECT/deploy-local.log` (`MEGA2_DEPLOY_DIR`, default project `mega2`). The directory is created and `fchmod`'d to 0700 before the 0600 file is opened. An incomplete trailing record is truncated back to the last newline under an exclusive lock before the next append, including after a short write. `--events` and `--json` run this preflight after duplicate-option checks. A non-interactive `--mode` plus exactly one `--secret-file`, and no installer-owned flag, writes `secret_resolved` and `DOCKER_UNREACHABLE` to that log when Docker cannot be reached, and writes nothing when Docker is reachable so the installer continues. `--yes`, `--set`, `--unset`, `--config`, `--secret-fd`, `--confirm-wipe`, `--regenerate-secrets`, `--accept-drift`, `--accept-image-drift`, and a repeated `--secret-file` are not taken by this preflight. A missing operand or an option-like operand (such as `--project --dry-run`) is rejected before any directory is created or Docker is probed, and a repeated `deploy` token is rejected the same way. `--print-config` stays on the read-only exporter and never opens the log or probes Docker. `--events` without `--dry-run` still refuses a live deploy with exit 2 after the preflight log exists.

#### Events channel and 10 Hz fallback (DL-55)

`--events` and `--json` write only NDJSON v1 to stdout. Human text goes to stderr. NDJSON records are emitted immediately. Human redraws, including the interactive `tui_spinner` and the final `close()` drain, stay at or below 10 Hz: the spinner tick is 100 ms, and each forced frame waits out the rest of that interval instead of burst-draining earlier queued frames at the same timestamp. Only consecutive `progress()` frames that share both phase and kind are coalesced. Ordinary `ok`, `note`, `warn`, and troubleshooting lines are kept even when they share an event name. Terminal, error, and phase-change frames are retained and drawn in order on a later tick, `flush_ui()`, or the paced final `close()` drain. A queued frame is not drawn by a background timer; a long quiet caller, such as a later download card, must call `flush_ui()` or `close()` to release it. Below 60 columns, `NO_COLOR`, `TERM=dumb`, and a non-tty stream use plain output. `NO_COLOR` selects that plain shell mode even when the terminal is wider than 60 columns. Plain output strips ANSI, CSI (including `>` and colon parameters), OSC, nF sequences such as `ESC ( B`, DCS/SOS/PM/APC, and C1 controls, and the shell spinner does not emit cursor-hide or erase controls. Those controls are removed before the final secret check, including when an SGR sequence splits a secret across chunks, so the value is shown as `<redacted>`. Accepted secret values shorter than 8 characters are covered the same way. A failed final stderr write still closes the private log descriptor. Wrapping uses East Asian display width, measures the stderr terminal when `COLUMNS` is unset, and does not split a wide character. A failed task log tail is stripped and wrapped to the terminal width. stderr and the mode 0600 log show `<redacted>`.
#### Download and pull planning (DL-12; pinned lifecycle in DL-126)

`sh_10_wizard.sh` is outside this card. It still downloads Compose templates with `curl` and still pulls images inside `docker compose up`. The new commands do not replace that path.

`./deploy-local.sh download --url <url> --dest <file>` streams through an exclusive lock and a sibling `.part` file. The URL query and fragment, including `X-Amz-Signature`, are not written into progress events. `expected_length` and `Content-Length` are both checked, including zero. An empty or non-mapping body is rejected before `os.replace`, and the previous destination bytes stay in place. The lock file is removed when the download finishes.

`./deploy-local.sh download plan-pull --images <image> --services <image=service> --policy <always|missing|never> --pinned <file> --local <file>` prints a JSON plan without running Docker. `plan_pull` stays side-effect free. The DL-126 lifecycle consumer, `./deploy-local.sh download up` with the same options, executes that plan through `execute_pinned_up` in `download_pull.py`, entered by the `sh_30_tui.sh` download dispatch. It emits the actual Compose argv and stops before `up` if a pull fails.

`docker compose pull` receives the Compose service name, not the image reference. `--candidate <file>` adds `-f <file>` for a digest-first candidate compose whose service image is pinned as `@sha256:<digest>`; its pull is still delegated by service name. `platform_digest` accepts only a `RepoDigests` `sha256` value and refuses a bare image `Id`. A local image for another platform does not count as present when the local map records `platform`. Legacy Compose without `--policy` keeps a present local image and refuses `never` when it is missing; its compatibility fallback omits `--policy` and `--platform` and calls `compose pull <service>` directly, matching Compose v5.5 service-name pulls.

Each image independently becomes `omit-pull` only with a real `sha256:` digest, `drift` exactly false, and local presence. Only when every image is `omit-pull` (`all_matched`) does the lifecycle issue zero `compose pull` calls and run `docker compose up -d --pull never`. In a mixed set, matching pins stay omitted, each missing or drifted service is pulled separately, and the global `--pull never` bypass is excluded. The download path streams bounded progress through the exclusive `.part` lock and checks expected and reported lengths; service pulls retry three times and never delete containers. The interactive `sh_10_wizard.sh` installer is outside the DL-126 write set and its own `docker compose up` path is unchanged.

## 24. Deployment authority manifest

## 24. Deployment authority manifest and image pinning

### Durable authority manifest (DL-15)

`deploy-local.sh` keeps the single mutable authority decision record in `$AUTHORITY_ROOT/deployment-manifest.json` (`0600` inside the `0700` project directory). The manifest carries `schema_version: 1`, a `deployment_id`, the bound `project` and `authority_root`, a monotonic `authority_tx_id`, the `generation`, `challenge_state`, `active_grant`, `maintenance_fence` and `pinned_images`. Plaintext credentials are refused before any write: a credential-shaped key or a DSN carrying a password raises `MANIFEST_PLAINTEXT_CREDENTIAL` and leaves the previous manifest intact.

Every manifest write goes through `sync_manifest_durable`: the new bytes are written to a private temporary file, that file is fsynced (with `F_FULLFSYNC` on macOS), `os.replace` swaps the target, and the parent directory is fsynced afterwards. A private `.manifest-sync-pending` marker is written before the replace. If the parent directory sync fails after `os.replace` the write is reported as `MANIFEST_DIR_SYNC_PENDING`, and `inspect_local_write_authority` blocks every irreversible operation with `MANIFEST_DIR_SYNC_REQUIRED` until a restart calls `sync_manifest_durable(manifest_path)` again to finish the durable write and clear the marker.

### Runtime lock container and dual anchors (DL-15)

`sh_10_wizard.sh` still starts the stack with its own `up`. `./deploy-local.sh watch` is a separate command. The public entry re-enters through the `sh_30_tui.sh` adapter, the same handoff used by `download`. It snapshots `ps --all` before `docker compose up -d`, then polls `ps --all`. It returns non-zero when `up` exits non-zero, when a service is `Failed`, when a required service is still `Unknown` or pending, when the deadline expires, or when a process group cannot be reaped. A clean `up` exit does not finish the watch while a `depends_on` condition is still unresolved. After `up` exits, one more `ps` runs before the result is computed. `--timeout` is in seconds (default `600`) and `--interval` is the poll interval in seconds (default `1`); for example `./deploy-local.sh watch --timeout 90 --interval 0.5`. The same absolute deadline covers `config`, the baseline `ps`, every later `ps`, and sleeps.

`--depends` takes a path to a JSON object mapping services to their dependencies. Otherwise a rendered `docker compose config --format json` `depends_on` is required. A failed, empty, or unparseable config fails closed and never starts `up`. A baseline `ps` that exits non-zero, or whose JSON is malformed, also fails before `up` and still emits `diagnostics.order`. Each service is matched by exact container ID once observed. An explicit pin is not replaced by a different ID. A discovered ID may switch only to one unambiguous replacement that itself has an ID. A row without an ID is `Unknown`. The pre-`up` baseline records only already-terminal container IDs. An old `exited` row stays `Created` only while that same observation is unchanged. Once the ID is seen running, or its start/finish identity changes, a later exit is live: `website-db-init` exit 0 is `Completed`, and a `rustfs-init` exit is `Failed`. Matrix states are `Running`, `Running/Healthy`, `Completed`, `Failed`, `Created`/`Restarting` (pending), and `Unknown`. Waiting frames are emitted only when the blocker changes, and a ready transition is emitted when it clears.

Diagnostics precede a non-zero return, including timeouts, cancellation, baseline `ps` failure, and malformed `ps` JSON. `diagnostics.order` lists the root blocker before its downstream services: for `mega2` waiting on an unhealthy `postgres`, read the `postgres` row first. Cancellation keeps the last observed matrix and the captured tail. On timeout, SIGINT, SIGTERM or SIGHUP the `up` session and every tracked probe process group, including descendants of a timed-out `config` or `ps`, are terminated and then `SIGKILL`ed if still alive. `--secret-file KEY=PATH` may be repeated; each value must be at least four bytes and every value is registered. Output is decoded incrementally and passed through the streaming redactor. The diagnostic tail is taken from that already-redacted stream, including the final flush, and only then bounded to 64 KiB, so a cut cannot expose a secret suffix in NDJSON, stderr, or the persisted log. `--project`, `--compose-file`, `--events`, and `--log-dir` select the project, compose file, NDJSON, and the 0600 log. This command does not edit `sh_10_wizard.sh`.

#### Single-page configuration hub (DL-14)

`./deploy-local.sh hub` opens one screen for the eight sections deployment, images, storage, ports, access, database, product, and secrets. The public entry re-enters through the same `sh_30_tui.sh` handoff used by `download` and `watch`; `sh_00_base.sh` accepts `hub` so the command is reachable. Each row shows its effective source (`default`, `saved`, `config`, `env`, `cli`, or `tui`) and a safe value; secret values render as `<redacted>`. The saved file is the same one the installer resolves (`config_loader.resolve_saved_state_path`). Loading hashes the exact bytes that were read. A malformed file, an unreadable path, or a directory prints `state load failed`, refuses saves and credential writes, and returns a non-zero exit. `quit` writes only after a real edit. The saved-state lock is held across the revision check, the save, and the revision refresh, so another hub cannot silently replace the file. A failed load or a concurrent writer is reported. Invalid `COLUMNS` falls back to 80. The hub turns terminal echo off for the session and writes ordinary command characters itself, so a secret typed ahead cannot be echoed by the terminal. Secret input is not written back. The original terminal flags are restored if the session is interrupted. EOF or Ctrl-C with unsaved edits prints a warning and does not report success.

The screen lists the bilingual controls `search`, `port`, `secret`, `quick`, and `quit`. `search <query>` filters as characters arrive and again after Enter. Queries include `端口`, `端口冲突`, `数据库密码`, `对象存储`, `短信`, `日志`, `飞书`, `证书`, `存储`, `管理员`, `邮件`, and `gateway port`. `port <key> <port>` accepts only real port option keys. `ssh.port` is resolved to `ports.gateway_ssh` for external scope and `ports.mega2_ssh` for local scope before the occupancy probe. The probe uses that binding's effective bind address and host port. Only `EADDRINUSE` counts as occupancy; another bind error is not treated as a conflict. A role-to-role conflict names the other role and leaves state unchanged. Re-entering the current port is not a conflict.

The delivered Python write entries in `app.py` — `wipe`, external install, and non-dry `regenerate` — acquire a runtime sandbox lock container `mega2-lock-${project_name}` and then the project flock `$AUTHORITY_ROOT/.lock`. Interactive `sh_10_wizard.sh` paths are outside this card's write set and are not claimed as guarded here. The project directory is created and kept at mode `0700`. The session uses the injected environment and the resolved `deployment.deploy_dir`, including `--set deployment.deploy_dir=...`, rather than re-deriving the root from `MEGA2_DEPLOY_DIR` alone. The anchor image is chosen by `resolve_anchor_image` from the resolved deployment images in this order: the probed image of an existing `mega2-auth-${project_name}` container, then the first local deployment image among `nginx`, `redis`, `postgres` and `mega2` that provides POSIX `/bin/sh` and `sleep`; a pull is attempted only on first deploy when no local image exists. A negative `command -v sleep` result tries the next image. If every candidate is distroless, or the probed image cannot run `/bin/sh` and `sleep`, the entry fails closed with `ANCHOR_IMAGE_UNSUPPORTED`. A failed session entry releases the daemon lock and the flock, except that `LOCK_IDENTITY_MISMATCH` keeps the mismatched lock container.

Write entries acquire a runtime sandbox lock container `mega2-lock-${project_name}` started from an anchor image chosen by `resolve_anchor_image` in this order: an explicit `--anchor-image`, the image of an existing `mega2-auth-${project_name}` container, then the first local deployment image among `nginx`, `redis`, `postgres` and `mega2` that provides POSIX `/bin/sh` and `sleep`; on first deploy with no local image the target deployment image is pulled read-only. If every candidate is distroless the entry fails closed with `ANCHOR_IMAGE_UNSUPPORTED`.

The lock runs with `--restart=always --network none --read-only --cap-drop ALL --security-opt no-new-privileges --memory 16m --pids-limit 8` and owner labels (`com.mega2.lock_token`, `com.mega2.owner_host_id`, `com.mega2.owner_boot_id`, `com.mega2.owner_pid`, `com.mega2.owner_pid_starttime`, `com.mega2.authority_root`) and never receives a `com.docker.compose.project` label. Right after `docker run` the returned 64-hex container id is inspected to confirm `State.Running == true`, `RestartPolicy.Name == "always"` and the matching `com.mega2.lock_token`. A mismatching identity fails closed with `LOCK_IDENTITY_MISMATCH` and the container is not removed.

A colliding lock is only removed by exact 64-hex container id when the owner is local and the kernel proves it exited (boot id changed, PID gone, or PID start time changed). A live or `SIGSTOP`-paused local process, or a lock owned by another host (`DOCKER_HOST`), fails closed as `LOCK_HELD` or `LOCK_REMOTE`; a remote dead lock is released only by the operator with `deploy-local.sh authority unlock --lock-id <id> --lock-token <token>`. An unreachable Docker daemon fails closed with `DAEMON_UNREACHABLE` and nothing is written.

The second anchor is the always-running container `mega2-auth-${project_name}` mounting the labelled volume `mega2-auth-${project_name}` read-only at `/var/run/mega2-authority-pin`. Creating them is a claim state machine guarded by the private `0600` `.claim-intent.json` (written before any Docker object and removed only after the manifest is durably written): `Prefix 0a` creates both objects cleanly, `Prefix 0b` recreates the container over an already labelled volume, `Prefix 0c` starts a stopped matching container, and `Prefix 1` writes the manifest for already running anchors. An existing unlabelled or foreign-labelled `mega2-auth-${project_name}` volume, or anchors found without a manifest or claim intent, fail closed with `AUTHORITY_CONFLICT` and the original volume is preserved byte for byte.

### Read-only inspection and adoption separation (DL-15)

Every write entry first calls the operation-indexed, strictly read-only `inspect_local_write_authority(manifest, op, read_only=True)`. It never writes `.claim-intent.json`, never creates `mega2-auth-*` and never rewrites the manifest; it returns `v1_ready`, `adopt_legacy`, `adopt_schema0` or `resume_claim_intent`, or fails closed with the state-machine error. Ordinary write operations (`deploy`, `start`, `rebuild`, `backup`, `restore`, `update`) allow the clean active state and `cutover_committed`, and block pending or frozen states (`active_grant != null`, `cutover-frozen`, `migrated-out`, `revoke_unfreezing`, `PENDING`, `committing`, `REVOKED`). Read-only operations (`status`, `update_check`, `show_grant_pubkey`) are allowed in every state.

`quick` or `确认` first persists the edited state, then starts a real deployment. When the installer is the built `deploy-local.sh`, the hub drives the interactive wizard on a terminal and accepts the default menu answers so `apply_stack` runs. A stub installer used by tests still receives `--non-interactive --yes`. A non-zero installer exit is printed and propagated. The hub does not report success when the installer fails.

`secret [key]` checks the key before prompting. Supported keys are the managed service credentials in `secrets_mgr.BINDINGS`, their schema aliases, and `secrets.push_token`. Other secret rows, including `test.password` and the external database URLs, are refused before any hidden prompt. A write is refused until a complete managed generation exists, so a first-time password edit cannot create a partial `postgres.env`. After that generation exists, the hub updates every shared copy under the install lock, rewrites database DSNs when `database.password` changes, and rolls every touched file back if a later write or `saved_values` check fails. The installer must accept the resulting store. Changing a password already initialized inside a running PostgreSQL volume still requires the installer's `--regenerate-secrets` rotation; the hub keeps the stored generation coherent and does not claim that a live database password was altered. Empty input keeps the credential. `HUB_SECRET_FILE` remains an explicit test override for the destination path.

Only after all caller-side read-only prechecks pass does `commit_local_write_authority_adoption` perform the claim (`inspect_local_write_authority` -> `.claim-intent.json` -> `mega2-auth-*` volume and container -> `deployment-manifest.json` -> remove intent). A `DL-06` `schema=0` deployment keeps its `.mega2-scope.json` and bind owner markers `.mega2-owner-{role}-{sha256(realpath)[:12]}.json` even after `wipe --confirm-wipe` removed business containers and volumes, so the next entry adopts it as `adopt_schema0`, verifies every marker against its bind parent and upgrades it to manifest `v1`.

## 24. Durable authority manifest v1 (DL-15)

The authority root is `$DEPLOY_DIR/secrets/$PROJECT`. Its single mutable decision record is `deployment-manifest.json`, schema version 1. Every rewrite goes through `sync_manifest_durable`: write a private temporary file, fsync that file, `os.replace` it onto `deployment-manifest.json` with mode `0600`, then fsync the parent directory. On macOS the file and directory sync uses `F_FULLFSYNC` and falls back to `fsync`. If the parent sync fails after `os.replace`, `.manifest-sync-pending` stays in place. A later `sync_manifest_durable` with no new document re-syncs the published file and directory and clears the marker. Until that reconcile finishes, every irreversible write is refused with `MANIFEST_DIR_SYNC_REQUIRED`. A second directory-sync failure leaves the same block in place. `./deploy-local.sh manifest reconcile` finishes that durable write. Reconcile refuses a missing project directory and creates neither the directory nor `.lock`.

The manifest never stores a plaintext credential. A credential key, including `REDIS_PASS`, or an assignment whose key is a credential name, is refused with `MANIFEST_PLAINTEXT_CREDENTIAL` and the previous file bytes stay unchanged. `pinned_images` accepts only a role string or an object whose fields are `image`, `digest`, `id`, `platform`, and `reference`.

When a claim intent is in flight (`.claim-intent.json` with `phase: claiming`) and the `mega2-auth-${project_name}` volume exists but carries no `com.mega2.authority_schema` label, both the `Prefix 0d` case (a matching `mega2-auth-${project_name}` container is still mounting the unlabelled volume) and the `Prefix 0e` case (only the orphan unlabelled volume remains after the container was pruned) fail closed with `AUTHORITY_UNPROVEN_VOLUME`. `deploy-local.sh` never runs `docker volume rm` automatically in either case and leaves the volume content unchanged; inspect the volume read-only and remove it manually only after confirming it holds no data from another owner, or rerun with a different `-p` project name.

Every write and maintenance entry first calls the residual fence guard after taking the lock. Leftover `*-fence-state.json` files (`backup-fence-state.json`, `update-fence-state.json`, `restore-fence-state.json`, `pre_freeze_state.json`), orphan `$AUTHORITY_ROOT/rollback-compose-*.yml` or `candidate-compose-*.yml` files and orphan `mega2-rollback/<project>/*` or `mega2-candidate/<project>/*` image tags raise `RESIDUAL_FENCE_STATE` and exit with zero writes. Only the matching entry may re-enter its own fence state (for example `update` with `update-fence-state.json`, or a `migrate*` entry with `pre_freeze_state.json`). A re-entering operation restores the recorded 11-field snapshot (`restart_policy`, `max_retry_count`, `was_running`, ...) and never snapshots the `restart=no` barrier of an interrupted run as the original policy.

A write entry resolves the anchor image with `resolve_anchor_image` and starts the runtime lock container `mega2-lock-${project_name}` with `--restart=always`. The lock is accepted only when that container is running and its restart policy is `always`. The durable anchors are the running `--restart=always` container `mega2-auth-${project_name}` and the labelled volume of the same name, mounted read-only at `/var/run/mega2-authority-pin`. After adoption, `authority-compose.override.yml` records `mega2-auth-${project}:/var/run/mega2-authority-pin:ro` and `external: true`. The installer attaches that file to `docker compose`, so the rendered mega2 service declares the read-only pin mount.

`inspect_local_write_authority(manifest, op, read_only=True)` is pure and read-only. It indexes the check by `op` and verifies both anchors. It does not create files or Docker objects. `commit_local_write_authority_adoption` runs only after every caller read-only precheck has passed. The first claim writes `.claim-intent.json` before the anchors. `Prefix 0a` is intent only, `Prefix 0b` is the labelled volume, `Prefix 0c` is a stopped auth container, and `Prefix 1` is both anchors with no manifest. Resume keeps the intent `deployment_id`. After the manifest is committed, a residual intent for that same id is removed. A conflicting local authority record is refused during inspection, before any intent or Docker anchor is created. Resume accepts a local record only when it matches the in-flight intent. Authority roots are compared by `realpath`, so a symlink and its target name the same deployment.

A `DL-06` deployment marked `schema=0` is adopted only when `.mega2-scope.json` and the bind owner markers still match the live disk. A stopped legacy stack is adopted from on-disk evidence: a listed credential or Compose file, or any `*.env` file when no Compose file exists. If a Compose file declares a different project name, that disk evidence is rejected. A running legacy or `schema=0` stack also requires the DL-33 live probe. The probe merges `secrets_mgr.saved_values` so the installed `database.password` is used; option-schema values leave that password unset. An external PostgreSQL stack has no local postgres container, so the probe uses the read-only external verifier instead of `live_probe`.

`wipe` keeps the authority anchors and the scope marker so a later deploy can adopt the retained `schema=0` evidence. Wipe, including the interactive wizard path that runs `docker compose down -v`, takes the write-authority session. A pending sync marker or a frozen challenge state refuses the wipe before volumes are removed. A v1 wipe also refuses a business volume whose `com.mega2.authority_root` names another deployment, and the wipe runner is not called. `--regenerate-secrets` resolves the project, including a legacy default project, before the lock is taken; if the resolved project changes while the lock is held, regeneration stops. External install runs the full read-only storage and credential precheck, including `_inspect_external_dry_run_storage`, before adoption, and `--unset` keys still reach the install persistence step. `manifest reconcile` and the write session treat a missing `ps` as unknown process evidence rather than raising.

`deploy-local.sh status` (alias `manifest status`) compares the live containers with `deployment-manifest.json` without writing anything. For every pinned service it reports one classification: `in_sync`, `pinned_image_missing`, `current_tag_missing`, `current_tag_redirected`, `container_missing`, `image_id_drift` or `config_ref_drift`, plus the pinned image id and the live container image id.

`deploy-local.sh authority repair` audits every existing authority artifact (manifest, `.mega2-scope.json`, bind owner markers, `.mega2-authority.json`, claim intent, `mega2-auth-*` volume and container labels) for the same `(deployment_id, authority_root)`. Only when every artifact agrees does it rebuild the running `mega2-auth-${project_name}` container and its labelled volume; any conflict raises `AUTHORITY_CONFLICT` with zero repairs and zero mutations.

`deploy-local.sh authority unlock --lock-id <64-hex-id> --lock-token <64-hex-token>` checks the exact container id and the `com.mega2.lock_token` label before removing the lock by id (never by name). A lock owned by the current host whose PID still exists, including a `SIGSTOP`-paused process, is refused with `LOCK_HELD`; a token mismatch is refused with `LOCK_TOKEN_MISMATCH` without removing anything.

### Digest-first first deploy and project-owned image tags (DL-87)

When a first deploy has no `pinned_images`, `deploy-local.sh` never runs `docker compose pull` against a shared floating `:latest` reference. For every service it resolves the immutable target-platform `<repo>@sha256:<digest>` (through the registry resolver; the `missing` policy may keep an already-present safe local target, while `always` always queries the remote digest), writes a private `0600` `$AUTHORITY_ROOT/candidate-compose-<tx_id>.yml` fixing `image: <repo>@sha256:<digest>` and `pull_policy: missing`, and pulls only through that candidate compose. The pulled image id is then tagged as the project-owned `mega2-active/<project>/<service>:current`; the candidate compose file is removed afterwards.

`$AUTHORITY_ROOT/pinned-images-override.yml` is then written atomically (`0600`) with one entry per runtime service:

```yaml
services:
  mega2:
    image: mega2-active/<project>/mega2:current
    pull_policy: never
```

The manifest records `manifest.pinned_images[service]` with the original `image_ref`, the resolved `image_id`, the digest and the repo digest. The whole first-deploy flow never rewrites or retags the shared floating `:latest` reference of the host; only `mega2-active/<project>/<service>:current` tags are created or moved.

Once all pinned services match the configured `image_ref` (even when another project on the same daemon refreshed `:latest`, or the user passed `deploy --pull always` or `--pull missing`), `deploy-local.sh` omits the explicit `docker compose pull` and downgrades the CLI argument of every `compose up` to `--pull never`, mounting `-f $AUTHORITY_ROOT/pinned-images-override.yml`. The `deploy`, `start` and `rebuild` subcommands are all registered in the operations table and all downgrade to `--pull never`; none of them can leave an explicit pull enabled for a pinned deployment.

### Image drift guard and project tag recovery (DL-120)

Before any pull or container change, a regular entry (`deploy`, `start`, `rebuild`) compares the configured image references with `manifest.pinned_images`. If a pinned service's configured `image_ref` differs from the pinned `image_ref` and `--accept-image-drift` was not passed, the entry fails closed with `IMAGE_DRIFT_BLOCKED` before touching the registry or Docker. Until `DL-77` unlocks `update`, the error message only points at `--accept-image-drift`; it never suggests a disabled `update` command.

When the configured reference still matches but the local project tag `mega2-active/<project>/<service>:current` was pruned, `deploy-local.sh` restores it in place by tagging the surviving local `pinned_image_id` as `mega2-active/<project>/<service>:current`. The shared floating `:latest` tag of the host is never inspected, moved or retagged during this recovery. If the pinned image id itself was also pruned away, the entry fails closed with `PINNED_IMAGE_MISSING` and prints the immutable recovery command `docker pull <repo>@sha256:<digest>`; it never pulls automatically.

A local `:current` tag that already exists but points to an image id other than `pinned_image_id` is also refused with `IMAGE_DRIFT_BLOCKED` unless `--accept-image-drift` is given.

### Drift acceptance, re-pinning and profile expansion (DL-104)

Passing `--accept-image-drift` re-pins the drifted services by digest: for each target the remote `<repo>@sha256:<digest>` is resolved, pulled through the private `candidate-compose-<tx_id>.yml`, and the pulled image id is tagged as `mega2-active/<project>/<service>:current`. `manifest.pinned_images` and `$AUTHORITY_ROOT/pinned-images-override.yml` are updated for the re-pinned services only; the shared floating `:latest` reference is never modified during the whole re-pin flow.

When a pinned deployment changes shape (for example `storage-only -> megaui` adds `megaui-next`, `website-db-init` and `views`), the new services have no `pinned_images` entry. Without `--accept-image-drift` the entry fails closed with `UNPINNED_SERVICE_DRIFT` before any pull or container change and points at `--accept-image-drift`. With `--accept-image-drift` only the new or drifted services are resolved by `@sha256`, pulled digest-first, tagged `:current` and recorded in `manifest.pinned_images`; already pinned services keep their image ids and tags.

A local `mega2-active/<project>/<service>:current` tag that points to an image id other than `pinned_image_id` is refused with `IMAGE_DRIFT_BLOCKED` unless `--accept-image-drift` is passed. When another project B on the same daemon refreshes the shared `:latest` tag, a pinned project A keeps running and planning with its own `:current` image id and `--pull never`; project A never inspects, retags or pulls `:latest`.

The pinning and bypass contract applies to every command line built by `deploy-local.sh`. Running a bare `docker compose up` outside `deploy-local.sh` without `-f $AUTHORITY_ROOT/pinned-images-override.yml` is outside that contract: only the installer constructs the pinned override, mounts it and downgrades the CLI argument to `--pull never`.

The `--pull never` downgrade was verified against real, non-stub Docker Compose: `docker compose up --no-start --pull never` on a service declared with `pull_policy: always` creates the container without any pull, while the control `docker compose up --no-start --pull always` on the same compose file attempts to pull the unreachable registry reference and fails.
### Post-deploy read-only test matrix (DL-16)

`scripts/deploy_local/py/test_runner.py` runs the read-only whitelist. The default mode is `read-only`. The matrix is built from the effective configuration loaded through `config_loader` and `deploy-state.json`. A feature value of the string `false` stays disabled. On Linux the core probe uses `http://127.0.0.1:8000` unless `ports.mega2_http` was set explicitly. On macOS the published core port is `9000`.

The public command `./deploy-local.sh test` is still parsed by `scripts/deploy_local/py/app.py` and `scripts/deploy_local/sh_00_base.sh`. Those two files are outside this card write set and stay unchanged, so the public CLI still rejects `test --mode=read-only`. The in-set entry is `dl_test_cli` in `scripts/deploy_local/sh_40_ops.sh`, which runs `test_runner.py`.

Registered read-only routes used by the suite:

| Probe | Source |
|---|---|
| Health | `GET /api/v1/status` returns the JSON string `http ready` |
| OpenAPI | `GET /api/openapi.json` |
| Git | one `GET /{project}/info/refs?service=git-upload-pack` with `Git-Protocol: version=2` |
| Traces | `GET /api/v1/traces/capabilities` only when `traces.enabled` is true, and only with an authorization token |

Mega2 does not register `GET /api/v1/health`, `GET /api/v1/repos`, `GET /api/v1/users`, `GET /api/v1/refs`, or `GET /api/v1/tombstones`. Repository, user, ref, and tombstone growth is measured from a complete snapshot of `git_repo`, the usernames on `access_token` and `ssh_keys`, `mega_refs`, and `mega_ref_tombstones`. The snapshot is taken before the first probe and again after the last probe. A missing page, a stalled cursor, or an incomplete listing fails the run. Any method outside `GET`, `HEAD`, and `OPTIONS` is refused before the request is sent. Redirects are refused.

A module that is not enabled prints `SKIP(reason)`. This card does not run the later scope filter, the deploy hook, or the external TLS group.
### Scope-filtered post-run snapshot (DL-127)

The post-run comparison keeps only rows inside the `dltest-` test scope. A row is in scope when that prefix appears in its identity or in one of its string fields, including a ref named `refs/heads/dltest-…`. Foreign rows that appear during the run are counted in `ignored` and do not fail the run. An in-scope row that appears or disappears fails the run. The ignored count is printed in the human summary as `# ignored N foreign row(s)` and is also present in the JSON summary, including when the run fails.

The snapshot covers `mega_refs`, `mega_ref_tombstones`, user identities, and `git_repo`. It is captured before the probes and again after them. Every page is read. A missing `items` list fails closed. A foreign row that moves across a page boundary is not reported as in-scope growth.

### Default post-deploy read-only hook (DL-56)

A successful wizard deploy reaches `print_install_summary` only after the health checks, optional provisioning, SSH check, and gateway start. The in-set adapter in `scripts/deploy_local/sh_40_ops.sh` runs `test --mode=read-only` at that point. A failing matrix returns a non-zero exit code. The hook does not stop containers, restart services, or remove volumes.

`MEGA2_POST_DEPLOY_TEST=off` and `SKIP_POST_TEST=1` skip the probes. The sourced adapter also accepts `--skip-post-test`. A skipped run is written to the existing authority manifest. The public commands `./deploy-local.sh --skip-post-test` and `./deploy-local.sh test --post-deploy` are still parsed by the unchanged `app.py` and `sh_00_base.sh`, which are outside this write set, and those commands are rejected there.

Each case result is emitted as an NDJSON v1 record with `schema_version` 1, `event` `test.result`, and the run ends with `test.summary`. The deployment `EventBus` constructor is not used: `events.py` is outside this write set, and that constructor requires a secrets redactor this tree does not ship. The summary is written with `sync_manifest_durable` into an existing `$AUTHORITY_ROOT/deployment-manifest.json`. The hook does not create a manifest. A missing manifest fails the writeback. The read-modify-write holds an exclusive lock, checks the deployment identity, and keeps a replace failure distinct from `MANIFEST_DIR_SYNC_PENDING` on `.manifest-sync-pending`. `--post-deploy --dry-run` is rejected before any probe or write. The matrix comes from the effective deployment settings.

### External TLS gateway read-only group (DL-30)

When `access=external`, the read-only matrix adds a TLS boundary group. The connect host, Web port, object port, SNI, Host header, and CA path come from the plan or from the effective deployment state. The Web checks use `ports.gateway_web` and `/api/health`. MegaUI answers `/` with `302`; a verified handshake is enough for the trust row, and `/` may return `200` or `302`. Object health uses `ports.gateway_object`. In `storage-only` mode only the Web vhost row is `SKIP(storage-only-no-web)`.

Without `ca_file`, the system trust roots must complete the handshake. With `ca_file`, the supplied CA must complete the handshake. When the supplied CA is private, the system roots must refuse it with `certificate-verify-failed`. A publicly trusted `ca_file` may still be accepted by the system roots. A connect error or another TLS error is not a refusal. The client requires a peer certificate, checks the SAN, and does not fall back to the common name. An unlisted hostname must fail with a hostname mismatch, not with an unrelated chain error. A wrong `Host` on a verified session must return `421`. `/api/internal` on the Web port must return `404` in `megaui` mode. Plaintext on the TLS listener must return `400`. Nginx maps status `497` to `400`.

The client records the `Host` header it sends, including the port. That value is not upstream evidence. When the connector reports `upstream_host`, it must equal the sent header. Otherwise the active gateway `default.conf`, resolved from the Compose mount of `/etc/nginx/conf.d/default.conf` or from `targets.gateway_config`, must pass `Host $http_host` on the object server location `/_mega_gateway_health`. A Host line that appears only on the Web server does not count. When both observations exist they must agree. When the connector reports `upstream_plaintext_count`, the count must be 0. A missing count is unavailable evidence, not a verified zero. The live client cannot see the upstream counter.

`dl_external_probe` is available only after `scripts/deploy_local/sh_40_ops.sh` or the bundled installer is sourced. It accepts the connect host, port, optional CA file, `--sni`, `--host-header`, `--web-port`, `--object-port`, `--mode megaui|storage-only`, and `--gateway-config`. `--mode storage-only` probes only the object listener. A failed probe returns non-zero. A non-numeric port returns `EXTERNAL_PORT_INVALID`. `./deploy-local.sh test --external-probe` stays rejected by the unchanged public dispatcher. Auto-CA leaves issued by this tree include `authorityKeyIdentifier`. A leaf issued earlier without that extension fails strict verification and must be reissued. The client is not relaxed.

### Reversible-write matrix (DL-17)

The in-set adapter `dl_test_reversible` runs `test --mode=reversible-write`. The public command `./deploy-local.sh test --mode=reversible-write` stays closed with error code `REVERSIBLE_WRITE_NOT_YET_ENABLED` and exit code 78 until DL-128. Extra public flags, including `--dry-run` and `--json`, are rejected earlier by the unchanged `app.py` parser with `UNKNOWN_ARGUMENT` and exit code 2. The shape matrix is printed by `dl_test_reversible --dry-run --json`, which does not send requests. The post-deploy hook never selects this mode.

Authentication is per route. Tag, webhook, and OCI upload send `Authorization: Bearer`. Access-token generate, list, and delete use the Mega2 `LoginUser` cookie session in `auth.cookie`. A Bearer token alone does not authenticate the token routes. SSH and GPG also use that cookie session and stay deferred to DL-128. A missing Bearer credential is `SKIP(auth-required)`. A missing cookie on a token row is `SKIP(session-required)`. String `false` keeps a feature disabled. A non-string credential is treated as absent.

| Shape | Auth | Resource | Decision |
|---|---|---|---|
| `megaui` | Bearer | tag | run |
| `megaui` | none | tag | `SKIP(auth-required)` |
| `megaui` | cookie | access token | run |
| `megaui` | Bearer only | access token | `SKIP(session-required)` |
| `megaui` | Bearer | webhook | run |
| `megaui` | Bearer | OCI upload | run when `oci` is enabled, otherwise `SKIP(oci-disabled)` |
| `megaui` | any | SSH key | `SKIP(ssh-disabled)` or `SKIP(deferred-dl-128)` |
| `megaui` | any | GPG key | `SKIP(gpg-disabled)` or `SKIP(deferred-dl-128)` |
| `storage-only` | Bearer | webhook | `SKIP(storage-only-no-webhook)` |
| `storage-only` | cookie | access token | run only when OCI, user tokens, and `website_api_base_url` are all set; otherwise `SKIP(storage-only-no-user-tokens)` |
| `storage-only` | any | SSH key | `SKIP(ssh-disabled)` or `SKIP(storage-only-no-ssh)` |
| `storage-only` | any | GPG key | `SKIP(gpg-disabled)` or `SKIP(storage-only-no-gpg)` |

| Resource | Create | Delete | Locator | Delete status | Auth |
|---|---|---|---|---|---|
| tag | `POST /api/v1/tags` | `DELETE /api/v1/tags/{name}` | tag name | 200 | Bearer |
| access token | `POST /api/v1/user/token/generate` | `DELETE /api/v1/user/token/{key_id}` | numeric id from the masked list | 200 | cookie |
| SSH key | `POST /api/v1/user/ssh` | `DELETE /api/v1/user/ssh/{key_id}` | numeric id | 200 | cookie, deferred |
| GPG key | `POST /api/v1/gpg/add` | `DELETE /api/v1/gpg/remove` | `key_id` | 200 | cookie, deferred |
| webhook | `POST /api/v1/webhooks` with `active: false` and no `name` | `DELETE /api/v1/webhooks/{id}` | numeric id | 200 | Bearer |
| OCI upload | `POST /v2/{repo}/blobs/uploads/` | `DELETE /v2/{repo}/blobs/uploads/{uuid}` | UUID | 204 | Bearer |

An intent line is written to `test-intents.ndjson` in the project directory (`targets.intent_root` or `state_dir`). The directory mode is `0700` and the file mode is `0600`. Each asset carries a unique `dltest-` marker. The line is fsynced before the create is sent. Duplicate assets are refused. The log is not the process working directory. A failed append is truncated to the previous length. After a hard kill, truncate the log to the last complete newline before the next run. A failed `CommonResult` (`req_result` not true) or a tag create that echoes a different name does not authorize a delete. Token ids are resolved from a successful `GET /api/v1/user/token/list` envelope using Mega2's masked form (`plaintext[:7] + "-******-" + plaintext[32:]` when the token is ASCII and at least 32 characters). The constant `******`, an unenveloped list, and more than one matching row are refused. The plaintext stays out of console text.

### Independent absence probe, three-state report and signal cleanup (DL-57)

Absence of a deleted test asset is proven by an independent reader, never by the same response that performed the delete. `--keep-test-data` retention marking and any zero-residue claim stay with DL-128. This card does not open the reversible-write CLI gate. The public command `./deploy-local.sh test --mode=reversible-write` remains closed with `REVERSIBLE_WRITE_NOT_YET_ENABLED`.

`independent_probe` builds a controlled read-only `SELECT count(*)` only for the verified SQL tables. `gpg_key.rs` supplies the locator and filters `user_id` (text), `key_id`, and `fingerprint`. `oci_upload.rs` supplies `uuid` and `repo_name`. Tag, token, SSH, and webhook absence is checked through paginated listings with exact locators: tag `name`, token and webhook numeric `id`, and SSH `finger`. Observed database identity is taken only from `reader.identity()` and includes the database name, instance id, and host. A caller-supplied identity cannot override that connection. The expected identity must be established independently; the reader is never compared with itself. Missing read-only credentials, a probe query failure, the wrong database, the same database name on another instance, and the same name on another host all degrade to `UNVERIFIED_MANUAL_CHECK`. The same target, filters, and recorded instance are used for the pre-delete visibility check, which requires a positive count of at least 1, and for the post-delete probe. An OCI upload probe binds both `uuid` and `repo_name`. A row that was not shown on that instance before delete is not reported as `VERIFIED_ABSENT`.

Listing verification is bounded by `MAX_PROBE_PAGES = 100` and terminates on the cursor. Tag listings send `path=/`. Token, SSH, webhook, and tag pages honor `page`/`per_page`, a `next` cursor, and an integer `total`. A repeated cursor, a non-2xx page, a failed `req_result`, a malformed locator type, a missing or non-integer `total` on a full page, and a decode error are refused. A surviving asset on a later page is residue and fails the run. Residue is a separate diagnostic; it is not a fourth public report state.

The structured cleanup report uses exactly three public states: `VERIFIED_ABSENT`, `SKIP`, and `UNVERIFIED_MANUAL_CHECK`. Each operational outcome contributes one attributable row. Fixture probes stay outside that accounting. Counts are derived from those rows. A missing reader or a manual state is never reported as pass. An incomplete run exits non-zero.

On `SIGINT` or `SIGTERM`, `dl_test_reversible` arms `dl_test_arm_cleanup` even when `DL_TEST_INTENT_ROOT` is unset, using the resolved project state directory. The trap calls `dl_ops_cleanup_pending`, which runs the in-set runner `--signal-cleanup` with `--state-dir` and, when set, `--config` / `DL_TEST_CONFIG`. Cleanup re-reads the `0700` intent directory and the regular private log, refuses a symlink or a non-`0700` directory, and considers only `dltest-` assets whose project and locator match the recorded intent. Resolved locators are appended after create, later rows are folded under the lock, and a successful normal delete retires the intent. The production path obtains a real contract deleter. Replay is deferred until the journal lock is free, and a repeated signal does not start a second worker. HTTP `404` is accepted only from the status code, never from exception text or from a `404` substring in an asset name. A `500` leaves the asset unresolved. If no deleter exists, the command fails closed and reports the assets as unresolved. Confirmed completion is appended as `{"asset": ..., "done": true}`, so a second run performs zero duplicate deletes. The trap still chains `cleanup_tmp`.

### Unproven volumes and residual fence guards (DL-58)

When a claim intent is in flight (`.claim-intent.json` with `phase: claiming`) and the `mega2-auth-${project_name}` volume exists but carries no `com.mega2.authority_schema` label, both the `Prefix 0d` case (a matching `mega2-auth-${project_name}` container is still mounting the unlabelled volume) and the `Prefix 0e` case (only the orphan unlabelled volume remains after the container was pruned) fail closed with `AUTHORITY_UNPROVEN_VOLUME`. `deploy-local.sh` never runs `docker volume rm` automatically in either case and leaves the volume content unchanged; inspect the volume read-only and remove it manually only after confirming it holds no data from another owner, or rerun with a different `-p` project name.

Every write and maintenance entry first calls the residual fence guard after taking the lock. Leftover `*-fence-state.json` files (`backup-fence-state.json`, `update-fence-state.json`, `restore-fence-state.json`, `pre_freeze_state.json`), orphan `$AUTHORITY_ROOT/rollback-compose-*.yml` or `candidate-compose-*.yml` files and orphan `mega2-rollback/<project>/*` or `mega2-candidate/<project>/*` image tags raise `RESIDUAL_FENCE_STATE` and exit with zero writes. Only the matching entry may re-enter its own fence state (for example `update` with `update-fence-state.json`, or a `migrate*` entry with `pre_freeze_state.json`). A re-entering operation restores the recorded 11-field snapshot (`restart_policy`, `max_retry_count`, `was_running`, ...) and never snapshots the `restart=no` barrier of an interrupted run as the original policy.

### Status, authority repair and unlock (DL-58)

`deploy-local.sh status` (alias `manifest status`) compares the live containers with `deployment-manifest.json` without writing anything. For every pinned service it reports one classification: `in_sync`, `pinned_image_missing`, `current_tag_missing`, `current_tag_redirected`, `container_missing`, `image_id_drift` or `config_ref_drift`, plus the pinned image id and the live container image id.

`deploy-local.sh authority repair` audits every existing authority artifact (manifest, `.mega2-scope.json`, bind owner markers, `.mega2-authority.json`, claim intent, `mega2-auth-*` volume and container labels) for the same `(deployment_id, authority_root)`. Only when every artifact agrees does it rebuild the running `mega2-auth-${project_name}` container and its labelled volume; any conflict raises `AUTHORITY_CONFLICT` with zero repairs and zero mutations.

`deploy-local.sh authority unlock --lock-id <64-hex-id> --lock-token <64-hex-token>` checks the exact container id and the `com.mega2.lock_token` label before removing the lock by id (never by name). A lock owned by the current host whose PID still exists, including a `SIGSTOP`-paused process, is refused with `LOCK_HELD`; a token mismatch is refused with `LOCK_TOKEN_MISMATCH` without removing anything.

### Absence probe and signal cleanup (DL-57)

`independent_probe` builds a read-only `SELECT count(*)` for `gpg_key` (`user_id`, `key_id`; see `gpg_key.rs`) and `oci_upload` (`uuid`, `repo_name`; see `oci_upload.rs`). Missing credentials, a query failure, the wrong database, and the same name on another host or instance are `UNVERIFIED_MANUAL_CHECK`. A row that was not shown before delete is not reported as `VERIFIED_ABSENT`. Tag listings send `path=/`. Pages stop at `MAX_PROBE_PAGES` (100) and reject a non-2xx response. The report states are `VERIFIED_ABSENT`, `SKIP`, and `UNVERIFIED_MANUAL_CHECK`. `SIGINT` replays the `0700` intent log. A 404 on replay means the asset is already absent. The synthetic signal case uses a private log and does not retire operational intents. Executing the public CLI and the zero-residue policy stay with DL-128. There is no production SQL connection in this card: without an injected read-only reader the SQL evidence stays manual.

### Reversible-write unlock, key deletion and retention (DL-128)

The public `./deploy-local.sh test --mode=reversible-write` entry stays closed with `REVERSIBLE_WRITE_NOT_YET_ENABLED`. The preserved DL-57 dispatcher still owns that public route, including `--dry-run`. Execution is the sourced adapter `dl_test_reversible`, which sets `DL_REVERSIBLE_ADAPTER=1` and runs the runner. `dl_test_reversible --dry-run --json` prints the matrix and sends nothing. The post-deploy hook never selects this mode.

SSH deletion generates a fresh Ed25519 key for the run, posts `{title, ssh_key}` to `POST /api/v1/user/ssh`, matches the server `finger` on `GET /api/v1/user/ssh/list`, and deletes `DELETE /api/v1/user/ssh/{id}`. The private half is discarded. GPG deletion generates a fresh public key, records `key_id` in the intent before `POST /api/v1/gpg/add`, reads `key_id` from `GET /api/v1/gpg/list`, and sends `DELETE /api/v1/gpg/remove` with `{"key_id": ...}`. A delete that is not resolved by fingerprint or `key_id` is a failure. A missing locator is `unresolved`, not a crash.

`--keep-test-data` is accepted only for a non-dry adapter run. Created assets stay, a `kept: true` marker is written, and the summary records `KEEP_TEST_DATA_RETAINED` with `zero_residue_claim: false`. An in-run `SIGINT` or `SIGTERM` leaves kept assets in place. `dl_test_reversible_keep_data` is the retention entry. Explicit `--signal-cleanup` removes kept assets. A failed delete stays pending. A second cleanup issues no delete.

The read-only default transport is unchanged. The urllib transport is used only for an adapter reversible-write run, and it returns raw response bytes. `run-context.json` stores run id, project, account, and target. It does not store the bearer token. The file is written atomically, mode `0600`, and a symlink is refused. A conflicting run, target, project, or account is rejected.

The SQL reader uses `database.name`, `database.instance_id`, `database.host`, and `database.readonly_dsn`. The expected identity is that configured name plus host or instance. The reader observes `current_database()` and the server address; it cannot supply the expected identity. `database.instance_id` must match that observed address, or the database name when the address is empty. A wrong database, the same name on another host, a query failure, and absent read-only credentials are each `UNVERIFIED_MANUAL_CHECK`. Fixture self-tests use a private log and are outside the operational counts.

### Full-disposable isolated stack (DL-18)

The public `./deploy-local.sh test --mode=full-disposable` route stays `UNKNOWN_SUBCOMMAND`. The sourced adapter `dl_test_disposable` sets `DL_DISPOSABLE_ADAPTER=1`. Dry-run prints the matrix and creates nothing. A non-dry run generates a fresh `dltest-` project, treats `DL_DISPOSABLE_ROOT` only as a parent, and deletes only the private child this run allocated. `compose up` is marked attempted before the process starts, so a failed or interrupted start still runs `compose down -v`. The Compose file stays until down succeeds. Cleanup does not re-enter. Production files and the external sentinel are read again after destroy. Inventory includes `.env` `MEGA_DATABASE__EXTERNAL_PORT`, plan-level `database.external_mega2_url`, and the other effective sources. The rendered stack sets `MEGA_DATABASE__DB_TYPE`, `MEGA_DATABASE__DB_URL`, `MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID`, `MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY`, `MEGA_REDIS__URL`, and mega2 `command: ["service", "http", "--host", "0.0.0.0", "-p", "8000"]`. `rustfs-init` creates the `dltest` bucket. Readiness waits for `/api/openapi.json` or `/api/v1/status`. `storage-only` skips the review cases. Review calls `POST /api/v1/cl/list` and `GET /api/v1/push-queue/snapshot`. OCI calls `GET /v2/`. The blank-schema case counts public tables. A schema default port does not count as a production inventory. `--config` binds `config_dir` so `.env` and `deploy-state.json` are read. Residue checks containers and volumes for the `dltest-` project. A signal during startup or teardown finishes `compose down -v` before exit. The adapter forwards `INT` and `TERM` to the runner. `DL_DISPOSABLE_COMPOSE_STUB` is refused on the production runner.

#### Locked download and pull attribution (DL-12)

A compose download takes an exclusive lock, writes a per-run `.part`, checks the length, and replaces the destination only after the bytes are durable. Progress events use the `compose.` prefix and include a byte rate. `total` stays null when Content-Length is missing. The first deploy reads the platform `@sha256` digest. When Compose has no `--policy` and the policy is missing, an image that already exists locally is kept. A cache line that names more than one image, or none, is attributed `unknown`. Retry exhaustion does not delete containers. A pinned image with no drift uses action `omit-pull` and does not build a pull argv. The installer exposes it as `./deploy-local.sh download --url <url> --dest <path>` and `./deploy-local.sh download plan-pull --images <a,b> --policy <policy>`.

#### Pinned start without an explicit pull (DL-126)

Download progress, retry, `@sha256` candidate-compose delegated pull, the old Compose fallback without `--policy`, and pinned `omit-pull` stay in force. When every pinned image matches and there is no drift, `up` and start add `--pull never` and omit the explicit pull. The installer exposes it as `./deploy-local.sh download plan-pull --images <a,b> --policy <policy> --pinned <file>`.

#### Deploy watch matrix (DL-13)

`up` output is drained without blocking the poll loop. The watcher reads `docker compose ps --all --format json`, accepting a JSON array or NDJSON, and matches a container by its exact id. `website-db-init` exit 0 is Completed. `rustfs-init` treats any early exit, including exit 0, as failure, and running plus healthy as Running/Healthy. A downstream service that is not ready is labeled `Waiting for {dependency}`. Triage places the blocking upstream cause before the blocked downstream service. A global timeout terminates and reaps every child. Volumes are not deleted. The installer exposes it as `./deploy-local.sh watch --timeout <seconds>`.

## 9. Deployment authority manifest and image pinning

#### Post-deploy read-only test matrix (DL-16)

`./deploy-local.sh test` defaults to `--mode=read-only`. A read-only run derives its whitelist from the effective configuration, so it only executes the probes whose modules are actually deployed. Cases for a module that is not enabled report a structured `SKIP(<reason>)` line instead of a silent pass; the reason is part of the machine readable summary as well.

Every probe is issued through the read-only client. Only `GET`, `HEAD` and `OPTIONS` are on the method whitelist; any other verb is refused locally before a request could reach the instance, so a read-only run never sends `DELETE` to a live deployment.

- `http.health`, `http.openapi`, `api.repos` read the health endpoint, the OpenAPI document and a bounded repository listing.
- `git.capabilities` requests `/project.git/info/refs?service=git-upload-pack` with `Git-Protocol: version=2`, which answers with the pure v2 capability advertisement; refs are never requested and no `ls-refs` command is sent.
- `git.refs` and `git.tombstones` compare the scoped ref and tombstone listings before and after the Git probe: neither gains a row.
- `traces.capabilities` calls the authorized `/api/v1/traces/capabilities` route only when Traces is enabled; otherwise it reports `SKIP(traces-disabled)`.
- `scope.user.delta` snapshots the users inside the test scope before the core probes and proves zero growth afterwards.

`./deploy-local.sh test --mode=read-only --dry-run --json` prints the whitelist matrix (decision, group, module, reason per case) without any request and without writing to the instance. The runner adapters live in `scripts/deploy_local/sh_40_ops.sh` (`dl_test`, `dl_test_cli`, `dl_test_matrix`).

#### Scope-filtered post-run snapshot comparison (DL-127)

The post-deploy comparison never diffs a whole instance. `ScopeSnapshot` captures the `users`, `refs` and `tombstones` listings and splits every row into an owned part (rows whose key starts with the test scope prefix, `dltest-` by default) and a foreign part. Only owned rows are compared; a row without a scope-identifiable owner is treated as foreign.

Foreign rows that appear while the read-only run is in progress — for example a concurrent push from another repository on the same instance — are counted as ignored. They never fail the run, so a shared instance does not produce false positives. Growth inside the test scope still fails the run, and the failing case names the resource that grew. The ignored count is reported in the run summary (`ignored`) so an operator can see that concurrent activity was observed rather than silently missed.

The case `scope.snapshot` performs the comparison around the core read-only probes; `scope.user.delta` keeps the narrower users-only check.

#### Automatic post-deploy read-only verification (DL-56)

After `deploy` passes its health check the installer runs `test --mode=read-only` automatically. The hook only ever runs the read-only matrix: it never runs the reversible-write or full-disposable modes.

A failing matrix only yields a non-zero exit code. The hook does not stop, restart, remove or recreate a container and never removes or prunes a volume, so an unhealthy read-only result leaves the deployed stack exactly as it was.

Two explicit switches turn the automatic run off; when either applies, no post-deploy verification runs at all:

- CLI: `--skip-post-test`
- Environment: `MEGA2_POST_DEPLOY_TEST=off`

Each structured read-only result is also emitted to the NDJSON v1 event bus (`{"v": 1, "stream": "deploy-local-test", "event": "test.result", ...}`, followed by one `test.summary` event) with `run_id`, case, group, status and the structured reason. With `--events <file>` the events are appended to that file.

The summary and the skip list are written back to the authoritative `deployment-manifest.json` through `sync_manifest_durable`. The write stages a `0600` file, fsyncs it, marks the sync intent, replaces the manifest and fsyncs the parent directory. A parent sync failure raises `MANIFEST_SYNC_PENDING` and keeps the intent marker so the next `sync_manifest_durable` call completes the durable write; a plaintext credential anywhere in the document is refused before any write.

#### External TLS gateway read-only group (DL-30)

When the stack is published through the external listener (`access=external`) the read-only matrix adds a TLS boundary group. The probe interface takes the target host explicitly, so a caller such as the `migrate import` Stage 2 flow can probe a remote gateway (`dl_external_probe <host> <port> [ca-file]` or `tls_gateway.dispatch(["--external-probe", <host>, <port>, <ca-file>])` → `tls_gateway.external_probe`).

- Trust: without `ca_file` the system trust roots must refuse the private CA; with the private `ca.crt` the handshake must succeed and `/_mega_gateway_health` must answer `200`.
- Strict SAN: the probe client requires a peer certificate and full hostname checking, so a hostname that is not listed in the certificate SAN is refused.
- Wrong `Host`: a well-formed TLS+SNI connection carrying a `Host` header that does not match the gateway host is answered with `421` by Nginx.
- Web boundary: in `megaui` mode `/api/internal` must answer `404`; in `storage-only` mode the Web vhost case is not applicable and is reported as a structured `SKIP(storage-only-no-web)`.
- Object gateway: `/_mega_gateway_health` is `200` and the proxied request keeps the configured `Host` header.
- Plaintext: a plaintext HTTP request against the TLS listener must be answered with `400` (Nginx rejects it before any upstream sees the request).

With `access=local` the whole group is inapplicable and every case reports `SKIP(access-local)`.

#### Reversible-write mode (DL-17)

`test --mode=reversible-write` is opt-in and is never selected by the automatic post-deploy hook. Its whitelist is fixed to the six resource classes verified against the Mega2 routers. Routes are nested under `/api/v1` except the OCI registry paths. Successful JSON API responses use the `CommonResult` envelope; the payload is in `data`.

| Class | Create | Delete | Locator | Success |
|---|---|---|---|---|
| `tag` | `POST /api/v1/tags` (`name`, optional `target`) | `DELETE /api/v1/tags/{name}` | tag `name` | create `200`, delete `200` |
| `access_token` | `POST /api/v1/user/token/generate` body `{"expires_in_days": ...}`; plaintext is `CommonResult<String>.data` | `DELETE /api/v1/user/token/{key_id}` after `GET /api/v1/user/token/list` | numeric `id`, never a boolean | create `200`, delete `200` |
| `ssh_key` | `POST /api/v1/user/ssh` body `{"title","ssh_key"}` with a valid Ed25519 public key; the server computes `finger` | `GET /api/v1/user/ssh/list` then `DELETE /api/v1/user/ssh/{key_id}` (`i64`) | numeric `id` resolved by matching the server `finger` | create `200`, delete `200` |
| `gpg_key` | `POST /api/v1/gpg/add` body `{"gpg_content"}` | `GET /api/v1/gpg/list` then `DELETE /api/v1/gpg/remove` body `{"key_id": ...}` | `key_id` read from the listing | create `200`, delete `200` |
| `webhook` | `POST /api/v1/webhooks` body `{"target_url","secret","event_types":["cl.created"] or ["*"],"active":false}` and no `name` | `DELETE /api/v1/webhooks/{id}`; `id` is `CommonResult.data.id` | numeric id | create `200`, delete `200` |
| `oci_upload` | `POST /v2/{repo}/blobs/uploads/` | `DELETE /v2/{repo}/blobs/uploads/{uuid}` | UUID from `Docker-Upload-UUID` or `Location`; body is empty | create `202`, delete `204` |

Anything outside these six classes (trunk pushes, change lists, OCI manifest commits, artifacts, traces) is refused by the whitelist before any transport call. The writer binds every create and delete to the contract method, path, locator and status.

The shape × authentication × resource matrix decides each row:

| Resource | `megaui` | `storage-only` | Auth / feature prerequisite | This card |
|---|---|---|---|---|
| `tag` | run when credentials are present | run; tag routes stay mounted | missing auth → `SKIP(auth-required)` | create and delete |
| `access_token` | run when credentials are present | run only when `merge_oci_user_tokens` holds (`oci` enabled, user tokens accepted, website API base URL set); otherwise `SKIP(storage-only-no-user-tokens)` | missing auth → `SKIP(auth-required)` | create, list, delete |
| `webhook` | run when credentials are present | `SKIP(storage-only-no-webhook)` because `webhook_router` is not mounted | missing auth → `SKIP(auth-required)` | create and delete |
| `oci_upload` | run when `oci` is enabled | same | `SKIP(oci-disabled)` or `SKIP(auth-required)` | create and delete |
| `ssh_key` | run when SSH is enabled and credentials are present | `SKIP(storage-only-no-ssh)` or `SKIP(ssh-disabled)` | missing auth → `SKIP(auth-required)` | create, list, delete by numeric id |
| `gpg_key` | run when GPG is enabled and credentials are present | `SKIP(storage-only-no-gpg)` or `SKIP(gpg-disabled)` | missing auth → `SKIP(auth-required)` | create, list, delete by `key_id` |

Before every create request the suite appends a durable intent entry carrying a unique `dltest-` asset id and a non-empty UTC `at` timestamp to `test-intents.ndjson` inside a persistent `0700` project directory (default `.deploy-local-test-intents`, never a temporary directory deleted at exit). The file must be a regular `0600` file. The suite refuses a symlink, a `0644` log, and an unterminated tail line, serializes validation with the append, and fsyncs both the file and the parent directory before the create is sent. A failed delete leaves that intent evidence in place.

Temporary credentials are wrapped in a handle that renders as `<redacted>`. The runner redacts failure details, stream lines, summary `detail` fields and `test.result` events, so a generated token never reaches standard output in plaintext.

`--dry-run` and `--post-deploy` together are rejected before dispatch. A dry-run or skip preview does not open the `--events` file. After DL-128 the public CLI entry runs the whitelist matrix through a configured HTTP transport. Direct in-process `test_runner.main` calls stay closed unless the public handler opens the gate. `./deploy-local.sh test --mode=reversible-write --dry-run --json` still prints the shape matrix.

#### Independent absence probe, three-state report and signal cleanup (DL-57)

Absence of a deleted test asset is proven by an independent reader, never by the same response that performed the delete. `--keep-test-data` retention and the opened CLI gate are specified in the DL-128 section below.

`independent_probe` builds a controlled read-only `SELECT count(*)` only for the verified SQL tables: `gpg_key` (`src/callisto/gpg_key.rs:7-18`: text `user_id`, `key_id`, `fingerprint`) and `oci_upload` (`src/callisto/oci_upload.rs:7-14`: `uuid`, `repo_name`). The SSH table is `ssh_keys` (`src/callisto/ssh_keys.rs:7`) with columns `finger` and `username`. Tag, token, SSH and webhook absence is checked through paginated listings with exact locators: tag `name`, token and webhook numeric `id`, SSH `finger`. Observed database identity is taken only from `reader.identity()`. A caller-supplied `identity=` cannot override that connection. Missing, negative, invalid or contradictory identity degrades to `UNVERIFIED_MANUAL_CHECK`. The same target, filters and recorded instance are used for the pre-delete visibility check, which requires a positive count of at least 1, and for the post-delete probe. An OCI upload probe binds both `uuid` and `repo_name`.

Listing verification is bounded by `MAX_PROBE_PAGES = 100`, terminates on the cursor, rejects a repeated cursor with `cursor did not advance`, rejects a non-2xx page, and rejects `items` that are not a list. A surviving asset on page 2 or later is `RESIDUE_DETECTED`.

The runner summary carries the actual per-asset states `VERIFIED_ABSENT`, `UNVERIFIED_MANUAL_CHECK` and `RESIDUE_DETECTED`, plus `SKIP` rows with reasons. A missing reader or a manual state is never reported as pass, and the report counts are computed from those entries.

On `SIGINT` or `SIGTERM`, cleanup re-reads the `0700` intent directory and the regular private log, refuses a symlink or a `0755`/`0777` directory, and considers only `dltest-` assets. A real contract deleter is used when a transport is available. If no deleter exists, the command fails closed and reports the assets as unresolved; it does not claim `deleted: true`. Confirmed completion is appended as `{"asset": ..., "done": true}` under the log lock, so a second process run performs zero duplicate deletes. `dl_test_arm_cleanup` chains the existing `cleanup_tmp` INT/TERM traps.

#### Reversible-write unlock, key deletion and retention (DL-128)

The public `./deploy-local.sh test --mode=reversible-write` entry is open. Dispatch goes through `LIFECYCLE_HANDLERS["REVERSIBLE_WRITE_NOT_YET_ENABLED"]`. When no injectable test transport is supplied, the runner builds a urllib transport from the effective `targets.core` URL and `auth.token`.

SSH deletion posts a valid Ed25519 key to `POST /api/v1/user/ssh` as `{title, ssh_key}`, matches the server-computed `finger` on `GET /api/v1/user/ssh/list`, then deletes `DELETE /api/v1/user/ssh/{id}` and expects `200`. GPG deletion posts `{gpg_content}` to `POST /api/v1/gpg/add`, reads `key_id` from `GET /api/v1/gpg/list`, then sends `DELETE /api/v1/gpg/remove` with `{"key_id": ...}` and expects `200`. Unknown paths and missing locators are failures.

`--keep-test-data` is accepted only for a non-dry, non-post-deploy `reversible-write` run. Any other combination is `UNKNOWN_ARGUMENT`. Retention is applied before deletes: created `dltest-` assets stay in place and a `kept: true` marker is appended to the durable `0700` project intent log. The summary records `KEEP_TEST_DATA_RETAINED` and never claims zero residue. `--signal-cleanup <intent-root>` re-reads that log, issues the real contract deletes, and a second invocation performs zero duplicate deletes.

`UNVERIFIED_MANUAL_CHECK` is incomplete and `RESIDUE_DETECTED` is a failure. Fixture self-tests stay outside the operational case counts. Listing checks for Tag, Token, SSH and Webhook paginate with `MAX_PROBE_PAGES = 100`, reject a repeated cursor, reject a non-2xx page, and reject `items` that are not a list.

#### Full-disposable isolated stack (DL-18)

`test --mode=full-disposable` is an explicitly opt-in third tier. It initializes a blank-schema project `dltest-{run_id}` from the installer option schema defaults (`public` schema, zero seeded rows, database name `dltest_<run_id>`) and starts a real Compose stack: `mega2` uses the schema image ref, Postgres/RustFS/MegaUI bind ephemeral host ports that do not collide with production, credentials are generated per run, and volumes plus the network are named after the run id.

The stack builder feeds the generated model through `compose_gen.disposable_compose`, which strips production external keys and, for `storage-only`, drops the review web services. Production inventory is derived from the effective configuration: `.env`, `deploy-state.json`, `database.external_*_url`, the public URL, and `production.*` overrides. Before anything starts, published host/port pairs and URLs are compared as structured values. A hit aborts with `PRODUCTION_ENDPOINT_LEAK`. An unresolved URL or a colliding host port aborts with `PRODUCTION_INVENTORY_UNRESOLVED` or `PRODUCTION_PORT_COLLISION`. Decimal substring matching is not used, so port `80` does not match run id `dltest-80000` and port `5432` does not match the mapping `15432:5432`.

Dry-run and execution share the same shape-trimmed matrix. `storage-only` skips the review change-list cases, and `oci:false` skips OCI cases in both paths. OCI work, including reversible `oci_upload`, runs inside a temporary `0700` `DOCKER_CONFIG` directory that is removed on exit.

A pure-stdlib driver embedded in `deploy-local.sh` probes a controlled URL and fails when that URL is unreachable, so a single-file copy outside the repository can still run the checks. `SIGINT` and `SIGTERM` handlers are installed before allocation. Cleanup is serialized, runs a bounded project-specific `compose down -v`, and keeps cleanup errors visible. After destroy, production files and the external sentinel are re-read from disk and must be unchanged.

```bash
./deploy-local.sh test --mode=full-disposable --dry-run --json
./deploy-local.sh test --mode=full-disposable --json
```

#### Consistent backup preflight and fence state (DL-19)

`backup` follows the Canonical order: **(1)** acquire the dual locks and
perform the residual-fence check; **(2)** call
`inspect_local_write_authority(manifest, "backup", read_only=True)` and complete
all read-only prechecks and preimage sampling; **(3)** only after every check
passes, conditionally call `commit_local_write_authority_adoption`; **(4)**
durably persist the `prepared` fence; **(5)** before stopping any service,
create every rollback tag and the fixed `rollback-compose-<tx_id>.yml` file;
and **(6)** only then revoke external `CONNECT`, verify the denial, and run the
three-field stop barrier. This card delivers Canonical **(2)** plus prepared
fence persistence for **(4)**. DL-129 delivers residual-fence refusal,
exclusive fence publication, rollback tags, `rollback-compose-<tx_id>.yml` and
the three-field stop barrier. Dual locks, adoption commit and `REVOKE CONNECT`
are delivered by DL-73. `cutover-frozen`,
`migrated-out` and `REVOKED` refuse with `AUTHORITY_STATE_BLOCKED`; unknown
states such as `fenced`, `locked`, `revoked` or `disabled` are malformed
manifests and refuse with `MANIFEST_CORRUPT`.

A successful Canonical preflight requires a Docker driver and the full
read-only authority inspection, including residual tags and both authority
anchors. A blocked or malformed manifest is still refused from the state-only
decision before any Docker call. Prepared publication re-checks that same
authority under the authority-root lock and refuses to write the fence if the
checked authority no longer admits `backup`.

The external-PostgreSQL checks establish `CREATEROLE`, `pg_signal_backend`,
per-target authority for the single-mechanism
`REVOKE CONNECT ON DATABASE <managed_db>`, and non-shared managed roles.
`pg_signal_backend` must be effective `USAGE` on PostgreSQL 16+ (a membership
granted `INHERIT FALSE` is not enough); PostgreSQL 15 and earlier accept
`MEMBER`, and a `MEMBER`-only administrator can terminate backends only after
`SET ROLE pg_signal_backend`, which the termination path must honour. The
claimed maintenance database must match the identity row of the very connection
used for these checks, and the membership and session evidence is sampled again
after the preimage reads so a session or grant that appeared mid-sampling is
refused as drift. `REVOKE CONNECT` requires the administrator to own each managed
database. A `CONNECT` grant option held by a non-owner cannot revoke the
owner's grants to `PUBLIC` or to the managed role, so it is not authority.
The target database ACL is also checked directly: every control, export and
migrator role must hold a direct `CONNECT` grant, and no unexpected
non-managed login may retain `CONNECT`. The sharing check covers membership in
both directions, per-grant inheritance, unrelated database ACLs, unrelated
`pg_database.datdba` ownership by a managed role even when that database has an
explicit empty ACL, `pg_shdepend` and active `pg_stat_activity` sessions on
unrelated databases. Superuser sessions on other databases are excluded unless
the login itself is a managed role, because `pg_has_role(..., 'USAGE')` is true
for every superuser. On PostgreSQL 16+ inheritance is
`pg_auth_members.inherit_option` as seen by `pg_has_role(..., 'USAGE')`, not
the role-level `rolinherit` flag: `GRANT <managed> TO admin WITH ADMIN TRUE,
INHERIT FALSE` is the valid non-sharing admin edge even when the admin role's
own attribute is `INHERIT`, while `INHERIT TRUE` on that grant is sharing even
if the role is `NOINHERIT`. Every managed role must have such an edge, and the
control identity must be disjoint from the managed roles. External and
internal PG are distinguished explicitly. An external prepared fence requires
`lock_phase="unmodified"`, a non-empty `apply_order`, the persisted managed
role scope, and the complete Canonical preimage:

- `orig_managed_db_acl` and the equivalent `orig_datacl` mapping: raw
  `datacl`, including NULL
- `orig_managed_db_settings` and the equivalent `orig_db_settings` mapping:
  each row keeps `setdatabase`, so a cluster-wide setting is not confused
  with a database override
- `orig_schema_table_acl`
- `orig_role_privs`
- `orig_db_gucs`
- `orig_connlimit`
- `orig_default_acl`
- `orig_role_memberships`
- `orig_role_connlimits`

Schema and table ACLs are read with an explicit per-database connection, not
by hoping `current_database()` matches a parameter. Role-scoped maps must
cover exactly the persisted managed roles plus the control identity. Missing
or malformed evidence refuses preparation. All catalog access remains
read-only.

`$AUTHORITY_ROOT/backup-fence-state.json` is published atomically as `0600`
inside a `0700` directory through unique exclusive staging, file and parent
`fsync`, and pending-sync reconciliation. A normal recovery read refuses the
file while `.manifest-sync-pending` or the fence sync-pending marker exists,
and refuses a regular file whose mode is not private `0600`. A sync marker
created before `os.replace` is removed if that attempt fails, so a retry is
not stranded. Every present or absent service has the canonical 11-field
tuple `(service, existed, cid, image_ref, image_id, repo_digests, rollback_tag,
rendered_compose_sha256, was_running, restart_policy, max_retry_count)`.
`service` is the `com.docker.compose.service` label, not the container name
(`mega2-mega2-1`, `mega2-rustfs`). A missing label or a missing image digest
is refused. An absent service does not receive an invented `rollback_tag`.
`tx_id` must be a filename-safe token. Incomplete inspect stubs are refused.

After the prepared fence is durable, Canonical **(5)** tags each existing
image with its immutable `rollback_tag` and writes
`$AUTHORITY_ROOT/rollback-compose-<tx_id>.yml` with `image: <rollback_tag>`
and `pull_policy: never`. Only after those rollback assets exist does
Canonical **(6)** revoke external `CONNECT`, verify the denial, and then run
the three-field stop barrier: `docker update --restart=no`, then `stop`, then
an `inspect` that must prove `running=false`, `restart_policy=no` and the
stopped `status`. After that barrier, scoped session termination and writer
checks run, and only then may the isolated export proceed. Those later steps
are documented here so the Canonical order stays intact; this card does not
execute them.

Both CLI entries stay closed in this card: `backup` refuses with
`BACKUP_NOT_YET_ENABLED` and `backup verify` with `BACKUP_VERIFY_NOT_YET_ENABLED`.

#### Exclusive fence publication, pre-stop rollback pins and the recorded-CID barrier (DL-129)

**Residual detection and exclusive publication.** `refuse_residual_backup_artifacts()` refuses leftover `*-fence-state.json`, `candidate-compose-*.yml` and `rollback-compose-*.yml` files, including dangling symlinks, plus orphan `mega2-rollback/<project>/*` tags for this project only; another project's tags do not block. Tag enumeration uses the production driver as `docker.run("image", "ls", ...)`. Any enumeration error, including an unsupported API response, refuses with `RESIDUAL_FENCE_STATE`. `prepare_backup_fence()` performs that scan and revalidates authority under `$AUTHORITY_ROOT/.lock`, then publishes `backup-fence-state.json` through `publish_exclusive()`: a unique `0600` temp is fsynced, a sync-pending marker is written, and the temp is `os.link`ed into place. An existing file or symlink is `RESIDUAL_FENCE_STATE` and is never replaced, even if it appears between the check and the link. If the parent-directory sync fails after the link, the fence and the marker stay in place and the call raises `FENCE_STATE_SYNC_PENDING`; a normal read refuses the fence until reconciliation finishes. A marker left while the destination is still absent also refuses a new publication.

**Rollback pins before SQL or stops.** `prepare_pre_stop()` first requires the durable fence for the same transaction. It then checks every present service before creating any tag: the recorded `rollback_tag` must equal `mega2-rollback/<project>/<service>:<tx_id>`, and the live container `Id` and `Image` must equal the recorded cid and `image_id`. Only `no such image` proves that a planned tag is absent. A generic `not found` or `docker context not found` is `ROLLBACK_IMAGE_LOOKUP_FAILED` and does not reassign the tag. An occupied tag whose image id differs is `ROLLBACK_TAG_OCCUPIED`. A tag that already points at the recorded image id is accepted, so the same transaction can be resumed. If a later `docker tag` fails, tags created by that call are removed. Only after every present image is pinned is the fixed `rollback-compose-<tx_id>.yml` written with `pull_policy: never`. The file must be a private `0600` regular file; a symlink or CRLF bytes are `FENCE_COMPOSE_DRIFT`. These steps precede any `REVOKE CONNECT` or restart change. `REVOKE CONNECT` itself remains DL-73.

**Barrier with read guards.** `close_stop_barrier()` always re-reads the fence through `read_fence_state` and requires the authority root. It derives the target set from fence services with `existed == true` and refuses a partial or empty name list. Before any `update` or `stop`, every rollback tag must already point at the recorded image id and the fixed Compose bytes must match. It then addresses the recorded container ids, rechecks the live image, and runs `update --restart=no`, `stop`, `inspect` per cid with a final inspect pass. Every inspect, including the final sweep, must return the recorded id. `running=false`, `restart_policy=no` and `status=exited` are required for every present service; an id mismatch is `BACKUP_BARRIER_ID_MISMATCH`, and an open field is `BACKUP_BARRIER_OPEN`. The full external-PG preimage remains the DL-19 field set: `orig_managed_db_acl`, `orig_managed_db_settings`, `orig_datacl`, `orig_schema_table_acl`, `orig_role_privs`, `orig_db_gucs`, `orig_connlimit`, `orig_default_acl`, `orig_role_memberships`, `orig_db_settings`, `orig_role_connlimits`, with target-`CONNECT` and unrelated-database evidence intact. Both CLI gates stay closed: `backup` remains `BACKUP_NOT_YET_ENABLED`.

#### Reversible-write unlock, retention flag and fingerprint deletion (DL-128)

With the independent absence probe in place, `test --mode=reversible-write` is no longer refused: the CLI entry runs the whitelist matrix, and the post-deploy hook still never selects it.

- `--keep-test-data` retains the created assets on purpose. Such a run can never be reported as a zero-residue pass: the verdict becomes `KEEP_TEST_DATA_RETAINED` with `zero_residue_claim: false` and the command exits non-zero, so a kept run cannot be mistaken for a clean one.
- SSH keys are deleted by their public key fingerprint (`DELETE /api/v1/users/me/ssh-keys/{fingerprint}`), never by a numeric id.
- GPG keys are deleted by `key_id` (`DELETE /api/v1/users/me/gpg-keys/{key_id}`).
- The delete status contract stays pinned: a `DELETE` that does not return the expected status fails the case rather than being retried.

#### Pre-stop rollback file and the three-field barrier (DL-129)

Canonical order stays `(1)-(5)`. Step `(1)` takes the project locks and rejects
a residual `backup-fence-state.json`, including a dangling symlink, an orphan
`rollback-compose-*.yml`, or an orphan `mega2-rollback/<project>/*` tag, with
`RESIDUAL_FENCE_STATE` and zero writes. A blocked authority state still refuses
before any Docker or PostgreSQL call. Step `(2)` remains the read-only
preflight: `CREATEROLE`, `pg_signal_backend`, per-database `REVOKE CONNECT`
authority, non-shared roles, and the full external-PG preimage
`orig_managed_db_acl`, `orig_managed_db_settings`, `orig_role_connlimits` and
`orig_schema_table_acl`, with `lock_phase="unmodified"` and a non-empty
`apply_order`. Internal PG stays an explicit topology and does not sample an
external catalog. Step `(3)` is adoption, and only after those checks pass.

Step `(4)` publishes the durable `prepared` fence once. Publication uses unique
exclusive staging, a write that continues until every byte is stored, `fsync`,
and `os.link`. `write_fence_state` uses that same exclusive path and accepts
only mode `0600`. An occupied path, including a raced winner, refuses with
`RESIDUAL_FENCE_STATE` and leaves the winner's bytes untouched. Each present or
absent service keeps the canonical 11-field tuple `(service, existed, cid,
image_ref, image_id, repo_digests, rollback_tag, rendered_compose_sha256,
was_running, restart_policy, max_retry_count)`. `service` is the
`com.docker.compose.service` label, not the container name. `absent_services`
must agree with those snapshots. A later rewrite binds to the live `tx_id` and
refuses to replace the stored preimage. A parent-sync failure after publication
keeps the visible fence and the sync-pending marker for
`complete_pending_fence_sync`.

Step `(5)` runs only after that prepared fence is on disk, and the whole check,
tag, compose publication and rewrite run under the project prepare lock. Every
existing container is inspected by the recorded `cid`. A live status of
`created` or `dead` refuses with `BACKUP_CONTAINER_NOT_STOPPABLE` before any
tag. Each existing image is then tagged `mega2-rollback/<project>/<service>:<tx_id>`.
An already occupied rollback tag is not reassigned. Docker calls use
`run(*argv)`, matching the repository client. The fixed
`rollback-compose-<tx_id>.yml` is published once (`0600`) and keys each service
by the Compose service. The file sets `image` to the rollback tag and
`pull_policy: never`. A second write refuses with `ROLLBACK_COMPOSE_DRIFT`.
The tag map and compose file name are stored in the durable fence. A tag
failure removes only the tags this attempt created and stops nothing. A failed
rewrite before replacement leaves the previous prepared record. A parent-sync
failure after the enriched fence is visible keeps the tags and compose file
that fence names. A losing concurrent prepare does not delete the winner's
artifacts.

The stop window addresses each container by the recorded `cid`:
`docker update --restart=no`, `docker stop`, and `docker inspect`. The barrier
first requires the durable fence, exact service coverage derived from the
validated snapshots, every rollback tag resolving to the recorded `image_id`,
and a regular non-empty compose file whose content matches the prepared fence.
A missing or drifted artifact refuses with `ROLLBACK_NOT_FIXED` and mutates
nothing. Inspect must return exactly one container whose `Id` matches the
recorded id, with explicit non-null fields: `State.Running` is a boolean,
`State.Status` is a string, and `HostConfig.RestartPolicy.Name` is a string.
Ambiguous inspect output is rejected before any update or stop. After every
recorded container has been stopped, a final inspect pass requires all of them
to still show `running=false`, `restart_policy=no` and `status=exited`. Any
open field refuses with `BACKUP_BARRIER_OPEN`. A replacement container is not
updated or stopped.

The `backup` CLI entry stays closed in this card (`BACKUP_NOT_YET_ENABLED`,
exit code 78). `backup verify` stays `BACKUP_VERIFY_NOT_YET_ENABLED`.

#### External PostgreSQL drain and in-place rebuild (DL-73)

The lock is one statement per managed database, in `apply_order`:
`REVOKE CONNECT ON DATABASE "<db>" FROM PUBLIC, "<managed_role>"...`.
It covers `PUBLIC` and every managed business login role. Control and
maintenance roles are not in that list. Identifiers are double-quoted.
A name with a control character, a double quote, or a backslash, or two names
that differ only by case, is refused with `UNSAFE_IDENTIFIER` before any
`REVOKE`. Quoted aclitem roles are unquoted before they are matched, and a
`CONNECT` grant that carried `WITH GRANT OPTION` is restored with that option.

The preimage is the DL-19 `external_pg_lock_state`: `apply_order`,
`orig_managed_db_acl`, `orig_managed_db_settings`, `orig_role_connlimits` and
`orig_schema_table_acl`, plus `roles` and `maintenance_db`. The caller may
persist that preimage before the first `REVOKE`. A missing field, a missing
`datacl`, or a `datacl` that is not null or a non-empty list of strings is
`EXTERNAL_PG_LOCK_STATE_INCOMPLETE` and performs no revoke. An explicit SQL
`NULL` `datacl` is the default `PUBLIC` grant; a missing `datacl` is not.
Non-empty settings, connection limits and object ACLs are part of a valid
preimage. Restore walks `apply_order` in reverse, puts back `PUBLIC` plus each
role that held `CONNECT`, then restores the recorded settings and connection
limits. Schema and table ACLs are retained because the lock does not change
them; an empty object-ACL list is refused. The reverse order and the
maintenance database are checked before the first restore statement. If a lock
statement fails, including with `BackupError`, the databases already revoked
are compensated in reverse. A failed compensation does not skip the remaining
databases; the refusal is `EXTERNAL_PG_LOCK_PARTIAL` and the returned state
records what was applied. That compensation is best-effort, not a guarantee
that every grant is already back.

Drain runs only after the three-field stop barrier is closed: every fenced
service must report boolean `true` in `locked`, an empty `open` list, and
matching observations (`running` false, `status` `exited`, `restart_policy`
`no`). The only drain statement is
`datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)`, bound
as `(managed_dbs, managed_roles)`. `IN (...)` is forbidden. Dropping
`datname` or `usename` would reach an unrelated database `B` on the same
instance. A `pg_terminate_backend` result of `false`, `null` or a missing
value is `EXTERNAL_PG_DRAIN_INCOMPLETE`. Database `B` stays connectable and
writable before, during and after the lock. A probe that only looks up the
catalog is not evidence of that.

Rebuild validates `rollback-compose-<tx_id>.yml` before the first `up`: the
service set must match the fence (an empty `services` map, a missing service
or an extra service is `ROLLBACK_COMPOSE_DRIFT`), each service keeps
`pull_policy: never` and the rollback tag, every recorded image must exist,
and every rollback tag must resolve to the recorded `image_id`
(`ROLLBACK_IMAGE_MISSING`) before any `up`. Compose is invoked as
`-f <live compose> [-f <existing overlays>] -f rollback-compose-<tx_id>.yml`.
`compose up -d` does not print the new container id. The id comes from
`docker compose ... ps -q <service>` and must be one id different from the
pre-stop id. That id is inspected. `.Image` must equal the recorded image id,
or the refusal is `BACKUP_IMAGE_DRIFT`.

The `backup` CLI entry stays closed in this card (`BACKUP_NOT_YET_ENABLED`,
exit code 78). `backup verify` stays `BACKUP_VERIFY_NOT_YET_ENABLED`.

#### Isolated export and provenance strip (DL-67)

The built-in PostgreSQL export never reads the live data directory through a
running server. `PGDATA` is frozen into a newly allocated, disjoint `0700`
copy (`0600` files), including empty directories such as `pg_wal`. The clone
destination must not equal the source, sit inside it, or contain it, and an
existing non-empty destination is refused without changing the source mode or
contents. An existing empty destination is forced to `0700`. Any symlink
anywhere inside `PGDATA`, including `base/` and `global/pg_control`, is
refused (`PGDATA_SYMLINK`) instead of being dropped or followed. A directory
that cannot be listed aborts the copy; the unreadable entry is not omitted.
A source that still contains `postmaster.pid` is refused
(`PGDATA_NOT_FROZEN`). `isolated_pg_export` then requires that existing
`0700` clone, refuses a symlink or a directory that overlaps the live data
directory, and starts PostgreSQL on the writable private clone with
`--network none`, `-e PGDATA=/var/lib/postgresql/data` matching the clone bind
and `postgres -D`, `-c listen_addresses=` and a private unix socket directory.
The staged `postgres:18.7-alpine3.24` entrypoint otherwise defaults `PGDATA` to
`/var/lib/postgresql/18/docker`. Readiness waits up to 140 attempts at 0.5
seconds, about 70 seconds. After `pg_isready -U` succeeds and
`.s.PGSQL.5432` exists, every enabled database is dumped with
`pg_dump -Fc -d <database> -U <user>` over that socket. The deployment
superuser is `mega2`. An empty database list is refused
(`PG_DATABASES_EMPTY`). Each attempt writes into a fresh exclusive output
directory, so a stale `.dump` from a prior run cannot satisfy a later
attempt. The dump files are checked. The container name is
`mega2-backup-pg-` plus a random token, not the pid alone. Once start has
been attempted, `docker rm -f` of that name runs even when `docker run -d`
returns a failure such as rc 125 or raises, and a missing container is
tolerated. A cleanup failure on an otherwise successful export is
`EXPORT_TEARDOWN_FAILED`. When export already failed, the primary code is
kept and the cleanup operation, container name and cleanup error are
attached: no published port, no host network, no outbound connection.

RustFS data is frozen the same way into a disjoint `0700` clone with no
symlinks. On native Linux the RustFS image runs as `10001:10001`. When the
installer is root, the clone is changed to that ownership; a non-root
installer leaves the clone owned by the installer and records that identity.
`isolated_rustfs_export` refuses a directory that is not such a clone,
including a `0755` live data directory, and refuses overlap with the live
directory. The isolated copy starts the digest-pinned
`rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c`
server on that writable private clone at `/data`, with `--network none`,
`RUSTFS_ACCESS_KEY`, `RUSTFS_VOLUMES=/data`,
`RUSTFS_UNSAFE_BYPASS_DISK_CHECK=true`, and a readiness wait of the same
140 by 0.5 second budget, matching the Compose RustFS allowance of a 10
second start period plus 30 retries at 2 seconds. The server secret is
passed as `-e RUSTFS_SECRET_KEY` without the value in argv; the docker
driver supplies the value in the process environment. Unpinned tags such as
`:latest` or `mega2-rustfs` are refused (`IMAGE_NOT_PINNED`). The
digest-pinned client
`rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a`
shares that container network (`--network container:<id>`), runs as the
installer uid so it can write the `0700` export directory, sets an explicit
alias, credentials and `http://127.0.0.1:9000` endpoint, and streams each
exact S3 key into `objects/<oid>`. The key travels only in
`RUSTFS_OBJECT_KEY`; the client runs
`rc cp -- "isolated/<bucket>/$RUSTFS_OBJECT_KEY" "/export/objects/$1"`, so a
key that starts with `-` is not parsed as a flag. The client secret is read
from stdin and is not placed in argv. Objects are packaged through an index
built from case-sensitive keys in byte order and keyed by opaque ids
(`o000001`, ...), so `Bucket/A` and `bucket/a` stay distinct entries and the
id sequence is reproducible. Duplicate keys are refused
(`RUSTFS_DUPLICATE_KEY`). Listing `size` must be present and a nonnegative
integer; a missing size is not treated as zero, while a real zero-byte
object is accepted. A missing size or sha256 is
`RUSTFS_LISTING_INCOMPLETE`. Written object size and sha256 must match the
listing metadata (`RUSTFS_EXPORT_MISMATCH`). Each attempt uses a fresh
exclusive output directory, and archive members are derived strictly from
the current index. The archive carries the opaque object files plus a
`{oid: {key, size, sha256}}` index member. A missing opaque output fails
(`RUSTFS_EXPORT_MISSING`). The client uses `--rm`. Only removal of the
isolated RustFS server is verified with `docker rm -f`, including after a
failed or exceptional start, under the container name
`mega2-backup-rustfs-` plus a random token.

External S3 buckets are classified into the shapes the backup must tell apart.
`versioned` and `object_lock` must be explicit booleans, and a versioned
unlocked bucket must also supply a boolean `destructive_replay`; a missing or
non-boolean capability is refused (`EXTERNAL_S3_UNKNOWN_SHAPE`). An unlocked
unversioned bucket is allowed. A versioned bucket whose replay is
non-destructive stays allowed. Versioning that breaks lossless replay is
refused before any output is written (`EXTERNAL_S3_DESTRUCTIVE_REPLAY`), and an
object-locked bucket is refused the same way (`EXTERNAL_S3_OBJECT_LOCK`),
including the real versioned-plus-lock shapes. `require_external_s3_export`
does not create or write `output_dir`; a refused bucket leaves a missing
output directory missing. The matrix counts a deviation whenever an allowed
verdict and the independently required verdict disagree, and the required
deviation count is zero.

The source `.mega2-authority.json` is not archived at the root: payload
enumeration keeps the file and refuses symlinks, and assembly strips the
source only after its bytes match the canonical member. A complete backup
carries a single read-only `provenance/.mega2-authority.json` (`0400`) marked
`provenance-only`. That classification is reserved for this exact name.
Conflicting authority content is refused (`AUTHORITY_CONTENT_MISMATCH`).
`require_provenance=True` succeeds only when that canonical `0400` member is
present. A hand-built provenance member is forced to `0400`. More than one
provenance member, a `provenance-only` classification on any other name, or a
stripped authority with no provenance member, is refused
(`AUTHORITY_OUTSIDE_PROVENANCE`). Component-only archives may omit
provenance. Absolute, `..`, empty and NUL member names are refused, as are the
reserved name `manifest.json` and duplicate normalized member names. Archives
themselves are `0600` from creation: they are written to a same-directory
exclusive staging file, the digest and size are taken from that staging file,
and only then is the destination published with an atomic replace under a
per-destination lock, so a failed retry never truncates a prior backup and a
symlink destination is refused. The returned digest describes the bytes this
call staged. The archive always carries the index as its first member.

Both CLI entries stay closed in this card: `backup` refuses with
`BACKUP_NOT_YET_ENABLED` and `backup verify` with
`BACKUP_VERIFY_NOT_YET_ENABLED`. `./deploy-local.sh backup` is refused by the
`cli_main` gate table in `py/app.py`; a direct `backup_restore.main` entry
returns the same codes while the matching flags stay false.

#### Tail verification and bundle kind (DL-88)

The export is checked before it can be treated as complete. The `0600`
`.tar.gz` archive includes the Redis persistence snapshot. `dump.rdb` and the
AOF files are stored as `0600` members even when the source file is wider. An
empty Redis directory is refused with `REDIS_PERSISTENCE_MISSING`. A symlink
is refused with `ARCHIVE_SYMLINK` rather than skipped. An AOF manifest that
names a missing segment is refused with `REDIS_PERSISTENCE_INCOMPLETE`.

Every digest captured as `t0` is read again as `t1`:

- the three-field digest (`id`, `image_id`, `status`) of every controlled
  container, inspected by the recorded container id, plus a re-check that each
  service recorded absent is still absent;
- the bind-tree digest of relative path, entry type, mode, symlink target,
  size and content hash, including the root directory, directories and
  symlinks;
- the POSIX write-bit digest (`0o222`) under `/var/lib/mega2`, including the
  root itself;
- the external PostgreSQL `tup_inserted`, `tup_updated` and `tup_deleted`
  counters for every managed database, and that database's `stats_reset`
  timestamp. Both samples must cover the same managed set. A commit counter
  that moves without a tuple change is a read-only commit and is allowed.

Any drift refuses with `BACKUP_CONSISTENCY_VIOLATED`: a changed container
field, a container that appeared or vanished, a bind mode or content change, a
flipped write bit, a tuple counter that moved, a missing statistics row, or a
moved `stats_reset`. `run_consistent_export` runs `t0 -> export -> t1`. On a
failed capture or a refused tail check it restores the external PostgreSQL
preimage in reverse `apply_order` before the error propagates. If that restore
also fails, the original refusal is kept and the restore error is attached.
An empty `external_pg_lock_state` is refused with
`EXTERNAL_PG_LOCK_STATE_MISSING` and issues no SQL.

`bundle_kind="backup"` marks an operator backup and `"drill"` marks a drill
bundle. This card documents that boundary. The formal archive mark, inclusion
of `/var/lib/mega2`, and deletion of a partial `.tar.gz` after a refused tail
check are delivered by DL-130. The `backup` CLI stays closed here
(`BACKUP_NOT_YET_ENABLED`) and opens in DL-131. `backup verify` stays
`BACKUP_VERIFY_NOT_YET_ENABLED`.

#### Bundle kind, runtime payload and abort cleanup (DL-130)

A formal export writes `bundle_kind="backup"` into the archive index member
`manifest.json`. `assert_bundle_kind` re-reads that mark and refuses any other
value, including `"drill"`, with `BUNDLE_KIND_MISMATCH`. The `0600` `.tar.gz`
includes every regular file under `/var/lib/mega2` as a
`runtime/var-lib-mega2/` member. Nested paths are kept, and a source file
stored as `0644` or `0640` is written as a `0600` member. The archive file
itself is `0600`. A symlink under the runtime directory is refused with
`ARCHIVE_SYMLINK` and is not skipped. Empty directories are not stored as
separate members; the archive records files.

`write_archive` builds an exclusive `0600` staging file and replaces the
destination only after the archive is complete. `export_formal_backup` captures
`t0`, writes that formal archive, captures `t1`, and runs the tail check.
`finalize_export` runs the same tail check against supplied before and after
snapshots. A refused tail check raises `BACKUP_CONSISTENCY_VIOLATED`, deletes
the half-written `.tar.gz` this operation published, fsyncs the parent
directory, and restores the external PostgreSQL preimage in reverse
`apply_order` before the error propagates. If deletion or the parent fsync
fails, restoration still runs, and the cleanup error is raised only after that
attempt. A symlinked archive path is refused and is not followed. A missing
archive is not an error for deletion. An empty `external_pg_lock_state` is
refused with `EXTERNAL_PG_LOCK_STATE_MISSING` and issues no SQL.

The `backup` CLI stays closed in this card (`BACKUP_NOT_YET_ENABLED`) and
opens in DL-131. `backup verify` stays `BACKUP_VERIFY_NOT_YET_ENABLED`.

#### External PostgreSQL lock, scoped drain and fixed rebuild (DL-73)

New connections to the managed databases are blocked with one mechanism only:
`REVOKE CONNECT ON DATABASE <managed_db> FROM PUBLIC`, one statement per
managed database, in `apply_order`. Nothing else is used — no
`ALLOW_CONNECTIONS false`, no role-level revoke — so the ACL preimage captured
before the first statement is the only thing a restore has to put back.

After the containers stop, one scoped statement evicts the residue:

`SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = ANY($managed_dbs) AND pid <> pg_backend_pid() AND usename = ANY($managed_roles)`

The scope is always the two `= ANY(...)` predicates. An `IN (...)` list or a
bare database filter would reach sessions of an unrelated database `B` on the
same instance, which must stay connectable and writable for the whole lock.

On exit the preimage is returned in reverse `apply_order` and every statement
addresses only the managed databases. The maintenance database ACL is never
touched. The rebuild path recreates the managed containers from
`rollback-compose-<tx_id>.yml`: a missing recorded image refuses with
`ROLLBACK_IMAGE_MISSING`, a compose file that drifted from the fence state
refuses with `ROLLBACK_COMPOSE_DRIFT`, and after the rebuild the container
`.Image` must equal the `recorded_image_id` or `BACKUP_IMAGE_DRIFT` is raised.

#### Two-phase commit checks and PG physical identity (DL-105)

This card does not open `backup`; the CLI opens in DL-131 and `backup verify`
stays closed until DL-115.

`run_guarded_export` is the internal sequence: drain the scoped sessions, then
re-check `pg_prepared_xacts` (`phase=drain`), collect the physical identity into
`pg-physical-identity.json` (`0600`), then `t0 -> export -> t1` with a second
prepared-transaction check (`phase=tail`). A pending prepared transaction at
either point refuses with `EXTERNAL_PG_PREPARED_XACTS_PRESENT`. The count must
be exactly one nonnegative integer: an empty result, a `NULL`, a string or a
missing column is `EXTERNAL_PG_PREPARED_XACTS_UNKNOWN`, never a silent zero.

The identity document has `schema = "mega2.pg-physical-identity.v1"`,
`captured_at`, a nonempty document-level `system_identifier` and
`has_mst2_physical_identity_binding`. Each database entry records `datname`,
`oid`, `database_oid`, `system_identifier`, the booleans
`mst2_metadata_namespace`, `mst2_metadata_family_identity` and
`has_mst2_physical_identity_binding`, `source_fingerprint`,
`namespace_database_oid` and `namespace_database_name`. Each managed database
is read through its own connection, and that connection must report
`current_database()` equal to the requested name and the same cluster
`system_identifier`. The collector first locates `mst2_metadata_namespace`,
reads `metadata_schema` from the `qualified-v1` namespace row, and then reads
`mst2_metadata_family_identity` from that schema. Both reads are
schema-qualified. A missing table, or a namespace row whose
`database_oid`/`database_name` does not match the live database, is recorded
unbound. `pg_trigger` is never used. The document flag is the `any()`
aggregate, and the validator rejects a missing cluster identity or a document
that disagrees with its own databases.

`run_guarded_export` requires a callable service recovery action and a closed
stop barrier covering exactly the present services. Before the drain, and again
at each tail baseline, it re-inspects every fenced container id and requires
the three barrier fields to show the container stopped, locked with
`restart=no`, and not replaced. A running, restarted or replaced container is
refused even when two later samples agree. The managed database list is frozen
once against `apply_order`, the lock preimage and a non-empty role scope, and
that frozen list is reused for both prepared-transaction checks. The recovery
`try` starts before the drain, so a drain-phase prepared transaction, an
identity write error, or any later exception restores the complete PG preimage
and runs service recovery independently before the original error is re-raised.
A missing recovery action still restores the preimage; an empty preimage is
never reported as restored.

`recover_backup_failure` validates the fixed compose against a deterministic
render of the fence before any Docker call: a drifted file, an empty
`services:` map, or a parsed `image:` value of `:latest` is refused with zero
container changes. An unrelated environment value that merely contains
`:latest` is not treated as an image pin. A successful compose step must
replace the recorded container id and leave the service running; the restart
policy is then applied to that new id. If one rebuild or policy restore fails,
the remaining services are still attempted and every failure is reported. The
fixed rollback file keys each service by its `com.docker.compose.service`
label, keeps `container_name` separate, and writes back the recorded command,
entrypoint, user, working directory, healthcheck, labels, network aliases and
mounts, including read-only mounts and named volumes declared `external: true`.
Literal `$` is escaped as `$$`. The Docker driver only has to provide `run`.
Restart policies are restored exactly as recorded, including a bounded
`on-failure:<n>` retry count that `fence_state_document` stores in
`restart_limits` from `MaximumRetryCount`. `shared_latest_touched` is derived
from the recorded Docker calls rather than being a constant. Service recovery
and the PG preimage restore are separate steps: `run_guarded_export` attempts
each one even when the other fails.

Identity collection normalizes catalog OIDs to integers. A namespace row and
its family rows must agree on `storage_uuid`, `core_schema_oid` and
`namespace_uuid`; contradictory evidence is refused. `mst2_metadata_namespace`
is true when the namespace table holds a row, including a `generic-v1` row
recorded before the qualified row. A binding still requires the qualified row
and matching table flags.

#### Open backup workflow (DL-131)

`BACKUP_CLI_OPEN` is bound once, `True`. `DELIVERED_CLOSURES` includes 131 and
`LIFECYCLE_HANDLERS` registers the backup handler, so
`./deploy-local.sh --non-interactive backup --dry-run` is the open entry and
prints `BACKUP_DRY_RUN_PREFLIGHT`. `backup verify` stays closed until DL-115.
DL-105 opened nothing.

`--keep-stopped` is `DEPRECATED_FLAG_REJECTED`. `--target-server-address` is
`UNKNOWN_ARGUMENT`: the public `backup` route has no serving-address rebind
step, so the flag is refused instead of being silently ignored. A dry-run with
no destination still prints the marker and exits 0. A dry-run that names a
destination checks that the destination is absent and the parent directory is
writable, and exits nonzero when that check fails. The public `backup <dest>`
route accepts only an absolute destination. A relative token such as `verfy`
is `UNKNOWN_SUBCOMMAND`.

A dry-run never reports success where the real run must refuse. Beside the
destination checks it reports `drivers_wired`, `fence_state_absent`,
`lock_state_absent` and `export_sources`: a residual
`backup-fence-state.json` or `external-pg-lock-state.json`, a missing
`MEGA_BACKUP_PG_DSN`, or a missing PGDATA, Redis or RustFS directory makes
`ok` false and the exit status nonzero. A canonical-preflight refusal is
reported in the same payload rather than being swallowed.

A mutating backup requires a non-empty `MEGA_BACKUP_MANAGED_ROLES` list and
inspects the deployment manifest before any container is stopped. When
`MEGA_BACKUP_MANIFEST` is unset, the manifest defaults to
`deployment-manifest.json` under the authority root. The PostgreSQL client
(`psycopg` or `psycopg2`), connectivity, `REVOKE CONNECT` privilege, shared-role
scope and `pg_prepared_xacts` are all checked in that same preflight.
`REVOKE_CONNECT_SQL` joins `pg_database` to `pg_roles`. `SHARED_ROLE_SQL`
selects the joined member `m2.rolname`. A `maintenance_db` that overlaps a
managed database is refused before the fence or any SQL. The required site
inputs are `MEGA_BACKUP_PG_DSN`, `MEGA_BACKUP_BIND_ROOT`,
`MEGA_BACKUP_MEGA2_ROOT`, `MEGA_BACKUP_PGDATA` (or `MEGA2_POSTGRES_DIR`),
`MEGA_BACKUP_REDIS_DIR` (or `MEGA2_REDIS_DIR`) and `MEGA_BACKUP_RUSTFS_DIR`
(or `MEGA2_RUSTFS_DIR`). Optional inputs are `MEGA_BACKUP_MANAGED_DBS`,
`MEGA_BACKUP_MAINTENANCE_DB`, `MEGA_BACKUP_SERVICES`, `MEGA_BACKUP_PROJECT`,
`MEGA_BACKUP_PG_IMAGE`, `MEGA_BACKUP_PG_ROLE` and `MEGA_BACKUP_ANCHOR_IMAGE`.
`MEGA_BACKUP_MANAGED_DBS` defaults to `mega2,megaui`, which matches the
shipped megaui Compose templates. A `storage-only` deployment creates only the
`mega2` database, so it must set `MEGA_BACKUP_MANAGED_DBS=mega2`.

The installer authority root is `$DEPLOY_DIR/secrets/<project>`, and the
default deploy directory is `~/.mega2`. `site_drivers()` uses that same root,
so `deployment-manifest.json` and `install.lock` are the files the installer
already owns. The window first takes `install.lock`, then acquires **both**
operational locks — the runtime `mega2-lock-<project>` container and the
`$AUTHORITY_ROOT/.lock` `flock` — **before** any residual inspection or
preflight, and holds all three until the run ends. A held `install.lock`
refuses with `BACKUP_INSTALL_LOCK_HELD` and a held `.lock` with
`BACKUP_PROJECT_LOCK_HELD`. The authority inspection runs with a Docker
adapter and the expected project, so the Docker residual scan and the
dual-anchor verification in `manifest.py` both execute. A residual fence, an
orphan `rollback-compose-*.yml` file or an orphan
`mega2-rollback/<project>/...` tag refuses with `RESIDUAL_FENCE_STATE` before
this run writes its own fence. The order after the lock is `REVOKE CONNECT`,
then the stop barrier, session drain and `pg_prepared_xacts`. Containers are
resolved by Compose project and service labels. A bare name is accepted only
when it is unlabeled or belongs to the same project; a foreign project label
refuses with `BACKUP_CONTAINER_FOREIGN`. An inspect error other than confirmed
absence refuses the backup; a live writer is never recorded as absent. Raw
`State.Running` must be a boolean. Stop, inspect, policy restore and restart
use the recorded container id, not a reusable name. A replaced container
refuses with `BACKUP_CONTAINER_REPLACED` or `BACKUP_BARRIER_OPEN` and is not
started from the earlier snapshot.

Before the first tag, ACL change or stop the exporter itself is preflighted.
The route resolves the `postgres` container, proves that `PGDATA` is one of
its mounts (otherwise `PGDATA_SOURCE_UNPROVABLE`), resolves the dump role,
selects the isolated image, proves the RustFS and Redis layouts, and probes
every managed database for its table, sequence, RLS and ACL evidence together
with the physical identity. A database that cannot be reached, or whose
capability evidence is missing, refuses with `BACKUP_EXPORTER_UNAVAILABLE`
before anything is mutated.

`MEGA_BACKUP_SERVICES` defaults to `mega2,rustfs`. Redis and the UI services
`megaui-next` and `megaui-collab` stay running unless they are named in that
list. Redis persistence is copied into a private snapshot, and the source is
refused with `REDIS_SNAPSHOT_TORN` if it changes during that copy. The archive
reads only the frozen snapshot.

`run_backup` refuses an existing archive and an existing
`external-pg-lock-state.json`. It acquires the fence with `O_EXCL`, reserves
`.backup-stage-<tx_id>` and `.backup-export-<tx_id>` exclusively, and never
deletes a directory this invocation did not create. It reserves
`rollback-compose-<tx_id>.yml` exclusively, records ownership as soon as the
file is created, and removes that incomplete file if the write or fsync fails.
A colliding rollback tag refuses with `BACKUP_ROLLBACK_TAG_EXISTS`. An image
inspect that fails for any reason other than confirmed absence refuses with
`ROLLBACK_TAG_INSPECT_FAILED` and does not overwrite the existing tag. Cleanup
removes a rollback tag only after inspect confirms it still points at the
recorded image id. The archive is staged, the staged file is fsynced, and
publication uses a hard link so a destination that appears mid-run is not
replaced. On `EXDEV` the bytes are copied to an exclusively created sibling
on the destination filesystem, fsynced, and linked; a pre-existing
`.<name>.publish` file is left untouched. The final name is never opened for
a partial copy. An existing destination directory keeps its mode.

Every rollback-tag intent is persisted before `docker tag` and reconciled
afterwards, both in the tag loop (which catches `BaseException`, including an
interrupt between the tag and its confirmation) and in
`cleanup_owned_artifacts`. An unresolved intent raises
`BACKUP_RECOVERY_INCOMPLETE` and keeps the fence in place until reconciliation
succeeds, so an orphan rollback tag can always be found again.

The default archive is produced by the isolated exporters, not by a
placeholder. The built-in cluster is **never** dumped over a live connection:
`fence_builtin_pg_source` resolves the `postgres` container, proves the PGDATA
mount, stops that container, verifies it is no longer running and refuses with
`PGDATA_LIVE` when `postmaster.pid` still remains. Only then is a fresh
`0700` copy of that fenced source taken and `isolated_pg_export` run on it
with `--network none`. The dump role comes from the container's
`POSTGRES_USER` or from `MEGA_BACKUP_PG_ROLE`; a missing role refuses with
`PG_ROLE_UNRESOLVED` before the stop. The dump is refused with
`PG_EXPORT_IDENTITY_MISMATCH` unless `system_identifier` and the database oid
match the captured `pg-physical-identity.json`. That document records
`schema`, `captured_at`, `system_identifier`,
`has_mst2_physical_identity_binding`, and per database `datname`, `oid`,
`database_oid`, `namespace_database_oid`, `namespace_database_name`,
`system_identifier`, the two metadata-table flags, the binding flag and
`source_fingerprint`. Official PostgreSQL 18 data under `18/docker` is
resolved before the copy is mounted, and the default image follows
`PG_VERSION` (`postgres:18.7-alpine3.24` for 18). `isolated_pg_export`
starts a temporary `postgres` on the writable copy with `--network none`,
waits until the Unix socket exists and `pg_isready` succeeds, checks
`current_database()` and the same cluster identity, runs `pg_dump` through
`docker exec` on that temporary container, and removes only the temporary
container this invocation created. It writes one `pg/<database>.export`
member per managed database. Afterwards the container's restart policy is
restored and it is started again only when it was running before.

A remote PostgreSQL that has no local `PGDATA` on this host is **not**
supported by this route: the export needs the fenced physical copy of the
local built-in cluster, so a purely remote DSN with no local data directory is
refused with `BACKUP_EXPORTER_UNAVAILABLE`.

`isolated_rustfs_export` keeps metadata and payload in separate namespaces:
objects are stored by opaque id under `rustfs/objects/<opaque-id>` and the
generated index is written as `rustfs/metadata/opaque-index.json`, so no
generated file can overwrite a source object. Every indexed size and digest
is verified against the archived bytes, and verified again before
publication. A symlink or a non-regular entry refuses with
`RUSTFS_LAYOUT_UNSUPPORTED`; an object that no longer matches its index
refuses with `RUSTFS_OBJECT_MISMATCH`.
`redis_persistence_members` packages the frozen Redis RDB or AOF snapshot.
Publication is refused when any required exporter is unavailable. Archive
member digests and sizes are recomputed in bounded blocks, and a dump format
check reads only the dump header, so verification never materialises a whole
member in memory.
Success requires each dump to be nonempty, to carry a PostgreSQL dump header,
and to match the archive digest, and the archived identity document must
equal the captured document, including `captured_at`. A `datacl` value may
arrive as a list or as PostgreSQL array text; unknown ACL shapes refuse with
`EXTERNAL_PG_ACL_UNREADABLE`.

The source `.mega2-authority.json` is excluded from ordinary traversal and
routed through the provenance helper. It must appear at exactly one location,
be a regular file and carry the `0400` mode; two locations refuse with
`AUTHORITY_ARTIFACT_AMBIGUOUS` and a different mode with
`AUTHORITY_ARTIFACT_MODE`. The member is
`provenance/.mega2-authority.json`, classified `provenance-only`, and any
authority artifact that reaches the ordinary payload refuses publication.

Database names in `REVOKE` and `GRANT` are quoted, so `Sales` and `sales`
stay distinct. The preflight prepared-transaction check runs before any
container is stopped. A tail `pg_prepared_xacts` refusal deletes the staged
archive and does not publish it.

The lock is `REVOKE CONNECT ... FROM PUBLIC` only. The in-flight database is
persisted before each statement, and the applied prefix is persisted after it.
A lost acknowledgement or `KeyboardInterrupt` reconciles that in-flight
database against the preimage. Lock evidence stays in place while the outcome
is uncertain. On every failure, including a non-`BackupError` exception,
partial cleanup, the PG restore and service recovery are attempted
independently. Restart-policy restore and recorded-running starts each attempt
every present service and collect failures. Recovery never creates a service
recorded absent and never runs `compose up`. That public recovery path is
separate from the DL-105 helper `recover_backup_failure`, which still rebuilds
through the recorded rollback compose file.

`site_drivers()` returns a PostgreSQL adapter whenever `MEGA_BACKUP_PG_DSN` is
set, plus the site roots read from the environment. Each managed database is
opened on that DSN under its own name, and URI query parameters such as
`host=/run/pg` stay attached to that database. A mutating backup that was not
given a fence inspects `mega2` and `rustfs`, or the names in
`MEGA_BACKUP_SERVICES`, and refuses when inspection fails for a reason other
than confirmed absence. Dry-run does not inspect containers. A Docker timeout
or other non-`BackupError` failure is returned as JSON `BACKUP_FAILED`.
Cleanup checks each `docker image rm` result and removes the fence only when
its `tx_id` still matches. After a successful backup, and after a fully
recovered failure, the fence, rollback compose, rollback tags, lock-state
file, stage directory and export directory are gone. Service restart and the
PostgreSQL preimage restore remain separate steps: a failed service start
does not skip the `GRANT`/`REVOKE` restore, and a failed restore does not
skip restarting the services recorded `was_running == True`.

#### Streaming `backup verify` and trial restore core (DL-46)

`backup verify` opens the `.tar.gz` once. Before any member is parsed it
requires the sidecar `<archive>.sha256`, mode `0600`, opened with
`O_NOFOLLOW`. The sidecar size is taken from that descriptor before a byte is
read. A missing sidecar refuses with `ARCHIVE_ANCHOR_MISSING`. A sidecar
larger than 64 KiB refuses with `ARCHIVE_ANCHOR_TOO_LARGE` and is not loaded.
JSON deeper than 64 levels, including a sidecar of thousands of brackets,
refuses with a structured error instead of `RecursionError`. Every refusal
from the Python entry exits 2. A `bundle_kind` other than `backup` refuses
with `BUNDLE_KIND_MISMATCH` before a verdict.

The verifier does not hand the gzip stream to `tarfile`. It inflates the
archive in 64 KiB windows and reads each 512-byte header itself. After the
two tar end-of-archive blocks it requires gzip decoder EOF and accepts only
zero padding. A missing gzip trailer refuses with `ARCHIVE_CORRUPT` even
when the sidecar archive digest was refreshed to match the truncated bytes. A PAX or
GNU extension header larger than 64 KiB, including a 40 MiB comment, refuses
with `ARCHIVE_EXTENSION_TOO_LARGE` before that body is allocated. PAX `size`
and `mtime` must be finite exact integers: `0.5` is refused, and `inf` or
`1e999` is a structured refusal rather than `OverflowError`. The first
logical member must be the unique `manifest.json` index, mode `0600`, mtime
`0`. The sidecar records the index digest and the archive digest. A
single-byte change to `manifest.json` refuses with `ARCHIVE_INDEX_TAMPERED`.
Each payload member is checked against the index as soon as that member
finishes streaming. Index `size` and `mode` must be integers; `1.5` is
`ARCHIVE_MEMBER_MISMATCH`, not a truncated match. A payload tamper refuses
with `ARCHIVE_TAMPERED`. Trailing bytes after the gzip stream change the
archive digest and refuse with `ARCHIVE_ANCHOR_MISMATCH`. Replacing the file
inode during the read refuses with `ARCHIVE_REPLACED`. `chunk` must be an
integer from 1 through 1 MiB. The default verify chunk is 64 KiB.

The writer and the verifier share one index acceptance check. The compact
index is refused above 8 MiB with `ARCHIVE_INDEX_TOO_LARGE`. Before the
index is trusted, UTF-8 characters, CPython string width and JSON structure
outside quoted strings are counted. Commas inside strings are not charged as
structure. The refusal is `ARCHIVE_METADATA_EXPANSION`. `run_backup` runs
the same check before the stop barrier, so an unverifiable index does not
take the outage first. Payload bytes stream and are not retained. The
manifest is parsed from a rolling window rather than buffered whole.

The shipped offline entry is `./deploy-local.sh --stream-verify <archive>`.
That process never imports `backup_restore` or `app` and never compiles the
full backup module. It prints one JSON object that includes the normalized
absolute high-water RSS, and that RSS stays strictly below 32 MiB on Darwin
and Linux for a large payload, a near-limit metadata document, and a
many-member index together with payload. Public `backup verify` stays
closed; `--stream-verify` is the offline measurement entry for this card. The archive and its
sidecar are staged under exclusive names, fsynced, and published as one pair
while publishers of that directory are serialized. Publication recovers from
on-disk `.prev` and `.prev-anchor` names after an interrupt or abrupt exit,
including an interrupt after the first rename. Recovery touches only the
owned `.<archive>.<nonce>.partial`, `.anchor`, `.prev` and `.prev-anchor`
names. When a staged sidecar is present, `publish_staged_archive` verifies
that pair, publishes both names, serializes destination publication, fsyncs
the destination directory, and unwinds only the files that publication
itself created. A staged archive with no sidecar keeps the DL-131
publication path.

The formal export writes `vault/trial-marker` with the known unbound value
`mega2-unbound-trial-marker`. `default_export_members` includes that member,
so an unbound archive produced by the product can enter trial restore. The
verifier reads `pg-physical-identity.json` with the DL-105 document
contract. An unreadable identity document is refused. When
`has_mst2_physical_identity_binding` is true, the offline verdict is
`ARCHIVE_INTEGRITY_ONLY` with `rollback_proven: false`. A present unbound
document reports `ARCHIVE_INTEGRITY`. A missing identity document reports
`ARCHIVE_INTEGRITY_UNKNOWN`: the binding is unknown, not absent.

The DL-46 trial-restore core places the archive Vault marker into a fresh
isolated volume and reads that value back from the verified container id.
That readback is the trial-core contract against the injected driver: the
marker is stored on the fresh volume and returned by `vault read`. A real
Vault remains DL-132. It starts a disposable container from the placeholder
image `mega2-trial-image` (`--network none`, entrypoint `mega2`, arguments
`service vault-serve`, which is not a current mega2 command surface). The
container must have exactly one writable volume mount, named for the trial
volume, at `/var/lib/mega2`. Any other mount, including the trial volume at
another destination beside a live bind, refuses with `TRIAL_MOUNT_MISMATCH`
before Vault is written. The live volume `mega2_mega2-data` is never mounted.
A sealed, absent, mismatched or nonzero read fails. Real fixed-image
startup, a real Vault, and `rollback_proven` are DL-132. Physical rebind
and opening the `backup verify` CLI are DL-115. Trial restore requires a
known unbound identity document. The caller's directory mode is preserved.
Names that already exist are refused. Each create is recorded before the
Docker call, and a failed start that still created a container is cleaned
up by the verified id and the per-run label. Signal handling covers SIGINT,
SIGTERM and SIGHUP for the whole trial, not only cleanup. When the caller
omits the live service list, the core resolves the current container names
from the driver and compares those digests. Before and after the run, live
container digests and the live volume inspect record are compared. Observed
live drift refuses with `TRIAL_LIVE_CHANGED`. The live
volume is never mounted or removed. The comparison covers inspect metadata,
including any content digest the driver returns; it does not mount the live
volume to hash its files.

The read-only matrix includes `backup.archive`. An unconfigured plan records
`SKIP(no-archive-configured)`. A direct call with no path raises
`BACKUP_ARCHIVE_UNCONFIGURED`. When a path is set, the case calls the
offline verifier and rejects a non-backup `bundle_kind`. The case is
reachable through a direct Python plan. `test_runner.plan_from_config` does
not yet carry `backup`, so a configured archive is not visible through that
runner until the runner is in scope.

The `backup verify` CLI entry stays closed in this card
(`BACKUP_VERIFY_NOT_YET_ENABLED`, exit 2 from the Python gate and exit 78
from `deploy-local.sh`). `backup --dry-run` remains the DL-131 open entry.

#### Physical identity rebind and opened `backup verify` (DL-115)

`BACKUP_VERIFY_CLI_OPEN` is bound once, `True`. `DELIVERED_CLOSURES` includes
115 and `LIFECYCLE_HANDLERS` registers the verify handler, so
`./deploy-local.sh --non-interactive backup verify <archive>` is the open
entry. A missing archive refuses with `BACKUP_ARCHIVE_MISSING` and exit 2.
`backup verify --dry-run --trial-restore` refuses with
`TRIAL_DRY_RUN_FORBIDDEN` before any trial resource is created.

Offline verification still cannot prove a physically bound archive restores.
A bound archive reports `ARCHIVE_INTEGRITY_ONLY` with `rollback_proven`
false. An unbound archive with complete `manifest.extra.pg_identity_*`
evidence reports `ARCHIVE_INTEGRITY`. Incomplete evidence reports
`ARCHIVE_INTEGRITY_LEGACY` rather than unbound. The document binding flag is
an `any()` aggregate: a default `mega2,project` archive may bind only
`mega2`. Each database keeps its own flag. `pg_identity_oids` must be a
complete integer map: a partial map reports `ARCHIVE_INTEGRITY_LEGACY`, and a
non-map, an unknown database key or a non-integer value refuses with
`PG_IDENTITY_METADATA_MISMATCH`. Contradictory binding evidence — an aggregate
flag that is false while a database is bound, or a namespace `database_oid`
that disagrees with the database OID — refuses with
`PG_IDENTITY_METADATA_MISMATCH`.

`--trial-restore` of a bound archive requires `--target-server-address`,
optionally `--target-server-port`, a pinned trial image (`MEGA_BACKUP_TRIAL_IMAGE`
or `MEGA2_IMAGE_ID`) and an **independently provisioned trial-only PostgreSQL**
through `MEGA_BACKUP_TRIAL_DSN`. The trial URL has no fallback: it is never
derived from `MEGA_BACKUP_PG_DSN`, so a missing URL refuses with
`MISSING_VALUE` before any docker call. A URL that is not a postgres URL, that
resolves to the live source endpoint, or that matches the source server
address the archive catalogue records refuses with `TRIAL_TARGET_NOT_ISOLATED`
before any database URL is copied and before any rebind call. The installer
probes the pinned image offline in a named, labelled container:

```
docker run --name mega2-rebind-probe-<id> --label mega2.trial-run=<run> --rm \
  --pull never --network none --entrypoint mega2 <pinned_image_id> \
  service rebind-storage-identity --help
```

The help text must exit 0 and name all five flags: `--database-url-fd`,
`--target-server-address`, `--target-server-port`, `--expected-identity-json`
and `--mode`. A missing primitive, a placeholder image, a probe timeout or a
probe the client could not finish refuses with
`MEGA2_IDENTITY_REBIND_UNSUPPORTED`. A timed-out client does not prove the
daemon-side container exited, so the probe container is removed with a
verified `docker rm -f` and an `inspect` absence check on timeout and on
interruption; a container that survives that cleanup refuses with
`TRIAL_CLEANUP_FAILED`. The frozen modes are `rebind` and `verify-only`. Exit 0
returns a JSON summary, exit 22 is `PG_IDENTITY_METADATA_MISMATCH`, exit 23 is
`REBIND_PRECONDITION_FAILED`, and malformed JSON is `IDENTITY_REBIND_FAILED`.

The isolated trial stack starts the pinned image with `--pull never` on a
reachable network. The trial database URL is copied into the container and
opened on file descriptor 3; the installer never places that URL on argv. One
database URL is authoritative for both operations: the SQL Catalog Oracle
reads the same trial URL through the host PostgreSQL client, so it reads the
exact database the primitive rewrites, and a run whose oracle and rebind do
not share that URL refuses with `TRIAL_TARGET_NOT_ISOLATED` or an unchanged
catalogue. The frozen oracle queries are `to_regclass('mst2_metadata_namespace')`,
`pg_database.oid`, `pg_namespace.oid`, the nullable
`pg_get_functiondef(to_regprocedure('mst2_route_scope_valid(text)'))` and the
`mst2_metadata_namespace` singleton row. The nullable lookup is what lets a
mixed archive carry an unbound database: an unbound database must expose
neither the namespace nor the function, while a bound one still needs every
piece of evidence. `pg_namespace.nspname` is the owning schema, for example
`public`, not the table name. The function body must be
`<schema>.mst2_route_scope_valid(text)` and embed `$CORE_OID$` as an exact
digit-bounded token; the stored `core_schema_oid` must equal the live owning
schema OID, which is not the database OID. Before the rebind the restored
catalogue must still name the archived `database_oid` and database name
(archive origin). After the rebind the namespace `database_oid` must equal
the live database OID, and `server_address` and `server_port` must be present
and equal the requested target address and port. The installer reads the
oracle before and after the rebind; an unchanged catalogue fingerprint is
refused even when the requested address already matched and the primitive
reported `rebound: true`. Direct `UPDATE`, `INSERT`, `psql -f` and
`catalog-restore` are refused.

Live container and volume digests are compared before and after the trial.
A change refuses with `TRIAL_LIVE_CHANGED`. The trial stack is removed on
every exit. Two consecutive starts, OID perturbation, persisted writeback
and `rollback_proven == true` are the DL-132 proof described below.

#### Trial restore readback and `rollback_proven` (DL-132)

A bound `--trial-restore` starts an isolated Compose project named
`dltest-trial-…`. The only accepted service image is `mega2`. Images come
from the JSON object in `DL_TRIAL_IMAGES`, or from a digest-pinned
`trial_image` when that map is absent. The trial database URL is still the
independently provisioned `MEGA_BACKUP_TRIAL_DSN` from DL-115: it has no
fallback from `MEGA_BACKUP_PG_DSN`, a missing URL refuses with
`MISSING_VALUE` before any docker call, and a URL that names the live
source refuses with `TRIAL_TARGET_NOT_ISOLATED` before any docker call.
A documented command is:

```bash
MEGA_BACKUP_TRIAL_DSN='postgres://trial@trial-db:5432/mega2' \
DL_TRIAL_IMAGES='{"mega2":"mega2@sha256:<64 hex>"}' \
  ./deploy-local.sh --non-interactive backup verify --trial-restore \
  --target-server-address <host:port> <archive>
```

If neither `DL_TRIAL_IMAGES` nor a pinned trial image is available, the
refusal is `TRIAL_IMAGES_MISSING`. Invalid JSON or a non-object value is
refused the same way. Each image must be a digest pin or a local `sha256:`
image id. A mutable tag such as `mega2:latest`, a short digest, or a
`# @sha256:` comment suffix refuses with `TRIAL_IMAGE_NOT_FIXED`. An extra
service in the map is refused because the isolated stack accepts only
`mega2`. The capability probe and the Compose start use that same validated
pin. A conflicting `trial_image` override is refused. The probe stays
offline: `docker run --name mega2-rebind-probe-<id> --label
mega2.trial-run=<run> --rm --pull never --network none --entrypoint mega2
<pinned-mega2> service rebind-storage-identity --help` and requires all
five contracted flags, including `--mode`. An unsupported target still
refuses with `MEGA2_IDENTITY_REBIND_UNSUPPORTED` and never falls back to
host `PATH` or to direct catalogue SQL. Probe timeout and cleanup keep the
DL-115 named-container removal and `TRIAL_CLEANUP_FAILED` rule. An image
that implements only the rebind primitive and omits the stub helper
commands is a different failure: the probe can succeed, and a later helper
then refuses. The compose file quotes the image scalar, sets
`container_name`, `pull_policy: never` and `network_mode: bridge`, and the
start uses `--pull never`. `network_mode: none` and `internal: true` are
refused because the fd-3 rebind must be able to open the independently
provisioned trial PostgreSQL. The SQL Catalog Oracle and that fd-3 rebind
use the same `MEGA_BACKUP_TRIAL_DSN`; a catalogue bound to any other URL
refuses with `TRIAL_TARGET_NOT_ISOLATED`. The oracle lookup stays the
nullable `to_regprocedure('mst2_route_scope_valid(text)')` query from
DL-115, including the `core_schema_oid == namespace_oid` check, the
`<nspname>.mst2_route_scope_valid(text)` signature, the mandatory rebound
address and port, and the refusal when an unbound database still defines
the function.

The proof copies the verified archive into a private snapshot and restores
that snapshot, so a later swap of the original path cannot change the bytes
that are written. It restores the Vault marker, the archive digest, and
every data member under its real name. Metadata members `manifest.json`,
`pg-physical-identity.json` and `vault/trial-marker` are not volume
payloads. A missing marker refuses with `VAULT_VALUE_ABSENT`. Member bytes
travel over `docker exec -i` stdin as base64. Volume member names and
values are data and are not scanned as SQL. Each restored member is checked
against the verified size and SHA-256, including a zero-byte member. The
same length and digest check, together with the Vault value and the archive
digest, runs again after **each** start.

The mega2 container is the Compose `container_name`, confirmed with
`compose ps`. The container name, the volume name and the network name must
all be absent before `compose up`, otherwise the refusal is
`TRIAL_NAME_COLLISION` and nothing is started. After the start, the run
label must be present on both the inspected container and the inspected
volume. Each start must leave the owned container running. `State.Running`
must be the boolean `true`; a string or a malformed health block refuses
with `TRIAL_START_FAILED`. The exact trial volume must be mounted at
`/var/lib/mega2`. After rebind, the stack is restarted before the first
readback and again before the second readback, and the rebound catalogue is
re-read from the SQL Catalog Oracle after **each** start. The installer
reads the oracle for every archive database before and after rebind. An
unchanged catalogue is refused even when the primitive reports
`rebound: true`.

Rebind and `--mode verify-only` use the DEP-DL-07 flags
`--database-url-fd`, `--target-server-address`, `--target-server-port`,
`--expected-identity-json` and `--mode`. The trial database URL is copied
into the container and opened with `exec 3<`; it is never placed on argv.
The readback must include typed `oid`, `system_identifier`, `datname` and
`has_mst2_physical_identity_binding` for every database named by the
archive, including `project` on the default `mega2,project` set. A missing
`datname` is not reconstructed, integer `1` is not accepted as a boolean,
and an unexpected database key refuses. A missing database, a null
`databases.mega2` entry, or a forged second database refuses. The trial OID
may differ from the source OID. The SQL Catalog Oracle `database_oid` must
equal the rebound OID, and the function definition must name the core
schema OID as its own token: `16384` is not accepted inside `116384`. The
persisted writeback is validated with the same typed view and must equal
the first readback; a parsed writeback that differs refuses with
`IDENTITY_WRITEBACK_MISSING`. `rollback_proven` becomes true only after
that persisted readback and a matching second start.

Cleanup removes only resources this run owns. A foreign or unlabeled
container or volume is left in place and is not removed with
`compose down -v`. An owned sibling container is still removed by its
verified identity when another resource is foreign. `compose down -v` must
exit 0 and leave affirmative absence of the owned trial container, volume
and network. A transport failure during teardown still finishes the
remaining cleanup and reports `TRIAL_CLEANUP_FAILED` when residue remains.
`SIGINT`, `SIGTERM` and `SIGHUP` are held until cleanup has finished.
Signals recorded during the final live inspection are collected after that
inspection and propagated after cleanup. The live surface digest is
compared before and after the whole trial by default, including when the
caller omits the live service list; an indeterminate inspection fails
closed, and a change refuses with `TRIAL_LIVE_CHANGED`. A first readback
OID of `16384` and a second start of `99999` refuses with
`IDENTITY_READBACK_DRIFT` and is not proven. This card does not change the
CLI gates opened by DL-115.

**Stub-level scope.** The acceptance criteria of this card are met on the
`GC-06` contract stub. Beyond the `DEP-DL-07` primitive the proof also runs
`volume-write`, `volume-read`, `vault write` and `vault read` inside the
trial container. Today's images do not define those helper commands. The
probe checks only the five rebind flags; a missing helper is reported later
by the restore or readback step, not as an early
`MEGA2_IDENTITY_REBIND_UNSUPPORTED` refusal.

#### Backup bundle boundary and partial archive removal (DL-130)

A formal export is labelled `bundle_kind="backup"` in its archive index; a
drill bundle is `drill` and never passes the backup boundary check
(`BUNDLE_KIND_MISMATCH`). The archive is `0600` and includes the
`/var/lib/mega2` runtime directory under `runtime/var-lib-mega2/` with every
member stored `0600`.

When the tail check refuses an export the half-written `.tar.gz` is deleted
before the error propagates and the parent directory is fsynced, so no
inconsistent archive is ever handed to an operator. The same failure path
returns the external PostgreSQL preimages in reverse `apply_order`.

The `backup` CLI entry stays closed in this card
(`BACKUP_NOT_YET_ENABLED`).

#### Physical identity, two-phase commit guard and failure recovery (DL-105)

The backup collects the non-secret physical identity metadata from the
PostgreSQL system catalogs into `pg-physical-identity.json`: per database the
`datname`, `oid`, `system_identifier`, whether the `mst2_metadata_namespace`
exists, whether `mst2_metadata_family_identity` is bound, and the document
level `has_mst2_physical_identity_binding` flag. The file is `0600`.

A prepared two-phase transaction survives its connection, so the
`pg_prepared_xacts` count is checked twice — right after the drain and again in
the export tail check — with
`SELECT count(*) AS pending FROM pg_prepared_xacts WHERE database = ANY($managed_dbs)`.
A non-zero count refuses with `EXTERNAL_PG_PREPARED_XACTS_PRESENT`.

Backup failure recovery rebuilds the old generation from
`rollback-compose-<tx_id>.yml` and then restores each host restart policy from
the fence state. The rollback compose pins recorded image ids, so the shared
`:latest` tag is never rewritten: a rollback file that mentions `:latest` is
refused with `SHARED_LATEST_MUTATION` before any container is touched.

#### `was_running` restart and the backup CLI unlock (DL-131)

Backup recovery restarts only the services whose fence snapshot recorded
`running == True`; a service that was stopped when the fence was taken stays
stopped. A service that did not exist before the backup is never created by a
rollback: the compose rebuild only addresses services present in the fence
state.

This is the single card that opens `deploy-local.sh backup`. `backup --dry-run`
prints the stage marker `BACKUP_DRY_RUN_PREFLIGHT` as its first standard output
line (followed by the JSON preflight payload) and commits nothing. The retired
`--keep-stopped` flag is always refused with `DEPRECATED_FLAG_REJECTED`.

After a successful backup — and after a failure that was fully restored — the
residue counters are zero: no `backup-fence-state.json`, no
`rollback-compose-<tx_id>.yml` and no `rollback_tag` survives. On success the
restart policies and the `was_running` subset are handed back to the site.

#### DEP-DL-07 rebind and `backup verify` unlock (DL-115)

`deploy-local.sh backup verify <archive>` is open. A physically bound archive
still reports `ARCHIVE_INTEGRITY_ONLY` with `rollback_proven: false` on the
offline path. `backup verify` with no archive refuses with
`BACKUP_ARCHIVE_MISSING`.

Trial restore of a bound archive:

```bash
./deploy-local.sh --non-interactive backup verify --trial-restore \
  --target-server-address <host:port> <archive>
```

`backup --trial-restore` is treated as the same verify trial, not as a backup
that needs drivers. `backup verify --dry-run --trial-restore` is refused with
`TRIAL_DRY_RUN_FORBIDDEN` before any trial resource is created.

Before any trial volume or container is created, the target trial image is
probed offline:

```bash
docker run --rm --network none --entrypoint mega2 <image_id> \
  service rebind-storage-identity --help
```

The probe requires exit 0 and all of `--database-url-fd`,
`--target-server-address`, `--target-server-port`, `--expected-identity-json`
and `--mode`. Host `PATH` is not consulted. A target image without that
primitive refuses with `MEGA2_IDENTITY_REBIND_UNSUPPORTED`.

The rebind runs only inside the isolated `dltest-trial-` container, with those
same flags, a separate host and port, and `--mode rebind`. The trial stack
restores catalogue state and then reads the SQL Catalog Oracle:
`to_regclass('mst2_metadata_namespace')`, `pg_database.oid`,
`pg_namespace.oid`, and
`pg_get_functiondef('mst2_route_scope_valid(text)'::regprocedure)`.
A desynchronised, unchanged, or stale catalogue refuses with
`PG_IDENTITY_METADATA_MISMATCH`. Exit 22 from the primitive is the same
mismatch. Exit 23 is `REBIND_PRECONDITION_FAILED`. Production volumes are not
mounted. The trial stack and any internally created `dltest-trial-root-*`
directory are removed when the command exits. A caller-supplied work root is
kept.

Verify, trial and rebind commands are checked for catalogue writes before they
run, including extra spaces, tabs, and `pg_restore --clean`. Vault marker
payload text is not treated as a command. A match refuses with
`IDENTITY_SQL_BYPASS_FORBIDDEN`.

`pg-physical-identity.json` is read from the one verified archive snapshot.
`datname` must match the database key, and database membership plus the
recorded source OID must match the evidence written with the archive. A
forgery refuses with `PG_IDENTITY_METADATA_MISMATCH`. If the identity member
is present but `manifest.extra.pg_identity_*` is incomplete, offline verify
returns the limited legacy verdict `ARCHIVE_INTEGRITY_LEGACY` instead of
treating the archive as unbound. A later trial target may present a different
OID after restore; that shift is not treated as archive forgery. DL-115 does
not set `rollback_proven: true`. The two-start OID perturbation proof belongs
to DL-132.

`scripts/tests/test_backup_isolated_export_and_cli.py`
`test_dl67_backup_verify_entry_stays_closed` is outside the DL-115 write set
and is not changed by this card.

#### Restore admission and the closed `restore` entry (DL-20)

`deploy-local.sh restore` is still gated in this snapshot. The public CLI parses the route first: an unknown flag refuses with `UNKNOWN_ARGUMENT`, a bare `restore` without `--confirm-destroy` refuses with `CONFIRM_DESTROY_REQUIRED` and exit code 2, an archive operand is not a registered public restore argument and refuses with `UNKNOWN_SUBCOMMAND`, and `restore --confirm-destroy` refuses with `RESTORE_NOT_YET_ENABLED` and exit code 78. `--non-interactive` is accepted only before the subcommand. `--provenance-only` and `--target-server-address` are helper options of `restore_cli`, not public restore flags. The helper `restore_cli` still refuses a closed entry with `RESTORE_NOT_YET_ENABLED`. The entry opens only in the card that completes the cutover protocol.

Behind the gate the restore admission follows the canonical order and stays read-only:

1. **Write authority (1).** `inspect_local_write_authority(manifest, "restore", read_only=True)` is the first call. The expected project comes from independent target configuration (`project`, a `secrets/<project>` authority root, or the default `mega2`), never from the manifest document itself. A write-disabled `challenge_state` refuses with `AUTHORITY_STATE_BLOCKED`, a pending parent-directory sync refuses with `MANIFEST_DIR_SYNC_REQUIRED`, a project mismatch refuses with `AUTHORITY_CONFLICT`, and a corrupt or unsupported manifest refuses with `MANIFEST_CORRUPT`. Nothing on the host, in the archive or on the external instance is touched by the inspection.
2. **Archive admission (2).** One `O_NOFOLLOW` descriptor is opened, checked as `0600`, scanned and hashed, and the inode, size and mtime are rechecked before the result is handed on. Member names must already be canonical, each member mode must match the embedded index, `manifest.json` and `provenance/.mega2-authority.json` are each capped at 4 MiB, and a formal restore refuses a `drill` or missing `bundle_kind` with `BUNDLE_KIND_MISMATCH`. Absolute paths, `..` traversal, links, duplicate names, a declared size the filesystem cannot hold, a streamed size that disagrees with the declaration, a cumulative streamed size that exceeds available space, and a listed member whose SHA-256 differs from the embedded index refuse with `RESTORE_ARCHIVE_UNSAFE`. A missing archive refuses with `RESTORE_ARCHIVE_MISSING`. A legitimate member larger than 32 MiB is admitted when its declared size and the cumulative streamed bytes both fit the available space. Unrelated `provenance/*` members are hashed and discarded while streaming; only the authority document is retained.
3. **Strong confirmation (3).** Admission requires an explicit `existing_data` value or a non-empty usable target-root list; it never assumes the target is empty. Empty or all-`None` roots are refused. When both inputs are present they are combined, so `existing_data=True` is never discarded. When the target already holds data the restore demands the literal `--confirm-destroy` flag (`confirm_destroy is True`). `--yes` (or `--non-interactive`) alone is never enough: the call exits non-zero with `RESTORE_CONFIRM_DESTROY_REQUIRED` before touching the disk.

**`provenance-only` reading.** The manifest embedded in the archive is read strictly as provenance: `classification="provenance-only"` and `adopted=False`. Nothing in it is replayed — no flag, hook, path or authority anchor — so an archive can never resurrect a retired configuration or overwrite the live deployment manifest. A conflicting embedded `deployment_id` or `generation` is reported and still not adopted. Provenance members live under `provenance/` in the archive and stay read-only. `peak_buffer` counts both the read block and any retained authority or index bytes.

**External PostgreSQL preflight.** Before any disk write the restore proves four capabilities on the external instance. The management role holds `CREATEROLE` (`EXTERNAL_PG_NO_CREATEROLE`) and `pg_signal_backend` (`EXTERNAL_PG_NO_SIGNAL_BACKEND`); each capability column must be the boolean `True`. A direct control connection to the maintenance database must succeed (`EXTERNAL_PG_CONTROL_UNREACHABLE`), including when the ordinary query session still answers. A managed role shared outside the project refuses with `EXTERNAL_PG_SHARED_ROLE`. A managed role holding a session outside the managed databases refuses with `EXTERNAL_PG_ROLE_SESSION_OUTSIDE`. The unrelated database `B` is required: it must sit outside the managed set and the maintenance database, appear in the catalog, and accept a real read-only connection whose boolean probe (`SELECT TRUE AS ok`) confirms the connected database and read-only state (`EXTERNAL_PG_UNRELATED_DB_ISOLATION`). A missing query method, a non-boolean probe row, or a misrouted connection refuses with the same code. A managed database list that contains the maintenance database refuses with `EXTERNAL_PG_MAINTENANCE_SCOPE`.

A missing or non-sequence result from the shared-role query, the session query, or the unrelated-database catalog check is a refusal, not an empty success. The archive descriptor is opened with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` so a FIFO is rejected before a blocking read.

#### Raw tar header walk (DL-133)

Restore scans one `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` descriptor. The header walk uses `gzip.GzipFile` on `os.dup` of that descriptor and seeks back to 0 before `tarfile` reads; it never calls `gzip.open` on a path. PAX `size` records and GNU base-256 sizes are the effective member size, so a legitimate member over 8 GiB is admitted when it fits, and a forged `size=0` cannot hide a header body over 1 MiB. `zlib.error` is `RESTORE_ARCHIVE_UNSAFE`. A NUL in a PAX path is refused. Write and verify reject casefold/NFC name collisions. A non-canonical name that is not a collision, such as a backslash path, is refused by restore preflight; that sentence is not a claim that every restore refusal is also a write-time refusal.

#### Restore fence, rollback pins and the drain (DL-89)

The drain emits `REVOKE CONNECT ON DATABASE <db> FROM PUBLIC, <managed_roles>`, then reads `has_database_privilege(role, db, 'CONNECT')` for every managed role/database pair and requires `False`. The fence preimage records each role's CONNECT grant so a later restore can return it. The zero-writer census counts every non-installer `pg_stat_activity` backend on `$managed_dbs`, not only client backends; malformed PID rows refuse. `rollback-compose-<tx_id>.yml` carries `pull_policy: never` and `network_mode: none`. Rollback tagging is serialized per Docker target and namespace even when no authority root is supplied. Backup publication leaves no `.publish.lock` residue. Public `restore <archive>` returns `UNKNOWN_SUBCOMMAND`; only `restore --confirm-destroy` returns `RESTORE_NOT_YET_ENABLED` with exit 78. `dl_restore` returns the closed restore code for its forwarded arguments.

#### ID-pinned stop barrier (DL-134)

After `REVOKE CONNECT`, the drain uses the persisted full container ID for `update --restart=no`, `stop`, and `inspect`. The inspect result must be exactly one object with that ID and the persisted service name; a renamed or replacement container is `RESTORE_CONTAINER_MISMATCH`. Malformed inspect output is `RESTORE_BARRIER_EVIDENCE`. `running=false`, `status=exited`, and `restart=no` are independently required; any open service refuses with `RESTORE_BARRIER_OPEN` before `pg_terminate_backend`.

#### Promotable staging and abort recovery (DL-121)

Staging claims a fresh `promotable/` directory and verifies the archive's admitted SHA-256 before extracting. Payload keeps owner write bits; source `.mega2-authority.json` is quarantined read-only and never adopted. Abort returns the persisted PG preimage in reverse `apply_order` and rebuilds from local rollback tags with `pull_policy: never`. Recovery preserves mounts, read-only flags, host-IP/UDP ports, environment, user, health checks and aliases; only the image changes. Stopped services are recreated with `--no-start`. A replacement archive or container refuses. Public `restore <archive>` returns `UNKNOWN_SUBCOMMAND`; `restore --confirm-destroy` is `RESTORE_NOT_YET_ENABLED` exit 78.

#### Verify clone and cutover recovery (DL-47)

`verify-clone` uses a disposable copy of the staged payload, a unique `internal: true` network, fixed image IDs, and no notification worker. Mega2 listens on `0.0.0.0:9000` with database, Redis, S3 and base-directory settings; readiness waits for HTTP health, not only process state. Core probes use `/api/v1/status`, OpenAPI, artifact discovery and Git capabilities on the clone target. The clone reads `cl_webhook_outbox` on the promotable database before the probes, again after the probes, and again during teardown. Those rows must stay identical; a changed row refuses with `CLONE_OUTBOX_MUTATED`, and a teardown that cannot re-read the evidence refuses with `CLONE_OUTBOX_UNCHECKED`. A failed clone still removes only the data and Compose files this invocation created, and a later retry with the same token is allowed after that cleanup. Pre-existing clone data is left in place. Cleanup tracks owned data and Compose files, preserves pre-existing data, and verifies engine-scoped ownership before teardown. Cutover recovery returns the PG preimage in reverse `apply_order` before any Docker tag or rebuild attempt; maintenance ACL stays untouched. Recovery then repairs a missing private rollback tag in place from the recorded local image id. The fixed file is `rollback-compose-<tx_id>.yml`. The shared `:latest` tag is not retagged, removed, or rewritten.

#### Old-image precheck and missing-image recovery (DL-135)

Before the cutover, every recorded `sha256` image id must still exist locally and match the inspect result. A missing or mismatched image refuses with `ROLLBACK_IMAGE_MISSING`; an uncertain inspect is not treated as absence. A recorded id that is not a fixed `sha256` digest, including the shared `mega2:latest` name, refuses with `SHARED_LATEST_MUTATION` and the cutover action does not start. The check runs inside the recovery boundary, so the wrapper returns the recorded PG preimage in reverse `apply_order` and does not start the action. The precheck itself does not run Compose.

Recovery rechecks the recorded images independently of that first inspect. If the first inspect reported the image missing and a later recovery inspect finds the recorded local id, `repair_restore_rollback_tags` restores the missing private tag from that id and does not change the shared `:latest` tag. The rebuild then uses `rollback-compose-<tx_id>.yml`. If the image is still unavailable, recovery refuses with `ROLLBACK_IMAGE_MISSING` and skips Compose; the old services remain stopped until an operator restores the image. A failed recovery keeps the persisted fence so the operator can retry after the image is restored. Public `restore --confirm-destroy` stays `RESTORE_NOT_YET_ENABLED` until DL-136.

#### `DEP-DL-07` identity rebind and the `restart_policy` / `was_running` subset (DL-106)

**Frozen probe and rebind.** When the archive carries a physical identity binding, the restore probes an immutable `sha256` image id with `docker run --rm --network none --entrypoint mega2 <image_id> service rebind-storage-identity --help`. The help text must exit 0 and contain the exact option tokens `--database-url-fd`, `--target-server-address`, `--target-server-port`, `--expected-identity-json` and `--mode`; a floating image, partial option name or incomplete probe refuses with `MEGA2_IDENTITY_REBIND_UNSUPPORTED` before any mutation. Only that probe is offline. The selected host descriptor, defaulting to fd 3, is read in full before the mutating command. A missing, closed or empty descriptor refuses with `IDENTITY_REBIND_FAILED` and starts no rebind container. The runner receives that payload on its explicit `input` channel. The rebind then runs with `-i` on the selected target network (host networking by default), and the container reads the DSN from stdin as `--database-url-fd 0`. The DSN never appears in argv or error text. Exit 22 is `PG_IDENTITY_METADATA_MISMATCH` and exit 23 is `REBIND_PRECONDITION_FAILED`. `--non-interactive` before `restore` still reaches the closed gate.

**Source identity versus target readback.** `read_archive_identity` accepts only the unique canonical `pg-physical-identity.json`, checks its digest against the admitted index, and refuses an inconsistent aggregate binding flag. Identity flags must be JSON booleans; the integer `1` is not `true`. Archive and source evidence must name the same complete database set and agree on every per-database field. After the rebind, the SQL Catalog Oracle reads `current_database()`, live database/schema OIDs, the route function body, and the persisted `mst2_metadata_namespace` row (`database_oid`, `core_schema_oid`, `metadata_schema_oid`, `server_address`, `server_port`). The family table is queried only when `to_regclass` finds `mst2_metadata_family_identity`, and then only the real columns `core_schema_oid` and `metadata_schema_oid` are compared. `family_required: false` skips that table. Extra binding rows are not hidden with `LIMIT 1`. PostgreSQL `inet::text` values such as `127.0.0.1/32` compare equal to the bare target address. Expectations are bound to the actual target endpoint. Each bound database is read through a fresh database-specific client after each of the two target starts. A stale catalogue, a perturbed OID, a wrong address or port, a missing binding, or a client still attached to another database refuses with `SQL_CATALOG_ORACLE_MISMATCH`. `prepare_restore_before_clone` performs all rebinding and readbacks before `verify-clone`; a failed check starts no clone container.

**No hand-written catalogue SQL.** Every restore query and execute is passed through the SQL guard. The guard is an allowlist of this module's catalogue `SELECT` statements plus an exact `GRANT`/`REVOKE CONNECT` statement. Statement separators, SQL comments, `SELECT INTO`, side-effecting `SELECT` functions, and `UPDATE`, `INSERT`, `DELETE`, `ALTER`, `DROP`, `CREATE`, `MERGE`, `COPY` or `TRUNCATE` refuse with `IDENTITY_SQL_BYPASS_FORBIDDEN`.

**Stepped rollback.** The fence stores each service `max_retry_count` beside the 11-field snapshot. Fence `running` values and live inspect `Running` values must be real booleans before the first Docker mutation. The fixed rollback rebuild uses `compose up --no-start --force-recreate --pull never`, so recreation itself starts no service. Every present service then receives its recorded `restart_policy`, including `on-failure:<max_retry_count>`, before any start. Only services with `was_running == True` are started. A non-running service is stopped if preexisting state left it running, and the final inspect verifies policy, retry limit and running state. An absent service is never created, and an inspect error other than explicit container-not-found evidence refuses rather than inferring absence. The sum of unstarted `was_running == True` services, started non-running services and created absent services is `0`. The public `restore` entry stays closed with `RESTORE_NOT_YET_ENABLED` until DL-136.

#### Malicious archive members refuse as `RESTORE_ARCHIVE_UNSAFE` (DL-133)

The restore admission refuses five malicious member classes, and every refusal carries the same machine code `RESTORE_ARCHIVE_UNSAFE` with the offending member named in the message:

- **Absolute paths and `..` traversal.** A member whose name starts with `/` (or a drive prefix) or that carries a `..` path component is refused before extraction. The archive path itself may not be a symlink either. A name that is not already canonical — an empty segment, a `.` segment, a leading `./`, a trailing `/`, or a backslash — is refused before the duplicate check.
- **Links out of the archive root.** A restore archive never carries symlink or hardlink members: any link member is refused instead of being resolved.
- **Duplicate member names.** Duplicate detection keys each canonical name on `unicodedata.normalize("NFC", name).casefold()`, so `Data.bin` and `data.bin`, or an NFC name and its NFD spelling, cannot both be admitted. A second member can never quietly overwrite the first.
- **Compression bombs.** Each member is streamed and its streamed size must match the declared size. A declared or streamed size larger than the free space on the archive filesystem is refused while it streams. A legitimate member, including one larger than 32 MiB or a zero-filled dump, is admitted when that size fits. Expansion ratio alone is not a refusal.
- **SHA-256 tampering.** Each listed payload and provenance member is hashed while streaming and compared with the embedded `manifest.json` index. `manifest.json` is itself that index: the offline preflight does not authenticate the index against an external digest. One flipped byte in a listed member refuses with `RESTORE_ARCHIVE_UNSAFE`.

`refused_acceptance()` counts malicious probes that the preflight admitted; a clean refusal sum is `0`. It does not read the per-class counters. `unsafe_acceptance()` counts admitted archives, so a clean archive contributes `1` and every malicious probe contributes `0`. `archive_safety()` returns `ok=True` and `refused=None` for a clean archive, and re-raises a non-`RESTORE_ARCHIVE_UNSAFE` refusal such as `ARCHIVE_MODE_UNSAFE`. The class names come from `UNSAFE_MEMBER_CLASSES`.

#### Restore fence state, fixed rollback compose and the unified drain (DL-89)

**`restore-fence-state.json`.** The fence is written only after a complete read-only admission: `ok` is `True`, `committed` is `False`, `writes` is empty, `authority.allowed` is `True`, and the archive report carries a SHA-256. Any missing half refuses with `RESTORE_ADMISSION_INCOMPLETE` and writes nothing. The document is `0600` inside the `0700` project directory and carries the 11-field snapshot for every known service (`name`, `id`, `image`, `image_id`, `state`, `status`, `running`, `restart_policy`, `restart_count`, `exit_code`, `started_at`), `absent_services`, and `external_pg_lock_state`. Publication stages a unique `O_CREAT|O_EXCL|O_NOFOLLOW` file, fsyncs it, and links it into place without replacing an existing record. A concurrent second open keeps the first bytes. Re-entry validates the stored schema (`RESTORE_FENCE_STATE_SCHEMA`) and returns `written=False, reused=True` without an `unchanged` flag.

**Rollback tags and `rollback-compose-<tx_id>.yml`.** Before any container stops, every existing service is tagged `mega2-rollback-restore/<project>/<service>:<tx_id>`. The tag is bound to the fence `tx_id`. An existing tag is reused only when it already points at the recorded `image_id`; a different image refuses with `ROLLBACK_TAG_FAILED` and leaves the first tag in place. `render_restore_rollback_compose` refuses a service that has no recorded tag. The compose file is written atomically (`0600`) and references those tags. The shared `:latest` tag is never read or rewritten (`SHARED_LATEST_MUTATION`). Services in `absent_services` are never created.

**Unified external PostgreSQL drain.** `drain_old_generation` refuses before the first mutation unless the persisted fence matches `tx_id`, every present service has its recorded rollback tag, and `rollback-compose-<tx_id>.yml` matches those tags (`ROLLBACK_TAG_FAILED` / `ROLLBACK_COMPOSE_MISSING`). The managed names, the maintenance database and database `B` are checked first: a case-only collision such as `Project` and `project` refuses with `EXTERNAL_PG_SCOPE_AMBIGUOUS`, and `B` inside the managed set refuses with `EXTERNAL_PG_UNRELATED_DB_TOUCHED`, both with no `REVOKE`. The planned `REVOKE CONNECT` statements are checked against `B`, and `B` must accept a real read-only connection, before the first `REVOKE`. The drain then reuses the `external_pg_lock_state` preimage already stored in the fence and does not recapture ACLs after a `REVOKE`. The order is `REVOKE CONNECT`, then `docker update --restart=no` -> `stop` -> three-field `inspect`, then one scoped `pg_terminate_backend`, then `pg_prepared_xacts == 0`, then zero remaining backends. An open stop barrier refuses with `RESTORE_BARRIER_OPEN` before `pg_terminate_backend`. DL-134 owns the later acceptance of the stop and terminate steps; this card still refuses an open barrier. Prepared-transaction evidence must be exactly one non-null count; a missing or null result refuses with `EXTERNAL_PG_PREPARED_XACTS_PRESENT`. Remaining backends are listed without excluding a role by name. Only a PID proved by the installer query is excluded, and the zero-writer check retries for a bounded interval because termination is asynchronous. A backend that remains refuses with `RESTORE_WRITERS_PRESENT`.

**Database `B` stays healthy.** Catalog presence is not service health. `B` must appear in `pg_database` and accept an independent client that can read and perform a reversible write at each drain stage. A catalog row whose client connection fails refuses with `EXTERNAL_PG_UNRELATED_DB_ISOLATION` before any `REVOKE`. No drain statement may name `B`, and the maintenance database ACL is never touched.

#### The closed `restore` entry, service stop and scoped terminate (DL-134)

**The CLI entry stays closed.** The public `deploy-local.sh restore` route parses its arguments first. A bare `restore` with neither an archive nor `--confirm-destroy` refuses with `CONFIRM_DESTROY_REQUIRED` and exit code 2. `restore` with an archive operand or `--confirm-destroy` refuses with `RESTORE_NOT_YET_ENABLED` and exit code 78 until DL-136 opens the entry. An unknown flag refuses with `UNKNOWN_ARGUMENT`. The internal `restore_cli` helper refuses a closed entry with `RESTORE_NOT_YET_ENABLED` and exit code 2; that helper result is not the public shell exit. `RESTORE_CLI_OPEN` stays false, and the gate unlock card remains DL-136.

**Old-generation stop.** After the persisted fence, rollback tags and `rollback-compose-<tx_id>.yml` are verified, the drain performs `docker update --restart=no`, then `docker stop`, then `docker inspect` for every service that existed in the fence snapshot. Only services with `existed == True` are stopped; absent services are never created or stopped. The stop runs after `REVOKE CONNECT` and before the scoped terminate.

**Scoped terminate.** Once the containers are down and the stop barrier is closed, one statement evicts the residue: `SELECT pid, pg_terminate_backend(pid) ... WHERE datname = ANY($managed_dbs) AND pid <> pg_backend_pid() AND usename = ANY($managed_roles)`. The database predicate, the role predicate and the self-exclusion are all required. A bare database filter can include an unrelated role in a managed database. An `IN (...)` list is not the accepted spelling, and a reversed `datname <> ALL(...)` scope is refused. Each result row carries the backend PID and the boolean signal outcome. The report lists the PIDs whose signal returned true. A false signal refuses with `RESTORE_TERMINATE_FAILED`, and a row without an integer PID refuses with `RESTORE_TERMINATE_EVIDENCE`.

**Three-field barrier.** After the stop, every `existed == True` service must report boolean `running == false`, `restart_policy == "no"` and `status == "exited"`. `barrier_failure_count()` counts each `existed == True` service whose inspect is not closed on all three fields, including a service that is missing `restart=no`. The happy-path sum is 0. A missing or non-boolean `Running` refuses with `RESTORE_BARRIER_EVIDENCE` and is not treated as stopped. Any non-zero count refuses with `RESTORE_BARRIER_OPEN` before `pg_terminate_backend`, so the restore does not continue to a later staging step. The fence `external_pg_lock_state` preimage stays the bytes recorded before the drain; stop and terminate do not recapture it. Database `B` keeps an independent client that can read and perform a reversible write across the stop and the terminate.

#### `promotable` staging isolation and staged-abort recovery (DL-121)

**Staging into `promotable`.** The restore unpacks the archive payload into the `promotable` staging area (`promotable/var-lib-mega2` for the `/var/lib/mega2` members) only after the archive admission preflight passed. The staged files keep the recorded POSIX bits with the owner write bit restored (`0600` floor), so the staged data directory stays writable for the new generation, and the staging root is created `0700`.

**Source anchor isolation.** The archive source `.mega2-authority.json` — and every `provenance/` member — is never written to the host authority anchor. It is quarantined read-only (`0400`) inside `promotable/.quarantine/` with `classification="provenance-only"` and `adopted=False`. The host anchor bytes are compared before and after staging; a change refuses with `HOST_AUTHORITY_MUTATED`.

**Staged abort.** Any staging failure, including an extraction or `fsync` error, returns the external PG permission preimage strictly in reverse `apply_order` from the persisted `restore-fence-state.json`. A caller-supplied fence or `apply_order` override is refused, and a missing CONNECT preimage refuses instead of defaulting to `REVOKE`. Recovery then checks that the fixed `rollback-compose-<tx_id>.yml` names every present service and each local rollback tag, verifies that tag's inspected image id against the fence, and recreates the old generation from the inspected service definition with only the image pinned to that rollback tag (`--pull never`, `--force-recreate`). Restart policy and the recorded running state are restored and re-inspected. The shared floating `:latest` tag is never touched: a tag or compose line ending in `:latest` refuses with `SHARED_LATEST_MUTATION`, a missing or mismatched local rollback image refuses with `ROLLBACK_IMAGE_MISSING`, an incomplete rollback file refuses with `ROLLBACK_COMPOSE_DRIFT`, and services recorded as absent are never created. Failed staging residue is moved to `promotable-failed-<tx_id>` so a retry cannot mix generations. The `restore` CLI entry stays closed with `RESTORE_NOT_YET_ENABLED` in this card.

#### `verify-clone` isolation and pre-cutover failure recovery (DL-47)

**Exclusive `verify-clone`.** Before the cutover, the restore starts one exclusive clone of the staged `promotable` stack. The clone claims a per-run ownership record, uses a unique Compose project and a unique `internal: true` network, and refuses a colliding run. Every service is pinned to a recorded `sha256` image id; a bare repository name or a floating `:latest` refuses with `CLONE_IMAGE_NOT_FIXED`. The clone mounts only a disposable copy of the staged data, never the live directory. Notifications are switched off with the mega2 setting `MEGA_NOTIFICATION__ENABLED=false`. `internal: true` removes the egress path, so the clone cannot send a notification.

**Core read-only probes.** Readiness uses the same private compose file as `up` (`compose -f ... ps`) and retries a service that is still starting. Once every service reports running, the clone runs the DL-16 core read-only probes: `http.health`, `http.openapi`, `api.repos` and `git.capabilities`. The probe target is derived from the clone and published on a clone-only host port. A missing target, the live default `http://127.0.0.1:9000`, an empty probe list, or a missing transport refuses instead of reporting a green clone. Every probe uses only `GET`/`HEAD`/`OPTIONS`.

**`cl_webhook_outbox` stays untouched.** The clone requires a promotable outbox observer. The observer reads `id`, `state`, `lease_epoch`, `attempt_count` and `updated_at` before probing, after probing, and again through teardown. `pg=None` refuses with `CLONE_OUTBOX_UNCHECKED`. Any changed field refuses with `CLONE_OUTBOX_MUTATED`. Because the outbox worker starts with the server, the clone runs against the disposable copy so the promotable rows stay unchanged.

**Failure cleans the temporary clone.** The compose file lifetime is covered from the first write through teardown, including a failed outbox read. Whatever happens — a start failure, a readiness timeout, a probe failure or a mutated outbox — the owner is verified and the temporary clone is removed (`compose -f ... down -v --remove-orphans`). A failed `down` keeps the compose file and the ownership record for retry and refuses with `CLONE_CLEANUP_FAILED`. Success requires `temp_stack_removed`.

**Pre-cutover failure recovery.** When the cutover fails, recovery loads the persisted `restore-fence-state.json`, refuses a transaction or maintenance-database override, and requires every CONNECT preimage. It validates the pre-stop `rollback-compose-<tx_id>.yml`, repairs a missing private rollback tag from the recorded image id, returns the external PG lock preimage strictly in reverse `apply_order`, and then rebuilds the old generation from the inspected service definition with only the image pinned to that rollback tag (`--pull never`, `--force-recreate`). A rebuild error cannot skip the preimage return. The shared floating `:latest` tag is never read or rewritten (`SHARED_LATEST_MUTATION`), and the maintenance database ACL is never touched. The missing-image refusal reserved for DL-135 is not a separate contract of this card; recovery reuses the established rebuild checks. The internal `run_cutover_with_recovery` wrapper runs that recovery when a cutover action fails. The public `restore` entry stays closed: a bare `restore` still returns `CONFIRM_DESTROY_REQUIRED`, and `restore` with an archive or `--confirm-destroy` still returns `RESTORE_NOT_YET_ENABLED` until DL-136, as recorded in the preceding closed-entry section.

#### `ROLLBACK_IMAGE_MISSING` before the cutover (DL-135)

Before the cutover begins, every recorded local `image_id` of the old generation is inspected in the local engine (`cutover_image_precheck`). A recorded image the engine no longer holds, or an inspect result whose id does not match the fence, refuses with `ROLLBACK_IMAGE_MISSING` naming the service and the missing image, and the cutover never starts.

The same code guards the pre-cutover failure recovery: when a rebuild needs an image that is gone, `cutover_failure_recovery` returns the external PG preimage and refuses with `ROLLBACK_IMAGE_MISSING` before any compose call. A recorded `image_id` that is not a pinned `sha256` id refuses earlier with `SHARED_LATEST_MUTATION`, so the shared floating tag is never used as a rollback source. The `verify-clone` isolation, outbox evidence and cleanup rules from DL-47 stay in force. The public `restore` entry stays closed: a bare `restore` still returns `CONFIRM_DESTROY_REQUIRED`, and `restore` with an archive or `--confirm-destroy` still returns `RESTORE_NOT_YET_ENABLED` until DL-136.

#### `sync_manifest_durable` generation bump, re-sign, `dir-sync` roll-forward and pin steady state (DL-76)

**Verified durable generation commit.** After a complete green `verify-clone`, `commit_restore_cutover` holds one lock across manifest commit and activation. It loads the persisted fence, requires the transaction, Compose-service set, successful probes, unchanged outbox, removed temporary stack and final image map to agree, and validates the full candidate before writing progress. Project, deployment, authority root, challenge state and grants come from the manifest on disk; a foreign candidate refuses before mutation. The generation advances exactly once through `sync_manifest_durable`, and `authority_tx_id` never moves backwards.

**Restart and atomic re-sign.** The progress record stores the full candidate document, transaction, target generation and image map. If `os.replace` succeeded but the parent-directory sync failed, the same transaction first completes that pending sync and resumes from the recorded candidate or the already committed on-disk generation; reloading the manifest therefore cannot lock the cutover or bump twice. The target `.mega2-authority.json` is re-signed atomically from the exact committed manifest bytes without changing the data directory's mode. A retry of a completed transaction is read-only and cannot undo a later re-pin.

**Cleanup and pin steady state.** Compose container names are mapped to services through `com.docker.compose.service`, so only `mega2-active/<project>/<service>:current` is reset; shared `:latest` is never touched. The manifest retains the full preexisting pinned-service set and records `image_id`, `digest`, `digest_ref`, `repo_digests` and `current_tag`. The established renderer writes the `0600` `pinned-images-override.yml` with those dedicated tags, `pull_policy: never`, and the `website-db-init` bypass where applicable. Old-generation authority residue is removed only after re-sign, tagging and override, followed by a target-directory sync; a failed sync remains retryable. The `restore` CLI stays closed until its sole first-open card, DL-136.

#### Public `restore --confirm-destroy`, final production rebind and fence retirement (DL-136)

**First public opening and archive authority.** DL-136 opens `restore --confirm-destroy` through the real application dispatcher. A missing archive returns `RESTORE_ARCHIVE_MISSING` with exit code 2. A bare `restore` still returns `CONFIRM_DESTROY_REQUIRED`. The confirmed archive, confirmation and `--target-server-address` are bound to execution, and conflicting driver values refuse before mutation. The admitted archive digest and identity are carried through staging; a later path swap refuses with `ARCHIVE_IDENTITY_CHANGED`. The admitted archive's own `pg-physical-identity.json` is always authoritative. A disagreeing caller document refuses, and a bound archive requires the official production endpoint plus a successful frozen DEP-DL-07 help probe before tagging, fencing, REVOKE or the drain.

**Drivers.** Unit tests inject docker, PostgreSQL, runner, plan and transport drivers. The public dispatcher loads live docker and PostgreSQL drivers only when `MEGA2_AUTHORITY_ROOT` or `MEGA2_DEPLOY_DIR` contains `deployment-manifest.json` and `MEGA2_PG_HOST`, `MEGA2_PG_PORT` and `MEGA2_PG_USER` are set. Otherwise an existing archive returns `RESTORE_DRIVERS_REQUIRED`. A successful public restore against a live host is not exercised by the isolated unit suite. SQL dumps named `<database>.sql` in the archive are loaded by the caller-supplied `start_target` callback; `run_restore` does not load those dumps itself.

**Drain, clone and production boundary.** `drain_old_generation` runs inside the recovery boundary. A drain failure after the first mutation restores the CONNECT preimage and, when the stop barrier is closed, rebuilds the old generation; if the barrier prevents a safe restart, services stay stopped with an explicit error after CONNECT is restored. Clone-address rebind, two target starts and fresh catalog readbacks precede `verify-clone`. The official-address production rebind then validates every bound database against its own OIDs and the official endpoint before any production start. On a failed post-drain clone, recovery rebinds to the official address and reads it back before starting old containers; if that rebind fails, services stay stopped.

**Journalled payload promotion and roll-forward.** Payload promotion writes `.restore-payload-progress.json` before the first rename and fsyncs both affected parents. A retry detects `.restore-previous-var-lib-mega2-<tx>` and any `promoting`/`promoted` progress. If the on-disk generation is still the source generation, the previous payload is restored, including the case where no live payload existed. Once `generation + 1` may have occurred, or cutover progress is in `manifest`/`signed`/`tagged`/`override`/`done`, the restore strictly rolls forward: it never restores the old payload or starts old containers on new or ambiguous data. A pending directory sync for the same transaction is completed before admission.

**Pinned recreate, restart policy and residue retirement.** After commit, production containers are recreated from `pinned-images-override.yml` with `compose up --no-start --force-recreate --pull never`, the recorded `restart_policy` and `max_retry_count` are restored, each running image id is inspected, and only then are the recorded running services started. Cleanup of `promotable/` runs under the cutover lock only when the current fence transaction and owner match. Rollback compose and recovery files are removed before the fence, which remains last. A newer transaction's fence or `promotable/` tree is never deleted. Same-transaction leftover `promotable/` residue is quarantined on retry instead of failing `STAGING_RESIDUE` after another drain. Durable run progress records the archive digest, official endpoint and final readback; a completed-transaction replay requires that evidence to match.

#### Fence residue cleanup and the opened `restore --confirm-destroy` entry (DL-136)

**Fence residue cleanup.** After the cutover commit re-signs `.mega2-authority.json`, `cleanup_fence_residue` removes `restore-fence-state.json`, `rollback-compose-<tx_id>.yml`, `rollback-recovery-<tx_id>.yml` and each rollback tag with `docker image rm`. `count_fence_residue` then reports zero leftovers.

**The library `restore` entry opens.** This card sets `RESTORE_CLI_OPEN` and `gate_refusal_code("restore")` returns `None`. `restore --confirm-destroy` with a missing archive returns `RESTORE_ARCHIVE_MISSING`. An existing archive without wired drivers returns `RESTORE_DRIVERS_REQUIRED`. A bare `restore` still returns `CONFIRM_DESTROY_REQUIRED`. The bundled public shell route remains on the `app.py` gate, which is outside this card's write set, so `./deploy-local.sh restore` with an archive or `--confirm-destroy` still exits 78 with `RESTORE_NOT_YET_ENABLED`.

**Final production rebind.** Before production `mega2` would start on its official address, the restore runs the DEP-DL-07 rebind with a separate `--target-server-address` and `--target-server-port`, then reads the SQL Catalog Oracle again. A bound archive that would reach that start without the final rebind refuses with `PRODUCTION_REBIND_MISSING`, so the count of production starts missing the official-address rebind stays `0`.

**Fixed restore order.** `run_restore` drives read-only admission, rollback tags and `rollback-compose-<tx_id>.yml`, the fence record, the unified drain, `promotable` staging, the clone-address rebind, exclusive `verify-clone`, the official-address production rebind, the `generation + 1` cutover commit with re-sign and pin steady state, and finally fence residue cleanup. The shared floating `:latest` tag is never rewritten.

#### Read-only `update --check` drift report (DL-32)

**Opened check, closed update.** `./deploy-local.sh --non-interactive update --check` and the same command with `--dry-run` are read-only. A successful check exits 0 and prints `UPDATE_CHECK_READONLY` as the first line. A non-check `update` stays closed with `UPDATE_NOT_YET_ENABLED` until DL-77. Duplicate or unknown options exit 2 with `UNKNOWN_ARGUMENT`. The check reads the project authority manifest at `$MEGA2_DEPLOY_DIR/secrets/<project>/deployment-manifest.json`, defaulting the deploy directory to `~/.mega2`. A legacy root manifest is used only when that authority file is absent. Authoritative `pinned_images` win over an incidental `services` list.

**Output fields.** After the marker, the report prints `update_available`, `compose_drift`, and `compose_status` (`match`, `drift`, or `unavailable`). Each service row prints `name`, local `RepoDigest`, remote digest, `changed`, `status` (`unchanged`, `changed`, or `unavailable`), and `docker`. A missing local digest is `unavailable` with reason `local RepoDigest evidence is unavailable`. A missing remote digest is `unavailable` with reason `remote digest evidence is unavailable`. Neither case is reported as unchanged. The same floating tag is an update when the remote platform digest differs from the pinned child digest. A multi-arch index digest is resolved to the recorded platform child before comparison. With `MEGA2_UPDATE_CHECK_NETWORK=1` the check refreshes live registry evidence and does not trust a stale `registry-digests.json` entry. Without that flag it reads `registry-digests.json` beside the authority root or the deploy directory. `MEGA2_UPDATE_CHECK_DOCKER=1` adds a read-only `docker image inspect` and never tags, pulls, stops, or starts a container.

**Compose drift and `!override` conflicts.** The recorded baseline is `compose_baseline_sha256` on the manifest, or `compose-baseline.sha256`, or the SHA-256 of the deploy-time `official-base-compose.yml`. The current template is the official base Compose file for the deployment mode and platform: `linux-megaui-compose.yml`, `linux-storage-only-compose.yml`, `macos-orbstack-megaui-compose.yml`, or `macos-orbstack-storage-only-compose.yml`. The hash covers the original file bytes. If either the baseline or the current official file cannot be established, `compose_status` is `unavailable` and no conflict list is invented. When the current hash differs from the baseline, `compose_drift` is true and `override_conflicts` lists every local service whose override carries a real `!override` tag. The scan covers `pinned-images-override.yml`, `compose.override.yml`, and other `*override*.yml` files. It accepts a tag on the key line, on the following line, after an anchor, and in flow style. Comments, quoted scalars, and block-scalar text are ignored.

**Dual-repo release pairing.** In `megaui` mode on a public registry, both the deployed `mega2` tag and the deployed `megaui` tag must be concrete `X.Y.Z` versions, including a digest-pinned `repo:X.Y.Z@sha256:...` reference. `latest`, a missing service, or a prerelease tag is `unpaired`. Published pairs come from manifest `release_evidence` or `release-evidence.json`. Ambiguous records for the same `mega2` version are detected before the `megaui` tag narrows the match. A match requires one same-record pair. Historical pairs that do not match the deployed versions are `unpaired`. A private registry returns `not_applicable` and states that a private registry has no public release channel, so dual-repo pairing is not applicable. `storage-only` returns `not_applicable` because that mode publishes one repository.

**Zero writes.** The check compares only the manifest, `active-tags.json`, and `*-fence-state.json` before and after the read. It does not change the container set, request a write fence, rewrite the authority manifest, or overwrite an active tag.

#### Update preflight before any write (DL-21)

Canonical `(1)`–`(3)` for `update` is a read-only preflight. The library first
refuses the illegal bypass flags `--skip-pre-backup` and `--skip-pre-backup=*`
with `UPDATE_PRECHECK_FAILED` before any whole-tree disk snapshot. It then
refuses a residual foreign fence (`backup-fence-state.json`,
`restore-fence-state.json`, leftover `rollback-compose-*.yml` /
`candidate-compose-*.yml`, or a project-scoped `mega2-rollback/<project>/` /
`mega2-candidate/<project>/` tag) with `RESIDUAL_FENCE_STATE` and zero disk
writes. A fenced, locked, revoked, or disabled write authority is refused with
`WRITE_AUTHORITY_FENCED`. Inspection calls
`inspect_local_write_authority(manifest, "update", read_only=True)` with the
real Docker client, so authority anchors and the project-scoped residual tag
scan are part of the read-only budget.

The preflight resolves the active mode's administrator from
`external_admin_urls` and proves that role from `pg_catalog.pg_roles` (never
`pg_authid`). The connected identity must match that resolved administrator.
An empty managed-database list, an empty administrator map, or a control role
that does not match the active administrator URL refuses with
`UPDATE_PRECHECK_FAILED`. The administrator must not be a superuser
(`CONTROL_ROLE_IS_SUPERUSER`). Missing PostgreSQL evidence, an absent adapter,
empty rows, or malformed rows refuse with `BACKUP_CONSISTENCY_UNPROVABLE`. The
administrator must hold `pg_signal_backend`. Control and migrator roles must
hold an explicit direct `CONNECT` grant on each managed database, checked by
role OID even when `PUBLIC` also holds `CONNECT`; a `PUBLIC`-only or
inherited-only grant is not enough. Each business role must hold schema
`CREATE` on `public` in its target managed database. The role sets must
satisfy `$managed_roles ∩ $control_and_migrator_roles == ∅`.

Database non-sharing reuses the DL-85 `_check_unrelated_dbs` and
`_effective_b_roles` proofs across every non-managed database except the
maintenance database `postgres`. JSON-list ACLs, quoted role names, ownership,
and inherited membership are resolved in both directions. The required
non-inheriting `ADMIN OPTION` edge from the administrator to each managed role
is excluded before the unrelated-database check. A proven landing refuses with
`MANAGED_ROLE_ON_FOREIGN_DB`. Missing or malformed ACL evidence refuses with
`BACKUP_CONSISTENCY_UNPROVABLE`. A managed-role session on an unrelated
database remains an independent refusal.

An optional `external_mega2_migrator_url` is parsed as a PostgreSQL DSN.
User and database are percent-decoded. Query parameters that override `host`,
`hostaddr`, `port`, `dbname`, or `user` are refused. Schemes other than
`postgresql`/`postgres`, a missing host or database, a bad port, or a newline
are refused. The resolved identity must not cycle onto the business DSN, the
migrator DSN, or an admin URL, and the URL role must not overlap
`$managed_roles`. Connectivity is proven only through an injected read-only
connection factory that receives the full DSN; a missing factory or a failed
probe refuses with `UPDATE_PRECHECK_FAILED`. The probe is not skipped when
`external_admin_urls` is empty, and it does not fall back to `SELECT 1` on the
control connection. Migrations are not executed.

`CREATEROLE` is part of the Canonical external-PG capability set. DL-137
enforces it on this same preflight: the resolved active administrator must
hold `CREATEROLE`, and a missing bit refuses with
`BACKUP_CONSISTENCY_UNPROVABLE` before adoption.

Canonical `(3)` runs only after every read-only check passes. The write path
holds an exclusive `fcntl.flock` on `root/.lock` and the Docker authority lock
together, re-validates authority, anchors, transaction identity, fences, and
the PostgreSQL proofs under both locks, then calls
`commit_local_write_authority_adoption`. An unproven same-name
`update-fence-state.json`, including `{}`, refuses with
`RESIDUAL_FENCE_STATE` before adoption. A non-zero `docker images` result also
fails closed. A ready `v1` deployment records adoption without recreating
anchors. A legacy or schema-0 deployment creates the claim intent, labelled
`mega2-auth-*` volume and container, and the v1 manifest. Docker call counts
and lock counts come from the observed client calls. A dry run takes neither
lock and writes no Compose file. A lock-release failure is reported as
`LOCK_RELEASE_FAILED` and does not hide an earlier refusal or pretend the
adoption write did not commit.

Canonical `(4)`–`(5)` (`prepared`, rollback tags, and
`rollback-compose-<tx_id>.yml`) and the Stage A matrix belong to DL-90. The
non-check `update` CLI stays closed with `UPDATE_NOT_YET_ENABLED`.

A same-name `update-fence-state.json` is re-entry only when its schema is `mega2.update-fence-state.v1`, its operation is `update`, its project matches, and its transaction id is present. A contradictory operation, including `restore` under the update schema, is residual. The unrelated-database proof also reads `pg_shdepend` ownership and `pg_db_role_setting`, including quoted `array_out` role names, and expands `$managed_roles` through `inherited`. A dry run without a Docker client refuses with `BACKUP_CONSISTENCY_UNPROVABLE`. An interrupt releases both locks before it propagates. `update --check` still runs the DL-32 read-only report and is not reduced to the marker alone.

#### CREATEROLE proof for a consistent backup (DL-137)

After the read-only authority inspection and the non-superuser proof, the
update preflight queries `pg_catalog.pg_roles.rolcreaterole` for the resolved
active administrator, not a stale `control_role` label. The connected identity
must already match that administrator. An empty `external_admin_urls` map is
refused with `UPDATE_PRECHECK_FAILED` before any capability bit is accepted.
The value must be the boolean `true`. A missing adapter, a permission error,
an empty or malformed row, the string `'f'`, or a denied bit refuses with
`BACKUP_CONSISTENCY_UNPROVABLE` before dry-run success and before adoption.
The same proof runs again under `root/.lock` and the Docker authority lock.
The same Canonical `(1)`–`(3)` sequence still applies: no-cycle migrator URL
checks, `$managed_roles ∩ $control_and_migrator_roles == ∅`, direct explicit
`CONNECT` for control and migrator roles, `pg_signal_backend`,
`pg_auth_members` plus SQL and active-session proof that database `B` is not
shared, and schema `CREATE`. A dry run leaves the manifest bytes unchanged
and takes no write lock. Canonical `(4)`–`(5)` and Stage A remain DL-90. The
non-check `update` command stays closed with `UPDATE_NOT_YET_ENABLED`.
`update --check` continues to print the DL-32 read-only report.

#### Compose, old images, and external PostgreSQL precheck (DL-107)

These proofs run inside `precheck_foundations` after the DL-21 and DL-137
read-only checks, before adoption and before any `REVOKE CONNECT`, including
on a dry run. A refusal leaves the manifest bytes unchanged, commits nothing,
and issues no revoke. The DL-21 skip-pre-backup, migrator, lock, and
authority proofs, and the DL-137 `CREATEROLE` proof, stay in force. The
non-check `update` command stays closed with `UPDATE_NOT_YET_ENABLED` until
`DL-77`.

`update` Precheck reads the installed Docker Compose version with
`docker compose version --short`. The version must be a final `>= 2.24.4`
(`v2.24.4` and `2.24.4-desktop.N` count). A prerelease such as `2.24.4-rc.1`
or garbage such as `3garbage` refuses with `COMPOSE_OVERRIDE_UNSUPPORTED`.
The value stored on the spec is not the probe. Capability is then proven by
rendering a two-file model whose override replaces `env_file`, `environment`,
and `pull_policy` with the YAML `!override` tag. Help text is not evidence.
The rendered service must show `pull_policy=never` and empty environment
fields. A failed or unreplaced render refuses with
`COMPOSE_OVERRIDE_UNSUPPORTED`.

Every current controlled service needs a full `old_image_id`
(`sha256:` + 64 hex). The precheck lists live containers through
`docker ps`, reads the live image id from `docker inspect`, and then
requires `docker image inspect` `Id` to equal that `old_image_id`. A missing
live image id refuses even when the local image object still exists. An
empty inventory, a missing container, a mismatched live image, or a live
service omitted from the inventory refuses with `OLD_IMAGE_UNREADABLE`.
`existed: false` is not a current service. Authority and lock containers
named `mega2-auth-*` and `mega2-lock-*` are not application services.

`external_admin_url` must be a usable `postgresql://` or `postgres://` URL
for both `storage-only` and `megaui`. Role and database are percent-decoded.
Hyphenated roles and `channel_binding` are accepted. A bad port or a missing
shape refuses with `EXTERNAL_ADMIN_URL_INCOMPLETE`. Optional
`external_export_url` defaults to the admin URL for that mode and must sit
on the same host and port as the admin URL. A present but unusable exporter,
or an exporter on another cluster, refuses with `EXTERNAL_EXPORT_URL_INVALID`.
Admin, exporter, and business identities are proven separately: the connected
`current_user` and `current_database()` must match the URL that was selected.
Table, sequence, and RLS reads then run as the exporter role.

The managed database set is reconciled with the active mode. `megaui`
requires `mega` and `megaui`. An inventory that names an unmanaged database
refuses with `UPDATE_PRECHECK_FAILED`.

Before any revoke, each managed database runs in its own
`BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY` transaction that ends in
`ROLLBACK`, including when a later statement fails. The catalog, not the
caller's list alone, names the relations, and each snapshot keeps schema,
OID, and kind. Each table or partitioned table is locked with
`LOCK TABLE "schema"."name" IN ACCESS SHARE MODE NOWAIT` under
`lock_timeout='2s'`, then read. A materialized view is selected and is not
locked. Two relations that share a name in different schemas are distinct.
The catalog is read again after the locks; a changed snapshot refuses with
`UPDATE_PRECHECK_FAILED`. An empty caller map still reads the catalog. Missing
or malformed catalog evidence refuses; a catalog that itself proves the
database empty is a verified empty read.

Sequences come from the `SEQUENCES` catalog for each managed database, not
only from the caller list. Each sequence is checked with
`has_sequence_privilege(role, sequence, 'USAGE'|'SELECT')` as the exporter.
The count of missing `USAGE` plus the count of missing `SELECT` must be 0.
Any gap refuses with `SEQUENCE_PRIVILEGE_MISSING` and states both counts.

Before anything is written, the business DSN role must have
`has_schema_privilege(role, 'public', 'CREATE')` on each managed database.
A per-database `business_roles` override is honored when present.
Database-level `CREATE` on the admin session does not satisfy this. A missing
or unusable business DSN, or a role that lacks schema `CREATE`, refuses with
`CREATE_PRIVILEGE_MISSING`.

RLS uses two catalog reads of every eligible relation as the exporter. The
two snapshots must be identical, and each row must be fully visible. A
disagreement or an invisible RLS row refuses with `RLS_READ_MISMATCH`.

`pg_prepared_xacts` is
`SELECT count(*)::int FROM pg_prepared_xacts WHERE database = ANY($managed_dbs)`.
The managed list must be the reconciled set, and the result must be exactly
one integer row whose value is 0. A positive count refuses with
`EXTERNAL_PG_PREPARED_XACTS_PRESENT`. A missing, empty, or ambiguous row
refuses with `UPDATE_PRECHECK_FAILED` and is not treated as zero.

Other refusal codes from this card: `OLD_IMAGE_UNREADABLE`,
`COMPOSE_OVERRIDE_UNSUPPORTED`, `EXTERNAL_ADMIN_URL_INCOMPLETE`,
`EXTERNAL_EXPORT_URL_INVALID`, `SEQUENCE_PRIVILEGE_MISSING`,
`CREATE_PRIVILEGE_MISSING`, `RLS_READ_MISMATCH`,
`EXTERNAL_PG_PREPARED_XACTS_PRESENT`, `UPDATE_PRECHECK_FAILED`.
`update` itself remains `UPDATE_NOT_YET_ENABLED`.

#### Managed ACL preimage and the postgres database (DL-138)

These proofs run inside the same `precheck_runtime` call, after the DL-107
reads and before any `REVOKE CONNECT`. The sample is read-only. It does not
write a fence file, and it does not change a database ACL. The non-check
`update` command, including `./deploy-local.sh update` and `update --dry-run`,
stays closed with `UPDATE_NOT_YET_ENABLED` until `DL-77`. Opening that command
later still requires the DL-107 Compose and identity proofs below; this card
only records the preimage those later phases will restore.

Compose capability is the DL-107 probe, not the version string stored on the
spec and not `docker compose` help text. The precheck reads
`docker compose version --short`, requires a final `>= 2.24.4`, and then
renders a two-file model whose override replaces `env_file`, `environment`,
and `pull_policy` with the YAML `!override` tag. The rendered service must
show `pull_policy=never` and empty environment fields.

Identity is mapped per database. Admin, exporter, and business URLs are still
proven as connected `current_user` and `current_database()`. Table, sequence,
and RLS reads run as the exporter. The preimage then opens each managed
database on its own session and requires `current_database()` to equal that
database before reading `pg_namespace` or `pg_class`. A session that stays on
`postgres` is refused even when the relation query returns no rows. Optional
`external_export_url` is still checked per deployment shape; an unusable value
refuses with `EXTERNAL_EXPORT_URL_INVALID`.

The detached preimage keeps the canonical `external_pg_lock_state` fields:
`orig_managed_db_acl` and `orig_datacl` (exactly one `pg_database` row per
managed database; a missing row is `MANAGED_DB_MISSING`, while a present SQL
NULL `datacl` is kept), `orig_managed_db_settings`, `orig_db_settings`, and
`orig_db_gucs` as `{role, config}` rows that keep database-wide `setrole = 0`,
`orig_connlimit`, `orig_schema_table_acl` with `nspowner`, `nspacl`, and empty
schemas, `orig_default_acl`, `orig_role_privs`, `orig_role_connlimits`,
`orig_role_memberships`, `lock_phase="unmodified"`, and `apply_order`. Keys are
JSON strings. Mutable catalog values are copied. A row that lacks a projected
key, or whose database name does not match, refuses with
`UPDATE_PRECHECK_FAILED` and is not treated as SQL NULL.

Sampling runs in `BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY` and ends in
`ROLLBACK`. Managed ACLs and the maintenance database `postgres` ACL are read
before the other samples and again afterwards. The whole precheck also
compares the `postgres` ACL from before sampling through the end of the call.
Any drift refuses with `POSTGRES_ACL_CHANGED`. The maintenance ACL is not
rewritten.

### Local Traces and Cedar options

| Option | Deployment behavior |
| --- | --- |
| `traces.enabled` | Boolean, defaults to `false`. Only `mega2` receives enabled Traces settings. |
| `traces.server_id` | Omit on first enablement to let the installer generate and save a random UUID. The service never generates it. Later runs reuse it, even after disabling and re-enabling Traces. |
| `traces.scope` | Optional nonblank string. Only sent with enabled Traces. |
| `cedar.enforcement` | Defaults to `off`. Trunk requires `off`. Review also accepts `shadow` and `enforce`. Bot authentication requires `enforce`. |
| `cedar.policy_path` | Optional local file for deployment checks. In `--non-interactive` mode a missing file or directory in its place stops the update before writes. Only the active enforcement mode goes to the service. |

An explicit null, blank, malformed or all-zero UUID stops the update before writes. An enabled saved configuration must include the ID. Preview the effective settings with `--print-config` without saving changes.

Set `P` to the existing private project directory. Pass a flat JSON object on standard input to the command below, then run the wizard.

```bash
./deploy-local.sh --state "$P/state.json" --non-interactive
```

### Local deployment options for OCI, artifacts and Git

The Compose overlay sets these options only on `mega2`. Use JSON booleans `true` and `false` without quotes.

- `oci.enabled` and `artifacts.enabled` default to `true` and control the registry and repository artifact API independently. `oci.accept_user_tokens` defaults to `false`. Storage-only user token management also requires OCI and a configured website API URL.
- `oci.max_upload_chunk_bytes` defaults to `1G` (1073741824 bytes). Use a positive decimal integer with no leading zeros, optionally followed by `B`, `K`, `M`, `G` or `T`. Each step multiplies by 1024. Stay within unsigned 64-bit range and available RAM. Invalid units fail before writing, even with OCI disabled.
- `oci.max_layer_size` and `MEGA2_OCI_MAX_LAYER_SIZE` remain accepted. Explicit options override the environment. Both option names must agree in bytes. Every supplied size must be valid.
- `git.anonymous_access` defaults to `true` for clone and fetch. Omit `git.push_auth` for review mode. Storage-only requires trunk and disabled SSH receive-pack. Use `token` with a configured push token, or `none` only on controlled networks. The latter permits anonymous writes and triggers `git_push_auth_conflict` when anonymous reads are disabled.

Supply the JSON object on standard input to write the project overlay.

```bash
./deploy-local.sh --flags --non-interactive "$P/flags.json"
```

### MegaUI automation and Feishu SSO

For the MegaUI stack in §2.1, pass a flat JSON object on standard input. Use JSON booleans for switches and strings for credentials. Omit unused credentials. Keep input files private.

- Set `megaui.site_name` for the site and workspace, `megaui.admin_emails` for comma-separated administrators, and `ai.base_url`, `ai.api_key`, `ai.model` for AI.
- Set `megaui.auth.mode` to `standard` or `enterprise`. Set `megaui.email.enabled` and use `megaui.email_provider` to select `test`, `smtp` or `resend`. Set the sender with `megaui.email_from`. SMTP requires `megaui.smtp_host`. Use an integer from 1 to 65535 for `megaui.smtp_port` and supply `megaui.smtp_user` and `megaui.smtp_password` together. Resend requires `megaui.resend_key`.
- Enable `megaui.sms.enabled` with `megaui.sms.account_id` and `megaui.sms.auth_token`. Enable `megaui.oauth.enabled` with at least one pair, `megaui.google_id` and `megaui.google_secret` or `megaui.github_id` and `megaui.github_secret`. Setting a channel switch to `false` suppresses its credentials.
- `megaui.feishu.enabled` set to `true` selects enterprise Feishu login and requires both `FEISHU_APP_ID` and `FEISHU_APP_SECRET` before any write. Only `megaui-next` receives the Feishu credentials and key. `--print-config` and runtime logs must show `<redacted>` for each.
- Omit `ENTERPRISE_OTP_HMAC_KEY` to reuse the saved key or generate one from 32 secure random bytes. The installer publishes `private/ENTERPRISE_OTP_HMAC_KEY` atomically with mode `0600`. A normal `wipe` preserves it to maintain identity bindings. A manual replacement must encode exactly 32 bytes as 43 canonical unpadded base64url characters. Padding (`=`), other lengths and characters outside `A–Z`, `a–z`, `0–9`, `-`, `_` fail before writes.

Pass credentials on standard input to the command below. Use `--print-config` alone for a preview.

```bash
./deploy-local.sh --apply "$P"
```

### Use your own TLS certificate

The default is `tls.mode=auto-ca`. For `tls.mode=custom`, set `tls.cert_file` to a readable PEM chain with the server certificate first and `tls.key_file` to its matching unencrypted private key (`0600` or `0400`). Before startup, OpenSSL checks the key pair, expiry and trust chain. The SAN must cover the bound IP and any selected DNS name.

For a publicly trusted chain, omit `tls.ca_file` to use OpenSSL’s default trust store. No `ca.crt` is required. For a private issuer, set `tls.ca_file` to its CA bundle. Custom mode never creates `ca/`. Nginx mounts only the supplied files read-only (`:ro`).

Supply the TLS object on standard input for this check. For the wizard, export file paths in `DL_TLS_CERT`, `DL_TLS_KEY` and optionally `DL_TLS_CA`.

```bash
./deploy-local.sh --custom-tls "$IP" "$DNS"
```

### Automatic private CA

The default `tls.mode=auto-ca` creates `ca/` with mode `0700`. Distribute only `ca/ca.crt` to clients through a trusted channel. Keep both `ca/key.pem` and `tls/key.pem` on the host with mode `0600`.

On rerun, the installer checks that the CA certificate and key match. A mismatch or a conflicting `ca/ca.key` stops issuance before any changes. With at least 398 days remaining, the CA signs a 397-day `tls/server.crt` whose SAN includes the bound IP and optional DNS name. Below 398 days, the installer warns and blocks automatic renewal without changing files. Arrange manual CA rotation and update client trust.

`--dry-run` checks existing files read-only and creates no directories, certificates or keys.

Run this read-only check for the project directory.

```bash
./deploy-local.sh --dry-run "$P" "$IP" "$DNS"
```

## 15. macOS OrbStack project names (DL-43)

On macOS, the logical project `mega2` keeps the container name `mega2-rustfs` and the host route `http://mega2-rustfs.orb.local:9000`. Any other logical project, including a name that matches a Compose YAML `name` such as `mega2-macos`, uses `{project}-rustfs` and rewrites every un-overridden `mega2-rustfs.orb.local` URL to `http://{project}-rustfs.orb.local:9000`.

The container port in those URLs stays `9000` even when the host S3 publish moves. `http://rustfs:9000` inside the Compose network is left unchanged. An explicit gateway or custom URL is not rewritten. Two projects rendered one after another do not change each other's output. Linux renders do not add the Orb container name.

## 16. Eleven role ports (DL-25)

`options_schema.py` registers exactly eleven role ports: `ports.mega2_http`, `ports.ssh`, `ports.postgres`, `ports.redis`, `ports.rustfs_api`, `ports.rustfs_console`, `ports.web`, `ports.collab`, `ports.gateway_web`, `ports.gateway_git`, and `ports.gateway_object`. Each accepts 1 through 65535. A value below 1 fails before any file is written. The earlier keys `ports.mega2_ssh` and `ports.gateway_ssh` stay declared.

Defaults follow the four root Compose files and the existing schema: HTTP 9000, SSH 2222, Postgres 15433, Redis 16380, RustFS API 29000, RustFS console 29001, web 7001, collab 7002, gateway 8443 / 9443 / 10443. The RustFS console listens on container port 9001 and is not published until its host port is set explicitly. SSH is one role: the host port is the gateway mapping when ingress is external, and Mega2 listens on 12222 (or 12223 when that would collide with the gateway port).

Database, Redis, RustFS, Mega2, web, and collab bind `127.0.0.1`. Only an external gateway uses `access.bind_ip`. The default bind is never `0.0.0.0`. Inactive roles, including web and collab in storage-only mode, are not part of the collision check. Two active roles on the same bind address and port fail with both key names and write nothing.

A published set that differs from the root file is emitted once per service as `ports: !override`, containing every published mapping for that service. Linux Mega2 HTTP changes the host-network command instead of a `ports` list. Unchanged published ports are left to the root file. The four root Compose files stay unmodified.

## 17. Host port probe (DL-83)

Before Compose up, every active host bind is probed with a TCP bind. The probe socket is closed immediately. An occupied port blocks the render: the diagnostic names the config key, the exit status is non-zero, and the overlay file is not written.

`ports.auto_avoid` recommends the next free port, starting at the occupied port plus one and looking at most 64 candidates. The recommendation is returned without writing the conflicting overlay. Changing a port recomputes only the auto URLs that depend on it. Explicit values, including an explicit public URL or an explicit database URL, stay as entered.

A listener recorded for the same project while that container is running is treated as our own port and does not block a reinstall. A listener from another project, or a stopped record, is not exempt.

## 18. Images and restart policy (DL-26)

Nine image keys are taken from the four root Compose files: `images.mega2`, `images.postgres`, `images.redis`, `images.rustfs`, `images.rustfs_init`, `images.megaui_next`, `images.megaui_collab`, `images.website_db_init`, and `images.nginx`. Digests and registry hosts are preserved until an operator sets `images.tag`.

A non-empty explicit `images.tag` rewrites the tag of each rendered reference and drops a trailing `@sha256` digest. A registry port such as `registry.example:5000` stays in the name. `images.pull_policy` is `always`, `missing`, or `never`, and the rendered services receive that policy.

`runtime.restart_policy` defaults to `unless-stopped` on long-running services, including `rustfs-init`. `website-db-init` is always `restart: "no"`. storage-only output omits `megaui-next`, `megaui-collab`, and `website-db-init`. An image reference that contains a control character or a newline is rejected before any file is written. The four root Compose files stay unmodified.

#### Read-only update check (DL-32)

`update --check` compares each running service RepoDigest with the candidate
digest, treats a changed floating-tag remote digest as an available update, and
hashes the official base Compose file. When that hash drifts, the check lists
every local service whose Compose fragment carries a `!override` key.

On the megaui public release channel the version pair comes from published
release evidence. A private registry, and a storage-only layout, state a
concrete reason that public dual-repo pairing does not apply. The check prints
`UPDATE_CHECK_READONLY` and mutates no container, tag, fence, or manifest.
Non-check `update` stays closed with `UPDATE_NOT_YET_ENABLED`.

#### Five monotonic sub-phases through fencing (DL-90)

The phases are `prepared`, `updating_intent`, `fencing_services_and_db`,
`stage_b_mutating`, and `writes-open`. Regression raises `PHASE_REGRESSION`.

`prepared` writes `update-fence-state.json` at mode `0600` inside a `0700`
directory, with the 11-field service snapshot, and stops or tags nothing. The
write uses a private temporary file, `fsync`, replace, and a parent-directory
sync under the deployment lock. A crash re-enters from that persisted fence and
leaves zero intent or fence residue. `updating_intent` is a pure intent phase:
it records `acl_revert_intent` and the complete managed ACL preimage from
`pg_database`, per-database `pg_class` via `current_database()`, role settings,
and role connection limits before any `REVOKE CONNECT`. That phase takes no
write lock, stops no container, and writes no rollback tag or
`rollback-compose`. A crash after `acl_revert_intent` and before the completed
fencing marker, including a crash before `stop_barrier_started`, replays the
exact managed ACL preimage. `GRANT CONNECT ... TO PUBLIC` is not the restore
path, and the postgres maintenance ACL stays unchanged. Re-entry removes only
artifacts owned by that transaction and does not delete unrelated compose files.

An interrupted stop does not persist `fencing_services_and_db`. Disk stays at
`updating_intent`. Re-entry restores the service preimage and the ACL preimage,
and host port `15433` plus RustFS stay writable until fencing completes. The
happy path follows one drain order:
`REVOKE CONNECT -> stop -> scoped terminate -> zero writers`. Scope is checked
before the first mutation. For every managed database in `apply_order` the
updater runs `REVOKE CONNECT ON DATABASE <db> FROM PUBLIC, <managed_roles>`
with quoted identifiers, then confirms each managed role lost `CONNECT` and the
control role kept it. Before the first service change it persists
`stop_barrier_started` while the disk phase is still `updating_intent`. Each
`existed==True` service then receives `--restart=no`, `stop`, and a three-field
inspect of `running`, `restart_policy`, and `status`. The updater then runs
scoped `pg_terminate_backend` against `pg_catalog.pg_stat_activity` for the
managed databases and managed roles, confirms zero remaining writers, and
closes host port `15433` and external RustFS. Only after that drain and both
write barriers succeed does the fence persist `fencing_services_and_db`. A
service with `existed` false is not stopped. The control role stays connected
and unrelated database `B` stays writable. Empty or malformed catalog rows fail
closed. A missing, stale, or mismatched fence refuses the transition.

Backup reuse stays on the existing `DL-19` / `DL-73` / `DL-67` / `DL-88` /
`DL-105` path. Candidate images consume only the precheck `@sha256` digest
and are tagged `mega2-candidate/<project>/<service>:<tx_id>`; the shared
`:latest` tag is never rewritten. Canonical Row 3 and Row 4 refuse with
`MEGA2_STANDALONE_MIGRATE_UNSUPPORTED` when a mega2 migration is required
and either standalone migrate support or `external_mega2_migrator_url` is
missing. Non-check `update` stays closed with `UPDATE_NOT_YET_ENABLED`.

#### Isolated verify-clone, candidate pre-pull, and the Stage A row matrix (DL-139)

Before any production change, precheck pulls each candidate service by the
precheck `@sha256` digest, inspects the local image id, and tags only
`mega2-candidate/<project>/<service>:<tx_id>`. The shared `:latest` mapping is
compared as a repository, tag, and full image-id map before and after that
pull, including a repoint or deletion of an existing tag. A manifest digest is
not treated as the local image id. Each service keeps its own digest and
inspected id on `update-fence-state.json`.

The dual-image `--help` probe runs in that same precheck, after the candidate
pre-pull and before `prepared`. Each probe is
`docker run --rm --network none --entrypoint mega2 <image_id> service rebind-storage-identity --help`
against the real old and candidate image ids. The conclusion requires exit
code 0 and `--database-url-fd`, `--target-server-address`,
`--target-server-port`, `--expected-identity-json`, and `--mode`. Both
conclusions are frozen into `update-fence-state.json`. An unfinished fence is
refused under the deployment lock, and the previous fence bytes stay unchanged.

After the kick, fencing rechecks `pg_prepared_xacts == 0` and raises
`EXTERNAL_PG_PREPARED_XACTS_PRESENT` when a prepared transaction remains. That
refusal restores the service preimage and the managed ACL preimage, and host
port `15433` plus RustFS stay writable because the completed fencing marker is
not published.

Isolated `verify-clone` measures `needs_mega2_migration` only from three
classes: `seaql_migrations`, the `queue_control` seed, and
`qualified_metadata_family`. Caller-supplied evidence strings are ignored.
Missing evidence raises `INIT_EVIDENCE_AMBIGUOUS`. `needs_website_db_init_change`
is measured there only when `has_website_db_init` is true, which is the megaui
shape; storage-only does not compute that flag, and mega2 drift does not set
it. Canonical Row 1 is storage-only with no mega2 delta. Row 2 is megaui with
no mega2 delta and no website init change. Row 3 is storage-only with a mega2
delta. Row 4 is megaui with a mega2 delta or a website init change. Row 3 and
Row 4 raise `MEGA2_STANDALONE_MIGRATE_UNSUPPORTED` when a mega2 migration is
required and either standalone `mega2 service migrate` support or
`external_mega2_migrator_url` is missing. Backup reuse stays on the existing
`DL-19` / `DL-73` / `DL-67` / `DL-88` / `DL-105` path. The drain order remains
`REVOKE CONNECT -> stop -> scoped terminate -> zero writers`. Non-check
`update` stays closed with `UPDATE_NOT_YET_ENABLED`.

#### Stage A rollback tag, rows and rebind precheck (DL-108)

`arm_rollback` only tags each service's frozen `image_id` as
`mega2-rollback/<project>/<service>:<tx>` and atomically publishes
`rollback-compose-<tx>.yml` with `pull_policy: never`. It does not stop
containers. A crash after the tag and before that file leaves the tag and no
compose file; recovery does not treat that as a stopped service because
`stop_barrier_started` is still false.

The drain order is `REVOKE CONNECT` on each managed role, then
`docker update --restart=no`, `docker stop`, and `docker inspect` of
`running=false`, `restart_policy=no`, `status=Exited`. The fence records
`stop_barrier_started` only after that inspect. A missing or conflicting
`image_id` refuses before any stop.

Rebind reads only the fence `help_probe` for both the old and candidate
images. Those probes are `docker run --network none --help <image_id>`.
If either image lacks `--target-server-address`, the result is
`MEGA2_IDENTITY_REBIND_UNSUPPORTED`, before any GC-06 target check. A concrete
target is required; `None` does not match `None`. When both images support the
flag and the target matches, Stage A returns `DEFER-DL-04` and does not revoke
or stop. The catalog oracle reads `pg_catalog.pg_control_system()`,
`to_regclass('mst2_metadata_namespace')`, `pg_database.oid`,
`pg_namespace.oid` and `pg_get_functiondef` for `mst2_route_scope_valid`.
`update` without `--check` stays `UPDATE_NOT_YET_ENABLED`.

#### Prepared intent and the fencing barrier (DL-90)

`phase_prepared` writes `update-fence-state.json` at mode `0600` under a `0700`
authority root. The service tuple has the canonical 11 fields. No tag is
created and no container is stopped. A crash after that write is reconciled by
re-reading the fence and deleting only that owned file.

`phase_updating_intent` samples `pg_catalog.pg_database` and `pg_catalog.pg_class`,
stores `orig_managed_db_acl` and `orig_role_connlimits`, and sets
`acl_revert_intent` before any `REVOKE`. `stop_barrier_started` stays false.
Recovery replays role grants to the recorded ACL. It does not grant `PUBLIC`
unless the preimage had `PUBLIC`, and it does not touch the `postgres`
maintenance ACL.

`phase_fencing` revokes managed roles, sets `--restart=no`, stops, and inspects
before it publishes `subphase=fencing_services_and_db`. Terminate uses
`pg_stat_activity` with `usename = ANY(managed roles)` and never the control
role. Database `B` is not revoked. Host port 15433 and the RustFS write flag
close only after the marker. A stop that fails does not publish the fencing
marker; ACL and restart policy are restored from the pre-stop snapshot.
`update` stays `UPDATE_NOT_YET_ENABLED`.

#### Candidate digest pull and verify-clone evidence (DL-139)

After the managed-role kick, Stage A queries `pg_catalog.pg_prepared_xacts`
again with `database = ANY(managed_dbs)`. A missing row refuses with
`UPDATE_PRECHECK_FAILED`. A positive count refuses with
`EXTERNAL_PG_PREPARED_XACTS_PRESENT` and `rollback_refusal` restores ACL,
restart policy and running state before deleting only this transaction's
compose files and tags.

`pull_candidates` pulls `repo@sha256:<digest>` and tags only
`mega2-candidate/<project>/<service>:<tx>`. The local image id comes from
`docker image inspect`, not from the registry digest alone. Any change to an
existing `:latest` mapping, including a retarget of a tag that already existed,
refuses with `LATEST_TAG_MUTATED`.

`needs_mega2_migration` and `needs_website_db_init_change` come from explicit
verify-clone classes `absent`, `stamp_match` and `stamp_drift`. A missing key
is `INIT_EVIDENCE_AMBIGUOUS`, not a silent match. Website evidence is not
copied from the mega2 class, and storage-only never sets the website flag.
Rows 3 and 4 require both a supported migrator command and
`external_mega2_migrator_url`; either gap is
`MEGA2_STANDALONE_MIGRATE_UNSUPPORTED`.
The help probe runs `docker run --network none --help <image_id>` for the old
image and the candidate image, and the fence stores both results before the
pre-pull. `update` stays `UPDATE_NOT_YET_ENABLED`.

#### Refusal rollback and the real-positive deferral (DL-140)

A real positive rebind (`needs_rebind` with both images advertising
`--target-server-address` and a concrete matching target) stays `DEFER-DL-04`.
`run_stage_a` returns that code before `REVOKE`, tag, or stop. N/N and N/Y do
not mutate ACL, tags, or the fence after the probe is recorded. Y/N, where the
recorded probe lacks the capability, is `MEGA2_IDENTITY_REBIND_UNSUPPORTED`
with the same zero-mutation rule.

`rollback_refusal` is the refusal path of `run_stage_a`. It restores each
recorded managed ACL by granting only the roles in the preimage, restarts
services that were running, and deletes only `mega2-rollback/<project>/...:<tx>`
and `mega2-candidate/<project>/...:<tx>` plus this transaction's compose files.
The fence is removed last, and only after `docker update` and `docker start`
both return 0. Shared `:latest` tags are never removed. A Y/Y Stage B
interruption keeps `pre_stop_services` for the pre-stop image, restart policy
and running bit. `update` stays `UPDATE_NOT_YET_ENABLED`.

### Connection privileges and preflight snapshots

Business logins form `$managed_roles`. Keep them separate from the administrators, exporters, initializers, migrators and designated owner in `$control_and_migrator_roles`. Split shared logins before proceeding. Use non-superusers. The administrator must own existing managed databases and hold `CREATEROLE` plus unconditional administration-only (`ADMIN OPTION` with inheritance disabled, `NOINHERIT` / `INHERIT FALSE`) grants over every managed role, regardless of unrelated databases. Grant every control and migration role direct `CONNECT` on each existing managed database. Grants to `PUBLIC` and unrelated roles fail validation. Business roles need `CREATE` in the `public` target schema of existing managed databases. Each existing managed database must also contain a `public` schema, all relation owners in existing managed databases must be non-superusers, and existing website relation owners are treated as `$control_and_migrator_roles` (disjoint from `$managed_roles`, holding direct `CONNECT` on all existing managed databases, reachable via membership from the website migrator, and allowed to lack `LOGIN` only when not used as a configured DSN identity). Allow at least four engine migrator connections or an unlimited connection count. When `database.external_prebuilt=false` and `database.external_db_init_admin_url` confirms via `pg_database` that the website target database does not exist yet, preflight skips per-database ownership, `CONNECT`, ACL, `CREATE`, and `REVOKE CONNECT` checks for that absent database and records it in `absent_dbs`, while still checking all existing managed databases, all configured roles, and database B isolation.

Across the sampling window, the installer uses separate read-only queries to verify sample-point consistency of roles, memberships (including effective inheritance), dependencies, ACLs and sessions—and re-reads roles, memberships, and databases after the per-database ACL re-reads—to rule out shared logins or inherited groups in unrelated database B (excluding the maintenance database `postgres`). `external_pg_lock_state` captures database ACLs, settings, role connection limits, schema and table ACLs, and `absent_dbs`. The sole planned connection fence uses `REVOKE CONNECT` on existing managed databases. Preflight leaves it unexecuted and preserves the maintenance database `postgres`.

The administrator must also hold `pg_signal_backend` membership (`USAGE`, inheritable on PostgreSQL 16+; on PostgreSQL 15 and earlier, `MEMBER` when using `NOINHERIT`, activating it with `SET ROLE pg_signal_backend` before signaling backends). Missing usable `pg_signal_backend` privilege, inherited-only migrator `CONNECT`, or granting a managed role to any role outside the managed set and the designated administrator (including logins used in unrelated database B) stops the operation before writes. On PostgreSQL 16+, if another `CREATEROLE` role created a managed role, revoke its stale creator grant or recreate the role through the designated administrator; ask the database administrator to separate logins and confirm direct grants before retrying.

## 19. Traces server identity and Cedar policy switches (DL-08)

`options_schema.py` registers the Traces and Cedar switches consumed by the
installer and by `compose_gen.py`:

| Option | Type | Default | Notes |
| --- | --- | --- | --- |
| `traces.enabled` | boolean | `false` | Enables the Traces archive service. |
| `traces.server_id` | string | generated | Canonical non-nil UUID; generated on first enable and persisted. |
| `traces.scope` | string | unset | Optional non-empty scope label injected as `MEGA_TRACES__SCOPE`. |
| `cedar.enforcement` | enum | `off` | `off`, `shadow` or `enforce`; anything but `off` requires `monorepo.push_policy=review`. |
| `cedar.policy_path` | path | unset | Cedar policy file; required when enforcement is not `off`. |
| `monorepo.push_policy` | enum | `trunk` | `trunk` or `review`. |

Enabling `traces.enabled` for the first time generates a non-nil version 4 UUID,
marks it explicit (`provenance: "generated"`), and persists it for reuse across
subsequent state loads. An invalid UUID for `traces.server_id` is rejected
before any state is written with `INVALID_TRACES_SERVER_ID`; an explicit empty
or null `traces.server_id` while `traces.enabled=true` is rejected with
`TRACES_SERVER_ID_REQUIRED`, whereas an absent `traces.server_id` is allowed
when `traces.enabled=false`. Whitespace-only `traces.scope` values are rejected
before write with `INVALID_VALUE`, and `$` characters in `traces.scope` are
escaped to `$$` at the Compose YAML output boundary. When `traces.enabled` is
true, `compose_gen.py` injects `MEGA_TRACES__ENABLED`, `MEGA_TRACES__SERVER_ID`
and optional `MEGA_TRACES__SCOPE` into `mega2` only. When `cedar.enforcement` is
`shadow` or `enforce`, `compose_gen.py` injects `MEGA_CEDAR__ENFORCEMENT`,
`MEGA_CEDAR__POLICY_PATH` and `MEGA_MONOREPO__PUSH_POLICY=review` into `mega2` so
the rendered stack satisfies `src/config/validate.rs`; disabled switches inject
nothing into any container environment. In `--non-interactive` mode, a
`cedar.policy_path` that is not an existing regular file fails closed before
changes with `CEDAR_POLICY_FILE_MISSING`. The install guard
`dl08_cedar_install_guard` inspects every `MEGA_CEDAR__ENFORCEMENT` entry (in
both YAML map and list syntax) for `off`, `shadow` or `enforce`, checks
`MEGA_MONOREPO__PUSH_POLICY=review` when present, and verifies the regular file
at `MEGA_CEDAR__POLICY_PATH` from the Compose file or state.

```bash
./deploy-local.sh --set traces.enabled=true --print-config
./deploy-local.sh --set cedar.enforcement=shadow --set monorepo.push_policy=review \
  --set cedar.policy_path=/etc/mega2/team.cedar --print-config
```

#### Digest pull, evidence classes, and the row matrix (DL-139)

After the scoped kick, `pg_catalog.pg_prepared_xacts` is rechecked and must
stay zero. A missing catalog row fails closed. A pending two-phase
transaction raises `EXTERNAL_PG_PREPARED_XACTS_PRESENT`. The candidate is
pulled only as `repo@sha256:<64 hex>` from the precheck digest and tagged
only as `mega2-candidate/<project>/<service>:<tx_id>`. The shared `:latest`
tag is never changed. `candidate-compose-<tx_id>.yml` is deleted in a
`finally` block.

Evidence classes are `absent`, `stamp_match`, and `stamp_drift`. Only
`stamp_drift` sets a need. Ambiguous evidence raises
`INIT_EVIDENCE_AMBIGUOUS`. `needs_website_db_init_change` uses the same
three classes. When a mega2 migration is needed and standalone migration is
unsupported, storage-only is row 3 and megaui is row 4, both raising
`MEGA2_STANDALONE_MIGRATE_UNSUPPORTED`. Help probes for the old and
candidate images are stored on `update-fence-state.json` during
`updating_intent`. Canonical Stage A then pre-pulls the candidate and
rechecks `pg_prepared_xacts` after the scoped kick. Non-check `update`
stays closed with `UPDATE_NOT_YET_ENABLED`.

#### Rollback tags, Stage A, and rebind refusal (DL-108)

Canonical `(5)` writes the project rollback tag
`mega2-rollback/<project>/<service>:<tx_id>` and the atomic
`rollback-compose-<tx_id>.yml` that references that tag, both strictly
before stop. Canonical `(4)` remains the prepared / updating_intent
boundary and does not write those artifacts.

Row 1 (`storage-only`, `delta==0`) and Row 2 (`megaui`, `delta==0`, no
optional `external_mega2_migrator_url`) independently skip Stage B and
keep empty `restore_entries`. Stage A `verify-clone` consumes only the
`help_probe` stored on `update-fence-state.json`. The GC-06 stub refuses a
missing `--target-server-address` with `GC06_UNSUPPORTED` and a mismatch
with `GC06_TARGET_MISMATCH`. The SQL catalog oracle reads
`pg_catalog.pg_control_system()` and raises
`PG_IDENTITY_METADATA_MISMATCH` on drift. A rebind need without
`DEP-DL-07` raises `MEGA2_IDENTITY_REBIND_UNSUPPORTED` with zero ACL,
stop, or fence writes. Non-check `update` stays closed with
`UPDATE_NOT_YET_ENABLED`.

#### Rebind matrix and same-generation restore (DL-140)

The real positive case, where a rebind is needed and `DEP-DL-07` is
present, returns `DEFER-DL-04` with zero mutations. Rollback never
modifies a shared `:latest` tag. The N/N, N/Y, and Y/N cells change no
ACL, stop no service, and write no fence. Y/N raises
`MEGA2_IDENTITY_REBIND_UNSUPPORTED`.

An interrupt while the subphase is `stage_b_mutating` and
`stop_barrier_started` is set still means same-generation restore
applies. A refusal restores the PostgreSQL preimage through
`GRANT CONNECT` and a catalog re-read, restores originally running
services and restart policy, and leaves no fence, transition file, or
rollback or candidate tag. Non-check `update` stays closed with
`UPDATE_NOT_YET_ENABLED`.

#### Stage B migrators on an isolated network (DL-48)

`stage_b_mutating` is persisted only when `needs_mega2_migration` or
`needs_website_db_init_change` is set. The four flag rows are:

| `needs_mega2_migration` | `needs_website_db_init_change` | `stage_b_mutating` / `stage_b_helpers` | injected env | completion |
|---|---|---|---|---|
| false | false | not persisted; no helper starts | none | not written |
| true | false | persisted before launch | `MEGA_DATABASE__DB_URL`, `DATABASE_ADMIN_URL` at `127.0.0.1:5432` | `website_db_init_completed` is false until `mega2 service migrate` succeeds, then true |
| false | true | persisted before launch | `DATABASE_URL`, `DATABASE_ADMIN_URL` at `127.0.0.1:5432` | `website_db_init_completed` is false until `website-db-init` succeeds, then true |
| true | true | persisted before launch | `DATABASE_URL`, `MEGA_DATABASE__DB_URL`, `DATABASE_ADMIN_URL` at `127.0.0.1:5432` | false until both helpers succeed, then true |

Both flags false leave the fence outside Stage B and start no helper.
`stage_b_helpers` are registered on `update-fence-state.json` before any
helper starts. The builtin topology starts a detached, data-backed
temporary PostgreSQL with `--network none` and a helper with
`--network container:<pg>` that reaches `127.0.0.1:5432`. Helper DSNs are
rewritten to that loopback address. Secrets travel in mode-0600 env
files, not as `-e KEY=value` on the docker argv. No host port is
published. `DATABASE_URL` is injected for `website-db-init` only when
`needs_website_db_init_change` is set. Stage B requires the external
managed-database write lock to be held before launch and does not
`GRANT` it back when helpers exit. A failed helper leaves
`website_db_init_completed` false. The write lock stays held until
DL-77 `writes-open` or a DL-49 rollback. Non-check `update` stays closed
with `UPDATE_NOT_YET_ENABLED`. DL-77 owns the production caller that
opens that gate.

#### External PostgreSQL lock through Stage B (DL-79)

External Stage B does not reuse the builtin `--network none` helper.
Helpers join a reachable bridge network and keep the configured external
host in each DSN. Before any helper starts, Stage B validates that
`managed_dbs` and `apply_order` are the same unique set and exclude
database `B`, then applies
`REVOKE CONNECT ON DATABASE <managed_db> FROM PUBLIC, <managed_roles>`
and checks `has_database_privilege(..., 'CONNECT')`: every managed role
has lost CONNECT and every `$control_and_migrator_roles` member has kept
it. It then runs
`SELECT pg_terminate_backend(pid) FROM pg_catalog.pg_stat_activity WHERE datname = ANY($managed_dbs) AND usename = ANY($managed_roles) AND pid <> pg_backend_pid()`.
Database `B` stays readable and writable: Stage B reads a `B`-specific
value, performs a reversible write, and reads the original value back.
`website-db-init` logs in as the migrator, not locked-out `mega_app`.
The helper environment never sets global `PGOPTIONS`. Per-DSN
`options=` is URL-encoded with `%20`, merged into any existing
`options` value, and keeps the original query string. The mega2
migrator DSN is `external_mega2_migrator_url` with
`-c default_transaction_read_only=off -c role=<mega2_schema_owner>`.
`DATABASE_ADMIN_URL` carries only `default_transaction_read_only=off`
and is rejected when a decoded `role=` setting is present.
`MEGA_DATABASE__DB_URL` is present only when a mega2 migration is
needed. The write lock stays held until DL-77 `writes-open`. Non-check
`update` stays closed with `UPDATE_NOT_YET_ENABLED`.

#### Five-step same-generation rollback (DL-49)

Same-generation rollback runs only when the subphase is
`stage_b_mutating`, and only when the fence `project`, `tx_id`, and
`generation` match the recovery request. The steps are
`block_connections`, `remove_helpers`, `restore_images`, `restore_acl`,
then `clear_phase`. Any other phase does not run and does not restore a
backup. Re-entry first re-blocks managed databases with
`REVOKE CONNECT ON DATABASE <managed_db> FROM PUBLIC, <managed_roles>`
and verifies that a managed role cannot reconnect. Helpers listed in
`stage_b_helpers` are stopped and removed, and absence is confirmed;
an already absent helper is success, any other engine failure keeps the
fence. Sessions are then drained with
`SELECT pg_terminate_backend(pid) FROM pg_catalog.pg_stat_activity WHERE datname = ANY($managed_dbs) AND usename = ANY($managed_roles)`.
The same-generation backup is restored and verified before access
reopens. Containers are recreated from
`rollback-compose-<tx_id>.yml` with `image: <rollback_tag>` and
`compose up --force-recreate --pull never`, then `.Image` is inspected
against each service `old_image_id`. A missing old image is not pulled;
the entry raises `ROLLBACK_IMAGE_MISSING` with manual guidance
`repo@sha256:` taken from the recorded repository digest, never the
candidate digest or the local image id. The external preimage is
restored in reverse `apply_order`, including `orig_managed_db_acl`,
`orig_managed_db_settings`, and `orig_role_connlimits`, and the catalog
is re-read. Database `B` stays writable throughout. Non-check `update`
stays closed with `UPDATE_NOT_YET_ENABLED`.

#### Cold rollback and identity rebind (DL-113)

Same-generation recovery refuses a physical binding or a requested
rebind when `DEP-DL-07` is absent. The pre-write Stage A check raises
`MEGA2_IDENTITY_REBIND_UNSUPPORTED` before the fence, rollback tags,
stops, or ACL changes. The same refusal applies when the recorded bridge
address is missing or differs from the live bridge address. A positive
rebind that has `DEP-DL-07` returns `DEFER-DL-04` and leaves
`update-fence-state.json` in `stage_b_mutating`. The real binary rebind
stays deferred to `DEFER-DL-04`.

When a cold `PGDATA` recovery is armed with source and destination paths,
rollback copies the directory only after managed sessions are drained
and `pg_prepared_xacts` is rechecked. The copy is staged beside the
destination and published only after the tree hash matches. A symlink is
preserved. A live `postmaster.pid` refuses the copy. The GC-06 stub reads
the fence `help_probe` and checks `--target-server-address` against the
recorded address. A missing probe refuses the recovery. The SQL Catalog
Oracle reads `pg_control_system().system_identifier`,
`to_regclass('mst2_metadata_namespace')`, the database OID, the schema
OID, `pg_get_functiondef('mst2_route_scope_valid(text)')`, and the bound
server address. A mismatch raises `PG_IDENTITY_METADATA_MISMATCH`.

`pg_prepared_xacts` is checked before `REVOKE CONNECT` and again after
the scoped `pg_terminate_backend`. A prepared transaction that appears
during the drain raises `EXTERNAL_PG_PREPARED_XACTS_PRESENT` and keeps
the fence. Rollback inspects its own `tag`, `pull`, and `rmi` arguments
and raises `LATEST_TAG_MUTATED` before ACL release if this operation
named a floating `:latest` reference. Another project's `:latest` change
on the shared daemon is not attributed to this rollback.

DL-141 owns the later reset: each project
`mega2-active/<project>/<service>:current` tag and each
`manifest.pinned_images` entry return to that service's recorded
`old_image_id`, `$AUTHORITY_ROOT/pinned-images-override.yml` is rewritten
atomically, and the fence, `rollback-compose-<tx_id>.yml`,
`candidate-compose-<tx_id>.yml`, `mega2-rollback/` tags, and
`mega2-candidate/` tags are removed only after that reset succeeds.
DL-141 performs that reset after the DL-113 recovery checks succeed.
Non-check `update` stays closed with `UPDATE_NOT_YET_ENABLED`.

#### Pin the old image and clear transition residue (DL-141)

After same-generation recovery, rollback rewrites
`$AUTHORITY_ROOT/pinned-images-override.yml` atomically so each service
is pinned to its own recorded `old_image_id` with `pull_policy: never`.
`mega2-active/<project>/<service>:current` and the object-shaped
`manifest.pinned_images` entry return to that same per-service id.
Existing pins for services outside the rollback set stay in the
manifest. The recorded pre-stop `restart_policy` is restored, and only a
service whose recorded `was_running` is boolean true is started.
Managed-role sessions are terminated with the scoped
`pg_terminate_backend` predicate, and the managed writer count is 0.
Cleanup removes only this project and transaction's
`rollback-compose-<tx_id>.yml`, `candidate-compose-<tx_id>.yml`,
`mega2-rollback/<project>/` tags, and `mega2-candidate/<project>/` tags.
The fence is removed last, after those deletions succeed. Another
project's transition tags and shared `:latest` tags stay in place.
`DEP-DL-07` rebind refusal and `MEGA2_IDENTITY_REBIND_UNSUPPORTED` remain
the DL-113 gates described above. Non-check `update` stays closed with
`UPDATE_NOT_YET_ENABLED`.

#### Candidate digest lock and pre-switch checks (DL-69)

Before the service switch, `prepare_commit` reads the candidate image id
recorded for the transaction and inspects Docker at Stage A, immediately
before start, and at the start observation. Any disagreement raises
`IMAGE_DRIFT_BLOCKED`, and the message names `deploy-local.sh update`.
Row 1 `storage-only` and row 2 `megaui` with zero delta skip data
restore. The restore-entry count on that path is 0. Helpers owned by
this project and transaction are stopped and removed before the switch,
and a foreign container name is refused. The external PostgreSQL write
lock is read from `has_database_privilege(..., 'CONNECT')` in every
fenced pre-switch phase, including the zero-delta path, and it is
checked again after `verify-clone`. A grant during that window refuses
the switch. `verify-clone` compares the `cl_webhook_outbox` rows returned
by SQL before and after the check with the saved rows, including a
same-count content change. Preparation does not tag, pull, or remove a
floating `:latest` reference. After migration completes,
`website-db-init` is rendered once with an immutable image,
`pull_policy: never`, `env_file: !override []`,
`environment: !override {}`, and `command: ["/bin/sh", "-c", "exit 0"]`.
A storage-only layout omits that service. The external lock stays held
until DL-77 `writes-open`. Non-check `update` stays closed with
`UPDATE_NOT_YET_ENABLED`.

#### Steady pin, writes-open, and the open update command (DL-77)

A successful update points each project tag
`mega2-active/<project>/<service>:current` at that service's candidate
image id and stores the same id in the object-shaped
`manifest.pinned_images` entry, keeping `image_ref`, `image_id`, and
`repo_digests`. The shared floating `:latest` tag is listed only to
detect a change. This update never tags, pulls, or removes `:latest`.
Another project's `:latest` change on the same daemon is not attributed
to this update. This operation refuses its own `tag`, `pull`, or `rmi`
argument when that argument names `:latest`.

`$AUTHORITY_ROOT/pinned-images-override.yml` pins every service with
`pull_policy: never`. `website-db-init` appears once, with
`env_file: !override []`, `environment: !override {}`, and
`command: ["/bin/sh", "-c", "exit 0"]`. A later `deploy-local.sh`
`deploy`, `start`, or `rebuild` that finds those pins passes
`--pull never` and mounts the override. A bare `docker compose up`
outside `deploy-local.sh` stays outside that boundary.

The manifest commit is durable before the fence records `writes-open`.
After that commit, each previously running service is recreated on its own
candidate image, the recorded restart policy is restored, and the command
reads back running state, image id, restart policy, and health before it
declares success. External PostgreSQL is unlocked in reverse `apply_order`
only after that commit, and the managed ACL preimage is restored by granting
`CONNECT` only to the holders recorded in the fence. A crash
before `os.replace`, or a directory `sync` failure after `os.replace`,
does not grant `CONNECT`, reopen production, or restore the outbox until
resume proves the manifest holds the candidate pins, the transaction,
and the next generation. Resume completes that reconcile once. A second
resume of the same transaction does not grant again. A later update
starts with `writes_open_unlocked` false for its own transaction.
Cleanup removes only this project and transaction's transition files and
tags, and it keeps the pin file.

`deploy-local.sh update` is open. `update --dry-run` runs the read-only
preflight and prints `UPDATE_DRY_RUN_PREFLIGHT` only when that preflight
succeeds. An empty deploy directory with no manifest is a successful
dry-run and writes nothing. A corrupt manifest or a residual backup,
restore, or update fence fails closed and writes nothing.
`IMAGE_DRIFT_BLOCKED` names both `deploy-local.sh update` and
`--accept-image-drift`.

A non-check `update` needs `MEGA2_UPDATE_PG_DSN` or `MEGA2_PG_DSN`, a
candidate digest in `MEGA2_UPDATE_CANDIDATE_DIGEST` or a per-service map
in `MEGA2_UPDATE_CANDIDATES`, the live Compose services for
`MEGA2_PROJECT`, and the labelled `mega2-auth-<project>` volume and
running container. Each service is resolved and pinned on its own
repository. The command holds the project lock, pulls those digests, runs
the update transaction, restarts the candidate services, and prints a JSON
result only after `writes-open` unlocks and the service readback matches.
A missing DSN or candidate digest fails closed. The database password is
passed through the client environment, not the process argument list.

#### Cold data rollback and rebind gates (DL-113)

A physical binding without `DEP-DL-07` raises
`MEGA2_IDENTITY_REBIND_UNSUPPORTED` before any copy, leaving the destination
untouched. Builtin PostgreSQL on the same host rolls cold `PGDATA` back
byte-for-byte. Bridge IP drift, a GC-06 stub mismatch, and a SQL catalog
mismatch all refuse before the copy. The real positive rebind returns
`DEFER-DL-04` and does not copy.

Rollback never modifies another project's `:latest` tag. During rollback drain,
`pg_prepared_xacts` must be zero or the entry raises
`EXTERNAL_PG_PREPARED_XACTS_PRESENT` before any partial apply.

#### Candidate digest lock before the switch (DL-69)

At `stage_a`, `before_start`, and `start`, the candidate digest must stay equal
to `candidate_image_id`. A mismatch raises `IMAGE_DRIFT_BLOCKED`, and the
message names `deploy-local.sh update`. Zero-delta storage-only and megaui
layouts have empty `data_restore_entries`.

`stage_b_helpers` residue is zero before the switch. While the phase is
`stage_b_mutating`, the external PostgreSQL write lock stays held. Verify-clone
leaves `cl_webhook_outbox` unchanged. Pulling candidates never touches
`:latest`. The website command is `["exit", "0"]`. `update` stays closed.

#### Writes-open steady state and the update command (DL-77)

Success retargets `mega2-active/<project>/<service>:current` and
`manifest.pinned_images` to `candidate_image_id` and increments generation.
The pinned override carries `pull_policy: never`, `env_file: !override []`,
`environment: !override {}`, and `command: ["exit", "0"]`. Sourcing the shell
adapter prints `never` for the pinned pull flag.

Unlock runs only after the durable sync. A directory sync that fails after
`os.replace` leaves grants empty until `complete_pending_sync`; re-entry then
unlocks once, restores the saved outbox, and opens production a single time.
A second resume is a duplicate and does not grant again. Drift guidance names
`deploy-local.sh update`. `update --dry-run` prints `UPDATE_DRY_RUN_PREFLIGHT`.
Success leaves no fence, no transition Compose, and no rollback or candidate
tag. The steady pin file is kept. Rollback does not increment generation.

#### `migrate export` preflight: write authority, external PostgreSQL SQL proofs and the single `freeze_manifest` (DL-22)

**Locks and residual scan first (canonical step 1).** `assert_export_entry_clear()` runs before any catalog query. `locks_held` must be true (`FREEZE_LOCKS_REQUIRED` otherwise) and a Docker reader with `orphan_freeze_tags()` is required (`MIGRATE_RESIDUAL_READER_REQUIRED`). An existing `pre_freeze_state.json`, a `rollback-compose-*.yml` file, or an orphan freeze tag refuses with `FREEZE_RESIDUAL_PRESENT`.

**Read-only write authority second.** `migrate_export_authority()` calls `inspect_local_write_authority(manifest, "migrate_export", read_only=True)`. Only a clean active deployment (or a completed `cutover_committed` one) with no `active_grant` is admitted. `cutover-frozen`, `migrated-out`, `revoke_unfreezing`, `PENDING`, `committing`, `REVOKED` and `freezing_failed` refuse with `AUTHORITY_STATE_BLOCKED` before a query. `freezing_failed` is recognized so export stays closed; it is not an `migrate unfreeze` admission state. Unfreeze still admits only `cutover-frozen`.

**External PostgreSQL SQL proofs.** `ReadOnlyPg.query` rejects anything that is not a single `SELECT`, including `UPDATE`, `TRUNCATE`, `SET ROLE` and `WITH d AS (DELETE ...) SELECT 1`, before the driver sees the text (`WRITE_BEFORE_FREEZE`). The administrator (the first control role) must be a non-superuser with `CREATEROLE`. The dedicated export reader may omit `CREATEROLE`, must not be a superuser, and must hold `pg_signal_backend`. Every managed database, including `views`, must be visible to that grantor premise. `$managed_roles ∩ $control_and_migrator_roles == ∅`. Every control role and the export role, even when the caller omitted the export role from `control_roles`, must hold a direct non-`PUBLIC` `CONNECT` grant on each managed database. Repeated ACL entries for one grantee are combined, and quoted grantees match.

**Unrelated database `B` isolation proof.** Omitting `B` is `BACKUP_CONSISTENCY_UNPROVABLE`, not a silent pass. Membership is read with `pg_get_userbyid(roleid/member)` (there is no `pg_auth_members.rolname`). A role that merely shares a database name is not exempt; a control-role member of a managed role is. Groups inherited by managed roles are expanded before the ACL, session and ownership checks. Ownership uses `pg_shdepend.refobjid` with `refclassid = 'pg_authid'::regclass`, plus `pg_database.datdba` for database `B` itself. `PUBLIC` `CONNECT` on `B` is reported and is not by itself a pass or a fail. Schema `CREATE` is checked on each managed database and `current_database()` must equal that database (`EXTERNAL_PG_SCHEMA_CREATE_MISSING`).

**One `freeze_manifest`.** Sampling actually queries `orig_schema_table_acl`, `orig_default_acl`, `orig_role_memberships`, `orig_role_connlimits`, per-database `pg_settings` and role-specific `pg_db_role_setting` rows. A sampled `datacl` that disagrees with the `CONNECT` proof is `PREIMAGE_DRIFT`. `project`, `deployment_id` and `generation` must match the inspected authority (`FREEZE_MANIFEST_IDENTITY`). A duplicated database entry is `FREEZE_MANIFEST_DUPLICATE`; a database map that does not equal `apply_order` is `FREEZE_MANIFEST_INCOMPLETE`. The maintenance database `postgres` is never a managed database and receives no ACL write.

**Zero-trace refusal.** A preflight refusal touches nothing on disk: no `pre_freeze_state.json`, no rollback tag, no `rename` and no container action. The public installer CLI stays closed in this snapshot: `migrate export --intent=cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED` and `migrate unfreeze` answers `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, both with exit 78, after argument parsing. The module adapters `dl_migrate` / `dl_migrate_export` / `dl_migrate_unfreeze` refuse the same closed entries with `MIGRATE_EXPORT_NOT_YET_ENABLED` and `MIGRATE_UNFREEZE_NOT_YET_ENABLED`.

#### Unprovable unrelated database isolation (DL-142)

**The read-back refusal.** The unrelated-database proof of `DL-22` reads `pg_database`, `pg_auth_members`, `pg_stat_activity` and `pg_shdepend` for database `B`. A dropped probe, a catalog error, a missing `pg_database` row, or an ownership `count(*)` that is missing, null or not a single integer refuses with `BACKUP_CONSISTENCY_UNPROVABLE` before any freeze work. A genuine count of zero is the only accepted empty proof. Membership stays `pg_get_userbyid(roleid/member)` (there is no `pg_auth_members.rolname`) and ownership stays `pg_shdepend.refobjid` with `refclassid = 'pg_authid'::regclass`. The refusal leaves the authority root byte for byte unchanged: no `pre_freeze_state.json`, no rollback tag, and no statement that is not a single `SELECT`.

#### Class A exclusive mounts and Linux `D(unit)` (DL-91)

**Exclusive mount groups.** Before any freeze write, `check_mount_groups_exclusive()` resolves every bind and its mount. The source must already exist as a real directory on the same device, sit one level under the mount, and be named in `mount_groups[mp]`. `src_path == mp`, a symlink, a nested path, a duplicate, a cross-device path or a name that is only a bind basename is `STORAGE_FENCE_UNPROVABLE`. The directory listing may contain only those members, `lost+found`, the macOS metadata names (`.Trashes`, `.Spotlight-V100`, `.fseventsd`, `.DocumentRevisions-V100`, `.TemporaryItems`, `.DS_Store`, `.VolumeIcon.icns`, `.apdisk`), `.mega2-frozen-*`, and `.mega2-owner-<project>` for this manifest's project. Another project's owner marker is foreign. It may also contain the canonical sibling `.mega2-owner-<role>-<digest>.json`, but only when every one of the following holds for the mount being listed: the role is one of `postgres`, `redis`, `rustfs` or `mega2`; the bind it names is a bind of this freeze manifest whose `mount` is this very mount, never a bind of another mount; the 12-hex digest is the one `compose_gen.owner_marker_path()` derives over the canonical physical bind path; the marker physically sits in this mount root; it is a regular file opened with `O_NOFOLLOW`, never a symlink or a directory; and its recorded `project`, `role` and `realpath` agree with this freeze manifest and that bind. A bind that declares no `role` accepts any of the four roles; a bind that declares one accepts only that role. A marker copied from another mount, a marker whose JSON names another project, a marker that is not a regular file, or an unknown role is foreign and refuses with `STORAGE_FENCE_UNPROVABLE`.

**Linux platform proof.** `/etc/fstab` is `lstat`ed and must not be a symlink or a non-regular file. `class_a_precheck()` derives a systemd mount unit for every `mount_groups` key and scans all six persistent layers plus the seven `/run/systemd/*` roots for the full `D(unit)` set (`<unit>.d`, every `<prefix>-.mount.d`, and `mount.d`). Drop-in directories and files are not followed: a symlink, a failed listing, an unreadable file or a non-UTF-8 file is `STORAGE_FENCE_UNPROVABLE`, not an empty scan. On the `fstab` branch any `[Mount]` `What`/`Where`/`Type`/`Options` drop-in conflicts. On the native `.mount` branch the only exempt file is `/etc/systemd/system/<unit>.d/99-mega2-freeze.conf` (or that same slot in a redirected layer list) whose `[Mount]` options contain `ro` and not `rw`. The same basename anywhere else, or with `Options=rw`, conflicts. `migrate_export_preflight(..., class_a=...)` runs this proof on the manifest it just built; a refusal still writes nothing. Darwin Class A calls `diskutil` and `/sbin/mount` only and never `findmnt` or `systemctl`.

**CLI gates stay closed.** The public installer, including `--non-interactive`, answers `migrate export --intent=cutover` with `MIGRATE_CUTOVER_NOT_YET_ENABLED`, `--intent=drill` with `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze` with `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78. The in-process `migrate_cli` adapter still refuses export with `MIGRATE_EXPORT_NOT_YET_ENABLED` because the shell router selects the cutover code before the module runs. `app.py` is unchanged.

#### Darwin fstab / vifs / independent volumes and prepared transactions (DL-109)

**Independent mount volumes.** `/private/etc` is checked with `lstat` as a real directory, not queried as a `diskutil` disk. `darwin_etc_volume_precheck()` runs `diskutil info -plist <mp>` for each `mount_groups` mount point and the root, requiring dictionary plists, normalized valid `VolumeUUID`s, a positive mount point, and a mount UUID that is neither the root UUID (case-insensitive) nor `/` or `/System/Volumes/Data`. Missing, empty or contradictory evidence is `STORAGE_FENCE_UNPROVABLE`.

**vifs and the held lock.** The pre-open `ps -axo comm=` and `pgrep -x vifs` probes prove a positive `vifs` detection (`FSTAB_LOCK_BUSY`) or a valid no-match. A failed `ps`, `pgrep` status other than 0/1, or zero `pgrep` output is `STORAGE_FENCE_UNPROVABLE`; failed inspection is never a quiet pass. This process snapshot is not a race-freedom proof. The actual cross-phase guarantee is the held `O_NOFOLLOW`, no-`O_CREAT`, non-blocking exclusive `flock` plus identity and SHA-256 re-verification. Acquisition preserves the original `lstat` identity, checks the regular type and both the held descriptor and current path against it, closes on every failure, and refuses a lost descriptor after release. `class_a_precheck(system="Darwin")` now includes the vifs probe, fstab existence and held-lock proof.

**Prepared transactions.** `migrate_export_preflight()` issues exactly `SELECT count(*) AS pending FROM pg_prepared_xacts WHERE database = ANY(%s)` bound to the managed databases. A managed count above zero refuses with `EXTERNAL_PG_PREPARED_XACTS_PRESENT`. A missing row, a null field, a malformed count or multiple rows is `BACKUP_CONSISTENCY_UNPROVABLE`, never a silent zero. Unrelated database `B` is not in the bound list, so a prepared transaction on `B` passes the preflight and no freeze state is written. The public CLI routing remains the two closed intents and unfreeze described above, including `--non-interactive`.

#### Phase 1 freeze records, pins, barrier and renames (DL-68)

**Admission before mutation.** `run_phase1_freeze()` holds the runtime `mega2-lock-<project>` container and the project `flock` on `$AUTHORITY_ROOT/.lock` across the whole write entry, re-verifies lock ownership, re-checks read-only export authority with the project forwarded to `inspect_local_write_authority()`, runs the residual scan (`pre_freeze_state.json`, `rollback-compose-*.yml` and orphan `mega2-rollback/<project>/*` tags, `FREEZE_RESIDUAL_PRESENT`), rejects a narrowed PostgreSQL scope with `FREEZE_STATE_PG_LOCK` before any mutation, runs the full Class A proof (including the Darwin vifs/fstab lock and the managed `pg_prepared_xacts` count) and validates the in-memory `pre_freeze_state` plus the complete rename map before either authority anchor is written. A second freeze, a foreign mount entry, a prepared transaction or a destination that already exists leaves the manifest and the source directories untouched. An explicit `no_external_pg` lock state is the only empty apply order that validates; bundled PGDATA does not have to invent a managed database. A first-time legacy or `schema=0` authority that inspection returns as `adopt_legacy` or `adopt_schema0` is committed with `commit_local_write_authority_adoption()` after the whole read-only preflight passes, never before, and only then is the adopted manifest the one both anchors are signed against.

**Durable phase record.** The `0600` document is rewritten at `prepared`, `tagged`, `compose`, `revoking`, `revoked`, `stopped` and `phase1`, and at `anchor-pending` if anchoring fails after `prepared`, so a failed freeze always leaves a recoverable record. It carries the standard 11-field service tuples `(service, existed, cid, image_ref, image_id, repo_digests, rollback_tag, rendered_compose_sha256, was_running, restart_policy, max_retry_count)`, image `RepoDigests` from `docker image inspect` (not container inspect), the rendered compose digest, the planned `src -> frozen` list and the captured POSIX modes, which stay bounded to the bind root and its first-level entries. The `prepared` record already stores the planned rollback compose file name `rollback-compose-<tx>.yml`. Rollback tags are `mega2-rollback/<project>/<tx>:<service>`, always carrying an explicit tag component so Docker never supplies the `latest` default, created from the image id before stop, and never retarget `:latest`; `freeze_rollback_tag()` additionally refuses a literal `:latest` and any reference outside `mega2-rollback/`. `rollback-compose-<tx>.yml` is mode `0600`, names Compose services, and pins `image: <rollback_tag>` with `pull_policy: never` before stop.

**Barrier and rename.** `REVOKE CONNECT` is persisted as `revoking` before the first statement and only becomes `revoked` after the complete read-back, so an interruption on the second database never leaves a durable `unmodified`. The read-back requires every managed role's `CONNECT` to be an explicit false and every control role's `CONNECT` to stay true. The stop barrier then addresses the captured container id, not the Compose service name, and a container counts as closed only when all three inspected values agree: `State.Running` is false, `HostConfig.RestartPolicy.Name` is `no`, and `State.Status` is `exited`. Renames are preflighted as a whole set and refused with `FREEZE_RENAME_COLLISION` before the first rename if any frozen sibling exists. Each path is then renamed with an atomic no-replace primitive, so a destination that appears after the preflight is refused with `FREEZE_RENAME_COLLISION` instead of being replaced; a host without that primitive refuses with `FREEZE_RENAME_ATOMIC_UNSUPPORTED`, and a missing source is the distinct `FREEZE_RENAME_SOURCE_MISSING`. The parent directory of both source and target is `fsync`ed after each rename so a crash cannot lose the directory change after `phase1` is recorded. `chmod -R a-w` stays with `DL-74`. Private files are staged under a randomized exclusive `O_NOFOLLOW` name, so a planted `<file>.tmp` symlink is never the write target.

#### Freeze child: closed unfreeze CLI and the surviving owner marker (DL-143)

**The unfreeze CLI stays closed.** The public installer, including `--non-interactive`, answers `migrate unfreeze` with exit 78 and `MIGRATE_UNFREEZE_NOT_YET_ENABLED` after argument parsing. The module adapter `migrate_gate_state()["migrate unfreeze"]` is false in this snapshot, and the in-process `migrate_cli(["unfreeze"])` adapter refuses with the same code. This card keeps that CLI closed and does not open any other `migrate` gate.

**The owner marker survives the Phase 1 rename.** The canonical marker is `compose_gen.owner_marker_path(<bind>, <role>)`, the sibling `.mega2-owner-<role>-<digest>.json` in the mount root, never inside the bind. Class A accepts that exact sibling for a bind of this freeze manifest on the mount being listed, and still accepts the legacy sibling `.mega2-owner-<project>`. The acceptance is not a basename match: the digest comes from the producer helper over the canonical physical bind path, the marker must physically sit in this mount root, it must be a regular file opened with `O_NOFOLLOW`, and its recorded `project`, `role` and `realpath` must agree with this freeze manifest and that bind. A bind that declares no `role` accepts any of the four roles `postgres`, `redis`, `rustfs` and `mega2`; a bind that declares a role accepts only that role. `run_phase1_freeze()` moves only the bind tree, so the sibling marker stays at its original path with the same bytes and is never copied into the frozen directory. A foreign marker — wrong digest, wrong mount, wrong project, wrong declared role, unknown role, or a name that is not a regular file — refuses with `STORAGE_FENCE_UNPROVABLE` before any anchor, tag, revoke, stop or rename.

**Rollback tags, ordering and rename atomicity.** Rollback tags are `mega2-rollback/<project>/<tx>:<service>` with an explicit tag component, so no reference resolves to `latest`. The stop order stays `REVOKE CONNECT`, the per-database read-back, then the three-field barrier on the captured container id, then the rename. Renames are preflighted as a whole set and the durable record stores `planned_renames`. Each path is then renamed with the atomic no-replace primitive, so a destination that appears after the preflight is refused with `FREEZE_RENAME_COLLISION` rather than replaced, a host without the primitive refuses with `FREEZE_RENAME_ATOMIC_UNSUPPORTED`, and a missing source is `FREEZE_RENAME_SOURCE_MISSING`; the parent directories are `fsync`ed after each rename. `chmod -R a-w` stays deferred until `DL-74` finishes the PostgreSQL export.

#### Class A preflight: exclusive mount groups and the systemd `D(unit)` scan (DL-91)

**Exclusive mount groups.** Before any freeze state is written, every bind of the `freeze_manifest` must live under its own `mount_groups[mp]` and `src_path == mp` is refused. `check_mount_groups_exclusive()` lists each mount point and accepts only the project's own bind basenames, the `.mega2-owner-*` / `.mega2-frozen-*` markers, `lost+found` and the macOS metadata entries (`.Trashes`, `.Spotlight-V100`, `.fseventsd`, `.DocumentRevisions-V100`, `.TemporaryItems`, `.DS_Store`, `.VolumeIcon.icns`, `.apdisk`); any other entry means the disk is shared and the preflight refuses with `STORAGE_FENCE_UNPROVABLE`.

**The six persistent layers and `D(unit)`.** `dropin_dir_names()` expands one mount unit into the full drop-in family `D(unit) = {<unit>.d} ∪ {<prefix>-.mount.d} ∪ {mount.d}` (for example `srv-data.mount` covers `srv-data.mount.d`, `srv-.mount.d` and `mount.d`). `scan_dropin_conflicts()` walks all six persistent layers — `/etc/systemd/system.control`, `/etc/systemd/system`, `/etc/systemd/system.attached`, `/usr/local/lib/systemd/system`, `/usr/lib/systemd/system`, `/lib/systemd/system` — plus the `/run/systemd/*` roots, and reports every drop-in that defines `[Mount]` `What`/`Where`/`Type`/`Options` or that is a symlink. `/etc/fstab` itself is checked through `lstat`: a symlink or a non-regular file refuses with the same code.

**Branch semantics.** On the `fstab` branch any `[Mount]` drop-in blocks. On the native `.mount` branch only a drop-in at or above `99-mega2-freeze.conf` (the idempotent own drop-in is exempt) or a symlink blocks, because that is the layer that would outrank the persistent freeze file.

**Darwin stays Linux-CLI free.** The Darwin Class A preflight calls `diskutil info -plist` for every mount point and `/sbin/mount` for the mount table, and `run_darwin_tool()` refuses `findmnt` and `systemctl` outright: the macOS path never depends on Linux tooling. Every Class A refusal — foreign entry, `src_path == mp`, symlinked fstab, conflicting drop-in, unsupported host — carries the single code `STORAGE_FENCE_UNPROVABLE` and leaves the site untouched: no `pre_freeze_state.json`, no container stop, no `rename`. The public installer CLI stays closed in this card: after argument parsing, `migrate export --intent=cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED`, `migrate export --intent=drill` answers `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze` answers `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78.

#### Darwin `fstab` precheck without `O_CREAT` and the `pg_prepared_xacts` guard (DL-109)

**Independent `/private/etc` volume.** `darwin_etc_volume_precheck()` confirms that `/private/etc` is a real directory and reads `diskutil info -plist` for it and for `/`: the volume must carry a `VolumeUUID`, must not be the root volume (`MountPoint` `/` or `/System/Volumes/Data`) and must not share the root volume's UUID. Every failure is `STORAGE_FENCE_UNPROVABLE`.

**`vifs` busy lock.** `darwin_vifs_precheck()` checks `ps -axo comm=` (basename `vifs`) and `pgrep -x vifs`. A running `/usr/sbin/vifs` refuses the migrate precheck with `FSTAB_LOCK_BUSY` before the fstab file is examined, so the precheck can never race the supported writer.

**`O_CREAT`-free existence and lock.** `probe_fstab_existence()` uses `lstat` only — `os.open` is never called on a missing file, so no empty `/private/etc/fstab` can ever be created by the precheck; a symlink or any non-regular file type refuses with `STORAGE_FENCE_UNPROVABLE`. When the file exists, `acquire_darwin_fstab_lock()` opens it with `O_RDWR | O_NOFOLLOW` (no `O_CREAT`), takes a non-blocking `flock(LOCK_EX | LOCK_NB)` (a competing holder refuses with `FSTAB_LOCK_BUSY`), compares `fstat(fd)` with `lstat(path)` and records the content SHA-256. `verify_darwin_fstab_lock()` re-checks `(st_dev, st_ino)` and the content hash across the Phase 1→2 window, so an out-of-band `vi :w` or `sed -i` replacement refuses with `STORAGE_FENCE_UNPROVABLE`.

**External PostgreSQL 2PC guard.** `assert_no_managed_prepared_xacts()` reads `pg_prepared_xacts WHERE database = ANY($managed_dbs)`: a pending prepared transaction on a managed database refuses the migrate precheck with `EXTERNAL_PG_PREPARED_XACTS_PRESENT`. Because the scope is the managed database list, a prepared transaction on the unrelated database `B` of the same instance passes the precheck untouched. The public installer CLI stays closed: after argument parsing, `migrate export --intent=cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED`, `migrate export --intent=drill` answers `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze` answers `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78.

#### Canonical (3)-(5): prepared state, rollback compose, stop barrier and the group `rename` (DL-68)

**The `prepared` record.** Once every Class A preflight passed, `run_phase1_freeze()` writes the freeze intent anchor (`challenge_state: "cutover-frozen"`, `freeze_seq`, `freeze_intent.tx_id`) through `sync_manifest_durable`, re-signs `.mega2-authority.json` for the same generation, and persists the `0600` `pre_freeze_state.json`. Its `services` map carries the standard 11-field tuple `(service, existed, cid, image_ref, image_id, repo_digests, rollback_tag, rendered_compose_sha256, was_running, restart_policy, max_retry_count)` for every controlled service — a service that never existed keeps an `existed: false` tuple — together with the full `external_pg_lock_state` preimage (`orig_managed_db_acl`, `orig_managed_db_settings`, …), the mount groups, binds and ports. A tuple with a missing field refuses with `FREEZE_SERVICE_INCOMPLETE`.

**Tags and the fixed rollback compose before the stop.** Every container with `existed == True` is tagged `mega2-rollback-migrate:<tx_id>-<service>` from its recorded `image_id`; the shared floating `:latest` tag is never written or re-pointed (a rollback tag that would be `:latest` refuses with `SHARED_LATEST_MUTATION`). Then `rollback-compose-<tx_id>.yml` (`0600`) is written with `image: <rollback_tag>` and `pull_policy: never` for every existing service — again never `:latest`. Both happen strictly before the first `docker stop`.

**Three-field barrier and the single `REVOKE CONNECT`.** In the fixed order the freeze runs one `REVOKE CONNECT ON DATABASE <managed_db> FROM PUBLIC, <managed_roles>` per managed database and re-reads `has_database_privilege(..., 'CONNECT')` to prove every managed role is closed; then the reused three-field barrier (`docker update --restart=no` → `docker stop` → `docker inspect`) confirms `running == false`, `restart_policy == "no"` and `status == "exited"` for every existing service.

**Group-internal Phase 1 `rename`.** Per mount group, `freeze_phase1_renames()` renames each bind source to its frozen sibling `.mega2-frozen-<tx_id>-<name>` inside the same mount point. The rename is atomic inside the group, refuses a target that already exists (`FREEZE_RENAME_COLLISION`) and leaves the canonical `.mega2-owner-<role>-<digest>.json` marker untouched in the mount root — it is a sibling of the bind, never inside it — so the ownership marker is still present after the rename (DL-143). Phase 1 leaves the renamed trees writable: the `chmod -R a-w` seal deliberately waits until `DL-74` has completed the PostgreSQL export. The public installer CLI stays closed: after argument parsing, `migrate export --intent=cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED`, `migrate export --intent=drill` answers `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze` answers `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78.

#### Phase 1 PG drain, isolated dump and the deferred seal (DL-74)

`phase1_disable_and_dump()` first proves the scope: `apply_order` must equal
`managed_dbs`, the maintenance database and the unrelated database `B` are
excluded, and any container still running without a completed stop barrier
refuses with `STOP_BARRIER_OPEN` before the first statement. It then runs one
`REVOKE CONNECT ON DATABASE <db> FROM PUBLIC, <managed_roles>` per managed
database, and only afterwards the single scoped drain
`pg_terminate_backend(pid)` with `datname = ANY(managed_dbs)`,
`usename = ANY(managed_roles)` and `pid <> pg_backend_pid()`. A `false` or
`null` signal, or a session still visible in `pg_stat_activity` afterwards, is
`EXTERNAL_PG_DRAIN_FAILED`. `pg_prepared_xacts` must then return exactly one
count row; a positive count is `EXTERNAL_PG_PREPARED_XACTS_PRESENT`, and a
missing row is not treated as zero.

The unrelated database `B` is never named by those statements and stays
reachable through the liveness probe. Every enabled database, including
`views`, is dumped with `pg_dump -Fc` as the dedicated `export_role` in an
isolated `--network none` container. The embedded `PGDATA` is read-only copied
to a disjoint `0700` workspace; `pg_controldata` must report exactly one
`Database cluster state: shut down` (a standby's `shut down in recovery` is
`PGDATA_NOT_CLEAN`), and the source tree digest is compared before and after so
`PGDATA_MUTATED` fails closed.

The seal and the `qualified_metadata_family` binding are the next card: `DL-144`
writes `pg-physical-identity.json` and then runs `chmod -R a-w`. Until that
card completes, the frozen trees stay writable. Both CLI gates stay closed:
`migrate export --intent=cutover` is `MIGRATE_CUTOVER_NOT_YET_ENABLED`,
`--intent=drill` is `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze`
is `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78.

#### Freeze identity binding and the post-dump seal (DL-144)

`collect_freeze_pg_identity()` opens one connection per managed database and
reads `pg_control_system()` plus the binding catalogs of that database, never
the catalogs of the connection's own database. `pg-physical-identity.json`
(mode `0600`) carries `qualified_metadata_family` with the database name, its
OID, the real table `mst2_metadata_family_identity`, the immutability trigger
`mst2_metadata_identity_immutable`, and a `bound` flag that must agree with
`has_mst2_physical_identity_binding`. A missing block, a wrong database name, a
non-integer OID or a contradictory flag is
`PG_IDENTITY_QUALIFIED_FAMILY_MISSING`.

`export_identity_and_seal()` runs only after every dump completed; a missing or
empty dump refuses with `PG_EXPORT_FAILED` and the trees stay writable. It
writes the identity first and then `seal_frozen_groups()` applies
`chmod -R a-w` to every renamed group. The seal uses `os.lstat` and never
follows a symlink, so a link to an outside file or a dangling link cannot
change anything outside the frozen tree. Original modes are captured before
the first chmod and can be persisted into `pre_freeze_state.json`, and the
returned `writable` count is recomputed from disk rather than asserted as zero.
`migrate unfreeze` and both export intents stay closed with exit 78.

#### Persistent Stage 1+2 delivery and the Stage 3 proof (DL-50)

`evaluate_persistent_systemd_mount()` merges the six persistent layers
(`/etc/systemd/system.control`, `/etc/systemd/system`,
`/etc/systemd/system.attached`, `/usr/local/lib/systemd/system`,
`/usr/lib/systemd/system`, `/lib/systemd/system`) with the full `D(unit)`
drop-in family, and excludes every `/run/systemd/*` path from the persistent
answer. A present unit fragment, including an empty file or a mask, blocks
`fstab` fallback. The selected `What` and `Where` must be usable, and `Where`
must equal the requested mount point. A trailing backslash continues an
`Options=` value onto the next line; an unfinished continuation is refused.
Symlinked drop-in directories, symlinked `.conf` files and non-directory
drop-in paths refuse instead of selecting a lower layer. The original Class A
`scan_dropin_conflicts()` is reused, so mega2's own `99-mega2-freeze.conf`
with `Options=ro` is not reported as a conflict.

Linux Stage 1 derives one systemd unit per owned mount. When a persistent unit
fragment exists, `stage1_linux_native()` writes `99-mega2-freeze.conf` under
the system drop-in directory. Its `Options=` value is synthesised from the six
persistent layers' own `D(unit)` evaluation with the same `_swap_ro_token()`
rule the fstab branch uses, so an existing `subvol=@data,noatime,nofail`
survives next to `ro` and `rw` never does; it is never the hardcoded `ro`
literal. Ownership and the previous drop-in's preimage are journaled per unit
into `pre_freeze_state.json` before publication, and the drop-in is published
atomically: a same-directory temporary is fully written (a short or failed
write is an error), synced, renamed with `os.replace` and the directory is
synced again. A newly created drop-in directory has its parent synced. An
I/O error therefore never truncates the live file, and the preimage is always
recoverable. After `daemon-reload`, `LoadState` must be exactly `loaded`,
`FragmentPath` must equal the evaluated fragment, and the installed drop-in
must already appear in the unmodified evaluator result before `DropInPaths`
is compared exactly. No pre-remount `Options` request is made.

Otherwise `stage1_linux_fstab()` locks the existing fstab with `O_NOFOLLOW`
and a non-blocking `flock`, journals the original owned lines into
`pre_freeze_state.json` before replacement, swaps only the `rw`/`ro` token,
and keeps every other option and the original line endings. Foreign lines,
including two swap records, stay untouched. A symlinked fstab is refused.
Mixed plans keep both branches' journals: the native and fstab
`original_lines` are merged, never replaced by whichever branch ran last.
After `findmnt --fstab --verify`, systemd hosts run `daemon-reload` and
reconcile `DropInPaths` for every derived unit; the persistent path set,
stripped of `/run/*`, must equal `matched_dropins` exactly. Live `Options`
are read only after that remount timing.

Darwin Stage 1 requires every group's Phase 1, rechecks `vifs`, takes the
fstab lock, commits once, and validates every planned volume. The Apple
`vifs(8)` warning header is written when mega2 creates the file:

```
#
# Warning - this file should only be modified with vifs(8)
#
# Failure to do so is unsupported and may be destructive.
#
```

`commit_fstab_once()` stages a unique `O_CREAT|O_EXCL|O_NOFOLLOW` file, and an
existing fstab commit requires the held lock. Creation intent and the staged
inode are durably journaled before the first byte is written, and the commit
itself is journaled immediately after the link or replace, so even a failed
parent sync leaves a recoverable record. A newly created table is normalized
and validated before publication: `render_fstab()` applies `_swap_ro_token()`
to every owned row, so an `rw,noauto` group can never be published writable.
For a new file the publication is a single `os.link()` of the staged temp
followed by `os.unlink()` of that temp; a target that appeared meanwhile is
refused with `FSTAB_CREATE_CONFLICT` and the winner is not overwritten. For an
existing file it is `os.replace()` instead. The replace keeps the prior lock
and inode revalidation, but it is not a global write barrier: another writer
that does not take the mega2 fstab lock can still race it, so recovery must
compare the journaled creation identity against the table on disk.
`validate_committed_darwin_fstab()` requires the committed inode, one
unambiguous `ro` row per owned mount and UUID, then two `F_FULLFSYNC` calls,
and it closes the descriptor on every exit.

`deliver_stages()` requires the persisted Phase 1 record for the transaction
and durably clears both completion flags on entry, not just in memory, so a
rerun cannot inherit an older `stage2`/`complete`. A stage must also report
explicit success, including every per-group result; a missing or negative
result is routed to the same failure path as an exception. Any Stage 1,
`DropInPaths` or Stage 2 failure, including `OSError` and an interrupt,
persists `stage: "freezing_failed"` with those flags cleared and removes any
older `storage-fence-verified.json`. Stage 2 remounts each group, proves
`ST_RDONLY`, and for a logical volume proves `lv_attr` and
`blockdev --getro == 1`; a non-zero host status refuses. `run_stage3()`
re-reads the on-disk record, requires `stage == "stage2"` with a `tx_id` for
the same transaction, and refuses a `freezing_failed` record. The required
mount set is derived from the persisted `mount_groups`, and a caller-supplied
group list must be a materialized, non-empty, duplicate-free sequence that
covers exactly that set with matching `source`, `backend` and `unit_name`;
iterators, subsets, empty lists and unknown mounts are refused. On Linux a
mount with no native unit is proved from the real `fstab_path` row on disk,
never from a synthesized `Options=ro` literal, and its `What` must equal the
planned source; a Linux host without systemd keeps that fstab route instead of
calling `systemctl`. LVM evidence is keyed by the exact mount and LV from the
persisted Stage 2 detail, and a read-only `lvs`/`blockdev` re-read is used for
verification; `lvchange` only ever runs in Stage 2. Only then is
`storage-fence-verified.json` issued at mode `0600`, and
`read_storage_fence_verified()` binds the proof to its `tx_id`.

The write-side proof of a closed backend uses `smaps` `VmFlags: mw` on the
processes holding the mount, plus privileged `lsof` without `-w` (the `ftxt`
or empty-access case is not a clean pass); that probe is delivered by `DL-146`.
`migrate export --intent=cutover` is `MIGRATE_CUTOVER_NOT_YET_ENABLED`,
`--intent=drill` is `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze`
is `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78.

#### The unfreeze gate and the locked fstab restore (DL-51)

`unfreeze_authority()` loads and validates the manifest before any allow.
A missing, corrupt or invalid manifest, an unknown grant, and an
`active_grant` that is not explicit JSON `null` refuse with
`AUTHORITY_STATE_BLOCKED` or `MANIFEST_CORRUPT`. The independent write
barriers are always checked first: a pending directory-sync marker with
`MANIFEST_DIR_SYNC_REQUIRED` and any residual fence with
`RESIDUAL_FENCE_STATE` refuse before any success, including the Class B path.
The authority root is resolved once — the caller's, else the manifest's own,
else the manifest directory — so an omitted root still inspects the record.
A Class B `freezing_failed` record is admitted only when the grant is null,
the authority root and project match, any `deployment_id` or `generation` on
the record matches the manifest, the manifest challenge state is
`freezing_failed` or `cutover-frozen`, and the transaction agrees everywhere
it is recorded: the record's `tx_id` must match the manifest's `freeze_intent`
`tx_id`, and the record's `freeze_seq`, the manifest's `freeze_seq` and
`freeze_intent.freeze_seq` must all be the same. A conflicting transaction or
sequence, a stale record, and `migrated-out` are `AUTHORITY_STATE_BLOCKED`.
An unreadable `pre_freeze_state.json` is a coded `FREEZE_STATE_CORRUPT`.

`unfreeze_lvm_group_rw()` reads `lvs --noheadings -o lv_uuid,lv_attr`
without the debug `-d` flag, and `blockdev --getro` must return exactly
one record with the expected token count. A split read/write answer or a
multi-token ambiguous answer is refused. After checking `lv_uuid`, it runs
`lvchange --permission rw` only while the volume is still read-only, then
requires a writable `lv_attr` and `blockdev --getro == 0`.

`restore_fstab_host()` rechecks `vifs` when a host probe is supplied,
takes the `flock`, reads through the held descriptor, locks the staged
inode before publication, revalidates the old identity immediately before
`os.replace`, and holds both locks until the parent directory is synced.
Foreign entries, comments and per-line endings are preserved. An owned
entry is removed only when the line equals the complete row Stage 1 wrote:
with a journaled original that is `original[0..2] + _swap_ro_token(original[3])
+ original[4:]`, so an edited dump/pass field is refused; without one it is
the appended `source mount type swapped-options` row, accepting either the
recorded options or their `ro`-swapped form and skipping the type compare for
an omitted or `auto` `fs_type`. An `auto` `fs_type` on an existing row keeps
the existing type. A line that already equals the recorded original is left
in place, so the restore is idempotent. Every owned mount point is recorded
before either branch, so a mixed original-plus-frozen duplicate is refused
instead of published twice. A missing host `fstab` or a missing frozen owned
row is `FSTAB_ENTRY_CONFLICT`, never a silently empty restore. Original lines
are looked up by the literal mount point and by the mount point with a
trailing slash removed. The Apple `vifs` warning header is kept, and the
file is unlinked only when every remaining line belongs to that header.
A foreign comment prevents the unlink. `migrate unfreeze` stays
`MIGRATE_UNFREEZE_NOT_YET_ENABLED`; `migrate export --intent=cutover` stays
`MIGRATE_CUTOVER_NOT_YET_ENABLED` and `--intent=drill` stays
`MIGRATE_EXPORT_NOT_YET_ENABLED`, each with exit 78.

#### The five-state drop-in removal, remount,rw and reverse restore (DL-92)

`cleanup_freeze_dropin()` walks `frozen → unlinking → unlinked → dir_synced → reloaded`
for each unit and drop-in path. Before any phase is trusted, a pending freeze
journal directory sync is completed; a still-failing sync refuses with
`STORAGE_FENCE_UNPROVABLE` and does not unlink. The next phase is written to a
candidate copy and committed through `sync_manifest_durable`. An unseen unit
starts at `frozen` and does not inherit another unit's `reloaded` phase or
freeze digest. A caller SHA that disagrees with the durable digest for the
matching identity refuses with `UNIT_DROPIN_CONFLICT` and leaves the file in
place. In `frozen` and `unlinking`, an existing `99-mega2-freeze.conf` must
still hash to the recorded 64-hex SHA. The directory `fsync` target is the
parent of the validated drop-in path. After unlink, that parent is `fsync`ed
unconditionally. A reappearing drop-in, including a resume that already
reached `reloaded`, refuses with `UNIT_DROPIN_CONFLICT`. `daemon-reload` and
`systemctl show -p DropInPaths` must both succeed; a failed reload, a failed
show, or a path that is still listed refuses and does not commit `reloaded`.

`restore_unfrozen_mount_group()` runs drop-in cleanup, proven `remount,rw`
with `ST_RDONLY == 0`, POSIX restore and reverse rename. A completed rename
whose frozen path is gone and whose source is present is treated as already
restored: modes are applied on the live source, and the parent directory is
`fsync`ed again on retry. The canonical `.mega2-owner-*` marker beside the
bind stays in the mount root. `migrate unfreeze` stays
`MIGRATE_UNFREEZE_NOT_YET_ENABLED`, as do both export intents.

#### Drop-in removal residue and the parent `fsync` refusal (DL-145)

A failed directory `fsync` refuses. The `.d` directory `fsync` after the unlink
is unconditional: when it raises `OSError`, `safe_fsync_dir()` maps the failure
to `STORAGE_FENCE_UNPROVABLE` and the persisted `dropin_unfreeze_phase` stays at
`unlinking`. The upper-directory target is the parent of the validated `.d`
directory. A caller `systemd_dir` that is not that parent refuses with
`UNIT_DROPIN_CONFLICT` before unlink. The later upper-directory `fsync`, which
makes the `rmdir` durable, uses the same refusal; that failure leaves the phase
at `unlinked` and does not run `systemctl`. The next run resumes from the
persisted phase.

Zero residue. `cleanup_freeze_dropin()` records `dropin_dir_created_by_mega2` on
the per-unit journal before the first phase commit. After a successful
`systemctl show -p DropInPaths`, it calls `assert_dropin_residue_clear()` with
that checked observation. A resumed `reloaded` entry issues a fresh show and
does not reuse a saved `dropin_paths_on_host` value. The show must return
exactly one `DropInPaths=` line; a missing host, a failed show, or a malformed
or multiple property line refuses with `STORAGE_FENCE_UNPROVABLE` and does not
treat the path as gone. `dropin_residue()` counts four leftovers: an empty `.d`
directory that mega2 created and that is still present, an upper systemd
directory that was never `fsync`ed (`systemd_dir_fsynced`), a missing
`daemon-reload` (phase below `reloaded`), and the removed path still listed by
`DropInPaths`. Ownership for the empty-directory counter comes from the
per-unit record, and falls back to the matching top-level journal field when
that record has not stored it. A pre-existing directory, or a directory that
still holds an unrelated file, is not counted as empty residue. A complete
unfreeze reports all four counters as `0`. Any non-zero counter refuses with
`UNIT_DROPIN_CONFLICT`. The public installer CLI stays closed: after argument
parsing, `migrate export --intent=cutover` answers
`MIGRATE_CUTOVER_NOT_YET_ENABLED`, `migrate export --intent=drill` answers
`MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze` answers
`MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78.

#### Phase 1 external PostgreSQL drain and the isolated dump (DL-74)

**Single-mechanism lock and the scoped drain.** Phase 1 first runs one `REVOKE CONNECT ON DATABASE <managed_db> FROM PUBLIC, <managed_roles>` per managed database (the same helper the freeze uses) and re-reads `has_database_privilege(..., 'CONNECT')` to prove every managed role is closed. After the containers stop, `br.drain_external_pg_sessions()` issues the single scoped `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = ANY($managed_dbs) AND pid <> pg_backend_pid() AND usename = ANY($managed_roles)` statement — never a bare `IN (...)` database filter — and the managed databases are re-checked for `pg_prepared_xacts == 0`; a pending prepared transaction terminates the freeze with `EXTERNAL_PG_PREPARED_XACTS_PRESENT`.

**Unrelated database `B` stays live.** Every statement the phase issues is scanned by `assert_unrelated_database_untouched()`: naming `B` refuses with `EXTERNAL_PG_UNRELATED_TOUCHED` and a live `SELECT 1` probe proves the connection is still answered, so a shared instance keeps its other projects writable throughout the drain and the dump. The maintenance database `postgres` is never a managed database and receives no statement.

**Isolated `pg_dump -Fc` through the `export_role`.** External managed databases (including `views`) are dumped by `pg_dump -Fc` inside a `--network none` container mounting the socket directory read-only and the export directory write-only, authenticated as the least-privilege `export_role`. The embedded `PGDATA` is exported only from a `0700` frozen copy (`br.frozen_pgdata_copy`) through the same `--network none` path, `pg_controldata` must report the cluster as `shut down` (`PGDATA_NOT_CLEAN` otherwise) and the source tree digest is compared before and after the export (`PGDATA_MUTATED` on any change). The public installer CLI stays closed: after argument parsing, `migrate export --intent=cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED`, `migrate export --intent=drill` answers `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze` answers `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78.

#### Frozen physical identity and the post-dump `chmod -R a-w` seal (DL-144)

**`qualified_metadata_family` in `pg-physical-identity.json`.** `collect_freeze_pg_identity()` reads `pg_control_system()` and the per-database physical identity catalog row and writes the standard `pg-physical-identity.json` (`0600`) with one extra binding block per database: `qualified_metadata_family` names the database, its `database_oid`, the `storage_route_metadata_family` table, the `mst2_metadata_family_identity_binding` trigger and the `bound` flag. A document without that block refuses with `PG_IDENTITY_QUALIFIED_FAMILY_MISSING`, so a later verification can tell a physically bound database from a plain logical restore.

**Sealing every frozen group tree.** As soon as the dump has landed, `seal_frozen_groups()` walks each renamed frozen group and clears every write bit (`chmod -R a-w`: directories lose `w`, files become read-only), recording the original POSIX modes first so the unfreeze path can restore them exactly (`result["modes"]`). After the seal a write inside the frozen tree raises `PermissionError`: local writes cannot pierce the frozen snapshot while the phase 1 export is at rest. The `pg-physical-identity.json` write and the seal are driven together by `export_identity_and_seal()`. The public installer CLI stays closed: after argument parsing, `migrate export --intent=cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED`, `migrate export --intent=drill` answers `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze` answers `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78.

#### Stage 1+2 persistent delivery, Class B `freezing_failed` and Stage 3 (DL-50)

**Persistent evaluation over the six layers.** `evaluate_persistent_systemd_mount(mp, unit_name, fstab_entry=None)` merges the persistent mount definition from the six persistent systemd layers plus the drop-ins of the full `D(unit)` family in file-name order, with a higher-priority layer masking a same-named drop-in of a lower one. `/run/systemd/*` is never part of the persistent evaluation: those roots are excluded from the merge and reported separately as `volatile_dropins`. `persistent_mount_ro_proof()` accepts the result only when `persistent_where == mp` and `persistent_options` contains `ro` without `rw`.

**Hard `DropInPaths` reconciliation.** After `systemctl daemon-reload`, `reconcile_systemd_dropins()` reads `systemctl show -p DropInPaths <unit>`, strips every `/run/*` path and requires the remaining set to equal `matched_dropins` item by item; any mismatch refuses with `STORAGE_FENCE_UNPROVABLE`. Each `/run` drop-in is then read: one that changes `[Mount]` `What`/`Where`/`Type`/`Options` refuses the same way, while an inert `[Unit]`-only drop-in is accepted.

**One Darwin `fstab` commit after all groups' Phase 1.** On Darwin the owned entries and the preserved foreign lines are committed once: `commit_fstab_once()` stages a unique `O_CREAT | O_EXCL | O_NOFOLLOW` `0600` temp (never a fixed `.tmp` truncate), `F_FULLFSYNC`s it, takes a non-blocking `flock`, re-verifies the held descriptor when the file already existed and then does a single `os.replace` (or a single `os.link` + `unlink` with the Apple `vifs(8)` warning header when the file is created by mega2), then `F_FULLFSYNC`s the parent directory. `validate_committed_darwin_fstab()` checks that the path is still the committed inode, that every line is valid `fstab(5)` syntax (4–6 columns), and that every owned entry is `ro` without `rw` (preserved foreign lines are syntax-checked only), then performs the double `F_FULLFSYNC` and releases the lock.

**Class B `freezing_failed`.** `deliver_stages()` runs Stage 1 and then Stage 2. Any failure — a refused `findmnt --fstab --verify`, a `DropInPaths` mismatch, a failed `remount,ro` or `lvchange` — persists `stage: "freezing_failed"` with the `failed_stage` through `sync_manifest_durable` before returning, so a crash cannot lose the failed classification; a failed Stage 1 never runs Stage 2.

**Stage 2 proof and Stage 3 gate.** Stage 2 remounts each group (`mount -o remount,ro` or `/sbin/mount -u -o rdonly`), proves `ST_RDONLY != 0`, runs `lvchange --permission r` and proves both `lv_attr` `r` and `blockdev --getro == 1`. Stage 3 refuses to run unless the persisted state records Stage 2 complete, refuses when the live systemd `Options` are not `ro`, and only then issues `storage-fence-verified.json` (`0600`) with `storage_fence_verified: true`. The public installer CLI stays closed: after argument parsing, `migrate export --intent=cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED`, `migrate export --intent=drill` answers `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze` answers `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78. The module adapter `migrate_cli` still refuses the same closed entries with `MIGRATE_EXPORT_NOT_YET_ENABLED` and `MIGRATE_UNFREEZE_NOT_YET_ENABLED`.

#### Unauthenticated per-group unfreeze: authority gate, shared LVM switch and host `fstab` restore (DL-51)

**The write-authority gate.** `unfreeze_authority()` calls `inspect_local_write_authority(manifest, "migrate_unfreeze", read_only=True)`. Only a frozen deployment whose `active_grant` is null is admitted — a granted `cutover-frozen` state (an authorization receipt has already been issued) and a `clean` state both refuse with `AUTHORITY_STATE_BLOCKED`, so an unauthorized unfreeze can never race an issued grant. A Class B `freezing_failed` state is admitted (it is a compensating rollback, not a real unfreeze). The public installer CLI stays closed: after argument parsing, `migrate export --intent=cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED`, `migrate export --intent=drill` answers `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze` answers `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78.

**Shared `unfreeze_lvm_group_rw`.** `unfreeze_lvm_group_rw()` reads `lvs --noheadings -o lv_uuid,lv_attr -d <lv>` together with `blockdev --getro`, and refuses with `STORAGE_FENCE_UNPROVABLE` when the two disagree (a split read/write reading) or when the recorded `lv_uuid` does not match. It then runs `lvchange --permission rw`, re-reads `lv_attr` and immediately proves the write bit (`'w'`) and `blockdev --getro == 0`.

**Host `fstab` restore.** `restore_fstab_host()` keeps every foreign line of `/etc/fstab` or `/private/etc/fstab` — other projects' entries and the Apple `vifs(8)` warning header are preserved byte for byte — and removes only the entries this freeze owns (matched by `<source> <mount point>`). The rewrite stages a unique `O_CREAT | O_EXCL | O_NOFOLLOW` `0600` temp, `F_FULLFSYNC`s it, replaces the file and `F_FULLFSYNC`s the parent; a fixed `.tmp` name is never opened or truncated. A foreign line that uses one of our mount points with a different source is an external tamper and refuses with `FSTAB_ENTRY_CONFLICT` without overwriting the file. When mega2 created the file and nothing else is left, the file is removed and the parent directory is `F_FULLFSYNC`ed.

#### The five-state `dropin_unfreeze_phase`, `remount,rw` and the reverse POSIX/`rename` restore (DL-92)

**Five persisted states with unconditional fsync.** `cleanup_freeze_dropin()` walks `frozen → unlinking → unlinked → dir_synced → reloaded` for each unit and drop-in path. The journal is keyed by that stable identity, so finishing one mount does not skip the next. Before every transition the next `dropin_unfreeze_phase` is written to a candidate copy and committed through `sync_manifest_durable`; the live document is published only after that write succeeds. A failed journal write leaves the previous phase on disk, and the next run reloads that disk state before any unlink. An unknown phase refuses with `UNIT_DROPIN_CONFLICT`. In `frozen` and again in `unlinking`, an existing `99-mega2-freeze.conf` must carry a recorded 64-hex `frozen_unit_sha256` and still hash to it; a missing SHA or a mismatch refuses with `UNIT_DROPIN_CONFLICT` and leaves the file in place. The directory `fsync` target is the parent of the validated drop-in path. A caller-supplied `dropin_dir` that is not that parent refuses before unlink. In `unlinking` the file is unlinked and, whenever that parent directory exists, its `fsync` runs unconditionally, including a resume that finds the file already gone. In `unlinked` a reappearing drop-in refuses with `UNIT_DROPIN_CONFLICT`, a self-created empty `.d` directory is removed with `rmdir`, and the parent `/etc/systemd/system` directory is unconditionally `fsync`ed. In `dir_synced` `systemctl daemon-reload` and `systemctl show -p DropInPaths` must both succeed with a recognizable `DropInPaths=` response, and that response must no longer list the removed file. A failed show refuses with `STORAGE_FENCE_UNPROVABLE` and does not commit `reloaded`. `reloaded` is the final state.

**`remount,rw` and the POSIX bits.** `restore_unfrozen_mount_group()` runs the steps in order and stops before `chmod` or `rename` when the drop-in proof or the remount proof fails. After the cold-start rule is gone, `remount_group_rw()` runs `mount -o remount,rw <mp>` (or `/sbin/mount -u -o rw` on Darwin), refuses a non-zero remount status, and proves the kernel `ST_RDONLY` flag is zero. `seal_frozen_groups()` and `restore_posix_modes()` skip symlinks and use `lstat`, so a link never changes the mode of its target. Restore refuses a missing recorded path and writes back every recorded non-symlink mode exactly, including modes other than `0755`.

**Reverse `rename` keeps the marker.** `restore_frozen_renames()` preflights the whole group, then renames every frozen bind back to its source in reverse order. A finished entry whose frozen path is gone and whose source is present is treated as already restored. A missing frozen path, an occupied restore target, or a recorded `.mega2-owner-*` marker that is absent refuses before that rename. Each successful rename is followed by a parent-directory `fsync`. The public installer CLI stays closed: after argument parsing, `migrate export --intent=cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED`, `migrate export --intent=drill` answers `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze` answers `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78.

#### Reverse `apply_order` PG restore and the fixed `.Image` rebuild (DL-78)

**Prepare: zero writers first.** `prepare_external_pg_restore()` validates the whole `apply_order` before any write. The maintenance database `postgres` and an unrelated database must not appear in that order. It then issues the single-mechanism `REVOKE CONNECT ON DATABASE "<managed_db>" FROM PUBLIC, "<managed_roles>"` with quoted identifiers, requires a complete negative `has_database_privilege(..., 'CONNECT')` row for every managed role, drains with `datname = ANY($managed_dbs) AND usename = ANY($managed_roles) AND pid <> pg_backend_pid()`, refuses a false `pg_terminate_backend` result, re-reads that same scope until no managed session remains, and requires `pg_prepared_xacts == 0`. The drain never uses `IN (...)`, so sessions of unrelated database `B` are outside the predicate.

**Reverse `apply_order` preimage restore.** `restore_external_pg_state()` walks `apply_order` backwards and restores only the direct `CONNECT` grantees recorded in `orig_managed_db_acl`. A NULL ACL means PUBLIC only; a role that could connect solely through PUBLIC does not receive a new direct grant. After each database the ACL is read back and must match that preimage. `postgres` is never named. With `unrelated_db` set, the restore proves `B` is still visible by `SELECT datname FROM pg_database WHERE datname = %s` and refuses if any restore statement names `B`.

**`.Image` rebuild from the fixed rollback compose.** `rebuild_frozen_services()` reads `rollback-compose-<tx_id>.yml` once, requires the service set to equal every `existed` service, and requires each pin to be that service's frozen `rollback_tag` with `pull_policy: never`. An implicit tag, a foreign tag, or `:latest` refuses before `docker tag`. Every recorded `image_id` is inspected before the first tag or compose call. A missing local image refuses with `ROLLBACK_IMAGE_MISSING` and never pulls a floating tag. The service is recreated with `docker compose -p <project> -f rollback-compose-<tx_id>.yml up --no-start --no-deps <service>`. The rebuilt container is resolved as `<project>-<service>-1` or the recorded cid, and its `.Image` must equal the recorded `image_id` (`ROLLBACK_IMAGE_DRIFT` otherwise). Restart policies and `docker start` use that same container identity. The shared `:latest` tag is never rewritten. The public installer CLI stays closed: after argument parsing, `migrate export --intent=cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED`, `migrate export --intent=drill` answers `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `migrate unfreeze` answers `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, each with exit 78.

#### Pinned-images refresh, `generation + 1` / Class B `+ 0`, residue cleanup and the opened unfreeze CLI (DL-93)

**Only the dedicated active tag is refreshed.** `refresh_pinned_after_unfreeze()` re-points only `mega2-active/<project>/<service>:current` at each restored `image_id` and writes `$AUTHORITY_ROOT/pinned-images-override.yml` (`0600`, `image:` + `pull_policy: never` for every service). An empty or `:latest` image id refuses with `SHARED_LATEST_MUTATION`; the shared floating `:latest` tag is never rewritten at any point of the unfreeze.

**Generation `+ 1` versus Class B `+ 0`.** A manual, unauthorized `migrate unfreeze` finishes through `commit_unfreeze_generation()`: `sync_manifest_durable` writes the manifest with `generation + 1`, `challenge_state: "clean"` and a cleared `freeze_intent`, which invalidates any frozen bundle that was never issued a receipt. A Class B compensating rollback (state `freezing_failed`) commits the same clean state with `generation` unchanged (`+ 0`), so a failed freeze never burns a generation.

**Restore barrier before the ACL preimage.** `run_unfreeze()` re-asserts the DL-78 restore barrier before any `CONNECT` grant is put back: `prepare_external_pg_restore()` re-issues `REVOKE CONNECT`, drains with `datname = ANY(%s)`, `usename = ANY(%s)` and `pid <> pg_backend_pid()`, and requires `pg_prepared_xacts == 0`. Only then does `restore_external_pg_state()` walk `apply_order` backwards. A role that can still connect refuses with `EXTERNAL_PG_CONNECT_STILL_OPEN` and leaves `generation` unchanged.

**Zero freeze residue.** `cleanup_freeze_residue()` deletes `pre_freeze_state.json`, `rollback-compose-<tx_id>.yml`, the fence proof `storage-fence-verified.json` and every rollback tag (`docker image rm`). Each unlink is followed by a parent-directory `fsync`; an `fsync` failure refuses with `STORAGE_FENCE_UNPROVABLE`. A `BaseException` still `fsync`s the authority root before the error propagates. `count_freeze_residue()` reports zero across all four counters after the unfreeze completes.

**The module adapter opens; the public installer CLI stays closed.** This card opens the non-revoke module entry: `MIGRATE_UNFREEZE_CLI_OPEN` flips to true, `migrate_gate_state()["migrate unfreeze"]` is true and `migrate_cli` dispatches to `unfreeze_command`. Without wired drivers that adapter answers `MIGRATE_DRIVERS_REQUIRED`. `migrate unfreeze --revoke-receipt` keeps answering `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`, and `migrate export` stays `MIGRATE_EXPORT_NOT_YET_ENABLED`. The public installer CLI stays closed after argument parsing: `migrate export --intent=cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED`, `migrate export --intent=drill` answers `MIGRATE_EXPORT_NOT_YET_ENABLED`, `migrate unfreeze` answers `MIGRATE_UNFREEZE_NOT_YET_ENABLED`, and `migrate unfreeze --revoke-receipt` answers `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`, each with exit 78.

## migrate export frozen external PostgreSQL probes (DL-66)

`external_pg_freeze_probes()` is a library helper. This card does not open the public export CLI and does not wire the helper into that command. After argument parsing, the public installer answers `migrate export --intent=drill` with `MIGRATE_EXPORT_NOT_YET_ENABLED` and `migrate export --intent=cutover` with `MIGRATE_CUTOVER_NOT_YET_ENABLED`, each with exit 78. The module adapter `migrate_cli` answers both closed export intents with `MIGRATE_EXPORT_NOT_YET_ENABLED` and exit 2. The helper reports success only after every probe below has run.

The three probes are independent. A read-only transaction shows that the probe session rejected writes. That result is not, by itself, proof that `REVOKE CONNECT` froze the database.

- Statistics window: the managed set includes `views` whenever that database exists on the instance. Each sample first calls `pg_stat_clear_snapshot()`, then reads `tup_inserted`, `tup_updated`, `tup_deleted` and `stats_reset` for every managed database. The t1 sample is taken only after the observation clock has advanced by at least one second from t0. The helper waits out the remainder through an injectable `sleep`. A caller that already sampled t0 may pass `counters_before` together with `counters_before_at`. Any `tup_*` movement, including a change on `views` alone or on a single counter field, and any `stats_reset` change, is `EXTERNAL_PG_FREEZE_ACTIVITY`. A window that does not advance is `EXTERNAL_PG_STATS_WINDOW_UNPROVEN`.
- Read-only channel: one fresh session per managed database, `current_database()` must match, then `BEGIN TRANSACTION READ ONLY`. `INSERT` targets the existing catalog table `pg_catalog.pg_database` and `CREATE TEMP TABLE` must both fail with SQLSTATE `25006`. Any other error, including a missing relation, is `EXTERNAL_PG_READONLY_CHANNEL_UNPROVEN`. A statement that succeeds is `EXTERNAL_PG_READONLY_CHANNEL_WRITABLE`. The session is closed afterwards.
- Business DSN: `business_connect(role, database)` and a managed `business_dsn_role` are mandatory. The role must be one of the managed business logins. The connector must fail while opening the connection. Only a connection-stage SQLSTATE `42501` counts as `REVOKE CONNECT`. A returned session, a post-login permission error, a timeout, or any other SQLSTATE is `EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN`. Every managed database is tested.
- Unrelated database `B`: `unrelated_connect()` must return a fresh session. `B` must not be a managed database, `current_database()` must equal `B`, and the session identity (`inet_server_addr`, `inet_server_port`, `pg_postmaster_start_time`) must match the managed instance. The probe creates `pg_temp.mega2_freeze_live`, reads the written token back, and drops only that temp table. A failed `CREATE` does not drop a permanent table of the same name. The same proof runs again on a new connection after the statistics window. A reused session is `EXTERNAL_PG_UNRELATED_DB_REUSED_SESSION`. A foreign instance is `EXTERNAL_PG_UNRELATED_DB_INSTANCE_MISMATCH`. A lost read-back is `EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED`.
- Prepared transactions: `pg_prepared_xacts` is read for the managed set, including `views`, before the probes and again at the tail. A missing result is `EXTERNAL_PG_PREPARED_XACTS_UNPROVEN`. A real row is `EXTERNAL_PG_PREPARED_XACTS_PRESENT`.
- Role attributes: the query selects `r.rolname`, `d.datname`, `r.rolsuper` and `CONNECT`. Every managed role and database pair must be present. A missing row, a true `rolsuper`, or a true `CONNECT` is `EXTERNAL_PG_ROLE_ATTRIBUTES`.

Driver contract: statistics and catalog queries use the managed connection; `connect_database(name)` opens one managed session; `business_connect` raises with `sqlstate` or `pgcode` before a session exists; `unrelated_connect` opens a new session on `B`. Exceptions without those attributes cannot prove `REVOKE CONNECT` or a read-only refusal.

## Cross-storage silence sentinel and Salted__ behaviour probe (DL-119)

`cross_storage_silence_probes()` is a library helper behind the still-closed
`migrate export` gate (`MIGRATE_EXPORT_NOT_YET_ENABLED`). Redis and RustFS
must already hold sentinel `W`. The write probe attempts a distinct value
`P`, not `W` over `W`, so a refusal that still landed the write is visible.
A Redis write counts as a freeze refusal only for a typed driver code
`READONLY` or a message whose first whitespace-separated token is
`READONLY`. A RustFS write counts as a freeze refusal only for a typed
driver code `AccessDenied` or a message whose first whitespace-separated
token is `AccessDenied`. An `ST_RDONLY` open counts as a
freeze refusal only for `OSError` errno `EROFS`/`EACCES`/`EPERM`. Transport
failures, including `TimeoutError`, connection errors and `EMFILE`, are
`STORAGE_SILENCE_UNPROVEN`, even when the message or path contains
`read-only` or `frozen`. Transport failures are rejected before any driver
code is interpreted, so an `EMFILE`, `ENFILE`, `ENETDOWN`, `EAGAIN` or
`TimeoutError` that still carries a `READONLY` or `AccessDenied` code stays
`STORAGE_SILENCE_UNPROVEN`. A conflicting typed code never falls back to
message matching, and a prefix lookalike such as `READONLY_UNKNOWN` is not a
refusal. An errno-less `PermissionError` is not a
filesystem refusal.

Independent baselines for every configured Redis snapshot, RustFS snapshot
and `ST_RDONLY` sentinel are captured before the first write attempt. After
each probe, every baseline is rechecked, including sentinel `W` and the
read-only flags. Snapshot values are normalized losslessly and compared by
a type-preserving digest, so a later store that flips `1` to `True` is still
detected even though `True == 1` in Python, and a binary sentinel `W` is
normalized like the textual one instead of being compared by `repr()`.
A later probe cannot hide an earlier store or mount
change.

An `ST_RDONLY` sentinel must be exactly the single byte `W`; `echo W >`
writes `W\n` and is refused with `STORAGE_SENTINEL_MISSING`. The sentinel
must also be a non-symlink regular file on the same
filesystem as the mount group (`st_dev` match). The probe pins the mount
root with `lstat` plus a no-follow directory open, opens the sentinel
read-only relative to a pinned parent directory (`O_NOFOLLOW`, identity
compared with `lstat`), and checks `statvfs` of both the mount root and
the sentinel itself for `ST_RDONLY`. The write probe then attempts one
`O_WRONLY|O_APPEND|O_NOFOLLOW` open, and the read-only open is repeated
afterwards. Every checkpoint revalidates the mount-root identity and type,
containment, the sentinel file identity, the flags and `W`, so a mount group
that was renamed and replaced by a symlink is refused even when the same `W`
stays readable. A nested writable mount, a symlink, a
directory, or a path outside the group is refused. A missing file is
`STORAGE_SENTINEL_MISSING`.

The `Salted__` behaviour probe never parses an OpenSSL or LibreSSL version
string. It encrypts the fixed 16-byte vector `0123456789abcdef` with a real
local `openssl enc -aes-256-cbc -pbkdf2 -iter 1 -md sha256 -S <8-byte-salt>`
run and inspects the first 16 bytes of the response. It then decrypts the
restored stream with the matching `openssl enc -d` framing — with `-S` only
when the binary emitted bare ciphertext — and requires exact recovery of the
same 16-byte plaintext, so a binary whose encryption works but whose
decryption rejects the framing cannot certify the probe. OpenSSL 1.1.1 and
LibreSSL emit `Salted__` plus the 8-byte salt; OpenSSL 3 and 4 emit bare
ciphertext. The salt must be exactly 8 bytes. A complete AES-256-CBC
response is a 32-byte body, either bare or after a verified 16-byte
`Salted__` header. Truncated output, a missing `openssl` binary, a timeout
and a non-zero exit are `SALTED_PROBE_FAILED`. A header whose salt does not
match `-S` is `SALTED_PROBE_HEADER_MISMATCH`.

When the probe saw a header, encryption strips it before the raw ciphertext
is kept and decryption restores `Salted__` plus the payload salt. When the
probe saw a bare stream, both directions use the bytes unchanged.
`strip_salted_header` checks the caller-supplied payload salt, not the
calibration salt, and refuses a missing magic or a missing payload salt.
`restore_salted_header` refuses a salt that is not an 8-byte buffer on both
the bare and the prefixed path, and never treats an integer as a byte count.

## Bundle framing, payload MAC and the grant key file (DL-110)

Public `migrate export` stays closed on this card:
`MIGRATE_EXPORT_NOT_YET_ENABLED`. The helpers below are library-only.

`ed25519_stdlib.py` is a pure Python RFC 8032 Ed25519 implementation. It
derives the public key from a 32-byte seed, signs and verifies without an
`openssl ed25519` subcommand, and rejects `S >= L`, small-order points and
non-canonical encodings. `source_grant_key_sha256` is SHA-256 over the raw
32-byte public key, not over the PEM text.

The master key split is fixed at `600,000` rounds of `PBKDF2-HMAC-SHA256`
over the 16-byte `master_salt`, producing 32-byte `K_enc` and 32-byte
`K_mac`. A bundle whose `kdf_iters` is not `600000` is `KDF_ITERS_PINNED`.

`openssl enc -aes-256-cbc -pbkdf2 -iter 1 -md sha256 -S <enc_salt>` receives
the passphrase only on `-pass fd:`. The pipe carries exactly
`K_enc.hex().encode("ascii")`: 64 lowercase ASCII hex characters plus one
LF. Neither `K_enc` nor `K_mac` appears on argv, and `K_mac` is never
written to that pipe. Changing only the last hex character of that line
changes the ciphertext.

The canonical header JSON excludes `final_snapshot_sha256` and `mac_hex`.
The non-self-referential digest is
`final_snapshot_sha256 = SHA-256(u32be(len(hdr)) || hdr || master_salt || enc_salt || raw_ciphertext)`.
A mismatch is `BUNDLE_SNAPSHOT_MISMATCH` and is checked before decrypt.

`payload_mac = HMAC-SHA256(K_mac, b"mega2-payload-v1\x00" || plaintext_tar_stream)`.
The outer tag is
`mac_hex = HMAC-SHA256(K_mac, u32be(len(hdr)) || hdr || master_salt || enc_salt || raw_ciphertext || bytes.fromhex(final_snapshot_sha256))`.
A wrong passphrase fails that outer HMAC before decrypt. A one-byte tamper
fails the same check. OpenSSL `-S` can still exit 0 with garbage plaintext
for a wrong key, so `payload_mac` is mandatory after decrypt and before any
plaintext is returned.

`seal_bundle` decides whether openssl emits `Salted__` by probing with the
bundle's own `enc_salt`, using the DL-119 first-16-byte behaviour probe and
never a version string. `strip_salted_header` then checks that same salt.
Decryption restores the header only when that probe saw one.

The pipeline is streaming and keeps constant memory. `seal_bundle_to_file`
and `open_bundle_to_file` take file paths: openssl reads and writes real file
descriptors, `final_snapshot_sha256`, `mac_hex` and `payload_mac` are updated
incrementally in 1 MiB chunks, and the decrypted plaintext is written to a
`0600` staging file whose `payload_mac` is checked before the file is handed
back. Peak RSS stays flat as the payload grows from 2 MiB to 64 MiB. The
bytes-in/bytes-out `seal_bundle`/`open_bundle` signatures are kept and run the
same streaming pipeline, so only the returned ciphertext or plaintext is
buffered.

The grant private key is written under a `0700` authority directory. The
writer creates a same-directory `O_EXCL` temporary file, writes the full
body, `fsync`s it, then publishes with `os.link` and never replaces an
existing key. Successive short writes that still make progress are
completed; a write that returns zero bytes is `GRANT_KEY_WRITE_SHORT`. Only a
temporary name this call created is ever unlinked: a pre-existing final key or
a pre-existing temporary name is left untouched when the exclusive open
fails. The removal happens after the link and the directory is `fsync`ed
afterwards, so link, unlink, then parent fsync is the durable order and no
second `0600` name for the key survives. A cleanup failure is
`GRANT_KEY_CLEANUP_FAILED` and carries the publication status. `load_grant_key`
opens the final name once with `O_NOFOLLOW|O_NONBLOCK`, so a FIFO cannot block
the type check, checks via `fstat` that it is a regular `0600` file, and reads
that descriptor. A symlink, a FIFO, a non-regular file, or a directory whose
mode is not `0700` is refused. `decode_grant_private_key` reports
`GRANT_KEY_FORMAT` for non-ASCII bytes, non-hex characters and uppercase hex.

## Controlled passphrase input, SIGTERM wipe and consistent drill source (DL-72)

- `--unencrypted` is removed. The public installer and `parse_migrate_args` refuse it with `UNENCRYPTED_REMOVED` and exit 2. The diagnostic does not echo the rejected token.
- The interactive passphrase is read only from a TTY after signal handlers are installed and echo is disabled. Handler registration happens before the mute. If registration fails, the reader refuses with `PASSPHRASE_TTY_REQUIRED` and does not leave echo disabled. A missing controlling terminal, a non-TTY, or failed echo control is the same refusal. The reader never falls back to stdin. Handlers are restored even if restoring the terminal raises.
- `--passphrase-file` is accepted only as a regular `0600` file. A symlink, a directory, a missing path, or any other mode is `PASSPHRASE_FILE_PERMISSIONS`. The mode, type and symlink checks run before the file is read. `--passphrase-fd` takes a numeric descriptor. A malformed descriptor is `PASSPHRASE_FD_INVALID` and the supplied value is not echoed. File and fd sources use the same line rule: bytes up to the first newline, with one trailing carriage return removed. The read is bounded.
- The shell does not `cat` a passphrase file, does not read a passphrase descriptor, and does not export `MEGA2_MIGRATE_PASSPHRASE`. Before the events dispatcher or any other Python child, `migrate export` rejects `--passphrase`, `--passphrase=...`, a missing source value, a non-numeric fd and two sources together. It then removes `--passphrase-file` and `--passphrase-fd` from argv and passes only the path or the fd number in `MEGA2_MIGRATE_PASSPHRASE_FILE` or `MEGA2_MIGRATE_PASSPHRASE_FD`. Python validates that handoff, then drops those environment names. Child argv never contains the passphrase, the source path, `--passphrase-file` or `--passphrase-fd`.
- Diagnostics and the audit record never contain the passphrase, a derived key, or the passphrase length. The audit record stores only the source name and `redacted: true`.
- Each export attempt owns one exclusive `0700` staging directory. Cleanup removes only that directory. `SIGTERM` (exit 143), `SIGINT` (130) and `SIGHUP` (129) wipe that attempt, restore echo and the previous handlers, and exit. A sealing failure leaves zero residue for that attempt.
- The internal source check is separate from the public gate. A bare drill export without `--from-backup` or `--quiesce-briefly` is `DRILL_CONSISTENT_SOURCE_REQUIRED` at helper level. While this snapshot's public export gate stays closed, a valid `0600` file or an open descriptor is validated and then `migrate export --intent=drill` exits 78 with `MIGRATE_EXPORT_NOT_YET_ENABLED`, and `--intent=cutover` exits 78 with `MIGRATE_CUTOVER_NOT_YET_ENABLED`. An invalid `0644` file exits 2 with `PASSPHRASE_FILE_PERMISSIONS` before that closed gate. `migrate unfreeze` exits 2 with `MIGRATE_DRIVERS_REQUIRED`. `migrate unfreeze --revoke-receipt` exits 78 with `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`. `restore --confirm-destroy` exits 2 with `RESTORE_ARCHIVE_MISSING`. `update --check` prints `UPDATE_CHECK_READONLY` and exits 0. Bare `update` exits 2 with `UPDATE_PRECHECK_FAILED`. Sibling migrate routes that are still closed keep exit 78 and their existing `*_NOT_YET_ENABLED` codes.
- Trust boundary: the outer MAC proves the bundle was sealed with the same key and passphrase. It cannot detect substitution of a different valid bundle produced with that same key and passphrase. Independently compare the intended snapshot identity, generation and deployment id before import. Cutover export, authorize, revoke and import stay closed.

## Drill export identity, tail 2PC and cross-generation guard (DL-114)

- A drill export seals `pg-physical-identity.json` inside the archive. Each
  managed database carries a `qualified_metadata_family` binding with
  `bound: true`. A missing or unbound family is
  `PG_IDENTITY_QUALIFIED_FAMILY_MISSING`.
- After the last source read, and again before success is reported, the
  export rechecks managed `pg_prepared_xacts == 0`. A pending prepared
  transaction is `EXTERNAL_PG_PREPARED_XACTS_PRESENT` and publishes no file.
- `--from-backup` accepts only a verified `bundle_kind=backup` archive written
  with the producer index `manifest.json`. Member digests, project, bound
  identity, independent `pg_generation` and `storage_generation`, and
  `prepared_xacts == 0` are checked before any output. A corrupt, truncated,
  symlink or manifest-only archive is `DRILL_BACKUP_INVALID`. A foreign
  project is `DRILL_BACKUP_PROJECT_MISMATCH`. A valid same-project archive
  yields `bundle_kind="drill"`, and the sealed payload is built from that
  verified archive rather than from an unrelated caller buffer.
- `--quiesce-briefly` records PG, Redis and RustFS sentinels, takes the
  snapshot, and restores those sentinels on every abort. A changed sentinel
  is `DRILL_STORAGE_SENTINEL_CHANGED`. The export directory keeps no new file
  after a failed attempt.
- A same-project torn snapshot (`PG=N` versus `RustFS=N-1`), or missing
  generation evidence, is `DRILL_CROSS_GENERATION_MISMATCH`. The header
  generation is taken from the verified evidence. After refusal the export
  directory is unchanged.
- This card opens only `migrate export --intent=drill`. A bare drill call
  returns `DRILL_CONSISTENT_SOURCE_REQUIRED` and never
  `MIGRATE_EXPORT_NOT_YET_ENABLED`. `--intent=cutover` returns
  `MIGRATE_CUTOVER_NOT_YET_ENABLED` until `DL-154`. Metadata limits stay
  separate from snapshot size; ciphertext is not capped at 32 MiB.
- Trust boundary: the outer MAC proves the drill bundle was sealed with the
  same key and passphrase. It cannot detect substitution of a different valid
  bundle produced with that same key and passphrase. Independently compare
  the snapshot identity, generation and deployment id before import.

## authorize-cutover Ed25519 grant receipt and cross-state-root lock (DL-36)

- Before any write, `authorize-cutover` calls
  `inspect_local_write_authority(manifest, "migrate_authorize_cutover",
  read_only=True)` and requires the canonical `deployment-manifest.json`.
  Inspection writes nothing. A missing Docker anchor, or anchors that name a
  different authority root, refuses with `AUTHORITY_CONFLICT`. A residual
  fence refuses with `RESIDUAL_FENCE_STATE`. Adoption of a new authority
  root remains `commit_local_write_authority_adoption` and is not part of
  grant issuance.
- The read-only authority and `(DaemonID, project)` anchor checks run before
  any lock, directory or receipt write. Only then does the dual lock
  `mega2-lock-<project>.lock` and `mega2-auth-<project>.lock` get acquired in
  every candidate `$XDG` / `$HOME` / `MEGA2_DEPLOY_DIR` state root and in the
  issuing root, and it is held until the receipt is durable. Lock descriptors
  use no-follow regular-file opens and race-safe `O_CREAT`; a failed
  acquisition releases earlier descriptors instead of leaking a raw
  `FileExistsError`.
- A `drill` bundle is refused with `GRANT_BUNDLE_KIND`. The payload
  `source_deployment_id`, `source_generation` and `freeze_seq` must match the
  frozen manifest, and `final_snapshot_sha256` must match the cutover bundle.
  Before commit or receipt reuse, the module rechecks the `0600`
  `pre_freeze_state.json` (project, freeze sequence, transaction id, completed
  stage 2, PostgreSQL lock preimage and mount groups) and the `0600`
  `storage-fence-verified.json` proof (`frozen` and
  `storage_fence_verified`). A fresh `cold_proof` callback must independently
  return `proven=true` with `pg`, `redis`, `rustfs` and `mounts` all true and
  the matching freeze sequence; file presence alone is not enough. A missing
  or mismatched proof is `GRANT_COLD_PROOF_REQUIRED`.
- The signing key must already exist at mode `0600`. This card does not
  create it. A missing key is `GRANT_KEY_MISSING` and the source stays
  `cutover-frozen`. Lazy `O_EXCL` creation belongs to `DL-146`.
- The manifest commits `active_grant` and `migrated-out` through
  `sync_manifest_durable` first. Only after that durable write is proven does
  the module sign the canonical 10-field payload
  `(source_deployment_id, source_generation, grant_tx_id, target_id,
  target_challenge, revoke_commit, freeze_seq, final_snapshot_sha256,
  issued_at_utc, expires_at_utc)` with `ed25519_stdlib.py` under the domain
  `mega2-cutover-grant-v1` and write `cutover-grant-receipt.json` at mode
  `0600`. Darwin durability uses `F_FULLFSYNC`, falling back to ordinary
  `fsync` only for `ENOTSUP`/`ENOSYS`. Manifest recovery replaces from a fully
  synced preimage instead of truncating the live file. Receipt publication
  writes `cutover-grant-receipt.json.pending` first. A crash after that marker
  and before `os.replace`, or a failed parent-directory sync, leaves the
  marker in place. Readers refuse `GRANT_RECEIPT_PENDING` while it exists.
  Retrying `authorize-cutover` with the same arguments reconciles the marker
  under the project lock: a published receipt is re-proved, and a missing
  receipt clears the marker and leftover `.grant-receipt.*.tmp` files so the
  recorded `active_grant` can be signed again. If the final directory sync
  fails after the marker is removed, the marker is restored so the receipt
  stays unreadable. The source stays fenced during recovery.
- The same 10-tuple is idempotent. Reuse verifies the receipt against the
  locally pinned key, compares every signed field with `active_grant`, and
  re-proves file and directory durability before returning. A different
  `revoke_commit` or any other signed field is `GRANT_CONFLICT`. An expired
  receipt is `GRANT_EXPIRED` and is not renewed. A crash after the manifest
  commit reuses the recorded `issued_at_utc` and `expires_at_utc` and does
  not extend the lifetime. A leftover receipt from an earlier generation
  stays `GRANT_CONFLICT` until `DL-52` clears it during revoke-unfreeze.
- Once `active_grant` is committed, ordinary writes on the same root return
  `AUTHORITY_STATE_BLOCKED`. Another candidate state root for the same
  project also returns `AUTHORITY_STATE_BLOCKED` while that grant remains.
  A different root whose Docker anchors exist without
  `deployment-manifest.json` or a claim intent returns `AUTHORITY_CONFLICT`.
  Candidate state roots are inspected for foreign grants, and a symlink,
  non-regular or unreadable candidate manifest fails closed rather than being
  ignored. Write admission that has a Docker client also resolves the
  `(DaemonID, project)` anchors, so a grant issued under a previous custom
  root still locks writes after `MEGA2_DEPLOY_DIR`, `HOME` and
  `XDG_CONFIG_HOME` change. A missing anchored manifest fails closed. Grant
  issuance always requires valid daemon anchors; environment-only discovery
  is never treated as a substitute for those anchors. `migrate unfreeze`
  takes the same project lock as `authorize-cutover`, rechecks authority
  under that lock, and refuses `active_grant` before remounting.
- `migrate authorize-cutover` keeps returning
  `MIGRATE_CUTOVER_NOT_YET_ENABLED` until `DL-154`.
  `migrate import --intent=drill` and `migrate drill-cleanup` stay
  `MIGRATE_DRILL_NOT_YET_ENABLED`. `migrate unfreeze --revoke-receipt` stays
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`.

## show-grant-pubkey O_EXCL lazy key and pre-authorization proofs (DL-146)

- The module entry `migrate_cli(["show-grant-pubkey", "--dry-run"])` and
  `dl_migrate_show_grant_pubkey --dry-run` write nothing: the key path, the
  authority root and every candidate lock root stay untouched. The public
  `./deploy-local.sh migrate show-grant-pubkey` parser still returns
  `UNKNOWN_SUBCOMMAND` in this snapshot.
- Without `--dry-run`, a missing key is created only while the
  `(DaemonID, project)` dual lock is held. The temporary file is opened with
  `os.O_CREAT | os.O_EXCL | os.O_WRONLY`, written completely, fsynced, and
  published with `os.link`. An existing key is never overwritten. The new
  key is mode `0600`. A zero-length write is `GRANT_KEY_WRITE_SHORT`. The
  temporary file is removed on every failure, and a retry can create the key.
- `authorize-cutover` signs only after six proofs are present and true:
  Stage 2 complete, Stage 3 `storage_fence_verified` and `frozen`, `D(unit)`
  with live options `ro` and not `rw`, external Redis and RustFS `t0 -> t1`,
  `pg_controldata`, and the freeze-manifest tree digest. A missing proof is
  `GRANT_PRECONDITION_MISSING`. A failed proof is
  `GRANT_PRECONDITION_FAILED`. Neither path signs a receipt.
- Source `smaps` evidence must name each source mapping and its `VmFlags`.
  Empty evidence or a mapping without `VmFlags` is `SOURCE_SMAPS_UNPROVEN`.
  A source mapping whose `VmFlags` contain `mw` is
  `SOURCE_WRITABLE_MAPPING`. An unrelated mapping is ignored.
- Darwin `lsof -n -P -F ftpan` must show `ftxt` on the same file record as
  the source path or a child of that directory. A `ftxt` flag on another
  file or another process is `DARWIN_LSOF_FTXT_MISSING`.
- `commit_fstab_once` and `stage1_linux_fstab` recheck the fstab inode and
  digest immediately before replace. A `vi` replacement is
  `FSTAB_ENTRY_CONFLICT` and the external file stays byte-for-byte. A create
  race that hits `os.link` `EEXIST` is `FSTAB_CREATE_CONFLICT` and does not
  overwrite the winner. `restore_fstab_host` uses the same identity recheck
  before it replaces or unlinks the file.
- Read-only inspection stays
  `inspect_local_write_authority(manifest, "migrate_authorize_cutover",
  read_only=True)`. Adoption stays
  `commit_local_write_authority_adoption`. A residual fence stays
  `RESIDUAL_FENCE_STATE`. The `(DaemonID, project)` lock still spans every
  candidate state root. Grant issuance still rechecks the cold freeze layers
  and signs the canonical 10-field payload, including `expires_at_utc`, with
  `ed25519_stdlib.py`. A conflicting receipt stays `GRANT_CONFLICT`.
  `migrate authorize-cutover` stays `MIGRATE_CUTOVER_NOT_YET_ENABLED`,
  `migrate import --intent=drill` stays `MIGRATE_DRILL_NOT_YET_ENABLED`, and
  `migrate unfreeze --revoke-receipt` stays
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`.

## migrate unfreeze --revoke-receipt advancement and cold fencing restore (DL-52)

- `migrate unfreeze --revoke-receipt` derives
  `SHA256("revoke:" || target_id || challenge || revoke_secret)` and requires
  that digest to equal both `active_grant.revoke_commit` and the receipt
  `revoke_commit`. A mismatch is `REVOKE_RECEIPT_MISMATCH`. The known-answer
  input `target-001` / `challenge-abc` / `s3cret-revoke` hashes the bytes
  `revoke:target-001challenge-abcs3cret-revoke`.
- The `(DaemonID, project)` dual lock is held on the manifest authority root
  from the first read through the durable commit. A pending directory-sync
  marker is reconciled with `sync_manifest_durable` before the receipt is
  rechecked. After a successful check the manifest advances
  `migrated-out -> revoke_unfreezing` through `sync_manifest_durable`,
  persists `consumed_revoke_commit`, and bumps the source `generation`
  exactly once. The target stays `REVOKED`. Re-entry with the same commit
  does not bump again.
- If `os.replace` succeeds and the parent directory `fsync` fails, the
  schema-v1 manifest raises `MANIFEST_DIR_SYNC_PENDING` and leaves the
  pending marker. A restart takes the same dual locks and converges with
  `sync_manifest_durable` before any second generation bump. A marker left
  by an earlier `migrated-out` write is reconciled and the revoke advance
  still runs; the caller does not report `revoke_unfreezing` until that
  state and `consumed_revoke_commit` are on disk.
- Storage restore reads `pre_freeze_state.json`, not the deployment
  manifest. A missing freeze record is `FREEZE_STATE_MISSING` and happens
  before the generation bump. The shared `unfreeze_lvm_group_rw` restores
  the volume and proves `lv_uuid`, `lv_attr` `-w`, and
  `blockdev --getro == 0`. The host `fstab` is restored while
  `/var/run/mega2-fstab.lock` is held (`0600`, `flock(LOCK_EX)`), and the
  parent directory is fsynced unconditionally before the lock is released.
- The five-state `dropin_unfreeze_phase` walk
  (`frozen -> unlinking -> unlinked -> dir_synced -> reloaded`) is completed
  by `DL-147` after the revoke advance, in the same coordinator.
- `migrate unfreeze --revoke-receipt` keeps returning
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED` until `DL-94`.

## Cold drop-in removal after the revoke advance (DL-147)

- `revoke_cold_fencing_restore` now finishes the cold drop-in as well as LVM
  and `fstab`, still under the project dual lock and only after
  `_require_revoke_unfreezing` proves the durable `revoke_unfreezing`
  manifest with the matching `consumed_revoke_commit`. A missing or
  mismatched `pre_freeze_state.json` refuses before any storage effect.
- `cleanup_dropin_after_revoke` takes `/var/run/mega2-fstab.lock` and
  re-reads the persisted `dropin_unfreeze_phase` only after that host lock is
  held, then drives `frozen -> unlinking -> unlinked -> dir_synced ->
  reloaded`. Each transition is persisted before the action. The
  `99-mega2-freeze.conf` SHA-256 is checked before unlink, a file that was
  not written by this project is not required to exist, a self-created empty
  `.d` directory is removed, and every parent directory is fsynced.
- `dir_synced` runs `systemctl daemon-reload` and one authoritative
  `systemctl show -p DropInPaths <unit>` probe. A listed freeze file is
  `UNIT_DROPIN_CONFLICT`; a failed probe is `STORAGE_FENCE_UNPROVABLE` and
  leaves the persisted phase at `dir_synced`, never `reloaded`. A pending
  directory-sync retry converges, removes the drop-in and does not bump the
  generation a second time.
- The revoke commit encoding is unchanged:
  `SHA256("revoke:" || target_id || challenge || revoke_secret)` with no
  separators. The public CLI still returns
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`.

## Revoke unfreeze storage restore and reverse-order PG return (DL-111)

- After the cold read-only drop-in is removed, every mount group is remounted
  `rw` and that group's kernel `ST_RDONLY` flag is measured. A failed remount
  or a remaining read-only flag raises `STORAGE_FENCE_UNPROVABLE`. Empty or
  missing `mount_groups` evidence is refused, and every recorded `src` and
  `frozen` path must fall inside a recorded mount group.
- `seal_frozen_groups` captures every frozen tree's POSIX modes before the
  first `chmod a-w`, and `export_identity_and_seal` writes that map to
  `pre_freeze_state.json` as `sealed_modes` before the first `chmod`. Both the
  freeze document and the authority root are required on that path, and a map
  that is already on disk is reused on a rerun instead of re-capturing an
  already-sealed tree. Symlinks are never captured, sealed or restored, so a
  link's own mode is never written onto its target.
- Restore requires the recorded map to name the root and exactly the captured
  tree of every renamed group; a missing, empty or extra entry is refused as
  `FREEZE_STATE_MODES` before any mutation. The recorded modes are restored and
  read back, then the frozen paths are renamed in reverse order. The freeze-time
  `.mega2-owner-*` inventory is checked before and after each rename
  (`UNFREEZE_OWNER_MARKER_MISSING` otherwise). A destination collision is
  refused before the first rename.
- External PostgreSQL return reads the persisted `roles`, requires
  `apply_order` to cover every recorded database, and evicts managed sessions
  only with the scoped `pg_terminate_backend` (`datname = ANY($managed_dbs)`
  and `usename = ANY($managed_roles)`). A false terminate result stops the
  return before any ACL statement. Because one-argument
  `pg_terminate_backend` only reports that the signal was sent, the
  remaining-session query is polled to a bounded deadline and a session that
  never leaves raises `EXTERNAL_PG_DRAIN_INCOMPLETE`.
- Preimages return in reverse `apply_order` from the recorded direct `datacl`.
  Grant options are read per privilege letter, so `C*c` restores CONNECT
  without a grant option and only `c*` restores one; `None`, a `{...}` text
  array and a list of `aclitem` strings are all parsed the same way. Access
  inherited only through `PUBLIC` is not replayed as a direct role grant. The
  restored `datacl` is read back per database and compared semantically against
  the preimage, including the default ACL and the owner entry PostgreSQL
  materialises on the first `GRANT` or `REVOKE`. A missing database preimage is
  refused. A failed statement, a failed readback or a failed `B` probe never
  hides the databases behind it: every database is still verified and the
  collected failures are raised as `EXTERNAL_PG_RESTORE_INCOMPLETE`.
- Unrelated database `B` and its own connection are required, `B` must be
  distinct from every managed database and from the maintenance database, and
  `pg_control_system()` must prove that both sessions are on the same instance
  before the first side effect. `B` is then probed with a fresh, unique
  temp-table write token before the drain, between drain polls, after the
  drain, between database restores and after completion. A token that does not
  come back, a reused token or fewer than the required samples raises
  `EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED`.
- Container rebuild from the verified rendered deployment compose plus the
  fixed `rollback-compose-<tx_id>.yml`, `.Image` equality, the freeze-time
  runtime proof, `ROLLBACK_IMAGE_MISSING`, the untouched shared `:latest` tag,
  and the `mega2-active/...:current` plus `pinned-images-override.yml` refresh
  are the DL-148 handoff. This card does not rebuild containers.
- `migrate unfreeze --revoke-receipt` keeps returning
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED` until DL-94.

## Fixed rollback-compose rebuild with `.Image` proof (DL-148)

- The revoke rebuild requires the rendered deployment compose and refuses
  `ROLLBACK_RENDERED_COMPOSE_MISSING` without it. The rendered file is read
  once, its SHA-256 must equal every recorded `rendered_compose_sha256`, and
  each supplied overlay is read once. Every refusal below happens before the
  first container is created.
- `rollback-compose-<tx_id>.yml` is read once, refusing a symlink and a
  non-regular file. Its service set must equal the recorded `existed` services,
  each image must be the derived `mega2-rollback-migrate:<tx_id>-<service>`
  tag, and each `pull_policy` must still be `never`. A missing service, an
  empty file, an unqualified image or a changed pull policy is refused.
- Those verified rollback bytes are published as a private staged sibling file
  in the same directory, and that staged file's digest is rechecked immediately
  before every Compose invocation, so `up` and `ps` always consume the bytes
  that were validated.
- Every `up` and `ps` argv passes the rendered compose first, then the
  overlays, then the staged rollback file, with `-p <project>` and
  `up --no-start --no-deps <service>`. Every recorded `image_id` is inspected
  before the first rebuild; a missing local image raises
  `ROLLBACK_IMAGE_MISSING` and starts nothing. After `up --no-start` the
  rebuild resolves exactly one container id for that project, file set and
  service, requires that container's `.Image` to equal the recorded
  `image_id` (`ROLLBACK_IMAGE_DRIFT`), and requires the container's
  environment, command, entrypoint, mounts and network mode to equal the
  freeze-time container's (`ROLLBACK_RUNTIME_DRIFT`). A bare service name is
  never used for inspect or start.
- The recorded `(restart_policy, max_retry_count)` pair is validated for every
  service before any mutation, restored as `--restart=<policy>:<count>` when a
  bound exists, and read back from the container. A missing policy, a negative
  or non-integer count, or a bound on a policy other than `on-failure` is
  refused.
- Both pin forms are published completely before any container is started,
  under an exclusive lock in the authority root. A failed `:current` tag or a
  failed `pinned-images-override.yml` write restores the previous tags and the
  previous `0600` override and starts nothing. Each docker argv is checked
  before it runs; a command that names `:latest`, or a `docker tag` destination
  with no tag, raises `SHARED_LATEST_MUTATION`. Only a literal
  `was_running is True` is started; a non-boolean flag is refused before
  mutation.
- `migrate unfreeze --revoke-receipt` keeps returning
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED` until DL-94.

## Pure Python Ed25519, 600k PBKDF2 and Encrypt-then-MAC framing (DL-110)

- `scripts/deploy_local/py/ed25519_stdlib.py` is a dependency-free RFC 8032
  implementation that passes the section 7.1 test vectors and signs the
  cutover grant receipt on hosts whose `openssl` lacks the `ed25519`
  subcommand. Verification rejects non-canonical points, `S >= L`, and
  small-order public keys or `R` values.
- The grant key manager writes the `0600` Ed25519 private key
  (`cutover-grant-signing.key`) inside the `0700` authority root and prints
  the matching `source_grant_key_sha256` fingerprint.
- The master key derivation is pinned at `600,000` iterations of
  `PBKDF2-HMAC-SHA256` over the 16-byte `master_salt`, split into a 32-byte
  `K_enc` and a 32-byte `K_mac`; any other iteration count is refused.
- `openssl enc -aes-256-cbc -pbkdf2 -iter 1 -md sha256 -pass fd:<r_fd> -S
  <enc_salt_hex>` receives `K_enc.hex().encode("ascii")` as exactly 64
  lowercase hex characters plus one newline through an `os.pipe()` fd kept in
  `pass_fds`: no passphrase and no derived key ever reach `argv`, and `K_mac`
  is never written to that pipe. The fixed `K_enc` vector (`0a00ff` followed
  by 29 `01` bytes) round-trips, and changing its second byte to `02` yields
  a different ciphertext.
- The canonical header JSON (`sort_keys=True`, compact separators,
  `ensure_ascii=False`, excluding `final_snapshot_sha256` and `mac_hex`) is
  length framed: `final_snapshot_sha256 = SHA-256(u32be(len(hdr)) || hdr ||
  master_salt || enc_salt || raw_ciphertext)`.
- `payload_mac = HMAC-SHA256(K_mac, b"mega2-payload-v1\x00" ||
  plaintext_tar_stream)` replaces any plaintext `payload_sha256`; the outer
  `HMAC-SHA256` covers the framed header, salts, `raw_ciphertext` and the
  snapshot digest, so a wrong passphrase is refused before decryption and a
  single-byte tamper is rejected deterministically. A truncated `mac_hex`
  is refused with `BUNDLE_MAC_MISMATCH` before decryption.
- `deploy-local.sh migrate export` keeps returning
  `MIGRATE_EXPORT_NOT_YET_ENABLED` in this card.

## Five-state drop-in removal under the host lock (DL-147)

- `revoke_cold_fencing_restore` advances `migrated-out -> revoke_unfreezing`,
  then removes the cold-start read-only drop-in recorded in
  `pre_freeze_state.json`. Removal is refused unless that advance is durable
  and `consumed_revoke_commit` is present. The source `generation` increases
  once. The target stays `REVOKED`.
- Under the host lock the removal walks `frozen -> unlinking -> unlinked ->
  dir_synced -> reloaded`. `unlinking` is persisted before the unlink.
  `unlinked`, `dir_synced` and `reloaded` are persisted after the unlink, the
  directory sync and the reload. The returned phase list is the sequence
  actually written, including a resumed suffix.
- An existing drop-in is deleted only when `frozen_unit_sha256` is present and
  still matches. A missing digest or a changed file raises
  `UNIT_DROPIN_CONFLICT` and leaves the file in place. A failed or empty
  `systemctl show` leaves the phase at `dir_synced`. After `reloaded`, a
  reappeared drop-in is refused and is not deleted.
- `migrate unfreeze --revoke-receipt` stayed closed on this card and is opened
  by DL-94.

## Revoke unfreeze roll-forward and CLI unlock (DL-94)

- A `revoke_unfreezing` resume requires the supplied receipt to equal
  `consumed_revoke_commit`. A different receipt raises
  `REVOKE_RECEIPT_MISMATCH` or `AUTHORITY_STATE_BLOCKED` and leaves the
  manifest unchanged. The source `generation` is not incremented again.
- Recovery holds `revoke-unfreeze.lock` and binds the caller transaction to
  `revoke_unfreezing.tx_id`, `freeze_intent.tx_id` and the freeze document
  before any restore. A crash after the reverse rename treats a missing
  frozen path whose original path still carries the freeze-time owner
  markers as already restored.
- External PostgreSQL preimage return and the fixed-image rebuild are
  verified before any fence file is removed. After a successful resume, the
  unreturned preimage count plus the unfinished rebuild count is 0. A `NULL`
  `datacl` is the default PUBLIC ACL, and ACL order is ignored.
- Cleanup writes `revoke-cleanup-<tx_id>.json` first, then removes rollback
  tags, `rollback-compose-<tx_id>.yml` and `pre_freeze_state.json`. An
  already absent tag is success. A crash during cleanup resumes from that
  journal. After completion, the `pre_freeze_state.json` residue count plus
  the `rollback-compose` residue count is 0, and the source manifest returns
  to a clean active writable state with no second `generation` bump.
- `migrate unfreeze --revoke-receipt` is open. A missing receipt returns
  `REVOKE_RECEIPT_REQUIRED`. An unreadable receipt returns
  `REVOKE_RECEIPT_INVALID`. The opened entry wires the host, Docker and
  PostgreSQL drivers and no longer answers
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`.

#### `migrate import --intent=drill`: authenticated unpack and the rebind fence (DL-34)

A drill archive is an encrypt-then-MAC envelope. `seal_bundle()` derives `k_enc`/`k_mac` with PBKDF2-HMAC-SHA256 and encrypts the payload with the pinned OpenSSL AES-256-CBC stream. `open_bundle()` recomputes the framed snapshot, checks the outer `HMAC-SHA256` (`BUNDLE_MAC_MISMATCH`), decrypts and re-checks `payload_mac` (`BUNDLE_PAYLOAD_MAC_MISMATCH`). A non-`drill` bundle is `DRILL_ARCHIVE_REQUIRED`. The producer packages the authenticated payload as a tar that really carries `pg-physical-identity.json`, and the header's `physical_identity_member` marker is covered by the same MAC; an unauthenticated sibling file is not proof of identity.

The unpack target is an exclusively reserved `0700` workspace `mega2-drill-workspace-<run_id>` with a filename-safe run id. The reservation is a single exclusive `mkdir`: an existing workspace is `DRILL_WORKSPACE_COLLISION`, and a competing reservation that loses at `mkdir` never removes the winner's directory. Tar validation refuses absolute paths, `..` walks, links, devices, unsupported types, duplicate canonical destinations (`payload/a` against `payload/./a`, and case-folded spellings that collide on a case-insensitive filesystem) and file/directory ancestor conflicts, all before the first write; extraction then runs member by member, so a failure after one successful write still wipes the attempt's workspace before the error escapes. HMAC mismatch, unsafe tar members (`ARCHIVE_TAR_UNSAFE`), extraction errors and every other unsuccessful unpack wipe that workspace.

A malformed envelope (a JSON array, a missing header object, a non-hex `raw_ciphertext`) is validated once and refused as `DRILL_ARCHIVE_REQUIRED` before authentication; `drill_import_command` prints the structured error and exits 2. `KeyboardInterrupt` and every other non-`Exception` signal wipe the workspace and re-raise unchanged. The read-only authority inspection uses `inspect_local_write_authority(manifest, "migrate_import_drill", read_only=True)` in every supported state root, including `$XDG_CONFIG_HOME/mega2/secrets`; one refusing root refuses the whole import, and an import with no state root at all is refused with `DRILL_AUTHORITY_ROOT_REQUIRED`. The operation matrix is the single state decision, so a frozen state returns `AUTHORITY_STATE_BLOCKED`.

An archive with `pg-physical-identity.json` requires `DEP-DL-07` support and otherwise refuses with `MEGA2_IDENTITY_REBIND_UNSUPPORTED` before a single byte is written: the gate reads the authenticated header marker and the authenticated tar member names, not the extraction result. The `--target-server-address` rebind check needs a wired docker driver (`DRILL_REBIND_DRIVER_REQUIRED`), an immutable image reference (`DRILL_IMAGE_PIN_REQUIRED`; `@sha256:<64 hex>` or a 64-hex image id, so the mutable `mega2:verify-clone` default is refused), `--pull never` (`DRILL_PULL_POLICY_REQUIRED`) and the authenticated archive identity (`DRILL_REBIND_IDENTITY_REQUIRED`). It then runs `docker run --rm --pull never --network none --entrypoint mega2 <pinned image> service rebind-storage-identity --target-server-address ... --expected-identity-json ...`. Only the `DEP-DL-07` refusal codes `22` and `23` report `DRILL_TARGET_REBIND_REFUSED`; `rc 0` reports `DRILL_TARGET_REBIND_UNEXPECTED` (real acceptance is `DEFER-DL-04`) and every other outcome reports `DRILL_REBIND_VERIFICATION_UNAVAILABLE`. The workspace is wiped on every outcome. The `verify-clone` must have an explicit internal-only network, no published port, no `network_mode`, `MEGA2_OUTBOX_DISABLED=1` and `MEGA2_VERIFY_CLONE=1`; `MEGA2_OUTBOX_DISABLED` is a marker only, because `mega2` starts its outbox worker unconditionally, so the internal-only network is the real isolation. The public CLI remains `MIGRATE_DRILL_NOT_YET_ENABLED`, and a pathless `migrate import --intent=drill` answers the closed gate first; `DRILL_ARCHIVE_REQUIRED` for a missing path is only reachable once `DL-95` opens the entry.

## revoke_unfreezing crash roll-forward and the opened --revoke-receipt CLI (DL-94)

- Re-entering `migrate unfreeze --revoke-receipt {file}` while the manifest is
  already in `revoke_unfreezing` calls
  `inspect_local_write_authority(manifest, "migrate_unfreeze_revoke",
  read_only=True)` and requires `consumed_revoke_commit ==
  supplied_revoke_commit`; a different receipt is refused fail-closed
  (`AUTHORITY_STATE_BLOCKED` / `REVOKE_RECEIPT_MISMATCH`) and the manifest stays
  byte-for-byte unchanged.
- The roll-forward never bumps the source `generation` a second time, returns
  every external PG preimage and completes the fixed `.Image` rebuild so both
  residue counters reach zero, then clears `pre_freeze_state.json` and
  `rollback-compose-<tx_id>.yml` (both residue counters zero) and restores the
  manifest to the clean active writable state (`active_grant`,
  `freeze_intent`, `revoke_unfreezing` and `challenge_state` fences all zero).
- A missing or unreadable receipt is refused with `REVOKE_RECEIPT_REQUIRED`.
- This card opens `deploy-local.sh migrate unfreeze --revoke-receipt {file}`;
  `authorize-cutover` and `export --intent=cutover` keep returning
  `MIGRATE_CUTOVER_NOT_YET_ENABLED` and `import --intent=drill` keeps returning
  `MIGRATE_DRILL_NOT_YET_ENABLED`.

#### Drill restore provenance, the writable payload, the silent outbox and the closed cutover CLIs (DL-149)

A drill archive is still the DL-34 encrypt-then-MAC envelope: PBKDF2-HMAC-SHA256 master keys, the pinned OpenSSL AES-256-CBC stream, `payload_mac` and the outer HMAC. Only a `DL-114` `bundle_kind="drill"` archive is consumed; a missing path, unreadable file or foreign kind stays `DRILL_ARCHIVE_REQUIRED`. The HMAC-bound `physical_identity_member` marker and any `pg-physical-identity.json` member require `DEP-DL-07`. Without support the import refuses `MEGA2_IDENTITY_REBIND_UNSUPPORTED`. The pinned image is still asked through `rebind-storage-identity`; an unauthenticated sibling file next to the archive is not proof of identity.

The live manifest is resolved from the same authority roots as DL-34, including `$XDG_CONFIG_HOME/mega2/secrets`. Authority and `generation` are read from that snapshot before any workspace or restore write. A live generation that disagrees with the archive, or a driver expectation that disagrees with the live generation, is `ARCHIVE_GENERATION_MISMATCH` and writes zero bytes. With no live manifest the driver must supply a generation, otherwise `ARCHIVE_GENERATION_REQUIRED`. Authentication and the generation comparison happen before `mega2-drill-workspace-<run_id>` is created.

`restore_drill_workspace()` exclusively creates a fresh destination. An existing tree is refused with `DRILL_RESTORE_DESTINATION_EXISTS` and is never deleted, including when this attempt loses the creation race. The helper owns cleanup of a tree it created; a later failure wipes only that owned tree. Every `.mega2-authority.json` member lands only as `provenance/source-authority-anchor.json`, and every `pg-physical-identity.json` member lands only under `provenance/`. The restored `/var/lib/mega2` keeps the archived POSIX modes and adds only the owner-write bit, including directory modes preserved from the archive metadata after children are copied. A missing payload root is `DRILL_PAYLOAD_REQUIRED`.

The isolated `verify-clone` mounts only that restored `payload_root` at `/var/lib/mega2`, so provenance stays outside the clone. `start_verify_clone_outbox_worker()` starts a real `outbox_worker` bound to the same `pg` driver and payload. The proof requires a nonempty `cl_webhook_outbox` sentinel, an observed cycle, and an unchanged snapshot; the worker is stopped on every exit, including invalid startup evidence. `pg` is required before any restore write.

`migrate import --intent=drill` keeps answering `MIGRATE_DRILL_NOT_YET_ENABLED`. `migrate import --intent=cutover`, `migrate authorize-cutover` and `migrate cutover` answer `MIGRATE_CUTOVER_NOT_YET_ENABLED`. `migrate prepare-target` answers `MIGRATE_TARGET_NOT_YET_ENABLED` and `migrate revoke-cutover` answers `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED`. `migrate unfreeze --revoke-receipt` stays open.

#### `migrate import --intent=drill`: authenticated unpack, `DRILL_ARCHIVE_REQUIRED`, `DEP-DL-07` and the isolated `verify-clone` (DL-34)

**Authenticated, length-framed unpack.** A drill archive is an encrypt-then-MAC envelope: `seal_bundle()` derives `k_enc`/`k_mac` with PBKDF2-HMAC-SHA256, encrypts the tar payload with an HMAC-SHA256 counter-mode keystream, stores `payload_mac = HMAC-SHA256(K_mac, b"mega2-payload-v1\x00" || plaintext)` inside the header, and binds the canonical header, both salts and the ciphertext through a length-framed `u32be(len)` `final_snapshot_sha256` plus the outer `HMAC-SHA256` (`mac_hex`). `open_bundle()` recomputes the snapshot first, then the outer MAC (`BUNDLE_MAC_MISMATCH`), then decrypts and re-checks `payload_mac` (`BUNDLE_PAYLOAD_MAC_MISMATCH`). The unpack target is a `0700` workspace `mega2-drill-workspace-<run_id>`; every refusal — HMAC mismatch, `payload_mac` mismatch, an unsafe tar member (`ARCHIVE_TAR_UNSAFE`: absolute path, `..` walk, link or device node) or a foreign `bundle_kind` — wipes that workspace before the error leaves the function, so no plaintext survives a rejected archive.

**Only a `DL-114` `bundle_kind="drill"` archive is consumed.** `open_drill_archive()` refuses a missing or unreadable archive, a foreign `bundle_kind` and a pathless `--intent=drill` import with `DRILL_ARCHIVE_REQUIRED`; a pathless `--intent=cutover` import keeps the closed `MIGRATE_CUTOVER_NOT_YET_ENABLED` gate. A cross-generation archive whose `source_generation` no longer matches the expected generation refuses with `ARCHIVE_GENERATION_MISMATCH` (delivered by `DL-149`). A workspace wipe that cannot finish answers `DRILL_WORKSPACE_WIPE_FAILED`.

**Frozen master state blocks the drill.** `run_drill_import()` resolves the live `deployment-manifest.json` and `migrate_import_drill_authority()` calls `inspect_local_write_authority(manifest, "migrate_import_drill", read_only=True)`, additionally requiring `challenge_state` to be `clean` (any `cutover-frozen`, `migrated-out`, `PENDING`, `committing`, `COMMITTED` or `REVOKED` answers `AUTHORITY_STATE_BLOCKED`). `register_manifest_ops()` confirms `migrate_import_drill` is already indexed on `OP_MATRIX` until `DL-75` owns `manifest.py`.

**`DEP-DL-07` before anything starts.** A drill archive that carries `pg-physical-identity.json` refuses with `MEGA2_IDENTITY_REBIND_UNSUPPORTED` unless the rebind support flag is on, wipes the unpacked workspace, and a physically bound archive also refuses a `--target-server-address` rebind even with a pinned image pulled `--pull never` (`DRILL_TARGET_REBIND_REFUSED`; a non-`never` pull policy is refused earlier as `DRILL_PULL_POLICY_REQUIRED`). The real positive rebind path stays under `DEFER-DL-04`.

**Isolated `verify-clone`.** `verify_clone_compose()` builds the `<project>-verify-clone` service on the internal-only `verify-clone-internal` network (`internal: true`, no published port) with `MEGA2_OUTBOX_DISABLED=1`, and `verify_clone_is_isolated()` refuses a compose that publishes a port or attaches a service to an unknown network. In DL-34 the public `migrate import --intent=drill` entry stayed closed (`MIGRATE_DRILL_NOT_YET_ENABLED`). DL-95 opens that entry and `migrate drill-cleanup`; `migrate export`, `migrate unfreeze` and `migrate unfreeze --revoke-receipt` keep their existing gate codes.

#### Drill ledgers, concurrent cleanup and the opened drill CLI (DL-95)

`--print-config` publishes `paths.drill_runs_dir` (default `<project_dir>/drill-runs`). Before any asset is created, `start_drill_run()` atomically writes `drill-runs/<run_id>.json` as `0600` with `status="planned"` and parent-directory `fsync`. The planned record already contains the workspace, restore root, and a temporary work root when one was allocated. An interrupt therefore cannot orphan unrecorded plaintext; cleanup uses those exact paths.

`migrate drill-cleanup` resolves the current boot id by default, skips a live `flock` holder, and holds each row's exclusive lock while reading and deleting it. Stale rows are removed idempotently. Assets outside the recorded run root are retained with an ownership error rather than deleted, and one malformed ledger does not stop other rows. Unsupported positionals and `--dry-run` are refused instead of deleting data.

`--drill-policy destroy` removes assets and the ledger; `retain` keeps them for cleanup. `migrate import --intent=drill` accepts `--passphrase-file` or `--passphrase-fd`, and a missing path still returns `DRILL_ARCHIVE_REQUIRED` without `MIGRATE_DRILL_NOT_YET_ENABLED`. The drill import and drill-cleanup entries are open in this card.

#### Cross-platform Compose topology, same-index architecture remap, the intranet drill and the target CA continuation (DL-53)

**The rewrite converts the shipped Compose files, service by service.** `rewrite_compose_topology()` works on the real `linux-megaui-compose.yml`, `linux-storage-only-compose.yml`, `macos-orbstack-megaui-compose.yml` and `macos-orbstack-storage-only-compose.yml`. `network_mode`, the published port and the listen bind move together: `mega2`, `megaui-next` and `megaui-collab` run on the host network on Linux Docker (`command --host 127.0.0.1 -p <port>`, `HOSTNAME=127.0.0.1`, `MEGA_COLLAB_BIND=127.0.0.1`, no `ports:`) and on the Compose bridge on macOS OrbStack (`--host 0.0.0.0`, `HOSTNAME=0.0.0.0`, `MEGA_COLLAB_BIND=0.0.0.0`, `ports: 127.0.0.1:<port>:<port>`). An in-container healthcheck follows its service's listen port.

**Internal RustFS endpoints follow the consumer's network mode.** A consumer on the Compose bridge keeps `http://rustfs:9000`; a consumer that runs on the host network reaches the published `http://127.0.0.1:29000` instead, because a host-network container has no Compose service DNS. The public endpoint is `http://127.0.0.1:29000` on Linux Docker and `http://{project}-rustfs.orb.local:9000` on OrbStack, `mega2` gains `MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL` on OrbStack when the source file had none, and UI bucket paths such as `/mega2` are preserved. Every server-to-server reference (`MEGA_DATABASE__DB_URL`, `MEGA_REDIS__URL`, `DATABASE_URL`, `DATABASE_ADMIN_URL`, `MEGA_OAUTH__WEBSITE_API_BASE_URL`, `MEGA2_PUBLIC_BASE_URL`, `MEGA_COLLAB_INTERNAL_URL`) is rewritten to the endpoint that consumer can actually reach: `127.0.0.1:<host port>` for a host-network consumer, `<service>:<container port>` for a bridge consumer. A Linux move therefore publishes `postgres` (`127.0.0.1:15433:5432`) and `redis` (`127.0.0.1:16380:6379`) for the host-network consumers, and a host-network consumer that cannot reach a peer refuses `NETWORK_MODE_UNSUPPORTED` instead of leaving a broken reference behind.

**The RustFS publication and the topology record follow the target.** On OrbStack the `rustfs` service gains `container_name: <project>-rustfs` and loses `ports:`; on Linux Docker it loses `container_name` and publishes `127.0.0.1:29000:9000`. `x-rustfs-topology` records the target platform, project, internal, host and public endpoints. A compose that records a different source platform refuses `PLATFORM_MISMATCH`, and a compose with no shipped RustFS endpoint field refuses `RUSTFS_INTERNAL_ENDPOINT`. `internal_endpoint_preserved(before, after)` recomputes the required endpoint from each service's own `network_mode` in `after` (never from the constant the rewrite just wrote), refuses a host-network service that claims `http://rustfs:9000`, and refuses a rewrite that dropped an internal endpoint `before` carried.

**The drill export records the evidence the import needs.** `migrate export --intent=drill` writes `source_platform`, `target_arch` and `project` into the sealed header, and copies the OCI index (`index_document`, `index_digest`, `recorded_index_digest`), the `compose` and the `image` when the caller supplies them. Only authenticated bytes of the recorded immutable index are resolved: `resolve_index_platform()` verifies `sha256(raw_index_bytes)` against the recorded digest (`MANIFEST_INDEX_MISMATCH`), selects a descriptor whose platform says Linux and the requested architecture (`x86_64`/`aarch64` are normalised), and refuses a missing child with `MANIFEST_PLATFORM_MISSING` before restore or clone work. The archive's recorded `target_arch` never overrides this host's architecture: it is kept as `archive_target_arch`, so a disagreeing pair counts as a cross-platform move. A cross-platform move with no index document refuses `MANIFEST_INDEX_MISMATCH`, and so does an archive that records an index digest but ships no index document, unless the operator passes an explicit map. `migrate import --intent=drill ... --map-image [registry[:port]/]<repo>@sha256:<64 hex>` (space or `=` form) is that explicit fallback: it is validated component by component, always applied and reported (`platform.source == "map-image"` with the offered `index_child_digest`), and a tag, an empty repository component, an invalid registry or a trailing newline refuse `MAP_IMAGE_INVALID`. The drill import and drill-cleanup entries stay open as DL-95 left them; the DL-149 restore, generation, outbox and ownership guards stay in force, and this card adds no cutover entry.

**The intranet drill completes from the real CLI.** With a header `intranet: true`, `migrate import --intent=drill` routes to `run_intranet_drill()`: one prepared and rewritten configuration drives the isolation probe, the returned `intranet.compose` and the clone that starts the real `outbox_worker`. `intranet_probe()` runs the prepared image on the clone's own `internal: true` network and requires a reachable in-subnet RustFS peer and an unreachable public internet; probe observations that are not exactly `public is False` and `internal is True` refuse `DRILL_NETWORK_NOT_ISOLATED`, and a drill with no probe and no runtime refuses `DRILL_NETWORK_PROBE_REQUIRED`. The clone carries `MEGA2_OFFLINE=1`, the rewritten endpoints and the restored `/var/lib/mega2`, requires the nonempty `cl_webhook_outbox` sentinel and at least one worker cycle, and stops the worker on every path.

**Target `external` private CA continuation and a recoverable 397-day leaf.** `verify_target_external_ca()` requires a `0700` CA directory whose `0600` `ca/key.pem` pairs with `ca/ca.crt` (`TLS_CA_KEY_MISMATCH`), a valid `CA:TRUE` certificate, no second private key (`TLS_CA_KEY_CONFLICT`) and at least 398 days of remaining CA validity (`TLS_CA_RENEWAL_BLOCKED` with the structured `TLS_CA_EXPIRY_WARNING`); the pairing is verified before any leaf byte is written. `dl_target_leaf_cert issue-target-leaf --ca-dir <ca> --out-dir <leaf> --bind <ip> [--dns <hostname>] [--days <n>]` then issues a leaf capped at 397 days (`TARGET_LEAF_DAYS`); a `--days` above the cap or a non-positive lifetime refuses `TLS_ARGUMENT_INVALID`. DNS input is one hostname, never a SAN list. The operation locks the output generation, rejects CA/output aliases and unowned files, verifies the staged pair, and publishes through a journaled generation swap: the previous `server.crt`/`key.pem` stay live until the parent-directory `fsync` commits, a failed `fsync` restores them, and a crash between the two renames is settled by `_reconcile_target_leaf_swap()` on the next run. The CA renewal threshold and the public trust-root switch remain with `DL-150`; `migrate prepare-target` stays owned by `DL-112`, and `migrate revoke-cutover` and `migrate cutover` stay owned by `DL-154`.

#### The `drill-runs` ledger, `flock` keep-alive `drill-cleanup`, `--drill-policy` and the opened drill CLI (DL-95)

**A `0600` ledger before any asset exists.** `drill_runs_dir(config)` resolves `--print-config` `paths.drill_runs_dir`, or `<paths.project_dir>/drill-runs` when that key is absent; an empty path refuses `DRILL_RUNS_DIR_REQUIRED`. `start_drill_run()` takes the exclusive `flock` first so a concurrent session cannot overwrite the ledger, then `plan_drill_run()` writes `drill-runs/<run_id>.json` through a staged `0600` temp file, an `fsync` of the file, `os.replace` and a parent-directory `fsync`. The record is registered with `status: "planned"`, `owner_pid`, `boot_id`, `policy` and an empty `assets` list before the drill creates anything, then flipped to `active`. A second session on the same ledger refuses `DRILL_RUN_LOCKED`. An unsafe `run_id` refuses `DRILL_RUN_ID_INVALID` before any write. A missing archive answers `DRILL_ARCHIVE_REQUIRED` before the ledger is created.

**Concurrency-safe `drill-cleanup`.** `migrate drill-cleanup` (optionally `--run-id`) scans the ledgers: while another live session holds the `flock`, the row is reported under `kept_active` and neither the ledger nor its assets are touched; otherwise `drill_run_alive()` re-checks the kernel PID and the `boot_id`, and a stale row is cleared together with every recorded asset and the lock file. Asset removal surfaces `PermissionError` as `DRILL_ASSET_REMOVE_FAILED`. A second run reports `scanned: 0` and `cleaned: []`, so the cleanup is idempotent.

**`--drill-policy destroy|retain`.** `run_drill_import_with_ledger()` plans the ledger, runs the drill, records the workspace and the restore root as assets and settles `finish_drill_run()`: `destroy` wipes the assets, the ledger and the lock file, `retain` keeps the ledger with `status: "done"` and `retained: true` for a later `drill-cleanup`. Any other policy refuses `DRILL_POLICY_INVALID`. A failed drill destroys the ledger assets instead of leaving plaintext behind.

**The drill CLI opens.** `MIGRATE_DRILL_CLI_OPEN` and `MIGRATE_DRILL_CLEANUP_CLI_OPEN` flip to true, so `migrate import --intent=drill` and `migrate drill-cleanup` are dispatched instead of refused: a missing archive path now answers `DRILL_ARCHIVE_REQUIRED` (never `MIGRATE_DRILL_NOT_YET_ENABLED`), and `drill-cleanup` runs against `drivers["runs_root"]` or the `print-config` path.

#### Cross-platform topology, same-index architecture remap, intranet drill and the target CA continuation (DL-53)

**Both directions rewrite the real shipped topology fields.** `rewrite_compose_topology()` updates `MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL`, `MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL`, `S3_ENDPOINT`, and `S3_PUBLIC_URL`. Linux Docker uses `http://127.0.0.1:29000` internally and publicly; macOS OrbStack uses internal `http://rustfs:9000` and public `http://{project}-rustfs.orb.local:9000`. UI bucket paths such as `/mega2` are preserved. The RustFS service gains or loses the `{project}-rustfs` container name and the `127.0.0.1:29000:9000` publication as appropriate, and `x-rustfs-topology` records the result. A missing endpoint or a recorded source-platform mismatch refuses before any drill asset exists.

**Only authenticated bytes of the recorded immutable index are resolved.** `resolve_index_platform()` requires well-formed matching index digests and verifies `sha256(raw_index_bytes)` against the recorded digest before parsing (`MANIFEST_INDEX_MISMATCH`). It selects a descriptor whose platform explicitly says Linux and the requested `amd64` or `arm64` (`x86_64`/`aarch64` are normalised). A missing target child fails with `MANIFEST_PLATFORM_MISSING` before restore or clone work. `migrate import --intent=drill ... --map-image <repo>@sha256:<64 hex>` (space or `=` form) is the explicit fallback; a tag, malformed repository, trailing newline, or other non-pinned reference fails with `MAP_IMAGE_INVALID`. The selected image and rewritten endpoint environment drive the actual `verify-clone`, not just the returned evidence. The ordinary drill CLI reads optional index/topology metadata from the archive header, and `--passphrase-file` accepts the existing `0600` secret-file path.

**Intranet drill on the `internal: true` subnet.** `run_intranet_drill()` requires a probe whose observations are explicitly `public is False` and `internal is True`; missing, truthy-non-boolean, or public-connected results refuse with `DRILL_NETWORK_NOT_ISOLATED` (or `DRILL_NETWORK_PROBE_REQUIRED`). Topology and authenticated index resolution happen before opening the archive. The same generated configuration is used for the drill and returned as `intranet.compose`, with `MEGA2_OFFLINE=1`, no published ports, and the internal-only network. A failed policy or platform check is settled through the drill ledger without retaining a restore.

**Target `external` private CA continuation and recoverable leaf publication.** `verify_target_external_ca()` requires `ca/ca.crt` to pair with the `0600` `ca/key.pem`, a valid `CA:TRUE` certificate, and no second key. `dl_target_leaf_cert issue-target-leaf --ca-dir <ca> --out-dir <leaf> --bind <ip> [--dns <hostname>] [--days <n>]` then issues and verifies the 397-day SAN leaf through the real TLS dispatcher. DNS input is one hostname, never a SAN list. The operation locks the output generation, rejects CA/output aliases, verifies the staged pair, and swaps the directory with rollback; a staging or publication failure preserves the previous `server.crt` and `key.pem`. `certificate_remaining_days()` reports the leaf lifetime. The CA renewal threshold and public trust-root switch are delivered by `DL-150`. `migrate prepare-target` stays owned by `DL-112`, while `migrate revoke-cutover` and `migrate cutover` remain owned by `DL-154`; this card does not open those gates.

#### The 398-day target CA floor, the multi-key conflict and the `ca.crt`-free system trust mode (DL-150)

**Renewal floors the remaining CA lifetime at 398 days.** `issue_target_leaf_cert()` calls `target_ca_preflight()` before the leaf directory is created. That hook first refuses a multi-key conflict, then re-runs the pair check, then measures the CA with `certificate_remaining_days()`. A CA with fewer than `TARGET_CA_MIN_DAYS = 398` days left refuses `TLS_CA_RENEWAL_BLOCKED`, so a 397-day CA writes zero leaf bytes. The returned state still carries `key`, so a CA that clears the floor can sign the 397-day leaf.

**A second private key is a hard conflict.** `target_ca_key_conflicts()` reports every extra private key beside `ca/key.pem`, including a real key stored under an unrelated name such as `backup.pem` or `extra.pem`, a second key block appended inside `key.pem`, and recognized key filenames such as `ca.key` or `server.key`. Detection reads PEM private-key blocks, so a certificate-only `ca.pem` is not treated as a key. A conflict refuses `TLS_CA_KEY_CONFLICT` before any leaf write. `ca/key.pem` itself must still be exact mode `0600`.

**A target that ships its own public certificate verifies through the system trust root.** When the target has no `ca.crt`, `target_external_tls_mode(cert_file=…, key_file=…, bind=…, dns=…)` checks the exact-`0600` key against the certificate, `-checkend 0`, the bound IP SAN and the DNS SAN, then verifies the leaf against the host trust store. A fullchain `server.crt` is split so the leaf is verified and any intermediates are passed with `-untrusted`; the host roots stay authoritative. A certificate the host trust store rejects refuses `TLS_CHAIN_INVALID`. A CA directory that exists without `ca.crt` is a partial private CA and refuses `TLS_CA_INCOMPLETE` instead of falling back. The returned `trust: "system"` mode keeps a private CA `-CAfile` out of the verification.

**`migrate prepare-target` stays closed.** The public entry is refused by `migrate_gate_refusal_code()` with `MIGRATE_TARGET_NOT_YET_ENABLED` while `MIGRATE_TARGET_CLI_OPEN` is false. `prepare_target_preflight()` is an additional helper that also refuses that closed snapshot before any target TLS action; a caller-supplied `gate_open=True` cannot open it. The helper is not what the public CLI consults. `migrate revoke-cutover` and `migrate cutover` stay closed until `DL-112` and `DL-154` respectively. Cross-platform `.orb.local` rewrite, same-index architecture lock and the intranet drill remain the `DL-53` contracts this card continues to rely on.

#### `revoke-cutover` and the `--abandon` / `wipe --confirm-wipe` exit from `REVOKED` (DL-96)

**Only `PENDING` may be revoked.** `revoke_cutover()` calls `inspect_local_write_authority(manifest, "migrate_revoke_cutover", read_only=True)` before the dual locks and again under them. `OP_MATRIX` and `op_state_refusal()` admit that operation only in `PENDING` with no `active_grant`. Any other state, including a durable `REVOKED`, refuses `AUTHORITY_STATE_BLOCKED` and writes zero manifest bytes. A `REVOKED` manifest whose directory sync is still pending refuses `TARGET_REVOKE_INCOMPLETE` and keeps the receipt.

**`REVOKED` is committed with zero generation bump and a source-readable receipt.** Under the locks the target re-derives both commitments from the `0600` `revoke-secret.json`. A secret recorded for another challenge or target refuses `REVOKE_SECRET_MISMATCH`. It then writes `revoke-receipt.json` (`0600`, schema `mega2.revoke-receipt.v1`) containing `target_id`, `target_challenge`, `revoke_secret` and the source commitment `SHA256("revoke:" || target_id || ":" || target_challenge || ":" || revoke_secret)`. The secret stays in that `0600` file and is not printed. `commit_target_revoked()` then writes `challenge_state="REVOKED"` and the `target_revoke` record through `sync_manifest_durable()`. `generation` is copied from disk, so the transition never bumps it. If the commit fails while the manifest is still `PENDING`, the receipt written by that attempt is removed. If `os.replace` already published `REVOKED` and the directory sync then fails, the receipt stays and both exits refuse until durability is reconciled.

**`--abandon` and `wipe --confirm-wipe` are the clean exits from a durable `REVOKED`.** Both enter `exit_revoked()`. That path refuses `revoking`, `revoke_pending`, `revoke_unfreezing`, and any pending directory sync (`TARGET_REVOKE_INCOMPLETE`), refuses every state other than `REVOKED` (`TARGET_NOT_REVOKED`, so `PENDING` and `committing` cannot bypass the revoke), and requires `--confirm-wipe` for `wipe` (`WIPE_CONFIRM_REQUIRED`). Under the locks it reloads the manifest, repeats those checks, and calls `inspect_local_write_authority(..., "wipe", read_only=True)` so a conflicting `active_grant` or an authority-root mismatch refuses before any deletion. `--abandon` then removes the local revoke secret and receipt and commits the clean single-machine state. `wipe --confirm-wipe` also removes every test-stack asset recorded on `target_prepare.assets` or supplied by the caller. The clean commit clears `target_prepare`, `target_revoke`, `source_grant_key_sha256` and `active_grant`, and leaves `generation` unchanged. A permission failure while removing the secret or receipt answers `TARGET_WIPE_PERMISSION_DENIED`; an asset removal failure answers `DRILL_ASSET_REMOVE_FAILED`. `target_revoke_residue_total()` reports zero afterwards. Plain `prepare-target` from `REVOKED` is not a clean exit: it is still closed on the public CLI, and this card does not treat it as `--abandon`.

**The public CLIs stay closed.** `migrate revoke-cutover` keeps answering `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED` and `migrate prepare-target` keeps `MIGRATE_TARGET_NOT_YET_ENABLED`. Both open later, paired, in `DL-112`. `app.py` registers `revoke-cutover --wipe` and `--confirm-wipe` so the closed gate, not an unknown-argument refusal, is what the public entry returns.

#### `revoke_history` keeps the original `challenge` (DL-151)

**Every legal exit appends the receipt-bound challenge.** Before either exit deletes anything, `exit_revoked()` validates `revoke_history`, reads the `0600` receipt, checks its digest against `target_revoke.receipt_sha256`, and requires `target_prepare.challenge` to equal the receipt's `target_challenge`. A missing prepared challenge refuses `REVOKE_HISTORY_MISSING`. A mutated challenge, a digest mismatch, or a malformed history refuses `REVOKE_RECEIPT_MISMATCH` or `REVOKE_HISTORY_INVALID` and leaves the receipt, the secret, the recorded assets and the manifest bytes in place. Only then does `commit_target_clean()` append one `revoke_history` entry (`seq`, `challenge`, `mode`, `revoke_commit`, `at`) in the same durable write that returns the target to `clean`. `prepare-target --abandon` records `mode: "abandon"` and `wipe --confirm-wipe` records `mode: "wipe"`. Earlier entries stay in order; a later exit does not replace them. Both exits remove `revoke-secret.json` and `revoke-receipt.json`, so after the commit `revoke_history` is the surviving copy of the original challenge on the manifest.

**The public CLIs stay closed.** `migrate prepare-target` keeps answering `MIGRATE_TARGET_NOT_YET_ENABLED` and `migrate revoke-cutover` keeps answering `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED` until `DL-112`.

#### Stage 3 committing, one-way unlink and TTL-free re-entry (DL-54)

**Restart resyncs before anything irreversible.** `enter_stage3()` takes the dual authority locks, validates that the manifest and locked authority root are the same target, and validates any surviving secret's target and challenge before resync or deletion. A `committing` or `COMMITTED` schema manifest is reconciled with `sync_manifest_durable(path, None)`, so `authority_tx_id` is not incremented a second time and `generation` is unchanged. Only then is `revoke_secret` unlinked; a missing secret is idempotent.

**PENDING becomes committing before the secret is removed.** The grant TTL and persisted 5-tuple are checked. A legacy manifest is staged with `authority_tx_id + 1`; a schema manifest receives that single increment from `sync_manifest_durable`. Disk confirmation of `committing`, the expected transaction, `generation`, and no pending sync marker precedes the one-way unlink. A matching forward re-entry is TTL-exempt after signature verification; a mismatched binding or secret fails closed without changing either file. Once committed, `revoke_cutover` answers `CUTOVER_COMMITTED`.

**Both writer marker forms recover.** If `os.replace` fails while still `PENDING`, both the legacy post-deploy marker and `.manifest-sync-pending` are cleared, the old manifest and secret remain, and `revoke-cutover` still runs. If `committing` reached disk but directory sync failed, the marker and secret remain until restart resyncs. An orphaned marker left by a hard kill before replace is completed under the dual locks before either Stage 3 or `revoke_cutover` authority inspection; no second transaction is created.

**The cutover CLIs stay closed** until `DL-154`. `migrate authorize-cutover`, `migrate import --intent=cutover`, and `migrate cutover` keep answering `MIGRATE_CUTOVER_NOT_YET_ENABLED`. `DL-98` owns the later `promotable` to `COMMITTED` transition.

#### `REVOKED` durable re-entry, `--reprepare`, the `committing`/`COMMITTED` boundary and the paired target unlock (DL-112)

**The persisted `REVOKED` record is the re-entry criterion.** `revoke_cutover()` first refuses a `committing` or `COMMITTED` target with `CUTOVER_COMMITTED`. A `REVOKED` target re-enters when the directory sync is still pending, the `0600` receipt is missing, or the receipt no longer matches `target_revoke.receipt_sha256`. `reissue_revoke_receipt()` rebuilds the same source-readable receipt from the local secret (`target_id`, `target_challenge`, `revoke_secret` and `SHA256("revoke:" || target_id || ":" || target_challenge || ":" || revoke_secret)`), checks the recorded digest before publication, and clears the sync marker only after the receipt is durable. A foreign receipt refuses `REVOKE_RECEIPT_MISMATCH` and leaves the marker in place, so removing that file and retrying still re-issues. Re-entry does not commit a second time and does not bump `generation`. A durable `REVOKED` target whose receipt already matches answers `AUTHORITY_STATE_BLOCKED` on a second revoke. The secret stays in the `0600` receipt and is not printed.

**`--reprepare` issues a fresh `challenge` and voids the old receipt.** Plain `prepare-target` on `REVOKED` refuses `TARGET_REPREPARE_REQUIRED`. `--reprepare` accepts only a durable `REVOKED` target, checks write authority and residual fences before and inside the locks, and refuses a mismatched `--source-grant-key-sha256` with `SOURCE_GRANT_KEY_MISMATCH`. It stages the next `0600` secret, commits `PENDING` with the new challenge through `sync_manifest_durable()`, records the old `revoke_commit` in `invalidated_receipts`, publishes the new secret, and only then deletes the previous `revoke-receipt.json`. `generation` stays unchanged. A directory-sync failure or crash after the new challenge lands is recovered by retrying `--reprepare`: the committed challenge is kept, the secret is published for that challenge, and the old receipt is voided. An outstanding grant or ticket bound to the previous challenge is inapplicable once that challenge is replaced; the local receipt file is removed, and `invalidated_receipts` records the old commitment. `committing`, `COMMITTED` and an ordinary `PENDING` refuse `--reprepare` with `WRITE_AUTHORITY_FENCED` and write zero bytes. `--dry-run` on the opened prepare or revoke path refuses `DRY_RUN_FORBIDDEN` before any write.

**The paired target CLIs open together.** `MIGRATE_TARGET_CLI_OPEN` and `MIGRATE_REVOKE_CUTOVER_CLI_OPEN` are true in this snapshot. Public dispatch resolves the live manifest under `MEGA2_DEPLOY_DIR/secrets/<project>/` for prepare, `--reprepare`, `--abandon`, `--wipe --confirm-wipe` and `revoke-cutover`. A single live manifest is found even when `MEGA2_PROJECT` is unset; a manifest that exists only under another project refuses `TARGET_PROJECT_MISMATCH` instead of reporting a zero-write preflight. With a valid fingerprint and no target manifest, the public entry prints `PREPARE_TARGET_PREFLIGHT` and exits 0. A missing fingerprint answers `SOURCE_GRANT_KEY_REQUIRED`. A revoke without a target answers `REVOKE_TARGET_REQUIRED`, never `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED`. A live `COMMITTED` target answers `CUTOVER_COMMITTED`. Internal `migrate_import_cutover` still answers `TARGET_REVOKED` while the target challenge is `REVOKED`. `migrate authorize-cutover` and `migrate cutover` keep `MIGRATE_CUTOVER_NOT_YET_ENABLED` until `DL-154`.

#### `--intent=cutover`: three-way pubkey anchor, framed snapshot/MAC recomputation and Ed25519 receipt verification (DL-23)

**`REVOKED` answers `TARGET_REVOKED` before any bundle work.** `cutover_import_authority()` calls `inspect_local_write_authority(manifest, "migrate_import_cutover", read_only=True)`. A revoked target challenge answers the internal `TARGET_REVOKED`. The same read-only inspection still admits the states already listed for `migrate_import_cutover` (`clean`, `active`, `PENDING`, `committing`, `COMMITTED`) and writes zero manifest bytes. A missing target manifest answers `CUTOVER_MANIFEST_REQUIRED`.

**The three-way public-key anchor runs before the signature check.** `authorize_cutover()` writes the production receipt: the 10 signed fields plus `signature_hex`, `source_grant_pubkey_pem`, `source_grant_key_sha256`, `receipt_sha256` and `bundle_kind`. The signature covers `b"mega2-cutover-grant-v1\x00" || canonical(10 fields)`. `prepare_target()` and `--reprepare` persist `source_grant_key_sha256`, `pinned_source_grant_key_sha256` and `target_prepare.source_grant_key_sha256`. `target_grant_pin()` requires the named `pinned_source_grant_key_sha256` (a record without it must be re-prepared) and requires the `source_grant_key_sha256` and `target_prepare.source_grant_key_sha256` copies to equal it. `archive_grant_anchor()` decodes the archive header `source_grant_pubkey_pem` and requires the derived fingerprint to equal the header `source_grant_key_sha256`. `assert_three_way_pubkey_anchor()` then requires the receipt PEM fingerprint, the target pin and the archive fingerprint to be the same value. A missing archive key, a missing pin, or the first divergence answers `PUBKEY_ANCHOR_MISMATCH`. `run_cutover_import()` performs this anchor check before `verify_cutover_grant()`, so a swapped key is refused even when the signature is also broken.

**Length-framed snapshot and streaming `payload_mac` recomputation.** `stream_decrypt_with_payload_mac()` recomputes `final_snapshot_sha256` as `SHA-256(u32be(len(hdr)) || canonical_header || master_salt || enc_salt || raw_ciphertext)` and refuses `BUNDLE_SNAPSHOT_MISMATCH` when the stored digest differs. It then recomputes the outer `HMAC-SHA256` and refuses `BUNDLE_MAC_MISMATCH` without trusting the stored MAC. A `drill` bundle answers `CUTOVER_BUNDLE_REQUIRED`. `openssl_decrypt_updating()` reads the decrypt pipe in `CUTOVER_PAYLOAD_CHUNK` pieces and updates both the payload `HMAC-SHA256` and the payload SHA-256 as each piece arrives; only after openssl exits 0 is the MAC compared with the header `payload_mac` (`BUNDLE_PAYLOAD_MAC_MISMATCH`). A bundle whose ciphertext was replaced by another payload sealed under the same key and passphrase is refused at that signature-bound boundary. The signed grant `final_snapshot_sha256` must also equal the recomputed snapshot (`GRANT_CROSS_FIELD_MISMATCH`). `cutover_preflight_digest()` frames the bundle kind, the recomputed snapshot and the payload SHA-256; a supplied digest that does not match answers `CUTOVER_PREFLIGHT_MISMATCH` before any write, leaving the manifest and any `promotable` binding byte-identical. The authority decision and the pin are taken from one manifest snapshot. `_reload_cutover_snapshot()` then re-reads the manifest and compares every decision input against that one snapshot: `challenge_state`, `generation`, `active_grant`, both persisted pins, the whole `target_prepare` record and the whole `cutover_binding` record. After the archive read, a target that has become `REVOKED` answers `TARGET_REVOKED`, and any moved decision input (including only the binding or only one pin) answers `GRANT_CROSS_FIELD_MISMATCH` and writes nothing further. The final authority inspection is repeated before any binding is persisted.

**Offline `ed25519_stdlib` verification of the 10 fields with the TTL bound.** `verify_cutover_grant()` accepts the DL-36 receipt shape, refuses a receipt with a missing field (`GRANT_FIELDS_INCOMPLETE`), an unknown extra field or `expires_at_utc` not later than `issued_at_utc` (`GRANT_FIELDS_INVALID`), a key or signature of the wrong length, or a signature that does not verify (`GRANT_SIGNATURE_INVALID`), using the RFC 8032 implementation in `ed25519_stdlib.py`. The TTL uses `issued_at_utc` and `expires_at_utc`: an expired receipt answers `GRANT_EXPIRED`, and a receipt presented before `issued_at_utc` answers `GRANT_NOT_YET_VALID`. In `PENDING`, an overdue ticket therefore answers `GRANT_EXPIRED` and writes nothing. `revoke_commit_for()` and `prepare_target()` return the single documented commitment `SHA256("revoke:" || target_id || ":" || target_challenge || ":" || revoke_secret)`, the same derivation `derive_revoke_commit()` applies in the source `verify_revoke_receipt()`, so one grant passes both the import and the source `--revoke-receipt` check. `local_cross_end_record()` builds the comparison record from the archive header (`source_deployment_id`, `source_generation`, `final_snapshot_sha256`), `target_prepare` (`target_id`, `target_challenge`) and the local `revoke-secret.json` commitment (`revoke_commit`). `grant_tx_id` comes from a stored binding when one exists, otherwise from the verified receipt. A caller-supplied record cannot replace that local record. `assert_cross_end_fields_match()` compares the 7 cross-end fields and answers `GRANT_CROSS_FIELD_MISMATCH` naming the field.

**The cutover CLIs stay closed.** `migrate import --intent=cutover` and `migrate authorize-cutover` keep answering `MIGRATE_CUTOVER_NOT_YET_ENABLED` until `DL-154`. The internal verifier is wired as the `migrate import cutover` dispatch target, and the closed gate still runs first. `migrate prepare-target` and `migrate revoke-cutover` remain open from `DL-112`.

#### First-acceptance 5-tuple binding, `DEP-DL-07` rebind and the promotable mount (DL-97)

**The first acceptance persists the 5-tuple.** `accept_cutover_binding()` takes the same dual locks as prepare and revoke, reloads the manifest under those locks, requires the persisted source-grant pin through `target_grant_pin()`, passes the manifest copy of the pin to `assert_three_way_pubkey_anchor()`, verifies the signed grant against the prepared `target_id` and challenge, then writes `cutover_binding` through `sync_manifest_durable()` with `grant_tx_id`, `issued_at_utc`, `expires_at_utc`, `receipt_sha256` and `promotable_id`. `generation` stays unchanged and the manifest remains `0600`. A second acceptance of the same tuple is a re-entry that writes nothing, compares the reloaded tuple again, and acknowledges only after the pending marker is gone. Any one field that differs answers `GRANT_CONFLICT` and leaves the manifest bytes unchanged; through `run_cutover_import()` a conflicting `grant_tx_id` answers `GRANT_CONFLICT` before the generic cross-end mismatch. Only an absent or explicitly `null` `cutover_binding` permits a first acceptance: an empty object or a non-object is `MANIFEST_CORRUPT` at manifest validation, and any non-null record that is not the complete five-field tuple — an older smaller shape, a record with an emptied field, or one that bypassed a load — answers `CUTOVER_BINDING_MALFORMED`, rewrites no bytes, and can never be replaced as if it were a first acceptance. A `REVOKED` target answers `TARGET_REVOKED` before the binding is written. A busy lock answers `TARGET_LOCKS_BUSY`, an unpinned or diverging manifest answers `PUBKEY_ANCHOR_MISMATCH`, and an expired or forged grant answers `GRANT_EXPIRED` or `GRANT_SIGNATURE_INVALID`. `--reprepare` retires the previous `cutover_binding` into `cutover_binding_history` in the same durable write that stores the new challenge, and a grant that still carries the old challenge answers `GRANT_CROSS_FIELD_MISMATCH`. The two `REVOKED -> clean` exits retire it the same way, through the shared `retire_cutover_binding()`: `--abandon` and `wipe --confirm-wipe` clear the live slot and append the old tuple to `cutover_binding_history` in that one durable write, so a fresh `prepare-target` plus the first acceptance of the next grant (`grant-0002`) succeeds instead of being judged against the revoked challenge's tuple. A directory-sync failure — or a raw `OSError` from the first publication — answers `MANIFEST_SYNC_PENDING` instead of escaping as a traceback, for a legacy fixture manifest and for a current `schema_version` manifest alike (the manifest layer's `MANIFEST_DIR_SYNC_PENDING` is normalized at this binding boundary); the marker stays until reconciliation succeeds, and re-entry maps the same failure and recovers only after that marker is gone. `acquire_dual_locks()` unwinds every descriptor it already opened when the second lock cannot be opened or taken (`TARGET_LOCK_UNAVAILABLE`, `TARGET_LOCKS_BUSY`), so a refused acceptance never leaves `authority.lock` held by the current process and a retry in the same process succeeds. When the caller supplies `promotable_id`, `run_cutover_import()` performs this binding only after the DL-23 preflight succeeds, and it forwards the driver `authority_root` so the binding takes the same `authority.lock` and manifest lock as prepare and revoke even when the manifest and the authority directory are different directories.

**`DEP-DL-07` runs before verify-clone.** An archive that contains `pg-physical-identity.json` and has no rebind support raises `MEGA2_IDENTITY_REBIND_UNSUPPORTED` before any verify-clone event. The member list is materialised once, so a one-shot iterator cannot hide the identity file. The stub records `primitive=rebind-storage-identity`, which names the `DEP-DL-07` primitive still to be delivered: it is not an existing `mega2` command, and `real_positive=false` (the live positive case remains `DEFER-DL-04`). When support is present, `gc06_rebind_stub()` records the `--target-server-address` check (`stub=GC-06`) before the isolated clone and its `DL-152` liveness events. A physically bound archive with no address answers `TARGET_SERVER_ADDRESS_REQUIRED` and records no verify-clone event. This card's `begin_cutover_verify_clone()` builds the Stage 1 compose dictionary; it does not start a container. The clone compose keeps `internal: true`, publishes no port, and sets `MEGA2_OUTBOX_DISABLED=1`. That environment entry is a deployment hint only: `mega2` has no outbox-disable gate, so it is not the outbox proof. The internal network name is `cutover-<verify_clone_id>`, and a caller-supplied `verify_clone_id` must be one canonical Compose-safe token (`[a-z0-9][a-z0-9_-]{0,62}`, lowercase only because `cutover-<id>` is the Compose project name) or answer `VERIFY_CLONE_ID_INVALID`. The derivation is an identity on a valid id, so two different ids can no longer collapse onto one subnet (`verify.a` is refused instead of both it and `verify-a` answering `cutover-verify-a`), and Stage 1 and Stage 2 still reuse the exact same key.

**Promotable load is writable and provenance-isolated.** Business files land on a writable `/var/lib/mega2` (`0755` directories, `0644` files). The source `.mega2-authority.json` is copied only to `provenance/source-authority-anchor.json`. The load refuses overlapping source and target roots — including a target nested inside the source and a source nested inside the target (`PROMOTABLE_ROOTS_OVERLAP`) — and it refuses an existing destination without deleting it. Files are staged in an exclusively reserved `0700` directory in the target's parent (`tempfile.mkdtemp`), so another attempt's staging tree is never reused or removed, and cleanup begins only after this attempt owns its directory; a staging refusal answers `PROMOTABLE_STAGE_FAILED`. Publication is an atomic no-replace rename (`renamex_np(..., RENAME_EXCL)` on macOS, `renameat2(..., RENAME_NOREPLACE)` on Linux), so a pre-existing or concurrently created destination — even an empty directory — answers `PROMOTABLE_TARGET_EXISTS` and is left untouched; a host whose libc/filesystem offers neither fails closed with `PROMOTABLE_PUBLISH_UNSUPPORTED` instead of exposing an empty destination or renaming over a competing directory. A source symlink answers `PROMOTABLE_SYMLINK` and a second source anchor answers `PROVENANCE_ANCHOR_DUPLICATE`. A missing anchor answers `PROVENANCE_ANCHOR_REQUIRED` and leaves no destination. The load leaves `outbox_started` false. `assert_promotable_outbox_disabled()` reads `cl_webhook_outbox` with the real sentinel `SELECT` and judges the rows against the real `CHECK (state IN ('pending', 'leased', 'delivered', 'dead_letter'))` states: unchanged `pending`, `delivered` and `dead_letter` rows — including retried history with `attempt_count > 0` — are legitimate restored data, while an active lease (`state = 'leased'` or a non-null `lease_owner`) and a state outside that constraint answer `PROMOTABLE_OUTBOX_FORBIDDEN`. The load's own proof is the before/after sentinel digest over every row, which catches an epoch progression (`pending` `lease_epoch` 0 → 1) that no single snapshot can see; a missing snapshot or a changed sentinel answers `PROMOTABLE_OUTBOX_FORBIDDEN`. The before/after proof runs before the staged directory is published, so a failed proof leaves no destination and a retry never sees a half-published target. Stage 1 and Stage 2 reuse one `verify_clone_id` and one derived internal subnet. The `DL-152` liveness and lease-across-destroy helpers (`run_cutover_liveness()`, `prove_lease_across_destroy()`) are already landed and keep `outbox == 0` change across destroy; this card neither starts the clone nor runs a live lease comparison, and never assumes `ssl_reject_handshake`.

**The cutover CLIs stay closed.** `export --intent=cutover` with a bundle, `authorize-cutover`, `import --intent=cutover` and `cutover` still answer `MIGRATE_CUTOVER_NOT_YET_ENABLED` until `DL-154`.

#### `prepare-target --source-grant-key-sha256`, the `PENDING`/`REVOKED` write block and internal `TARGET_REVOKED` (DL-75)

**Two anchors before `PENDING`.** `prepare_target()` refuses an empty fingerprint (`SOURCE_GRANT_KEY_REQUIRED`), a malformed digest (`SOURCE_GRANT_KEY_INVALID`, 64 lowercase hex) and any mismatch between the argument, the fingerprint already recorded in the manifest and the observed grant key (`SOURCE_GRANT_KEY_MISMATCH`). Those checks run before the manifest or the authority root is written. When a Docker driver is supplied, `inspect_local_write_authority(..., read_only=True)` also verifies the dual authority anchors.

**`PENDING` is committed through `sync_manifest_durable` under the dual locks.** `prepare_target()` takes `authority.lock` and the manifest lock (`TARGET_LOCKS_BUSY` when busy), reloads the manifest under those locks, writes the `0600` `revoke-secret.json`, then commits `challenge_state="PENDING"` together with `source_grant_key_sha256` and the `target_prepare` record (`target_id`, `challenge`, fingerprint, timestamp) through `sync_manifest_durable()`. `generation` stays unchanged. A failed `PENDING` commit unlinks the secret written in that attempt. A `PENDING` manifest whose secret is missing is recovered by rewriting the secret for the recorded challenge; a second prepare against a complete `PENDING` target answers `WRITE_AUTHORITY_FENCED`.

**The `0600` `revoke_secret` and its `revoke_commit`.** `write_revoke_secret()` stages `revoke-secret.json` (`0600`, schema `mega2.revoke-secret.v1`, `target_id`, `challenge`, 32-byte `revoke_secret`), replaces it atomically and `fsync`s the authority root. A permission failure answers `REVOKE_SECRET_PERMISSION_DENIED`. After the locks are released the caller receives `revoke_commit = framed_sha256(domain, target_id, challenge, revoke_secret)`. The secret itself is not returned.

**`PENDING` and `REVOKED` fence every ordinary write.** `inspect_local_write_authority()` refuses `deploy`, `start`, `rebuild`, `backup`, `restore` and `update` in `PENDING` or `REVOKED` with `WRITE_AUTHORITY_FENCED`, and that path writes zero manifest bytes. Internal `migrate_import_cutover` answers `TARGET_REVOKED` while the target challenge is `REVOKED`. `migrate_prepare_target` stays allowed from `clean`, `active` and `REVOKED`.

**The public CLIs stay closed.** `migrate prepare-target` keeps answering `MIGRATE_TARGET_NOT_YET_ENABLED`, `migrate revoke-cutover` answers `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED` and `migrate cutover` answers `MIGRATE_CUTOVER_NOT_YET_ENABLED`. Those closed codes stay ahead of any prepare or revoke work until `DL-112` and `DL-154`.

#### Same-clone liveness and the outbox lease (DL-152)

**DL-16 and DL-30 share one started verify clone.** `begin_cutover_verify_clone()` still only builds the Stage 1 compose dictionary. `run_cutover_stage12()` starts that clone through the injected `start_clone` driver, then calls `run_cutover_liveness()` on the same `verify_clone_id`. DL-16 runs `clone_core_probes()` against the clone-derived core target and refuses a missing transport or the live `:9000` target. DL-30 runs `tls_gateway.external_probe()` through a clone-bound connector and requires the rendered clone nginx config to listen with TLS and answer a bad Host with `421`. The handshake argument is accepted and ignored, so liveness does not depend on `ssl_reject_handshake`. A clone that was never started, a failed probe, a wrong Host that is not `421`, or a different clone id refuses `VERIFY_CLONE_LIVENESS` or `VERIFY_CLONE_ID_DIVERGED`.

**The outbox lease is unchanged across Stage 1 and Stage 2 teardown.** For each stage, `run_cutover_stage12()` reads the promotable `cl_webhook_outbox` columns `id`, `state`, `lease_owner`, `lease_epoch`, `lease_expires_at` and `attempt_count`, starts the shared clone, runs both probes, destroys that clone through `destroy_clone`, and requires teardown evidence bound to the same `verify_clone_id`. The lease snapshot after destroy must equal the snapshot before start. A changed lease answers `OUTBOX_LEASE_CHANGED`. Missing or failed teardown answers `VERIFY_CLONE_TEARDOWN_FAILED`. The statement is a read-only `SELECT` of those columns. This proof keeps `outbox == 0` change and does not assume `ssl_reject_handshake`.

**The three cutover CLIs stay closed until DL-154.** Until that card, a bundled `export --intent=cutover`, `authorize-cutover`, `import --intent=cutover` and `cutover` still answer `MIGRATE_CUTOVER_NOT_YET_ENABLED`.

#### Promotable activation and the COMMITTED commit (DL-98)

**Promotable becomes active only after committing.** `activate_promotable()` takes the dual locks and first finishes or refuses unfinished Stage 3 evidence. A pending sync marker is reconciled with `complete_pending_sync()`. A remaining `revoke_secret` answers `STAGE3_RECOVERY_REQUIRED` and runs neither the rebind nor the start. Any state earlier than `committing` answers `PROMOTABLE_NOT_COMMITTING` and does not set `promotable_active`.

**The bound payload is switched before COMMITTED.** Activation reads `cutover_binding.promotable_id`, requires the promotable payload under `/var/lib/mega2`, and copies that payload into a distinct active root. A missing payload answers `PROMOTABLE_PAYLOAD_REQUIRED`. A failed switch answers `PROMOTABLE_SWITCH_FAILED`. The optional `start` callback receives the switched active payload path, so the test can observe which payload became active.

**The official address is persisted before external effects.** A blank or whitespace-only address answers `OFFICIAL_ADDRESS_REQUIRED`. The intended `official_address` is written while the target is still `committing`. A later retry with a different address answers `OFFICIAL_ADDRESS_MISMATCH` and does not start. `rebind(official_address)` must return the DL-136 `final_production_rebind` shape: `required: False` is valid when the archive has no physical binding; otherwise `target_server_address` must equal the official address. A missing rebind, `rebind=None`, or incomplete evidence answers `OFFICIAL_REBIND_MISSING`.

**COMMITTED is a durable sync, then production starts.** After the rebind, `sync_manifest_durable` writes `challenge_state=COMMITTED`, `official_address`, `promotable_active=true`, the active payload path and `active_grant=null`. The manifest stays `0600`. Only then does the optional final `start` run. A replace failure or directory-sync failure answers `COMMITTED_SYNC_PENDING` and does not start. Re-entry resyncs a durable COMMITTED record, reports the address and active flag from disk, and can finish a start that never completed. `missing_rebinds` on a successful path is 0.

**Generation is not bumped here.** The first COMMITTED commit and a repeat re-entry both report `bumped=0`. Re-entry refuses `OFFICIAL_ADDRESS_MISMATCH` if the official address changed, and refuses `COMMITTED_INCOMPLETE` if the disk record is missing the active flag or a stored address. The single generation increment, the target re-sign and production nginx belong to `DL-153`. Production outbox, ordinary writes on the new primary, and the three cutover CLIs stay closed until `DL-154`.

#### Target re-sign, generation bump and production nginx (DL-153)

**Re-sign is target-bound and happens only after a confirmed committing state.** `resign_after_committing()` takes the dual locks, verifies that the manifest, authority root and existing authority identity belong to the same target, and refuses an unresolved sync marker before replacing anything. It writes `.mega2-authority.json` (mode `0600`) with an Ed25519 signature over `mega2-authority-v1`, preserving `deployment_id`, project, authority root and the current generation. `source_grant_key_sha256` identifies the source grant and is never compared with the target seed; only a recorded `target_grant_key_sha256` must match the target signer public-key fingerprint. A retry after an interrupted commit re-signs instead of returning a stale success. `provenance/source-authority-anchor.json` is compared before and after and must stay byte-identical. A missing anchor answers `PROVENANCE_ANCHOR_MISSING` and writes nothing.

**The override is also locked, target-bound and durable.** `write_pinned_images_override()` requires the manifest project to equal the requested project and a confirmed committing state. It writes `pinned-images-override.yml` (`0600`) with project `mega2-active/...:current` refs, the supplied immutable image ids in `x-mega2-image-id`, and `pull_policy: never` on every service. Image ids must be exactly `sha256:` plus 64 lowercase hex characters; multiline or untagged values are refused. Pending sync, another project, or a busy target leaves existing artifacts byte-identical. The file does not name `:latest`.

**cutover_committed bumps generation once through the durable writer.** `commit_cutover_committed()` completes an orphaned pending sync, then uses `sync_manifest_durable` to set `generation` to exactly one more than the pre-commit value. Schema re-entry resyncs without a second transaction and reports `bumped=0`; supplying the target seed on that re-entry also re-signs the authority at the current generation. Supplying the target seed re-signs the authority at the new generation. `open_production_nginx` serializes its final check and starter through the same locks and accepts only durable `cutover_committed`, not the intermediate `COMMITTED`. `seal_source_migrated_out` verifies the source under lock without rewriting it, so a newer source transaction cannot be overwritten.

**This card does not open the cutover CLIs.** `DL-154` is the only unlock. Until then `authorize-cutover` and bundled `export`/`import --intent=cutover` still answer `MIGRATE_CUTOVER_NOT_YET_ENABLED`. Production outbox and ordinary writes on the new primary also stay closed until `DL-154`.

#### Project `:current` pins and the three cutover CLIs (DL-154)

**Pins use the real Docker `run()` contract and never touch shared `:latest`.** `pin_project_current()` validates every service name and requires an immutable `sha256:` id of 64 lowercase hex characters for the whole batch before the first call, then calls `docker.run("tag", image_id, "mega2-active/<project>/<service>:current")` with separate argv entries. Invalid input therefore makes zero Docker calls. A CLI permission failure answers `PIN_PERMISSION_DENIED`; another nonzero tag result answers `ACTIVE_TAG_FAILED`. A mid-batch Docker failure stops before the durable commit. No unrelated pre-existing `:latest` entry is treated as a mutation by this helper.

**Production outbox is durable, once-only and idempotent.** `start_production_outbox()` takes the dual locks and starts only from durable `COMMITTED` or `cutover_committed`. It persists an `outbox_intent` marker before invoking the starter and clears it with `outbox_active` afterwards, so an interruption before the final sync never runs a second worker; a retry reconciles and reports `idempotent`. A pending sync refuses `OUTBOX_BEFORE_COMMITTED`. Ordinary `deploy`, `start`, `rebuild`, `backup`, `restore`, and `update` remain allowed on `cutover_committed` with no active grant; recovery still validates the manifest authority root and project before continuing.

**The three named CLIs are open with real production dependencies.** `export --intent=cutover <bundle>` authenticates the bundle with `stream_decrypt_with_payload_mac` using the existing passphrase-file/fd channel. `authorize-cutover <receipt>` and `--grant-receipt <receipt>` accept the ten-field grant or the production receipt envelope, verify its signature, hold the target dual locks, re-inspect authority, and require the frozen local source to match the receipt deployment, generation, snapshot and issuing key before committing `active_grant`. `--dry-run` is refused with `DRY_RUN_UNSUPPORTED` instead of writing. `import --intent=cutover <bundle>` resolves the deployment manifest, verifies the grant (TTL-free only when already committed) and bundle, requires immutable service ids and a real outbox starter, pins first, then replays the durable commit, outbox and optional nginx/source steps; an uncommitted target refuses with `CUTOVER_COMMIT_REQUIRED`. Missing inputs answer `CUTOVER_BUNDLE_REQUIRED` (export/import, including a bare export) or `CUTOVER_GRANT_REQUIRED` (authorize), and no command output mentions `MIGRATE_CUTOVER_NOT_YET_ENABLED`. Standalone `migrate cutover` remains unwired.
