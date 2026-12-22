[English](architecture.md) · 中文

# Mega2 架构设计

Mega 是第一代 Monorepo 平台；mega2 是面向 Agent 的第二代引擎，核心能力是 Monorepo 引擎和 Agent Traces 归档。面向 Agent 的推荐实践是配合 [ScorpioFS](https://github.com/gitmono-dev/scorpiofs)（将 Monorepo 挂载为本地文件系统）与 [Libra](https://libra.tools)（Agent 版本控制工作流及终端浏览）。本文描述 mega2 的模块划分、存储分层、写入路径、认证授权与机密管理、协议面挂载、配置与热加载。事实基线是当前 checkout 的源码；代码引用以 `src/...` 内联路径标注。

> **范围：**mega2 独立部署默认采用 `trunk / storage-only` 模式（不含内置 Web UI，终端浏览请使用 Libra 命令 `libra mega2 browser`），同时支持 `review` 模式（`push_policy = "review"`，含 Change List 与 Cedar 授权）以配合开源的 [MegaUI](https://github.com/gitmono-dev/megaui) Web 工作区全栈部署。[使用指南](./user-guide.zh.md)介绍仓库路径、分支、Tag 和推送行为；[部署指南](./deployment.zh.md)介绍安装与运维。本文概述架构并链接到实现参考。

## 1. 总览与依赖流向

mega2 是服务 Agent 工作流的第二代 Mega 引擎；第一代 Mega 项目与本仓库并非同一代码库。mega2 的 Monorepo 服务管理代码树和 Git 协议，Traces 归档服务则通过 scoped Git 引用与专用查询 API 保存和检索 Agent 会话历史与操作轨迹，二者职责清晰分离。mega2 是单 Cargo package（lib `mega2_core` + 二进制；见 [`../Cargo.toml`](../Cargo.toml)），移植并重构了第一代 Mega 的部分功能，不是上游仓库的镜像；两边的模块边界也不完全相同。评估上游改动时，应以本仓库源码和依赖锁文件为依据，再判断是否适用。入口 `src/main.rs` → `cli::parse` → `src/commands/mod.rs` 的子命令注册表。运行期依赖流向是单向的：上层组装下层，下层不反向引用上层。

```
┌────────────────────────────────────────────────────────────┐
│ CLI（src/commands）                                        │
│   service(init/http/ssh/multi) · config · debug · authz-audit │
└───────────────────────────┬────────────────────────────────┘
                            │ 组装（AppContext::new 分阶段引导）
                            ▼
┌────────────────────────────────────────────────────────────┐
│ context::AppContext（组合根，src/context/mod.rs）            │
│   Storage · VaultCore · ConfigHandle · redis ConnectionManager │
│   · SharedEntityStore · shutdown tokens                      │
└───────────────────────────┬────────────────────────────────┘
                            │
              ┌─────────────┴─────────────┐
              ▼                           ▼
┌──────────────────────────┐   ┌────────────────────────────┐
│ server::http_server      │   │ server::ssh_server         │
│ （axum router 装配）       │   │ （storage-only 下只读）      │
└───────────┬──────────────┘   └───────────┬────────────────┘
            ▼                              │
┌──────────────────────────┐               │
│ api routers / contract:: │◄──────────────┘
│ git_protocol（协议处理）   │
└───────────┬──────────────┘
            ▼
┌──────────────────────────┐
│ ceres（业务服务：pack、     │
│ api_service、lfs、oci…）  │
└───────────┬──────────────┘
            ▼
┌────────────────────────────────────────────────────────────┐
│ jupiter storage                                            │
│   ├─ PostgreSQL（sea-orm 元数据，callisto 实体）             │
│   ├─ 对象存储（orbit_api 契约 + orbit 后端：local/S3/GCS）    │
│   └─ Redis（缓存 / 分布式锁）                                │
└────────────────────────────────────────────────────────────┘
```

要点：

- **`AppContext` 是唯一的组合根**（`src/context/mod.rs:41`）。`AppContext::new` 分阶段引导：先 `Config::validate`（fail-closed），再建 DB 连接 → DB-only 的 `VaultCore` 引导 → 解析对象存储 / Redis 的 `vault://` SecretRef → `build_object_storage` → `Storage` → Redis → 通知 worker → `init_monorepo` 与后台任务（push queue reaper、blob path compensator、tombstone 审计）。任一环节失败即整体启动失败。
- **服务层不直接持有配置**：`ConfigHandle`（`src/config/reload.rs`）持有可热加载的快照，`AppContext::config()` 优先读快照（热加载见第 7 节）。
- **只读装配是独立路径**：`authz-audit` 等只读运维命令走 `ReadOnlyContext`（`src/context/mod.rs:516`）——只读 DB 连接（不跑迁移）、按需只读打开 Vault，与生产装配明确隔离。

深入阅读：[`refactoring/integration.md`](./refactoring/integration.md)（进程级集成与 IT 拓扑）、[`refactoring/general.md`](./refactoring/general.md)（重构文档共同约束）。

## 2. 模块职责

| 模块（`src/`） | 职责 |
| --- | --- |
| `commands` | CLI 子命令注册与执行（`service` / `config` / `debug` / `authz-audit`）；全局 flag `--config` / `--profile`（env `MEGA_CONFIG` / `MEGA_PROFILE`）。新增子命令的 how-to 见 [`contributing.zh.md`](./contributing.zh.md) |
| `common` | 错误类型（`MegaError` / `MegaResult`）、工具函数、`canonical_json`、`oci_name` |
| `config` | TOML 配置管线：`loader`（来源解析）、`model`（配置模型）、`validate`（启动校验）、`secret`（SecretRef）、`reload`（热加载）。注意：配置模块在 `src/config/`，**不是** `src/common/config` |
| `context` | 组合根 `AppContext` 与只读装配 `ReadOnlyContext`（见第 1 节） |
| `server` | 服务引导：`http_server`（axum router 装配、CORS/session/trace 中间件）、`ssh_server`、`trace_context` |
| `api` | HTTP handler 与路由：`api_router`（按形态切换的 `/api/v1` 子集）、`lfs_router`、`oci_router`、`preview_router`、`tag_router`、`api_write_auth`（产品写鉴权）、`api_doc`（OpenAPI） |
| `api_model` | 请求/响应 DTO（utoipa schema） |
| `ceres` | 业务服务：`protocol` + `pack`（Git smart 协议与收包）、`api_service`（monorepo 读写核心）、`lfs`、`oci`、`code_edit`、`snapshot`（MST/2）、`github_sync`、`merge_checker` |
| `jupiter` | 存储与服务底座：`storage/`（`*Storage` 包装器）、`service/`（`push_queue_service` 等）、`migration/`（sea-orm-migration）、`redis/` |
| `callisto` | sea-orm 实体，一表一文件；`lib.rs` 做 `pub use crate::callisto::*` 重导出 |
| `orbit_api` + `orbit` | 对象存储契约（trait/config）与后端实现（local / S3 / GCS），经 `orbit::factory::ObjectStorageFactory` 构建 |
| `contract` | 跨层契约：`git_protocol`（smart 协议挂载与认证上下文）、`policy`（Cedar 授权与实体快照）、`vault`（libvault 之上的产品集成层）、`api` |
| `notification` | 通知派发：`NotificationService`、channels（in-app / webhook）、triggers |

模块详细布局与约定（导入分组、错误类型、注释密度）见 [`../AGENTS.md`](../AGENTS.md) 的 Project Layout 与 Code Conventions。

## 3. 存储架构

三类存储各司其职，全部经 `jupiter` 层访问，API/handler 不直接碰 `sea_orm`（[`../AGENTS.md`](../AGENTS.md) 约定）：

1. **元数据：PostgreSQL + sea-orm**（测试可用 SQLite）。表结构实体在 `src/callisto/`（一表一文件），其上每个领域一个 `*Storage` 包装器（`src/jupiter/storage/`，如 `mono_storage`、`git_db_storage`、`lfs_db_storage`、`push_queue_storage`、`vault_storage`），统一由 `Storage`（`src/jupiter/storage/mod.rs`）聚合，共享一个 `BaseStorage` 连接。schema 演进走 `src/jupiter/migration/` 的 sea-orm-migration migrator。
2. **对象内容：可插拔对象存储**。Git 对象与 LFS 对象的二进制内容不入库，由 `build_object_storage`（`src/jupiter/storage/object_storage.rs`）经 orbit 工厂按 `[object_storage].storage_type` 构建后端：local / S3-compatible / GCS。契约类型在 `src/orbit_api/`，实现在 `src/orbit/`。S3 系凭证支持 `vault://` SecretRef（见第 5 节）。LFS 大文件的 FastCDC 分块见 [`refactoring/fastcdc-media.md`](./refactoring/fastcdc-media.md)。Traces 的原始 Git 对象使用独立的 `traces` namespace，不存放在 `git` 或 `agent` 下；key 布局见 [`refactoring/traces.md`](./refactoring/traces.md) 第 3 节。
3. **Redis：缓存与分布式锁，不是队列**。git 对象缓存（`GitObjectCache`）与 `RedLock` 互斥锁在 Redis（`src/jupiter/redis/`）；写入队列是 Postgres 的 `push_queue` 表（见第 4 节），Redis 侧没有 FIFO/持久化队列。连接经 `connection-manager` 共享，`redis.url` 支持 SecretRef。

Traces raw/staging 通过适配器的完整对象条件创建保留先写入内容，两种上传策略遵守同一规则；原始层读回比对决定幂等或内容冲突。固定对象上限、冲突期间的可重试分类、内存范围和各部署后端的资格要求统一见 [Traces 存储合同](./refactoring/traces.md)。这不改变 Git/LFS/Artifact/Media 的上传策略，也不为未使用的 Traces 可变写入接口提供不可变保证。

深入阅读：[`refactoring/orbit.md`](./refactoring/orbit.md)（对象存储契约与后端）、[`refactoring/storage-events.md`](./refactoring/storage-events.md)（存储事件外发）、[`refactoring/fastcdc-media.md`](./refactoring/fastcdc-media.md)。

## 4. 写入路径：MonoWriteQueue

**所有对 `main` 的写入由 MonoWriteQueue 全局序列化**（`src/jupiter/service/push_queue_service.rs`，载体是 Postgres `push_queue` 表 + `PushQueueService`）。Git push、产品 API 写（`create-entry` / `delete-entry` / `move-entry` / `edit/save`）、CL merge、import attach 共用同一个 tip 权威——队列序就是 `main` 的推进序，不存在第二条能绕过它的写路径。序列化带来的直接后果：并发推送按入队序逐个落地，冲突在执行期以「当前 tip」重查而非入队时快照判定。

**review 与 trunk 模式共用同一条队列，区别在于推送入队前是否经过 CL 管线。**在 review 模式下，分支推送先生成 CL（`refs/cl/*`），评审并 merge 后再入队。在 trunk 模式下（默认模式，也是本仓库交付的模式），推送和产品 API 写直接入队以推进 path tip，不创建 CL。切换模式时会执行 fail-closed 启动检查：Cedar 必须为 off、不能有未关闭的 CL、队列必须排空，且必须显式设置 `push_auth`。检查失败会阻止启动，不只是发出警告。完整清单见 [`deploy-trunk.md`](./deploy-trunk.md) 第 1 节。`Config::validate` 和 `AppContext::new` 都会执行检查（`src/context/mod.rs:128`），因此绕过 CLI 启动服务也会受到同样的校验。

深入阅读：[`refactoring/trunk-push.md`](./refactoring/trunk-push.md)（队列设计、单 commit 与多 commit 推送规则、不变式）、[`deploy-trunk.md`](./deploy-trunk.md)（模式切换与运维）。

## 5. 认证、授权与机密

三层边界，互不替代：

- **推送认证（authn）**：`git.push_auth = token | none`。静态 token 常量时间查找，`paths` 前缀按**组件边界**授权（`/project/foo` 不覆盖 `/project/foobar`）。Git receive-pack、LFS 批/锁写、产品 API 写共用该模型；认证身份与 commit author 分离（author 是自声明 provenance，不参与判定）。token 值与完整规则见 [`deploy-trunk.md`](./deploy-trunk.md) 第 2–3 节，本文不复制。
- **授权判定（authz）**：Cedar（`cedar-policy`，schema `src/contract/policy/mega.cedarschema`，策略 `src/contract/policy/mega_policies.cedar`），三档 `off / shadow / enforce`——**只在 review 形态生效**；trunk 要求 `cedar.enforcement = "off"`（启动 fail-closed）。授权快照经 `SharedEntityStore` 在写路径（notify）与读路径（guard/push）之间共享同一实例（`src/context/mod.rs:69`）。规则与操作手册见 [`manual/authz.md`](./manual/authz.md)。
- **机密管理（secrets）**：内嵌 Vault——库来自 crates.io 的 `libvault`（vendored 模块已于 2026-08-21 移除），产品集成层在 `src/contract/vault/`（`VaultCore` / `VaultSecretResolver`）。配置里的机密写作 `vault://` SecretRef（`src/config/secret.rs`），支持对象存储 S3 凭证、`redis.url`、通知 webhook token、storage_events HMAC 等白名单字段；每个字段绑定固定 vault 命名空间，启动期解析失败即启动失败，解析结果不回写配置快照、不出现在错误信息里。`config secret` / `config vault` 子命令是其 CLI 面。

深入阅读：[`refactoring/vault.md`](./refactoring/vault.md)、[`refactoring/contract.md`](./refactoring/contract.md)、[`manual/authz.md`](./manual/authz.md)。

### MST/2 快照访问

`GET /api/v2/snapshots/capabilities` 允许匿名发现。为部署生成独立的高熵随机令牌，将其保存在仅服务账户可读的文件中，通过 `mst2.auth_token = "${file:/run/secrets/mega2_mst2_token}"` 或 `MEGA_MST2__AUTH_TOKEN` 注入。令牌可读取整个部署的快照，仅通过 HTTPS 将其作为 `Authorization: Bearer <token>` 发送。启用 MST/2 的 review 部署必须配置令牌。仅限隔离实验环境的 `storage-only`（trunk）可省略令牌，此时任何可访问服务的客户端均可匿名读取。

在 `cedar.enforcement = "enforce"` 下，网站会话也可用于读取。服务会检查请求的作用域及每个相对路径对应的绝对仓库路径，按最具体的仓库 ACL 判定 `viewRepo`。快照绑定的请求还须携带 resolve 返回的 `X-Mega-Snapshot-Lease`。服务在返回数据和后续分帧传输时重新校验权限与租约。

轮换时先暂停对外服务，替换令牌，将 `mst2.authorization_epoch` 从默认的 `"1"` 改为从未使用过的非空字符串，并重启所有副本。更新客户端凭据，重新 resolve 后再恢复流量。仅变更 epoch 时可热重载，旧租约立即失效。所有副本须使用相同的值。

在 MST/2 发布切换或主备切换时（spec 09 §9），先停止接收新写入，排空队列和在途事务，停止所有旧写入器。为参与纪元检查的新写入器使用独立的数据库角色。撤销旧角色对仓库注册表、引用、队列和发布表的直接及继承写权限，验证旧凭据无法写入。旧版本或关闭发布的进程可能绕过纪元检查，共用写凭据无法完成隔离。

执行不带 `--namespace` 的 `mega2 service advance-writer-epoch --yes`，为现有和未来的命名空间设置全局纪元下限。默认值为当前最大纪元加 1，也可用 `--epoch <N>` 指定更大的值。在所有新副本上将 `mst2.writer_epoch` 设为返回的 `new_epoch`，仅启动启用发布的写入器。参与检查但纪元过旧的写入会返回 `Conflict`、记录 `WriterEpochFenced` 并递增 `mst2_writer_epoch_fenced_total`。已签发的有效只读快照租约不受影响。

## 6. 协议层：挂载点与开关

HTTP router 在 `server::http_server::app`（`src/server/http_server.rs:681`）按形态装配；各协议面的挂载点与开关：

| 协议面 | 挂载点 | 开关 |
| --- | --- | --- |
| Git smart HTTP | `*/info/refs`、`*/git-upload-pack`、`*/git-receive-pack`（catch-all 兜底） | 始终挂载 |
| SSH | `service ssh`（独立端口） | storage-only 下只读（upload-pack）；`git.ssh_receive_pack=false` 为强制项，省略会拒绝启动 |
| Git LFS | `/info/lfs` + `/api/v1/lfs` | 两种形态均挂载；写授权随 `push_auth` |
| 产品 API | `/api/v1/*`（status、file/blob、file/tree、preview 读 + create-entry/delete-entry/move-entry/edit/save 写 + tags） | trunk / storage-only 形态 |
| Git 视图 URL（只读） | `/.filter/<filter_id>.git`、`/.view/<name>.git`、`/.view/<name>@<version>.git`（HTTP 与 SSH upload-pack） | `[views].enabled` 缺省关闭，重启生效；receive-pack 拒绝，视图前缀 LFS 返回 404 |
| 视图 API | `/api/v1/views`（`POST ?wait=true` 注册、`GET ?name=&version=`）、`GET /api/v1/views/{filter_id}`、`GET /api/v1/views/metrics`；请求见[视图运维](./deploy-trunk.md) | `[views].enabled` 缺省关闭，重启生效；只在 trunk / storage-only 挂载，关闭时返回 404 |
| OCI registry | `/v2/` | `[oci].enabled` 且 storage-only；review 形态 fail-closed 不注册 |
| OCI 用户 token API | `/api/v1/user/token`（`list`、`generate`、`{key_id}`） | storage-only 下仅当 `oci.enabled = true`、`oci.accept_user_tokens = true` 且 `[oauth].website_api_base_url` 非空同时成立时挂载并切换 `WebsiteSessionStore`（只开 `oci.enabled` 保持匿名会话且不挂路由；`accept_user_tokens` 不改变 `/v2` 接受 `access_token`；review 形态保留 `/api/v1/user/ssh`） |
| Traces Git 传输 | `/.traces/<target_id>.git`（HTTP / SSH `refs/libra/traces`，支持 upload-pack 与 receive-pack） | `[traces].enabled`，需配置 `server_id` UUID；关闭时根命名空间返回 404 |
| Traces API | `/api/v1/traces/*`（capabilities、targets/resolve、streams、sessions、checkpoints、search） | `[traces].enabled`，只在启用时挂载；运行时 OpenAPI 同步包含 |
| 旧 Agent Capture（已退场） | `/api/v1/agent-capture`（永不挂载） | 表面与运行时已移除，loader 显式拒绝旧配置 |
| MST/2 快照面 | `/api/v2` | nest 静态注册，handler 在 `[mst2].enabled` 为 false 时 fail-closed；`review` 形态启用 `[mst2]` 时必须配置 `[mst2].auth_token`（无 token 实验模式仅保留于 `storage-only`）；切换需重启 |
| Swagger UI / OpenAPI | `/swagger-ui`、`/api/openapi.json` | 始终挂载；文档内容随形态裁剪 |

端口、compose 栈与容器部署参数见 [`deploy-trunk.md`](./deploy-trunk.md)（本地 compose）与仓库根 `Dockerfile`（release 构建，默认 `service http --host 0.0.0.0 -p 8000`）。

深入阅读：[`refactoring/protocol.md`](./refactoring/protocol.md)（receive-pack 分层、pkt-line、认证上下文）、[`refactoring/oci.md`](./refactoring/oci.md)。

## 7. 配置与热加载

配置管线在 `src/config/`（**不是** `src/common/config`）。要点：

- **加载顺序**：`--config` → env `MEGA_CONFIG` → `./config/config.toml` → `$MEGA_BASE_DIR/etc/config.toml` → 生成默认。profile（`--profile` / `MEGA_PROFILE`）是主配置旁的兄弟文件 `config.<profile>.toml`，在 env 覆盖之前合并。
- **覆盖与严格性**：env 覆盖模式 `MEGA_<SECTION>__<KEY>`；未知字段严格拒绝（残留键按错误处理，不静默忽略）。全部配置键的权威清单在带密集注释的样例 [`../config/config.toml`](../config/config.toml) 与 [`refactoring/config.md`](./refactoring/config.md)，本文不复制。
- **校验时机**：`Config::validate` 在 `AppContext::new` 与 `config validate` 两条路径都执行，服务启动与 CLI 校验同一套规则。
- **热加载**：service 命令启动 5s 轮询 watcher（`CONFIG_RELOAD_POLL_INTERVAL`，`src/commands/service/mod.rs:22`），变更经 `ConfigHandle::reload` 处理：白名单字段（`log`、`artifacts_gc`、`buck`、`notification`、`views`，其中 `views.enabled` 与 `views.allow_anonymous_register` 需重启）即时生效并通知订阅者，其余字段记入 `restart_required_fields` 报告（`src/config/reload.rs:120`）。候选配置先过 `validate` 再应用，应用失败可回滚。

深入阅读：[`refactoring/config.md`](./refactoring/config.md)（配置分层、SecretRef、热加载契约）。

## 8. 延伸阅读

- 本套文档：[`quick-start.zh.md`](./quick-start.zh.md) · [`user-guide.zh.md`](./user-guide.zh.md) · [`configuration.zh.md`](./configuration.zh.md) · [`deployment.zh.md`](./deployment.zh.md) · [`contributing.zh.md`](./contributing.zh.md)
- 仓库路径、分支、Tag 与推送行为：[`user-guide.zh.md`](./user-guide.zh.md)；trunk 写入不变式：[`refactoring/trunk-push.md`](./refactoring/trunk-push.md)
- 部署运维：[`deploy-trunk.md`](./deploy-trunk.md)；本地开发与测试：[`development.md`](./development.md)
- 错误目录：[`errors.md`](./errors.md)；计划文档规范：[`plan/README.md`](./plan/README.md)
- 贡献流程与代码约定：[`contributing.zh.md`](./contributing.zh.md)、[`../AGENTS.md`](../AGENTS.md)
