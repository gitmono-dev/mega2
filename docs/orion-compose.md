# Local Change List builds with Orion2 and ScorpioFS

This extension runs on the [Linux MegaUI evaluation stack](deployment.md#21-evaluation-stacks-local-trial-recommended-entry). It keeps the original project, data volumes, health dependencies and web/Git endpoints. Using the base file alone still runs the original release images. The OrbStack, storage-only, installer and upgrade procedures stay separate.

## Scope and prerequisites

Use a single trusted Linux machine with a local Docker Engine, Docker Compose v2 with BuildKit, Python 3.10+, `findmnt` and `/dev/fuse`. Docker Desktop file sharing does not provide the mount propagation this stack needs. The control services listen on loopback. Only run reviewed, trusted code here. A build can access the execution container, the shared attempts volume and other mounted workspaces. The local worker signs its own tokens. This topology provides no isolation for mutually untrusted tenants.

Place compatible source checkouts side by side, named `mega2`, `megaui`, [`orion2`](https://github.com/gitmono-dev/orion2) and [`scorpiofs`](https://github.com/gitmono-dev/scorpiofs). Start in `mega2`. Use the matching MegaUI changes for the per-revision controls. The public Orion2 worker supports ScorpioFS in the ordinary `runtime` stage. If the checkout also provides the smaller `scorpio-runtime` stage, set `ORION_WORKER_TARGET=scorpio-runtime` before building. The Orion storage initializer uses `../orion2/scripts/deploy/bootstrap-storage.sh`. ScorpioFS must support the v3 workspace API.

The root [Linux review build entry](../linux-megaui-orion-compose.yml) uses Compose multi-file include support (Compose v2.20.3 or newer). Keep the full checkout. The helper selects this entry for a fresh manual stack. Signed checks and live adoption use explicit overlays so the callback credentials and PostgreSQL address are applied only where needed. To build this repository itself, see [Mega2 Buck2 targets](buck2.md).

| Entry | Purpose |
| --- | --- |
| `linux-megaui-compose.yml` and `macos-orbstack-megaui-compose.yml` | Original review stacks with prebuilt images |
| `linux-storage-only-compose.yml` and `macos-orbstack-storage-only-compose.yml` | Original storage stacks |
| `docker/docker-compose.test.yml` | Disposable service fixtures and integration profiles |
| `linux-megaui-orion-compose.yml` | Linux review stack plus local build services, using the helper below |

For an existing installation, back up its databases, volumes and configuration first. Use the **same Compose project name** as the Linux stack. Complete any required [data cutover](deployment.md#linux-volume-migration-and-cutover) before enabling builds. Changing the project name selects different volumes. Multiple projects cannot listen on the same ports at the same time.

### Preserve an existing Linux evaluation stack

Run `init` while the original PostgreSQL, Redis and RustFS services are healthy.
It reads the PostgreSQL address registered by Mega2 over the container's
local socket and records it in `postgres-ipv4` under the private project
state directory. No database records are changed. If the old stack is
offline, supply its verified original address and prefix with
`--postgres-ipv4 172.20.0.5/16` before `init`. The value shown is an
example. Never guess an address or change the registered database identity.

During adoption, keep the storage services running. The helper compares
service configuration hashes, images, health and the current PostgreSQL
address before `up` and `run`. It preserves the live dynamic bridge so Redis
does not have to restart. Avoid forced recreation, changing project names,
and upgrades of unrelated services during adoption. For a changed or partial
stack, complete its own documented upgrade or recovery first.

On a new or fully stopped stack, the helper uses a stable private bridge and
reserves the registered PostgreSQL address outside the dynamic pool. This
is also the cold-start layout shown by `config`. For a new installation,
choose a free private range with `--postgres-ipv4` at first initialization
if the default conflicts with local routing. `ORION_STORAGE_SUBNET` and
`ORION_EXEC_SUBNET` can override the two independent Orion bridges. Use
distinct, non-overlapping private ranges and keep these settings on restart.

A Redis restart changes its run ID even with intact AOF data. If Mega2
reports `generation_mismatch`, keep writers stopped and follow the
[audited Snowflake recovery procedure](deployment.md#snowflake-id-allocation)
for the whole allocation domain. Use the same project, environment, database,
and image for the explicit migration job. The helper supports
`run --rm --no-deps mega2-snowflake-cutover` with the documented migration
arguments. It does not infer an audit bound, reset Redis or rotate a
generation automatically.

## Start with manual builds

```sh
# Choose a real Buck2 target relative to the CL repository root.
export ORION_DEFAULT_TARGETS=//:demo
python3 scripts/orion-compose.py init
python3 scripts/orion-compose.py config --quiet
python3 scripts/orion-compose.py build
python3 scripts/orion-compose.py up -d --no-build --wait
python3 scripts/orion-compose.py ps --all
python3 scripts/orion-compose.py exec -T orion-worker orion-worker run --check-config
```

Pass `-p NAME`, `--state-dir DIR` and `--runtime-dir DIR` **before** the command and reuse them for every invocation. The default project is `mega2-megaui-linux` or `$COMPOSE_PROJECT_NAME`. Keep the target and any custom environment or worker ID consistent across starts. Default targets are `//:`. The project must contain a suitable `.buckconfig` and BUCK rules. Add any compilers required by those rules to the Buck2 image. The default build agent ships the pinned Buck2 executable and a basic shell environment.

`init` creates a stable MST/2 instance UUID and private credentials at `$XDG_STATE_HOME/mega2-orion/<project>/private` (normally under `$HOME/.local/state`). Back this directory up securely with the corresponding data. It is outside all four build contexts. Repeated initialization preserves keys and refuses a partial identity. Do not delete or regenerate it while retaining the volumes. Only individual files are mounted into each service. Do not print the rendered configuration, as the base evaluation stack also contains its own development defaults.

Mounts live in a separate ephemeral directory under `$XDG_RUNTIME_DIR/mega2-orion`. On a host with a private root mount, choose a dedicated private subdirectory on an existing local shared mount. Check it with `findmnt -T "$XDG_RUNTIME_DIR" -o TARGET,PROPAGATION`. The helper checks this before `up` or `run` and never changes host propagation. Do not change propagation on `/`. After a reboot the helper recreates the runtime directory using the persistent identity.

| Service | Address on this host | Responsibility |
| --- | --- | --- |
| MegaUI | 127.0.0.1:7001 | CL checks, controls and event logs |
| Mega2 | 127.0.0.1:9000 | Review, Cedar authorization and fixed MST/2 views |
| Orion2 | 127.0.0.1:18080 | Tasks, attempts, status, logs and worker connection |
| ScorpioFS | 127.0.0.1:2725 | Per-attempt FUSE mount and persistent local MST/2 cache |
| Buck2 agent | 127.0.0.1:2730 | Executes Buck2 in the mounted workspace |
| Orion PostgreSQL and RustFS | 127.0.0.1:15434 and 127.0.0.1:29010 | Separate state and bucket for Orion |

Only ScorpioFS receives `/dev/fuse`, `SYS_ADMIN` and the AppArmor exception. Propagation is `rshared` on its dedicated workspaces directory and `rslave` in the worker and Buck2. The agent receives no signing, MST/2, callback or database credentials and no Docker socket. Build artifact uploads are disabled. Keep these local control ports off any public reverse proxy.

### Reading a cold workspace

Buck2 may hash hundreds of sources in parallel before the first action starts.
The ScorpioFS local CAS worker pool admits up to 16 outstanding calls per
workspace in the tested version. Excess concurrent reads can surface as an
I/O error while Buck2 collects file digests. The Compose agent selects a
read-only launcher from this deployment checkout with `--buck2-bin`.
It limits Buck2 I/O concurrency to 4, directory workers to 2, blocking
threads to 8 and runtime threads to 2. Compiler job counts remain independent.
The agent filters the child environment, so setting the variables only on
the Compose service would have no effect.

Keep `docker/buck2-scorpio.sh` executable on a filesystem that permits
execution. The launcher runs the image's installed Buck2 with its original
arguments. Never point the launcher at the source under review. Verify with
`python3 scripts/orion-compose.py exec -T buck2 /usr/local/bin/buck2-scorpio --version`.
Retest a fresh workspace with a large source tree before changing these
limits or replacing the Buck2 image.

### Worker renewal during a long build

The default worker JWT lasts 300 seconds. The current worker reconnects 60
seconds before expiry. A build spanning that reconnect can lose its dispatch
lease and start over. For a long cold build on a trusted, local stack, set
`ORION_WORKER_JWT_TTL_SECS=900` before starting an idle worker and submit
the job promptly. This also extends the validity of that worker credential.
Do not increase the issuer limit or disable authentication. The 900 second
value is the maximum this Orion2 version accepts. The renewal window starts
when the worker connects. Longer or late
jobs still require renewal-aware scheduling.

### Smaller builds on a shared host

The Web and collaboration Dockerfiles use a locked, architecture-specific
BuildKit cache for pnpm packages. Dependency selection still uses the
workspace lockfile. The migration image installs root tools, the database
package and its dependencies. The collaboration image installs its runtime
dependencies and workspace references.

To reduce the number of concurrent compilers, replace the single build
command above with a loop. The same project flags and image variables apply.

```sh
for service in website-db-init megaui-collab megaui-next orion-worker orion-server buck2 scorpiofs mega2
do
  python3 scripts/orion-compose.py build "$service" || exit 1
done
```

With recent Compose and Buildx, `build --print` also exposes the build plan
to Bake. The following example limits one build container. Adjust the limits
for your compiler and host. Loading an image and exporting layers can use
additional memory outside the build container.

```sh
python3 scripts/orion-compose.py build --print |
  docker buildx bake -f - --load \
    --set megaui-next.resources.memory=3221225472 \
    --set megaui-next.resources.cpu-quota=180000 megaui-next
```

### Renew long builds

With `mst2.fixed_build_views` enabled, use a decimal `mst2.authorization_epoch`
from 0 through 9223372036854775807 without a sign or leading zeros.
The default is `"1"`. A lease renewal returns the same snapshot, lease and
authorization epoch as the initial resolve. Changing the epoch revokes the
old authority. Resolve a fresh view before retrying a revoked build.
The worker token and the snapshot lease have independent lifetimes.

### Keep Git objects and receipt state together on backup

Mega2 still reads Git, LFS and artifacts from the original S3-compatible store.
Cloud version retention cannot be bounded by listing only current objects.
The overlay therefore sets `mst2.local_build_receipts` to keep the small
sealed chunk-map receipts in `$MEGA_BASE_DIR/mst2-build-receipts-<instance UUID>`
on the existing `mega2-data` volume. Verified ranges and source bytes still
come from RustFS. The ordinary cloud backend continues to report its own
limitations. Use a single Mega2 host and keep its PostgreSQL database,
object store, data volume and UUID consistent through backup and restore.
Do not point two independent deployments at this directory.

## A minimal Buck2 target for the first build

If you already have a .buckconfig and targets, use one of those. Otherwise,
create **a new, empty test checkout** in Mega2. For the example target
`//:demo`, commit these four files at its root and push a review revision.
Do not replace existing project rules.

**`.buckconfig`**

```ini
[cells]
  root = .
[buildfile]
  name = BUCK
```

**`rules.bzl`**

```python
def _verify(ctx):
    out = ctx.actions.declare_output("result.txt")
    ctx.actions.run(
        ["/bin/sh", "-ec", 'cp "$1" "$2" && test "$(cat "$2")" = "$3"',
         "verify", ctx.attrs.src, out.as_output(), ctx.attrs.expected],
        category = "checksource",
    )
    return [DefaultInfo(default_output = out)]

verify = rule(
    impl = _verify,
    attrs = {"src": attrs.source(), "expected": attrs.string()},
)
```

**`BUCK`**

```python
load(":rules.bzl", "verify")
verify(name = "demo", src = "input.txt", expected = "first")
```

**`input.txt`**

```text
first
```

The initial build should pass. Change only the input to `second` and the next
revision should fail. Change `expected` to `"second"` in the third revision to
verify recovery. This exercises a file read through the mounted CL and a
Buck2 action with a declared output.

## Verify a build

1. The overlay enables **Cedar enforcement** for review mode. This can change existing access decisions. Verify that the signed-in MegaUI member maps to the intended Mega2 principal and has `viewRepo` and `editMergeRequest`. Do not relax authorization to fix a rejected build.
2. Open an unmerged CL in MegaUI and select **Checks**. Confirm the ScorpioFS → Buck2 worker connection, repository, revision and abbreviated SHA. Connection status indicates worker presence only. Run **Trigger Build** and check the target, live log and terminal result. An unavailable worker probe does not erase previously authorized task results.
3. Push a second revision with a known input change. The previous success must not count for the new head. A stale browser submission returns `412 CL_HEAD_CHANGED` and refreshes the displayed revision. Check the new result and retry or cancel from the same page.
4. Monitor the backend with `python3 scripts/orion-compose.py logs --tail 60 orion-worker scorpiofs buck2`. The one-shot migration and Orion storage init services should exit with status 0. The UI may still start if the worker is offline.

The browser uses the existing MegaUI routes. Only the server signs short-lived Orion requests. A trigger re-reads the live, authorized CL, validates an optional `If-Match` against the revision and full commit, and sends the server's path, ref and SHA to Orion. The worker asks ScorpioFS for that fixed view. The capabilities endpoint only describes the protocol. The provisional MST/2 profile requires the deployment bearer for resolution, reads and lease operations and rejects unsupported pins instead of silently reading the tip. It accepts the current main line, up to 256 first-parent ancestors, the matching open CL ref, and retained earlier heads confirmed by both the same CL's commit list and its outbox history (up to 256 recent events at that path). Missing evidence, scope mismatch and a closed CL do not grant access through the CL path. Native publication and fixed build views are mutually exclusive.

## Optional merge requirement

Manual builds do not enable an automatic push webhook. To make CI part of the merge decision, opt into signed callbacks after validating the local targets and permissions.

```sh
python3 scripts/orion-compose.py --require-checks config --quiet
python3 scripts/orion-compose.py --require-checks up -d --no-build --wait
```

Use the same flag on subsequent starts. Trigger a **fresh** build, then verify Mega2's CI merge condition for this revision. Existing tasks are not retroactively reported. A failed or missing required build may prevent merging. Running `up` again without the flag returns to manual builds only.

## Stop or roll back

Wait for active builds to finish or cancel them. To stop the build services,
keep the original project name, data volumes, credential state and release
pins. Confirm application and schema compatibility before reverting a release.
Keep PostgreSQL and Redis running while returning to the base services.

```sh
python3 scripts/orion-compose.py stop orion-worker buck2 scorpiofs orion-server orion-rustfs orion-postgres
python3 scripts/orion-compose.py --base-only up -d --wait
```

`--base-only` selects the original Linux application definitions and preserves
the storage bridge. Stopped extension containers may be listed as orphans.
A full `down` stops Redis and requires the audited restart procedure above.
Do not use `down -v` on an installation whose data must survive. To validate the helper and both merged configurations without starting services, run `python3 -B scripts/test_orion_compose.py`.
