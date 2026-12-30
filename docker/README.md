# Docker 本地联调与测试指南

本目录存放面向**本地源码构建（`build:` 模式）与联调/集成测试**的 Docker Compose 编排文件。

> 如果只需快速试用预构建发布镜像，请直接使用仓库根目录的评估栈文件（从 Docker Hub 拉取 `genedna/*` 镜像，无需本地构建）：
> - `mega2 + MegaUI`：[`../macos-orbstack-megaui-compose.yml`](../macos-orbstack-megaui-compose.yml)（macOS OrbStack） / [`../linux-megaui-compose.yml`](../linux-megaui-compose.yml)（Linux）
> - `storage-only`：[`../macos-orbstack-storage-only-compose.yml`](../macos-orbstack-storage-only-compose.yml) / [`../linux-storage-only-compose.yml`](../linux-storage-only-compose.yml)

---

变更单构建沿用 [Linux MegaUI 栈](../linux-megaui-compose.yml)。按[部署指南](../docs/orion-compose.md)使用 `scripts/orion-compose.py` 加载下方覆盖文件。运行需要本地 Docker Engine、共享挂载和 `/dev/fuse`。构建 Mega2 自身请参阅 [Buck2 目标](../docs/buck2.md)。

## 目录文件说明

| 文件 | 用途 |
| --- | --- |
| [`compose.orion.yml`](./compose.orion.yml) | 在 Linux 评估栈上叠加 Orion2、ScorpioFS 和 Buck2 |
| [`compose.orion-checks.yml`](./compose.orion-checks.yml) | 可选签名回调与合并检查 |
| [`compose.orion-compile.yml`](./compose.orion-compile.yml) | 仅在 `--compile-cache` 时挂载 Buck2 私有增量缓存 |
| [`compose.postgres-address.yml`](./compose.postgres-address.yml) | 固定新栈的 PostgreSQL 地址 |
| [`Dockerfile.buck2-mega2`](./Dockerfile.buck2-mega2) | 给现有 Buck2 代理加入 Mega2 的离线 Rust 构建环境 |
| [`docker-compose.test.yml`](./docker-compose.test.yml) | 本地联调与集成测试主栈（默认启动数据面，通过 `--profile` 按需拉起 `mega2`、`megaui`、`git-cli`、`git-smoke`、`scorpiofs`） |
| [`docker-compose-storage-only.yml`](./docker-compose-storage-only.yml) | 本地构建的 `storage-only`（trunk 模式）调试与冒烟栈（不含 MegaUI，支持 HTTP + SSH upload-pack + RustFS） |
| [`docker-compose-storage-only.auth-none.yml`](./docker-compose-storage-only.auth-none.yml) | `storage-only` 覆盖文件：临时切换为 `push_auth = "none"`（仅限本机） |
| [`docker-compose-storage-only.views.yml`](./docker-compose-storage-only.views.yml) | `storage-only` 覆盖文件：启用 views 冒烟配置 |
| [`traces_pg_trgm_init.sql`](./traces_pg_trgm_init.sql) | PostgreSQL 首次初始化时自动执行的扩展脚本（在 `mega2_extensions` schema 安装 `pg_trgm` 1.6） |

> 下文所有命令均默认在 **`mega2` 仓库根目录**执行。

---

## 一、`mega2 + MegaUI` 本地源码联调（推荐）

使用 [`docker-compose.test.yml`](./docker-compose.test.yml) 的 `--profile app --profile web`，从本地源码同时构建 `mega2`（review 模式）与同级 `../megaui` 进行全栈联调。

### 1. 前置条件

- 已安装 Docker Compose v2。
- `mega2` 与 `megaui` 仓库位于同一父目录下（`docker-compose.test.yml` 通过 `context: ../../megaui` 引用同级目录）：

```text
<workspace>/
├── mega2/
└── megaui/
```

### 2. 启动全栈（首次或源码变更后）

应用服务均设置了 `pull_policy: never`（本地镜像 `mega2:local`、`megaui-next:local`、`megaui-collab:local`），**首次启动或修改源码后务必带 `--build`**：

```bash
docker compose -p mega2-it -f docker/docker-compose.test.yml \
  --profile app --profile web up -d --build --wait
```

也可以先单独构建再启动：

```bash
docker compose -p mega2-it -f docker/docker-compose.test.yml \
  --profile app --profile web build

docker compose -p mega2-it -f docker/docker-compose.test.yml \
  --profile app --profile web up -d --wait
```

### 3. 服务与宿主端口

所有端口均仅绑定 `127.0.0.1`：

| 服务 | Profile | 宿主地址 | 说明 |
| --- | --- | --- | --- |
| `megaui-next` | `web` | `http://127.0.0.1:17001` | MegaUI Web（登录页 `/en/signin`），连接 `http://mega2:8000` |
| `megaui-collab` | `web` | `http://127.0.0.1:17002` | 协作服务（健康检查 `/health`，WebSocket `ws://127.0.0.1:17002`） |
| `website-db-init` | `web` | — | 一次性初始化任务：在共享 Postgres 中创建 `megaui` 库并执行 `drizzle-kit migrate` |
| `mega2` | `app` | `http://127.0.0.1:19180` | mega2 HTTP API（挂载 [`config/config-review.toml`](../config/config-review.toml)，OpenAPI `/api/openapi.json`） |
| `postgres` | 默认 | `127.0.0.1:15432` | 共享 PostgreSQL 18（`mega2` 与 `megaui` 分库隔离；端口可用 `MEGA2_IT_PG_PORT` 覆盖） |
| `redis` | 默认 | `127.0.0.1:16379` | Redis 8（端口可用 `MEGA2_IT_REDIS_PORT` 覆盖） |
| `rustfs` | 默认 | `127.0.0.1:19000` / `19001` | RustFS S3 API / Console（凭据 `rustfs` / `rustfs_secret`；端口可用 `MEGA2_IT_RUSTFS_PORT` / `MEGA2_IT_RUSTFS_CONSOLE_PORT` 覆盖） |
| `rustfs-init` | 默认 | — | 自动创建 `mega2` 与 `monoui` 桶 |

### 4. 验证连通性

```bash
# 1) 检查 mega2 OpenAPI 与 collab 健康检查
curl -fsS http://127.0.0.1:19180/api/openapi.json >/dev/null && echo "mega2 OK"
curl -fsS http://127.0.0.1:17002/health && echo ""

# 2) 验证 mega2 容器到 megaui-next 的内网会话链路（未登录返回 null 即正常）
docker compose -p mega2-it -f docker/docker-compose.test.yml \
  --profile app --profile web exec -T mega2 \
  curl -fsS http://megaui-next:7001/api/auth/get-session

# 3) 可选：运行栈级会话集成测试
cp -n .env.test.example .env.test
source .env.test
WEBSITE_IT=1 cargo test -p mega2 --test integration_website_auth -- --test-threads=1 --nocapture
```

### 5. 日常增量重建（只重建改动侧）

- **只修改了 `mega2` 源码**：

```bash
docker compose -p mega2-it -f docker/docker-compose.test.yml \
  --profile app up -d --build --wait mega2
```

> Linux 宿主机提示：如果已在宿主机完成 `cargo build -p mega2`，可用根目录的 [`Dockerfile.it-runtime`](../Dockerfile.it-runtime) 直接打包宿主机二进制为 `mega2:local`，跳过容器内二次 Rust 编译（macOS 宿主机产物非 Linux ELF，请继续使用 `--build`）：
> ```bash
> cargo build -p mega2
> cp target/debug/mega2 ./mega2.itbin
> docker build -f Dockerfile.it-runtime -t mega2:local .
> rm -f ./mega2.itbin
> docker compose -p mega2-it -f docker/docker-compose.test.yml \
>   --profile app up -d --force-recreate --wait mega2
> ```

- **只修改了 `megaui` 源码**：

```bash
docker compose -p mega2-it -f docker/docker-compose.test.yml \
  --profile web up -d --build --wait megaui-next megaui-collab
```

如果同时新增或修改了数据库迁移，请将 `website-db-init` 一并纳入重建：

```bash
docker compose -p mega2-it -f docker/docker-compose.test.yml \
  --profile web up -d --build --wait website-db-init megaui-next megaui-collab
```

### 6. 查看日志与停止清理

```bash
# 查看应用日志
docker compose -p mega2-it -f docker/docker-compose.test.yml \
  --profile app --profile web logs -f mega2 megaui-next megaui-collab

# 停止容器（保留数据卷）
docker compose -p mega2-it -f docker/docker-compose.test.yml \
  --profile app --profile web down

# 彻底清理全部 profile 容器与数据卷
./scripts/dev-test.sh down
```

> **注意**：
> - 不要单独删除 `mega2-data` 卷而保留 Postgres 数据（`mega2` 在本栈中使用 local 对象存储，blob 与 Vault core key 存于 `mega2-data`，元数据存于 Postgres）；需要清库重置请直接执行整栈 `down -v`（或 `./scripts/dev-test.sh down`）。
> - 本栈中的数据库密码、`BETTER_AUTH_SECRET`、`MEGA_COLLAB_DEV_ALLOW_AUTHENTICATED=1` 与 `EMAIL_PROVIDER=test` 仅用于本地联调，请勿暴露到公网。

---

## 二、`storage-only`（trunk 模式）本地构建调试

[`docker-compose-storage-only.yml`](./docker-compose-storage-only.yml) 用于从本地源码构建并调试无 Web UI 的 trunk / storage-only 栈，端口与 `mega2-it` 错开，可与上面联调栈并存。

### 1. 准备本地 push token（首次必需）

`secrets/` 已被 `.gitignore` 忽略，启动前需创建默认 token 文件（或通过 `MEGA2_PUSH_TOKEN_FILE` 指向其他文件）：

```bash
umask 077
mkdir -p secrets
printf '%s\n' 'mega2-storage-only-local-dev-token-0001' > secrets/mega2-push-token.local
chmod 0600 secrets/mega2-push-token.local
```

### 2. 构建、启动与首次初始化

从仓库根目录按[部署指南第 2.2 节](../docs/deployment.zh.md) 执行。使用 `docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml`，先构建 `mega2:local`、启动依赖，按顺序完成 `mega2-data-migrate`、`mega2-private-init` 和 `mega2-private-check`。仅空库使用普通 `mega2-snowflake-cutover`。已有库先停写、核对备份、按 [Redis AOF](../docs/deployment.zh.md#redis-aof) 转换旧 RDB 并审计历史上界，显式恢复成功后再启动应用。Redis 重启后同样需要显式恢复。

常用地址：
- mega2 HTTP：`http://127.0.0.1:9000/`（OpenAPI：`http://127.0.0.1:9000/api/openapi.json`）
- mega2 SSH（仅 upload-pack）：`ssh://git@127.0.0.1:2222/`
- Postgres：`127.0.0.1:25432`，Redis：`127.0.0.1:26379`
- RustFS API / Console：`127.0.0.1:29000` / `127.0.0.1:29001`

### 3. 常用变体与清理

在基础命令后追加 `-f docker/docker-compose-storage-only.auth-none.yml` 仅切换初始化器的配置来源。仅隔离本机可用，先停应用，重新交付和读检后再以 `--no-deps --force-recreate` 重建应用。恢复时去掉第二个文件并重复上述步骤。用 `-f docker/docker-compose-storage-only.views.yml` 时先准备 `mega2_hp25_views`，割接和应用均使用此覆盖文件及 Redis 逻辑库 1。使用本地文件系统后端时各步均添加 `--env-file config/compose.env.storage-only.local`。令牌轮换及失败恢复见 [trunk 指南第 8 节](../docs/deploy-trunk.md)。

使用 `export MEGA2_PRIVATE_REVISION=rev02`（示例）及 `export MEGA2_PUSH_TOKEN_FILE=/absolute/path/to/token`。把版本和源路径保存在受保护的部署环境文件中，每个新 shell 都重新导出，所有 Compose 操作包括 smoke 均使用同一组值。重建前核实当前容器挂载的卷名与预期版本。遗漏版本会回到 `initial`，可能重新启用旧令牌。

```bash
# 启动黑盒冒烟容器（git-smoke / interop-smoke）
docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml \
  --profile smoke up -d --build --wait git-smoke
docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml \
  --profile interop up -d --build --wait interop-smoke

# 停止并清空数据卷
docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml \
  --profile smoke --profile interop down -v
```

---

## 三、`docker-compose.test.yml` 其他 Profile 速查

| 场景 | 命令 | 说明 |
| --- | --- | --- |
| 仅启动数据面（Postgres / Redis / RustFS） | `./scripts/dev-test.sh up-data` | 供宿主机直接 `cargo run` 或跑基础集成测试 |
| 完整 `cargo test --all` 环境（数据面 + `git-cli`） | `./scripts/dev-test.sh up-full` | 自动准备 `/tmp/mega2-git` 并拉起 `--profile git` |
| `mega2 + ScorpioFS` FUSE 联调 | `./scripts/dev-test.sh up-scorpio` | 需同级 `../scorpiofs` 仓库及 Linux rootful Docker + `/dev/fuse`（端口 `127.0.0.1:12725`） |
| 栈级 Git 协议冒烟（`--profile app --profile smoke`） | `docker compose -p mega2-it -f docker/docker-compose.test.yml --profile app --profile smoke up -d --build --wait` | 供 `scripts/git_protocol_smoke.sh` 使用 |

---

## 参考文档

- 本地开发与测试总览：[`../docs/development.md`](../docs/development.md)
- 部署指南（含评估栈与源码栈）：[`../docs/deployment.zh.md`](../docs/deployment.zh.md)
- Trunk / storage-only 运维手册：[`../docs/deploy-trunk.md`](../docs/deploy-trunk.md)
- 测试基础设施与 Compose 服务登记：[`../docs/refactoring/test-infra.md`](../docs/refactoring/test-infra.md)
