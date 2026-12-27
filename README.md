# Mega2: Monorepo Engine and Git Server for AI Agents

> An open-source, trunk-based monorepo storage and Git hosting server written in Rust, with Git Smart HTTP, Git LFS, an OCI container registry, build-artifact storage, and Agent Traces archive.

English · [中文](README.zh.md)

[![License: MIT OR Apache-2.0](https://img.shields.io/badge/license-MIT%20OR%20Apache--2.0-blue.svg)](#license)
[![Docker Image](https://img.shields.io/badge/docker-genedna%2Fmega2-2496ED.svg)](https://hub.docker.com/r/genedna/mega2)
[![Website](https://img.shields.io/badge/website-gitmega.ai-0A7BBB.svg)](https://gitmega.ai)

The first-generation [Mega](https://github.com/web3infra-foundation/mega) established the foundation for our monorepo and Git-hosting platform. **Mega2 is the second-generation engine built for AI agents**, with two core capabilities: a **Monorepo engine** and **Agent Traces archive**.

Mega2 defaults to **trunk / storage-only** mode for standalone Git/API hosting (no built-in Web UI or Change List; Libra provides a terminal browser). For a full browser workspace with code browsing, Change Lists, Issues, collaborative documents, chat, and agent sessions, pair Mega2 (`review` mode) with the open-source **[MegaUI](https://github.com/gitmono-dev/megaui)** project.

Start with the [Quick Start](docs/quick-start.md), then see the [documentation index](docs/README.md) for user, operator, and contributor guides. Repository and push behavior is covered in the [User Guide](docs/user-guide.md); contribution checks are in the [Contributing Guide](docs/contributing.md).

## At a glance

| Item | Details |
|---|---|
| What it is | Monorepo engine and Git hosting server for AI agents |
| Website | [gitmega.ai](https://gitmega.ai) |
| Language | Rust (edition 2024), a single Cargo package `mega2` |
| Mode | Default trunk / storage-only (`refs/heads/main`); `review` mode (`push_policy = "review"`) adds Change Lists for full-stack MegaUI deployments |
| Protocols and interfaces | Git Smart HTTP, read-only SSH, Git LFS, OCI Distribution (`/v2`), HTTP API |
| API docs | OpenAPI: `/api/openapi.json`; Swagger UI: `/swagger-ui` |
| Storage | Postgres for metadata; local filesystem or S3-compatible object storage for Git objects, LFS, artifacts, and images |
| Image | Docker Hub [`genedna/mega2`](https://hub.docker.com/r/genedna/mega2), default HTTP port `9000` |
| Web workspace | Separate open-source project: [MegaUI](https://github.com/gitmono-dev/megaui) (code browsing, Change Lists, Issues, collaborative docs, chat, and agent sessions) |
| Companion tools | [MegaUI](https://github.com/gitmono-dev/megaui) (open-source web workspace), [Libra](https://libra.tools) (agent-side version control and terminal browser), [ScorpioFS](https://github.com/gitmono-dev/scorpiofs) (monorepo filesystem mount) |
| License | MIT OR Apache-2.0 |

## Recommended Agent setup

The best practice for agent-oriented monorepo development is to use **Mega2 + MegaUI + ScorpioFS + Libra** together:

- **Mega2** provides centralized monorepo storage and hosting, with optional Agent Traces archive and retrieval.
- **[MegaUI](https://github.com/gitmono-dev/megaui)** provides the open-source browser workspace (code browsing, Change Lists, Issues, collaborative documents, chat, and agent sessions) on top of Mega2.
- **[ScorpioFS](https://github.com/gitmono-dev/scorpiofs)** mounts remote monorepo paths as a local filesystem for development tools and agents to browse.
- **[Libra](https://libra.tools)** provides agent-side version-control workflows and a terminal browser for Mega2.

Use `libra mega2 browser --server https://mega2.example.com` to browse a remote monorepo. The terminal interface displays one directory level at a time, supports creating, deleting, moving, and renaming directories, and has a Tag panel for listing, creating, and deleting root tags; write credentials are required to create or delete tags. This command reads remote tree data; it does not run Git clone, fetch, or push. See [Using Mega2 with Libra](docs/user-guide.md#6-using-mega2-with-libra).

## Core capabilities

### Monorepo engine

Mega2 provides trunk-based Git storage and hosting for monorepos. In default **trunk / storage-only** mode, regular Monorepo paths expose `refs/heads/main` as the public trunk; Git clients cannot push other branches or tags, and Change Lists are disabled — use the HTTP API or Libra's terminal browser for supported Tag and directory operations. For Change List review workflows with a browser UI, run Mega2 in **`review` mode** (`push_policy = "review"`) alongside the open-source [MegaUI](https://github.com/gitmono-dev/megaui) workspace (as configured in `*-megaui-compose.yml`).

Git metadata is stored in Postgres, while Git objects live in local or S3-compatible object storage. ImportRepos under `[monorepo].import_dir` (default `/third-party`) follow ordinary Git semantics, including multiple branches and client-managed tags, and can hold third-party repositories that need independent synchronization. ImportRepos accept later pushes (branches and tags) and can be removed through `POST /api/v1/import-repo/remove` (which needs a push token; `push_auth=none` deployments run `mega2 import-repo remove` on the server instead); see [ImportRepo lifecycle](docs/user-guide.md#26-importrepo-lifecycle). See [Monorepo path policy and first use](docs/user-guide.md#25-monorepo-path-policy-and-first-use) for path provisioning and push rules.

### Agent Traces archive

Traces provides session history and operational trajectory archiving for AI agents. Agent histories and checkpoints are uploaded through dedicated scoped traces Git references (`refs/libra/traces` over HTTP and SSH), and queried via read-only APIs (`/api/v1/traces/*`) with pg_trgm-backed literal search. Traces features isolated credential bindings, data integrity validation, and bounded protocol limits. See the [Configuration Guide](docs/configuration.md) and [User Guide](docs/user-guide.md#5-optional-service-surfaces) for enablement; note that the legacy `[agent_capture]` HTTP ingestion surface is retired.

## Other capabilities

- **Git and large files**: Git Smart HTTP supports clone, fetch, pull, and push; SSH is read-only in storage-only mode; Git LFS is supported.
- **Build artifacts and OCI**: Artifact Sets store build outputs. The `/v2` endpoint provides an OCI container registry (enabled by default; disable with `[oci].enabled=false`). Git, LFS, Artifact, and OCI data can share object storage.
- **HTTP API**: Read and write monorepo files, directories, and tags. See the [User Guide](docs/user-guide.md) for the API and workflows.
- **Security and operations**: Push-token authentication, embedded Vault and SecretRef, webhook notifications, and configuration validation, profiles, and controlled hot reload. See the [Configuration Guide](docs/configuration.md) and [Deployment Guide](docs/deployment.md).

## Quick start with Compose

Startup migrates PostgreSQL by default. Before using a runtime role without table creation privileges, initialize the database and set `MEGA_DATABASE__AUTO_MIGRATE` to `false`. See the [deployment guide](docs/deployment.md) for startup checks and grant order.

The evaluation stack pulls the official release image from Docker Hub (`genedna/mega2:latest`) — no source build, no bootstrap, and no clone of the mega2 source repository. Download the compose file for your platform from gitmega.ai and start it from the same directory (the two files differ in how artifact presigned URLs are made reachable from the host — see the [Deployment Guide](docs/deployment.md)):

```bash
# macOS with OrbStack
curl -fsSLO https://gitmega.ai/macos-orbstack-storage-only-compose.yml
docker compose -f macos-orbstack-storage-only-compose.yml up -d --wait
# Linux Docker
curl -fsSLO https://gitmega.ai/linux-storage-only-compose.yml
docker compose -f linux-storage-only-compose.yml up -d --wait
```

gitmega.ai serves this repository's root [`macos-orbstack-storage-only-compose.yml`](macos-orbstack-storage-only-compose.yml) and [`linux-storage-only-compose.yml`](linux-storage-only-compose.yml); in a checkout of this repository, skip the download and run `docker compose` directly.

HTTP: `http://127.0.0.1:9000/`. This is a local-only anonymous setup (`push_auth=none`, bound to `127.0.0.1`); for token-based or shared deployments see the [Deployment Guide](docs/deployment.md) and [`docs/deploy-trunk.en.md`](docs/deploy-trunk.en.md). Start and push with the [Quick Start](docs/quick-start.md), then see [Usage Recipes](docs/recipes.md) for repository migration, LFS, OCI, and build-artifact examples.

For local development and tests, see the [Contributing Guide](docs/contributing.md).

For a full mega2 + [MegaUI](https://github.com/gitmono-dev/megaui) workspace (Mega2 in `review` mode with Change Lists, plus MegaUI Web at `http://127.0.0.1:7001/en/signin`, Issues, collaborative docs, chat, and Hocuspocus collab at `http://127.0.0.1:7002`), run `docker compose -f macos-orbstack-megaui-compose.yml up -d --wait` on macOS with OrbStack, or `docker compose -f linux-megaui-compose.yml up -d --wait` on Linux. Both stacks pull their release images from Docker Hub (`genedna/mega2`, `genedna/megaui`, `genedna/megaui-db-init`, `genedna/megaui-collab`), so no sibling `megaui` checkout is needed.

To run change-list builds with Orion2 and ScorpioFS on Linux, use the [source-based Compose entry](linux-megaui-orion-compose.yml) and [setup guide](docs/orion-compose.md). [Build Mega2 with Buck2](docs/buck2.md) covers the optional Rust SDK.

### Stop

Run this from the directory that holds the compose file. The `-v` flag deletes data stored in the Docker volumes.

```bash
docker compose -f macos-orbstack-storage-only-compose.yml down -v   # or linux-storage-only-compose.yml
```

## Migrate the database before an upgrade

Run `mega2 --config /etc/mega2/config.toml service migrate` with the migration role. The command applies migrations and exits even when automatic migration is disabled. Wait for success before upgrading replicas. See the [deployment guide](docs/deployment.md) for permissions and Job setup.

## HTTP health probes

Use `GET /healthz` for liveness and `GET /readyz` to check PostgreSQL availability. Both allow anonymous requests. See the [deployment guide](docs/deployment.md) for timeouts and status codes.

For `service http` and `service multi`, set `--shutdown-readiness-delay-secs` or `MEGA_SHUTDOWN_READINESS_DELAY_SECS` to give the cluster time to stop routing traffic. The default is `0` seconds. We recommend `5` seconds on Kubernetes. During this interval `/readyz` returns `503` and `/healthz` still returns `200`.

## Contributing

For a large change, follow this process:

1. **Open an issue.** Describe the problem, motivation, scope, and non-goals. Get agreement on the direction before implementation.
2. **Then write a plan.** Copy the structure from the [English Plan Template](docs/plan/plan-template.en.md) into `docs/plan/plan-YYYYMMDD.md`, or `docs/plan/plan-YYYYMMDD-<word>[-<word>]{0,4}.md` when that day already has a plan. Each `<word>` is lowercase `[a-z]+`, 1 to 5 words. Do not delete mandatory sections; write `N/A` and the reason when a section does not apply.
3. **Implement only after the plan is reviewed.** Split work into task cards, add tests and docs, and pass the submit gates before merge.

A plan is not an implementation. When drafting one, verify assumptions against the current source, tests, config, and docs. Agreements in an issue do not replace the task card's verification commands.

Before submitting code, run:

```bash
cargo +nightly fmt --all --check
cargo clippy --all-targets --all-features -- -D warnings
source .env.test && cargo test --all
```

Details: [`AGENTS.md`](AGENTS.md), the [Contributing Guide](docs/contributing.md), and [`docs/plan/README.md`](docs/plan/README.md) (Chinese).

## Documentation

| Start here | What it covers |
|---|---|
| [`docs/README.md`](docs/README.md) | Index of user, operator, and developer documentation |
| [`docs/quick-start.md`](docs/quick-start.md) | Start the local Compose stack and make your first push |
| [`docs/recipes.md`](docs/recipes.md) | Repository migration, LFS, OCI, artifacts, and persistent data |
| [`docs/user-guide.md`](docs/user-guide.md) | Git, HTTP API, Libra, and CLI usage |
| [`docs/configuration.md`](docs/configuration.md) | Config sources, SecretRef, profiles, hot reload, and validation |
| [`docs/deployment.md`](docs/deployment.md) | Deploying and hardening a trunk / storage-only service |
| [`docs/architecture.md`](docs/architecture.md) | Module boundaries, storage, and the write path |
| [`docs/contributing.md`](docs/contributing.md) | Local development, contribution process, code conventions, and integration tests |

Subsystem references and project records are linked from the [documentation index](docs/README.md).

## License

Mega2 is dual-licensed under MIT and Apache-2.0 (`MIT OR Apache-2.0`); you may choose either license:

- [MIT License](LICENSE-MIT)
- [Apache License 2.0](LICENSE-APACHE)

Third-party code copied directly into this repository, if any, is declared in [`LICENSE-THIRD-PARTY`](LICENSE-THIRD-PARTY).

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in this project, as defined in the Apache-2.0 license, shall be dual-licensed as above, without any additional terms or conditions.
