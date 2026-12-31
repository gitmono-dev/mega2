English · [中文](install-integration-test.zh.md)

# Mega2 & MegaUI Installation and Integration Testing Guide

This guide is intended for developers performing installation acceptance, release qualification, and integration regression testing for `mega2` and `megaui`. It covers installing the stack with [`deploy-local.sh`](../../deploy-local.sh) at the repository root and testing the **Mega2 engine**, the **MegaUI browser workspace**, **cross-layer permissions and degradation**, and **installer lifecycle operations**.

> **Naming & Mode Notes:**
> - The installer script at the repository root is named `deploy-local.sh` (with a hyphen).
> - `deploy-local.sh` supports both the full workspace stack (`megaui`, running Mega2 in `review` mode) and the storage-only stack (`storage-only`, running Mega2 in `trunk` mode without a Web UI). This guide uses the full `megaui` stack as the primary test path and covers `storage-only` differences explicitly.
> - All paths, ports, environment variables, commands, and API behaviors in this guide are verified against the current `mega2` and `megaui` source trees. Run write tests and `wipe` **only on a disposable test instance**—never against production data.

---

## 1. Test Matrix & Prerequisites

### 1.1 Coverage Matrix

| Dimension | Covered Combinations | Notes |
|---|---|---|
| **Platform & Networking** | `macOS + OrbStack` / `Linux + Docker` | macOS uses `*.orb.local` DNS for RustFS; Linux runs `mega2`, `megaui-next`, and `megaui-collab` with `network_mode: host` on `127.0.0.1` |
| **Deployment Mode** | `megaui` (full workspace, 8 services) / `storage-only` (5 services) | `megaui` enables `push_policy = "review"`; `storage-only` runs `trunk` single-branch mode |
| **Access Mode** | Loopback only (`127.0.0.1`) / Other devices LAN HTTPS (Nginx + private CA) | **Key difference**: the default loopback stack sets `MEGA_CEDAR__ENFORCEMENT=off` and development collab mode; the LAN HTTPS stack sets `MEGA_CEDAR__ENFORCEMENT=enforce`, disables anonymous Git, and enables WebSocket `/collab` authz |
| **Authentication Mode** | Local auth (`legacy`/`local`, default) / Feishu enterprise SSO (`enterprise`/`feishu`) | Feishu-gated admin pages (`/admin/groups`, `/admin/code-admins`, `/admin/push-queue`, `/admin/notifications`) are only available in Feishu mode |

### 1.2 Priority Levels

- **P0 (Core Required)**: Must pass for every installer verification, release gate, and core integration check.
- **P1 (Extended / Optional)**: Covers LAN HTTPS, Feishu SSO, OCI chunk cap, Artifacts, Agent Traces, Libra CLI, and custom data directories; execute based on change scope or target environment.

### 1.3 Required Developer Tools

| Tool | Purpose | Verification Command |
|---|---|---|
| Docker + Compose v2 | Container orchestration and image pulls | `docker version && docker compose version` |
| OrbStack (macOS only) | Resolves `*.orb.local` DNS (direct RustFS presigned downloads) | `docker context ls` / confirm OrbStack is running |
| Python 3 & OpenSSL | Wizard config rendering, self-tests, and private CA / leaf certs | `python3 --version && openssl version` |
| `curl` & `jq` | HTTP API, OpenAPI, healthcheck verification, and JSON parsing | `curl --version && jq --version` |
| `git` & `git-lfs` | Smart HTTP / SSH clone/push and LFS verification | `git --version && git lfs version` |
| `ssh` / `ssh-keygen` | Git SSH and Traces SSH verification | `ssh -V` |
| `libra` (optional) | `libra mega2 browser` and Traces interop testing | `libra --version` |
| `lsof` / `ss` / `ip` | Port listener detection and Linux NIC discovery (`iproute2` on Linux) | `command -v lsof ss` |

### 1.4 Default Ports, URLs, and Credentials

| Item | Local Loopback Default (macOS / Linux) | LAN HTTPS Default (Nginx Gateway) | Notes |
|---|---|---|---|
| **Compose Project Name** | Default `mega2` (or configured `deployment.project_name`; legacy/second-stack isolation may use `mega2-megaui-macos` / `mega2-megaui-linux` / `mega2-macos` / `mega2-linux`) | Same | Determines `$DEPLOY_DIR/secrets/<project>/` state directory (`DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"`) |
| **MegaUI Web** | `http://127.0.0.1:7001/en/signin` | `https://<host>:8443/en/signin` | `megaui-next` container |
| **MegaUI Collab WS** | `ws://127.0.0.1:7002` (health: `http://127.0.0.1:7002/health`) | `wss://<host>:8443/collab` (same-origin proxy) | Gateway requires `Upgrade: websocket` (returns `426` otherwise) |
| **Mega2 HTTP / Git / OCI** | `http://127.0.0.1:9000` | `https://<host>:9443` | Serves `/api/v1/*`, `/v2/*`, and Git Smart HTTP |
| **Mega2 Git SSH** | `ssh://git@127.0.0.1:2222/project` | `ssh://git@<host>:2222/project` (internal port shifts to `12222` or `12223`) | Enabled via wizard (`megaui` defaults enabled; `storage-only` defaults disabled) |
| **RustFS S3 Endpoint** | macOS: `http://mega2-rustfs.orb.local:9000`<br>Linux: `http://127.0.0.1:29000` | `https://<host>:10443` | Host in artifact presigned URLs is part of the SigV4 signature—**never rewrite it** |
| **Postgres / Redis** | Linux publishes `127.0.0.1:15433` / `16380`; macOS internal network only | Loopback / internal only (never exposed via gateway) | Mega2 uses DB `mega2`; MegaUI uses DB `megaui` on the same Postgres |
| **Default Test Account** | Username `tester` / Email `tester@mega2.local` | Same (password auto-generated; redacted as `<redacted>` in wizard output) | Credentials saved to `~/.mega2/secrets/<project>/test-account.json` |
| **Default Cedar Admin** | `MEGA_MONOREPO__ADMIN` default user `mega2` (default root group: `admin`) | Same (editable in wizard) | **Important**: MegaUI maps the user's Better Auth **Name** as the Mega2 actor; repo ACL `admins` expects a group name (such as `admin`) |

---

## 2. Phase 0: Pre-Install Offline Self-Tests

Before launching any containers, run both built-in offline checks from `/Volumes/Data/mega2` to validate the wizard logic, all four Compose overlays, and TLS generation.

### `T-PRE-01` (P0): Installer Built-in Unit Tests (`--self-test`)

- **Purpose**: Validate CLI argument parsing, environment variable validation, path normalization, port conflict checks, Compose override generation, and mocked test-account provisioning.
- **Command**:
  ```bash
  cd /Volumes/Data/mega2
  ./deploy-local.sh --self-test --strict-engine
  ```
- **Expected Result**:
  - Exits `0` with all built-in test cases passing and no unexpected errors;
  - On a Docker Compose host, `--strict-engine` requires `compose-override` to execute and rejects an unavailable engine with a non-zero exit; output must contain zero lines matching `^skip[ :]`;
  - The plain `./deploy-local.sh --self-test` command remains available for developer machines without an engine, but CI and release qualification must use `--strict-engine`;
  - Does not create real deployment state under `~/.mega2` or start containers.

### `T-PRE-02` (P0): Offline Gateway & TLS Self-Test for All Four Stacks (`--self-test-gateway`)

- **Purpose**: Without requiring a running Docker daemon, validate Compose rendering, bind audits, gateway overlays with and without SSH, private CA and 397-day leaf certificates (IP + DNS SAN), CA reuse, and scoped ingress teardown across all four `macOS`/`Linux` × `megaui`/`storage-only` combinations.
- **Command**:
  ```bash
  cd /Volumes/Data/mega2
  ./deploy-local.sh --self-test-gateway
  ```
- **Expected Result**:
  - Exits `0`;
  - All checks using `docker compose` CLI, `python3`, and `openssl` pass across all four stacks;
  - The Linux `repository-gates.yml` job runs `bash -n deploy-local.sh`, this gateway check, `./deploy-local.sh --self-test --strict-engine`, and `python3 -I -B -m unittest discover -s scripts/tests -p 'test_*.py'` after Docker is available.

---

## 3. Phase 1: Installation & Configuration via `deploy-local.sh`

### 3.1 `deploy-local.sh` Invocations & Environment Variables

**Common Invocations:**

```bash
./deploy-local.sh                        # Interactive mode menu, downloads official Compose for OS
./deploy-local.sh megaui                 # Preselect megaui full stack (downloads official Compose)
./deploy-local.sh storage-only           # Preselect storage-only stack
./deploy-local.sh ./macos-orbstack-megaui-compose.yml   # Use local Compose file (recommended offline/local dev)
./deploy-local.sh https://.../compose.yml               # Download from custom URL
curl -fsSL https://raw.githubusercontent.com/gitmono-dev/mega2/main/deploy-local.sh | bash  # Pipe mode (reads wizard input from /dev/tty)
```

**Supported Environment Variables:**

| Variable | Default | Description |
|---|---|---|
| `MEGA2_DEPLOY_LANG` | Unset (shows language menu) | Set `zh` or `en` to skip the language prompt |
| `MEGA2_COMPOSE_REF` | `main` | Official Compose download branch or tag |
| `MEGA2_COMPOSE_BASE_URL` | `https://raw.githubusercontent.com/gitmono-dev/mega2/<ref>` | Custom Compose download base URL |
| `MEGA2_DEPLOY_DIR` | `$HOME/.mega2` | Root directory for state, Compose files, secrets, CA, and logs |
| `MEGA2_DEPLOY_PULL_POLICY` | `always` | Image pull policy: `always`, `missing`, or `never` |
| `MEGA2_DATA_DIR` | Unset (Docker named volumes) | Host root directory for bind mounts (`rustfs`, `postgres`, `redis`, `mega2`) |
| `MEGA2_RUSTFS_DIR` / `MEGA2_POSTGRES_DIR` / `MEGA2_REDIS_DIR` / `MEGA2_MEGA2_DATA_DIR` | Unset | Override individual host bind paths (mounted to `/data`, `/var/lib/postgresql`, `/data`, `/var/lib/mega2`) |
| `MEGA2_TEST_ACCOUNT` | `true` for new non-Feishu MegaUI; `false` otherwise | Provision default test account with `/project` write permission |
| `MEGA2_TEST_USER` / `MEGA2_TEST_EMAIL` | `tester` / `tester@mega2.local` | Test account username and sign-in email |
| `MEGA2_TEST_PASSWORD` | Empty (auto-generated) | Test account password (8–128 chars); existing retained volumes skip update if password differs |
| `MEGA2_TEST_SSH_PUBKEY` | Empty | Public key file path or key string; automatically bound to the test account |
| `MEGA2_SSH_ENABLED` | `true` for new MegaUI; `false` for storage-only | Enable and expose Mega2 SSH service |
| `MEGA2_SSH_PORT` | `2222` | 1024–65535 (no leading zero), checked for conflicts before applying |
| `MEGA2_OCI_MAX_LAYER_SIZE` | `1G` | Max OCI upload chunk/body limit (1 MiB–64 GiB, e.g., `512M`, `4G`; sets `[oci].max_upload_chunk_bytes`) |
| `NO_COLOR` | Empty | Non-empty disables terminal colors (`TERM=dumb` or <60 cols switches to line-by-line plain mode) |

---

### `T-INST-01` (P0): Interactive 3-Step Standard Install (`megaui` Full Stack + Loopback)

- **Prerequisites**: Docker Engine (OrbStack on macOS) is running; ports `7001`, `7002`, `9000`, `2222` (plus `15433`, `16380`, `29000` on Linux) are free.
- **Steps**:
  1. Start the wizard from the `mega2` repository root (macOS example below; use `./linux-megaui-compose.yml` on Linux):
     ```bash
     cd /Volumes/Data/mega2
     MEGA2_DEPLOY_LANG=en ./deploy-local.sh ./macos-orbstack-megaui-compose.yml
     ```
  2. **Step 1 (Deployment content)**:
     - Verify the **Mega2 + MegaUI Web workspace** deployment is preselected.
     - Open **Application settings** and confirm the exact submenu options: **Done editing application settings**, **Site name** (default `Mega`), **Google sign-in**, **GitHub sign-in**, **Email** (`test` defaulting to `noreply@mega2-local.test`, `smtp` defaulting to port `587`, `resend`), **Administrator emails** (maps to `MEGAUI_SYSTEM_ADMIN_EMAILS`; press Enter to skip or enter emails), **AI API**, **Test account** (enabled by default; allows password/SSH key config), and **Git SSH service** (enabled by default on port `2222`). Add an admin email you plan to sign up with later (e.g., `admin@mega2.local`), and keep Test account and Git SSH enabled.
     - Choose **Continue to OCI and Artifact settings**: keep **OCI Registry** enabled (default `1G` chunk cap) and **Artifact storage** enabled; leave volumes on their default named-volume setting.
  3. **Step 2 (Access)**: Select **This device only · loopback**.
  4. **Step 3 (Review and apply)**:
     - Choose **View configuration details** to inspect project name, images, pull policy, volumes, OCI/Artifacts toggles, exposed ports, and SSH settings.
     - Confirm and apply installation; wait for pulls, container health checks, and test-account provisioning to finish.
- **Expected Result**:
  - Progress tasks complete cleanly with exit code `0`;
  - Final stdout summary displays MegaUI Web (`http://127.0.0.1:7001`), Mega2 API/Git (`http://127.0.0.1:9000`), SSH (`ssh://git@127.0.0.1:2222/project`), and the `tester` / `tester@mega2.local` summary panel with `<redacted>` password/token plus the private `~/.mega2/secrets/<project>/test-account.json` file path;
  - The installer automatically grants `tester` `/project` push permission in Mega2 by reading `/.mega_cedar.json` and merging a CL (when test-account provisioning is active), and prints the exact full `docker compose` log command.

### `T-INST-02` (P0): Post-Install Container Health, Artifacts Layout & Readiness Check

- **Important**: `deploy-local.sh` generates `$DEPLOY_DIR/secrets/$PROJECT/deploy-local.compose.yml` (where `DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"` and `PROJECT` is the actual project selected by the installer—default `mega2` for fresh installs, or the configured/isolated project printed in the installer's summary/log command) as the standalone sanitized private Compose file (with per-service `env_file` `format: raw` entries and any external HTTPS gateway already folded in). Always pass `-p "$PROJECT"`, `--project-directory`, and **only** `-f "$SECRETS/deploy-local.compose.yml"` (matching the log command printed by the installer) for `ps`, `logs`, `stop`, `start`, `config --quiet`, and `down`. Do **not** pass or fall back to the base Compose template (`$BASE_COMPOSE`), and do **not** re-append `gateway.json`, as explicit `environment:` entries in the template would override `env_file`. Always require `"$SECRETS/deploy-local.compose.yml"` and stop immediately if it is missing or its project evidence does not match `"$PROJECT"`.
- **Steps**:
  1. Resolve `DEPLOY_DIR` and the actual selected `PROJECT`, verify `"$SECRETS/deploy-local.compose.yml"` and its project evidence, assemble `COMPOSE_ARGS`, and inspect containers, generated files, and install logs:
     ```bash
     DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
     # Set PROJECT to the actual project selected/printed by deploy-local.sh (default: mega2)
     PROJECT="${PROJECT:-mega2}"
     BASE_COMPOSE=/Volumes/Data/mega2/macos-orbstack-megaui-compose.yml   # linux-megaui-compose.yml on Linux
     SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
     test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
       "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     [ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
       "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
     COMPOSE_ARGS=(--project-directory "$(dirname "$BASE_COMPOSE")" -p "$PROJECT" -f "$SECRETS/deploy-local.compose.yml")

     docker compose "${COMPOSE_ARGS[@]}" config --quiet
     docker compose "${COMPOSE_ARGS[@]}" ps -a
     ls -la "$DEPLOY_DIR"/
     ls -la "$SECRETS"/
     ls -lt "$DEPLOY_DIR/logs/" | head -n 5
     ```
  2. Verify test-account secret file permissions and structure:
     ```bash
     ls -l "$SECRETS/test-account.json"
     jq '{username, email, project_path, ssh_key_added, has_password: (.password|length>=8), has_token: (.http_token|length>0)}' \
       "$SECRETS/test-account.json"
     ```
  3. Verify Web, Collab, and Mega2 health/schema endpoints:
     ```bash
     curl -fsS http://127.0.0.1:7001/api/health | jq .
     curl -fsS http://127.0.0.1:7002/health | jq .
     curl -fsS http://127.0.0.1:9000/api/v1/status && echo ""
     curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9000/api/openapi.json
     ```
- **Expected Result**:
  - `postgres`, `redis`, `rustfs`, `rustfs-init`, `mega2`, `megaui-collab`, and `megaui-next` are all `Up (healthy)`; `website-db-init` completed one-shot with `Exited (0)`.
  - `$SECRETS/test-account.json` (`$DEPLOY_DIR/secrets/$PROJECT/test-account.json`) has mode `0600`, `has_password: true`, `has_token: true`, and `project_path: "/project"`.
  - `$DEPLOY_DIR/logs/deploy-local-*.log` records the full installation output.
  - `:7001/api/health` returns HTTP `200` `{"status":"healthy",...}`; `:7002/health` returns `{"ok":true,"service":"megaui-collab",...}`; `:9000/api/v1/status` returns `"http ready"`; `:9000/api/openapi.json` returns `200`.

### DL-07 · Credential checks

Check `$DEPLOY_DIR/secrets/$PROJECT/` (`0700`) and each service `env_file` (`0600`) generated by interactive install (which auto-generates random secrets), and verify no secrets appear in Redis or Nginx. Exercise the `$%@` special-character credential check (one DSN encoding pass and raw RustFS values) through `scripts/tests/test_secrets_mgr.py` (`test_dl07_encode_once_raw_s3`). Confirm control characters and unmanaged nonempty volumes (including retained template bind mounts, Compose long-form local bind `volume.subpath` resolved to `device/subpath` where invalid or symlinked subpaths fail closed with `UNMANAGED_VOLUME`/`UNSAFE_BIND`, custom named volumes, and `external: true` volumes—which are never removed by `docker compose down -v`, so `wipe` refuses them with `UNMANAGED_VOLUME` and `create` treats them as existing data) fail before writes, while confirmed `wipe` preflights all existing live credential files (including `website-db-init.env`), stages and validates the full generation privately before `docker compose down -v`, verifies volume absence, and then publishes the validated generation via per-file atomic replacement under the installer locks and retires obsolete service files (rolling back on handled errors or `INT`/`TERM` before discarding recovery data; after an abrupt interruption such as power loss or `SIGKILL`, verify the complete generation and any preserved recovery backup before retrying), and `ensure_project_secrets` `storage-only` → `megaui` transitions generate new web credentials without bypassing volume-bound PG/RustFS guards (while the interactive wizard retains its `STACK_MODE_MISMATCH` isolation guard). Also verify interactive summary panels redact test-account password and HTTP token to `<redacted>` while retaining the private credential file path.

```bash
python3 -I -B -m unittest discover -s scripts/tests -p 'test_secrets_mgr.py' -k '*.test_dl07_*'
```

### DL-33 · Credential checks

Preserve the historical base Compose template, `deploy-local.compose.yml`, `gateway.json`, `test-account.json`, and random key files (`rustfs-secret`, `rustfs-access`, `postgres-password`, `admin-token`, `auth-secret`, `collab-token`, `mail-token`, `push-token`). Verify `--dry-run` and `--print-config` in `secrets_mgr.cli` preserve file contents without creating project directories, verify top-level `./deploy-local.sh` wiring (`./deploy-local.sh --non-interactive --mode=storage-only --regenerate-secrets` regenerates 32-byte secrets on empty volumes and refuses retained volumes with `ROTATION_REQUIRED`, while `./deploy-local.sh --non-interactive --dry-run` fails closed with zero writes to `secrets/` on a rejected legacy probe or conflict and keeps clean previews working), and verify `--dry-run` validates before and after the read-only authentication probe (non-loopback PG password auth rejecting `trust` bypass and indeterminate rules including unverified `hostssl`/`hostnossl`/`hostgssenc`/`hostnogssenc` entries, candidate-key RustFS auth without mutating persistent aliases, and auxiliary credentials including `BEGIN READ ONLY` PostgreSQL queries with zero persistent writes for `test-account.json`—requiring a complete `username`/`email`/`password`/`http_token` record when present during first `megaui` adoption and verifying that both `password` (`megaui` `user`/`account` scrypt) and `http_token` (`mega2` `access_token` active non-expired token) resolve to the same non-banned user (`name`, else email local part before `@`) while refusing multi-user shared tokens with `LEGACY_AUTH_UNPROVEN`, and enforcing that saved `.env`, inline Compose, `gateway.json`, and runtime DSNs target the service's own database (`mega2`, `megaui`, or `postgres`) and expected port (published Postgres port for loopback hosts, `5432` for `postgres`) or refuse with `CREDENTIAL_CONFLICT`). Simulate contradictory `--dry-run` / `--set deployment.dry_run=false` arguments in either order, mixed `--regenerate-secrets` + `--unset <persisted key>` (`CONFLICTING_ARGUMENT`), unknown `secrets_mgr.main` subcommands or unscoped flags, duplicate YAML mapping keys, unsafe base-template `env_file` entries (`UNSAFE_CREDENTIAL_FILE` / `UNSUPPORTED_LEGACY_FORMAT`), conflicting Compose `environment` website credentials, partial `test-account.json` records during first `megaui` adoption (`LEGACY_AUTH_UNPROVEN`), partial interrupted `.env` writes and incomplete-generation saved-vs-legacy `CREDENTIAL_CONFLICT` on retry, failed rollback on `megaui-next.env` leaving an incomplete marker, disappeared legacy sources between staging and commit, ambiguous baselines, or failed probes and confirm fail-closed refusal before publication (and verify pre-lock refusal of retained configured host binds—such as `paths.postgres_dir`/`paths.rustfs_dir` in saved `deploy-state.json`—completes before creating `install.lock` or project directories, whereas under-lock `ROTATION_REQUIRED` refusals on unrecognized/external or `driver_opts`-backed Compose volumes such as `shared_pg` under `--regenerate-secrets` acquire `install.lock` first and leave credentials and volumes unchanged). `keep` must reuse complete generations, `--regenerate-secrets` fails closed with `PROBE_FAILED` on Docker inventory failure during non-dry default-project selection, preserves non-random `WEB_SECRETS` (in `megaui` mode) and user-customized non-secret service fields/Compose overrides across `megaui-next.env`, `deploy-local.compose.yml`, and `gateway.json` while excluding prior-mode template defaults (such as `x-mega-gateway` `web` port differences and mode-specific `mega2` environment defaults like `MEGA_MONOREPO__PUSH_POLICY`, `MEGA_CONFIG`, `MEGA_OAUTH__WEBSITE_API_BASE_URL`, or `MEGA_GIT__PUSH_AUTH`) so cross-mode `storage-only` ↔ `megaui` regeneration succeeds cleanly in both directions without leakage (refusing conflicting user overrides, lossy overrides, or Compose `extends`, `include`, and YAML `<<` merge keys with `CREDENTIAL_CONFLICT` / `UNSUPPORTED_LEGACY_FORMAT`), `storage-only` regeneration atomically retires obsolete MegaUI `.env` files so subsequent `keep` succeeds cleanly, and an interrupted publication leaving `.generation.json` with `publication_pending` recovers cleanly via `finalize-staged` on a managed `keep` retry (while keeping incomplete adopted or pre-compose generations gated until verified).

```bash
python3 -I -B -m unittest discover -s scripts/tests -p 'test_*.py' -k '*.test_dl33_*'
```

### DL-84 · Credential checks

On simulated retained host-bind `PGDATA` (including loopback `trust` auth on `127.0.0.1` alongside non-loopback `scram-sha-256`, distinguishing transport/container disconnects vs explicit password rejection, resolving retained macOS `postgres:5432` and custom-port Linux endpoints from `deploy-local.compose.yml` alongside explicit `--set deployment.platform` / `--set ports.postgres` overrides, enforcing running-container `PGDATA`/mount identity before journaling and on resume, and refusing missing local consumer env files) and external PG backends (including explicit loopback endpoints without `postgres.env`, refusing ambiguous loopback external targets when `postgres.env` still exists on fresh rotation or resume, and `--secret-file database.external_mega2_url=...`, `--secret-file database.external_admin_url=...`), verify first-run pre-journal reachability/password-auth/admin checks refuse stopped containers (`PROBE_FAILED`) and `trust` backends (`ROTATION_LOGIN_FAILED`) before creating `secrets-rotation.pending.json` or issuing `ALTER ROLE`, that malformed argv with missing option values (such as `--deploy-dir --dry-run`) refuses before directory creation or backend calls, that fresh external rotation without an explicit business `--secret-file` refuses with `ROTATION_TARGET_MISSING`, that saved consumer DSNs (`mega2.env`, `megaui-next.env`, `megaui-collab.env`, `website-db-init.env`) with `password=`/`passfile=` query parameters refuse with `INVALID_PG_ADDRESS` before backend mutation and on recovery while preserving any pending `secrets-rotation.pending.json`, that `secrets-rotation.pending.json` is parent-directory `fsync`ed before `ALTER ROLE` (sending only a SCRAM-SHA-256 verifier, never plaintext in SQL), that interrupted `sync_dir` retries prevent premature `ALTER`, and that local rotation refuses non-local DSN targets before journaling. Verify sibling non-`PGDATA` binds under `/var/lib/postgresql` (e.g., `/var/lib/postgresql/conf` with `PGDATA=/var/lib/postgresql/18/docker`), nested named-volume `PGDATA` under a nonempty parent bind (`PGDATA=/var/lib/postgresql/data` and implicit `postgres:18.7-alpine3.24` `/var/lib/postgresql/18/docker` with `paths.postgres_dir` pointing to the parent), `paths.data_dir` (`MEGA2_DATA_DIR`) / `paths.postgres_dir` + `paths.rustfs_dir` retained non-`PGDATA` binds alongside a retained `PGDATA` bind (rotating only PostgreSQL credentials cleanly in both live and `--dry-run` runs while named-volume PostgreSQL alongside retained `paths.rustfs_dir` still refuses with `ROTATION_REQUIRED`), unmounted custom `PGDATA=/srv/pg` alongside a retained `paths.postgres_dir` (refusing unknown mount fallback), and mixed binds with named-volume PostgreSQL still refuse offline `--regenerate-secrets` with `ROTATION_REQUIRED`, whereas a sole retained PG18 bind at `/var/lib/postgresql/18/docker` without `paths.postgres_dir` qualifies for live rotation (refusing `PROBE_FAILED` when the container is stopped and rotating cleanly against a running password-authenticated container), and missing `postgres.env` alongside saved loopback or external business DSNs without a business `--secret-file` refuses with `ROTATION_TARGET_MISSING` without overwriting files. Also verify `external_pg` pins explicit port/`:5432` and clears `PGPORT` from the environment, and selective external recovery reruns (after WAL cleanup with `postgres.env` absent and unrotated `@postgres:5432` consumers coexisting) exit cleanly without altering files. Interrupt after commit and repeat from the repository root with the original `MEGA2_DEPLOY_DIR`, `-p`, `--mode`, and external `--secret-file` options (and verify idempotent recovery reruns for both local and external generations after WAL cleanup), confirming concurrent recovery callers (both checkout recovery without `--regenerate-secrets` and bundle/pipe recovery via `./deploy-local.sh --non-interactive --regenerate-secrets --set deployment.resume_secrets_rotation=true --set deployment.project_name=... --mode ...`) where one finishes under `install.lock` before the second acquires it leave `ALTER ROLE` at 1 with the committed password preserved and zero third password, inconclusive `PROBE_FAILED` on resume preserves the journal with zero admin writes, external maintenance password drift before pre-commit retry refuses with `CREDENTIAL_CONFLICT` without re-issuing `ALTER`, `adopted` metadata survives interrupted publication and subsequent `preflight`, atomic publication occurs after password-verified login with no third password, fail-closed blocking of wizard/`prepare`/dangling-symlink bypasses (with wizard error text pointing to the repository root, `-p`/`--mode`/`MEGA2_DEPLOY_DIR`, and without `--regenerate-secrets`), pending-WAL inline-consumer refusal retaining the WAL until canonical managed-`.env` bindings are restored (without running the blocked normal wizard), CLI `--dry-run` and `--print-config` redact all secret values (`--dry-run --set deployment.dry_run=false` rejected) with zero writes, and removal of the pending record. See also [the live rotation procedure](../deployment.md#rotating-postgresql-credentials-with-retained-data).

```bash
# Unit suite (run from repository root)
python3 -I -B -m unittest discover -s scripts/tests -p 'test_secrets_rotation_pending.py' -k '*.test_dl84_*'

# Crash recovery for retained host-bind PGDATA (run from repository root; reuse original MEGA2_DEPLOY_DIR, -p "$PROJECT", --mode "$MODE"; omit --regenerate-secrets)
MEGA2_DEPLOY_DIR="$DEPLOY_DIR" python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE"

# Crash recovery for external PostgreSQL (run from repository root; reuse original MEGA2_DEPLOY_DIR, -p "$PROJECT", --mode "$MODE", and external DSN --secret-file options)
MEGA2_DEPLOY_DIR="$DEPLOY_DIR" python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE" \
  --secret-file database.external_mega2_url=/private/external-mega2-dsn \
  --secret-file database.external_admin_url=/private/external-admin-dsn
```

### `T-INST-03` (P1): Co-Testing Local-Built Images (`MEGA2_DEPLOY_PULL_POLICY=missing`)

- **Purpose**: Verify co-testing unpublished `mega2` and `megaui` builds using a matching custom tag without `pull_policy: always` overwriting them with remote `latest`.
- **Steps**:
  1. Build all images from the source checkouts using a shared tag (e.g., `dev-local`—all three MegaUI images must match the same commit):
     ```bash
     # In /Volumes/Data/mega2
     docker build -t genedna/mega2:dev-local .
     # In /Volumes/Data/megaui
     docker build -f apps/web/Dockerfile --target runner -t genedna/megaui:dev-local .
     docker build -f apps/web/Dockerfile --target db-init -t genedna/megaui-db-init:dev-local .
     docker build -f apps/collab-server/Dockerfile -t genedna/megaui-collab:dev-local .
     ```
  2. Run the installer with `MEGA2_DEPLOY_PULL_POLICY=missing` (or `never`):
     ```bash
     cd /Volumes/Data/mega2
     MEGA2_DEPLOY_PULL_POLICY=missing ./deploy-local.sh ./macos-orbstack-megaui-compose.yml
     ```
  3. In Step 1 choose **Edit images**, enter the `dev-local` tags, and apply.
- **Expected Result**:
  - The installer does not pull remote `latest` over the local builds;
  - `secrets/<project>/deploy-local.compose.yml` pins the `dev-local` tags and `missing` pull policy, and all services start healthy from the local images.

### `T-INST-04` (P1): Custom Host Volume Directories & Port Conflict Handling

- **Steps**:
  1. Occupy `7001` or `9000` temporarily (e.g., `python3 -m http.server 7001 --bind 127.0.0.1 &`) and launch the installer with `MEGA2_DATA_DIR`:
     ```bash
     TMP_DATA=$(mktemp -d)
     MEGA2_DATA_DIR="$TMP_DATA" ./deploy-local.sh ./macos-orbstack-megaui-compose.yml
     ```
  2. Inspect **Volumes** in Step 1, then complete Step 2 (access mode) and observe port conflict resolution right at the end of Step 2 (`access_step`, before Step 3 review).
- **Expected Result**:
  - Volumes menu displays `$TMP_DATA/{rustfs,postgres,redis,mega2}`; identical normalized host paths across services are rejected (operators should also avoid parent/child nested directories).
  - The installer detects the occupied port at the end of Step 2 and prompts for a free port before proceeding to Step 3 review; once reassigned, installation completes cleanly.
  - Note: if `megaui-collab` is moved off port `7002`, the installer sets `MEGA_COLLAB_BROWSER_URL=ws://127.0.0.1:<new_port>`.
  - Stop the temporary listener and clean up `$TMP_DATA` after testing.

### `T-INST-05` (P0): `storage-only` Mode Installation

- **Purpose**: Verify standalone `mega2` deployment (`trunk` mode) without MegaUI.
- **Steps**:
  1. Use a clean/disposable environment with the platform's storage-only Compose file (`macos-orbstack-storage-only-compose.yml` or `linux-storage-only-compose.yml`):
     ```bash
     cd /Volumes/Data/mega2
     ./deploy-local.sh ./macos-orbstack-storage-only-compose.yml
     ```
  2. Verify Step 1 displays **Cedar write administrators** and **Git SSH service** (disabled by default; optionally test enabling it), plus OCI and Artifact toggles. Compare Step 2 **This device only** (`push_auth=none`) vs **Other devices** (generates `push-token` secret and sets `push_auth=token`).
- **Expected Result**:
  - Only 5 services start: `postgres`, `redis`, `rustfs`, `rustfs-init`, and `mega2` (no `megaui-*` containers or `7001`/`7002` ports).
  - `mega2` runs with `MEGA_MONOREPO__PUSH_POLICY=trunk` and `MEGA_CEDAR__ENFORCEMENT=off`.
  - Even if SSH is enabled in Step 1, ordinary code SSH remains `MEGA_GIT__SSH_RECEIVE_PACK=false` (clone/fetch only).

### `T-INST-06` (P1): LAN / External HTTPS Installation & Private CA Trust

- **Purpose**: Verify external access over Nginx TLS, 397-day leaf cert, private CA, `MEGA_CEDAR__ENFORCEMENT=enforce`, and same-origin `/collab` WSS.
- **Steps**:
  1. Run `./deploy-local.sh ./macos-orbstack-megaui-compose.yml` (or Linux equivalent).
  2. In Step 2 select **Other devices · Nginx HTTPS**:
     - Select a discovered host IPv4 interface (e.g., `192.168.1.50`);
     - Enter `-` to use the IP directly, or a domain name (ensure client `/etc/hosts` or DNS resolves to that IP);
     - Review/customize gateway TLS ports: Web `8443`, Git/API `9443`, Objects `10443`, SSH `2222` (internal SSH defaults to `12222`, shifting to `12223` if `12222` conflicts with the external SSH port).
  3. Confirm and apply; resolve the active leaf certificate path from `deploy-local.compose.yml` and inspect both CA and leaf cert:
     ```bash
     DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
     PROJECT="${PROJECT:-mega2}"   # actual selected project from deploy-local.sh
     SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
     test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
       "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     [ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
       "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
     LEAF_CRT=$(jq -r '.. | objects | select(.target? == "/etc/mega-tls") | "\(.source)/server.crt"' "$SECRETS/deploy-local.compose.yml" | head -n 1)
     openssl x509 -in "$SECRETS/ca/ca.crt" -noout -subject -dates
     openssl x509 -in "$LEAF_CRT" -noout -subject -dates -ext subjectAltName
     ```
- **Expected Result**:
  - A project-labeled Nginx gateway container starts alongside the stack; `$LEAF_CRT` (`$SECRETS/tls-releases/<id>/server.crt`) has a ~397-day validity and SAN matching the chosen IP and optional domain.
  - Nginx mounts only the leaf certificate/key—**not** `ca/key.pem`.
  - Generated overrides enable `MEGA_CEDAR__ENFORCEMENT=enforce`, `MEGA_GIT__ANONYMOUS_ACCESS=false`, `MEGA_COLLAB_BROWSER_URL=/collab`, `MEGA_COLLAB_DEV_ALLOW_AUTHENTICATED=0`, `MEGA_COLLAB_AUTHZ_URL=.../api/internal/collab/access`, `S3_PUBLIC_URL=https://<host>:10443/mega2`, and `MEGA2_OCI_PUBLIC_URL=https://<host>:9443`.
  - Verify gateway security and CA trust (**note**: if you configured a domain instead of IP, `HOST` must be that domain rather than the IP):
    ```bash
    HOST=192.168.1.50   # use configured domain if one was provided
    curl --cacert "$SECRETS/ca/ca.crt" -fsS "https://$HOST:8443/api/health" | jq .
    curl --cacert "$SECRETS/ca/ca.crt" -fsS "https://$HOST:9443/api/v1/status"
    # /api/internal/* must be blocked externally (404)
    curl --cacert "$SECRETS/ca/ca.crt" -s -o /dev/null -w '%{http_code}\n' -X POST "https://$HOST:8443/api/internal/collab/access"
    # Non-WebSocket request to /collab must be rejected (426)
    curl --cacert "$SECRETS/ca/ca.crt" -s -o /dev/null -w '%{http_code}\n' "https://$HOST:8443/collab"
    ```

### `T-INST-07` (P1): Feishu Enterprise SSO Configuration & Wizard Interaction

- **Purpose**: Verify installer behavior when Feishu SSO is configured.
- **Important Fact**: Step 1's Application settings menu in `deploy-local.sh` does **not** include an interactive toggle to switch between local and Feishu auth (it offers Site name, Google sign-in, GitHub sign-in, Email, Administrator emails, AI API, Test account, and Git SSH service). Feishu mode is activated by supplying `AUTH_MODE=enterprise`, `AUTH_PROVIDER=feishu`, `FEISHU_APP_ID`, `FEISHU_APP_SECRET`, and `ENTERPRISE_OTP_HMAC_KEY` (43-char base64url, **non-rotatable once used**) in the Compose/override file. If using `FEISHU_PROVIDER=simulator` + `FEISHU_SIMULATOR_ORIGIN` for local testing, note that the shipped `apps/web/Dockerfile` builds with `NODE_ENV=production`, whereas simulator admission requires `NODE_ENV=development` or `test` (so simulator tests require a dev/test build rather than the official production image).
- **Steps**:
  1. Re-run `./deploy-local.sh <compose.yml>` against a Compose configuration that defines the Feishu auth variables.
  2. Observe Step 1 test-account handling and startup validation.
- **Expected Result**:
  - Detecting Feishu mode causes the installer to disable automatic `tester` test-account creation (`MEGA2_TEST_ACCOUNT` defaults off).
  - Supplying an invalid `AUTH_MODE`/`AUTH_PROVIDER` pair fails startup immediately: both `enterprise` without `feishu` and `maintenance` reject with `INVALID_AUTH_PROVIDER`, while an unknown `AUTH_MODE` with a valid provider rejects with `INVALID_AUTH_MODE`.

---

## 4. Phase 2: Mega2 Core & Optional Service Tests

This phase tests Mega2's protocols, HTTP APIs, and optional service surfaces by mode. Choose the setup block below that matches the stack under test (for LAN HTTPS, set `BASE`/`WEB` to `https://<host>:9443` / `https://<host>:8443`, `CURL_TLS=(--cacert "$SECRETS/ca/ca.crt")`, and `git config --global http.sslCAInfo "$SECRETS/ca/ca.crt"`):

**Setup A: `megaui` (`review` mode) common variables:**

```bash
BASE=http://127.0.0.1:9000      # LAN HTTPS: https://<host>:9443
WEB=http://127.0.0.1:7001       # LAN HTTPS: https://<host>:8443
WORK=$(mktemp -d)
DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
PROJECT="${PROJECT:-mega2}"     # actual selected project from deploy-local.sh
SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
  "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
[ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
  "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
CURL_TLS=()                     # LAN HTTPS: CURL_TLS=(--cacert "$SECRETS/ca/ca.crt")

TEST_EMAIL=$(jq -r '.email' "$SECRETS/test-account.json")
TEST_PASS=$(jq -r '.password' "$SECRETS/test-account.json")
TEST_TOKEN=$(jq -r '.http_token' "$SECRETS/test-account.json")
COOKIE_JAR="$WORK/tester.cookies"
AUTH=(-H "Authorization: Bearer $TEST_TOKEN")
GIT_AUTH_ARGS=(-c "http.extraHeader=Authorization: Bearer $TEST_TOKEN")

# Acquire browser session cookie for tester (used by review HTTP APIs)
jq -n --arg email "$TEST_EMAIL" --arg password "$TEST_PASS" '{email:$email,password:$password}' |
  curl -fsS "${CURL_TLS[@]}" -c "$COOKIE_JAR" -H "Origin: $WEB" -H 'Content-Type: application/json' \
    --data-binary @- "$WEB/api/auth/sign-in/email" | jq '.user | {name, email}'
```

**Setup B: `storage-only` (`trunk` mode) common variables:**

```bash
BASE=http://127.0.0.1:9000      # LAN HTTPS: https://<host>:9443
WORK=$(mktemp -d)
DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
PROJECT="${PROJECT:-mega2}"     # actual selected project from deploy-local.sh
SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
  "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
[ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
  "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
CURL_TLS=()                     # LAN HTTPS: CURL_TLS=(--cacert "$SECRETS/ca/ca.crt")

# Loopback uses push_auth=none (no push-token file); LAN/token stacks use secrets/<project>/push-token
if [ -f "$SECRETS/push-token" ]; then
  PUSH_TOKEN=$(tr -d '\r\n' < "$SECRETS/push-token")
  AUTH=(-H "Authorization: Bearer $PUSH_TOKEN")
  GIT_AUTH_ARGS=(-c "http.extraHeader=Authorization: Bearer $PUSH_TOKEN")
else
  AUTH=()
  GIT_AUTH_ARGS=()
fi
```

---

### `T-M2-01` (P0): Health, Status & OpenAPI / Swagger UI

- **Steps**:
  ```bash
  curl -i -sS "${CURL_TLS[@]}" "$BASE/api/v1/status"
  curl -fsS "${CURL_TLS[@]}" "$BASE/api/openapi.json" | jq '{openapi, title: .info.title, paths_count: (.paths | keys | length)}'
  curl -sS "${CURL_TLS[@]}" -o /dev/null -w '%{http_code}\n' "$BASE/swagger-ui/"
  ```
- **Expected Result**:
  - `/api/v1/status` returns HTTP `200` with JSON string `"http ready"` (note: the OpenAPI annotation says `text/plain`, while runtime returns JSON `"http ready"`).
  - `/api/openapi.json` returns `200` reflecting enabled routers (`OCI`, `Artifacts`, `Traces`, etc.).
  - `/swagger-ui/` is reachable (`200` or redirect).

### `T-M2-02` (P0): Git Smart HTTP (`review` Mode — Push Creates/Updates CL)

- **Prerequisites**: Running `megaui` stack with **Setup A** (`MEGA_MONOREPO__PUSH_POLICY=review`), valid `TEST_TOKEN`, and `/project` write permission for `tester`. Always place `"${GIT_AUTH_ARGS[@]}"` before the Git subcommand (`clone`/`ls-remote`/`push`) so authenticated LAN HTTPS stacks work cleanly.
- **Steps**:
  ```bash
  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" 'refs/cl/*' | sort > "$WORK/cl-before"
  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" 'refs/heads/*' | sort > "$WORK/heads-before"

  git "${GIT_AUTH_ARGS[@]}" clone "$BASE/project" "$WORK/review-clone"
  git -C "$WORK/review-clone" config user.name 'tester'
  git -C "$WORK/review-clone" config user.email "$TEST_EMAIL"
  printf 'review smoke %s\n' "$(date +%s)" > "$WORK/review-clone/m2-review.txt"
  git -C "$WORK/review-clone" add m2-review.txt
  git -C "$WORK/review-clone" commit -m 'test: review git http push'

  # Pushing HEAD:refs/heads/<branch> (or HEAD:refs/heads/main) enters the CL pipeline
  git -C "$WORK/review-clone" "${GIT_AUTH_ARGS[@]}" push origin HEAD:refs/heads/it-review-smoke

  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" 'refs/cl/*' | sort > "$WORK/cl-after"
  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" 'refs/heads/*' | sort > "$WORK/heads-after"
  comm -13 "$WORK/cl-before" "$WORK/cl-after"
  diff -u "$WORK/heads-before" "$WORK/heads-after"
  ```
- **Expected Result**:
  - Push exits `0` and reports the generated Change List reference (12-char link).
  - `comm -13` shows a new `refs/cl/<link>` entry.
  - `diff -u` confirms `refs/heads/*` did **not** advance (in `review` mode, pushing creates/updates a CL and only merging advances `main`).
  - Pushing an additional commit on the same branch/ref updates the existing open CL (an empty no-diff push is a no-op). Note: `mega2` classifies any non-`refs/tags` ref as a branch and has **no** separate Gerrit `refs/for/` parser.

### `T-M2-03` (P0): Git Smart HTTP (`storage-only` Mode — Direct Push to `main`)

- **Prerequisites**: Running `storage-only` stack (`T-INST-05`) with **Setup B**.
- **Steps**:
  ```bash
  git "${GIT_AUTH_ARGS[@]}" clone "$BASE/project" "$WORK/trunk-clone"
  git -C "$WORK/trunk-clone" config user.name 'Trunk Tester'
  git -C "$WORK/trunk-clone" config user.email 'trunk@mega2.local'
  printf 'trunk smoke %s\n' "$(date +%s)" > "$WORK/trunk-clone/m2-trunk.txt"
  git -C "$WORK/trunk-clone" add m2-trunk.txt
  git -C "$WORK/trunk-clone" commit -m 'test: trunk single commit'
  git -C "$WORK/trunk-clone" "${GIT_AUTH_ARGS[@]}" push origin HEAD:refs/heads/main

  # Verify non-main branches and client-side tag pushes are rejected (confirm server rejection & unchanged refs)
  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" > "$WORK/trunk-refs-before"
  ! git -C "$WORK/trunk-clone" "${GIT_AUTH_ARGS[@]}" push origin HEAD:refs/heads/feature-invalid 2>&1 | tee "$WORK/reject-branch.log"
  git -C "$WORK/trunk-clone" tag v0.0.1-client-reject
  ! git -C "$WORK/trunk-clone" "${GIT_AUTH_ARGS[@]}" push origin refs/tags/v0.0.1-client-reject 2>&1 | tee "$WORK/reject-tag.log"
  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" > "$WORK/trunk-refs-after"
  diff -u "$WORK/trunk-refs-before" "$WORK/trunk-refs-after"
  ```
- **Expected Result**:
  - Pushing `refs/heads/main` succeeds and advances `origin/main` directly (multi-commit pushes on a Monorepo subpath squash on the server, requiring `git fetch && git reset --hard origin/main` afterward).
  - Non-`main` branches and client tag pushes are rejected by the server protocol (not due to 401/TLS failure), and `diff -u` confirms remote refs remain unchanged.
  - Under `push_auth=token`, unauthenticated pushes return `401` and out-of-scope tokens return `403`.

### `T-M2-04` (P1): Monorepo Path Rules, Path Provisioning & ImportRepo

- **Purpose**: Verify subpath provisioning, path validation, `/third-party` ImportRepo lifecycle, and optional `Views` boundaries.
- **Steps** (on `storage-only` with **Setup B**):
  1. Provision a new subpath under an allowed root and test invalid paths:
     ```bash
     # POST /api/v1/path/provision is mounted in trunk/storage-only mode only
     curl -fsS "${CURL_TLS[@]}" -X POST "${AUTH[@]}" -H 'Content-Type: application/json' \
       -d '{"path":"/project/it-subpath"}' "$BASE/api/v1/path/provision" | jq .
     # Non-canonical path (.., trailing slash, or reserved .view/.filter) returns 400
     curl -sS "${CURL_TLS[@]}" -o /dev/null -w '%{http_code}\n' -X POST "${AUTH[@]}" -H 'Content-Type: application/json' \
       -d '{"path":"/project/../bad"}' "$BASE/api/v1/path/provision"
     ```
  2. Test ImportRepo under `/third-party` (allows branches and tags) and trunk cleanup endpoint:
     ```bash
     mkdir -p "$WORK/import-repo" && git -C "$WORK/import-repo" init -b main
     git -C "$WORK/import-repo" config user.name 'Importer'
     git -C "$WORK/import-repo" config user.email 'imp@mega2.local'
     echo "vendor" > "$WORK/import-repo/README.md"
     git -C "$WORK/import-repo" add README.md && git -C "$WORK/import-repo" commit -m 'import init'
     git -C "$WORK/import-repo" tag v1.0.0
     git -C "$WORK/import-repo" "${GIT_AUTH_ARGS[@]}" push "$BASE/third-party/demo-import.git" HEAD:refs/heads/main refs/tags/v1.0.0
     ```
- **Expected Result**:
  - `/api/v1/path/provision` returns `200` with `req_result: true` and `data.path: "/project/it-subpath"`; subsequent clone/push to `$BASE/project/it-subpath` succeeds (pushing scratch history to an uninitialized subpath without provisioning fails with `MONO_PATH_UNINITIALIZED`).
  - Malformed paths return `400`.
  - `/third-party/demo-import.git` accepts both branch and tag pushes (requiring a suitably scoped token under `push_auth=token`); `POST /api/v1/import-repo/remove` (`{"path":"/third-party/demo-import"}`) exists in trunk mode only and **requires scoped token auth** (returning `403` when unauthenticated even under `push_auth=none`).
  - Optional `Views` endpoints (`POST /api/v1/views`, `GET /api/v1/views?name=...`) mount only in trunk mode when `views.enabled=true` (disabled by default).

### `T-M2-05` (P0): Git SSH (`2222`) & Write Policy Verification

- **Prerequisites**: SSH enabled during install (default `2222`), local keypair (`~/.ssh/id_ed25519`), public key bound to `tester` via `MEGA2_TEST_SSH_PUBKEY`, MegaUI `Settings → SSH Keys`, or `/api/v1/user/ssh`.
- **Steps**:
  ```bash
  SSH_KEY="$HOME/.ssh/id_ed25519"
  SSH_HOST="127.0.0.1"   # use gateway IP/domain on LAN HTTPS
  GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes" \
    git clone "ssh://git@${SSH_HOST}:2222/project" "$WORK/ssh-clone"
  GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes" \
    git -C "$WORK/ssh-clone" fetch origin

  git -C "$WORK/ssh-clone" config user.name 'tester'
  git -C "$WORK/ssh-clone" config user.email 'tester@mega2.local'
  echo "ssh test $(date +%s)" > "$WORK/ssh-clone/ssh-test.txt"
  git -C "$WORK/ssh-clone" add ssh-test.txt
  git -C "$WORK/ssh-clone" commit -m 'test: ssh push'
  GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes" \
    git -C "$WORK/ssh-clone" push origin HEAD:refs/heads/it-ssh-smoke
  ```
- **Expected Result**:
  - `clone` and `fetch` succeed in both modes.
  - **In `megaui` (`review` + wizard SSH enabled)**: `MEGA_GIT__SSH_RECEIVE_PACK=true` is set, so the authorized push enters the CL pipeline and creates `refs/cl/*`. Removing the user's SSH key (or using an unbound key) fails SSH authentication.
  - **In `storage-only` (`trunk`)**: ordinary code `MEGA_GIT__SSH_RECEIVE_PACK` remains `false`; the code `push` is rejected with a non-zero exit (only authenticated scoped `refs/libra/traces` SSH pushes have an exception). Note: loopback `storage-only` enables `anonymous_access=true` (`auth_none`), so SSH clone/fetch works even without a registered key there; test key-removal denial in `review` or a non-anonymous fixture.

### `T-M2-06` (P1): Git LFS Upload & Clone Verification

- **Steps**:
  ```bash
  # In a writable clone with GIT_AUTH_ARGS configured per Setup A or Setup B:
  cd "$WORK/review-clone"   # use "$WORK/trunk-clone" for storage-only
  git lfs install --local
  git lfs track '*.bin'
  dd if=/dev/urandom of=sample-lfs.bin bs=1024 count=256 status=none
  EXPECTED_SHA=$(shasum -a 256 sample-lfs.bin | awk '{print $1}')
  git add .gitattributes sample-lfs.bin
  git commit -m 'test: add lfs binary'
  git "${GIT_AUTH_ARGS[@]}" push origin HEAD:refs/heads/it-lfs-smoke

  # Merge the CL in review mode (T-UI-04), or push to refs/heads/main directly in trunk, then re-clone:
  # git "${GIT_AUTH_ARGS[@]}" clone "$BASE/project" "$WORK/lfs-verify"
  # shasum -a 256 "$WORK/lfs-verify/sample-lfs.bin"
  ```
- **Expected Result**:
  - `git push` negotiates `/info/lfs` / `/api/v1/lfs` and uploads the LFS object;
  - After merge (review) or direct push (trunk), a fresh clone downloads `sample-lfs.bin` with matching `$EXPECTED_SHA`;
  - Write auth mirrors Git HTTP push auth (`401` when unauthorized under `token` or `review`).

### `T-M2-07` (P0): HTTP File, Tree, Blob, Product Write & Git Tags APIs

- **Mode Semantics**:
  - In `storage-only` (`trunk`), `/api/v1/create-entry` and `/api/v1/edit/save` land directly on `main`, so an immediate `/blob` read (without `refs`) sees the new file.
  - In `review` (`megaui`), `/create-entry` **creates/reuses a CL without advancing `main`**—you must merge that CL (or query the ref) before `/blob` without `refs` or `/edit/save` against `main` sees it.
- **Steps**:
  1. **Read APIs (both modes; pass `-b "$COOKIE_JAR"` or `"${AUTH[@]}"` when anonymous access is off)**:
     ```bash
     curl -fsS "${CURL_TLS[@]}" -b "$COOKIE_JAR" "$BASE/api/v1/tree?path=/project" | jq '{req_result, items: (.data.tree_items | length)}'
     curl -fsS "${CURL_TLS[@]}" -b "$COOKIE_JAR" "$BASE/api/v1/tree/commit-info?path=/project" | jq '.req_result'
     curl -fsS "${CURL_TLS[@]}" -b "$COOKIE_JAR" "$BASE/api/v1/latest-commit?path=/project" | jq '.req_result'
     ```
  2. **Product Write & Edit Preview (direct on `storage-only`; merge CL between create and blob/edit on `review`)**:
     ```bash
     # In review mode, replace "${AUTH[@]}" with -b "$COOKIE_JAR"
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" -X POST -H 'Content-Type: application/json' \
       -d '{"is_directory":false,"name":"api-smoke.txt","path":"/project","content":"line 1\n","skip_build":true}' \
       "$BASE/api/v1/create-entry" | jq .

     # [Review mode only: merge the returned data.cl_link before reading/editing main:]
     # curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" -X POST "$BASE/api/v1/cl/<cl_link>/merge" | jq .

     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" --get --data-urlencode 'path=/project/api-smoke.txt' "$BASE/api/v1/blob" | jq .
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" -X POST -H 'Content-Type: application/json' \
       -d '{"path":"/project/api-smoke.txt","content":"line 1\nline 2\n","commit_message":"api edit","skip_build":true}' \
       "$BASE/api/v1/edit/save" | jq .

     # review mode only: diff-preview
     # curl -fsS "${CURL_TLS[@]}" -b "$COOKIE_JAR" -X POST -H 'Content-Type: application/json' \
     #   -d '{"path":"/project/api-smoke.txt","content":"preview change\n"}' \
     #   "$BASE/api/v1/edit/diff-preview" | jq '.req_result'
     ```
  3. **Git Tags API (omitting `path_context` authorizes against `/`; under `review + enforce`, use root-admin `$ADMIN_JAR` for writes and reads, whereas under `storage-only` use `${AUTH[@]}`)**:
     ```bash
     # Under review+enforce, replace "${AUTH[@]}" with -b "$ADMIN_JAR"
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" -X POST -H 'Content-Type: application/json' \
       -d '{"name":"it-api-tag","message":"integration tag","tagger_name":"tester","tagger_email":"tester@mega2.local"}' \
       "$BASE/api/v1/tags" | jq .
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" "$BASE/api/v1/tags/list?page=1&per_page=50&path=/" | jq .
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" "$BASE/api/v1/tags/it-api-tag" | jq .
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" -X DELETE "$BASE/api/v1/tags/it-api-tag" | jq .
     # Expect 404 after deletion, and 405 for POST on GET-only /tags/list
     curl -sS "${CURL_TLS[@]}" "${AUTH[@]}" -o /dev/null -w '%{http_code}\n' "$BASE/api/v1/tags/it-api-tag"
     curl -sS "${CURL_TLS[@]}" "${AUTH[@]}" -o /dev/null -w '%{http_code}\n' -X POST "$BASE/api/v1/tags/list"
     ```
- **Expected Result**:
  - `create-entry` / `edit/save` return HTTP `200` with `req_result: true` (`cl_link` is null/empty in `storage-only`, non-empty in `review`).
  - Tag create/list/get/delete return `200` with `req_result: true`; post-delete `GET` returns `404`; `POST /api/v1/tags/list` returns `405` (under `review + enforce`, root tag writes as plain `tester` should be denied).

### `T-M2-08` (P0): Cedar Access Control & Immediate Revocation (`review` + `enforce`)

- **Prerequisites**:
  - An instance with **`MEGA_CEDAR__ENFORCEMENT=enforce`** (automatically enabled by the LAN HTTPS install; loopback Compose defaults to `off`, so set `enforce` and restart `mega2` if testing ACL denials on loopback).
  - Provision explicitly:
    1. A **Root Admin** session (`$ADMIN_JAR`: a MegaUI account whose **Name** matches `MEGA_MONOREPO__ADMIN`, default `mega2`);
    2. An isolated **non-admin user** (`$NON_ADMIN`: NOT in `admin` and holding **no** inherited write grants on `/` or `/project`—do not reuse `tester` which already has `/project` write), with `$USER_JAR`, `$USER_PAT`, and bound `$USER_SSH_KEY`;
    3. An existing target path (e.g., `/project/acl-demo`, landed via admin CL merge so denials prove ACL enforcement rather than missing paths).
- **Steps**:
  1. Inspect Cedar ACL and create isolated reader/writer groups + private repo rule (**note**: live mounted routes are `/api/v1/admin/cedar/*`, `/admin/groups` in `group_router.rs` is not merged; `RepoRequest.admins` takes a **group name** such as `"admin"`, not username `"mega2"`):
     ```bash
     curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" "$BASE/api/v1/admin/cedar" | jq '.data | {revision, enforcement, dirty, root_admins}'

     jq -n --arg u "$NON_ADMIN" '{parents:[],members:[$u]}' |
       curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" -X PUT -H 'Content-Type: application/json' --data-binary @- \
       "$BASE/api/v1/admin/cedar/groups/it_readers" | jq .
     jq -n --arg u "$NON_ADMIN" '{parents:[],members:[$u]}' |
       curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" -X PUT -H 'Content-Type: application/json' --data-binary @- \
       "$BASE/api/v1/admin/cedar/groups/it_writers" | jq .

     curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" -X PUT -H 'Content-Type: application/json' \
       -d '{"path":"/project/acl-demo","is_private":true,"admins":"admin","maintainers":"it_writers","readers":"it_readers"}' \
       "$BASE/api/v1/admin/cedar/repos" | jq .
     ```
  2. Verify allowed writes first: `$USER_JAR` `POST /api/v1/create-entry` returns `200`, and Git HTTP (`$USER_PAT`) / Git SSH (`$USER_SSH_KEY`) pushes to `/project/acl-demo` create CLs.
  3. **Revoke write membership and test immediately (no restart)**:
     ```bash
     curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" -X PUT -H 'Content-Type: application/json' \
       -d '{"parents":[],"members":[]}' "$BASE/api/v1/admin/cedar/groups/it_writers" | jq .

     # Next write request must immediately fail with 403
     curl -sS "${CURL_TLS[@]}" -b "$USER_JAR" -o "$WORK/acl-after.json" -w '%{http_code}\n' \
       -H 'Content-Type: application/json' \
       -d '{"is_directory":false,"name":"after-revoke.txt","path":"/project/acl-demo","content":"deny","skip_build":true}' \
       "$BASE/api/v1/create-entry"
     ```
  4. Immediately retry Git HTTP push and Git SSH push with a new commit as the same user without restarting `mega2`; optionally also clear `it_readers` afterward and confirm reads (`tree` / `git ls-remote`) on the private path are immediately denied as well.
- **Expected Result**:
  - Mega2 atomically swaps its `EntitySnapshot` and clears Redis admin cache upon ACL merge—**no restart required**.
  - After removal from `it_writers`: HTTP API returns `403`, Git HTTP push fails with `403`, Git SSH push fails with authorization denial, and `git ls-remote` shows no new `refs/cl/*` (reads remain permitted via `it_readers` until removed from `it_readers`, after which reads are denied too).
  - Optimistic concurrency: submitting a stale `expected_revision` returns `409`.

### `T-M2-09` (P1): OCI Container Registry (`/v2/`)

- **Note**: `/v2/` mounts whenever `MEGA_OCI__ENABLED=true` (true by default in all official stacks), in **both** `storage-only` and `review` modes. Authenticate both `docker` and `curl` calls in protected modes (`review`, `storage-only token`, or LAN HTTPS; ensure the Docker daemon trusts `ca/ca.crt` for HTTPS). Note that anonymous `GET /v2/` returning `200` on loopback does not prove `docker login` credentials are valid; in `storage-only token` mode, user PATs are also subject to username namespace rules (whereas static push tokens follow path scope).
- **Steps**:
  1. **Push, Pull, Catalog & Tags**:
     ```bash
     curl -i -sS "${CURL_TLS[@]}" "${AUTH[@]}" "$BASE/v2/"
     # On authenticated stacks (review / token / HTTPS), log in (use 127.0.0.1:9000 or <host>:9443):
     REGISTRY=127.0.0.1:9000
     printf '%s\n' "$TEST_TOKEN" | docker login -u tester --password-stdin "$REGISTRY"

     docker pull alpine:3.21
     docker tag alpine:3.21 "$REGISTRY/project/alpine:it-test"
     docker push "$REGISTRY/project/alpine:it-test"
     docker rmi "$REGISTRY/project/alpine:it-test"
     docker pull "$REGISTRY/project/alpine:it-test"
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" "$BASE/v2/project/alpine/tags/list" | jq .
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" "$BASE/v2/_catalog" | jq .
     ```
  2. **Upload Chunk Cap (`MEGA2_OCI_MAX_LAYER_SIZE`)** (on an instance configured with `MEGA2_OCI_MAX_LAYER_SIZE=1M`):
     ```bash
     curl -fsS "${CURL_TLS[@]}" -D "$WORK/oci.headers" -o /dev/null -X POST "${AUTH[@]}" \
       "$BASE/v2/project/audit/blobs/uploads/"
     LOCATION=$(awk 'tolower($1)=="location:" {gsub("\r", "", $2); print $2}' "$WORK/oci.headers")
     test -n "$LOCATION"
     case "$LOCATION" in http://*|https://*) UPLOAD="$LOCATION" ;; /*) UPLOAD="$BASE$LOCATION" ;; esac
     head -c 1048577 /dev/zero | curl -sS "${CURL_TLS[@]}" -o "$WORK/oci-err.json" -w '%{http_code}\n' \
       -X PATCH "${AUTH[@]}" -H 'Content-Type: application/octet-stream' --data-binary @- "$UPLOAD"
     cat "$WORK/oci-err.json"
     ```
  3. **Disabled OCI Check**: After disabling OCI in the wizard, `/api/openapi.json` has no `/v2` paths and `GET /v2/` returns `404`.
- **Expected Result**:
  - When enabled and authorized, `/v2/` returns `200` with `Docker-Distribution-API-Version: registry/2.0` (rejected auth returns `401` + `WWW-Authenticate`); `POST` upload initiation returns `202` with a non-empty `Location`.
  - Push, pull, `tags/list`, and `_catalog` succeed and populate MegaUI `/workspace/images`.
  - Sending `1,048,577` bytes against a `1M` limit is rejected (handler unit tests assert `400 SIZE_INVALID`; full-server middleware may emit a body-limit response—record the observed status).

### `T-M2-10` (P1): Build Artifacts Storage & Presigned Direct Transfers

- **Prerequisites & Mode Auth**: `MEGA_ARTIFACTS__ENABLED=true` (default).
  - Under `storage-only`, use `${AUTH[@]}` (empty for anonymous, or Bearer static token).
  - Under `review + enforce`, read endpoints (`discovery`/`HEAD`/`GET`) use `OptionalSessionUser` for `ViewRepo`—a PAT alone does not replace the browser session cookie, so set `ART_AUTH=(-b "$COOKIE_JAR")`.
  - Host must reach `mega2-rustfs.orb.local:9000` (macOS), `127.0.0.1:29000` (Linux), or `https://<host>:10443` with `${CURL_TLS[@]}` (LAN HTTPS). **Never alter the host in presigned URLs** (it is SigV4-signed).
- **Steps**:
  ```bash
  ART="$BASE/api/v1/repos/project/artifacts"
  ART_AUTH=("${AUTH[@]}")    # use ART_AUTH=(-b "$COOKIE_JAR") on review mode
  OID=$(uuidgen | tr 'A-Z' 'a-z')
  SET_ID="it-$OID"
  printf 'artifact integration test\n' > "$WORK/artifact.txt"
  SIZE=$(wc -c < "$WORK/artifact.txt" | tr -d ' ')

  curl -fsS "${CURL_TLS[@]}" "${ART_AUTH[@]}" "$ART/discovery" | jq '{protocol_version, transfers}'

  jq -n --arg oid "$OID" --argjson size "$SIZE" \
    '{namespace:"it",object_type:"snapshot",intent:"upload",objects:[{path:"artifact.txt",oid:$oid,size:$size,content_type:"text/plain"}]}' |
    curl -fsS "${CURL_TLS[@]}" "${ART_AUTH[@]}" -H 'Content-Type: application/json' --data-binary @- "$ART/batch" > "$WORK/batch.json"

  UPLOAD_URL=$(jq -r '.objects[0].actions.upload.href' "$WORK/batch.json")
  CTYPE=$(jq -r '.objects[0].actions.upload.header["Content-Type"] // "application/octet-stream"' "$WORK/batch.json")

  # Send to the exact presigned URL and headers returned by batch (expect 2xx, e.g. 200/204)
  curl -fsS "${CURL_TLS[@]}" -o /dev/null -w '%{http_code}\n' -X PUT -H "Content-Type: $CTYPE" \
    --data-binary @"$WORK/artifact.txt" "$UPLOAD_URL"

  jq -n --arg oid "$OID" --arg set "$SET_ID" --argjson size "$SIZE" \
    '{namespace:"it",object_type:"snapshot",artifact_set_id:$set,files:[{path:"artifact.txt",oid:$oid,size:$size}]}' |
    curl -fsS "${CURL_TLS[@]}" "${ART_AUTH[@]}" -H 'Content-Type: application/json' --data-binary @- "$ART/commit" |
    jq -e --arg set "$SET_ID" '.status == "ok" and .artifact_set_id == $set and .missing_objects == []'

  curl -sSI "${CURL_TLS[@]}" "${ART_AUTH[@]}" "$ART/objects/$OID" | head -n 5
  curl -sS "${CURL_TLS[@]}" "${ART_AUTH[@]}" -o /dev/null -w '%{http_code}\n' "$ART/objects/$OID"
  curl -fsSL "${CURL_TLS[@]}" "${ART_AUTH[@]}" -o "$WORK/artifact-dl.txt" "$ART/objects/$OID"
  cmp "$WORK/artifact.txt" "$WORK/artifact-dl.txt"
  ```
- **Expected Result**:
  - `discovery` returns `200` with `protocol_version: "artifacts/v1"`; `batch` returns `objects[0].exists: false` and platform-appropriate presigned `href`; presigned `PUT` returns `2xx`; `commit` returns `status: "ok"` and `missing_objects: []`.
  - `GET /objects/$OID` without redirect returns `302` to the signed object URL, and following the redirect downloads identical bytes; `HEAD` returns `200`.
  - When Artifacts are disabled in the wizard, `/api/openapi.json` omits `/artifacts/` routes and `discovery` returns `404`.

### `T-M2-11` (P1): Agent Traces Archive (Disabled Default vs Enabled Search)

- **Steps**:
  1. **Default Disabled State (all 4 official Compose stacks ship with `[traces].enabled=false` and no `server_id`)**:
     ```bash
     curl -sS "${CURL_TLS[@]}" -o /dev/null -w '%{http_code}\n' \
       "$BASE/.traces/by-scope/00000000-0000-4000-8000-000000000001.git/info/refs?service=git-upload-pack"
     curl -fsS "${CURL_TLS[@]}" "$BASE/api/openapi.json" | jq '[.paths | keys[] | select(startswith("/api/v1/traces/"))]'
     ```
     Expected: `404` and `[]` (even `push_auth=none` does not bypass disabled traces).
  2. **Enabled Fixture Checks** (requires explicit `[traces] enabled = true`, persistent UUID `server_id`, `pg_trgm` extension + GIN index readiness via `scripts/traces_pg_trgm_bootstrap.sh`, a prepared loose delta-free trace archive `$TRACE_REPO` containing a known searchable string—not an ordinary code commit—and bound user credentials + authorized target/stream):
     ```bash
     curl -fsS "${CURL_TLS[@]}" -H "Authorization: Bearer $TRACE_TOKEN" "$BASE/api/v1/traces/capabilities" | jq .
     curl -fsS "${CURL_TLS[@]}" -H "Authorization: Bearer $TRACE_TOKEN" --get \
       --data-urlencode 'path=/project/demo' "$BASE/api/v1/traces/targets/resolve" | jq .

     # 1) HTTP push & explicit fetch (pack.window=0 + --no-thin required for delta-free packs)
     git -C "$TRACE_REPO" config pack.window 0
     TRACE_URL="$BASE/.traces/by-scope/$STREAM_ID.git"
     git -C "$TRACE_REPO" -c "http.extraHeader=Authorization: Bearer $TRACE_TOKEN" \
       push --no-thin "$TRACE_URL" "$TRACE_REF:refs/libra/traces"
     git -C "$TRACE_REPO" -c "http.extraHeader=Authorization: Bearer $TRACE_TOKEN" -c protocol.version=2 \
       fetch "$TRACE_URL" refs/libra/traces:refs/libra/traces

     # 2) SSH push (use a second stream or distinct commit so push isn't a no-op) & explicit fetch as user `traces`
     SSH_TRACE="ssh://traces@127.0.0.1:2222/.traces/by-scope/$STREAM_ID_2.git"
     GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes" git -C "$TRACE_REPO" \
       push --no-thin "$SSH_TRACE" "$TRACE_REF_2:refs/libra/traces"
     GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes" git -C "$TRACE_REPO" -c protocol.version=2 \
       fetch "$SSH_TRACE" refs/libra/traces:refs/libra/traces

     # Literal search once index is ready (%, _, \ are literal, not wildcards; 256-byte query limit)
     curl -fsS "${CURL_TLS[@]}" -H "Authorization: Bearer $TRACE_TOKEN" --get \
       --data-urlencode "q=$KNOWN_TRACE_KEYWORD" "$BASE/api/v1/traces/streams/$STREAM_ID/search" | jq .
     ```
- **Expected Result**:
  - `capabilities` returns `protocol: "libra-traces/v1"` and `server_id`; `search_ready` becomes `true` once `pg_trgm` and the background GIN index are ready (otherwise search can return `503`).
  - HTTP and SSH (`traces@`) push and fetch succeed for `refs/libra/traces`; unauthorized scopes, delta-containing packs, and non-trace refs are rejected.
  - `/search` returns literal matches and checkpoint metadata.

### `T-M2-12` (P1): Libra CLI Integration & Built-in Smoke Scripts

- **Libra CLI Checks** (when `libra` is installed):
  ```bash
  # Launch terminal directory/tag browser
  libra mega2 browser --server http://127.0.0.1:9000

  # With prepared traces interop fixtures:
  # libra agent push --mega2 --remote origin --target "$MEGA2_TRACES_INTEROP_TARGET" --token-file "$MEGA2_TRACES_INTEROP_TOKEN_FILE"
  # libra mega2 traces fetch --remote origin --stream "$MEGA2_TRACES_INTEROP_SCOPE" --token-file "$MEGA2_TRACES_INTEROP_TOKEN_FILE"
  ```
  Note: Libra's SSH client uses a double slash before the path (e.g., `ssh://git@127.0.0.1:2222//project`).
- **Existing Automated Smoke Scripts (run against disposable test instances only)**:
  Inspect the script header before running each black-box suite under `/Volumes/Data/mega2/scripts/`:
  - `scripts/git_protocol_smoke_storage_only.sh`, `scripts/git_protocol_smoke.sh`
  - `scripts/api_write_smoke_storage_only.sh`
  - `scripts/oci_smoke_storage_only.sh`, `scripts/oci_client_smoke_storage_only.sh` (treat `SKIP` output separately from `PASS`—a skipped run can still exit `0`)
  - `scripts/artifacts_smoke_storage_only.sh`
  - `scripts/libra_smoke_storage_only.sh`, `scripts/libra_view_smoke.sh`
  - `MEGA2_TRACES_INTEROP=1 scripts/traces_interop_smoke.sh --case <http|ssh|agent|history|ref-reject>` (`0` pass, `1` fail, `2` usage/precondition)
- **Additional Optional Surfaces Note**:
  - `review` mounts Webhooks (`/api/v1/webhooks`) and Buck upload sessions (`/api/v1/buck/session/*`);
  - `/api/v2` mounts MST/2 Snapshot endpoints (fail closed unless enabled);
  - `storage-only` mounts GitHub outbound sync status routes (requires a dedicated operator token, not a push token).

---

## 5. Phase 3: MegaUI Full-Feature & Integration Tests

This phase walks through all MegaUI browser workflows and BFF endpoints. Loopback URL is `http://127.0.0.1:7001`; LAN HTTPS URL is `https://<host>:8443`.

> **`curl` Rules for MegaUI BFF Endpoints (HSG-03 & CSRF):**
> 1. Session cookie name is `better-auth.session_token` (or `__Secure-better-auth.session_token` over HTTPS).
> 2. Never combine a session cookie with `Authorization`, `Proxy-Authorization`, `x-api-key`, `x-mega-grant-id`, or `x-mega-service-assertion` on `/api/mega/*`—the session resolver `resolveWebActor` treats requests carrying those headers as unauthenticated and the BFF returns `401`.
> 3. Every BFF mutation (`POST`/`PUT`/`PATCH`/`DELETE`) requires an exact `Origin` header matching `APP_BASE_URL` / `BETTER_AUTH_URL` / `BETTER_AUTH_TRUSTED_ORIGINS` (e.g., `-H "Origin: http://127.0.0.1:7001"`), otherwise returning `403 CSRF_ORIGIN_REJECTED`.

---

### `T-UI-01` (P0): Authentication, Fail-Closed Middleware & Account Lifecycle

- **Steps**:
  1. **Fail-Closed Auth & Locale Redirects**:
     ```bash
     curl -sI http://127.0.0.1:7001/ | grep -i location
     curl -sI -H 'Accept-Language: zh-CN' http://127.0.0.1:7001/ | grep -i location
     curl -sI http://127.0.0.1:7001/en/workspace | grep -i location
     curl -s http://127.0.0.1:7001/api/mega/home
     ```
     Expected: `/` redirects `302` to `/en` or `/zh-CN`; unauthenticated `/en/workspace` redirects `302` to `/en/signin?callbackUrl=%2Fen%2Fworkspace`; unauthenticated API returns `401` (`errors.auth.unauthorized`).
  2. **Sign In with Default `tester` Account**:
     - Open `http://127.0.0.1:7001/en/signin` (Google/GitHub buttons render only when OAuth env vars are configured).
     - Sign in with email `tester@mega2.local` and the password from `test-account.json` (**email, not username**); verify wrong password displays `Invalid email or password`.
     - Verify redirect to `/en/workspace`, and revisiting `/en/signin` while signed in bounces `302` to `/en/workspace`.
  3. **Sign Up, Admin Bootstrap & Password Reset (`legacy` mode only)**:
     - In an incognito window open `/en/signup`, enter **Name** (use `mega2` if you want this account to act as default Mega2 Cedar admin), the admin email listed in `MEGAUI_SYSTEM_ADMIN_EMAILS` (e.g., `admin@mega2.local`), and password ≥ 8 chars → click **Create account**.
     - Confirm automatic sign-in (`requireEmailVerification` is `false`); duplicate email displays **`User already exists. Please use another email`** (Chinese: **`用户已存在，请使用其他邮箱`**).
     - Submit `/en/forgot-password`: on default Compose (`EMAIL_PROVIDER=test` and `NODE_ENV=production`), emails are captured only in process memory (nothing is logged or emitted in JSON), so verify the sent confirmation card (`data-testid="forgot-password-card"`); completing `/en/reset-password?token=...` end-to-end requires `EMAIL_PROVIDER=smtp` (e.g. Mailpit) or `resend` (where mismatched passwords render `The two passwords differ`).
     - Confirm closed operations `POST /api/auth/delete-user` and retired `/api/integrations/feishu/events` return `404`.
  4. **Sign Out**: Account menu (bottom left) → **Logout** → lands on `/en/signin`, workspace access is revoked.
  5. **(P1 · Feishu Mode Addendum)**: When `AUTH_MODE=enterprise` and `AUTH_PROVIDER=feishu`:
     - `/en/signin` `307`-redirects to `/en/signin/feishu`; enter work email → **Send code** → enter 8-char code to sign in;
     - `/en/signup`, `/en/forgot-password`, and `/en/reset-password` return `404 JSON`;
     - Sessions hard-expire at 8 hours, and rotating `ENTERPRISE_OTP_HMAC_KEY` causes `503 {"status":"unavailable"}` (`FEISHU_LOGIN_KEY_MISMATCH`).

### `T-UI-02` (P0): Workspace Home, Left Rail, ⌘K Command Palette, Locale & Theme

- **Steps**:
  1. Open `/en/workspace`:
     - Verify the KPI strip has **4 tiles**: `For my review`, `@me`, `My open issues`, `CI · main` (`Not configured` without Orion2).
     - Verify the card grid has **6 cards**: `CLs for my review` (or `Recent changes`), `Issues assigned to me`, `Activity`, `Latest release`, `Recent docs`, `Active channels`. (`Agent Sessions` card and `QuickActions` buttons are not rendered in the current UI.)
  2. Verify the left rail order: `Home`, `Inbox` (15s unread poll badge), `Doc`, `Code`, `Tag`, `Change List`, `Issue`, `Images`, plus `Favorites`, `Channels (+)`, and `Chat (+)`; right panel displays online users (in-memory 45s TTL).
  3. **⌘K / Ctrl+K Palette**: Press `⌘K` (or click Search), type a keyword from an existing issue or doc title, confirm grouped hits under `Issues` / `Change Lists` / `Docs`, and press Enter to navigate. (Note: excessive CJK search triggers `503 SEARCH_CJK_SCALE_EXCEEDED`; `G C`/`G I`/`G L` shown in Settings → Shortcuts are not wired.)
  4. **Locale & Theme**: Switch `/en/workspace` → `/zh-CN/workspace` in the address bar (there is no in-app locale switcher; switching uses the URL prefix) and verify Chinese strings; toggle `Light / Dark / Follow system` in the account menu and refresh to confirm persistence.

### `T-UI-03` (P0): Code Browsing & Preview

- **Steps**:
  1. Open `/en/workspace/code`: verify root table lists directories before files alphabetically, plus the admin-managed Root README if configured.
  2. Click into `/project` (`/en/workspace/code/project`), expand the lazy left directory tree, and open a source file (`.rs`/`.ts`): verify line numbers, Shiki syntax highlighting, line-range selection, and **Copy** → **Copied!**.
  3. Open a `README.md`: confirm **Preview** opens by default; append `?tab=code` for source and `?tab=preview` to return.
  4. Push a valid image (`.png`, ≤ 10 MiB) to `/project`, **merge the CL (`T-UI-04`)** first in `review` mode, and then open it in Code: confirm `GET /api/mega/code-image?path=...` renders it properly.
  5. Open `/en/workspace/code/does/not/exist`: verify `Path not found` and **Back to Code**.
  6. (`enforce` mode) As a user without read access to a private directory, verify BFF `GET /api/mega/code-tree?path=<dir>` returns **`401` or `403`** (Mega2 Cedar denials return 401 or 403 upstream) and the UI displays the unavailable alert + Retry.

### `T-UI-04` (P0): Change Lists (CL) End-to-End Flow

- **Steps**:
  1. Push a branch from `T-M2-02` as `tester` to open a new CL.
  2. Open `/en/workspace/cls` (live-fetched from Mega2): confirm the new CL appears at the top; verify `All / Open / Merged / Closed` tabs, search filter, and sort dropdown.
  3. Open `/en/workspace/cls/<publicId>`:
     - Verify the canonical **12-char case-sensitive alphanumeric short code**; fetch its numeric ID via `curl -s -b "$COOKIE_JAR" "$WEB/api/mega/cls/<publicId>" | jq .data.number` and open that numeric URL to verify client-side redirect to the canonical short code, while wrong-case/unknown IDs return `404` and malformed refs return `400 Invalid CL reference`.
     - **Overview**: check **Merge requirements** (`{passed} of {total} passed`); with default `[ci_checks] enabled=false`, CI checks are skipped so `Ready to merge` and **Merge CL** appear once Mega2 reports `MERGEABLE`. Post a `@admin` comment and verify the recipient's Inbox.
     - **Files changed** (`/files`): test `Filter files…`, `Unified` vs `Split` diff toggle, and mark files viewed—confirm counter updates and notice `Viewed progress is saved in this browser` (`localStorage` per browser/revision/range).
     - **Revisions** (`/revisions`): when a CL has multiple pushes, select `from` / `to` revisions and open the range diff.
     - **Checks** (`/checks`) & **Dependencies** (`/deps`): Checks is empty when Orion2 is unconfigured; run `curl -s -b "$COOKIE_JAR" -X POST -H "Origin: $WEB" -H "Idempotency-Key: $(uuidgen)" "$WEB/api/mega/cls/<publicId>/checks/trigger"` (`Idempotency-Key` must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` without `..`) and verify `503 ORION2_UNCONFIGURED`; `deps` shows an empty graph placeholder (`—`) in live Mega2 mode.
  4. Click **Merge CL** (with a user permitted to merge; unauthorized users see the 403 error message):
     - Confirm status changes to `Merged`;
     - Navigate immediately to `/en/workspace/code/project/...` and confirm merged file contents are visible with zero cache delay, and `git pull` locally fetches the updated `main`.

### `T-UI-05` (P0): Issues End-to-End

- **Steps**:
  1. Open `/en/workspace/issues`: verify default `Open` tab (`?q=is:open`) and click **New issue** to open full-width `/en/workspace/issues/new`.
  2. Enter **Title** (required) and pick **Status** (`Backlog / Todo / In progress / In review`) in the composer column; write description in `RoamComposer` and attach an image (calls `POST /api/upload`; note there is no Write/Preview tab here).
  3. In the **Issue properties** sidebar, assign **Assignees**, **Labels**, **Type**, **Projects**, **Milestone**, and expand **Fields** to verify **Priority** defaults to **`Default (P2)`**.
  4. Click **Create** (or toggle `Create more`) → lands on `/en/workspace/issues/<id>`.
  5. Comment with `@<other_user>`, toggle reactions (`👍 🎉 🚀 ❤️`), click **Close issue**, confirm it moves to `Closed`, then **Reopen issue**.

### `T-UI-06` (P0): Collaborative Docs & Real-Time `megaui-collab` Sync

- **Pre-Check**: Inspect HTML source for `<html data-collab-url=...>`. In loopback mode, if the published image omitted `NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL` and `MEGA_COLLAB_BROWSER_URL` is unset, docs still autosave via REST (2s debounce showing `Saving…`/`Saved`) without WS sync—set `MEGA_COLLAB_BROWSER_URL=ws://127.0.0.1:7002` on `megaui-next` if needed. LAN HTTPS configures `/collab` automatically.
- **Steps**:
  1. **Create & Title Conflict**: On `/en/workspace/docs`, click **New doc**, enter `Integration Doc A`, click **Create & edit** → opens `/en/workspace/docs/<docId>`. Trying to create another doc with the exact same title returns `409` (`A document with this title already exists.`).
  2. **Compatibility Redirect**: Visit `/en/workspace/docs/<docId>/edit` and confirm it redirects to `/en/workspace/docs/<docId>` (single-page in-place editing).
  3. **Two-Browser Real-Time Sync**:
     - Open the same doc in Browser A (User A) and incognito Browser B (User B).
     - Confirm the editor chip transitions `Connecting…` → `Live` (DevTools WS shows `101` to `ws://127.0.0.1:7002/` locally or `wss://<host>:8443/collab` in LAN HTTPS), and `Editors online` shows both avatars.
     - Type headings (`# Heading 1`) and paragraphs in A → B updates within ~1s and TOC updates; wait >2s and verify **`POST /api/mega/docs/{id}/save` returns `200`** in DevTools Network (**note**: while `collab` is active the chip remains `Live`, never switching to `Saved`, which only appears in non-collab REST mode), then reload B to confirm DB persistence.
  4. **Toolbar, Versions & Comments**: Test inline **Rename**, ★ **Star**, **Share**, **Publish / Return to draft**, post a comment (doc comments have no reactions or typing indicators), open a historical snapshot `?v=<n>`, and click **Restore this version**.
  5. **Backlinks & Link Graph**: Create `Integration Doc B` containing `[[Integration Doc A]]`, open `/en/workspace/docs/graph` to confirm the `B → A` edge, and check Doc A's backlinks panel.
  6. **(Required in LAN HTTPS) Read-Only Collab Enforcement**: With `MEGA_COLLAB_AUTHZ_URL` set and `MEGA_COLLAB_DEV_ALLOW_AUTHENTICATED=0`: because no product UI/BFF route creates a `viewer` collaborator row (signed-in users without a row default to `admin`), verify enforcement either directly against the internal authz endpoint or after inserting a `viewer` row in `mega_doc_collaborators` in the `megaui` DB and reconnecting B:
     ```bash
     curl -fsS -X POST http://127.0.0.1:7001/api/internal/collab/access \
       -H "Authorization: Bearer $MEGA_COLLAB_INTERNAL_TOKEN" -H 'content-type: application/json' \
       -d '{"docId":"<docId>","userId":"<userB_id>"}' | jq .
     # Returns reason:"editor" before adding role='viewer', reason:"read_only" after adding it, and allow:false when banned.
     ```

### `T-UI-07` (P0): Channels & Direct Messages

- **Steps**:
  1. **Public Channel**: User A clicks **Channels → +** (`/en/workspace/channels/new`), creates `it-public`, and sends a message mentioning `@<userB>` and referencing a CL with `!` (`Enter` sends, `Shift+Enter` newline).
  2. User B opens `#it-public`: receives the message live (<1s with collab; ≤15s polling fallback without collab), replies in Thread, toggles reactions (`👍 🎉 🚀 ❤️`), edits own message (`(edited)` badge), and receives an Inbox `@mention`.
  3. **Private Channel**: User A creates a `Private` channel; verify User C receives 403/404; invite User B via **Members → Invite people**, then test **Remove** and **Leave**.
  4. **Direct Messages**: Click **Chat → +** (`/en/workspace/dm/new`), pick User B → `/en/workspace/dm/<id>`, exchange messages private to A and B, and confirm User B's Inbox receives the DM notification.

### `T-UI-08` (P1): Tags (Releases), Images (OCI), Inbox, Sessions & Upload

- **Tags / Releases (`/{lang}/workspace/tags`)**:
  - Click **Draft release**, create draft, confirm `DRAFT` badge, click **Publish**, and verify the Home `Latest release` card updates.
  - **Note**: These are local MegaUI DB releases and do **not** create Mega2 Git tags (use `T-M2-07` for Mega2 Git tags).
- **Images (`/{lang}/workspace/images`)**:
  - After pushing an image in `T-M2-09`, verify the repository and tags appear (**note**: on macOS loopback where `MEGA2_OCI_PUBLIC_URL` is unset, the UI displays container host `mega2:8000`—pull from `127.0.0.1:9000` on the host; Linux displays `127.0.0.1:9000` and LAN HTTPS displays `<host>:9443`).
- **Inbox (`/{lang}/workspace/inbox`)**:
  - Verify unread counter (including `@mention` and DM notifications), `All / Unread` filters, inline quick-reply to CL/Issue comments, mark-read, and **Mark all read**.
- **Sessions (`/{lang}/workspace/sessions/[threadId]`)**:
  - Open `/en/workspace/sessions/sess_demo` (renders built-in demo fixture) and an unknown ID (returns 404). **Note**: This page is fixture-only and not wired to Mega2 Agent Traces; `/api/mega/agent/**` is unmounted (`404`).
- **Upload (`POST /api/upload`)**:
  - Upload PNG/JPEG/GIF/WebP/SVG/BMP (≤ 10 MiB attachment, ≤ 1 MiB avatar) via UI or `curl -s -b "$COOKIE_JAR" -F file=@sample.png "$WEB/api/upload?purpose=attachment"` → `200` with `data.url` under `S3_PUBLIC_URL`. Verify disallowed MIME returns `415 UPLOAD_INVALID_TYPE` and oversized file returns `413 UPLOAD_FILE_TOO_LARGE`.

### `T-UI-09` (P0): User Settings — All 8 Sections (`/{lang}/workspace/settings`)

Verify the sidebar displays exactly these 8 `?section=` tabs (`?section=code-readme` redirects to `/workspace/admin/code-readme`; unknown values fall back to `profile`):

1. **`profile`**: Update Display Name (≤60 chars), avatar (≤1 MiB), and Bio (≤280 chars).
   - **Important**: Bio is stored in-memory in `megaui-next` (lost on container restart, expected); **changing Display Name changes your Mega2 principal**, so avoid renaming `tester` during `/project` push tests.
   - **Feishu mode**: Display Name is read-only (`Synced from Feishu`), avatar controls are hidden (`Your profile picture is managed by Feishu`), and Save sends Bio only.
2. **`account-security`**: Displays active session count; test **Change password** and **Sign out others**, verifying a second browser session is bounced to `/signin` (note: no delete-account button or forgot-password link exists here).
3. **`ssh-keys` (synced to Mega2)**: Add an `ssh-ed25519` key (verify unsupported `ssh-dss` returns 400), confirm it appears in `GET /api/v1/user/ssh/list` and works for `T-M2-05`; also test GPG key add/remove.
4. **`tokens` (synced to Mega2 PAT)**: Choose `30 days` / `90 days` (default) / `1 year`, generate token, verify plaintext shows once in the modal and only masked token + expiry remain afterward; verify Git HTTP push works, then click **Delete** and verify the next push fails.
5. **`appearance`**: Toggle Theme, Density, and Accent color (`localStorage`), confirming immediate persistence.
6. **`notifications`**: Toggle global notifications and per-event switches (`systemRequired` checkboxes are disabled) and save; verify sync to Mega2 `/api/v1/user/notification/preferences` (**note**: the `delivery_mode` select is currently not sent to Mega2 and resets to its default on reload).
7. **`shortcuts`**: Verify the read-only shortcut table (only `⌘K / Ctrl+K` is active in the current release).
8. **`bot-grants`**: Once a bot exists (`T-UI-10`), click **Issue short-lived grant**, pick scopes (subset of the bot's `allowedScopes`, e.g., `docs:write`, `channels:write`, `code:read`), **add `/project` under Allowed path prefixes (required to test `bot/v1/code` below)**, and enter an integer TTL (`1..86400`, default 1800s; non-integers/out-of-range values are rejected); copy `mgrant_...` and test **Revoke** → `Revoked`.

### `T-UI-10` (P0): System Admin Console & Bot Delegated API (`/{lang}/workspace/admin/*`)

- **Prerequisites**:
  - Sign in as an admin listed in `MEGAUI_SYSTEM_ADMIN_EMAILS` (`MEGAUI_SYSTEM_ADMIN_EMAILS` is optional in the wizard and consumed once on the first matching sign-up/sign-in; later edits are ignored; admin status is bound to `system_admin_session`, so promoting a user role in `/admin/users` alone does not grant their existing session admin access; non-admins see HTTP `403` and no **System admin** menu entry).
  - Also test admin invitation: `POST /api/mega/system-admin/admins/invite` returns `200 {invited:true, ...}` + an `admin.invite.sent` audit row under default `EMAIL_PROVIDER=test`; completing `/{lang}/system-admin/verify-email?token=...` end-to-end requires `EMAIL_PROVIDER=smtp` (e.g., Mailpit) or `resend` to retrieve the token link.
- **Steps (A. Pages Available in Default Legacy Auth Mode)**:
  1. **`/admin` & `/admin/code-readme`**: Edit Code README Markdown, save, and verify it appears at the bottom of `/workspace/code`.
  2. **`/admin/users`**: Search users (`?q=`), toggle role (demoting/banning the last admin returns `409 LAST_SYSTEM_ADMIN`), ban a temporary test user → confirm immediate session invalidation and inspect `/admin/audit` for the `mega2.user.credentials.revoke_all` row (`success` if Mega2 credentials were revoked, vs `rejected`/`upstream_failed`/`unknown` if `MEGA2_INTERNAL_ADMIN_BEARER` is unset or unreachable—the user stays banned in MegaUI either way), then unban.
  3. **`/admin/issues`**: Create/edit labels, types, projects, milestones, and mark a priority `isDefault` → verify `/workspace/issues/new` reflects the new default priority.
  4. **`/admin/bots` & Bot Delegated API (`/api/mega/bot/v1/*`)**:
     - Create a bot (slug `^[a-z0-9][a-z0-9._-]{1,62}$`, scopes e.g. `docs:write`, `channels:write`, `code:read`, `cl:read`, `traces:read`) and issue an `mbot_...` token (max 2 active tokens per bot; 3rd returns `BOT_TOKEN_LIMIT_REACHED`).
     - Issue an `mgrant_...` grant in Settings → `bot-grants` (including `/project` in Allowed path prefixes).
     - Exercise Bot API (no cookie or `Origin` needed):
       ```bash
       curl -fsS "$WEB/api/mega/bot/v1/whoami" \
         -H "Authorization: Bearer $BOT_TOKEN" \
         -H "X-Mega-Bot-Grant: $BOT_GRANT" | jq .
       # Local doc creation (scope: docs:write; omit body or pass serialized editor-state JSON, not plain text)
       curl -fsS -X POST "$WEB/api/mega/bot/v1/docs" \
         -H "Authorization: Bearer $BOT_TOKEN" \
         -H "X-Mega-Bot-Grant: $BOT_GRANT" \
         -H 'Content-Type: application/json' -d '{"title":"Bot Integration Doc"}' | jq .
       # With /project prefix granted and no MEGA2_BOT_ASSERTION_SECRET on default Compose, returns 503 BOT_UPSTREAM_UNCONFIGURED
       # (without /project in Allowed path prefixes, returns 403 BOT_PATH_DENIED first)
       curl -sS "$WEB/api/mega/bot/v1/code/tree?path=/project" \
         -H "Authorization: Bearer $BOT_TOKEN" \
         -H "X-Mega-Bot-Grant: $BOT_GRANT" | jq .
       ```
     - Confirm the created doc displays `Last edited by Bot · delegated by <user>`; confirm posting to a DM fails with `403 BOT_DM_FORBIDDEN` (channel posts must also be covered by the grant's resource scope); revoke grant or deactivate bot and verify `401 BOT_GRANT_INVALID` / `BOT_TOKEN_INVALID`.
  5. **`/admin/audit` & `/admin/orion`**: Confirm audit rows record `success` / `rejected` / `upstream_failed` / `unknown` results; open `/admin/orion` (renders the `"Orion task"` heading without `?taskId`; `system-admin/orion/*` BFF routes return `500 INTERNAL` when Orion2 is unset, while `/api/mega/orion/tasks?cl_link=...` and `checks/trigger` return `503 ORION2_UNCONFIGURED`).
- **Steps (B. Feishu-Gated Mega2 Admin Pages)**:
  - **In default legacy mode**: open `/admin/groups` and `/admin/code-admins` and verify they display **`Code administration requires signing in with Feishu.`**; `/admin/push-queue` and `/admin/notifications` pages render Next's generic error page (HTTP `500`), while their BFF endpoints `GET /api/mega/system-admin/push-queue` and `GET /api/mega/system-admin/notification-event-types` return **`403 MEGA2_CODE_ADMIN_UNAVAILABLE`**.
  - **In Feishu mode** (with a Feishu system admin who is a Mega2 root admin):
    - **`/admin/groups` (Access control)**: Validate strict group name regex (`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`); bind a group to a repo rule and try deleting it → verify Mega2's refusal reason is preserved (`409 MEGA2_CEDAR_CONFLICT`: `Mega2 refused the access-control change: ...`); verify unmatched Cedar principals display as raw principal strings.
    - **`/admin/code-admins`**: Search & add/remove admins via user picker; verify unmatched principals render **`Not a local user`**; verify the last remaining root admin's remove button is disabled with **`The last root admin cannot be removed.`**.
    - **`/admin/push-queue` & `/admin/notifications`**: Verify push-queue snapshot JSON and Mega2 notification event-type controls render properly.

---

## 6. Phase 4: Cross-Layer Integration, Degradation & Lifecycle Tests

### `T-X-01` (P0): Cross-Surface Cedar ACL & Credential Revocation Consistency

- **Environment**: `megaui` stack with `MEGA_CEDAR__ENFORCEMENT=enforce` (default in LAN HTTPS), non-admin user granted sole write membership via `it_writers` (no `/` ancestor grants), with active MegaUI cookie, Mega2 PAT, and bound SSH key.
- **Steps & Expected Result**:
  1. **Before revocation**: The user successfully writes/pushes via MegaUI BFF, Git HTTP (PAT), and Git SSH to the protected path, creating/updating CLs on all three surfaces.
  2. **Immediate revocation** (either remove the user from `it_writers` via Cedar Admin API, or ban the user in `/admin/users` after confirming `mega2.user.credentials.revoke_all` in `/admin/audit` reports `success`) **without restarting any container**:
     - On Cedar group removal: MegaUI BFF write returns `403`, Git HTTP push returns `403`, and Git SSH push is rejected immediately;
     - On user ban (with `revoke_all` = `success`): active MegaUI session immediately bounces to `/signin`, Mega2 tokens/SSH keys are revoked, Git HTTP/SSH auth fails, and `/admin/audit` logs the outcome (if `revoke_all` reported `skipped`/`upstream_failed`/`unknown`, treat Mega2 revocation as uncompleted rather than verified).

### `T-X-02` (P1): Mega2 Unavailability Degradation & Error Boundaries

- **Purpose**: Verify MegaUI's actual error mapping and partial resilience when Mega2 stops or returns errors.
- **Steps**:
  1. Stop only `mega2` using your full `COMPOSE_ARGS` (keep Postgres and `megaui-next` running):
     ```bash
     docker compose "${COMPOSE_ARGS[@]}" stop mega2
     ```
  2. Verify:
     - `GET http://127.0.0.1:7001/api/health` still returns **`200` `healthy`** (`/api/health` checks Postgres only).
     - `/en/workspace`, `/workspace/code`, and `/workspace/cls`: Mega2 read calls exhaust retries (up to 5 attempts, ~3s+ backoff on connection refused) and return **`500 INTERNAL`**; Home shows `MEGA-HOME-LOAD` alert with **Retry** (while `GET /api/mega/workspace` returns the fallback workspace stub), and Code/CL pages degrade gracefully without crashing; Feishu code-admin pages display `"Mega2 cannot be reached. Try again later."` (BFF `503 CODE_ADMIN_API_UNAVAILABLE`).
     - Local DB domains (`/workspace/issues`, `/docs`, `/channels/...`, `/tags`, `/inbox`) continue operating normally.
  3. Restart `mega2`:
     ```bash
     docker compose "${COMPOSE_ARGS[@]}" start mega2
     ```
     Verify clicking **Retry** restores Home/Code/CL views. (Note: MegaUI returns `503 MEGA2_UNAVAILABLE` specifically when `mega2` itself responds HTTP `503` on a write path.)

### `T-X-03` (P1): End-to-End LAN HTTPS Verification

- **Prerequisites**: Completed `T-INST-06`; execute from a second LAN device (or host using `--cacert`).
- **Steps**:
  1. Trust `$SECRETS/ca/ca.crt` in the client OS/browser (macOS Keychain Always Trust; Linux `/usr/local/share/ca-certificates/` + `update-ca-certificates`; Git `http.sslCAInfo`).
  2. Sign in at `https://<host>:8443/en/signin`:
     - Open a doc and verify `wss://<host>:8443/collab` (`101`) and `Live` sync; if testing the `viewer` row or internal authz endpoint from `T-UI-06` step 6, confirm read-only enforcement over `/collab` WSS;
     - Upload an attachment (`/api/upload`) and confirm the returned `https://<host>:10443/mega2/...` image loads directly in the remote browser (no `.orb.local` dependency);
     - Run `git clone` / `push` against `https://<host>:9443/project` and Artifact presigned download via `10443`.
  3. Send a mismatched `Host` header to Nginx (expect `421`); test both omitting `Origin` and sending a mismatched `Origin` on a BFF POST (expect `403 CSRF_ORIGIN_REJECTED`).

### `T-OPS-01` (P0): Re-Running Installer with Volume Retention (Upgrade & Cert Renewal)

- **Steps**:
  1. Against a running instance containing existing Docs, Issues, CLs, and commits, re-run `./deploy-local.sh` with the **same Compose source argument** originally used (running without arguments opens the mode picker and downloads the official Compose rather than re-selecting a prior custom local file):
     ```bash
     cd /Volumes/Data/mega2
     ./deploy-local.sh ./macos-orbstack-megaui-compose.yml
     ```
  2. Keep existing volumes (default) and confirm apply.
- **Expected Result**:
  - All existing data and test accounts remain intact;
  - In LAN HTTPS mode, an existing CA valid for at least 398 days is reused and a fresh 397-day leaf certificate is issued (supporting zero-loss cert renewal);
  - Note: modifying admin emails or Mega2 root admin config does not retroactively rewrite already-sealed initial permissions.

### `T-OPS-02` (P1): Switching Access Mode (LAN HTTPS ↔ Loopback)

- **Steps**:
  1. On a LAN HTTPS installation, re-run `./deploy-local.sh <compose>`, choose **This device only · loopback** in Step 2, and apply;
  2. Inspect running containers and listening ports using `COMPOSE_ARGS`.
- **Expected Result**:
  - The installer tears down only this project's labeled Nginx gateway container without harming other projects;
  - Services revert to loopback (`7001`, `7002`, `9000`) with volumes preserved (clear browser site cookies before signing back in over HTTP).

### `T-OPS-03` (P0): `wipe` Safety Guard & Clean Teardown

- **Steps**:
  1. Verify `wipe` safety: re-run `./deploy-local.sh <compose>`, choose to wipe volumes, enter `yes` (resets selection back to keep and returns to the Volumes menu), then re-open Volumes, choose wipe again, and enter exact lowercase `wipe` → verify the final confirmation screen still defaults selection to **Quit** so pressing Enter accidentally will not wipe data.
  2. Perform a preserving teardown (`down`) using `COMPOSE_ARGS` verified against the resolved `$DEPLOY_DIR/secrets/$PROJECT/deploy-local.compose.yml` alone (require an explicit non-empty `PROJECT`, never fall back to or merge the base Compose template, and stop immediately if `"$SECRETS/deploy-local.compose.yml"` is missing or project evidence mismatches):
     ```bash
     DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
     : "${PROJECT:?Set PROJECT to the actual selected project from deploy-local.sh}"
     BASE_COMPOSE=/Volumes/Data/mega2/macos-orbstack-megaui-compose.yml   # adjust to your stack template
     SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
     test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
       "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     [ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
       "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
     COMPOSE_ARGS=(--project-directory "$(dirname "$BASE_COMPOSE")" -p "$PROJECT" -f "$SECRETS/deploy-local.compose.yml")

     # Stop while preserving named volumes:
     docker compose "${COMPOSE_ARGS[@]}" down
     docker compose "${COMPOSE_ARGS[@]}" ps -a
     docker volume ls
     ```
  3. Only when intentionally deleting containers, gateway, and named volumes (`down -v`), run this separate self-contained destructive teardown block (it re-validates `PROJECT`, `$SECRETS/deploy-local.compose.yml`, and `$SECRETS/.mega2-scope.json`, rebuilds `COMPOSE_ARGS` from the verified `PROJECT`, and requires explicit `wipe` confirmation — or confirm `wipe` in the wizard):
     ```bash
     DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
     : "${PROJECT:?Set PROJECT to the actual selected project from deploy-local.sh}"
     BASE_COMPOSE=/Volumes/Data/mega2/macos-orbstack-megaui-compose.yml   # adjust to your stack template
     SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
     test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
       "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     [ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
       "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
     COMPOSE_ARGS=(--project-directory "$(dirname "$BASE_COMPOSE")" -p "$PROJECT" -f "$SECRETS/deploy-local.compose.yml")

     printf 'Type wipe to delete named volumes for %s: ' "$PROJECT" && read -r confirm && [ "$confirm" = "wipe" ] && {
       docker compose "${COMPOSE_ARGS[@]}" down -v
       docker compose "${COMPOSE_ARGS[@]}" ps -a
       docker volume ls
     }
     ```
- **Expected Result**:
  - Data destruction requires typing `wipe` verbatim plus explicit final confirmation.
  - **Important**: Custom host bind directories (`MEGA2_DATA_DIR` / `MEGA2_*_DIR`) are **not** deleted by `docker compose down -v`; remove them manually if desired. External volumes (`external: true`) are likewise never removed by `docker compose down -v`, so `wipe` refuses them with `UNMANAGED_VOLUME` and `create` treats them as existing data.

---

## 7. Test Sign-Off Checklist

### 7.1 Environment Metadata

| Field | Value |
|---|---|
| Test Date / Tester | |
| Host OS & Docker / OrbStack Version | |
| `mega2` Branch/Commit or Image Tag | |
| `megaui` Branch/Commit or Image Tag | |
| Stack Variant (`megaui` / `storage-only` · Loopback / LAN HTTPS · Local / Feishu) | |

### 7.2 Case Sign-Off Table

| ID | Priority | Test Case | Result (`PASS`/`FAIL`/`N/A`) | Notes / Issue Ref |
|---|---|---|---|---|
| `T-PRE-01` | P0 | `./deploy-local.sh --self-test --strict-engine` offline unit tests with mandatory engine coverage | | |
| `T-PRE-02` | P0 | `./deploy-local.sh --self-test-gateway` 4-stack gateway/TLS check | | |
| `T-INST-01` | P0 | Interactive 3-step install (`megaui` + loopback) | | |
| `T-INST-02` | P0 | Container health, DB/bucket init, secrets & logs check | | |
| `T-INST-03` | P1 | Local-built image co-testing (`MEGA2_DEPLOY_PULL_POLICY=missing`) | | |
| `T-INST-04` | P1 | Custom host data directories & port conflict reassignment | | |
| `T-INST-05` | P0 | `storage-only` mode installation | | |
| `T-INST-06` | P1 | LAN / External HTTPS installation & private CA trust | | |
| `T-INST-07` | P1 | Feishu enterprise SSO setup & wizard behavior | | |
| `T-M2-01` | P0 | Mega2 health, status & OpenAPI / Swagger UI | | |
| `T-M2-02` | P0 | Git Smart HTTP (`review` mode CL creation/update) | | |
| `T-M2-03` | P0 | Git Smart HTTP (`storage-only` direct `main` push) | | |
| `T-M2-04` | P1 | Monorepo path rules, provisioning & ImportRepo | | |
| `T-M2-05` | P0 | Git SSH (`2222`) & mode write-policy verification | | |
| `T-M2-06` | P1 | Git LFS upload & clone verification | | |
| `T-M2-07` | P0 | HTTP file, tree, product write & Git Tags APIs | | |
| `T-M2-08` | P0 | Cedar access control & immediate revocation (`enforce`) | | |
| `T-M2-09` | P1 | OCI container registry (`/v2/` push/pull & chunk limit) | | |
| `T-M2-10` | P1 | Build Artifacts presigned upload & download | | |
| `T-M2-11` | P1 | Agent Traces disabled default & enabled search | | |
| `T-M2-12` | P1 | Libra CLI integration & built-in smoke scripts | | |
| `T-UI-01` | P0 | MegaUI auth, fail-closed middleware & account lifecycle | | |
| `T-UI-02` | P0 | Workspace home, rail nav, ⌘K palette, locale & theme | | |
| `T-UI-03` | P0 | Code browsing, highlighting, Markdown preview & code-image | | |
| `T-UI-04` | P0 | Change Lists (CL) end-to-end review & merge | | |
| `T-UI-05` | P0 | Issues creation, properties, comments, reactions & state | | |
| `T-UI-06` | P0 | Collaborative Docs & real-time `megaui-collab` sync | | |
| `T-UI-07` | P0 | Channels (public/private) & Direct Messages | | |
| `T-UI-08` | P1 | Tags (Releases), Images, Inbox, Sessions & Upload | | |
| `T-UI-09` | P0 | User Settings 8 sections (incl. SSH / PAT / Bot Grants) | | |
| `T-UI-10` | P0 | System Admin console & Bot Delegated API | | |
| `T-X-01` | P0 | Cross-surface Cedar ACL & credential revocation consistency | | |
| `T-X-02` | P1 | Mega2 unavailability degradation (500 / local resilience / 503) | | |
| `T-X-03` | P1 | End-to-end LAN HTTPS cross-device verification | | |
| `T-OPS-01` | P0 | Re-running wizard with volume retention & cert renewal | | |
| `T-OPS-02` | P1 | Access mode switch (LAN HTTPS ↔ loopback) | | |
| `T-OPS-03` | P0 | `wipe` safety confirmation guard & clean teardown | | |

---

## 8. Troubleshooting

| Symptom | Likely Cause | Diagnosis & Resolution |
|---|---|---|
| **502 when accessing RustFS or presigned Artifact URLs** | Local system proxy (e.g., Clash) intercepts loopback or `.orb.local` traffic | Check `env \| grep -i proxy`; test with `curl --noproxy '*'` and configure explicit direct/bypass rules for `127.0.0.1` and `*.orb.local` |
| **Artifact download fails with `SignatureDoesNotMatch`** | Presigned URL host was altered (e.g., replacing `mega2-rustfs.orb.local:9000` with `127.0.0.1:9000`) | Presigned host is SigV4-signed—never alter it. Ensure OrbStack DNS resolves `mega2-rustfs.orb.local` on macOS, or use LAN HTTPS (`10443`) for remote clients |
| **Docs stay on `Connecting…` or never reach `Live`** | (1) Loopback image lacks inlined `NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL` and `MEGA_COLLAB_BROWSER_URL` is unset; (2) HTTPS page using `ws://` triggers Mixed Content | Inspect `<html data-collab-url=...>`; set `MEGA_COLLAB_BROWSER_URL=ws://127.0.0.1:7002` locally or `/collab` on HTTPS; check `curl -fsS http://127.0.0.1:7002/health` |
| **LAN sign-in fails or every save returns `403 CSRF_ORIGIN_REJECTED` / Nginx `421`** | Browser origin (scheme/host/port) differs from `APP_BASE_URL` / `BETTER_AUTH_URL` / Nginx `server_name` | Access only the exact URL printed by the installer (don't swap IP vs domain); confirm client trusts `~/.mega2/secrets/<project>/ca/ca.crt` |
| **Signed-in cookie still gets `401` or redirects to `/signin`** | Browser extension or reverse proxy injects `Authorization` / `Proxy-Authorization` / `x-api-key` (`resolveWebActor` rejects non-human auth headers and treats request as unauthenticated) | Strip non-human auth headers at the proxy or test in a clean browser profile |
| **User receives `403` pushing to `/project` after editing profile** | MegaUI propagates Better Auth **Name** as the Mega2 principal; renaming changes the identity and breaks `tester`'s Cedar grant | Keep Name aligned with the granted Cedar principal or update Cedar rules |
| **Admin sees Feishu prompt on Access Control / Code Admins or Push Queue errors** | Default `deploy-local.sh` uses `legacy` local auth; `requireSystemCodeAdmin` requires a Feishu session | Expected in legacy mode; test those admin pages with `AUTH_MODE=enterprise` + `AUTH_PROVIDER=feishu` |
| **`website-db-init` fails and blocks `megaui-collab` / `megaui-next`** | Postgres error or misconfigured `DATABASE_URL` pointing to `mega2` DB | Run `docker logs <website-db-init-container>`; ensure `DATABASE_URL` targets the separate `megaui` database |
| **Local image rebuilds appear ignored** | Mismatched tags across the three MegaUI images, or `pull_policy: always` pulled `latest` | Build `megaui`, `megaui-db-init`, and `megaui-collab` with the same tag and deploy with `MEGA2_DEPLOY_PULL_POLICY=missing` or `never` |
| **Installer skips updating test account due to password mismatch** | Retained database volume already has `tester@mega2.local` with a different password | Use the existing password from `~/.mega2/secrets/<project>/test-account.json` or wipe volumes |
| **Repository `cargo test` LFS tests fail with version mismatch** | Repo-level `integration_git_lfs` tests pin exact host and `git-cli` versions (currently `git-lfs/3.8.1`) | Ordinary smoke tests only need any working `git-lfs`; for repo `cargo test`, align versions per [`../development.en.md`](../development.en.md) |
| **Inspecting detailed install and service logs** | Need to diagnose startup or runtime failures | Install logs: `~/.mega2/logs/deploy-local-*.log`; container logs: `docker compose "${COMPOSE_ARGS[@]}" logs -f mega2 megaui-next megaui-collab` |

### Read-only whitelist checks (DL-16)

Run the in-set adapter from the source tree:

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_cli --dry-run --json'
```

The public command `./deploy-local.sh test` defaults to `--mode=read-only`. Run `./deploy-local.sh test --mode=read-only --dry-run --json` to print the matrix without sending requests.

| Check | Expectation |
|---|---|
| `GET /api/v1/status` | HTTP 200 and body `http ready` |
| `GET /api/openapi.json` | HTTP 200 and a `paths` object |
| Git v2 `GET /info/refs?service=git-upload-pack` | exactly one capability advertisement, no ref lines, final flush present |
| `mega_refs` / `mega_ref_tombstones` | row count and digest unchanged, including a write on the first Git request |
| user identities | unchanged across `access_token` and `ssh_keys` |
| Traces | `SKIP(traces-disabled)` when traces are off; otherwise one authorized `GET /api/v1/traces/capabilities` |
| Methods | no `DELETE`, `POST`, `PUT`, or `PATCH` |

`/api/v1/health` is not the health route. Listings under `/api/v1/repos`, `/api/v1/users`, `/api/v1/refs`, and `/api/v1/tombstones` are not registered.

### Scope-filtered snapshot checks (DL-127)

The scope prefix defaults to `dltest-` (configurable via `scope_prefix`). Match the start of a username, a repository path segment or the name immediately after `refs/heads/` or `refs/tags/`. Refs and tombstones also match by repository path. Ignore incidental substrings such as `fix-dltest-parser` and matches in unrelated fields. Added or missing owned rows fail the run. Foreign additions count toward `ignored` in both human and JSON summaries, even on failure.

The check reads every snapshot page. Losing the `items` field is an inconclusive failure, not an empty listing.

### Default post-deploy hook checks (DL-56)

After a healthy wizard deploy, the success summary starts with the translation pair `本机访问` / `On this device`. That call runs the post-deploy hook once. Confirm the matrix ran, a failure returned non-zero, and containers and volumes were left in place.

| Switch | Expectation |
|---|---|
| default | one read-only run after the success summary begins |
| `MEGA2_POST_DEPLOY_TEST=off` | zero probes, skip recorded on the existing manifest |
| `SKIP_POST_TEST=1` | zero probes, skip recorded on the existing manifest |
| sourced `dl_run_post_deploy_after_health --skip-post-test` | zero probes, skip recorded |
| `./deploy-local.sh --skip-post-test` | accepted, probes skipped |

Events are NDJSON v1 records with `schema_version` 1, `event` `test.result` or `test.summary`. Writeback uses `sync_manifest_durable` and `load_manifest`. An empty directory does not become a manifest. Parent-directory sync failure leaves `.manifest-sync-pending` and `MANIFEST_DIR_SYNC_PENDING`. A failed `os.replace` stays an `OSError` and does not leave that marker.

### External TLS gateway checks (DL-30)

Supply an explicit external target. The read-only runner fills the gateway host, Web port, object port, CA path, and SNI from the effective deployment state when the plan omits them. The active `default.conf` is discovered independently from the Compose mount of `/etc/nginx/conf.d/default.conf`, or from `targets.gateway_config`.

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_external_probe 127.0.0.1 8443 /path/to/ca.crt --sni gw.example.test --host-header gw.example.test --web-port 8443 --object-port 10443'
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_external_probe 127.0.0.1 10443 /path/to/ca.crt --mode storage-only --sni gw.example.test --host-header gw.example.test --object-port 10443'
```

| Check | Expectation |
|---|---|
| no `ca_file` | system trust handshake succeeds |
| `ca_file` | supplied CA handshake succeeds |
| private CA negative control | system roots refuse a private CA with `certificate-verify-failed`; a public `ca_file` may still be accepted |
| SAN | unlisted hostname is refused with a hostname mismatch |
| wrong Host | verified session returns `421` |
| Web `/api/health` | verified handshake; `/` may return `302` |
| Web `/api/internal` | `404` in `megaui`; `SKIP(storage-only-no-web)` in `storage-only` |
| object `/_mega_gateway_health` | `200` on the object port |
| Host passthrough | reported `upstream_host` matches the sent header, or the object location in the active config sets `proxy_set_header Host $http_host;` |
| plaintext | client status `400`; reported upstream count is `0`; a missing count is unavailable, not a verified zero |
| `access=local` | every external row is `SKIP(access-local)` |

The command above must be sourced. A child `./deploy-local.sh` process cannot install the function in its parent. Nginx maps `497` to `400`.

### Reversible-write checks (DL-17)

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_reversible --dry-run --json'
```

The public `./deploy-local.sh test --mode=reversible-write` entry is open. Add `--dry-run --json` to preview the matrix. The post-deploy hook never selects this mode.

| Shape | Auth | Resource | Decision |
|---|---|---|---|
| `megaui` | Bearer | tag | run |
| `megaui` | none | tag, webhook, OCI upload | `SKIP(auth-required)` |
| `megaui` | cookie | access token | run |
| `megaui` | Bearer only | access token | `SKIP(session-required)` |
| `megaui` | any | SSH / GPG | `SKIP(ssh-disabled)`, `SKIP(gpg-disabled)`, or `SKIP(session-required)`, otherwise run |
| `storage-only` | any | webhook | `SKIP(storage-only-no-webhook)` |
| `storage-only` | cookie | access token | run only when OCI, user tokens, and `website_api_base_url` are set; otherwise `SKIP(storage-only-no-user-tokens)` |
| `storage-only` | any | SSH / GPG | `SKIP(storage-only-no-ssh)` / `SKIP(storage-only-no-gpg)` when the feature is enabled |
| any | `oci` disabled | OCI upload | `SKIP(oci-disabled)` |

| Resource | Create | Delete | Locator | Delete status | Auth |
|---|---|---|---|---|---|
| tag | `POST /api/v1/tags` | `DELETE /api/v1/tags/{name}` | tag name | 200 | Bearer |
| access token | `POST /api/v1/user/token/generate` | `DELETE /api/v1/user/token/{key_id}` | numeric id | 200 | cookie |
| SSH key | `POST /api/v1/user/ssh` | `DELETE /api/v1/user/ssh/{key_id}` | numeric id | 200 | cookie |
| GPG key | `POST /api/v1/gpg/add` | `DELETE /api/v1/gpg/remove` | `key_id` | 200 | cookie |
| webhook | `POST /api/v1/webhooks` (`active: false`, no `name`) | `DELETE /api/v1/webhooks/{id}` | numeric id | 200 | Bearer |
| OCI upload | `POST /v2/{repo}/blobs/uploads/` | `DELETE /v2/{repo}/blobs/uploads/{uuid}` | UUID | 204 | Bearer |

Token listings are matched with Mega2's mask, not the raw secret. The constant `******` and an unenveloped list are refused. The intent log is `test-intents.ndjson` in the project directory, directory mode `0700`, file mode `0600`, with a unique `dltest-` marker written before create. A failed `CommonResult` does not authorize a delete.

### Independent absence and signal-cleanup checks (DL-57)

Check the following after a reversible run or a runner test with recording doubles.

| Check | Expectation |
|---|---|
| `gpg_key` SQL | read-only `SELECT count(*)` filtered by `user_id`, `key_id`, and `fingerprint` from `gpg_key.rs` |
| `oci_upload` SQL | read-only `SELECT count(*)` filtered by `uuid` and `repo_name` from `oci_upload.rs` |
| identity | expected database, instance, and host are independent of `reader.identity()`; the reader is not compared with itself |
| pre-delete visibility | the same instance shows the target row before delete; otherwise the result is not `VERIFIED_ABSENT` |
| missing credentials, query failure, wrong database, same name on another instance or host | `UNVERIFIED_MANUAL_CHECK` |
| tag / token / SSH / webhook listing | exact locator match; tag pages send `path=/`; cursor termination; `MAX_PROBE_PAGES = 100` |
| non-2xx, failed `req_result`, malformed locator, truncated full page, decode error | refused; not treated as absence |
| report | only `VERIFIED_ABSENT`, `SKIP`, and `UNVERIFIED_MANUAL_CHECK`; one row per operational asset; residue is a separate failure |
| `SIGINT` | `dl_test_reversible` arms cleanup from `DL_TEST_INTENT_ROOT` or the resolved state directory; pending `dltest-` assets are deleted through a real contract deleter; a second run is a no-op |
| `404` versus `500` | only HTTP status `404` counts as already absent; a name containing `404` with status `500` stays unresolved |
| `--keep-test-data` | documented retention boundary; enforcement remains DL-128 |

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_reversible --dry-run --json'
```

### Absence and signal cleanup (DL-57)

A non-2xx listing page is refused. `SKIP` is a report state, not a verified delete. Missing credentials, query failure, the wrong database, and the same name on another host stay `UNVERIFIED_MANUAL_CHECK`. Tag list requests include `path=/`. `SIGINT` cleanup is idempotent and treats HTTP 404 as already absent. Public execution remains DL-128.

### Reversible-write adapter (DL-128)

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_reversible --dry-run --json'
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_reversible --config plan.json --json'
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_reversible_keep_data --config plan.json --json'
```

The public `./deploy-local.sh test --mode=reversible-write` entry is open. Add `--dry-run --json` to preview the matrix. The post-deploy hook never selects this mode. The sourced adapter executes SSH deletion by numeric ID after matching the fingerprint and GPG deletion by `key_id`. `--keep-test-data` never reports a zero-residue pass. Configure the read-only probe with `database.name`, `database.instance_id` or `database.host`, and `database.readonly_dsn`. The reader observes the live database name and server address. `database.instance_id` must match that address, or the database name when the address is empty. A wrong database, the same name on another host, a query failure, and missing credentials each stay `UNVERIFIED_MANUAL_CHECK`. `run-context.json` does not store the bearer token. An in-run signal leaves `kept: true` assets; explicit `--signal-cleanup` removes them.

### Full-disposable adapter (DL-18)

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_disposable --dry-run --json'
```

DL-18 specifies `./deploy-local.sh test --mode=full-disposable` as the standalone command. Check dispatch with `--dry-run --json` first. If the build returns `UNKNOWN_SUBCOMMAND`, it lacks public routing. The adapter above checks the runner separately. In 8168b82 only the adapter is wired. The sourced adapter dry-run creates nothing. A non-dry run deletes only the child directory it allocated, tears down a failed `compose up`, and compares production files and the external row after destroy. The stack wires `MEGA_DATABASE__DB_URL`, `MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID`, Redis, the `dltest` bucket, and mega2 `service http` on port 8000. Review, OCI, and schema cases require an observed operation. Residue includes leftover containers and volumes. `INT` and `TERM` are forwarded to the runner.
