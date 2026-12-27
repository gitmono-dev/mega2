# Build Mega2 with Buck2

`//:mega2` produces the Linux executable. `//:mega2-smoke` runs that exact output with `--version` and `service --help`, checks the package version and writes a receipt containing the executable and lockfile SHA-256 hashes. The receipt also appears in the build log.

Buck2 tracks the Rust sources, embedded SQL and other data under `src/`, the embedded `config/config.toml` template, the Cargo inputs, SDK recipe and build scripts. Cargo builds the package with `--frozen` and the dev profile. This is a package-level Buck2 action. Cargo resolves individual crates. There is no remote execution or cross-workspace artifact cache in these rules.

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
