# Mega2：面向 AI Agent 的 Monorepo 引擎与 Git 托管服务

> 用 Rust 编写的开源 trunk-based monorepo 存储与 Git 托管服务端，支持 Git Smart HTTP、Git LFS、OCI 镜像仓库、构建产物存储和 Agent 轨迹归档（Traces）。

[English](README.md) · 中文

[![License: MIT OR Apache-2.0](https://img.shields.io/badge/license-MIT%20OR%20Apache--2.0-blue.svg)](#许可证)
[![Docker Image](https://img.shields.io/badge/docker-genedna%2Fmega2-2496ED.svg)](https://hub.docker.com/r/genedna/mega2)
[![Website](https://img.shields.io/badge/website-gitmega.ai-0A7BBB.svg)](https://gitmega.ai)

第一代 [Mega](https://github.com/web3infra-foundation/mega) 奠定了 monorepo 与 Git 托管平台的基础。**Mega2 是面向 Agent 的第二代引擎**，以 **Monorepo 引擎**和 **Agent Traces 归档（会话与操作轨迹）**为两项核心能力。

Mega2 作为后端服务默认以 **trunk / storage-only** 模式独立运行（无内置 Web UI 或 Change List，终端交互浏览可使用 Libra）。如需包含代码浏览、变更列表（Change List）、Issue、实时协作文档、频道聊天与 Agent 会话的完整浏览器工作区，可将 Mega2（`review` 模式）与开源项目 **[MegaUI](https://github.com/gitmono-dev/megaui)** 配合部署。

从[快速开始](docs/quick-start.zh.md)启动本地实例，再到[文档索引](docs/README.zh.md)查找用户、运维和开发指南。仓库与推送规则见[使用指南](docs/user-guide.zh.md)；贡献流程与检查要求见[贡献指南](docs/contributing.zh.md)。

## 项目概览

| 项目 | 说明 |
|---|---|
| 定位 | 面向 AI Agent 的 monorepo 引擎与 Git 托管服务端 |
| 主页 | [gitmega.ai](https://gitmega.ai) |
| 语言 | Rust（edition 2024），单个 Cargo 包 `mega2` |
| 运行模式 | 默认 trunk / storage-only（公开主干 `refs/heads/main`）；`review` 模式（`push_policy = "review"`）提供 Change List，用于配合 MegaUI 全栈部署 |
| 协议与接口 | Git Smart HTTP、只读 SSH、Git LFS、OCI Distribution（`/v2`）、HTTP API |
| API 文档 | OpenAPI：`/api/openapi.json`；Swagger UI：`/swagger-ui` |
| 存储 | Postgres 保存元数据；本地文件系统或 S3-compatible 对象存储保存 Git 对象、LFS、产物和镜像 |
| 镜像 | Docker Hub [`genedna/mega2`](https://hub.docker.com/r/genedna/mega2)，默认 HTTP 端口 `9000` |
| Web 工作区 | 独立开源项目：[MegaUI](https://github.com/gitmono-dev/megaui)（代码浏览、Change List、Issue、实时协作文档、聊天与 Agent 会话） |
| 配套工具 | [MegaUI](https://github.com/gitmono-dev/megaui)（开源 Web 工作区）、[Libra](https://libra.tools)（Agent 侧版本控制与终端浏览器）、[ScorpioFS](https://github.com/gitmono-dev/scorpiofs)（monorepo 文件系统挂载） |
| 许可证 | MIT OR Apache-2.0 |

## 面向 Agent 的推荐组合

面向 Agent 的 monorepo 开发，最佳实践是配合使用 **Mega2 + MegaUI + ScorpioFS + Libra**：

- **Mega2** 提供集中式 monorepo 存储与托管，并支持 Agent Traces 轨迹归档与检索。
- **[MegaUI](https://github.com/gitmono-dev/megaui)** 提供开源浏览器工作区（代码浏览、Change List、Issue、实时协作文档、频道聊天与 Agent 会话），运行在 Mega2 之上。
- **[ScorpioFS](https://github.com/gitmono-dev/scorpiofs)** 将远程 monorepo 路径挂载为本地文件系统，供开发工具和 Agent 浏览工作区。
- **[Libra](https://libra.tools)** 提供 Agent 侧的版本控制工作流，以及连接 Mega2 的终端浏览器命令。

使用 `libra mega2 browser --server https://mega2.example.com` 浏览远程 monorepo。该终端界面一次显示一个目录层级，支持创建、删除、移动和重命名目录；Tag 面板可列出、创建和删除根 Tag，创建和删除需要写入凭据。此命令读取 Mega2 的远程目录数据，不执行 Git clone、fetch 或 push。详见[使用指南中的 Libra 章节](docs/user-guide.zh.md#6-配合-libra-使用)。

## 核心能力

### Monorepo 引擎

Mega2 为 monorepo 提供 trunk-based Git 存储与托管。在默认的 **trunk / storage-only** 模式下，普通 monorepo 路径以 `refs/heads/main` 为公开主干，Git 客户端不能推送其它分支或 Tag，也不启用 Change List；受支持的 Tag 与目录操作可通过 HTTP API 或 Libra 终端浏览器完成。如需浏览器界面与 Change List 评审工作流，可以 **`review` 模式**（`push_policy = "review"`）运行 Mega2 并搭配开源的 [MegaUI](https://github.com/gitmono-dev/megaui) 工作区（见 `*-megaui-compose.yml`）。

Git 元数据存于 Postgres，Git 对象存于本地或 S3-compatible 对象存储。`[monorepo].import_dir`（默认 `/third-party`）下的 ImportRepo 遵循普通 Git 语义，可使用多个分支和客户端 Tag，适合存放需要独立同步的第三方仓库。ImportRepo 接受后续推送（分支与 tag），并可经 `POST /api/v1/import-repo/remove` 清理（需要 push token；`push_auth=none` 的部署在服务器上运行 `mega2 import-repo remove`），见[ImportRepo 生命周期](docs/user-guide.zh.md#26-importrepo-生命周期)。新路径开通与推送规则见[Monorepo 路径策略](docs/user-guide.zh.md#25-monorepo-路径策略与首次使用)。

### Agent Traces 轨迹归档

Traces 是面向 Agent 的会话历史与操作轨迹归档能力。历史会话与操作轨迹通过专属的 scoped traces Git 引用（`refs/libra/traces`，支持 HTTP 与 SSH）上传，并通过只读 API（`/api/v1/traces/*`）进行会话浏览与基于 pg_trgm 的关键词检索。Traces 具备独立的身份绑定、数据完整性校验与有界资源限制。启用方式见[配置指南](docs/configuration.zh.md)与[使用指南](docs/user-guide.zh.md#5-可选服务面)；注：旧版 `[agent_capture]` HTTP 写入接口已退场并废弃。

## 其他能力

- **Git 与大文件**：通过 Git Smart HTTP 执行 clone、fetch、pull 和 push；storage-only 下 SSH 仅支持读取；同时支持 Git LFS。
- **构建产物与 OCI**：Artifact Sets 用于保存构建产物；`/v2` 默认提供 OCI 容器镜像仓库（可通过 `[oci].enabled=false` 关闭）。Git、LFS、Artifact 和 OCI 数据可共用对象存储。
- **HTTP API**：提供 monorepo 文件、目录、Tag 等读写接口；完整接口与行为见[使用指南](docs/user-guide.zh.md)。
- **安全与运维**：支持 push token、内嵌 Vault 与 SecretRef、Webhook 通知，以及配置校验、Profile 和受控热加载；完整设置见[配置指南](docs/configuration.zh.md)和[部署指南](docs/deployment.zh.md)。

## 用 Compose 快速启动

默认启动时会自动迁移 PostgreSQL。使用无建表权限的运行角色前，请先完成数据库初始化，再将 `MEGA_DATABASE__AUTO_MIGRATE` 设为 `false`。启动检查和授权顺序见[部署指南](docs/deployment.zh.md)。

评估栈直接从 Docker Hub 拉取正式发布镜像（`genedna/mega2:latest`），不构建源码、不需要 bootstrap，也不需要克隆 mega2 源码仓库。按平台从 gitmega.ai 下载 compose 文件，在同一目录启动（两者让 artifact 预签名 URL 对宿主机可达的方式不同，见[部署指南](docs/deployment.zh.md)）：

```bash
# macOS + OrbStack
curl -fsSLO https://gitmega.ai/macos-orbstack-storage-only-compose.yml
docker compose -f macos-orbstack-storage-only-compose.yml up -d --wait
# Linux Docker
curl -fsSLO https://gitmega.ai/linux-storage-only-compose.yml
docker compose -f linux-storage-only-compose.yml up -d --wait
```

gitmega.ai 提供的就是本仓库根目录的 [`macos-orbstack-storage-only-compose.yml`](macos-orbstack-storage-only-compose.yml) 与 [`linux-storage-only-compose.yml`](linux-storage-only-compose.yml)；已有本仓库检出时可以跳过下载，直接运行 `docker compose`。

HTTP：`http://127.0.0.1:9000/`。这是仅限本机的匿名设置（`push_auth=none`，绑定 `127.0.0.1`）；token 鉴权或共享部署见[部署指南](docs/deployment.zh.md)与 [`docs/deploy-trunk.md`](docs/deploy-trunk.md)。先按[快速开始](docs/quick-start.zh.md)启动并推送，再查看[进阶使用场景](docs/recipes.zh.md)中的仓库迁移、LFS、OCI 和构建产物示例。

本地开发与测试见[贡献指南](docs/contributing.zh.md)。

完整的 mega2 + [MegaUI](https://github.com/gitmono-dev/megaui) 工作区（mega2 运行在含 Change List 的 `review` 模式，MegaUI Web 位于 `http://127.0.0.1:7001/en/signin`，包含 Issue、实时协作文档、聊天与 `http://127.0.0.1:7002` 协作服务）在 macOS + OrbStack 上运行 `docker compose -f macos-orbstack-megaui-compose.yml up -d --wait`，或在 Linux 上运行 `docker compose -f linux-megaui-compose.yml up -d --wait`。两种栈都从 Docker Hub 拉取发布镜像（`genedna/mega2`、`genedna/megaui`、`genedna/megaui-db-init`、`genedna/megaui-collab`），不再需要同级的 `megaui` 检出。

在 Linux 上通过 Orion2 和 ScorpioFS 构建变更单，可使用[源码部署入口](linux-megaui-orion-compose.yml)和[初始化说明](docs/orion-compose.md)。另见[如何用 Buck2 构建 Mega2](docs/buck2.md)。

### 停止

在 compose 文件所在目录运行。使用 `down -v` 会删除 Docker 数据卷中的数据。

```bash
docker compose -f macos-orbstack-storage-only-compose.yml down -v   # 或 linux-storage-only-compose.yml
```

## 升级前迁移数据库

使用迁移角色运行 `mega2 --config /etc/mega2/config.toml service migrate`。即使关闭自动迁移，该命令仍会执行迁移并退出。等命令成功后再升级应用副本。权限和 Job 配置见[部署指南](docs/deployment.zh.md)。

## HTTP 健康探针

`GET /healthz` 检查进程存活，`GET /readyz` 检查 PostgreSQL 是否可用。两者均可匿名访问。超时与状态码见[部署指南](docs/deployment.zh.md)。

`service http` 和 `service multi` 可用 `--shutdown-readiness-delay-secs` 或 `MEGA_SHUTDOWN_READINESS_DELAY_SECS` 设置停机前的摘流窗口。默认 `0` 秒，Kubernetes 推荐 `5` 秒。窗口内 `/readyz` 返回 `503`，`/healthz` 仍返回 `200`。

## 贡献

大改动按以下流程推进：

1. **先开 Issue**，说明问题、动机、范围和不包含的内容；先与维护者确认方向，再开始实现。
2. **再写计划**。从[计划模板](docs/plan/plan-template.md)（中文规范原文）复制结构，写成 `docs/plan/plan-YYYYMMDD.md`；同一天已有计划时写成 `docs/plan/plan-YYYYMMDD-<word>[-<word>]{0,4}.md`（`<word>` 为 1 至 5 个小写英文词）。强制章节不得删；不适用写 `N/A` 和原因。
3. **计划评审通过后再执行**。按任务卡拆分实现、补测试与文档，跑通提交门禁后再合入。

计划不等于实现：落笔时以当前 checkout 的源码、测试、配置和文档为事实基线。Issue 里达成的口头约定不能替代任务卡上的验收命令。

提交代码前运行：

```bash
cargo +nightly fmt --all --check
cargo clippy --all-targets --all-features -- -D warnings
source .env.test && cargo test --all
```

细节见 [`AGENTS.md`](AGENTS.md)、[贡献指南](docs/contributing.zh.md)与 [`docs/plan/README.md`](docs/plan/README.md)。

## 文档

| 从这里开始 | 内容 |
|---|---|
| [`docs/README.zh.md`](docs/README.zh.md) | 用户、运维和开发文档索引 |
| [`docs/quick-start.zh.md`](docs/quick-start.zh.md) | 启动本地 Compose 栈并完成首次推送 |
| [`docs/recipes.zh.md`](docs/recipes.zh.md) | 仓库迁移、LFS、OCI、产物和数据持久化示例 |
| [`docs/user-guide.zh.md`](docs/user-guide.zh.md) | Git、HTTP API、Libra 和 CLI 使用说明 |
| [`docs/configuration.zh.md`](docs/configuration.zh.md) | 配置来源、SecretRef、Profile、热加载与校验 |
| [`docs/deployment.zh.md`](docs/deployment.zh.md) | 部署与加固 trunk / storage-only 服务 |
| [`docs/architecture.zh.md`](docs/architecture.zh.md) | 模块边界、数据存储与写入流程 |
| [`docs/contributing.zh.md`](docs/contributing.zh.md) | 本地开发、贡献流程、代码约定与集成测试 |

子系统参考与项目记录见[文档索引](docs/README.zh.md)。

## 许可证

Mega2 采用 MIT 与 Apache-2.0 双许可证（`MIT OR Apache-2.0`），使用者可任选其一：

- [MIT 许可证](LICENSE-MIT)
- [Apache 许可证 2.0](LICENSE-APACHE)

直接复制进本仓库的第三方代码（如有）在 [`LICENSE-THIRD-PARTY`](LICENSE-THIRD-PARTY) 中声明。

除非另有明确说明，你有意提交并纳入本项目的任何贡献，按照 Apache-2.0 许可证的定义，均按上述双许可证授权，不附加任何其他条款或条件。
