# Mega2 Usage Recipes

English · [中文](recipes.zh.md)

Mega2's core capabilities are the Monorepo engine and Agent Traces archive. These recipes cover additional workflows such as LFS, OCI, build artifacts, Traces archiving, and persistent data. Start with the [Quick Start](./quick-start.md) for initial Monorepo Git operations; see the [User Guide](./user-guide.md#5-optional-service-surfaces) and [Traces protocol](./refactoring/traces.md) for Traces archiving.

## Push nested directories

You **don't need to create directories in advance** in the monorepo. Just build a multi-level directory inside your `/project` clone and push — both `rust-lang/` and `rust-lang/crate/` are written by that push:

```bash
git clone http://127.0.0.1:9000/project
cd project
mkdir -p rust-lang/crate
echo "# crate" > rust-lang/crate/README.md
git add . && git commit -m "add rust-lang/crate"
git push origin main
```

After the push, the nested path is a subpath you can clone / push independently, and you can read it back over the API:

```bash
# Read back the file under the nested path
curl -fsS "http://127.0.0.1:9000/api/v1/blob?path=/project/rust-lang/crate/README.md"

# Clone the subpath (never root-clone /)
git clone http://127.0.0.1:9000/project/rust-lang/crate
```

## Migrate an existing Git repository

To migrate an existing repository (keeping its branches and tags), use an **ImportRepo** under `/third-party`: repos there follow ordinary Git semantics, so multiple branches and Git-client tags are allowed. If the target path does not exist yet, the push creates it automatically; no prior setup is needed. See the [User Guide](./user-guide.md) for path and branch behavior:

```bash
cd /path/to/your-repo
git remote add mega2 http://127.0.0.1:9000/third-party/your-repo
git push mega2 --all     # push all branches
git push mega2 --tags    # push all tags
```

Then clone / fetch as usual:

```bash
git clone http://127.0.0.1:9000/third-party/your-repo
```

Do not confuse the two path semantics:

- `/third-party/**` (ImportRepo): multi-branch and client tags allowed — suited for hosting third-party dependency sources and migrating existing repositories.
- Everywhere else (Monorepo): `main` is the only public branch and Git-client tags are forbidden. An existing repo's multi-branch history cannot be pushed straight into a Monorepo subpath; see the [User Guide](./user-guide.md).

## Mirror a GitHub repository (brewfs)

A full mirror of an existing GitHub repo — every branch and tag — takes one push. Using <https://github.com/brewfs/brewfs> as the example:

```bash
git clone --mirror https://github.com/brewfs/brewfs.git
cd brewfs.git
git lfs fetch --all origin                # best effort; one historic object is 404 on GitHub
git config lfs.allowincompletepush true   # push the LFS objects that are still available
git remote add mega2 http://127.0.0.1:9000/third-party/brewfs
git push --mirror mega2
```

Two things worth knowing:

- `--mirror` pushes **every** ref (all branches + all tags). The `git push mega2 --all` in the previous case only pushes *local* branches, which in a normal clone is usually just `main`.
- brewfs tracks large test fixtures with Git LFS. One object referenced by old history no longer exists on GitHub, so `git lfs fetch --all` prints a 404 error — expected; `lfs.allowincompletepush true` lets the push proceed without it.

Verify the round trip — annotated tags and LFS content both survive:

```bash
git clone http://127.0.0.1:9000/third-party/brewfs /tmp/verify-brewfs
cd /tmp/verify-brewfs
git for-each-ref refs/tags                       # v0.0.1 / v0.1.1 / v0.1.2
git cat-file -t v0.1.2^{tag}                     # => tag (annotated tag object intact)
ls -la tests/scripts/xfstests-prebuilt/xfstests-prebuilt.tar.gz
# ~8 MB gzip — the real bytes came back from mega2's LFS object store, not a pointer
```

## Store large files with Git LFS

The stack speaks standard Git LFS (`/info/lfs`), so a stock `git-lfs` client works as-is. LFS write authorization shares `git.push_auth` with Git push — anonymous in this evaluation setup. Prerequisite: `git-lfs` on the host (check with `git lfs version`).

```bash
git clone http://127.0.0.1:9000/project
cd project
git lfs install --local                       # once per clone
mkdir -p lfs-demo && cd lfs-demo
git lfs track "*.bin"                         # writes .gitattributes
head -c 2097152 /dev/urandom > big.bin        # a 2 MiB binary
git add .gitattributes big.bin
git commit -m "add LFS-tracked big.bin"
git push origin main                          # "Uploading LFS objects: 100% (1/1)" runs first
```

The Git commit stores only an LFS pointer; the 2 MiB of bytes went to the object store during the push. Verify from a fresh clone of the subpath — checkout downloads the real content:

```bash
git clone http://127.0.0.1:9000/project/lfs-demo /tmp/verify-lfs
cmp lfs-demo/big.bin /tmp/verify-lfs/big.bin && echo identical
```

LFS objects live in the same object storage as Git blobs (RustFS in this stack), so everything said about volumes, `down -v`, and the persist override below covers them too.

## Store container images in the OCI registry

The stack serves an OCI Distribution registry under `/v2` (enabled in the Compose files with `MEGA_OCI__ENABLED=true`). It also requires storage-only mode, which `MEGA_GIT__PUSH_AUTH` already implies. Any OCI client works; Docker treats `127.0.0.1` as an insecure registry by default, so plain HTTP works for this local evaluation:

```bash
docker pull alpine:3.21
docker tag alpine:3.21 127.0.0.1:9000/project/alpine:quickstart
docker push 127.0.0.1:9000/project/alpine:quickstart

# Read back: wipe the local tags and pull from mega2
docker rmi 127.0.0.1:9000/project/alpine:quickstart alpine:3.21
docker pull 127.0.0.1:9000/project/alpine:quickstart
docker run --rm 127.0.0.1:9000/project/alpine:quickstart cat /etc/alpine-release

# Or query the registry API directly
curl -s http://127.0.0.1:9000/v2/project/alpine/tags/list
```

Registry writes share `git.push_auth` — anonymous in this evaluation setup. Blobs and manifests land in the same RustFS object storage as everything else. When you expose the registry to other machines, plain HTTP is no longer accepted by default Docker clients: put TLS in front of it, or add the host to the client's `insecure-registries`.

The size of one blob upload request is capped by `oci.max_upload_chunk_bytes` (default 1 GiB; restart after changing it). Docker uploads a whole layer in a single request by default, so a larger layer is rejected with `SIZE_INVALID`; when you raise the value, keep any reverse-proxy body limit at least as large. See [Configuration](./configuration.md) for the field.

## Transfer build artifacts with presigned URLs

Compiled binaries, release tarballs and other build outputs are stored as **Artifact Sets** under `/api/v1/repos/{repo}/artifacts`. The flow is discovery → batch → commit, and the byte transfer is **presigned**: mega2 only handles metadata and signs time-limited (1 h) S3 URLs — the client uploads/downloads the bytes directly to/from the object storage (RustFS here), without proxying through mega2.

```bash
REPO=project   # single URL path segment; use %2F for "/" inside names
BASE=http://127.0.0.1:9000/api/v1/repos/$REPO/artifacts

# 0. Discovery: protocol version, limits, supported transfers
curl -s $BASE/discovery

# 1. Stage two release files; each object id is a client-generated UUID
head -c 1048576 /dev/urandom > app-1.0.0.tar.gz
shasum -a 256 app-1.0.0.tar.gz > SHA256SUMS
OID1=$(uuidgen | tr 'A-Z' 'a-z'); OID2=$(uuidgen | tr 'A-Z' 'a-z')

# 2. Batch: declare the objects, get a presigned PUT URL per object
curl -s -X POST -H 'Content-Type: application/json' $BASE/batch --data @- <<EOF
{"namespace": "releases", "object_type": "snapshot", "intent": "upload",
 "objects": [
   {"path": "app-1.0.0.tar.gz", "oid": "$OID1", "size": $(wc -c < app-1.0.0.tar.gz | tr -d ' '), "content_type": "application/gzip"},
   {"path": "SHA256SUMS", "oid": "$OID2", "size": $(wc -c < SHA256SUMS | tr -d ' '), "content_type": "text/plain"}],
 "metadata": {"run_id": "quickstart-demo"}}
EOF
# → {"transfer":"basic","objects":[{"oid":"...","exists":false,
#    "actions":{"upload":{"href":"http://<rustfs>/...?X-Amz-Signature=...",
#    "header":{"Content-Type":"..."},"expires_at":"..."}}}], ...}

# 3. Upload the bytes STRAIGHT to the object storage (not to mega2).
#    Send the headers returned in actions.upload.header:
curl -X PUT -H 'Content-Type: application/gzip' --data-binary @app-1.0.0.tar.gz "<href for OID1>"
curl -X PUT -H 'Content-Type: text/plain' --data-binary @SHA256SUMS "<href for OID2>"

# 4. Commit: register the uploaded objects as one Artifact Set
curl -s -X POST -H 'Content-Type: application/json' $BASE/commit --data @- <<EOF
{"namespace": "releases", "object_type": "snapshot",
 "files": [
   {"path": "app-1.0.0.tar.gz", "oid": "$OID1", "size": $(wc -c < app-1.0.0.tar.gz | tr -d ' ')},
   {"path": "SHA256SUMS", "oid": "$OID2", "size": $(wc -c < SHA256SUMS | tr -d ' ')}],
 "metadata": {"run_id": "quickstart-demo"}}
EOF
# → {"artifact_set_id":"...","status":"ok","missing_objects":[]}
```

`missing_objects` must be empty — if any object was not found in the object storage, nothing is committed: the response (still HTTP 200) has `status: "missing_objects"` and lists the missing oids; upload them and commit again. Read the set back; downloads are presigned too, so `curl -L` follows the 302 straight to RustFS:

```bash
# List sets / resolve a file to its object id
curl -s "$BASE/sets?namespace=releases&object_type=snapshot"
curl -s "$BASE/resolve-file?namespace=releases&object_type=snapshot&path=app-1.0.0.tar.gz"

# Download: 302 redirect to a presigned GET, or JSON with the link (?mode=link)
curl -L -o dl.tar.gz "$BASE/objects/$OID1"
cmp app-1.0.0.tar.gz dl.tar.gz && echo identical
curl -s "$BASE/objects/$OID2?mode=link"
```

Artifact writes share the `git.push_auth` gate (anonymous here). The `object_type` vocabulary (`snapshot`, `provenance`, `run`, …) and the negotiated limits are advertised by the discovery payload.

## Archive and query Agent trajectories with Traces

Traces stores and queries AI Agent sessions, checkpoints, and operation histories:

1. **Enable Traces**: Set `[traces].enabled = true` and provide a persistent `server_id` UUID:
   ```toml
   [traces]
   enabled = true
   server_id = "00000000-0000-0000-0000-000000000001"
   ```
2. **Push Traces data**: Agents or clients (such as Libra) push archives using the dedicated Git ref `refs/libra/traces` over HTTP or SSH:
   ```bash
   git push --no-thin http://127.0.0.1:9000/.traces/<target_id>.git HEAD:refs/libra/traces
   ```
3. **Query and search**:
   ```bash
   # Retrieve server Traces capabilities and limits
   curl -fsS "http://127.0.0.1:9000/api/v1/traces/capabilities"
   # Literal search on a specific stream
   curl -fsS "http://127.0.0.1:9000/api/v1/traces/streams/<stream_id>/search?q=keyword"
   ```
For complete credential binding, authorization, and protocol limits, see the [User Guide](./user-guide.md#5-optional-service-surfaces) and the [Traces protocol](./refactoring/traces.md).

## Check logs, stop, and clean up

For an evaluation stack with named volumes, follow logs with `docker compose -f "$COMPOSE" logs -f mega2`. If you use the override below, include it in every command. Keep the original project name, project directory, environment and all `-f` files in order. To restart only the application, first verify that the database identity, Redis instance and generation are unchanged and the high-water marks are intact. Use `stop mega2` and `up -d --no-deps mega2` and check readiness.

Named volumes also require preserving the registered PostgreSQL server address and port. Check them as described below before removing the network. If you cannot guarantee the same address after recreation, stop here and keep the existing network and database container. `down` removes the containers. Recreating Redis changes its `run_id` even when the volumes survive. Stop writes and audit history as described below before taking the stack down. **Never run `down -v` on a stack whose data you need to keep.** Delete volumes only in an isolated evaluation project you own where all data is disposable.

## Persist data on the host

These examples use Bash and the current storage-only templates. Set `COMPOSE` to the chosen filename and save `mega2-compose.persist.yml` in the template directory. Verify image compatibility and pin `MEGA2_IMAGE` to the release digest. PostgreSQL gets a 120-second initialization grace period. The application, ownership migration and cutover share one data directory.

**Reserve the PostgreSQL container address first.** A dynamic IP may change when the network is recreated even if the published port stays the same. This can invalidate the registered metadata store identity. For a new stack, check that `172.30.239.0/24` does not overlap host routes, VPNs or Docker networks and that `172.30.239.10` is free. If necessary, change `subnet`, the dynamic pool `ip_range` and the static `ipv4_address` outside that pool before first startup and keep that configuration.

For existing data, record the original subnet and database address before removing the network. For a registered database, run the read-only query `SELECT server_address, server_port FROM mst2_metadata_namespace WHERE singleton = 1` in the application schema. Compare the result with the server address and port of the actual PostgreSQL connection. Reuse that address and port when recreating the stack. Avoid applying the example values to an existing database. If you cannot verify or reuse the original address, stop the migration. Never edit the registration or force a cutover.

```yaml
# mega2-compose.persist.yml
services:
  postgres:
    networks:
      default:
        ipv4_address: 172.30.239.10
    healthcheck:
      start_period: 120s
    volumes:
      - ./mega2-data/postgres:/var/lib/postgresql
  redis:
    volumes:
      - ./mega2-data/redis:/data
  rustfs:
    volumes:
      - ./mega2-data/rustfs:/data
  mega2:
    volumes:
      - ./mega2-data/mega2:/var/lib/mega2
  mega2-data-migrate:
    volumes:
      - ./mega2-data/mega2:/var/lib/mega2
  mega2-snowflake-cutover:
    volumes:
      - ./mega2-data/mega2:/var/lib/mega2
networks:
  default:
    ipam:
      config:
        - subnet: 172.30.239.0/24
          ip_range: 172.30.239.128/25
```

### New directories and existing data

Create the following directories in a private location **only for a new, empty stack**. If they already exist or a command fails, stop and investigate.

```bash
mkdir -m 700 ./mega2-data &&
  mkdir -m 700 ./mega2-data/{postgres,redis,rustfs,mega2}
```

On Linux Docker without user remapping, set the owners of these new empty directories first. Verify the image UIDs and GIDs before using the example below. It uses the `postgres` user in `postgres:18.7-alpine3.24` and the `redis` user in `redis:8.10.1-alpine3.23`. PostgreSQL 18 initializes a subdirectory and must still be able to traverse the mount root after dropping privileges. The Redis entrypoint also checks data directory permissions.

```bash
sudo chown 70:70 ./mega2-data/postgres
sudo chown 999:1000 ./mega2-data/redis
sudo chown 10001:10001 ./mega2-data/{mega2,rustfs}
```

With host file sharing or user remapping, apply the actual mappings and verify traversal, read and write access as each container user. Keep these directories out of version control.

For existing data, stop writes, audit history and back up first. Switching to bind mounts does not copy old volumes. Move all four stores offline, preserving permissions and keys. Check paths and owners before startup. `mega2-data-migrate` changes only UID 0 entries under the mega2 data directory, preserving other owners. Avoid a blanket recursive ownership change. Preserve the digest of `core_key.json` and its `0600` mode.

### First startup

Use the default cutover only for a database proven to have no issuance history. Run each command separately and stop on any failure. Start the dependencies, verify bucket access and migrate ownership.

```bash
dc=(docker compose -f "$COMPOSE" -f mega2-compose.persist.yml)
export MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER=true
"${dc[@]}" up -d --wait --wait-timeout 180 postgres redis rustfs rustfs-init
"${dc[@]}" exec -T rustfs-init /usr/bin/rc ls local/mega2
"${dc[@]}" run --rm --no-deps -T mega2-data-migrate
```

```bash
"${dc[@]}" --profile upgrade run --rm --no-deps -T mega2-snowflake-cutover
```

Continue with “Verify and start” below. An empty table, empty directory or fresh Redis instance alone cannot prove the absence of history.

### Shutdown, recreation and upgrades

Follow [ID allocation and recovery](./deployment.md#snowflake-id-allocation) to stop every writer and ID issuer in the domain, prevent automatic restarts and drain each database. Check the domain, database identity, Redis logical database, `run_id` and persistence. Verify that backups can be restored. Audit all past issuance, including uncommitted and deleted records, activity before clock rollback and all other databases in the domain. **Never recover without a trustworthy upper bound in milliseconds.** Neither the current time nor the largest surviving ID establishes that bound.

- **Running `up` after `down`**. Complete the preparation above before taking the stack down. Keep the same project and directories. Run only the dependency and ownership migration commands under “First startup”. Verify mounts, backups, data and the new `run_id`. Perform bounded recovery before starting the application.
- **Redis restart or generation change**. A change of `run_id` invalidates the old generation even with an intact AOF. Keep writers offline, recheck history and the bound, and use bounded recovery to start a new generation.
- **Upgrading an old database**. Check endpoints and volumes using the [Linux](./deployment.md#linux-volume-migration-and-cutover) or [OrbStack](./deployment.md#orbstack-volume-migration-and-cutover) instructions. For an RDB-only instance, follow [Redis AOF](./deployment.md#redis-aof) to set `appendfsync always` and `maxmemory-policy noeviction` and run `CONFIG SET appendonly yes` on the old instance while it is online. Wait for the rewrite to finish. Check `INFO persistence` for `aof_enabled=1`, no active or scheduled rewrite and `ok` for the last rewrite and write status. Verify the manifest, key count, sentinel and backup before switching. Start dependencies and migrate ownership. Upgrading from the old allocator requires bounded recovery. A routine confirmation only suffices for a healthy unchanged generation with complete history.

### Bounded recovery

Set `THROUGH_MS` to the audited bound. Wait until the PostgreSQL, Redis, host and application clocks are all past it. Run the following command once on the first database. Keep all issuers stopped.

```bash
"${dc[@]}" --profile upgrade run --rm --no-deps -T mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

Other databases in the domain must be covered by the same audit. Join only if the Redis instance, `run_id`, logical database and generation are unchanged, no lease has yet been claimed in this generation, all slots are lease-free, all high-water marks still equal the bound and issuance has not resumed. Select each database’s configuration, reuse the bound and append `--join-snowflake-generation "$GENERATION"` to the command. Take `GENERATION` from `snowflake_generation` in the first receipt. Stop and repeat the audit if the state differs.

### Verify and start

Check each receipt’s `snowflake_db_id` and `snowflake_generation` against the Redis `v2` marker, generation and current `run_id`. Start the application only after all checks agree.

```bash
"${dc[@]}" up -d --no-deps mega2
(
  start=$SECONDS
  while (( SECONDS - start < 174 )); do
    code=$(curl -fsS --max-time 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:9000/readyz) || code=000
    if [ "$code" = 200 ]; then echo "$code"; exit 0; fi
    sleep 1
  done
  exit 1
)
```

Require a successful request and HTTP 200 within 180 seconds. After recovery, read back an existing object and compare its bytes. On failure keep writers offline and retain volumes and backups.

## Choose between the evaluation and test stacks

The repository ships two more Compose files, **both aimed at testing and development** — neither replaces this evaluation stack:

- [`docker/docker-compose-storage-only.yml`](../docker/docker-compose-storage-only.yml) (plus the `docker/docker-compose-storage-only.auth-none.yml` override): a trunk lab stack that **builds** the image from source, uses token authentication, and needs a `service init` bootstrap — used for deployment rehearsals and smoke tests. See the [Deployment Guide](./deployment.md).
- [`docker/docker-compose.test.yml`](../docker/docker-compose.test.yml): the integration-test (IT) data plane; see the [Contributing Guide](./contributing.md) for the local development workflow.
