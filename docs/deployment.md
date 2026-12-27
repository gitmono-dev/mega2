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

From this checkout run `./deploy-local.sh ./macos-orbstack-megaui-compose.yml`. On Linux use `./linux-megaui-compose.yml`; for Mega2 storage services only choose the corresponding `*-storage-only-compose.yml`. Without an argument the installer offers a menu and downloads the selected configuration. Choose Simplified Chinese or English at startup, or set `MEGA2_DEPLOY_LANG=en` or `zh` to skip the language menu. Select with arrow keys or a number, press Enter to confirm, or press q in a menu to exit. Invalid input is flagged in place and asked again. During installation each step shows its progress; the full output goes to `~/.mega2/logs/deploy-local-<time>.log` (under `logs/` in `MEGA2_DEPLOY_DIR` when set), and a failure shows the end of the log. Terminals narrower than 60 columns, `TERM=dumb` and non-interactive terminals get line-by-line output; set `NO_COLOR` for plain line-by-line output with no cursor controls, which also turns colors off.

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

`MEGA2_DEPLOY_DIR` sets `$DEPLOY_DIR`. Check `paths.secrets_dir` with `./deploy-local.sh --set deployment.project_name="$PROJECT" --print-config` (non-dry `--print-config` ensures `$DEPLOY_DIR/secrets/$PROJECT/` exists with `0700` only when `--secret-file` / `--secret-fd` inputs are supplied, rejecting an empty `paths.secrets_dir`; plain `--print-config`, `--dry-run`, and `config show` remain strictly read-only). On first install each unspecified credential gets 32 independent random bytes. Each service reads only its own `0600` file under `$DEPLOY_DIR/secrets/$PROJECT/` (`0700`). Back up the whole directory and restrict access. All CLI `--print-config` / `config show` outputs replace secret values (including `database.password`, `secrets.*`, and `database.external_*_url`) with `"<redacted>"` (and JSON keys under `secrets.*` escape underscores as `\u005f`, e.g. `"secrets.rustfs\u005fsecret\u005fkey"`, so JSON parsers decode the exact key while preventing raw-text substring collisions with template defaults), and the interactive install summary panel likewise masks the provisioned test-account password and HTTP token to `"<redacted>"` while displaying the private `test-account.json` path. Standalone `./deploy-local.sh --secret-file database.password=/private/pg` validates the owner-only `0600` credential file and applies any `--unset` operations without running Docker or provisioning `$DEPLOY_DIR/secrets/$PROJECT/`. The narrow fault preflight (`--non-interactive`, `--mode`, and exactly one `--secret-file`) first checks the secret key against the schema, and only then probes Docker; a key that is not a declared secret is `UNKNOWN_OPTION` before any Docker call or log write. That fault shape is the only `--secret-file` path that probes Docker; interactive installation (`./deploy-local.sh`) provisions `$DEPLOY_DIR/secrets/$PROJECT/` under the install lock (or preserves existing managed `*.env` files).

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
`test.*`, `megaui.*`, `ai.*`, `gateway.*`, `runtime.*`, `database.*`, `feishu.*`, `secrets.*`)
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

`compose_gen.py` renders bridge-published overrides using Compose's `ports: !override` YAML tag so modified host mappings (for example `127.0.0.1:25433:5432`) replace the base template sequence cleanly instead of merging alongside default ports (`15433`), while Linux `network_mode: host` services (`mega2`, `megaui-next`, `megaui-collab`) omit `ports:` and update `command` (`--host`/`-p`/`--ssh-port`), `PORT`/`MEGA_COLLAB_PORT`, and `healthcheck.test` instead. Before writing any override or state file, static `(bind_ip, port)` collision checking rejects conflicting active roles (including `0.0.0.0` wildcard overlap) with `PORT_CONFLICT` naming the conflicting option keys, while excluding inactive roles (such as `ports.web`/`ports.collab`/`ports.gateway_web` in `storage-only`, `ports.gateway_*` in `local`, SSH roles when `ssh.enabled=false`, and unconfigured DB/Redis/RustFS bridge ports on macOS). See Section 16 for active host TCP conflict probing, reinstall exemption, and dependent URL recomputation.

## 16. Active host port conflict probing, reinstall exemption, and dependent URL recomputation (DL-83)

Before `docker compose up` (or gateway removal / volume mutations) runs via `main()` (`apply_stack --probe-ports`), `compose_gen.py probe-ports` reconciles `--base-json $TMP_DIR/final.json` (both matching exact normalized `(service, tcp, target, bind_ip, published)` bridge endpoints after expanding port ranges—deriving TCP probing strictly from services and published TCP targets present in the Compose config (excluding schema roles whose owning service is absent from `services` or carries empty `ports: []` / UDP-only entries before overlap checking, validation, probing, and avoidance allocation—matching empty publications in strict/`--auto-avoid` modes while rejecting absent or unpublished schema-active roles with `INVALID_VALUE` under `--apply-avoidance`, and preserving schema-only probing when no Compose config is supplied), preserving exact matches for explicit roles, calibrating non-explicit bridge roles deterministically to the first declared publication per target while deferring cross-role schema validation whenever partial `< 1024` or unpublished roles exist so former default port reuse never causes false `PORT_CONFLICT`, and probing/reserving all extra or alternative publications including retained TCP endpoints down to port `1` and active schema rules such as `ports.rustfs_console` under `local`—and calibrating non-explicit `network_mode: host` services including `mega2`, `megaui-next`, `megaui-collab`, and labeled `nginx` gateway ports/bind address to the Compose `command`/environment/labels while keeping distinct multi-service endpoints separate and treating publications for roles inactive in the selected mode/scope as unmanaged retained endpoints that refuse `--apply-avoidance`, carrying all calibrated roles and recomputed `auto` URLs—including all host-dependent `auto` URLs whenever calibrating `access.bind_ip` changes the effective host, while preserving `explicit` and `explicit-empty` overrides—into `--apply-avoidance` state (and preserving an already-probed implicit `ports.mega2_ssh` at `12222` or `12223` (recorded as explicit) whenever `ports.gateway_ssh` avoidance alone moves across `12222` on a non-overlapping `access.bind_ip`) while verifying every active `(role, bind_ip, port)` round-trip matches its probed or re-probed avoided endpoint and rejecting contradictory explicit selections with `PORT_CONFLICT` and unrepresentable `< 1024` ports, non-loopback internal service bind addresses, or split gateway bind addresses with `INVALID_VALUE` instead of returning a stale default port, bind IP, or URL unless replaced with a `1024..65535` avoidance port) and performs a live IPv4 TCP `bind()` probe on every active host `(bind_ip, host_port)` pair while ignoring inactive schema-only defaults (`storage-only`, `local`, disabled SSH, or unconfigured macOS internal bridge ports). For retained privileged TCP ports (`< min(1024, ip_unprivileged_port_start)`) when invoked by a non-root caller whose unprivileged `bind()` receives `EACCES` (never `EPERM`, never `root`, and never ports `>= 1024`, whereas Docker daemon / OrbStack can publish privileged ports), `probe-ports` requires an affirmative privilege-independent availability/listener check (on Linux, a succeeding `ss` exit `0` or readable `/proc/net/tcp{,6}` scan rather than binary presence alone; on macOS/BSD, `INADDR_ANY` kernel bind probing plus `netstat -an -p tcp` merged with `lsof` so root daemons such as `cupsd` are detected even when non-root `lsof` or `netstat` cannot list them) and project reinstall exemption (`exempt_self` for owned containers, `PORT_IN_USE` with `>= 1024` suggestions for foreign listeners, non-blocking `available` when privilege-independent inspection confirms no conflicting listener, and fail-closed `PORT_EXEMPTION_CHECK_FAILED` if privilege-independent inspection fails or is unavailable), whereas `EPERM` or `EACCES` on unprivileged ports (`>= 1024`) or as `root` always fails closed with `PORT_BIND_PERMISSION_DENIED`. Interactive `assign_ports` / `choose_port` tracks reservations by normalized `(bind_ip, port)` (preserving distinct specific IP bindings while rejecting wildcard overlaps and forwarding original `ip:port` reservations to `dl83_suggest_port`) and shares `compose_gen.py check-port` (`dl83_check_port`) for address-aware and project-aware availability checks BEFORE any bare-port `OUR_PORTS` fallback—even when `lsof`/`ss` return empty output or fail (using process listings for blocker diagnostics), failing closed on `BIND_ADDRESS_UNAVAILABLE` (exit code `3`) and unexpected non-zero probe errors while keeping exit code `4` for deferred strict pre-start verification—and strict pre-up `apply_stack --probe-ports` always enforces final ownership before teardown or volume changes. Probing avoids false positives on kernel `TIME_WAIT`-only ports (using `SO_REUSEADDR` on Linux, and `SO_REUSEADDR` + peer `0.0.0.0`/`127.0.0.1` + listener disambiguation on `EADDRINUSE` on macOS) without ever enabling `SO_REUSEPORT` or `listen()`, and immediately closes every probe socket (both host-network pre-start extraction, bridge target resolution in reconciliation/rendering, `ports_override_model` command rewriting, and reinstall discovery combine container `entrypoint` and `command` into the effective `mega2` argv via the same `mega2` CLI parser for `service http`, `service ssh`, and `service multi <services...>`—peeling recognized init/env wrappers such as `tini`, `dumb-init`, `docker-init`, `catatonit`, and `env` (excluding `env -S` and `--split-string`, including GNU long-option prefix abbreviations such as `--split=`/`--s=`) while keeping host-network `mega2` invocations with unrecognized wrappers (like `/bin/sh -c` or `env -S`), unknown subcommands, or absent/`null` `command` with no resolving `entrypoint` (inherited image default) fail-closed—still probing retained active schema roles so proven conflicts on known endpoints surface as `PORT_IN_USE`, and rejecting with keyed `INVALID_CONFIG` (`compose.mega2`) before reporting `ok=True` (without executing wrapper text, while bridge `mega2` and no-Compose schema-only calls remain unaffected)—resolving Clap defaults such as `127.0.0.1:8000` for HTTP and `127.0.0.1:2222` for SSH when `--host`/`-p`/`--port`/`--ssh-port` are omitted, activating HTTP/SSH strictly from the selected service subcommand or positional service list so an unused `--ssh-port` on HTTP-only `service multi http` neither falsely blocks startup nor falsely claims reinstall ownership, excluding unselected schema roles when a host-network `mega2` command explicitly selects a subset such as standalone `service ssh` or HTTP-only `service http`/`service multi http` with `ssh.enabled=true`, preserving `entrypoint` boundaries across `ports_override_model` command rewrites, and rejecting unrepresentable absent roles or unrewritable `entrypoint` splits with `INVALID_VALUE` before `--apply-avoidance` returns; likewise, host-network `nginx` resolves its effective root configuration file, relative `include` prefix (`dirname(root_conf)`), and last `-g` global directive from container `entrypoint`/`command` (peeling recognized init/env wrappers and `/docker-entrypoint.sh`, supporting `nginx`/`nginx-debug` with last-wins `-c`/`-p`/`-g` and `-e`, ignoring an inactive default `/etc/nginx/nginx.conf` when `-c` selects another root, and rejecting entrypoint-only overrides without a resolved command, unsupported binaries/wrappers/flags, or unresolved `-c` targets with `INVALID_CONFIG` `compose.nginx` before mutation) and always reconciles supported mounted configs (that effective root config resolved across declared file and directory container mounts honoring Docker longest-prefix bind-mount precedence—following an explicit root's `include` graph exclusively via bounded, symlink-safe `include` resolution matching `glob(3)` components (including directory wildcard components across mixed directory and file mounts, while preserving longest-mount precedence) without crossing `/` or matching leading `.` unless specified, rejecting matched symlinks, directory walks exceeding the bounded depth limit, directory mounts that shadow `/etc/nginx/nginx.conf` without a readable root config, or non-bind mounts (such as named volumes or `tmpfs`) that shadow an active config or `include` path with `INVALID_CONFIG` `compose.nginx`, and falling back to `/etc/nginx/conf.d/*.conf` only when the image root is inherited, while ignoring standard non-listener built-ins such as `/etc/nginx/mime.types` only when uncovered by any declared container mount; resolving an `http { server { ... } }` block that has no explicit `listen` directive directly or via nested `include` to its startup-identity default wildcard TCP listener `0.0.0.0:80` for root/omitted Compose `user` (including zero-padded UID `0` such as `00`) or `0.0.0.0:8000` for positive ASCII numeric UIDs while rejecting ambiguous named startup users with `INVALID_CONFIG` `compose.nginx` and never adding implicit listeners to `stream` blocks or `server` blocks with any explicit `listen`, supporting `include` directives across `http`/`stream`/`mail`/`server` contexts, and collapsing same-protocol/address-family wildcard and specific-address `listen` entries onto the single `0.0.0.0:<port>` socket unless socket-level options such as `bind` or `backlog=` require a separate bind while keeping `[::]:port ipv6only=off` distinct from IPv4 `listen` entries) alongside any `ai.gitmega.*` labels and active schema gateway roles by normalized `(bind_ip, port)` so matching endpoints count once, extra retained `listen` ports are probed under distinct `compose.nginx.port.<port>` keys, and cross-protocol, explicit-bind, or cross-service bind-address contradictions fail closed with `PORT_CONFLICT`—parsing complete Nginx directives across newlines, quotes, escapes, and `#` comments in `server` or top-level context, ignoring non-TCP (`udp`, `quic`, `unix:`) and IPv6-only listeners while counting dual-stack `[::]:port ipv6only=off` and IPv4-mapped `[::ffff:ipv4]:port ipv6only=off` (normalized to that exact IPv4 address), accepting dotted-quad IPv4 (`ip:port` or bare `ip` defaulting to `80`), `*:port`, port-only, and `< 64`-port ranges, and rejecting hostnames, `$` variables, bare `*`, non-standard/shorthand IPv4, IPv4-mapped IPv6 without `ipv6only=off`, `>= 64`-port ranges, unresolved listener-bearing `include` directives, or malformed TCP `listen` directives with `INVALID_CONFIG` (`compose.nginx`) before mutation while sharing resolved mounted/`include` endpoints cleanly and failing closed without fabricating exemptions during reinstall discovery):

- **External listener blocking & auto-avoidance**: If an active `(bind_ip, port)` is held by a live listener and is not exempted, strict `probe-ports` and `probe-ports --auto-avoid` fail closed with exit code `2` and structured JSON `PORT_IN_USE` identifying every conflicting key (and attaching `suggestions` under `--auto-avoid`), while `--auto-avoid --apply-avoidance` resolves schema-managed conflicts and returns exit code `0`. `compose_gen.py suggest-port` (used by wizard conflict prompts via `dl83_suggest_port`) finds free TCP ports on that `bind_ip` while respecting reserved active bindings (including `0.0.0.0` wildcard overlap). Unassignable bind addresses fail closed immediately with `BIND_ADDRESS_UNAVAILABLE`.
- **Self-owned active reinstall exemption**: During an in-place reinstall or upgrade (`RECREATE=1`, `--exempt-project <project>`), `discover_project_active_ports()` inspects non-restarting, non-dead running containers belonging to that exact `com.docker.compose.project` (excluding stopped/restarting containers, `com.docker.compose.oneoff=true`, mismatched `com.mega2.authority_root`, UDP-only ports, and foreign projects) across both Docker bridge `NetworkSettings.Ports` (requiring affirmative runtime IPv4 publication evidence with explicit non-empty IPv4 `HostIp` strings—never defaulting missing, null, empty, or non-string `HostIp` values to `0.0.0.0`—and never crediting IPv6 `::` entries or `HostConfig.PortBindings` alone) and Linux `network_mode: host` listeners (`mega2` via the shared `service http`/`ssh`/`multi` CLI parser combining `Entrypoint` and `Cmd`/`command` identically to pre-start extraction and peeling recognized init/env wrappers such as `tini`, `dumb-init`, `docker-init`, `catatonit`, and `env` (excluding `env -S` and `--split-string`, including GNU long-option prefix abbreviations) so custom init-wrapped `images.mega2` containers retain reinstall exemption and split invocations match, omitted flags resolve Clap defaults `127.0.0.1:8000`/`2222`, unused `--ssh-port` on `service multi http` never claims SSH ownership, and unrecognized shell/script wrappers fail closed without granting exemptions, `megaui-next`, `megaui-collab`, and bounded safely opened mounted/`include` `nginx` configs resolved from the same `entrypoint`/`command` root, last `-g` directive, implicit `http` `server` default, and same-protocol wildcard socket normalization, failing closed without fabricating exemptions when wrapper/flag selection or startup user identity is uncertain, `-c` targets are unmounted, depth bounds trigger, or shadowing non-bind mounts hide content). Host-network exemptions require `State.Pid > 0` and affirmative ownership proof across merged `lsof`, `ss -H -ltnpe`, and `/proc/net/tcp{,6}` records (so partial `lsof` visibility on another address never hides a socket): when listener PIDs are visible, every overlapping `LISTEN` socket must descend from `State.Pid` (failing closed with `PORT_IN_USE` on any foreign or mixed-PID set); when PIDs are hidden from an unprivileged `docker`-group installer, `ss -H -ltnpe` / `/proc/net/tcp{,6}` must match a UID in the container PID subtree AND prove container-namespace socket inode ownership via `docker exec` (running as the container default user first so single non-root images like `megaui-next` uid `1001` succeed directly, then retrying `--privileged -u 0` when multi-UID `fd` reads require privilege, and distinguishing proven absence `PORT_IN_USE` from unreadable or unavailable verification `PORT_EXEMPTION_CHECK_FAILED`). Narrowing `0.0.0.0 -> 127.0.0.1` is exempted, whereas widening `127.0.0.1 -> 0.0.0.0` or switching onto an externally held port is still blocked. Docker/inspect failures fail closed with `PORT_EXEMPTION_CHECK_FAILED`.
- **Selective dependent `auto` URL recomputation**: Whenever port mappings change (`options_schema.recompute_port_dependent_urls` / `apply_port_updates` / `compose_gen.py recompute-urls`), only `auto` (`value_states == "auto"` or `"unset"`) derived URLs tied to the changed port (`mega2.public_url`, `megaui.app_url`, `megaui.auth_url`, `megaui.trusted_origins`, `megaui.collab_url`, `megaui.collab_public_url`, `mega2.object_storage_url`, `gateway.*_url`) are recomputed—for example keeping macOS `local` `mega2.object_storage_url` pinned to `.orb.local:9000`—while every `explicit` / `explicit-empty` override and all unrelated fields remain untouched. Invalid or lower-precedence updates fail atomically without mutating state.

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
| `cedar.enforcement` | enum | `off` | `off`, `shadow` or `enforce`; anything but `off` requires `monorepo.push_policy=review`. |
| `cedar.policy_path` | path | unset | Optional host Cedar policy file; when set while enforcement is not `off` (or `--non-interactive`), must exist as a readable regular file and is mounted read-only at `/run/mega2/cedar-policy.cedar`. |
| `monorepo.push_policy` | enum | mode-aware (`review` / `trunk`) | `trunk` or `review`; defaults to `review` in `megaui` and `trunk` in `storage-only`. |

A mutating `./deploy-local.sh --set traces.enabled=true` (or `--set=traces.enabled=true`)
generates a non-nil version 4 UUID, marks it explicit (`provenance: "generated"`),
and commits it once post-validation under `.dl08-server-id.lock` in the resolved
`deployment.deploy_dir` so a later command reuses the same `traces.server_id`
without cross-directory contamination. Concurrent first-enable callers adopt the
winner. `derive_values`, `state-from-env` (used by wizard seeding before confirmation),
`--print-config`, `config show`, and `--dry-run` stay pure/read-only and do not
create `.dl08-server-id.lock` or write `deploy-state.json`. An invalid UUID
for `traces.server_id` is rejected before any state is written with
`INVALID_TRACES_SERVER_ID`; an explicit empty or null `traces.server_id` while
`traces.enabled=true` is rejected with `TRACES_SERVER_ID_REQUIRED`, whereas an
absent `traces.server_id` is allowed when `traces.enabled=false`.
Whitespace-only `traces.scope` values are rejected before write with
`INVALID_VALUE`, and `$` characters in `traces.scope` or bind-mount paths are
escaped to `$$` at the Compose YAML output boundary. When `traces.enabled` is
true, `compose_gen.py` injects `MEGA_TRACES__ENABLED`, `MEGA_TRACES__SERVER_ID`
and optional `MEGA_TRACES__SCOPE` into `mega2` only. When `cedar.enforcement` is
`shadow` or `enforce`, `compose_gen.py` injects `MEGA_CEDAR__ENFORCEMENT` and
`MEGA_MONOREPO__PUSH_POLICY=review` into `mega2` (requiring `monorepo.push_policy=review`,
otherwise refusing with `CEDAR_POLICY_CONFLICT`, so `megaui` works cleanly out of
the box while `storage-only` requires an explicit `monorepo.push_policy=review`).
`mega2` reads its Cedar policy from `/.mega_cedar.json` in the repository and
does not accept `MEGA_CEDAR__POLICY_PATH`, so `compose_gen.py` never injects
`MEGA_CEDAR__POLICY_PATH`. When an operator explicitly sets a non-empty
`cedar.policy_path`, `options_schema.py` fails closed with
`CEDAR_POLICY_FILE_MISSING` if it is not an existing readable regular file
(including under `--non-interactive`, where a later `--set deployment.non_interactive=false`
cannot skip the check), and `compose_gen.py` bind-mounts that host file read-only
at `/run/mega2/cedar-policy.cedar`. Disabled switches inject nothing into any
container environment. The install guard `dl08_cedar_install_guard` inspects
every `MEGA_CEDAR__ENFORCEMENT` entry (in both YAML map and list syntax) for
`off`, `shadow` or `enforce`, requires `MEGA_MONOREPO__PUSH_POLICY=review`,
allows `cedar.policy_path` to be omitted, and when a read-only mount or state
policy path is present, decodes Compose `$$` escaping to `$` before verifying
that the host file exists as a readable regular file matching state.

```bash
./deploy-local.sh --set traces.enabled=true
./deploy-local.sh --set=traces.enabled=true --print-config
./deploy-local.sh --set cedar.enforcement=shadow --print-config
./deploy-local.sh --mode storage-only --set cedar.enforcement=shadow \
  --set monorepo.push_policy=review --set cedar.policy_path=/etc/mega2/team.cedar --print-config
```

## 20. OCI, artifact and Git write-policy switches (DL-44)

`options_schema.py` registers every write-policy switch with strong typing, and
`compose_gen.py` renders the resolved decisions into the `mega2` service:

| Option | Type | Default | Rendered variable |
| --- | --- | --- | --- |
| `oci.enabled` | boolean | `true` | `MEGA_OCI__ENABLED` (`"true"` or explicit `"false"`) |
| `oci.accept_user_tokens` | boolean | `false` | `MEGA_OCI__ACCEPT_USER_TOKENS` (when OCI is enabled) |
| `oci.max_upload_chunk_bytes` | size | `1073741824` | `MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES` in bytes (when OCI is enabled) |
| `artifacts.enabled` | boolean | `true` | `MEGA_ARTIFACTS__ENABLED` (reconciled with `features.artifacts_enabled`) |
| `git.push_auth` | enum `token`/`none` | `none` (`storage-only` local) / `token` (`external`) / omitted (`megaui` review) | `MEGA_GIT__PUSH_AUTH` (local trunk only; omitted under `external` gateway and `review` morphology) |
| `git.anonymous_access` | boolean | `true` (`local`) / `false` (`external`) | `MEGA_GIT__ANONYMOUS_ACCESS` (local scope; omitted under `external` gateway so `gateway.json` `"false"` applies) |

`oci.max_upload_chunk_bytes` accepts byte counts or `K`/`M`/`G` capacity units
within `1 MiB` (`1048576` bytes) through `64 GiB` (`68719476736` bytes)
inclusive, so `1G` resolves to `1073741824` and `64G` is accepted while `65G`
or `1T` exceeds the `64 GiB` bound and raises `INVALID_VALUE`. The legacy
`oci.max_layer_size` spelling and the `MEGA2_OCI_MAX_LAYER_SIZE` environment
alias normalize to `oci.max_upload_chunk_bytes`. An illegal unit such as `1Q`
is refused with `INVALID_VALUE` before any state file or deployment directory
is modified, including in `--non-interactive` mode. `MEGA_OCI__ENABLED` is
explicitly emitted as `"false"` when `oci.enabled=false` (overriding the root
Compose `"true"` default) while omitting upload-limit and user-token variables.
Effective morphology defaults to `review` in `megaui` and `trunk` in
`storage-only` unless `monorepo.push_policy` is explicitly set. In `local`
scope, `MEGA_GIT__ANONYMOUS_ACCESS` is emitted directly, while `MEGA_GIT__PUSH_AUTH`
defaults to `none` in `storage-only` (preserving root Compose `none`) and is
omitted in `review` morphology; explicit `git.push_auth=token` in local trunk
mode without provisioned `[[git.push_tokens]]` raises `GIT_PUSH_AUTH_CONFLICT`.
In `external` scope, the override omits `MEGA_GIT__ANONYMOUS_ACCESS` and
`MEGA_GIT__PUSH_AUTH` so `gateway.json`'s `false` / `token` settings are never
overwritten, and explicit `git.anonymous_access=true` or `git.push_auth=none`
raises `GIT_PUSH_AUTH_CONFLICT`. Effective `git.push_auth=none` with
`git.anonymous_access=false`, explicit `git.push_auth` in `review` morphology,
or enabling `oci.accept_user_tokens` while `oci.enabled=false` raises
`GIT_PUSH_AUTH_CONFLICT` or `OCI_FLAG_CONFLICT`.

```bash
./deploy-local.sh --set oci.max_upload_chunk_bytes=1G --print-config
./deploy-local.sh --set deployment.mode=storage-only --set git.push_auth=none --print-config
```


## 21. MegaUI automation options and Feishu SSO (DL-28)

`options_schema.py` registers the previously TUI-only MegaUI items with explicit
`MEGA2_*` environment aliases (never unprefixed ambient shell names such as
`AI_API_KEY`, `SMTP_PORT` or `AUTH_MODE`) alongside the Feishu-specific
variables `FEISHU_ENABLED`, `FEISHU_APP_ID`, `FEISHU_APP_SECRET` and
`ENTERPRISE_OTP_HMAC_KEY`. Wizard `DL_*` selections feed `compose_gen.state_from_env`
with higher precedence so TUI choices are never overwritten by schema defaults or
ambient shell variables, and wizard reruns / wipe rebuilds automatically restore
saved `FEISHU_APP_ID` / `FEISHU_APP_SECRET` from `megaui-next` (or `megaui-next.env`)
without requiring re-export. `compose_gen.dl28_megaui_env` emits only options with
non-default provenance into `megaui-next`.

| Option | Type | Default | Notes |
| --- | --- | --- | --- |
| `megaui.feishu.enabled` | boolean | `false` | Requires `megaui.feishu.app_id` and `megaui.feishu.app_secret`; otherwise `FEISHU_CREDENTIALS_REQUIRED` (including on `updates=`). |
| `megaui.feishu.app_id` | secret string | unset | Published by `secrets_mgr.write_model` into `0600` `megaui-next.env` as `FEISHU_APP_ID` (`megaui-next` only; stripped from inline compose by `secure_compose`). |
| `megaui.feishu.app_secret` | secret string | unset | Published by `secrets_mgr.write_model` into `0600` `megaui-next.env` as `FEISHU_APP_SECRET` (`megaui-next` only; stripped from inline compose by `secure_compose`). |
| `megaui.feishu.otp_hmac_key` | secret string | generated | Canonical unpadded base64url of 32 bytes (also published to `megaui-next.env` as `ENTERPRISE_OTP_HMAC_KEY`); non-canonical or invalid input fails with `INVALID_OTP_HMAC_KEY`. |
| `megaui.auth.mode` | enum `standard`/`enterprise` | `standard` | Emitted only when explicitly configured or forced to `enterprise` with `AUTH_PROVIDER=feishu` while Feishu is enabled. |

`compose_gen.build_model` and `compose_gen.render_state` stay pure without
writing files. During `prepare` / `commit_*`, once destination, credential, existing
key file, and port checks succeed, `compose_gen.py` stages both the override and
`$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY` (`0600` via `fchmod`, 32-byte
`secrets.token_bytes` encoded with `urlsafe_b64encode` without `=` padding) with a
recoverable pending commit record under the private directory lock and rolls back
both outputs atomically on any failure (including directory `fsync` or mid-rename
interruption); `apply_stack` also snapshots `private/ENTERPRISE_OTP_HMAC_KEY` in its
rollback manifest. An existing valid key file is reused without rewriting, so a
normal `wipe` rebuild preserves identity bindings. Dollar signs in secret values
are escaped as `$$` for Compose interpolation, `secrets_mgr.py` owns publishing
`FEISHU_APP_ID`, `FEISHU_APP_SECRET`, `ENTERPRISE_OTP_HMAC_KEY`, and
`SMS_AUTH_TOKEN` into `0600` `megaui-next.env` (`megaui-next` only) while
`secure_compose` strips them from inline `environment`, `--print-config` and
`compose_gen.dl28_public_env` redact secrets to `"<redacted>"`, and streaming
`tui_run` / `dl28_run_stderr_to_log` / install-log capture redact unquoted,
single/double-quoted, JSON, generated OTP, state-provided, and overlapping secret
values in a single span pass against each original line before writing `$TUI_LOG`.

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
`TLS_CUSTOM_FILES_REQUIRED` before any state is written. The interactive wizard
reads the same saved state, config path and `MEGA2_TLS_*` aliases; it does not
currently export `DL_SET_OPS_JSON`. TLS resolution skips unrelated port-role
conflict checks so local or storage-only installs are not reported as invalid
TLS. A public-CA certificate must still cover the bound IP in its SAN; a
certificate issued only for a public DNS name usually cannot cover a private
LAN bind address.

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
| `TLS_KEY_PERMISSIONS` | Private key has group/other or execute permission bits. |
| `TLS_CERT_INVALID` / `TLS_KEY_INVALID` | Unparseable certificate or private key (including encrypted keys). |
| `TLS_CERT_KEY_MISMATCH` | Certificate and private key do not match. |
| `TLS_CERT_EXPIRED` / `TLS_CERT_NOT_YET_VALID` | Certificate expired or not yet valid. |
| `TLS_BIND_ADDRESS_INVALID` | Bound external IP is invalid. |
| `TLS_SAN_MISSING` | SAN does not cover the bound IP or DNS name. |
| `TLS_CHAIN_INVALID` | Certificate fails `sslserver` trust verification against system or supplied CA. |

With `tls.mode=custom`, private CA generation (`$GATEWAY_DIR/ca/`) is skipped
completely. `custom-preflight` validates the supplied material and returns the
validated bytes; it does not write or activate `$GATEWAY_DIR/tls/` and does not
create a `tls-releases/` generation. The preflight JSON `mounts` field is
advisory host-source metadata. The CLI process stages those bytes in a
temporary directory that is removed when the process exits, so the gateway
command independently rereads and revalidates the original inputs. Only
`custom-gateway` writes one new immutable release under
`$GATEWAY_DIR/tls-releases/` (`key.pem` mode `0600`) and activates it. The
Nginx overlay mounts that release read-only (`:ro`) at
`/etc/mega-tls/server.crt` and `/etc/mega-tls/key.pem`. The overlay JSON is
staged to a sibling temporary file and synced before the previous destination is
replaced. The previous TLS release and `$GATEWAY_DIR/tls/` stay intact until
that overlay is durable and activation succeeds; a failed overlay write
therefore leaves the prior pair and the prior overlay unchanged. If activation
renames the new pair into `tls/` and a later directory sync fails, the previous
`tls/` pair is restored before the error is returned. Older releases are pruned
only after a successful gateway start, so a later install failure can restore
the previous overlay and still find the generation that overlay mounts. After
that successful start, pruning keeps the active generation, one previous
rollback generation, and any path still referenced by the live overlay. Wizard
rollback snapshots also restore the active `tls/` release. The post-start HTTPS
health check and install summary follow the resolved mode: system trust without
`--cacert` when `tls.ca_file` is omitted, `--cacert` with the supplied CA when
provided, and `$GATEWAY_DIR/ca/ca.crt` only for `auto-ca`. The summary labels
the leaf certificate (`tls/server.crt`) and, when a CA file is supplied, the CA
certificate (`tls/ca.crt`) with separate SHA-256 fingerprints.

```bash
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
`TLS_CA_INCOMPLETE` without rotating the trust root. The conflict check runs before
the installer creates the project directory or the writer lock.

Root ancestors such as a symlinked `$HOME` or `$MEGA2_DEPLOY_DIR` are resolved before
the project directory is checked. Symlinks are refused from `secrets/$PROJECT`
downward.

Installs created before this lifecycle wrote `ca/key.pem` with the umask default.
Stock macOS LibreSSL leaves that file at `0644`. Re-runs refuse that key with
`TLS_CA_KEY_PERMISSIONS` because a group- or world-readable CA key may already have
been exposed. After checking for exposure, tighten it with `chmod 600 ca/key.pem`,
or rotate the CA. Dry-run reports the same refusal and does not rewrite the key.

Before any issuance the existing CA certificate and `ca/key.pem` must pair
(`TLS_CA_KEY_MISMATCH` otherwise). The remaining CA validity is measured: with less
than `398` days left the structured warning `TLS_CA_EXPIRY_WARNING` (remaining days,
required days and CA path) is emitted and automatic renewal is blocked with
`TLS_CA_RENEWAL_BLOCKED`. With at least `398` days remaining a `397`-day leaf
certificate with a unique positive serial is staged and verified as a complete pair
under `$GATEWAY_DIR/tls-releases/`, then activated by atomically exchanging that
complete generation with `$GATEWAY_DIR/tls/`. Readers never observe a missing
`tls/` directory. The previous generation stays in `tls-releases/` until that
activation commits. `tls/server.crt` and `tls/key.pem` (mode `0600`) are the single
leaf mounted into Nginx at `/etc/mega-tls`. A failure during activation, or after
publication, restores the previous pair so the key and certificate cannot diverge.
A restore failure is returned to the caller. Wizard rollback snapshots also
restore `$GATEWAY_DIR/tls/`.

If `ca/` exists without `ca/ca.crt` and `ca/key.pem` but is not empty, both dry-run
and live mode refuse with `TLS_CA_INVALID` and leave the unrelated contents in place.

| Refusal code | Meaning |
| --- | --- |
| `TLS_CA_KEY_CONFLICT` | A conflicting `ca/ca.key` entry exists. |
| `TLS_CA_DIR_PERMISSIONS` | Existing `ca/` directory is not mode `0700`. |
| `TLS_CA_INCOMPLETE` | Only one of `ca/ca.crt` or `ca/key.pem` exists. |
| `TLS_CA_KEY_PERMISSIONS` | `ca/key.pem` is not mode `0600`. |
| `TLS_CA_KEY_MISMATCH` | CA certificate and `ca/key.pem` do not pair. |
| `TLS_CA_RENEWAL_BLOCKED` | Remaining CA validity is below 398 days (warning emitted). |
| `TLS_CA_INVALID` | CA directory, certificate or key is unusable, including a nonempty `ca/` that has no CA pair. |
| `TLS_CA_CREATE_FAILED` | Creating the private CA failed. |
| `TLS_LEAF_CREATE_FAILED` | Creating, publishing or restoring the leaf pair failed. |
| `TLS_ROOT_REQUIRED` | The gateway root path is missing. |
| `TLS_ROOT_INVALID` | The gateway root path exists as a non-directory, is a filesystem root/anchor (or resolves to one), or contains control characters or invalid UTF-8. |
| `TLS_COMMAND_UNKNOWN` | The `tls_gateway.py` subcommand is missing or unknown. |
| `TLS_ARGUMENT_INVALID` | The `tls_gateway.py` command line is invalid. |
| `TLS_BIND_ADDRESS_INVALID` | The bind IP is missing or invalid. |
| `TLS_DOMAIN_INVALID` | The optional DNS name is invalid. |

`tls_gateway.py auto-ca --dry-run` reports `would-initialize` when the CA is absent
and `validated` when an existing CA passes. `./deploy-local.sh --dry-run` and
`./deploy-local.sh --print-config --dry-run` perform the same read-only check for
external `auto-ca` projects and keep stdout as a single JSON document with an
`auto_ca_status` field of `would-initialize` or `validated`. Plain
`--print-config` remains read-only and does not create the project secrets
directory. `MEGA2_TLS_MODE=auto-ca MEGA2_TLS_DRY_RUN=1` in the installer stops
before any signer or persistent write into `ca/` and prints the same status on
stdout. None of these preview paths write `ca/`.

```bash
python3 -I -B scripts/deploy_local/py/tls_gateway.py auto-ca \
  --root ~/.mega2/secrets/mega2 --bind 192.0.2.10 --dry-run
```


#### NDJSON v1 event bus (DL-11)

One Python writer assigns a contiguous non-bool integer `seq` starting at 1 with no gaps, `schema_version` 1, a UTC `ts`, one immutable `run_id`, and a finite numeric `elapsed`. Every record also requires non-blank string fields `phase`, `event`, `status`, and `message`. `total` is a JSON integer or null; it is null when Content-Length is absent, and `percent` is omitted unless `total` is known. `NaN` and infinity are rejected before `seq` advances. Nested dict and list values are redacted, and so are mapping keys; a key that redacts onto a reserved or duplicate name is rejected instead of being stored. Before a field is queued or appended, each registered secret of at least 4 characters is matched on the raw text and on every percent-decoding layer, up to a fail-closed decode limit. A literal `+` is searched as a space only in a separate form view; `%2B` stays `+` and does not become a space. The same pass redacts `password`/`passwd`/`secret`/`token`/`api_key`/`access_key`/`bearer` assignments, `https://user:secret@host` userinfo, and `postgres://` URLs. Unterminated URL userinfo is held until `@` arrives, and a one-character prefix or suffix of a secret is masked so separately sealed records cannot be joined back into the value. On this slice, `--secret-file` values shorter than 4 characters are refused with `SECRET_TOO_SHORT` and are not stored in the clear; the installer keeps its own credential rules. The archive is `$DEPLOY_DIR/secrets/$PROJECT/deploy-local.log`. `$PROJECT` comes from `--project`, `--set deployment.project_name`, or the saved project, and `$DEPLOY_DIR` honors `--set deployment.deploy_dir`. A symlinked `secrets/` or project directory is refused, and the log file must be an owned single-link regular file before its mode is changed or a partial tail is repaired. The directory is created and `fchmod`'d to 0700 before the 0600 file is opened. `--events` owns the bus. `--json` owns the bus only for deploy or a top-level call; `status`, `backup`, and the other subcommands keep their own `--json`. A non-interactive `--mode` plus exactly one `--secret-file`, and no installer-owned flag, validates the key before Docker and writes `secret_resolved` and `DOCKER_UNREACHABLE` only when Docker cannot be reached. `--events` combined with `--config`, `--set`, or another installer-owned flag is refused before any log write. `--print-config` stays on the read-only exporter. `--events` without `--dry-run` still refuses a live deploy with exit 2 after the preflight log exists. Live installer output is not yet wired through this slice.

#### Events channel and 10 Hz fallback (DL-55)

`--events` and `--json` write only NDJSON v1 to stdout. Human text goes to stderr. NDJSON records are emitted immediately. Human redraws, including the interactive `tui_spinner`, a task-end clear, the next task start, and the final `close()` drain, stay at or below 10 Hz. The deadline is updated after the redraw is written. The spinner tick is 100 ms, and each forced frame waits out the rest of that interval instead of burst-draining earlier queued frames at the same timestamp. Only consecutive `progress()` frames that share both phase and kind are coalesced. Ordinary `ok`, `note`, `warn`, and troubleshooting lines are kept even when they share an event name. Terminal, error, and phase-change frames are retained and drawn in order on a later tick, `flush_ui()`, or the paced final `close()` drain. Drain and flush share the writer lock, and a nested flush cannot make `close()` index an empty frame. A queued frame is not drawn by a background timer; a long quiet caller, such as a later download card, must call `flush_ui()` or `close()` to release it. Below 60 columns, `NO_COLOR`, `TERM=dumb`, and a non-tty stream use plain output. `NO_COLOR` selects that plain shell mode even when the terminal is wider than 60 columns. Plain output strips ANSI, CSI (including `>` and colon parameters), OSC, nF sequences such as `ESC ( B`, terminated DCS/SOS/PM/APC, C1 controls, and two-byte finals in `ESC 0` through `ESC ~`, including `ESC 7`, `ESC 8`, `ESC c`, `ESC =`, and `ESC >`. An unterminated DCS, SOS, PM, or APC sequence drops only its two-byte introducer and keeps the following diagnostic text. Nested escapes are stripped until no escape remains. The shell spinner does not emit cursor-hide or erase controls in plain mode. Those controls are removed before the final secret check, including when an escape splits a secret, and the streaming redactor holds an incomplete escape and a secret prefix that is still separated by escapes, so the value is shown as `<redacted>`. Accepted secret values shorter than 8 characters are covered the same way. A failed final stderr write still closes the private log descriptor. Wrapping uses East Asian display width, expands tabs at the current display column before wrapping, measures the stderr terminal when `COLUMNS` is unset, zero, or not a number, and does not split a wide character. The shell failure tail starts after the three-column rail. A failed task log tail is decoded with replacement characters, stripped, and wrapped to the terminal width. stderr and the mode 0600 log show `<redacted>`. Direct `./deploy-local.sh download` re-enters the built script only when the later download adapter marker is present. `watch` and `hub` are not dispatched by this slice. Without that marker, `download` falls through to the existing command handler.

#### Download and pull planning (DL-12)

`sh_10_wizard.sh` is outside this card. It still downloads Compose templates with `curl` and still pulls images inside `docker compose up`. The new commands do not replace that path.

`./deploy-local.sh download --url <url> --dest <file>` streams through an exclusive lock and a private sibling `.part` file. The lock inode stays in place after the download finishes. `--expected-length` and `Content-Length` are both checked, including zero. The URL userinfo, query, and fragment, including `X-Amz-Signature`, are not written into progress events. Each `compose.progress` record carries `bytes_per_sec` and `current`, and `total` is null when Content-Length is absent. A failed download does not rewrite the destination, change its mode or inode, or replace a pre-existing `.restore` sibling. The body must be a YAML mapping with a `services` mapping. A list, a captive-portal HTML page, or a mapping without `services` is rejected before `os.replace`, and the previous destination stays in place. `--events` writes the progress records as NDJSON on stdout.

`./deploy-local.sh download plan-pull --images <image> --services <image=service> --policy <always|missing|never> --pinned <file> --local <file>` prints a JSON plan. `docker compose pull` receives the Compose service name, not the image reference. `--candidate <file>` adds `-f <file>` to the planned pull, and a retry repeats that argv unchanged. `--platform` requires positive platform evidence before a local image counts as present. `platform_digest` accepts only a `RepoDigests` `sha256` value, parses the repository name after the last slash, requires `Os` and `Architecture` when a platform is requested, and refuses a bare image `Id` or an ambiguous digest. Digest selection happens before the pull plan. Legacy Compose without `--policy` keeps a present local image. Policy `never` keeps a verified local image or refuses the plan, and it does not emit `pull --policy never`.

A pull is omitted, and `up_argv` gains `--pull never`, only when every image has a real `sha256:` digest, `drift` is exactly false, and the image is present locally. A missing or invalid pin, a drifted pin, or an absent image still pulls. The helper retries a service pull three times and never deletes containers. The wizard does not call that helper and does not read `up_argv`.

#### Pinned lifecycle start (DL-126)

`./deploy-local.sh download up` takes the same options as `plan-pull` and is the only command that executes the plan. `plan-pull` still prints JSON and never runs Docker; `--execute` is not accepted. `--help-text`, `--platform`, and `--candidate` are accepted by both commands. Download progress, bounded retries, digest-first `@sha256` candidate compose, and the legacy Compose fallback stay as described above: a candidate service image may be pinned as `@sha256:<digest>`, `compose pull` still receives the service name, and Compose without `--policy` omits `--policy` and `--platform`.

The lifecycle refuses to start unless the checked image set, the `--services` map, and, when `--candidate` is set, every candidate service and `depends_on` dependency describe the same project. A local JSON string is rejected. A matching pin starts with `--pull never` only when the local record carries the same `sha256` digest as the pin; a different local digest, or a mutable tag with no local digest, is refused before Compose runs. When every image matches, `download up` issues zero pulls and runs `docker compose up -d --pull never`.

`--policy never` keeps a present local image or refuses a missing one, then runs `up -d --pull never`, so a service `pull_policy: always` cannot contact a registry. A mixed set, a kept local image, or any other non-bypass start pulls only the services that need it and then runs `up -d --pull missing`. The global `--pull never` bypass stays reserved for an all-matched pin set. `--pull` on `up` overrides the service pull policy. Without `--candidate`, the command acts on the Compose project in the current directory and does not add `-p` or `--project-directory`. Docker stdout is redirected to stderr so the JSON result on stdout stays parseable. The interactive `sh_10_wizard.sh` installer is outside this write set.
