# Mega2 Configuration Reference

English · [中文](configuration.zh.md)

This document is the operator's guide to the mega2 configuration system: load order, secret management, hot reload, a per-section tour, startup validation, and `config validate`. The fully commented per-key sample is authoritative in [`config/config.toml`](../config/config.toml) and is not duplicated here. Repository behavior is covered by the [User Guide](./user-guide.md); deployment steps are in the [Deployment Guide](./deployment.md).

The config module lives in `src/config/` (loader / model / source / expand / secret / validate / reload). Global flags are `--config <path>` and `--profile <name>` (equivalent environment variables `MEGA_CONFIG` / `MEGA_PROFILE`).

## 1. Load order and sources

The base config file is the **first hit** in this order (`src/config/loader.rs`):

1. `--config <path>` (CLI; source name `cli`)
2. `MEGA_CONFIG` environment variable (`env`)
3. `./config/config.toml` (current working directory; only if it exists, `cwd`)
4. `$MEGA_BASE_DIR/etc/config.toml` (`global`)
5. None of the above → a default config is generated and written to `$MEGA_BASE_DIR/etc/config.toml` (`default_generated`)

Read-only / existing-config commands (e.g. `config validate`, `service init`) use `load_readonly` / `load_existing`: a file named via rules 1–2 that does not exist is an immediate error, and they **never** generate a default config — no side effects on the very system they were asked to observe.

**Profiles**: `--profile prod` (or `MEGA_PROFILE=prod`) selects the sibling file `config.prod.toml` next to the base config (derived from the base file name: `<stem>.<profile>.<ext>`). Profile names allow only ASCII letters / digits / `-` / `_`; a missing profile file is an error. CLI `--profile` wins over `MEGA_PROFILE`. Merge order: **base file → profile file → environment variables** (the profile is merged before env; env always wins last).

**Container configuration.** The image runs as UID/GID `10001:10001` with `MEGA_CACHE_DIR=/var/lib/mega2/cache` by default. Grant read access to configuration files and write access to data and cache directories. The default command omits `--config`. Set `MEGA_CONFIG` to `/etc/mega2/config.toml` (default trunk) or `/etc/mega2/config-review.toml` (review) and mount the corresponding file read-only. Check for push policy overrides in the environment, then follow the [deployment guide](deployment.md) to inspect `/api/v1/cl/list` in `/api/openapi.json`. Only review exposes this route.

**Environment overrides**: the pattern is `MEGA_<SECTION>__<KEY>`; the double underscore is the hierarchy separator (`src/config/source.rs`). Example:

```bash
MEGA_DATABASE__DB_URL='postgres://mono-pg:5432/mono' \
MEGA_OAUTH__ALLOWED_CORS_ORIGINS='https://app.example.com,https://app2.example.com' \
  mega2 --config /etc/mega2/config.toml service http
```

**Strict mode**: unknown and removed fields are rejected at parse time (`reject_unknown_fields`), never silently ignored — a leftover `[mail]` section or `[monorepo].merge_writer` key fails startup. `config validate` reports ignored compatibility fields as warnings (without printing secret values); `--deny-warnings` escalates them to failure in automation.

## 2. Secret management

Credentials are never committed in `config.toml`. Two injection mechanisms:

- **SecretRef**: `vault://secret/<name>#<field>`, resolved through the embedded Vault (`libvault` crate + `src/contract/vault/`). `SecretRef`'s `Debug` / `Display` are always the redacted `vault://secret/***#***`; error text contains neither the real path nor the value.
- **File mounts**: `${file:/run/secrets/xxx}` expands to the file contents at load time (`src/config/expand.rs`). A value containing `${file:...}` must consist only of placeholders and literal text — it cannot be mixed with `${var}`; an unterminated `${file:` is rejected as well.

Only these config secrets can be stored in the mega2 Vault through `config secret` (see `src/commands/config.rs`): `redis.url`, `notification.webhook.token`, `object_storage.s3.access_key_id`, `object_storage.s3.secret_access_key`, and `storage_events.targets.<id>.secret_ref`. **Database credentials are deliberately excluded** because Vault needs them during bootstrap; keep them in deployment or environment secrets. Each field uses a fixed namespace such as `config/prod/redis/url`. `config validate` checks the SecretRef format but does not resolve it.

```bash
# Print the canonical URI (does not touch the Vault)
mega2 --config /etc/mega2/config.toml config secret ref \
  --vault-path config/prod/redis/url --field value

# Store / rotate (the value is read from stdin only; --value-stdin is required)
printf '%s' "$REDIS_URL" | mega2 --config /etc/mega2/config.toml \
  config secret set redis.url \
  --vault-path config/prod/redis/url --field value --value-stdin
mega2 --config /etc/mega2/config.toml config secret rotate redis.url \
  --vault-path config/prod/redis/url --field value --value-stdin < /run/secrets/new-redis-url

# Verify resolvability (does not print the value)
mega2 --config /etc/mega2/config.toml config secret check redis.url \
  --vault-path config/prod/redis/url --field value
```

After `rotate`, restart services that consume the secret; new resolutions and `config validate --resolve-secrets` use the rotated value immediately.

**Vault operations** (`config vault *`, all load via VaultBootstrap and never start a service): `reset` (rebuild; destructive, requires `--force`; the previous core key is backed up automatically), `rekey` (re-splits the unseal shares, requires `--force`; note it only re-splits the current KEK — previously exported share sets still unseal the vault, and invalidating them requires a full KEK rotation), `backup <destination>` (exports the core key plus `.meta.json`), `restore <source>` (overwrites core_key.json, requires `--force`, verifies the vault unlocks after restore).

**Vault key path**. Both the full configuration and the minimal Vault bootstrap read `core_key_path` under `[vault]`. We recommend an absolute path so the service and maintenance commands use the same key even when their working directories differ. Empty and whitespace-only values are rejected. For maintenance commands supporting `--key-path`, that option takes precedence over `MEGA_VAULT__CORE_KEY_PATH`, then `vault.core_key_path` in the configuration file, then `vault/core_key.json` under `MEGA_BASE_DIR`. A path change requires a restart and does not move the key. Verify the key matches the database before switching all replicas. See the [read-only mount example](deployment.md).

**[vault.audit]**: secret-access auditing, enabled by default. `sink = "tracing"` (default; the `vault_audit` target, infallible) or `"file"` (append-only JSONL, fsync'd per record, requires `file_path`); with `fail_closed = true`, a failed audit write fails the secret operation itself (default false, fail-open). Audit records contain only the operation, logical name, outcome, and caller — **never the secret value**.

## 3. Hot reload

While a service runs, `ConfigReloadWatcher` polls the base config and profile file mtimes/sizes every **5 seconds** (`CONFIG_RELOAD_POLL_INTERVAL` in `src/commands/service/mod.rs`). A candidate config first passes full `Config::validate`; an invalid one is rejected and the current snapshot is kept. A valid candidate is split per field (`src/config/reload.rs`):

**Applied live** (`applied_fields`; if a subscriber's apply fails, everything rolls back and the new snapshot is not published):

- `log.level` / `log.print_std` / `log.with_ansi`
- `artifacts_gc.interval_secs` / `grace_secs` / `batch_limit`; `artifacts_gc.enable` applies live only **true → false** — enabling from false requires a restart
- `buck.cleanup_interval` / `completed_retention_days`; `buck.enable_session_cleanup` applies live only **true → false** — enabling from false requires a restart
- `notification.enabled` (the notification section snapshot is swapped live; an enabled flip counts as applied)
- `views.worker_interval_secs` / `batch_size` / `max_append_walk` / `sync_catch_up_commits` / `max_filters` / `max_concurrent_cold_starts` / `register_rate_per_token`

**All other fields** (`database.*`, `vault.core_key_path`, `redis.url`, `base_dir`, `monorepo.*`, `git.*`, `pack.*`, `lfs.*`, `blame.*`, `object_storage.*`, `oauth.*`, `storage_events.*`, `github_sync.*`, `views.enabled`, `views.allow_anonymous_register`, buck upload limits, `vault.audit`, `cedar.enforcement`, `bot_auth.*`, etc.) are only recorded in `restart_required_fields` — visible in the logs, snapshot unchanged — and take effect on process restart. Hot reload never writes new secret values back into the snapshot, never downgrades an active `cedar.enforcement` or `bot_auth` runtime snapshot (even alongside hot-reloadable changes), and reports never contain secret values.

## 4. Section guide

One line of purpose and the key entries per section; full comments and defaults are authoritative in [`config/config.toml`](../config/config.toml). Everything is restart-required except the whitelist in §3.

- **`base_dir`** (top level): data root (logs, local objects, LFS, caches), overridable via `MEGA_BASE_DIR`; the `${base_dir}` placeholder expands inside path fields in the sample.
- **`[log]`** controls tracing output. You can reload `level` (trace through error), `print_std` and `with_ansi` at runtime. `format` defaults to `"text"`, accepts only `"text"` or `"json"` and requires a restart to change. For cluster collection of container logs, set `MEGA_LOG__FORMAT=json` and `MEGA_LOG__PRINT_STD=true`. With `print_std = false`, logs rotate hourly under `logs/` in the cache directory. Both destinations emit one event per line without ANSI colors in JSON mode. `with_ansi` affects only text logs on stdout. Rust callers using `LogConfig` struct literals must supply `format` or include `..LogConfig::default()`.
- **`[database]`**: PostgreSQL only (`db_type = "postgres"`). `db_url`, pool `max_connection` / `min_connection`, `acquire_timeout` / `connect_timeout`, `sqlx_logging`. Inject credentials via `MEGA_DATABASE__DB_URL`, not via Vault SecretRef.
  - `auto_migrate` defaults to `true`. Set `MEGA_DATABASE__AUTO_MIGRATE=false` to disable it. Changes require a restart. Startup then checks migration history, the queue control row and the metadata table family in a read-only transaction. Normal runtime reads and writes still require their usual privileges. See the [deployment guide](./deployment.md).
  - When migrating Rust code that constructs `mega2_core::config::DbConfig` with a full struct literal, add `auto_migrate: true` to preserve the previous behavior. Struct literals with `..Default::default()` and TOML files that omit the field pick up this value automatically.
  - With automatic migration enabled, `acquire_timeout` limits both pool acquisition and the startup migration lock wait. The main and review samples specify 3 seconds. The built-in default is 5 seconds.
- With snapshots enabled in **`[mst2]`**, review mode requires `auth_token`. A configured token must be nonblank in every mode. Token rotation requires a restart. The reload report lists the field name `mst2.auth_token` in `restart_required_fields` without the secret value. The TOML key `mst2.auth_token` and environment variable `MEGA_MST2__AUTH_TOKEN` retain their input formats. The environment variable takes precedence. Debug and serialized configuration output redact the value. Rust callers must migrate `Mst2Config.auth_token` from `Option<String>` to `Option<SecretString>` and construct it explicitly with `mega2_core::config::secret::SecretString::new`. Call `.expose_secret()` only at the authentication boundary. Never log the plaintext. `mst2.writer_epoch` defaults to `1`, must be a positive 64-bit signed integer (`>= 1`), and requires a restart to take effect (`restart_required_fields`). Advance the database epoch via `service advance-writer-epoch --yes` only after stopping older writers, then restart writers at the matching `mst2.writer_epoch`. `mst2.publication_enabled` defaults to `false` (provisional per-tip sequence mode); changes require a restart (`restart_required_fields`).
  - `mst2.reclamation_mode` defaults to `"derived_only"`: only MST/2-derived data (frame caches, temporary files and the protected metadata graph) is reclaimed, and shared Git raw blobs are never deleted. `"derived_and_shared_git"` also allows deleting shared Git raw blobs, but each object must first be proven unreferenced by every snapshot, prepare, active lease, LIVE retention node and active locator generation through `GitRetentionPort`. This mode requires `mst2.enabled` and `mst2.publication_enabled`; without a wired port (for example, storage other than PostgreSQL) the service refuses to start instead of only warning. Changes require a restart.
  - `mst2.max_retention_bytes` is unset by default (unlimited). When set, a new prepare that would push retained bytes over the limit is refused with `TEMPORARY_UNAVAILABLE` (the message starts with `SPACE_PRESSURE`) instead of reclaiming data an active lease still covers; replaying a committed prepare is never refused. It cannot be `0`. Changes require a restart.
- **`[monorepo]`**: `import_dir` (default `/third-party`, the ImportRepo multi-branch exception), `admin`, `root_dirs` (directory initialization), `object_format` (`sha1` by default; `sha256` / `blake3` require Libra), `push_policy` (`trunk` by default, which requires an explicit `git.push_auth`; the review sample is [`config-review.toml`](../config/config-review.toml)), and `max_push_commits` (the trunk push-chain limit). User-visible path and push behavior is in the [User Guide](./user-guide.md); the full key list and defaults are in [`config.toml`](../config/config.toml).
  - **Path validation:** `config validate`, service startup, and hot-reload candidates use the same checks and report the invalid field.
    - **`root_dirs` entries:** each entry must be a unique single path component: no `/`, `\`, or NUL; not empty, `.` or `..`; no leading or trailing spaces; and not a reserved root entry (`.cedar`, `.mega_cedar.json`, `.buckroot`, `.buckconfig`, or `.git`, case-insensitive). `.view` and `.filter` also cannot be `root_dirs` entries or the first `import_dir` component, and match exact case.
    - **`import_dir`:** must be a canonical absolute non-root path with no trailing slash, `//`, `.` or `..` segments, NUL, or `\`; its first component must appear in `root_dirs`. Paths under `import_dir` always use ImportRepo semantics, even when `root_dirs` contains that name.
    - **When changes apply:** `root_dirs` creates directories only during initial setup; changing it later requires a restart and does not add or remove directories in an initialized repository. See the [initialization manual](./manual/monorepo-init.md).
  - **View reserved names:** `.view` and `.filter` are view URL names reserved by complete, exact-case first-component matching; `.viewer` and `.View` are unaffected, and this rule is independent of `[views].enabled`.
    - **Writes and pushes:** Provisioning and product writes return `MONO_PATH_INVALID` for paths beginning with either name, and trunk Git pushes that create those paths are also rejected; review pushes do not use this creation classification, and existing `mega_refs` rows for those paths are caught by the startup check below. Once the view URL entry point ships, those Git URLs are answered by it and do not enter Monorepo dispatch.
    - **Startup check:** With `enabled = true`, HTTP and SSH check root-tree entries and every `mega_refs` row before binding (regardless of ref name, CL status, or a leading slash in the path); a conflict or unreadable root tree rejects startup, while `enabled = false` skips the check.
    - **Error messages:** Conflict errors list each `root tree entry "<name>"` or `mega_refs path "<path>"` with Rust `{:?}` quoting, include `[views] enabled = false`, `docs/configuration.md`, and `View reserved names`, and contain no value read from configuration.
    - **Existing conflicts and upgrades:** No supported removal path exists for an existing root-tree or `mega_refs` conflict: keep `enabled = false`; this plan provides no cleanup SQL. After upgrade, a `root_dirs` value containing `.view` or `.filter` is rejected and must be renamed or removed; changing configuration does not alter an initialized root tree.
- **`[monorepo.rename]`**: move/rename detection for diff classification: `similarity_threshold` (0-100), `rename_limit` (0 = unlimited).
- **`[pack]`**: receive-pack decode resources. `pack_decode_mem_size` / `pack_decode_disk_size` (K/M/G, KiB/MiB, and percentages supported), `pack_decode_cache_path`, `clean_cache_after_decode`, `channel_message_size`, `save_entry_concurrency`.
  - On Linux, percentages and fractional ratios for `pack_decode_mem_size` use the smallest of host RAM and the visible memory limits from the current cgroup up to the mount root. The decoder reads `memory.max` on v2 and `memory.limit_in_bytes` on v1. On Linux the process reads these limits once, when it first initializes a proportional decode budget. Restart the process after changing limits in place. It uses host RAM on other platforms or when no finite limit is readable. In TOML, use `"25%"` or `"0.25"`. For the environment override, use `MEGA_PACK__PACK_DECODE_MEM_SIZE=25%` because a bare decimal is parsed as a float and rejected. Lower the absolute default of `"4G"` explicitly for small pods. See the [deployment guide](deployment.md).
- **`[lfs]`**: `[lfs.ssh].http_url` (href base for SSH transfer; LFS payloads still move over HTTP) and `[lfs.local].lfs_file_path`. In trunk mode, LFS authorization follows `git.push_auth`; see the [Deployment Guide](./deployment.md).
- **`[object_storage]`**: global backend for Git blobs, LFS, and artifacts. `storage_type` can be `local`, `s3`, `s3compatible`, or `gcs`; provider-specific settings live under `[object_storage.s3]`, `[object_storage.gcs]`, and `[object_storage.local]`. `config validate` rejects `vault://` values in S3 access keys; inject bootstrap credentials through the environment, a profile, or deployment secrets. Optional `object_storage.s3.public_endpoint_url` (`s3compatible` only) sets the host that presigned URLs are signed for, so clients that cannot reach `endpoint_url` (for example a compose-internal address) can still follow artifact and LFS presigned URLs; it must be a bare http(s) origin (no credentials, query, fragment or path) and changing it requires a restart.
- **`[oauth]`**: website Better Auth session validation. `website_api_base_url`, `session_cookie_names` (omitted = Better Auth default cookie names), `allowed_cors_origins` (empty = built-in development defaults; env override is a comma-separated list). See the Architecture Guide for the service boundary.
- **`[blame]`**: large-file thresholds and traversal resources: `max_lines_threshold`, `max_size_threshold`, `default_chunk_size`, `max_commits_in_memory`, `enable_caching`.
- **`[redis]`**: `url`. Cache / distributed locks / snowflake worker leases, etc.; may be Vault-backed via SecretRef.
- `MEGA_SNOWFLAKE_DOMAIN` defaults to an empty string. Assign distinct, stable values to independent or cloned clusters that share Redis and the same PostgreSQL endpoint alias. Cutover and runtime must agree. Changing the value changes the database digest. See [database admission and ID allocation](deployment.md#snowflake-id-allocation).
- Set `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER=true` for existing deployments, clones and environments with uncertain issuance history. Apply it to every process that creates the full application context, including service replicas and one-off jobs running `authz bootstrap-admin` or `debug storage-smoke`. This requires explicit cutover. Only an unset variable or `false` (case insensitive) permits [registration during first migration](deployment.md#snowflake-id-allocation). Other values disable automatic registration.
- Automatic registration requires the full application to migrate the empty catalog first. If another command migrates first, follow the [explicit cutover procedure](deployment.md#snowflake-id-allocation) to verify history before standalone initialization or startup. `service migrate --confirm-snowflake-cutover` uses the configured direct Redis URL. Plain `service migrate` does not access Redis.
- For [single-database recovery](deployment.md#snowflake-id-allocation), add `--recover-snowflake-through <epoch_ms>` to confirmation only after fencing writers, draining leases and auditing the bound. Supply UTC Unix milliseconds on the command line. Keep the value out of configuration.
- In shared domains, rotate only on the first database. Supply the same bound and add `--join-snowflake-generation <uuid>` for all others. Keep issuers stopped until every member is registered.
- Plain migration leaves a Vault reference in `redis.url` unresolved. Explicit confirmation returns `snowflake_redis_override_required` for an unresolved reference. Securely inject `MEGA_REDIS__URL` for the same instance and logical database into the migration process alone. See the [deployment steps](deployment.md#snowflake-id-allocation). Before each confirmation, recovery or join, check the instance, port and logical database. Remove the temporary override as soon as the command exits and start with the original reference.
- Run `mega2 config validate --deny-warnings --show-sources` to check environment variable names. Strict validation recognizes the runtime variables `MEGA_SNOWFLAKE_DOMAIN` and `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER`. It flags unknown names only under the uppercase `MEGA_` prefix. Check the deployment directly for missing or incorrectly capitalized prefixes. It does not check Redis registration.
- Specify the host, port and database in the PostgreSQL URL authority and path. Snowflake admission rejects `host`, `hostaddr`, `port` and `dbname` query parameters because they can override the connection target. With no explicit port, SQLx uses a valid `PGPORT` or falls back to 5432. Set the same explicit port for cutover and runtime.
- Match the normalized `host:port/dbname`, current schema and `MEGA_SNOWFLAKE_DOMAIN` across the Kubernetes cutover Job, Compose `mega2-snowflake-cutover` and application Pod. Never mix direct primary connections with PgBouncer or different aliases. These seven inputs determine `snowflake_db_id`. See [cutover and recovery](deployment.md#snowflake-id-allocation).

  | Inputs | When to recheck |
  | --- | --- |
  | Database OID, `current_database()`, `current_schema()` | Restoring into a new database, upgrading, renaming or changing the search path. An in-place restore can retain the identity. |
  | First `seaql_migrations` row's `version` and `applied_at` | The first row is ordered by `applied_at` and `version COLLATE "C"` ascending. Rebuilding migration history can change identity. Appending later records leaves that row in place. |
  | Normalized endpoint and `MEGA_SNOWFLAKE_DOMAIN` | Lowercase the host, use the effective port and percent-decode the database path. Recompute after host, port, database name or domain changes. A physical clone can retain every field. Check isolation for independent clones. |

- **`[buck]`**: Buck upload API: session and file limits (`session_timeout` / `max_file_size` / `max_files` / `max_concurrent_uploads`), server-side rate limiting (`upload_concurrency_limit` / `large_file_concurrency_limit` / `large_file_threshold`), session cleanup task (`enable_session_cleanup` / `cleanup_interval` / `completed_retention_days`, partially hot-reloadable — see §3).
- **`[artifacts_gc]`**: GC of unreferenced artifact blobs (`enable` / `interval_secs` / `grace_secs` / `batch_limit`), default off; tuning hot-reloads, enabling from false requires a restart.
- **`[views]`**: experimental deterministic history projections, default off. `enabled = true` requires `monorepo.push_policy = "trunk"` and `monorepo.object_format = "sha1"`; see [`config/config.toml`](../config/config.toml) for fields and defaults.
- **`[notification]`**: `enabled` global kill switch (hot-reloadable); optional `[notification.webhook]` outbound channel (`url` is non-secret, `token_ref` is a SecretRef). The sample config documents every supported field.
- **`[vault]` / `[vault.audit]`**: see §2.
- **`[cedar]`**: `enforcement = "off" | "shadow" | "enforce"` (default off). Trunk mode requires `off`. See the [Cedar Access Control Guide](./cedar-access-control.md) for ACL configuration and rollout steps, and the Architecture Guide for an overview.
- **`[git]`**: authentication for the Git protocol and product API writes. `push_auth` (omitted = OAuth/UserStorage chain, review only; `"token"` / `"none"` require trunk), `[[git.push_tokens]]` (name / token / paths, component-boundary prefix authorization; tokens via `${file:...}` or SecretRef), `ssh_receive_pack` (storage-only must set it to `false` explicitly), `anonymous_access`. See the [Deployment Guide](./deployment.md) for deployment practices.
- `[artifacts].enabled` defaults to `true`. Set `MEGA_ARTIFACTS__ENABLED=false` and restart Mega2 to disable the repository artifact API and its background garbage collector. Existing objects and manifests are retained. Previously issued object-store URLs remain subject to their original expiry.
- **`[oci]`**: `enabled` switch (double-gated with storage-only for `/v2`, otherwise a bare 404) and `accept_user_tokens` (default `false`). In storage-only mode, `/api/v1/user/token*` routes and website session resolution (`WebsiteSessionStore`) are mounted only when `oci.enabled = true`, `oci.accept_user_tokens = true`, and `[oauth].website_api_base_url` is non-empty; enabling `oci.enabled` alone does not mount token routes or switch sessions, and `accept_user_tokens` does not change whether `/v2` accepts `access_token`. Review mode keeps its existing `/api/v1/user/ssh` and user routes. `max_upload_chunk_bytes` (default `1073741824`, i.e. 1 GiB; must be greater than 0; restart-required) caps the body of one blob upload request (a PATCH chunk, a monolithic `POST ?digest=` upload, or the trailing body of the completing PUT); larger bodies get `400 SIZE_INVALID`. docker push sends each layer as a single PATCH, so this is effectively the largest pushable layer. The body is buffered in memory, so size it against available RAM, and keep any reverse-proxy body limit at least this large. See the [User Guide](./user-guide.md) for product surfaces.
- **`[agent_capture]` (removed)**: the legacy Capture HTTP ingestion section was retired. A config that still carries it is rejected with an explicit removal error instead of being silently ignored; `MEGA_AGENT_CAPTURE__*` environment keys are rejected too. Upload agent history through scoped traces Git and query it through `/api/v1/traces` (see the [traces protocol](./refactoring/traces.md)).
- **`[storage_events]`**: outbound events for committed writes (default off). `enabled` (requires storage-only), `installation_id` (required, never auto-generated), numeric bounds for concurrency / timeouts / graceful shutdown, `[[storage_events.targets]]` (id / https url / `secret_ref` HMAC / events / filter lists). The commented sample and `config validate` describe supported values and validation.
- **`[github_sync]`**: GitHub outbound sync (default off). `enabled`, `ssh_host` / `ssh_user` / `ssh_host_key`, `ssh_key_ref` (a SecretRef string — never put the private key itself here), four timeouts, `poll_interval_seconds` (periodic Q4 poll interval in seconds: default `60`, valid range `10..=3600`, restart-required on reload; legacy configs omitting it default to `60`), `[[github_sync.bindings]]` (id / path / remote), and optional `[[github_sync.operator_tokens]]` (`name` / `token` / `bindings` / `actions`; `bindings = ["*"]` never implies any action, empty `actions` or empty token list denies all operator commands without blocking startup; validation and startup fail closed on duplicate/empty `name`, empty `token`, unknown binding IDs, or unknown actions; `config validate --show-sources`, logs, and error paths display only token `name` and config source, never raw token values; changes are restart-required and never hot-reloaded). See [`config.toml`](../config/config.toml) for the full schema.
- **`[traces]`**: traces archive switch, default `enabled = false` in every sample profile.
  - **Identity and label:** `server_id` is an operator UUID and is required only when enabled; the process never generates it. Reloading config or starting the process again keeps that UUID. Rotating TLS certificates or credentials does not replace it. `scope` is an optional operator label. Changing any of these requires a restart.
  - **Protocol budgets:** Protocol budgets are not config fields; the code now fixes them at the values below. Those are all 22 constants in the contract table. The contract is [`refactoring/traces.md`](./refactoring/traces.md).
    - `TracesProtocolLimits::MAX_OBJECT_BYTES`: 67108864; `MAX_METADATA_BYTES`: 1048576; `MAX_MANIFEST_BYTES`: 1048576; `MAX_PACK_BYTES`: 536870912; `MAX_DECODED_BYTES`: 1073741824.
    - `MAX_OBJECTS`: 100000; `MAX_NEW_COMMITS`: 10000; `MAX_DELTA_DEPTH`: 64; `MAX_TREE_DEPTH`: 64; `INGEST_TIMEOUT_SECONDS`: 300.
    - `METADATA_LIMIT_DEFAULT`: 50; `SEARCH_LIMIT_DEFAULT`: 20; `METADATA_LIMIT_MAX`: 200; `SEARCH_LIMIT_MAX`: 100.
    - `TEXT_BYTES_DEFAULT`: 16384; `TEXT_BYTES_MAX`: 131072; `QUERY_BYTES_MIN`: 1; `QUERY_BYTES_MAX`: 256; `QUERY_TIMEOUT_MS`: 2000; `RESPONSE_BYTES_MAX`: 1048576; `CANDIDATE_FRAGMENTS_MAX`: 2000; `SCAN_BYTES_MAX`: 8388608.
  - **Authorization:** `authorize_traces` resolves a static push token and a Mono account in different credential namespaces to different stable principals. The credential id is not the token secret and not the commit author. A missing or retired binding cannot read or write traces. Anonymous traces requests are rejected, while ordinary anonymous code reads keep their current meaning. An ordinary code credential with no traces binding still follows the existing code gate. Updating a stream requires both stream ownership and current target write permission.
- **`[bot_auth]`**: delegated service-principal bot HS256 assertion verification (`X-Mega-Service-Assertion`), default `enabled = false`.
  - **Fields (8):** `enabled` (`false`), `issuer` (`"megaui"`), `audience` (`"mega2"`), `kid` (required non-empty string when enabled), `hmac_secret` (required `>= 32`-byte secret when enabled; fully redacted in logs, diagnostics, and source reports), `previous_kid` / `previous_hmac_secret` (optional 2-slot key rotation pair: must be configured together, `previous_hmac_secret` `>= 32` bytes, and `previous_kid != kid`), and `max_skew_secs` (default `10`, valid range `0..=30`).
  - **Fixed protocol TTL & NTP assumption:** the assertion lifetime upper bound is fixed in code at `BOT_ASSERTION_MAX_TTL_SECS = 60` seconds (not configurable) so operator settings cannot break `megaui`'s fixed 60-second issuance contract. Deployments must keep `megaui` and `mega2` hosts NTP-synchronized such that `|clock_megaui - clock_mega2| <= max_skew_secs`, bounding worst-case post-revocation natural expiry to `<= 60 + 2 * max_skew_secs` (at most 80s with default `max_skew_secs = 10`, or 120s at max `30`).
  - **2-slot key rotation:** configure `previous_kid` and `previous_hmac_secret` alongside the new primary `kid` / `hmac_secret` and perform a controlled rolling restart to rotate keys without dropping in-flight assertions; remove the previous slot once all issuers have switched.
  - **Fail-closed startup constraint:** setting `bot_auth.enabled = true` fails startup and `config validate` unless `monorepo.push_policy = "review"`, `cedar.enforcement = "enforce"` (`"off"` and `"shadow"` are rejected), `kid` is non-empty, `hmac_secret` is at least 32 bytes, and `max_skew_secs <= 30`.

## 5. Fail-closed startup validation

`Config::validate` and `AppContext::new` reject invalid configuration at startup. The [Deployment Guide](./deployment.md) covers trunk / storage-only prerequisites, including `cedar.enforcement = "off"`, no open CLs, no non-terminal `push_queue` rows, an explicit `push_auth` compatible with the selected mode, and `ssh_receive_pack = false`.

Other examples include unknown or removed fields, invalid `cedar.enforcement` values, `[bot_auth].enabled = true` outside `review` + `cedar.enforcement = "enforce"` or with weak/unpaired HMAC secrets, the reserved anonymous principal in `monorepo.admin`, optional services enabled outside storage-only mode, out-of-range `storage_events` values, non-canonical filters, and SecretRef namespace mismatches. Secret values are never included in error messages.

With `[views].enabled = true`, services also check the reserved names `.view` and `.filter` before binding; see “View reserved names” in §4.

## 6. `config validate`

Validate after editing, before starting a service:

```bash
mega2 --config /etc/mega2/config.toml config validate
# With a profile and source diagnostics
mega2 --config /etc/mega2/config.toml --profile prod \
  config validate --show-sources
# CI: warnings fail; secret refs are actually resolved (never printed)
mega2 --config /etc/mega2/config.toml \
  config validate --deny-warnings --resolve-secrets
```

- `--resolve-secrets`: bootstraps the Vault and resolves the config's SecretRefs, verifying reachability and field presence; resolved values are neither printed nor written back.
- `--deny-warnings`: exits non-zero when source diagnostics (ignored fields, env mapping problems, etc.) contain warnings.
- `--show-sources`: prints field provenance and override relationships across the base / profile / env layers; `--format json` emits the frozen JSON schema (including the winning source of `cedar.enforcement`).
- `config init [--output <path>] [--force]`: writes the commented template config and prints follow-up `config secret set` and `config validate --resolve-secrets` guidance.

`config validate` uses read-only loading (§1): it never generates a default config, and a missing named file is an error. Configuration conventions for development and test environments are in the [Contributing Guide](./contributing.md). Repo-level conventions: [`AGENTS.md`](../AGENTS.md).

## 7. Related documents

- This documentation set: [`quick-start.md`](./quick-start.md) · [`user-guide.md`](./user-guide.md) · [`deployment.md`](./deployment.md) · [`architecture.md`](./architecture.md) · [`contributing.md`](./contributing.md)
