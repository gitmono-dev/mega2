# Build Mega2 with Buck2

`//:mega2` produces the Linux executable. `//:mega2-smoke` runs that exact output with `--version` and `service --help`, checks the package version and writes a receipt containing the executable and lockfile SHA-256 hashes. The receipt also appears in the build log.

Buck2 tracks the Rust sources, embedded SQL and other data under `src/`, the embedded `config/config.toml` template, the Cargo inputs, SDK recipe and build scripts. Cargo builds the package with `--frozen` and the dev profile. This is a package-level Buck2 action. Cargo resolves individual crates. The default action runs locally from a fresh Cargo target. See the optional incremental mode below.

## Prepare the agent

Start in a Mega2 checkout with the public [Orion2](https://github.com/gitmono-dev/orion2) repository alongside it. The local Docker Engine must support BuildKit. Use a native Linux builder and keep the two local image tags distinct.

```sh
docker build -f ../orion2/deploy/Dockerfile.buck2 -t orion-buck2-local:dev ../orion2
docker build -f docker/Dockerfile.buck2-mega2 -t mega2-buck2-local:dev .
```

The second image copies the existing worker and Buck2 binaries, installs the Rust build tools and fetches dependencies selected by the checked-in lockfile for the native Linux target. Its default agent command and port match Orion2. Rebuild the SDK after changing the Cargo files or its Dockerfile. With a different local agent tag, pass `--build-arg ORION_AGENT_IMAGE=your-agent:tag` to the second command.

A disconnected builder can supply a preverified directory with `registry/cache`, `registry/index` and `git/db` for this lockfile using `--build-context localdeps=/path/to/clean-seed --build-arg CARGO_SEED=localdeps`. Use a dedicated directory containing only the required public packages and the pinned Git source. Do not supply your home directory, the full Cargo home or credentials. The Dockerfile frontend, base images and package installation layers must already be available to build offline.

## Build without network access

This uses the repository mounted at `/repo` for source reads and Buck2 outputs. The compiler writes to a fresh directory under the container's `/tmp`. Provision several GiB of writable disk in the container. No Docker socket, host Cargo home, database or source token is needed.

```sh
docker run --rm --init --network none --cap-drop ALL \
  --security-opt no-new-privileges --user "$(id -u):$(id -g)" \
  -v "$PWD:/repo" -w /repo -e HOME=/tmp \
  --entrypoint /usr/local/bin/buck2 mega2-buck2-local:dev \
  build --no-buckd --console=simple --show-output //:mega2 //:mega2-smoke
```

Use the executable path printed for `root//:mega2`. The smoke receipt is the output of `root//:mega2-smoke`. Run the executable on a compatible Linux host or in the same SDK image.

## Run from a change list

Prepare the [Linux review stack](orion-compose.md), including its ordinary images, before switching the Buck2 tag. Use the same project, private state directory and build settings in every terminal. The change list must contain a complete Mega2 checkout with `.buckconfig` and `BUCK` at the root of the reviewed path.

```sh
export ORION_BUCK2_IMAGE=mega2-buck2-local:dev
export ORION_DEFAULT_TARGETS=//:mega2-smoke
# For a cold self-build. See the worker renewal trade-off in orion-compose.md.
export ORION_WORKER_JWT_TTL_SECS=900
python3 scripts/orion-compose.py --require-checks config --quiet
python3 scripts/orion-compose.py --require-checks up -d --no-build --wait
```

In Compose the Buck2 agent uses [a bounded launcher](orion-compose.md#reading-a-cold-workspace) for reads from ScorpioFS. The direct Docker command above runs on a regular checkout.

Keep `--no-build` when selecting an existing SDK image. Compose's ordinary Buck2 build recipe produces the lightweight agent. Rebuild it under its original tag. Use signed checks only if a passing check should be required for merge.

On the Checks page, match the current revision and commit, then trigger the build. Verify the running worker, the two hashes in the log, and the final signed check on that revision. Outputs in a ScorpioFS attempt are temporary. Preserve any needed artifacts separately. Only run trusted code on this single-host stack.

## Opt in to incremental builds on one trusted host

The default path above keeps no Cargo target after a build. To persist Cargo
state, use a matching Orion2 worker **and** Buck2 agent with compile-scope
support. Rebuild the SDK from that agent. Run the helper with the same
project, state directory and options on every invocation, for example

```sh
export ORION_BUCK2_IMAGE=mega2-buck2-local:dev
export ORION_WORKER_TARGET=scorpio-runtime
export ORION_DEFAULT_TARGETS=//:mega2-smoke
export ORION_WORKER_JWT_TTL_SECS=900
python3 scripts/orion-compose.py --compile-cache --require-checks config --quiet
python3 scripts/orion-compose.py --compile-cache --require-checks up -d --no-build --wait
```

The helper adds one project-owned volume at `/var/cache/mega2-compile`
inside the Buck2 service. Docker initializes the volume from the image with
mode 0700 and owner 0:0, matching the existing Compose FUSE user. The
standalone image still defaults to 10001:10001. An old or incorrectly
owned volume causes a private fallback. Check the owner and mode with
`python3 scripts/orion-compose.py --compile-cache exec -T buck2 stat -c '%u:%g %a' /var/cache/mega2-compile`
using the same project options. Never relax the directory's permissions.

The worker derives a stable address from the
validated environment, repository path and CL link. The agent binds it to
the deployment identity before passing it as a Buck2 configuration value.
The action adds a fingerprint of the locked SDK inputs, compiler, Cargo,
native packages and build scripts. A new revision keeps its CL address.
Changing a build input still invalidates the action. The helper compares
source bytes, drops deleted inputs and gives Cargo the updated project at
the same private path. With no CL scope or an older agent, expect a cold build.

The volume holds up to four recent configurations. Each slot includes
source, Cargo home, local outputs and compiler state. An exclusive writer
keeps the slot until the executable has been copied to the attempt's output.
A busy match or no freeable slot falls back to a temporary build. A failed
or interrupted compilation leaves no reusable marker. Slot count is bounded,
bytes per slot are not. Size this volume for several GiB per active CL.
Treat all retained data as sensitive. Limit this option to trusted sources
in the same security domain. Code executing in one container under the same
UID can access the other slots. A cache key does not enforce access control.

On a host with spare memory you can set `ORION_BUCK2_COMPILE_MEMORY=20g`
before invoking the helper with `--compile-cache`. This limits the whole
Buck2 container. An unset value adds no memory cap. The cached Cargo
action sizes its job pool from Linux CPU affinity, the cgroup v2 CPU
quota and the lower finite value of `memory.max` and `memory.high`.
It reserves 4 GiB for the agent and linking, then budgets 2 GiB per job,
with at least one job and at most eight. This is a scheduling heuristic.
Memory use can still exceed that budget. Without a readable finite
memory limit it keeps at most two jobs. The private fallback still uses
two jobs. Check `jobs=` on the cache receipt to see the chosen value.

Look for `mega2_cargo_cache=cold`, `warm`, `reset` or `bypass` on the
Checks page. For a bypass, `mega2_compile_reason` distinguishes an unavailable
private mount from a busy cache. The log counts fresh and rebuilt Cargo artifacts. A warm slot
can still require recompilation. Remaining dep-graph files indicate available
rustc state. They do not measure the fraction of compiler queries reused.
The Buck2 agent continues to use a private isolation directory and
`--no-buckd` for every attempt. No mutable `buck-out` is shared. No remote
cache or cross-machine worker selection is provided.

To disable persistence, omit `--compile-cache` on the next `up`. Retained
state stays in the project's dedicated volume. Reclaim only that volume
after verifying its project label and that it has no attached containers.
Do not use `down --volumes` on a deployment with valuable databases.
