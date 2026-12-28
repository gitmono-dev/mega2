# Mega2 Quick Start

English · [中文](quick-start.zh.md)

The original Mega was the first-generation monorepo platform; Mega2 is the second-generation engine built for Agents. Its core capabilities are Monorepo hosting and Agent Traces archive. The recommended Agent setup combines Mega2 with ScorpioFS, which mounts repository paths as a local filesystem, and Libra, which provides Agent version-control workflows. This quick start focuses on initial Git operations against the Monorepo; for Traces archiving and advanced workflows (LFS, OCI, artifacts, repo migration), see [Recipes](./recipes.md) and the [User Guide](./user-guide.md).

Download the Compose file for your platform from gitmega.ai (no clone of the mega2 source repository is needed) and start the local mega2 evaluation stack: [`macos-orbstack-storage-only-compose.yml`](../macos-orbstack-storage-only-compose.yml) on macOS with OrbStack, or [`linux-storage-only-compose.yml`](../linux-storage-only-compose.yml) on Linux. You will clone a repository over HTTP, push to `main`, and read the result back through the API. The remaining examples cover repository migration, Git LFS, OCI images, build artifacts, and data persistence. The stack pulls the **official release image from Docker Hub** (`genedna/mega2:latest`); it does not build from source and needs no bootstrap command or token. For branch and tag behavior, see the [User Guide](./user-guide.md).

## Prerequisites

- **macOS:** OrbStack; the macOS Compose file relies on its `*.orb.local` DNS.
- **Linux:** Docker Engine; the Linux Compose file uses host networking for mega2.
- **Both:** Docker Compose v2, `git`, and `curl`. No checkout of the mega2 source repository is needed: download the compose file into a working directory of your choice (for example, run `mkdir mega2-eval && cd mega2-eval` first), and run the `docker compose` commands below from that directory.
- The first `up` pulls `genedna/mega2:latest`, PostgreSQL, Redis, RustFS, and the RustFS CLI images. Pull time depends on your network.

## Bring up the stack

Use these commands only for a new evaluation stack with named volumes. For bind mounts, start with [host storage](#persist-data-on-the-host). For existing data, follow [shutdown, recreation and upgrades](#shutdown-recreation-and-upgrades) first.

```bash
case "$(uname -s)" in
  Darwin) COMPOSE=macos-orbstack-storage-only-compose.yml ;;
  Linux) COMPOSE=linux-storage-only-compose.yml ;;
  *) echo "This example requires macOS with OrbStack or Linux Docker" >&2; unset COMPOSE; false ;;
esac &&
  curl -fsSLO "https://gitmega.ai/$COMPOSE" &&
  docker compose -f "$COMPOSE" up -d --wait
```

The downloaded file is the file of the same name at the root of this repository. It references only images and named volumes and needs no other repository files. Both files fix the Compose project name (`mega2-linux` on Linux, `mega2-macos` on macOS), so containers and named volumes do not depend on the directory.

Older macOS stacks may use the directory name as their project name. Check `docker compose ls -a` and keep passing `-p <old-project>` for that data. Two projects cannot share the fixed `mega2-rustfs` container name or port 9000.

On first startup of a new evaluation stack, `rustfs-init` creates the `mega2` bucket and the application initializes the empty Monorepo. Check readiness with `curl -fsS http://127.0.0.1:9000/readyz`.

> **For local use only:** this stack sets `push_auth=none`, so Git clone, fetch, and push require no credentials. Port 9000 is therefore bound to `127.0.0.1`. Do not bind it to `0.0.0.0` or expose it through a reverse proxy. For shared or internet-facing deployments, configure token authentication; see the [Deployment Guide](./deployment.md).

## Clone, push, and verify

### 1. Clone a subpath over HTTP

In storage-only mode, clone a repository subpath; cloning the root path `/` is unsupported.

```bash
git clone http://127.0.0.1:9000/project
cd project
```

### 2. Push to main

`main` is the monorepo's only public branch. In this local anonymous setup, the push needs no credentials:

```bash
echo "# hello mega2" > hello.md
git add hello.md && git commit -m "add hello.md"
git push origin main
```

On Monorepo paths, pushes to branches other than `main` and tag pushes from Git clients are rejected (ImportRepos under `/third-party` are exempt, see "Migrate an existing Git repository" below). Create, list, and delete tags through the HTTP API or the Libra command `libra mega2 browser`; see the [User Guide](./user-guide.md).

### 3. Read back over the API + Swagger UI

```bash
# Read back the file you just pushed; this should print the contents of hello.md
curl -fsS "http://127.0.0.1:9000/api/v1/blob?path=/project/hello.md"
```

Explore the HTTP API—including Git Smart HTTP, LFS, product writes, tags, and OCI `/v2`—in Swagger UI at `http://127.0.0.1:9000/swagger-ui`. The OpenAPI document is at `/api/openapi.json`. The standalone storage-only server has no built-in Web UI; use `libra mega2 browser` for basic terminal directory browsing and tag operations, or deploy the open-source [MegaUI](https://github.com/gitmono-dev/megaui) workspace (via `macos-orbstack-megaui-compose.yml` or `linux-megaui-compose.yml`) for a full browser workspace. Git clone, fetch, and push still use a Git client.

## Example: create a repository at a new path

A repository created with `git init` cannot be pushed straight to a Monorepo path (outside `/third-party`) that does not exist yet: the server rejects it with `MONO_PATH_UNINITIALIZED` and asks you to provision the path first. Provisioning only creates the directory and is safe to repeat; after it, clone the path, commit on top and push. Allowed roots, the three first-push cases and the error codes are in the User Guide's ["Monorepo path policy and first use"](./user-guide.md#25-monorepo-path-policy-and-first-use).

```bash
# Provision /project/demo inside the mega2 container (this evaluation stack needs no token); the in-container port depends on the compose file
case "$COMPOSE" in macos-*) PORT=8000 ;; *) PORT=9000 ;; esac
docker compose -f $COMPOSE exec mega2 mega2 path provision --server http://127.0.0.1:$PORT /project/demo

# Clone the provisioned path, commit and push
git clone http://127.0.0.1:9000/project/demo
cd demo
echo "# demo" > README.md
git add README.md && git commit -m "add README.md"
git push origin main
```

`mega2 path provision` needs an image of 0.39.4 or later. Follow the [upgrade procedure](#shutdown-recreation-and-upgrades) for older stacks. A successful run prints `created /project/demo (<commit>)`; running it again prints `already exists /project/demo`. With the mega2 CLI installed locally you can also run `mega2 path provision --server http://127.0.0.1:9000 /project/demo` directly; deployments that require a token take it from the environment variable `MEGA2_TOKEN`.

## Example: push nested directories

You **don't need to create directories in advance**. Create a nested directory in your `/project` clone and push; mega2 creates both `rust-lang/` and `rust-lang/crate/` as part of that push:

```bash
git clone http://127.0.0.1:9000/project
cd project
mkdir -p rust-lang/crate
echo "# crate" > rust-lang/crate/README.md
git add . && git commit -m "add rust-lang/crate"
git push origin main
```

After the push, you can clone or push to the nested path independently, or read its files through the API:

```bash
# Read back the file under the nested path
curl -fsS "http://127.0.0.1:9000/api/v1/blob?path=/project/rust-lang/crate/README.md"

# Clone the subpath (never root-clone /)
git clone http://127.0.0.1:9000/project/rust-lang/crate
```

## Example: migrate an existing Git repository

To preserve an existing repository's branches and tags, migrate it under `/third-party` as an **ImportRepo**. ImportRepo paths follow ordinary Git semantics, so multiple branches and Git-client tags are allowed. The push creates the target path if it does not exist:

```bash
cd /path/to/your-repo
git remote add mega2 http://127.0.0.1:9000/third-party/your-repo
git push mega2 --all     # push all branches
git push mega2 --tags    # push all tags
```

You can then clone or fetch it as usual:

```bash
git clone http://127.0.0.1:9000/third-party/your-repo
```

An ImportRepo can keep being updated; push new commits and tags again:

```bash
cd /path/to/your-repo
echo "next" >> CHANGELOG.md
git add CHANGELOG.md && git commit -m "next change"
git tag -a v1.1 -m "v1.1"
git push mega2 --all
git push mega2 --tags
```

`--all` and `--tags` push only the branches and tags you have locally. If a push is rejected (usually the Git client rejects it first with `fetch first`; a ref that another push changed after the server's advertisement is rejected with `IMPORT_REPO_STALE_REF`), run `git fetch mega2`, merge or rebase, and push again; a conflicting tag has to be resolved on its own.

To make the ImportRepo follow all upstream branches and tags, use a `--mirror` clone as in the brewfs example below and run `git fetch --prune origin && git push --mirror mega2` for each sync. `--mirror` makes the ImportRepo an exact copy of the mirror clone: branches and tags that upstream does not have (such as `v1.1`, pushed straight to mega2 above) are deleted or force-overwritten. If the repository uses Git LFS, run `git fetch --prune origin`, `git lfs fetch --all origin`, `git lfs push --all mega2` and `git push --mirror mega2` in that order for each sync, so the LFS objects reach mega2 too. When upstream is missing some LFS objects (as brewfs is), `git lfs fetch` exits non-zero, which is expected; do not stop there: set `git config lfs.allowincompletepush true` as in the brewfs example and run the last two steps.

When you no longer need it, remove it. This evaluation stack runs with `push_auth=none`, where the HTTP removal endpoint answers 403 to every valid request, so go back to the directory of the compose file and run the operator CLI inside the mega2 container (`-e MEGA_LOG__PRINT_STD=false` leaves only the outcome line on stdout):

```bash
docker compose -f $COMPOSE exec -T -e MEGA_LOG__PRINT_STD=false mega2 mega2 import-repo remove --path /third-party/your-repo --yes
```

The second push needs an image of 0.40.2 or later, and `mega2 import-repo remove` needs 0.40.11 or later. Follow the [upgrade procedure](#shutdown-recreation-and-upgrades) for older stacks. A successful run prints `removed /third-party/your-repo (repo_id=<n>, cleanup_id=<n>)` and exits 0; afterwards a clone of the path returns 404, and pushing again imports it as a new repository. If it prints `pending …` (exit code 3), continue with `--cleanup-id` as stderr suggests. Under `exec -T`, Ctrl-C only ends the Compose client while the removal in the container keeps running, so do not rerun right away. Other outcomes and exit codes, retention, and HTTP removal with a token are in the User Guide's ["ImportRepo lifecycle"](./user-guide.md#26-importrepo-lifecycle).

The two path types have different rules:

- `/third-party/**` (ImportRepo): multiple branches and client tags are allowed, later pushes update it, and it can be removed. Use this path for third-party dependencies or repositories you are migrating.
- All other paths (Monorepo): `main` is the only public branch, and Git-client tag operations are rejected. You cannot push a multi-branch repository directly into a Monorepo subpath.

## Example: mirror a GitHub repository (brewfs)

This example mirrors every branch and tag from <https://github.com/brewfs/brewfs> in a single push:

```bash
git clone --mirror https://github.com/brewfs/brewfs.git
cd brewfs.git
git lfs fetch --all origin                # best effort; one historic object is 404 on GitHub
git config lfs.allowincompletepush true   # push the LFS objects that are still available
git remote add mega2 http://127.0.0.1:9000/third-party/brewfs
git push --mirror mega2
```

Keep these details in mind:

- `--mirror` pushes **every** ref, including all branches and tags. By contrast, `git push mega2 --all` pushes only local branches, which in a standard clone usually means `main`.
- brewfs stores large test fixtures in Git LFS. One object referenced in its history is no longer available on GitHub, so `git lfs fetch --all` reports a 404. That is expected; setting `lfs.allowincompletepush` to `true` lets you push the objects that are still available.

Verify that annotated tags and LFS content made the round trip:

```bash
git clone http://127.0.0.1:9000/third-party/brewfs /tmp/verify-brewfs
cd /tmp/verify-brewfs
git for-each-ref refs/tags                       # v0.0.1 / v0.1.1 / v0.1.2
git cat-file -t v0.1.2^{tag}                     # => tag (annotated tag object intact)
ls -la tests/scripts/xfstests-prebuilt/xfstests-prebuilt.tar.gz
# ~8 MB gzip — the real bytes came back from mega2's LFS object store, not a pointer
```

## Example: store large files with Git LFS

The stack supports standard Git LFS at `/info/lfs`, so the standard `git-lfs` client works without extra configuration. LFS writes use the same `git.push_auth` setting as Git pushes; this evaluation stack allows anonymous writes. Install `git-lfs` on the host and confirm it is available with `git lfs version`.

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

The Git commit contains an LFS pointer; the 2 MiB file itself is uploaded to object storage during the push. Clone the subpath into a fresh directory to verify that checkout downloads the actual file:

```bash
git clone http://127.0.0.1:9000/project/lfs-demo /tmp/verify-lfs
cmp lfs-demo/big.bin /tmp/verify-lfs/big.bin && echo identical
```

LFS objects share object storage with Git blobs (RustFS in this stack). The volume and persistence guidance below applies to both.

## Example: store container images in the OCI registry

The stack exposes an OCI Distribution registry at `/v2`; the Compose files enable it with `MEGA_OCI__ENABLED=true`. The registry requires storage-only mode, which is already selected by `MEGA_GIT__PUSH_AUTH`. Any OCI client can use it. Docker treats `127.0.0.1` as an insecure registry by default, so HTTP works for this local evaluation:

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

Registry writes use the same `git.push_auth` setting as Git pushes; this evaluation stack allows anonymous writes. Blobs and manifests share the RustFS object store. For access from other machines, configure TLS or add the registry host to each Docker client's `insecure-registries` list.

## Example: transfer build artifacts with presigned URLs

Store binaries, release archives, and other build outputs as **Artifact Sets** under `/api/v1/repos/{repo}/artifacts`. The workflow uses three requests: discovery, batch, and commit. mega2 handles metadata and issues S3 URLs that expire after one hour. Clients upload and download file bytes directly to object storage (RustFS in this example).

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

Confirm that `status` is `ok` and `missing_objects` is empty. If even one object is missing from storage, nothing is committed: the response has `status: "missing_objects"` and lists the missing oids; upload them and commit again. To download a file, use its presigned URL; `curl -L` follows the redirect to RustFS:

```bash
# List sets / resolve a file to its object id
curl -s "$BASE/sets?namespace=releases&object_type=snapshot"
curl -s "$BASE/resolve-file?namespace=releases&object_type=snapshot&path=app-1.0.0.tar.gz"

# Download: 302 redirect to a presigned GET, or JSON with the link (?mode=link)
curl -L -o dl.tar.gz "$BASE/objects/$OID1"
cmp app-1.0.0.tar.gz dl.tar.gz && echo identical
curl -s "$BASE/objects/$OID2?mode=link"
```

Artifact writes use the same `git.push_auth` setting as Git pushes; this stack allows anonymous writes. The discovery response lists supported `object_type` values (such as `snapshot`, `provenance`, and `run`) and negotiated limits.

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
- [`docker/docker-compose.test.yml`](../docker/docker-compose.test.yml): the integration-test (IT) data plane, see the [Contributing Guide](./contributing.md) for the local development workflow.

## Next steps

- Day-to-day usage (clone / push / API / tags / LFS): [`user-guide.md`](./user-guide.md)
- Config keys, Profile, SecretRef, hot reload: [`configuration.md`](./configuration.md); commented sample at `config/config.toml`
- Deployment and operations (token management, mode invariants, OCI, Traces): [`deployment.md`](./deployment.md)
- Contribution workflow and required checks: [`contributing.md`](./contributing.md)
