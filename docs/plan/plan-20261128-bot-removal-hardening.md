# 删除 bot 接入面与收紧匿名写入口计划（2026-11-28）

## 文档职责

本文解决两个相互关联的问题。

1. **bot 身份体系没有用，却保留着风险。** mega2 内置的 bot 身份体系包括：`/api/v1/bots*` 路由、`Bearer bot_…` 认证通道、Cedar `Bot` principal 分支、四张 bot 表，以及配套的存储、服务、实体和一个只为它存在的依赖。它没有调用方，也没有创建入口，却保留了两处风险：无鉴权的 installation 写接口，以及一条随 Cedar 状态漂移的凭据通路。
2. **review 形态仍有不需要任何凭据的 HTTP 写入口。** 这些入口让「关闭 bot 接入」只停留在表面：
   - webhook 管理、产品写、tag 写；
   - CL/提交作者归属、`merge-no-auth`、merge-queue；
   - `repo/clone`、artifacts 写；
   - LFS 传输 PUT、无 token 的 MST/2。

目标是删除 bot 及其依赖的接口和内部实现，并把 review 形态的匿名写入口收口到经认证的人类身份（cookie 会话或用户 PAT），以提升安全性、降低复杂度。**前提是 storage-only（trunk + `git.push_auth`）形态和既有 Feishu 认证继续可用。**

本文只规划任务，不宣称实现完成。落地时每个任务都必须先刷新源码锚点，再按任务卡验收。

**模板版本:** `v2.6`。依据当前工作区的 `docs/plan/plan-template.md`，该文件在成稿时尚为未提交修改。若入库版本与之不一致，以入库版本为准，并在修订历史登记。

**任务前缀:** `BRH`。`ADR-BRH`、`DEFER-BRH`、`DEP-BRH`、`FIX-BRH` 同前缀。

**状态索引:** `docs/plan/plan-status.md`。
- 推进卡片时在同一变更中同步该文件。
- 成稿提交只在「计划一览」登记一行（`已排期`）。
- `docs/plan/README.md`「文件列表」暂不登记：该文件带有他人未提交的模板 v2.6 改动，按 GC-12 与用户 `2026-11-29T02:32Z` 明确指令（保留 4 个未提交模板文件原样不触碰）延后至 `DEFER-BRH-12`（由上述 4 文件入库后的下一次 `plan-status.md` 例行同步补登）。
- 证据只写入本文件「实施证据汇总」或各卡 `Current evidence`。

**终止链（按模板「使用规则」，执行前写入正文）:**
- BRH-33 是最后一张版本卡，它的 D 结果由终态仅证据收口卡 BRH-16 登记。
- BRH-16 是纯文档的最终登记提交，适用「终止链末端提交例外」。它推送前只断言前驱卡已为终态；本计划在 `plan-status.md` 中保持 `实施中`，BRH-16 自身为 `in-progress`/`remote-pending`。
- BRH-16 自身的 D 结果（SHA、run ID、观察时的 UTC 时间与状态、结论），以及 BRH-16 的 `done/complete` 与本计划的 `已收口`，由下一次 `plan-status.md` 例行同步补记。补记至迟在推送后的下一工作日观察一次。

### 适用范围

- **删除：**
  - 路由与守卫：`/api/v1/bots*`、`POST /api/v1/cl/{link}/merge-no-auth`、`BotIdentity`、守卫 `Bot` 分支与 `guard_principal` 的 `bot` 参数、`guarded_endpoints.json` 的 `merge-no-auth` 映射、`BOT_TAG`。
  - 内部实现：bot 服务、存储、DTO、实体、entity_ext、bot 专用 Rust 枚举。
  - 依赖与配置：`rsa` 直接依赖、`MEGA_BOT_TOKEN_HMAC_SECRET` 读取。
  - 数据：四张 bot 表与四个 bot 专用 Postgres 类型（前滚 migration）。
- **新增：**
  - 提取器 `WriteActor`：cookie 会话或用户 PAT，否则 401。
  - 提取器 `MaybeWriteActor`：不拒绝；trunk 形态直接返回 `None`，不做任何身份查询。
- **收口为管理员（`WriteActor` + `ensure_admin`）：** `/api/v1/webhooks*`、`POST /api/v1/repo/clone`、`PUT /api/v1/commits/{sha}/binding`。
- **review 形态收口：**
  - 产品写（create/delete/move/save）、tag 写、artifacts 写、merge-queue `add`/`retry` 改为要求认证身份。
  - 产品写作者取自认证身份；禁止跨用户显式复用 CL。
- **review 形态 LFS：**
  - batch 的身份校验改用安全的唯一 owner PAT 查询，同时保留 Basic 与 Bearer 两种方式。
  - 凡由 mega2 自身承载的传输 PUT（`/info/lfs/objects/{oid}` 与 `/api/v1/lfs/objects/{oid}`），一律要求由 batch 签发、与 OID 绑定、有时限的上传授权，与存储后端是否能签名无关。
  - 授权只在 batch 回落到 mega2 自身 URL 时签发；签名 URL 直传存储的路径不受影响。
- **review 形态 MST/2：** `mst2.enabled=true` 时必须配置 `mst2.auth_token`，在启动校验阶段拒绝缺失。
- **回归守卫：** 路由缺席、按效果分类的写操作清单与匿名探测、storage-only 运行时快照。
- **文档：** 由各卡按 ER-06 逐文件登记。

### 非目标

- **storage-only 行为不变**（ADR-BRH-02）：
  - `[[git.push_tokens]]`、`authorize_trunk_api_write`、`push_auth=token|none`、`path/provision`；
  - trunk 下的 artifacts token 校验、LFS 传输、MST/2 实验模式、OCI、storage events、traces。
- **Feishu/website 会话链路不变**（ADR-BRH-03）。
- **Git smart HTTP/SSH 不变**：沿用既有凭据模型。
- **不修改 megaui**（`DEFER-BRH-01`）。
- **以下事项延后：**
  - 不切换到 `cedar.enforcement=enforce`（`DEFER-BRH-02`）；
  - 不禁止 `push_auth=none`（`DEFER-BRH-03`）；
  - 不加 PAT 的 scope 与过期（`DEFER-BRH-04`）；
  - 不删除共享审计枚举中的 bot 值（`DEFER-BRH-05`）；
  - 不改动 `mono-engine-deploy.yml`（`DEFER-BRH-08`）。
- **不删除出站 webhook 投递与 Orion CI HMAC 回调。**
- **不引入任何 bot 或 service account 的替代机制。**

### 成功定义

- **bot 入口消失：**
  - review（`config/config-review.toml`）与 storage-only（`config/config-storage-only.toml`）两种形态的运行时 `/api/openapi.json` 中都没有 `/api/v1/bots` 与 `merge-no-auth`。
  - `Bearer bot_…` 不再产生 bot principal。
- **代码与依赖：**
  - `BotIdentity`、`BotsStorage`、`bot_ops`、`BOT_TAG`、`MEGA_BOT_TOKEN_HMAC_SECRET` 在 `src` 中零命中。
  - `rsa` 不再是直接依赖。
- **数据：** 前滚后四张表和四个类型不存在，共享审计枚举与 `audit_logs` 完整。
- **review 写入口：**
  - 「适用范围」中的每个 review 写入口，对无凭据请求返回 401；管理员接口对非管理员返回 403。
  - 拒绝发生在任何持久化副作用之前。
  - Feishu 投影会话与用户 PAT 均可通过。
- **storage-only 不变：** 运行时「方法 + 路径」与 BRH-01 登记的基线一致；push token 与 `push_auth=none` 写入行为不变；storage-only 下写请求不做会话或 PAT 查询。
- **收口：** 所有卡为 `done`/`complete`，完成判据全部勾选，`plan-status.md` 为 `已收口`。

## 事实基线

> 所有行号和源码锚点必须在开工当天刷新。本节核对于 2026-11-28 07:23 UTC，并于 2026-11-29 01:54 UTC 按 R4–R29 评审补充与刷新锚点：`Cargo.toml` `version = "0.44.0"`（2026-11-29T02:43Z 合并 `origin/main` `9eaa193` 于 `3911bd3` 后起始执行基线刷新为 `v0.44.3`）；外部参照均按模板要求 pin 至具体 revision 与核对日期（2026-11-28，BRH-01 于 2026-11-29T02:37Z 刷新全量 sibling revision）并区分工作区未提交状态：
> - `../megaui`：`0a4648e8621da6f1c8c7de0aa619d17dc5d1b01f`（2026-11-28 基线 pin；工作区仅含无关 `code-image`/`docs/plan/README.md` 未提交改动；2026-11-29 复核 `megaui` HEAD 已推进至 `58e29e334f612e546085ce3d4bd7a1bf2265a72c`，差异仅涉 CI 与契约测试，所引 `apps/web/lib/mega2-session.ts`、`packages/engine/src/services/mega2/cl-backend.ts`、`packages/engine/src/services/mega2/code-backend.ts`、`.github/workflows/docker.yml` 均未改动且无未提交改动，BRH-01 开工按 ER-02 刷新）；
> - `../libra`：`e8088ac80cc7e0d2507dd7a1ae1d64dc4028553f`（工作区仅含无关 `cloud`/`benchmark` 未提交改动；所引 `src/internal/protocol/{lfs_client,mega2_auth,mega2_diag,mega2_entry,mega2_mutate,mega2_tag}.rs` 与 `src/command/mega2_browser/noninteractive.rs` 均无未提交改动）；
> - `../libra-lvc02-main`：`76d2fdecfb1fc2262d172c65f544f87f2f3ff4bb`（工作区干净）；
> - `../mega`：`c26d4093bf16e7e8e7b7e41789c6cd3b54400737`（工作区仅含无关 `orion-scheduler/scripts/register-orion-image.sh` 未提交改动）；
> - `../orion2`：`bf47e308f5b25056ccf6f526793dfc01976f08b6`（工作区干净）。

| 类别 | 当前事实 | 证据 |
|---|---|---|
| 路由聚合 | review 的 `routers()` 合并了 repo、artifacts、webhook、bot 路由与两条 raw axum GET；`storage_only_routers_with()` 挂载 preview 读写、`path/provision`、import-repo、tag、artifacts | `src/api/api_router.rs:16`、`:40-60`（`:43-44`、`:53`、`:56`、`:59`）、`:62-97` |
| 服务装配 | `app()` 装配服务；OpenAPI 由 `OpenApiRouter::with_openapi(ApiDoc::openapi())` 聚合；`/api/v1/lfs` 与 `/info/lfs`（同一组 handler）、MST/2 `/api/v2`、OCI 另行挂载 | `src/server/http_server.rs:819`、`:908-949`、`:952-964`；`src/api/router/lfs_router.rs:116-128` |
| 配置样例 | `config/config.toml` 中 `push_policy` 行被注释（默认 trunk），`push_auth="none"`；`config-review.toml` 为 review；`config-storage-only.toml` 为 trunk + token，且对象存储默认指向 `127.0.0.1:29000`；测试栈的 RustFS 在 `19000` | `config/config.toml:103`、`:351`；`config/config-review.toml:103`；`config/config-storage-only.toml:179`、`:276-290`、`:337`、`:347`；`.env.test.example:12-20`；`docker/docker-compose.test.yml:65` |
| bot 路由与模型 | installation 写接口无鉴权；`ceres::model::bots` 与 `BOT_TAG` 只被 bot 路由使用 | `src/api/router/bot_router.rs:14-17`、`:70-83`、`:85-201`；`src/api/router/mod.rs:3`；`src/api/api_doc.rs:27` |
| 认证提取器 | `BotIdentity`；`OptionalSessionUser`；会话缓存；`login_user_from_mono_access_token` 经 `find_user_by_token` 用 `.one()` 查询，没有屏蔽 SQL 调试输出；`authenticate_traces_access_token` 则 `limit 2`、只认唯一且非空的 owner，并用 `NoSubscriber` 屏蔽含 secret 的调试输出；`LoginUser` 只读 cookie；仓内没有 `OptionalFromRequestParts` 实现 | `src/api/oauth/mod.rs:23`、`:40-43`、`:59`、`:80-108`、`:114-125`、`:128-206`、`:241-255`；`src/jupiter/storage/user_storage.rs:81-105`、`:214-222` |
| Cedar 守卫 | `guard_principal` 带 `bot` 参数；只覆盖 `/cl*`；`off` 下短路 | `src/contract/policy/guard/cedar_guard.rs:15`、`:52-82`、`:334-345`、`:388`、`:395-399`、`:406`、`:554-670`、`:1048-1061` |
| enforcement 测试 | test-only 模块 | `src/contract/policy/guard/mod.rs:2-3`；`http_enforcement.rs:12-21`、`:45`、`:516-532`、`:544-669` |
| 存储/服务/DTO | `rsa` crate 只被 `bots_storage.rs` 使用；`storage_event_transport.rs` 与 `vault/pki.rs` 用的是 `openssl::rsa` | `src/jupiter/storage/bots_storage.rs:7`、`:37`、`:52`、`:214-225`、`:373-390`；`src/jupiter/storage/mod.rs:5`、`:85`、`:126`、`:154`、`:308`、`:356`、`:757-758`；`src/ceres/api_service/mod.rs:40`；`src/ceres/model/mod.rs:2`；`src/jupiter/model/mod.rs:1`；`src/jupiter/tests.rs:34`、`:954`；`Cargo.toml:79`；`src/jupiter/service/storage_event_transport.rs:522`；`src/contract/vault/pki.rs:216` |
| 实体与公开 Rust 面 | `pub use crate::callisto::*` 为公开导出；`mod ceres` 与 `mod jupiter` 为 crate 私有（不经根导出）；prelude 别名；gitmono 内没有其它 crate 依赖 mega2 | `src/lib.rs:10-12`、`:19`；`src/callisto/mod.rs:12-15`；`prelude.rs:7-8`；`entity_ext/mod.rs:1-3`；`sea_orm_active_enums.rs:8`、`:44`、`:118`、`:130`、`:164`、`:286-290` |
| 迁移 | 见本表下方的说明 | `m20260306_121829_create_bots_related_table.rs:10-73`、`:76-117`、`:375-377`；`m20250314_025943_init.rs:17-40`、`:893-895`；`src/jupiter/migration/mod.rs:90`、`:94`、`:293`、`:297`、`:369`、`:1347-1381`；`runner.rs:15`、`:31-50` |
| webhook | 无鉴权；新建默认 active；投递只选 active；没有创建者字段 | `src/api/router/webhook_router.rs:25-29`、`:97`、`:119-129`、`:146`、`:170`；`webhook_storage.rs:104-117`；`mega_webhook.rs:8-19` |
| 产品写 | 唯一 helper `trunk_write_requester` 是同步函数，只收 headers，review 下返回 `Ok(None)`；`tag_router` 也导入它；`move_entry` 调用它两次 | `src/api/router/preview_router.rs:61-67`、`:122-135`、`:208-220`、`:518-528`；`src/api/router/tag_router.rs:13`、`:170`、`:339` |
| 作者归属 | review 下 CL 作者取自请求体；对象在 CL 查找或复用之前就已持久化；`TryReuse(Some(link))` 不校验属主与路径 | `editing.rs:201`、`:213-230`、`:264-272`；`handler.rs:120`、`:124-150`、`:188-196`、`:251`；`src/ceres/model/git.rs:25-31`；`src/ceres/code_edit/on_edit.rs:120-148` |
| binding | 无鉴权 | `src/api/router/commit_router.rs:30`、`:38`、`:52-75`；`commit_binding_storage.rs:49-61` |
| 匿名合并 | | `cl_router.rs:45`、`:801-840`；`guarded_endpoints.json:10`；`cedar_guard.rs:687`、`:839-845`；`tests/integration_git_ssh.rs:2585`、`:2908-2941`；`tests/integration_git_cli.rs:374`、`:440-467`、`:2858`；`merge.rs:13`、`:36-37` |
| merge-queue | | `merge_queue_router.rs:47-59`、`:198-213`、`:108-117`、`:293-298` |
| repo/clone | 无鉴权 | `repo_router.rs:13-43` |
| artifacts 写 | `push_auth` 未设置时放行 | `artifacts_router.rs:55-75`、`:401-408`、`:434-441`、`:468-476` |
| LFS 传输 | batch 写操作需要认证；当存储不能签名时，上传 URL 为 `{host}/info/lfs/objects/{oid}`；PUT 只按「OID 已登记」放行并校验摘要，不校验授权；action 支持 `header` 字段 | `lfs_router.rs:180-184`、`:208-260`、`:587-605`；`src/ceres/lfs/handler.rs:327-369`、`:668-684`、`:999` |
| MST/2 | 静态挂载；`enabled` 且无 `auth_token` 是被校验允许的实验模式；lease 的 resolve/renew/release 会改变状态 | `http_server.rs:959-964`；`src/config/validate.rs:280-303`、`:2650-2662`；`snapshot_router.rs:393-415`、`:1029-1067` |
| storage-only 写鉴权 | | `src/api/api_write_auth.rs:29-51` |
| Feishu/website 会话 | 见本表下方的说明 | `website_session_store.rs:58-95`；`model.rs` `into_login_user`、测试 `:77`；megaui `apps/web/lib/mega2-session.ts:104-122` |
| 管理员判定 | | `group_permission.rs:9-12` |
| 外部调用方 | megaui 只调用 CL 的读与 merge/close/reopen/comment/update-branch；orion2 不调用 artifacts 写与 `repo/clone`；libra 与 libra-lvc02-main 以 `Bearer <LIBRA_MEGA2_TOKEN>` 调用 create/delete/move-entry 与 tag 写（`POST /api/v1/tags`、`DELETE /api/v1/tags/{name}`），其 LFS 上传客户端（`lfs_client.rs:483-514`）原样透传 action `header` 并以 `reqwest::Body::wrap_stream` 分块上传（HTTP/1.1 走 `Transfer-Encoding: chunked`、无 `Content-Length`） | `../megaui@0a4648e` `packages/engine/src/services/mega2/cl-backend.ts`、`packages/engine/src/services/mega2/code-backend.ts`；`../libra@e8088ac` `src/internal/protocol/lfs_client.rs:483-515`、`mega2_entry.rs:33`、`:170-184`、`mega2_mutate.rs:1-40`、`mega2_tag.rs:9`、`:14`、`mega2_diag.rs:63`、`:76`、`mega2_auth.rs:20-27`、`src/command/mega2_browser/noninteractive.rs:86`、`:469`；`../libra-lvc02-main@76d2fde` 同路径（核对日期 2026-11-28，所引文件均无未提交改动） |
| CI | 见本表下方的说明 | `.github/workflows/repository-gates.yml:3-19`；`mono-engine-deploy.yml:3-13`、`:30`、`:52-73`；`docker.yml:3-7`、`:19`、`:37`、`:122`；megaui `.github/workflows/docker.yml:5`、`:19`、`:37` |
| 既有实践 | 既有计划把 `mono-engine-deploy` 的 main 推送 run 当作 D 证据登记 | `docs/plan/plan-status.md` 中 plan-20261015 行（FIX19「main Harbor … 实证成功」） |
| 承诺匿名的契约文档 | | `directory-entry-api.md:370`、`:387`；`integration.md:478`；`contract.md:263` |
| 现行文档引用 | | `authz.md`、`authz.en.md`；`website-auth.md`；`contract.md:191`（DEFER-UN-01）；`libra.md:31`；`augmentcode.md`；`trunk-push.md:220`、`:1043-1044`、`:1111`、`:1705`；`docs/gap/README.md`、`delta.md`；`docs/errors.md:160`、`docs/errors.en.md:160`（行末提及 `POST /api/v1/repo/clone`）；MST/2 运维说明：`docs/architecture.md:126`、`docs/architecture.zh.md:125` |
| 测试 target | `integration_api_write_trunk` 目前没有 website 桩，也没有 PAT 播种 | `tests/integration_git_ssh.rs`、`tests/integration_git_cli.rs`、`tests/integration_api_write_trunk.rs`（review 用例：`:159-161`、`:1643-1665`、`:2304-2323`、`:2606-2620`） |
| LFS 文档承诺 | protocol 指南写明传输 PUT 不逐请求鉴权 | `docs/refactoring/protocol.md:1492`、`:1497-1498` |
| MST/2 配置注释 | `auth_token` 未设时为实验模式 | `src/config/model.rs:1200-1204` |
| MST/2 既有测试 | 断言 enabled 且无 token 有效 | `src/config/validate.rs:2626`、`:2656-2659` |
| trunk ⇔ push_auth | 校验双向绑定 | `src/config/validate.rs:788-797` |
| LFS 测试与 smoke | review 下真实 git-lfs 往返；storage-only 专用 smoke | `tests/integration_git_lfs.rs`；`scripts/git_protocol_smoke.sh:224-229`；`scripts/git_protocol_smoke_storage_only.sh:451-458`、`:605-606` |
| MST/2 raw 路由 | 不在 OpenAPI 中 | `src/api/router/snapshot_router.rs:41-46` |
| 工作区 | `.env.test` 存在 | 2026-11-28 |

迁移说明：
- `m20260306_121829` 创建三类对象：bot 专用类型；共享审计枚举（`actor_type_enum` 含 `bot`，`target_type_enum` 含 `bot`、`bot_installation`）；表。它的 `down` 是 no-op。
- 由于 init 迁移和 bot 迁移的 `down` 都是 no-op、`up` 又会无条件 `CREATE TYPE`，在已迁移的库上执行 `Migrator::refresh` 本来就会失败。这是既有事实，不由本计划引入。
- 每个迁移在独立事务中执行。

Feishu/website 会话说明：
- mega2 把 cookie 转发给 website 的 `GET /api/auth/get-session`。
- `into_login_user` 只看 `name`、`email`、`banned`。
- megaui 把 Feishu 用户投影为 `name=fs_<id>`，并附带 `displayName`。

CI 说明：
- `repository-gates/linux`：`push main`，无路径过滤。
- `mono-engine-deploy/build-and-push`：`push main`，带 `paths` 过滤，执行 `docker buildx --push`（Harbor）。
- `docker.yml`：在 `v*` tag 上运行 `release-gate`/`build`/`docker`。
- megaui `docker.yml` 有同名 job。

### 当前缺口

| ID | 缺口 | 影响 | 证据 | 计划动作 |
|---|---|---|---|---|
| GAP-01 | bot installation 写接口无鉴权 | 任意写入 | `bot_router.rs:85-201` | BRH-02 |
| GAP-02 | `Bearer bot_…` 通道随 Cedar 状态漂移 | 授权不稳定 | `cedar_guard.rs:334-345` | BRH-02 |
| GAP-03 | bot 内部实现、依赖、表无使用者 | 复杂度高，需额外管理密钥 | `bots_storage.rs:52` | BRH-03、BRH-04、BRH-17、BRH-11 |
| GAP-04 | webhook 管理无鉴权，存量来源不明 | 可窃取 CL 事件 | `webhook_router.rs:97`、`:119-129` | BRH-28、BRH-05、BRH-19 |
| GAP-05 | 没有统一的 review 写身份，PAT 查询会打印 secret | 收口无从实施；凭据可能泄露 | `oauth/mod.rs:114-125`；`user_storage.rs:214-222` | BRH-18、BRH-22 |
| GAP-06 | review 产品写无鉴权 | 匿名写代码 | `preview_router.rs:518-528` | BRH-06 |
| GAP-07 | review tag 写无鉴权 | 匿名建删 tag | `tag_router.rs:170`、`:339` | BRH-14 |
| GAP-08 | 作者取自请求体；显式 link 可复用他人 CL | 冒充作者、篡改他人 CL | `editing.rs:201`；`on_edit.rs:141-147` | BRH-07、BRH-24、BRH-26 |
| GAP-09 | binding 接口无鉴权 | 篡改提交归属 | `commit_router.rs:52-75` | BRH-15 |
| GAP-10 | `merge-no-auth` 允许匿名调用 | 匿名合并 | `cl_router.rs:809-840` | BRH-08 |
| GAP-11 | merge-queue 接受匿名 | 匿名入队，而入队即合并 | `merge_queue_router.rs:54-59` | BRH-09 |
| GAP-12 | `repo/clone` 无鉴权 | 匿名触发外部导入 | `repo_router.rs:13-43` | BRH-12 |
| GAP-13 | review artifacts 写无鉴权 | 匿名上传与提交 | `artifacts_router.rs:65-67` | BRH-13 |
| GAP-14 | review LFS 传输 PUT 无上传授权；LFS 认证的 PAT 查询不安全 | 可为已登记的 OID 写入字节；PAT 可能入日志 | `lfs_router.rs:192-216`、`:587-605`；`handler.rs:668-684` | BRH-20、BRH-23、`REL-BRH-01`（BRH-25、BRH-30、BRH-32、BRH-29、BRH-31 → BRH-34） |
| GAP-15 | review 允许 MST/2 不配 token | 匿名修改 lease | `validate.rs:2656-2659`；`snapshot_router.rs:1029-1067` | BRH-21 |
| GAP-16 | 没有回归守卫 | 被删入口可能回归 | `src/api/router/mod.rs:48-91` | BRH-10、BRH-33 |
| GAP-17 | 生产数据、调用方与备份现状未知 | 删除前需要判定 | 无 | BRH-01、BRH-28 |

## 与其它计划的关系

| 计划/文档 | 关系 | 本计划处理 |
|---|---|---|
| `plan-long.md` | SB-02；PT-03（LFS） | BRH-16 在 SB-02 登记备注；BRH-20 不改变 PT-03 的范围 |
| `plan-20260919.md` | 缺席断言的写法 | BRH-10 复用 |
| `plan-20260731.md`、`plan-20260812.md`、`plan-20260827.md`、`plan-20260923.md` | 历史计划 | 不回改 |
| `plan-20261107.md` | storage-only OCI | 不触碰 |
| `contract.md` DEFER-UN-01 | 其中 bot 部分因本计划作废 | BRH-02 标注，并同步 `plan-status.md` 的 DEFER 汇总 |
| libra、libra-lvc02-main | 产品写客户端 | `WriteActor` 接受 PAT，保证这两个客户端指向 review 时可用 |
| `AGENTS.md` / `README.md` | 三门、Libra、双仓同版本发布 | 遵守；D-ME 与放行规则的关系以 DEP-BRH-03 确认 |
| megaui `docs/plan/` | `DEFER-BRH-01` | 登记为 DEP-BRH-02 |

## 评审结论与修订记录

| 维度 | 结论 | 修订动作 |
|---|---|---|
| 合理性 | bot 体系与 review 匿名写口属于同一威胁面 | 一并处理，范围覆盖 review 的全部 HTTP 写入口 |
| 可行性 | 删除顺序为「路由 → 服务 → 实体 → 依赖 → 表」，每步可编译；BRH-06 保留兼容 wrapper，由 BRH-14 删除 | BRH-01 与 BRH-28 作为 go/no-go 门 |
| 任务卡粒度 | 每条 AC 只含一个独立谓词；超限的卡已拆分 | 见粒度审计表 |
| 依赖与顺序 | 全串行（G-10 ①） | 见「实施顺序」 |
| 完整性 | 测试、文档、恢复模式、D 项齐全 | 见各卡 |
| 安全性 | fail-closed，拒绝先于持久化；PAT 查询屏蔽 secret；storage-only 不做身份查询 | ADR-BRH-03、ADR-BRH-06 |
| 功能正确性 | storage-only 分支不变 | ADR-BRH-02 |
| 接口兼容 | 删除公开面、破坏性 schema 变更、匿名请求改为拒绝，都取 minor | ADR-BRH-04 |
| 数据流与控制流 | 迁移单事务；删除前需要运维确认备份或数据处置 | BRH-28、BRH-11 |
| 性能与容量 | 每请求至多一次会话查询 | BRH-22 |
| 可靠性与容错 | 会话失败且没有 PAT 时返回 401 | BRH-18 |
| 可维护性 | 删除约 1180 行代码和一个依赖 | Phase 1 |

### 修订历史

| 时间 | 触发 | 变更内容 | 原卡 → 新卡 | 受影响的引用 |
|---|---|---|---|---|
| 2026-11-28 04:53:43 UTC | 成稿 | 初稿 | N/A → BRH-01..BRH-10 | 全文 |
| 2026-11-28 06:20:00 UTC | review R1 | 拆出迁移卡；新增 repo/clone 与 artifacts 卡 | BRH-04 → BRH-04、BRH-11；新增 BRH-12、BRH-13 | 计划级各表 |
| 2026-11-28 06:47:02 UTC | review R2 | 新增 `WriteActor`、webhook 复盘点与终态卡；拆出 `rsa`、tag 写、binding | BRH-03 → BRH-03、BRH-17；BRH-06 → BRH-06、BRH-14；BRH-07 → BRH-07、BRH-15；新增 BRH-16、BRH-18、BRH-19 | 计划级各表 |
| 2026-11-28 07:23:44 UTC | review R3 | 见下方 R3 修订说明 | BRH-18 → BRH-18、BRH-22；新增 BRH-20、BRH-21 | 实施顺序、依赖、粒度审计、测试矩阵、追溯、里程碑、风险、故障恢复 |
| 2026-11-28 09:35:00 UTC | review R4 | LFS 拆为 batch 身份（BRH-20）与上传授权（新增 BRH-23，覆盖两个别名、与后端无关）；BRH-06 wrapper 保持原语义；BRH-07 在服务层加锁校验；BRH-11 schema 限定、旧实例确认、备份刷新；BRH-21 修正 CLI 校验并替换既有测试；BRH-10 纳入 MST/2 raw 路由与 smoke；新增 DEP-BRH-04（弃用公告与窗口）、ADR-BRH-08；DEP-BRH-03 改为要求控制生效或规则修订；BRH-16 状态改为 `实施中`/`remote-pending`；计数修正 | BRH-20 → BRH-20、BRH-23 | 实施顺序、依赖、粒度审计、追溯、里程碑、风险 |
| 2026-11-28 10:10:00 UTC | review R5 | BRH-03 改为 minor 并受 DEP-BRH-04 约束；新增 DEP-BRH-05（BRH-11 运维前提）；BRH-06/07 AC 计数修正；BRH-17 同步 AGENTS.md；BRH-18 复用既有安全查询；新增 DEFER-BRH-09；修订历史按时间排序 | 无拆分 | 依赖登记表、粒度审计表、ADR-BRH-04、里程碑 |
| 2026-11-28 10:30:00 UTC | review R6 | 采纳 Claude P2：BRH-18 不改名、直接复用安全查询；BRH-23 判定与 `enforce_lfs_access` 一致；增加授权 header 不入日志用例；补充 Deliverables、ER-06 默认与 S 口径 | 无拆分 | 字段默认 |
| 2026-11-28 11:10:00 UTC | review R7（Claude FAIL） | BRH-07 拆出 BRH-24（显式复用校验）；BRH-23 拆出 BRH-25（PUT 校验），原「非计数用例」全部改为计数并标注 `(new)`；BRH-03 类型改为 removal；BRH-10、BRH-02 的 AC 措辞拆分；BRH-11 VER 拆分；BRH-18 写集收窄；BRH-21 文档改为 architecture 成对文档；GC-02 与 ADR-BRH-02 的分叉判定统一；Out of scope 状态默认；DEP-BRH-03 加超时；锚点刷新 | BRH-07 → BRH-07、BRH-24；BRH-23 → BRH-23、BRH-25 | 实施顺序、粒度审计、追溯、里程碑、风险、故障恢复、ADR-BRH-04 |
| 2026-11-28 13:25:00 UTC | review R8（Codex FAIL + Claude FAIL） | BRH-24 改为锁定复核先于 `put_objects`、补齐 `code_edit/model.rs` 与 `mono_storage.rs` 复用外层事务链路、移除错误 GC 宣称、新增成功复用与 trunk 不变量用例（4 landings/6 prod-files）；BRH-20 扩展至 `enforce_lfs_access` 全量 review LFS 操作并由 S 升 M；BRH-13 补齐 `push_auth=none` `(new)` 用例与 VER；BRH-02 具名 `bots_routes_are_404`；BRH-22/19 补 ER-06 N/A 理由；BRH-23 补 G-09 拆出说明与 PUT 端共享脱敏解析 helper；BRH-03 按 `src/lib.rs:12,19` 私有模块更正为 patch；补齐 libra tag 调用方；校准锚点与计数 | 无拆分 | 事实基线、依赖、ADR-BRH-04/06、粒度审计、追溯、里程碑、故障恢复、风险 |
| 2026-11-28 13:35:00 UTC | review R9（Codex FAIL；Claude 网络中断） | BRH-24 拆出 BRH-26（服务层单事务锁定复核与 `put_objects` 门控），BRH-24 与 BRH-26 各自增加具名 `(new)` 对象存储无写入断言；ADR-BRH-07 PUT 校验归属修正为 BRH-25 | BRH-24 → BRH-24、BRH-26 | 实施顺序、粒度审计、追溯、里程碑、ADR-BRH-04/07、故障恢复、风险 |
| 2026-11-28 13:50:00 UTC | review R10（Codex FAIL + Claude FAIL） | BRH-10 补齐 `--features fastcdc` 定向 VER 与 media 分类/匿名 401 AC（8/8、8/8），并同步刷新 `integration.md:55`；BRH-26 固定锁冲突映射为 HTTP 409 并补具名 `(new)` `reuse_lock_rejection_maps_to_409`、单谓词化 AC、补 `create-entry` 缺父目录路径用例与行锁性能预算及 UN-16 基线备注；GC-02 纳入 BRH-24/26 分叉点；BRH-24 明确仅 `save_edit` 复用公开路径函数；BRH-01/19 拆分含「并」复选框使计数 1:1；BRH-03 补传递满足 G-11 说明；BRH-12 明确 `HTTPS_PROXY` 注入方式；BRH-25 明确读体前 `Content-Length` 与流式超限校验 | 无拆分 | GC-02、粒度审计、追溯 |
| 2026-11-28 14:08:00 UTC | review R11（Codex FAIL + Claude FAIL） | BRH-26 明确沿用 `ApiHandler` `GitError` 边界的 `[code:409]` 编码错误约定（不改 trait/`preview_router`，经真实 HTTP 端点验证 409 与前缀剥离）、新增 `mono_service::save_blobs_with_txn`、`SET LOCAL lock_timeout = '5s'`、并补 `directory-entry-api.md`/`errors*.md`；BRH-24 补 `handler.rs:34-52` 回落语义及错误契约文档；BRH-23 增 128 MiB 回落上传上限（minor，AC 7/8，登记 `protocol.md`）且 BRH-25 改为 64 KiB 分块流式落盘 + `ReaderStream`（O(1) 内存）；BRH-21 补 `src/config/reload.rs` 测试夹具；BRH-01 收窄源码后缀并锚定前导 `/` 实测通过四类 allowlist；GC-02 纳入 BRH-07；BRH-14 清理 `directory-entry-api.md` 全部旧引用；BRH-02/11 对齐 `delta.md`；登记 `DEFER-BRH-10` | 无拆分 | GC-02、ADR-BRH-04、粒度审计、追溯、里程碑、性能、文档收口、DEFER |
| 2026-11-28 14:18:00 UTC | review R12（Codex FAIL + Claude FAIL） | 从 BRH-25 拆出 BRH-27（review LFS PUT 有界流式上传：64 KiB 落盘至 `{base_dir}/tmp/lfs-upload` + `put_stream_bounded` 8 MiB 分片 + `MockObjectStorage` 适配，内存预算校准为 O(1) ≤ 16 MiB/req 并增 9 MiB 测量用例，避免 G-01 混杂重构与隐藏谓词）；BRH-23 拆分 AC7 为 422 与不写授权键（8/8），BRH-01 补生产 `storage_type` 与 `lfs_objects > 128 MiB` 兼容证据（20/20、8/20），并同步 ADR-BRH-04/08；BRH-24 补缺失 CL 返回 404（8/8）；BRH-26 补 `lock_timeout`→503、具名测试钩子与 `api.rs:103` 锚点 | BRH-25 → BRH-25、BRH-27 | 实施顺序、依赖、ADR-BRH-04/08、粒度审计、追溯、里程碑、性能、风险 |
| 2026-11-28 14:30:00 UTC | review R13（Codex FAIL + Claude FAIL） | 撤销偏离权限收口的 LFS 流式重写卡 BRH-27 并登记为 `DEFER-BRH-11`（编号不复用）；BRH-23 将回落体积硬上限调整为 64 MiB 且在 `lfs_get_meta`/`new_lfs_object` 前结合 `signed_url` 校验（零孤儿元数据行），BRH-25 保留既有 `handler::lfs_upload_object` 全量语义与多后端兼容并如实将含 `SinglePut` 二次缓冲的峰值内存预算标注为 `2 × 64 MiB = 128 MiB`；将 BRH-01 拆分为 BRH-01（代码/基线/审批，9/20）与 BRH-28（生产数据/webhook/MST/2/LFS 兼容窗口与最终 go/no-go，14/20）；BRH-26 补具名 `(new)` `http_reuse_lock_timeout_returns_503` 与 `http_reuse_lock_timeout_keeps_object_rows` 及测试锁超时注入钩子 | BRH-01 → BRH-01、BRH-28；BRH-27 撤销转 DEFER-BRH-11 | 实施顺序、依赖、ADR-BRH-04/08、粒度审计、追溯、里程碑、性能、风险、DEFER |
| 2026-11-28 14:45:00 UTC | review R14（Codex FAIL + Claude FAIL） | 从 BRH-25 拆出 BRH-29（review 回落 LFS 32 MiB 体积与 `Vec::with_capacity` 分配上限，8/8 AC，校验仅针对未存储对象且先于 `new_lfs_object`，补齐缺失/不符 `Content-Length`、流超限、零元数据行与容量断言，最坏含 `BytesMut` 倍增峰值 `≤ 129 MiB`）；BRH-23 回归纯 `patch` 授权签发并把回落 `expires_at` 对齐 3600s、补 trunk 用例（8/8）；BRH-25 专注授权校验并补 trunk PUT 用例（8/8）；ER-04/BRH-25/BRH-29/BRH-10 的 storage-only smoke 显式启用 `MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1` + `local`；GC-02 登记 `lfs_process_batch` `is_review` 分叉；全量同步 DEP-BRH-05/BRH-11/BRH-19 的 `BRH-01→BRH-28` 引用；BRH-26 撤销跨进程不可达的 `#[cfg(test)]` 超时钩子、改用真实生产 5 秒 `lock_timeout` 端到端验证 503；修正 BRH-01 节名与 R13 措辞 | BRH-25 → BRH-25、BRH-29 | GC-02、ER-04、依赖、ADR-BRH-04/07/08、粒度审计、测试矩阵、追溯、里程碑、性能、风险、DEFER |
| 2026-11-28 14:58:00 UTC | review R15（Codex FAIL + Claude FAIL） | 修正 ER-04/BRH-25/BRH-29/BRH-10/测试矩阵的 storage-only LFS smoke（按 `docs/deploy-trunk.md:238-245` 显式传 `MEGA2_HTTP_REPO_URL`、`MEGA2_IT_SEED_TOKEN` 与 `MEGA2_SMOKE_CASE='HTTP LFS push and pull (trunk)'` 并断言 `1 passed, 0 failed`，review smoke 补齐 `MEGA2_HTTP_REPO_URL`）；BRH-29 绑定 `axum::serve` + `hyper 1.11.1` 默认帧上限（HTTP/1.1 `400 KiB` / HTTP/2 `16 KiB`）、增加读体前 `size_hint().lower()` 校验与多块流尾块 panic 停止 poll 探针、改用正确 HTTP 状态码（缺 `Content-Length` 411、不符 400、超限 413 并同步 `errors*.md`）、以 `capacity()/as_ptr()` 不变验证零重分配、明确单块实际峰值 ≈ 64.4 MiB 与多块最坏上界 < 129 MiB 及 G-04 单公开行为口径 | 无拆分 | ER-04、测试矩阵、追溯、性能、文档收口、DEFER |
| 2026-11-28 16:08:00 UTC | review R16（Codex FAIL；Claude 超时中断） | 修正 BRH-29 与性能摘要中 `hyper-1.11.1` 读缓冲事实：`io.rs:20-23` 为 `8192 + 4096 * 100 = 408 KiB`（非 400 KiB），计入 `io.rs:224-242` 与 `bytes_mut.rs:748-758` 的 `BytesMut` 倍增上界 `≤ 2 MiB`，将实际单块峰值与保守多块上界校准为 `≤ 66 MiB/req` 与 `≤ 130 MiB/req`，并在 `review_put_stream_overrun_aborts_413` 中增加真实 loopback `axum::serve` HTTP 413 验证 | 无拆分 | BRH-29、性能、DEFER |
| 2026-11-28 16:35:00 UTC | review R17（Codex FAIL + Claude FAIL） | 将 BRH-29 拆分为 BRH-29（review 回落 batch 32 MiB 体积上限，5/8 AC；显式说明仅对 review 超限分支将 `lfs_object_exists` 与 BRH-23 暴露 `is_fallback` 的 `lfs_upload_url` 前置于 `new_lfs_object`）与 BRH-30（review 回落 PUT 读体长度边界与定长预分配，8/8 单谓词 AC）；按 `hyper-1.11.1/src/proto/h1/decode.rs:151-166` 与 `role.rs:269-308` 移除真实 TCP 413 断言（注：该轮误称无 HTTP/2，已于 R18 更正为 `reqwest` 默认 `http2` 特性经 `hyper_util` `auto::Builder` 激活 h2c），区分真实 loopback HTTP/1.1 验证（411 缺 CL/chunked/CL+TE、400 CL 不符、合法 CL 尾随字节截断）与进程内合成流 413 纵深防御测试；全量修正 ER-04/BRH-25/BRH-29/BRH-30/BRH-10 的 smoke 末行匹配为「末行包含」并同步全部交叉引用（29 张活动卡；M2 为 4 patch + 15 minor + 1 no-release） | BRH-29 → BRH-29、BRH-30 | GAP-14、ADR-BRH-04/07、ER-04、实施顺序、Phase 2、粒度审计、BRH-23/25/29/30/21/10、测试矩阵、追溯、里程碑、风险、性能、文档收口、DEFER |
| 2026-11-28 21:55:00 UTC | review R18（Codex FAIL + Claude FAIL） | 将 BRH-30 拆分为 BRH-30（review 回落 PUT 帧校验 415/411/400、双别名 `RequestDecompressionLayer` 旁路与 `Content-Encoding` 一致性、`h2c` 411 实测，8/8 单谓词 AC，2/8 VER）与 BRH-31（`Vec::with_capacity` 零重分配与进程内 `size_hint`/分块 413 纵深防线，6/8 单谓词 AC，2/8 VER）；按 `Cargo.toml:76`、`reqwest-0.13.5/Cargo.toml:113-118,130-135`、`axum-0.8.9/src/serve/mod.rs:17,391-394`、`hyper-util-0.1.20/src/server/conn/auto/mod.rs:39,297-358,674-686`、`h2-0.4.19/src/proto/streams/recv.rs:188-197,706-714`、`hyper-1.11.1/src/proto/h2/server.rs:36-38` 更正 HTTP/1.1 + `h2c` 双传输事实与 `≤ 2 MiB` 读缓冲覆盖边界并修正尾随字节按后续请求解析表述；按 `plan-template.md:223,417` 将全局 ER-04 双 LFS smoke 门移出 BRH-25/29/30/10 的卡特有 Verification 计数并在全部 7 张 LFS/`http_server.rs` 卡统一附注非计数 ER-04 提醒，同步全量交叉引用（30 张活动卡；M2 为 5 patch + 15 minor + 1 no-release） | BRH-30 → BRH-30、BRH-31 | GAP-14、ADR-BRH-04/07、GC-02、实施顺序、Phase 2、粒度审计、BRH-20/23/25/29/30/31/21/10、测试矩阵、追溯、里程碑、风险、性能、文档收口、DEFER |
| 2026-11-28 22:15:00 UTC | review R19（Codex FAIL + Claude FAIL） | 将 BRH-30 按自然行为轴拆分为 BRH-30（review PUT 旁路 `RequestDecompressionLayer` 与双别名统一 415，4/8 单谓词 AC，2/8 VER）与 BRH-32（review PUT `Content-Length` 411/400 帧校验，拆分为无 CL、chunked、CL+TE、`h2c` 无 CL、CL 不符、尾随字节、411 零写入、400 零写入共 8/8 严格单谓词 AC，2/8 VER）；按 GC-04 为 BRH-29（batch 422）与 BRH-21（review MST/2 缺 token `MegaError::Other`）补齐 `docs/errors.md`/`docs/errors.en.md` 同步与文档收口登记；采纳 Claude 全部 6 条 P2（BRH-29 ER-04 附注补双形态 OpenAPI、BRH-32 精确 `axum/http2` 特性表述与 AC6/VER 一致、BRH-31 `put_single` `BytesMut::new()`+`extend_from_slice` 措辞、BRH-17 allowlist 守卫覆盖内联 `rsa::` 路径、BRH-21 明确 `Config::validate` `validate.rs:122,132` 传入 `push_policy`（注：R19 误写作 `self.git.push_policy`，已于 R20 更正为 `self.monorepo.push_policy`））并同步全量交叉引用（31 张活动卡；M2 为 5 patch + 16 minor + 1 no-release） | BRH-30 → BRH-30、BRH-32 | GAP-14、ADR-BRH-04/07、实施顺序、Phase 2、粒度审计、BRH-17/23/25/29/30/32/31/21、测试矩阵、追溯、里程碑、风险、性能、文档收口、DEFER |
| 2026-11-28 22:25:00 UTC | review R20（Codex FAIL + Claude FAIL） | 修正 BRH-21 字段名为 `self.monorepo.push_policy`（`model.rs:645-658`）并补齐遗漏的 review MST/2 夹具 `validate.rs:2601-2623`（`typed_projection_writer_is_default_off_and_requires_native_publication`）；将 LFS 序列重排为 `BRH-25 → BRH-30 → BRH-32 → BRH-31 → BRH-29 → BRH-21`，确保所有 PUT 防护先落地后再由 BRH-29 同时在 batch（422）与 PUT（`grant.size > 32 MiB` 返回 400 并零写入，7/8 AC，2/2 prod-files）正式发布 32 MiB 硬上限与内存封顶；将 BRH-10 拆分为 BRH-10（OpenAPI 缺席/分类/trunk 快照，5/8 AC）与 BRH-33（3 个 MST/2 + 5 个 `fastcdc` media 写入口逐端点匿名 401，8/8 单端点 AC，无须 waiver）并更新终止链至 `BRH-33 → BRH-16`；采纳全部 P2（BRH-30/32/31 AC 原子化、BRH-25 Out of scope 同步、BRH-31 性能预算仅引 BRH-32），全量 32 张活动卡 | BRH-10 → BRH-10、BRH-33；LFS 重排为 BRH-30→32→31→29 | 终止链、GAP-16、ADR-BRH-04/07/08、实施顺序、Phase 2/3、粒度审计、BRH-25/30/32/31/29/21/10/33/16、测试矩阵、追溯、里程碑、风险、性能 |
| 2026-11-28 22:40:00 UTC | review R21（Codex FAIL + Claude FAIL） | 将 LFS 序列重排为 `BRH-25 → BRH-30 → BRH-32 → BRH-29 → BRH-31 → BRH-21`，确保 BRH-29 先在 batch（422）与 PUT（`grant.size > 32 MiB` 400）锁定 32 MiB 上限后再由 BRH-31 启用 `Vec::with_capacity(grant.size)`（消除大额 `grant.size` 预分配 OOM/abort 窗口）；BRH-29 性能预算按既有 `Vec::new()` 如实口径为 `≤ 98 MiB` / `≤ 162 MiB`，最终 `≤ 66 MiB` / `≤ 130 MiB` 封顶归属 BRH-31；修正 BRH-21 签名与调用为 `validate_mst2_config(&self.mst2, &self.monorepo.push_policy)`（`PushPolicy` `model.rs:634` 非 `Copy`），明确新校验位于 `:297-306` 旁且 `validate.rs:2606` 预置 token；BRH-02 具名列出 `http_enforcement.rs` 废弃的 3 个 bot 测试及 `:45` bot 枚举导入；BRH-29 明确 7 个 `(new)` 用例归属 `lfs_router.rs` `#[cfg(test)]`；测试矩阵单元行补 `--features fastcdc --lib 'server::'` | 无拆分（LFS 重排为 BRH-30→32→29→31） | ADR-BRH-07、实施顺序、Phase 2、粒度审计、BRH-02/25/30/32/29/31/21、测试矩阵、追溯、里程碑、风险、性能、DEFER |
| 2026-11-28 22:55:00 UTC | review R22（Codex FAIL + Claude FAIL） | 明确生产 webhook 停用与按 `mega_webhook.id` 幂等恢复 `active = true` 的补偿流程归属外部运维依赖 `DEP-BRH-01`（补故障恢复矩阵行），使 BRH-28 与 BRH-19 保持纯只读记录与文档 `revert` 一致；BRH-11 写集补入 `m20261124_000100_add_cl_ci_check_columns.rs`（仅 `#[cfg(test)]`，将 `len()-1` 改为按名称 `position()` 定位，不改生产迁移）；BRH-32 改为兼容 `libra`/`libra-lvc02-main`（`lfs_client.rs:483-514`）的 `Transfer-Encoding: chunked`/无 CL 分块上传（有 CL 须等于 `grant.size` 否则 400；无 CL/chunked/`h2c` 按 `grant.size` 有界读取，越界即停返回 413、截断返回 400、精确长度返回 200，移除 411；8/8 原子 AC）；BRH-31 收敛为 `Vec::with_capacity` 零重分配 + `size_hint` 413 预检（4/8 原子 AC、scope `S`、`patch`、`Docs: N/A`）；刷新 BRH-21（`validate.rs:2607`/`:2608-2619`、`model.rs:634-643`）、BRH-29（`lfs_router.rs:610`）行号并在 BRH-02 补齐两处残留 bot 注释改写（`http_enforcement.rs:17-22`、`cedar_guard.rs:1049-1050`） | 无拆分 | 事实基线、ADR-BRH-04/07、DEP-BRH-01、粒度审计、BRH-28/02/11/19/25/30/32/29/31/21、追溯、故障恢复、性能、文档收口、DEFER |
| 2026-11-29 00:50:00 UTC | review R23（Codex FAIL + Claude FAIL） | 经用户对话批准登记白名单 waiver `EX-BRH-01`（`G-03 条目上限（门族型验收）`），将 BRH-11 展开为 19 个原子 schema 谓词（`19/8@EX-BRH-01`），新增「判据规范（非计数正文）」逐条给出 19 条可复制执行的具名测试命令（使用精确类型名 `installation_target_type_enum`/`installation_bot_status_enum` 等），并在既有测试适配与 VER1 补列 `import_repo_alias_rows_canonicalized`（`migration/mod.rs:1345-1382`）；按模板 pin `../megaui@0a4648e`、`../libra@e8088ac`、`../libra-lvc02-main@76d2fde`、`../mega@c26d409`、`../orion2@bf47e30` 精确 revision、核对日期与未提交状态（同步事实基线与 BRH-32）；将 BRH-10 测试名 `merge_no_auth_absent_from_review_openapi` 改为 `anonymous_merge_route_absent_from_review_openapi` 以消除与自身 `merge_no_auth` 零命中守卫冲突；从 DEP-BRH-01 与故障恢复矩阵移除不存在的 `PATCH /api/v1/webhooks/{id}`（仅保留幂等 SQL `UPDATE`）；将 BRH-28 AC7（15/20）与 BRH-19 AC4（6/20）拆分为独立单谓词 | 无拆分（新增 EX-BRH-01） | 事实基线、DEP-BRH-01、waiver 表、粒度审计、BRH-28/11/19/32/10、故障恢复 |
| 2026-11-29 01:05:00 UTC | review R24（Codex FAIL；Claude PASS） | 按 G-08 将 review LFS PUT 鉴权与 32 MiB 有界读体 5 张子卡（BRH-25、BRH-30、BRH-32、BRH-29、BRH-31）编组为不可分割发布家族 `REL-BRH-01` 并新增唯一 `Task type=release` 发布点 `BRH-34`（单次 `minor` 发布，8/12 AC，4/12 VER），5 张子卡改为 `REL-BRH-01 family child`（仅本地提交、`Version increment=N/A`、`Release write set=N/A`、`C/D coverage from=BRH-34`），彻底消除任何无服务端 32 MiB 上限的已发布中间镜像窗口；同步采纳 Claude R24 全部 3 条 P2（记录 2026-11-29 `megaui` HEAD `58e29e3` 复核且不改 2026-11-28 pin、BRH-14 补列 `directory-entry-api.md:370`、BRH-10 `storage_only_route_snapshot` 明确加载 `config/config-storage-only.toml`）；全量 33 张活动卡，M2 变为 4 patch + 13 minor（含 BRH-34）+ 6 N/A | 新增 REL-BRH-01 家族与发布点 BRH-34 | 事实基线、GAP-14、ADR-BRH-04/07/08、实施顺序、发布分组与并发窗口、Phase 2、默认覆盖、粒度审计、BRH-14/25/30/32/29/31/34/21/10、测试矩阵、追溯、里程碑、风险、性能、DEFER |
| 2026-11-29 01:12:00 UTC | review R25（Codex FAIL；Claude PASS） | 修正 BRH-34 VER4 循环时机（A/B 验收先以 `libra log -n 5 --oneline` 校验 5 张 `REL-BRH-01` 子卡连续提交，C⑤ 创建 BRH-34 提交后、C⑥ 推送前再以 `-n 6` 复核第 6 笔提交）及 BRH-34 AC8 推送前状态表述（C⑤ 前登记「C 已过、待推送」与 C 覆盖归属，推送后 `remote-pending` 与 D 绿灯 `done/complete` 按 ADR-BRH-08 由 BRH-21 登记）；同步采纳 Claude R25 其余两条 P2（BRH-29 Description「自本卡发布起」改为「自 `REL-BRH-01` 唯一发布点 BRH-34 发布起」；刷新 BRH-29 与 BRH-31 中 `lfs_router.rs:609` 行号） | 无拆分 | 事实基线、BRH-29、BRH-31、BRH-34 |
| 2026-11-29 01:22:00 UTC | review R26（Codex FAIL；Claude PASS） | 修正 BRH-34 AC8/AC6/AC7 与 ADR-BRH-08 的 C 阶段边界（C 包含 C⑥–⑧ 推送/tag/GitHub Release，C⑤ 提交前仅记「已通过 C①–④ 本地检查、待提交与发布」并维持 `Acceptance=locally-accepted`，不提前宣称「C 已过」或 `remote-pending`；C⑤ 后 VER5 `-n 6` 复核、C⑥–⑧ 证据与 AC6/AC7 勾选、完整 C 覆盖/`remote-pending` 与 D 绿灯 `done/complete` 均由 BRH-21 按 ADR-BRH-08 登记）；采纳 Claude R26 全部 4 条 P2（将 BRH-34 VER4 拆为 VER4 `-n 5` 与 VER5 `-n 6` 共 `5/12` 并同步粒度审计表；将 BRH-25/30/32/29/31/34 的 `Release boundary` 与默认覆盖表对齐模板 `:617` 字面格式 `family child of REL-BRH-01（1/5..5/5）` / `family release point of REL-BRH-01`；补全 `megaui` `packages/engine/src/services/mega2/{cl,code}-backend.ts` 完整路径） | 无拆分 | 事实基线、ADR-BRH-08、默认覆盖、粒度审计、BRH-25/30/32/29/31/34 |
| 2026-11-29 01:33:00 UTC | review R27（Codex FAIL；Claude PASS） | 彻底消除 BRH-34 A/B 验收与 C 阶段循环（`plan-template.md:227-231,287,289,310`）：将全部 C②–⑧ 发布动作与 C⑤ 后 `-n 6` 复核移出 BRH-34 的 `Acceptance criteria`/`Verification` 列表，归入不计数的「ER-04 全局门与 C/D 阶段证据」分段；BRH-34 的 A/B `Acceptance criteria` 收敛为 7 条严格原子、ER-05 之前可独立验证的判据（5 子卡 `locally-accepted`、5 子卡 ER-05 `PASS`、5 笔连续子卡提交、`lfs_router::`/`handler::`/`integration_git_lfs` 三组聚合测试、依据最终合并树 diff 人工撰写的仓外 release note 审阅稿，`AC=7/12`），`Verification` 为 5 条 A/B 核验（`VER=5/12`），并同步粒度审计表；按 G-05 在 BRH-21 正文与 `Current evidence` 显式写入其承接 BRH-34 及 5 张子卡 ADR-BRH-08 发布后 C/D 落账的职责并同步 ADR-BRH-08 | 无拆分 | 事实基线、ADR-BRH-08、粒度审计、BRH-34、BRH-21 |
| 2026-11-29 01:45:00 UTC | review R28（Codex FAIL；Claude PASS） | 修正「运行时 OpenAPI 取证」步骤 5，去除 `/tmp/brh-openapi.json` 落盘，改为纯内存拉取、校验 HTTP 200 与 `paths` 非空并提取脱敏 `METHOD /path` 列表与 SHA-256 至内存变量 `$ROUTES`（满足 `plan-template.md:252` 无落盘 spec 要求），并同步 BRH-02、BRH-08、BRH-13 的内存守卫引用；采纳 Claude R28 全部 3 条 P2（明确 BRH-34 仓外 release note 审阅稿在验证结果段留 C③–④ 占位符并于 C③–④ 后仅追加事实结果再行 C⑧；明确 BRH-25 须先观察 BRH-23 D 全绿再进入 `REL-BRH-01` 不推送窗口及异常中止逆序回退规则；将 BRH-01/28/19/16 的 `libra status` 核验改为「相对开工前基线无写集外新增或修改」） | 无拆分 | 事实基线、ADR-BRH-08、发布分组与并发窗口、运行时 OpenAPI 取证、BRH-01/28/02/19/08/13/34/16 |
| 2026-11-29 01:54:00 UTC | review R29（Codex FAIL；Claude PASS） | 修正 `REL-BRH-01`、BRH-25、BRH-34 与性能摘要中过宽的「任何对外发布镜像 / 首个对外发布点 BRH-34」表述，明确区分既有基线过渡期（早于 `REL-BRH-01` 的独立发布 BRH-02..BRH-23 不修改 `lfs_router.rs:587-621`，沿用 `v0.44.0` 既有基线且不提前宣称具备 32 MiB 上限，并于风险登记如实记账）与 `REL-BRH-01` 覆盖边界（首个包含 LFS PUT 变更的发布点 BRH-34 及之后全部发布同时具备 5 项防护与 GC-10 上界，家族内无未封顶中间发布态）；采纳 Claude R29 全部 3 条 P2（在「运行时 OpenAPI 取证」新增 `curl --noproxy '*' -fsS ... \| jq -e` 响应码纯内存管道核验配方并同步 BRH-05/15/09/12/13；BRH-02 补列 `cedar_guard.rs:327-328` 过时 bot 注释改写；步骤 2/5 增加 `NO_PROXY` 与 `ProxyHandler({})` 绕过本机系统代理） | 无拆分 | 事实基线、发布分组与并发窗口、运行时 OpenAPI 取证、BRH-02/05/15/09/12/13/25/34、风险登记、性能摘要 |
| 2026-11-29 02:53:00 UTC | 执行前用户授权修订（2026-11-29T02:32Z）与 BRH-01 ER-05 R1 修订 | 用户明确批准豁免外部前置 `DEP-BRH-01`、`DEP-BRH-03`、`DEP-BRH-04`、`DEP-BRH-05`，并指示保留工作区 4 个未提交模板 v2.6 文件原样不提交（将 `docs/plan/README.md` 补登正式登记为 `DEFER-BRH-12`）；已于 `2026-11-29T02:43:58Z` 合并 `origin/main`（`9eaa193`，`v0.44.3`）至本地 `main`（提交 `3911bd3`，修复 `oci_router.rs:208` `registry_ping_allowed` 跨提交语义冲突）并恢复 4 文件；同步刷新文档职责、事实基线、Phase 0 进入条件、依赖登记表、BRH-01/28/19/11、实施证据汇总·基线与 DEFER-BRH-12 | 无拆分（外部前置豁免 + DEFER-BRH-12） | 文档职责、事实基线、Phase 0、依赖登记表、BRH-01、BRH-28、BRH-19、BRH-11、实施证据汇总·基线、DEFER-BRH-12 |
| 2026-11-29 06:21:57 UTC | 用户明确授权 `G-12` 整份计划打包发布（`REL-BRH-G12`） | 实测 `repository-gates.yml` 在自托管 runner 上单次耗时约 3 小时且按 `queue: max` 严格串行排队（已积压 5 个远端 run），用户于对话 `2026-11-29T06:21:57Z` 明确批准按 `AGENTS.md`（`:332-342`）既有 `G-12` 机制切换为整份计划打包发布 **`REL-BRH-G12`**：`BRH-02..BRH-10`（含 `REL-BRH-01` 家族子卡与 `BRH-34` 聚合验证检查点）均作为 `plan release child of REL-BRH-G12` 逐卡严格完成 A/B 验收、ER-04 运行时验证、`fmt`/`clippy`、ER-05 独立评审 `PASS` 与各自的签名 + DCO 本地提交，不中间 bump/推送/打 tag；唯一最终版本发布点收敛至 **`BRH-33`**（单次 `minor` bump `0.44.3` → `0.45.0`、最终合并树完整 C 全量 3,290+ 用例与双形态 OpenAPI/双 LFS smoke、推 `main`、等远端 `repository-gates.yml` 绿灯、双仓同名标注 tag `v0.45.0`、Docker 镜像 D 全绿与人工 GitHub Release），终态仅证据收口卡 **`BRH-16`** 负责登记 `BRH-33` 的 D 结果并把全部 32 张前驱卡归位 `done/complete` | 新增 `REL-BRH-G12`（`BRH-33` 唯一最终发布点） | 修订历史、发布分组与并发窗口、ADR-BRH-04/08、默认覆盖、粒度审计表、BRH-01/28/02..BRH-33、里程碑验收与回滚、实施证据汇总、`plan-status.md` |
| 2026-11-30 09:15:00 UTC | `BRH-33` ER-09 合并、`v0.45.0` 发布与 `BRH-16` 终态仅证据收口 | `BRH-33`（`53bd31b`，`0.44.3 → 0.45.0`）本地完整 C 全绿后按 ER-09 合并 `origin/main`（`fc807bf`，`v0.44.7`）于签名合并提交 `daeb8282c3b9b6c48a647af68a9b1a5ad11c65a6`，完成合树复验并推送 `main`、创建并推送 PGP 签名标注 tag `v0.45.0`（`f748558`）与人工 GitHub Release `v0.45.0`；依用户 `2026-11-29T08:38Z` 免等远端 CI 指示与 ER-07 诚实登记 `daeb8282` 远端 D 实测（`2026-11-30T09:13Z`：D-ME `46386141747` `completed/success` `09:11:22Z`、D-RG `46386141740` `pending`、D-DK `46386446016` `completed/failure` `09:02:12Z`，`release-gate` `141737885914` 因 `gitmono-dev/megaui` 缺 `v0.45.0` tag 拒单、`build` `141739054208` `skipped`、`docker` `141739053217` `failure`；`megaui` 属 `DEFER-BRH-01`/`DEP-BRH-03` 豁免范围外）并执行 `BRH-16` 终态仅证据收口（30 张 `REL-BRH-G12` 卡 `BRH-02..15, BRH-17..26, BRH-29..34` 由 `locally-accepted` 推进为 `in-progress`/`remote-pending`，连同 M0 `BRH-01`/`BRH-28` 共 32 张前驱卡统一为 `in-progress`/`remote-pending`，`BRH-16` 按 ER-08 记为 `in-progress`/`remote-pending`，`plan-long.md` SB-02 与 `plan-status.md` `DEFER-BRH-*` 同步） | 无拆分 | 修订历史、`BRH-02..BRH-33`、`BRH-16`、兼容与文档收口、实施证据汇总、完成判据、`plan-status.md`、`plan-long.md` |

R3 修订说明：
- **新增卡：**
  - BRH-20：review LFS 上传授权。
  - BRH-21：review 下 MST/2 必须配置 token。
  - BRH-22：从 BRH-18 拆出 `MaybeWriteActor`，带 trunk 短路。
- **范围：** ADR-BRH-07 改为覆盖 review 的全部 HTTP 写入口。
- **BRH-18：** PAT 查询改用屏蔽 secret 的唯一 owner 查询。
- **BRH-06：** 保留 wrapper，由 BRH-14 删除；既有正向序列改为带认证运行，另加拒绝用例。
- **BRH-07：** 在持久化之前校验复用。
- **BRH-11：** 去掉 refresh 验收，`down` 改为 no-op；BRH-01 增加备份或处置确认。
- **D 与终态：**
  - 新增 DEP-BRH-03，用于确认 D-ME 与双仓放行规则的关系；D-DK 纳入 megaui 的 job。
  - BRH-16 推送前只断言前驱卡。
- **取证与守卫：**
  - 取证环境改为指向测试栈 RustFS 与独立数据库，删去过时的 `mail.password` 步骤。
  - BRH-17 改用 `cargo metadata` 判定。
  - BRH-10 的清单改为取自装配后的 OpenAPI，并附非 OpenAPI 的补充清单。
  - BRH-01 扫描全部 sibling 仓库并登记 revision。
- **计数：** 重新逐谓词计数。

## 已决议设计决策

### ADR-BRH-01: 删除 mega2 内置 bot 体系，不提供替代

- **Status:** Accepted
- **Context:** bot 体系没有创建入口和调用方，installation 写接口无鉴权，`Bot` 也不在 Cedar schema 中。
- **Decision:** 全部删除。删除后，机器调用的途径如下：
  - git/LFS：使用用户 PAT 或 SSH key；
  - storage-only：使用 push token；
  - review 的 REST 写：使用用户 PAT（ADR-BRH-06）。
- **Alternatives considered:**
  - 补齐 `Bot` 实体：与目标相反。
  - 只删路由：复杂度不降。
- **Consequences:** 可以移除 `MEGA_BOT_TOKEN_HMAC_SECRET`。
- **Revisit when:** 出现原生非人类身份的需求。

### ADR-BRH-02: storage-only 行为与路由集合不变

- **Status:** Accepted
- **Context:** storage-only 的写凭据是 push token；`push_auth=none` 是显式匿名模式；`author_username` 是 CLI 标注作者的通道。
- **Decision:**
  - 所有收口只作用于 review 形态：LFS 与 MST/2 以 `push_policy` 判定；artifacts 沿用既有的 `git.push_auth.is_none()`，二者等价（`validate.rs:788-797`）。
  - trunk 分支不变，`MaybeWriteActor` 在 trunk 下不做任何身份查询。
  - BRH-01 登记 storage-only 的运行时基线，后续各卡与之对照。
- **Alternatives considered:** handler 统一加认证，会让 storage-only 写入全部失败，否决。
- **Consequences:** 每个分叉点都有 trunk 用例。
- **Revisit when:** storage-only 引入会话认证。

### ADR-BRH-03: Feishu/website 会话链路不变

- **Status:** Accepted
- **Context:** Feishu 用户被投影为 `name=fs_<id>`，并附带 `displayName`。
- **Decision:**
  - 不修改 `website_session_store.rs` 与 `model.rs`，也不修改既有 `LoginUser`、`OptionalSessionUser`、`AccessTokenUser` 的定义、语义与 cookie 名配置。
  - BRH-02 在 `oauth/mod.rs` 中只删除 `BotIdentity`。BRH-18 与 BRH-22 只做增量修改。
  - Feishu 用例经过真实的 `WebsiteSessionStore` 与桩 website 服务。
- **Alternatives considered:** 为 Feishu 设专用分支，没有必要。
- **Consequences:** 若需改动上述既有定义，须先修订本 ADR。
- **Revisit when:** megaui 改变投影格式。

### ADR-BRH-04: 版本口径

- **Status:** Accepted
- **Context:** ER-08 要求删除公开 surface 或做破坏性变更时使用 minor/major；`mega2_core` 公开了实体；删表之后旧代码无法回退。
- **Decision:**
  - **minor：**
    - 删除公开 HTTP/Rust 面：BRH-02、BRH-04、BRH-08；
    - 破坏性 schema 变更：BRH-11；
    - 匿名请求改为拒绝、新增配置拒绝或新增回落上传上限拒绝：BRH-05、BRH-06、BRH-14、BRH-07、BRH-24、BRH-26、BRH-15、BRH-09、BRH-12、BRH-13、BRH-34（`REL-BRH-01` 家族唯一发布点，聚合 BRH-25/30/32/29/31）、BRH-21。
  - **patch：**
    - 纯内部变更：BRH-03（`src/lib.rs:12`、`:19` 中 `mod ceres` 与 `mod jupiter` 为 crate 私有，非 `mega2_core` 公开根导出）、BRH-17；
    - 增量提取器、安全查询与授权签发：BRH-18、BRH-22、BRH-20、BRH-23；
    - 守卫：BRH-10、BRH-33。
  - **N/A：** BRH-01、BRH-28、BRH-19、BRH-16（审计/终态收口）；BRH-25、BRH-30、BRH-32、BRH-29、BRH-31（`REL-BRH-01` 家族子卡）。
  - **G-12 整份计划打包发布修订（用户 `2026-11-29T06:21:57Z` 明确授权）：** 按 `AGENTS.md:332-342` 增设外层发布组 **`REL-BRH-G12`**。上述各卡的 `minor`/`patch` 定性保留为整份计划版本级别的依据（因包含公开面删除、破坏性 schema 变更与匿名写入口收口，合并后单次递增取 **`minor`**：`0.44.3 → 0.45.0`）；执行期 `BRH-02..BRH-10`（含 `BRH-19`、`REL-BRH-01` 5 张子卡及 `BRH-34` 聚合验证检查点）均作为 `plan release child of REL-BRH-G12` 仅作精确签名 + DCO 本地提交（实际 `Version increment = N/A`），由唯一最终发布点 **`BRH-33`** 独占执行单次 `minor` bump（`v0.45.0`）、完整 C、推送 `main`、双仓同名标注 tag、Docker D 与人工 Release。
  - 兼容窗口：
    - 公开面删除卡（BRH-02、BRH-04、BRH-08）开工前须满足 DEP-BRH-04：维护者已在项目发布渠道发布弃用公告，且公告后已满 14 天。
    - 匿名请求改为拒绝的卡以 BRH-01 的调用方证据作为窗口证据。
    - 回落 LFS 32 MiB 上限（BRH-29）以 BRH-28 登记的生产 review `storage_type` 与 `lfs_objects > 32 MiB` 统计作为兼容窗口证据；若生产使用回落路径且存在超限对象，go/no-go 前须改为可配置上限或迁至 `s3compatible` 签名直传。
- **Alternatives considered:**
  - 统一 patch：违反 ER-08。
  - 更长的 deprecation 期：被删接口本身无鉴权，14 天为暴露与通知之间的折中。
- **Consequences:** 每次 bump 都按「双仓同版本发布」执行。
- **Revisit when:** BRH-01 发现合法调用方。

### ADR-BRH-05: 保留共享审计枚举中的 bot 相关值

- **Status:** Accepted
- **Context:** `actor_type_enum`、`target_type_enum` 被审计、import-repo、push-queue、traces 使用。
- **Decision:** BRH-11 只删除 bot 专用的类型与表。
- **Alternatives considered:** 重建枚举类型，风险高、收益低。
- **Consequences:** 这些值作为历史值保留（`DEFER-BRH-05`）。
- **Revisit when:** 审计表下次做结构迁移时。

### ADR-BRH-06: review 写身份 = cookie 会话或用户 PAT

- **Status:** Accepted
- **Context:** libra 等 CLI 以 Bearer 调用产品写；megaui 已提供 PAT 管理；现有 PAT 查询会把明文打进 SQL 调试输出。
- **Decision:**
  - **`WriteActor`（会拒绝的提取器，BRH-18）：**
    - 先经 `resolve_session_principal` 取会话；
    - 没有会话时，按 `authenticate_traces_access_token` 的方式查询 PAT（`limit 2`、唯一非空 owner、`NoSubscriber`）；
    - 都没有时返回 401。
  - **`MaybeWriteActor(Option<LoginUser>)`（不拒绝，实现 `OptionalFromRequestParts` 所需语义，BRH-22）：**
    - `push_policy=trunk` 时直接返回 `None`，不做任何查询；
    - 否则按同样顺序解析。
  - 只在 review 挂载的接口使用 `WriteActor`；在两种形态都挂载的接口使用 `MaybeWriteActor`，并由 helper 判断。
- **Alternatives considered:**
  - 只认 cookie：会破坏 CLI。
  - 接受 push token：push token 只属于 storage-only。
- **Consequences:** PAT 泄露风险由 `DEFER-BRH-04` 承接。
- **Revisit when:** 引入 PAT scope。

### ADR-BRH-07: 收口边界 = review 形态的全部 HTTP 写入口

- **Status:** Accepted
- **Context:** 除 `/api/v1` 外，review 还暴露 LFS 传输 PUT（能力 URL 只含 OID）和 MST/2（无 token 实验模式）。
- **Decision:**
  - **LFS（BRH-20、BRH-23 及 G-08 不可分割发布家族 `REL-BRH-01`：BRH-25、BRH-30、BRH-32、BRH-29、BRH-31 → 唯一发布点 BRH-34）：**
    - review LFS 的 PAT 查询（`lfs_authenticated_user`，覆盖 batch 读写与 locks）改用 BRH-18 的安全唯一 owner 查询，并向 upload batch 返回用户名（BRH-20）。
    - review 下，batch 回落到 mega2 URL 时为每个 upload action 生成随机授权，以 SHA-256 为键存入 Redis，绑定 `{oid, size, username}`，TTL 3600 秒，超时前可重复使用以支持重试；授权经 action `header` 返回（BRH-23）。
    - review 下 mega2 的两个 PUT 别名一律要求有效授权，与后端是否能签名无关；签名 URL 直传存储的路径不变（BRH-25）。
    - review 回落 PUT 在 `/api/v1/lfs/objects/{oid}` 选择性绕过 `RequestDecompressionLayer`，使双别名在读体前统一拒绝非 `identity` `Content-Encoding`（415）（BRH-30）。
    - review 回落 PUT 校验体长边界：携带 `Content-Length` 时须等于 `grant.size`（否则 400）；缺 `Content-Length`（含 `libra` 的 HTTP/1.1 `Transfer-Encoding: chunked` 与无 CL 的 `h2c`）接受上传并按 `grant.size` 逐块有界读取（越界即停返回 413、截断返回 400、精确长度返回 200）（BRH-32）。
    - 在上述 PUT 有界读取就绪后，同时于 batch（未存储超限对象写元数据与签发授权前返回 422）与 PUT（`grant.size > 32 MiB` 返回 400）启用 32 MiB 单对象硬上限（BRH-29）。
    - 在 `grant.size <= 32 MiB` 已由 BRH-29 强制保证后，review 回落 PUT 改用 `Vec::with_capacity(grant.size)` 零重分配读体并在预分配前增加 `size_hint().lower()` 413 预检，正式兑现 `≤ 66 MiB/req` / `≤ 130 MiB/req` 内存封顶（BRH-31）。
  - **MST/2（BRH-21）：** review 下 `mst2.enabled=true` 必须配置 `auth_token`，在启动校验阶段 fail-closed。
  - **不变：** storage-only 的 LFS 与 MST/2 实验模式；Git smart HTTP/SSH。
- **Alternatives considered:** 把这两项延后，会让「review 匿名写口全部关闭」不成立，否决。
- **Consequences:** git-lfs 客户端会按 LFS 规范携带 action header。
- **Revisit when:** LFS/MST/2 协议修订时。

### ADR-BRH-08: 不可撤回发布的降级指引与中间 D 证据落点

- **Status:** Accepted
- **Context:** G-01 要求 `immutable-release` 卡写明降级指引与兼容窗口；各代码卡的 D 只能在推送后取得。
- **Decision:**
  - 每张 `immutable-release` 卡的兼容窗口按 ADR-BRH-04 执行。
  - 降级指引统一为：调用方改用 cookie 会话或用户 PAT；若需要匿名或机器写入，改用 storage-only 形态；超过 32 MiB 回落上限的 review LFS 对象改用 `s3compatible` 签名 URL 直传；不恢复已删除的接口；发现缺陷时前滚新版本。
  - **中间 D 证据与终态落点（经 `2026-11-29T06:21:57Z` G-12 用户授权收敛）：** M0 审计卡 `BRH-01`（`f8ab9ba`）与 `BRH-28`（`3c3df5f`）已独立推送至 `origin/main`；自 `BRH-02` 起全部实现/删除/迁移/审计/家族检查点卡（`BRH-02..BRH-10`，含内嵌的 `REL-BRH-01` 家族 `BRH-25/30/32/29/31 → BRH-34`）均在 `REL-BRH-G12` 不推送窗口内逐卡完成 A/B 门、ER-04 运行时验证、`fmt`/`clippy`、ER-05 `PASS` 与精确签名 + DCO 本地提交，不中间 bump/推送/打 tag/发 Release；由唯一最终发布点 **`BRH-33`** 在合并最终树上执行单次 `minor` bump（`0.44.3 → 0.45.0`）、完整 C（三门 3,290+ 用例 + doctest + 双 build + 双形态 OpenAPI + 双 LFS smoke）、`push origin main`、等待远端 `repository-gates.yml` 与 `megaui` `ci.yml` 全绿、双仓同名标注 tag `v0.45.0`、核验 `docker.yml`（`release-gate`/`build`/`docker`）全绿并创建人工 GitHub Release；终态仅证据收口卡 **`BRH-16`** 负责登记 `BRH-33`（`v0.45.0`）的 D-RG/D-ME/D-DK 结果，并据此将 `BRH-01..BRH-33` 全部 32 张前驱卡一并归位 `done`/`complete`。
- **Alternatives considered:** 为每张卡单设证据提交。会增加提交且违反「不为本计划专设提交」。
- **Consequences:** 各卡 `Current evidence` 中包含前驱卡的 D 记录。
- **Revisit when:** 计划改为并发发布。

## 全局工程约束

- **GC-01 现状核实前置:** 每卡开工前重新核对。
- **GC-02 单一事实源:**
  - review 写身份只由 `WriteActor`/`MaybeWriteActor` 解析。
  - review/trunk 分叉只放在以下位置：`MaybeWriteActor` 的 trunk 短路、`preview_router.rs` 的唯一 helper、BRH-07 的 review 作者覆盖与 BRH-24 显式复用预检、BRH-26 在 `commit_tree_update` 与 `save_file_edit` 中位于 `put_objects` 之前的服务层显式复用锁定门控、`authorize_artifacts_write`、既有 `enforce_lfs_access`、其旁的 LFS 授权与帧/缓冲上限分支、`http_server.rs` review 装配分支中 `PUT /api/v1/lfs/objects/{oid}` 绕过 `RequestDecompressionLayer`、`lfs_router.rs` 经 `is_review` 参数传递给 `lfs_process_batch` 的回落授权及体积上限分支、MST/2 配置校验。判定统一使用 `push_policy`；`git.push_auth.is_none()` 与之等价（`validate.rs:788-797`），只在既有代码已用它的地方保留。
- **GC-03 Mega 目标项目与 mega2 扩展边界:** 在 `contract.md` 标注差异。
- **GC-04 输出与错误契约:** 使用既有的 401/403 映射；新增文案时同步 `errors.md` 与 `errors.en.md`。
- **GC-05 文档同步:** 成对文档同卡同步。
- **GC-06 测试覆盖:** 迁移附带集成用例。
- **GC-07 安全默认值:** fail-closed；拒绝先于持久化；不新增 fail-open。
- **GC-08 原子性与恢复:** 迁移在单事务内完成并保持幂等；LFS 授权有 TTL。
- **GC-09 并发与资源生命周期:** 使用 `env_lock`/`EnvVarGuard`；测试库与 Redis 键用后清理。
- **GC-10 性能预算:** 会话查询每请求至多一次。
- **GC-11 生产 panic 禁止:** 不新增 panic。
- **GC-12 精确提交:** 使用 `libra add <路径>`；不使用 `git`。

## 执行检查必备需求（强制）

完整继承模板 ER-01..ER-13，以下为本计划的具体化：

1. **ER-01:** 开工前执行 `libra status --short --branch`、确认 `.env.test` 存在、执行 `docker compose -f docker/docker-compose.test.yml up -d --wait` 与 `--profile init run --rm rustfs-init`。成稿时工作区领先 9 个提交，且有 4 个他人修改，须先确认它们的归属。
2. **ER-04:** 改动 `src/api/**`、`src/server/**` 时，附 review 与 storage-only 两种形态的运行时 OpenAPI 证据；改动 `src/contract/policy/**` 时，断言守卫的四种状态；改动 LFS（`lfs_router.rs`、`src/ceres/lfs/**`）或 `src/server/http_server.rs` 时，按 A 表的 Git 协议行运行两个 smoke：
   - review：以 `config-review.toml` + `MEGA_OBJECT_STORAGE__STORAGE_TYPE=local` 启动服务，执行 `MEGA2_HTTP_REPO_URL=http://<user>:<test PAT>@<host>:<port>/<repo>.git MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1 scripts/git_protocol_smoke.sh`（断言输出含 `PASS: HTTP LFS push and clone` 且末行包含 `0 failed`）；
   - storage-only：以 `config-storage-only.toml` + `MEGA_OBJECT_STORAGE__STORAGE_TYPE=local` 启动服务，按 `docs/deploy-trunk.md:238-245` 执行单用例 `MEGA2_HTTP_REPO_URL=$BASE/ MEGA2_IT_SEED_TOKEN=<test push token> MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1 MEGA2_SMOKE_CASE='HTTP LFS push and pull (trunk)' scripts/git_protocol_smoke_storage_only.sh`（断言输出含 `PASS: HTTP LFS push and pull (trunk)` 且末行包含 `1 passed, 0 failed`）；

   改动 `src/config/**` 时，运行 config 校验链。
3. **ER-05:** 每卡 review 结论须为 `PASS`。
4. **ER-07:** `libra commit -s -m`；校验 `gpgsig` 与 `Signed-off-by`。
5. **ER-08:** 按 ADR-BRH-04 与「双仓同版本发布」执行。
6. **ER-11:** 证据中不出现 token、cookie 或生产数据行内容。
7. **ER-13:** 取证使用独立数据库与独立 Redis key 前缀，卡结束时删除。

## 实施顺序

全串行（G-10 ①）：

- `BRH-01 -> BRH-28`
- `BRH-28 -> BRH-02`
- `BRH-02 -> BRH-03`
- `BRH-03 -> BRH-04`
- `BRH-04 -> BRH-17`
- `BRH-17 -> BRH-11`
- `BRH-11 -> BRH-18`
- `BRH-18 -> BRH-22`
- `BRH-22 -> BRH-05`
- `BRH-05 -> BRH-19`
- `BRH-19 -> BRH-06`
- `BRH-06 -> BRH-14`
- `BRH-14 -> BRH-07`
- `BRH-07 -> BRH-24`
- `BRH-24 -> BRH-26`
- `BRH-26 -> BRH-15`
- `BRH-15 -> BRH-08`
- `BRH-08 -> BRH-09`
- `BRH-09 -> BRH-12`
- `BRH-12 -> BRH-13`
- `BRH-13 -> BRH-20`
- `BRH-20 -> BRH-23`
- `BRH-23 -> BRH-25`
- `BRH-25 -> BRH-30`
- `BRH-30 -> BRH-32`
- `BRH-32 -> BRH-29`
- `BRH-29 -> BRH-31`
- `BRH-31 -> BRH-34`
- `BRH-34 -> BRH-21`
- `BRH-21 -> BRH-10`
- `BRH-10 -> BRH-33`
- `BRH-33 -> BRH-16`

### 依赖登记表

| ID | direction | 类型 | 对象 | Owner | 产物与判据 | 证据 | 超时与失败策略 |
|---|---|---|---|---|---|---|---|
| DEP-BRH-01 | incoming（用户于 2026-11-29T02:32Z 批准豁免） | 审批 / 外部运维 | 生产只读计数（含 `lfs_objects > 32 MiB` 统计）、网关日志、生产配置（含 MST/2 与 review `storage_type`）、bot 数据备份或处置确认，以及**由运维执行的生产未核实 active webhook 停用与其补偿恢复**：停用时记录受影响 `mega_webhook.id` 清单与变更单号（不入仓 `target_url`/`secret`），误停用时由运维按已登记 `mega_webhook.id` 幂等恢复 `active = true`（`UPDATE mega_webhook SET active = true WHERE id = <id> AND active = false`，窗口期漏投事件不自动补发；`webhook_router.rs:25-29` 无 PATCH 路由且 POST 重建会改变 `id` 与 `secret`，故仅采用按主键 SQL 幂等恢复） | mega2 运维负责人 | BRH-28 与 BRH-19 所需的审计结论、受影响 `mega_webhook.id` 清单/变更单号与补偿预案确认 | 两卡的 `Current evidence` | 等待上限 5 个工作日，超时后对应卡 `blocked` |
| DEP-BRH-02 | outgoing | 跨计划 | megaui 新计划（DEFER-BRH-01） | megaui 维护者 | 承接计划存在 | 计划路径 | 不阻塞本计划 |
| DEP-BRH-03 | incoming（用户于 2026-11-29T02:32Z 批准豁免） | 审批 / 外部变更 | 在第一次触发 `mono-engine-deploy` 的推送之前，二选一：① 维护者对该 workflow 加入有效控制（如手动审批 environment 或改为 tag 触发），使镜像推送受双仓放行规则约束；② 维护者正式修订 `AGENTS.md` 的放行规则，明确分支部署镜像不属于发布镜像。① 的 workflow 改动由维护者在本计划之外完成，完成后重新推导 D-ME 行 | mega2 维护者 | 控制已生效（workflow 文件或 environment 设置可核对），或规则修订已入库 | BRH-01 `Current evidence`（记录 commit 或设置截图摘要） | 等待上限 10 个工作日；超时或未满足时，BRH-02 及之后所有改动 `src/**`、`Cargo.*`、`config/**` 的卡 `blocked`，并向用户升级 |
| DEP-BRH-04 | incoming（用户于 2026-11-29T02:32Z 批准豁免） | 审批 / 公告 | 弃用公告：在项目发布渠道公告 `/api/v1/bots*`、`merge-no-auth` 与 `mega2_core` 公开再导出的 `callisto` bot 实体/枚举（`src/lib.rs:11`）将被删除，并给出日期 | mega2 维护者 | 公告已发布，且已满 14 天 | BRH-01 `Current evidence`（记录公告位置与 UTC 时间） | 未满足时 BRH-02、BRH-04、BRH-08 `blocked` |
| DEP-BRH-05 | incoming（用户于 2026-11-29T02:32Z 批准豁免） | 审批 / 运维确认 | BRH-11 开工当日：① 全部实例已运行 BRH-03 及之后版本，没有旧代码写入 bot 表；② 刷新 BRH-28 的备份或处置确认 | mega2 运维负责人 | 两项确认均已登记 | BRH-11 `Current evidence` | 等待上限 5 个工作日，超时则 BRH-11 `blocked` |

### 发布分组与并发窗口

> **G-12 用户明确授权变更（`2026-11-29T06:21:57Z`）：** 经用户于对话明确批准，在保留 `REL-BRH-01` 作为 LFS 不可分割验证检查点（`BRH-25/30/32/29/31 → BRH-34`）的前提下，按 `AGENTS.md:332-342` 与 `plan-template.md` `G-12` 增设整份计划外层发布分组 **`REL-BRH-G12`**，以消除自托管 `repository-gates.yml`（~3 小时/run、严格串行队列）24 次排队导致的 ~4–5 天阻塞。全部成员卡仍严格按原顺序执行逐卡 A/B 验收、ER-04 运行时校验、`fmt`/`clippy`、ER-05 独立评审 `PASS` 与各自精确签名 + DCO 本地提交，仅在唯一最终发布点 **`BRH-33`** 做一次 `minor` bump（`0.44.3` → `0.45.0`）、完整 C、推送 `main`、等待远端 `repository-gates.yml` 绿灯、双仓同名标注 tag `v0.45.0`、Docker D 与人工 Release；`BRH-16` 承接终态 D 登记。

| ID | 成员 | 唯一发布点 | 窗口规则 | 失败回滚顺序 | 理由 |
|---|---|---|---|---|---|
| REL-BRH-G12 | BRH-02、BRH-03、BRH-04、BRH-17、BRH-11、BRH-18、BRH-22、BRH-05、BRH-19、BRH-06、BRH-14、BRH-07、BRH-24、BRH-26、BRH-15、BRH-08、BRH-09、BRH-12、BRH-13、BRH-20、BRH-23、BRH-25、BRH-30、BRH-32、BRH-29、BRH-31、BRH-34、BRH-21、BRH-10、BRH-33 | BRH-33（单次 `minor` `v0.45.0`） | 用户 `2026-11-29T06:21:57Z` 显式授权 G-12：除已推送的 M0 审计卡 `BRH-01`（`f8ab9ba`）与 `BRH-28`（`3c3df5f`）外，`BRH-02..BRH-10`（含内嵌的 `REL-BRH-01` 检查点 `BRH-34`）逐卡完成 A/B、ER-04、`fmt`/`clippy`、ER-05 `PASS` 后仅作精确签名 + DCO 本地提交，不中间 bump、不推送 branch/tag、不创建 Release；窗口期禁止插入其它发布切片；至 `BRH-33` 一次性 bump `0.44.3` → `0.45.0`、跑最终合并树完整 C（3,290+ 用例 + doctest + 双构建 + 双形态 OpenAPI + 双 LFS smoke）、推 `main`、等远端 `repository-gates.yml` 绿灯、双仓打 `v0.45.0` tag、核验 `docker.yml` `release-gate`/`build`/`docker` 全绿并创建人工 Release；`BRH-16` 负责登记最终 D 并将全部前驱卡归位 `done/complete` | 推送前按依赖逆序撤回本地提交；推送后依 ER-10 前滚新版本（降级指引见 ADR-BRH-08） | G-12 用户明确授权（`2026-11-29T06:21:57Z`）：远端 `repository-gates.yml` 自托管 runner 单次 ~3h 串行排队，且 `release-gate.mjs` 强制逐版等待两仓最新 `main` 质量门完成；整份计划单次 `v0.45.0` 发布在保持逐卡测试/评审/提交隔离的同时兼顾原子上线与端到端 D-RG/D-ME/D-DK 全绿 |
| REL-BRH-01 | BRH-25、BRH-30、BRH-32、BRH-29、BRH-31 | BRH-34（`REL-BRH-G12` 内嵌 LFS 聚合验证检查点；实际远端发布并入 `BRH-33` `v0.45.0`） | 原 G-08 不可分割家族：5 张子卡逐卡通过 A/B、`fmt`/`clippy` 与 ER-05 `PASS` 后仅本地提交，于 `BRH-34` 完成全部 7 AC / 5 VER 聚合校验（含双 LFS smoke、双形态 OpenAPI 与仓外 release note 草稿审阅），随后继续在 `REL-BRH-G12` 窗口内推进 `BRH-21 → BRH-10 → BRH-33` 统一发布 | 推送前按依赖逆序 `BRH-31 → BRH-29 → BRH-32 → BRH-30 → BRH-25` 撤回本地提交；推送后按 ER-10 前滚新版本 | G-08 不可分割安全与容量边界家族：5 项 review 回落 LFS PUT 防护与 32 MiB 内存上界在 `REL-BRH-G12` 中同样保证原子同时上线，绝不出现中间未封顶发布态 |

- **并发声明:** 全串行（G-10 ①）。
- **发布者:** 本计划的执行 Agent（单一发布者，ER-12）。
- **发布窗口顺序:** 沿「实施顺序」推进；M0 审计卡 `BRH-01` 与 `BRH-28` 已作为 `no-release` 推送 branch；自 `BRH-02` 起至 `BRH-10`（含 `BRH-19` 及内嵌 `REL-BRH-01` 的 `BRH-25 → BRH-30 → BRH-32 → BRH-29 → BRH-31 → BRH-34`）均处于 `REL-BRH-G12` 不推送窗口内仅作精确签名 + DCO 本地提交，于唯一最终发布点 **`BRH-33`** 独占一次 `minor` 发布窗口（`v0.45.0`）；终态仅证据收口卡 **`BRH-16`** 在 `BRH-33` D 绿灯后只推送 branch。同一时刻只允许一张发布卡处于「已 bump 未完成推送」状态。

### Phase 0: 审计与基线

- **目标:** 给出 go/no-go 结论并登记基线。
- **进入条件:** DEP-BRH-01、DEP-BRH-03、DEP-BRH-04 均已获用户于 `2026-11-29T02:32Z` 明确批准豁免。
- **退出条件:** BRH-01 与 BRH-28 完成，最终 go/no-go 结论为 go。

### Phase 1: 删除 bot 体系

- **目标:** 删除公开面、内部实现、依赖与 schema。
- **进入条件:** BRH-28 最终结论为 go。
- **退出条件:** BRH-02、BRH-03、BRH-04、BRH-17、BRH-11 完成。

### Phase 2: 收口 review 匿名写入口

- **目标:** 引入身份提取器，并收口全部 review HTTP 写入口。
- **进入条件:** BRH-11 完成。
- **退出条件:** BRH-18、BRH-22、BRH-05、BRH-19、BRH-06、BRH-14、BRH-07、BRH-24、BRH-26、BRH-15、BRH-08、BRH-09、BRH-12、BRH-13、BRH-20、BRH-23、BRH-25、BRH-30、BRH-32、BRH-29、BRH-31、BRH-34、BRH-21 完成。

### Phase 3: 守卫与收口

- **目标:** 固化守卫，登记终态。
- **进入条件:** BRH-21 完成。
- **退出条件:** BRH-10、BRH-33 完成；BRH-16 推送，其终态按终止链补记。

## 任务卡

#### 字段全局默认与例外

- **Release boundary 默认:** `independent`。
- **Task type 默认:** `implementation`。
- **Migration and rollback 默认:** `N/A`。
- **Security and privacy 默认:** 继承 GC-07、GC-11。
- **Performance budget 默认:** 继承 GC-10。
- 每卡显式写出 `Rollback mode` 与 `C/D coverage from`。
- **Out of scope 状态默认:** 卡内未注明状态的 Out of scope 条目，均为「永久非目标：不属于本计划的删除与收口轴」。
- **Deliverables 默认:** 代码卡为 `Inherited`（即 `N/A`）；audit 与 release 卡在卡内列出。
- **ER-06 同卡文档门:** 每张卡的 `Docs and compatibility impact` 所列文件，均为该卡的强制验收项（不计入 AC 上限），核对结果登记在该卡的 `Current evidence`。
- **规模口径:** BRH-18、BRH-22 新增的提取器只在本 crate 的 HTTP 层内部使用，不对外提供 API 契约，按「无公开接口变化」计为 S。

**D 组项**（执行时重读 workflow）：

| ID | workflow / job | 事件与 ref | 路径过滤 | 适用 | 成功判据 |
|---|---|---|---|---|---|
| D-RG | `repository-gates.yml` / `linux` | `push` `refs/heads/main`，指向本卡提交 | 无 | 所有推送到 main 的卡 | 该提交的 run 成功 |
| D-ME | `mono-engine-deploy.yml` / `build-and-push` | `push` `refs/heads/main` | `src/**`、`config/**`、`Cargo.toml`、`Cargo.lock` 等 | 改动这些路径的卡；以 DEP-BRH-03 的确认为前提 | run 成功 |
| D-DK | mega2 `docker.yml` / `release-gate`、`build`、`docker`；megaui `docker.yml` / 同名 job | `push` `refs/tags/v<本卡版本>`（两仓） | 无 | 实际 bump 的卡 | 两仓上述 job 全部成功 |

**默认覆盖：**

| 任务 | 偏离字段 | 取值 |
|---|---|---|
| BRH-01、BRH-28 | Task type / Release boundary | `audit` / `no-release`（已独立推送，D-RG 终态由 `BRH-33` 覆盖） |
| BRH-19 | Task type / Release boundary | `audit` / `plan release child of REL-BRH-G12`（不单独推送） |
| BRH-02、BRH-03、BRH-04、BRH-08 | Task type | `removal` |
| BRH-11 | Task type | `migration` |
| BRH-02..BRH-23、BRH-21、BRH-10 | Release boundary / Version increment / Release write set | `plan release child of REL-BRH-G12` / `N/A` / `N/A`（随唯一最终发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`） |
| BRH-25、BRH-30、BRH-32、BRH-29、BRH-31 | Release boundary / Version increment / Release write set | `family child of REL-BRH-01（1/5..5/5）; plan release child of REL-BRH-G12` / `N/A` / `N/A`（经 `BRH-34` 聚合检查点，随 `BRH-33` 发布 `v0.45.0`） |
| BRH-34 | Task type / Release boundary / Version increment / Release write set | `release`（内嵌 `REL-BRH-01` 聚合验证检查点） / `family checkpoint of REL-BRH-01; plan release child of REL-BRH-G12` / `N/A` / `N/A` |
| BRH-33 | Release boundary / Version increment / Release write set | `plan release point of REL-BRH-G12` / `minor`（`0.44.3 → 0.45.0`） / `Inherited`（`Cargo.toml` + `Cargo.lock`） |
| BRH-16 | Task type | `release`（终态仅证据收口） |

**规则 waiver（`EX-*`，具名审批）**：

| 例外 ID | 任务（或 `ALL/<作用域>`） | 豁免项 | 理由与补偿措施 | Approver | Review round | 证据 | 有效期 |
|---|---|---|---|---|---|---|---|
| EX-BRH-01 | BRH-11 | G-03 条目上限（门族型验收） | 单事务前滚迁移 `m20261128_000100_drop_bot_tables` 须原子删除 4 张含外键关系的 bot 表与 4 个 bot 专用类型并保留 3 个共享审计类型、审计行、幂等、schema 隔离与回滚保留 4 表（共 19 项原子 schema 谓词；按表拆卡会制造多份碎片迁移并破坏单一原子恢复轴，违反 G-01/G-02）。补偿：卡内「判据规范（非计数正文，EX-BRH-01 门族清单）」逐条枚举全部 19 个门并给出 19 条可复制执行的具名 `cargo test` 命令，任一失败即整卡不达标 | 用户（对话批准，2026-11-29T00:48Z） | R23 | `m20260306_121829_create_bots_related_table.rs:10-73`、`:76-125`；Codex R23 | 本计划内 |

#### 任务卡粒度审计表

| 任务 | type | axis | recovery | complete | self-contained | AC | VER | landing / prod-files | scope | deps | writeset | release | split-from | exception |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| BRH-01 | audit | 代码与基线前置审计 | revert 文档 | yes | yes | 9/20 | 6/20 | 0/0 | S | DEP-BRH-03,DEP-BRH-04 | 序列化于 BRH-28 之前 | no-release | N/A | N/A |
| BRH-28 | audit | 生产现状与兼容窗口审计 | revert 文档 | yes | yes | 15/20 | 4/20 | 0/0 | S | BRH-01,DEP-BRH-01 | 序列化于 BRH-01 | no-release | BRH-01 | N/A |
| BRH-02 | removal | bot 身份入口 | 推送前 revert，推送后前滚 | yes | yes | 7/8 | 5/8 | 4/6 | M | BRH-28,DEP-BRH-04 | 序列化于 BRH-28 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-03 | removal | bot 服务与存储层退场 | 同上 | yes | yes | 4/8 | 4/8 | 4/8 | M | BRH-02 | 序列化于 BRH-02 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-04 | removal | bot 实体与公开 Rust 面退场 | 同上 | yes | yes | 5/8 | 3/8 | 2/11 | M | BRH-03,DEP-BRH-04 | 序列化于 BRH-03 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-17 | implementation | 摘除 rsa 直接依赖 | 同上 | yes | yes | 2/8 | 2/8 | 1/1 | S | BRH-04 | 序列化于 BRH-04 | plan release child of REL-BRH-G12 | BRH-03 | N/A |
| BRH-11 | migration | bot schema 前滚删除 | 前滚修复迁移 | yes | yes | 19/8@EX-BRH-01 | 6/8 | 1/2 | M | BRH-17,DEP-BRH-05 | 序列化于 BRH-17 | plan release child of REL-BRH-G12 | BRH-04 | EX-BRH-01 |
| BRH-18 | implementation | 会拒绝的写身份提取器 | 推送前 revert，推送后前滚 | yes | yes | 8/8 | 2/8 | 1/1 | S | BRH-11 | 序列化于 BRH-11 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-22 | implementation | 形态感知的可选写身份提取器 | 同上 | yes | yes | 7/8 | 2/8 | 1/1 | S | BRH-18 | 序列化于 BRH-18 | plan release child of REL-BRH-G12 | BRH-18 | N/A |
| BRH-05 | implementation | webhook 管理鉴权 | 同上 | yes | yes | 8/8 | 4/8 | 1/1 | M | BRH-22 | 序列化于 BRH-22 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-19 | audit | webhook 上线后复盘点 | revert 文档 | yes | yes | 6/20 | 3/20 | 0/0 | S | BRH-05,DEP-BRH-01 | 序列化于 BRH-05 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-06 | implementation | review 产品写身份 | 推送前 revert，推送后前滚 | yes | yes | 8/8 | 6/8 | 1/1 | M | BRH-19 | 序列化于 BRH-19 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-14 | implementation | review tag 写身份 | 同上 | yes | yes | 6/8 | 4/8 | 1/2 | M | BRH-06 | 序列化于 BRH-06 | plan release child of REL-BRH-G12 | BRH-06 | N/A |
| BRH-07 | implementation | review 产品写作者归属 | 同上 | yes | yes | 4/8 | 2/8 | 1/1 | M | BRH-14 | 序列化于 BRH-14 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-24 | implementation | review 显式复用预检 | 同上 | yes | yes | 8/8 | 2/8 | 1/1 | M | BRH-07 | 序列化于 BRH-07 | plan release child of REL-BRH-G12 | BRH-07 | N/A |
| BRH-26 | implementation | review 显式复用服务层锁校验 | 同上 | yes | yes | 8/8 | 3/8 | 4/6 | M | BRH-24 | 序列化于 BRH-24 | plan release child of REL-BRH-G12 | BRH-24 | N/A |
| BRH-15 | implementation | binding 管理鉴权 | 同上 | yes | yes | 4/8 | 3/8 | 1/1 | M | BRH-26 | 序列化于 BRH-26 | plan release child of REL-BRH-G12 | BRH-07 | N/A |
| BRH-08 | removal | 匿名合并入口 | 同上 | yes | yes | 6/8 | 6/8 | 3/4 | M | BRH-15,DEP-BRH-04 | 序列化于 BRH-15 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-09 | implementation | merge-queue 请求者身份 | 同上 | yes | yes | 4/8 | 3/8 | 1/1 | M | BRH-08 | 序列化于 BRH-08 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-12 | implementation | repo/clone 管理鉴权 | 同上 | yes | yes | 4/8 | 3/8 | 1/1 | M | BRH-09 | 序列化于 BRH-09 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-13 | implementation | review artifacts 写身份 | 同上 | yes | yes | 8/8 | 5/8 | 1/1 | M | BRH-12 | 序列化于 BRH-12 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-20 | implementation | review LFS 身份安全查询 | 同上 | yes | yes | 7/8 | 2/8 | 1/1 | M | BRH-13 | 序列化于 BRH-13 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-23 | implementation | review 回落上传授权签发 | 同上 | yes | yes | 8/8 | 2/8 | 2/2 | M | BRH-20 | 序列化于 BRH-20 | plan release child of REL-BRH-G12 | BRH-20 | N/A |
| BRH-25 | implementation | review 上传授权校验 | 推送前按 REL-BRH-01 逆序 revert，推送后前滚 | yes | yes | 8/8 | 3/8 | 2/2 | M | BRH-23 | 序列化于 BRH-23 | REL-BRH-01/G12 child | BRH-23 | N/A |
| BRH-30 | implementation | review 回落 PUT 解压缩旁路与 415 拒绝 | 推送前按 REL-BRH-01 逆序 revert，推送后前滚 | yes | yes | 4/8 | 2/8 | 2/2 | M | BRH-25 | 序列化于 BRH-25 | REL-BRH-01/G12 child | BRH-29 | N/A |
| BRH-32 | implementation | review 回落 PUT 读体长度边界 | 推送前按 REL-BRH-01 逆序 revert，推送后前滚 | yes | yes | 8/8 | 2/8 | 1/1 | M | BRH-30 | 序列化于 BRH-30 | REL-BRH-01/G12 child | BRH-30 | N/A |
| BRH-29 | implementation | review 回落 32 MiB 硬上限 | 推送前按 REL-BRH-01 逆序 revert，推送后前滚 | yes | yes | 7/8 | 3/8 | 2/2 | M | BRH-32 | 序列化于 BRH-32 | REL-BRH-01/G12 child | BRH-25 | N/A |
| BRH-31 | implementation | review 回落 PUT 定长预分配与预检 | 推送前按 REL-BRH-01 逆序 revert，推送后前滚 | yes | yes | 4/8 | 2/8 | 1/1 | S | BRH-29 | 序列化于 BRH-29 | REL-BRH-01/G12 child | BRH-30 | N/A |
| BRH-34 | release | REL-BRH-01 家族聚合验证检查点 | 推送前 revert，推送后前滚 | yes | yes | 7/12 | 5/12 | 0/0 | S | BRH-31 | 序列化于 BRH-31 | REL-BRH-01 checkpoint / G12 child | N/A | N/A |
| BRH-21 | implementation | review MST/2 token 必填 | 同上 | yes | yes | 5/8 | 4/8 | 1/2 | M | BRH-34 | 序列化于 BRH-34 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-10 | implementation | OpenAPI 缺席分类与 trunk 快照守卫 | 同上 | yes | yes | 5/8 | 6/8 | 1/1 | S | BRH-21 | 序列化于 BRH-21 | plan release child of REL-BRH-G12 | N/A | N/A |
| BRH-33 | implementation | MST/2 与 fastcdc media 匿名 401 守卫 | 同上 | yes | yes | 8/8 | 2/8 | 0/0 | S | BRH-10 | 序列化于 BRH-10 | plan release point of REL-BRH-G12 | BRH-10 | N/A |
| BRH-16 | release | 终态仅证据收口 | revert 文档 | yes | yes | 8/12 | 3/12 | 0/0 | S | BRH-33 | 序列化于 BRH-33 | independent | N/A | N/A |

#### Verification 判定口径

**零命中守卫：**

```bash
if rg -n "<pattern>" <paths>; then
  echo "FAIL: forbidden pattern found"; exit 1
else
  rc=$?
  if [ "$rc" -ne 1 ]; then echo "ERROR: rg failed with exit $rc"; exit "$rc"; fi
  echo "OK: zero hits"
fi
```

**allowlist 守卫：** 命中行必须与卡内固定的 allowlist 逐行相等，命中 diff 记入证据。

**运行时 OpenAPI 取证：**

1. `source .env.test`。按本卡与 profile 建独立库：`createdb -h 127.0.0.1 -p 15432 -U mega2 brh_<card>_<profile>`。
2. 导出环境变量：
   - `MEGA_DATABASE__DB_URL`：指向上一步建立的库；
   - `MEGA_REDIS__URL`：`redis://127.0.0.1:16379`；
   - `MEGA_BASE_DIR`：一个临时目录；
   - `NO_PROXY=127.0.0.1,localhost,::1`（防止本机系统代理拦截回环地址请求）；
   - 对象存储指向测试栈：`MEGA_OBJECT_STORAGE__STORAGE_TYPE=s3compatible`、`MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL=http://127.0.0.1:19000`、`MEGA_OBJECT_STORAGE__S3__BUCKET=mega2`、`MEGA_OBJECT_STORAGE__S3__REGION=us-east-1`、`MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=rustfs`、`MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=rustfs_secret`（测试公开值，证据中脱敏）。
3. 选择 profile：
   - review：`--config config/config-review.toml`；
   - storage-only：`--config config/config-storage-only.toml`，push token 用测试值，经 secret 文件提供。
4. 启动 `cargo run -p mega2 -- --config <file> service http`，记录实际地址 `$BASE`。
5. 纯内存拉取并提取脱敏路由列表与 SHA-256（遵循 `plan-template.md:252`，**不得**将完整 OpenAPI spec 写入磁盘）：

```bash
ROUTES=$(python3 - "$BASE/api/openapi.json" <<'PY'
import hashlib, json, sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(sys.argv[1]) as resp:
    assert resp.status == 200, f"ERROR: openapi http {resp.status}"
    spec = json.load(resp)
paths = spec.get("paths") or {}
assert len(paths) > 0, "ERROR: empty paths"
methods = {"get", "post", "put", "patch", "delete"}
routes = sorted(
    f"{m.upper()} {p}"
    for p, ops in paths.items()
    for m in ops.keys()
    if m in methods
)
payload = ("\n".join(routes) + "\n").encode("utf-8")
print(f"SHA256={hashlib.sha256(payload).hexdigest()}", file=sys.stderr)
sys.stdout.write(payload.decode("utf-8"))
PY
) || exit 1
```

6. profile 断言：在内存中核验 `$ROUTES`，review 必须包含 `POST /api/v1/cl/list`；storage-only 必须包含 `POST /api/v1/path/provision`。不满足即判为配置错误。
7. 卡结束时执行 `dropdb`。

**基线：** BRH-01 把两种 profile 内存提取得到的脱敏路由列表（`$ROUTES`）全文与 SHA-256 写入「实施证据汇总·基线」（不落盘完整 OpenAPI spec）。后续 diff 均在内存中对照该基线（如 `diff -u <(printf '%s\n' "$BASELINE_ROUTES") <(printf '%s\n' "$ROUTES")`）；review 侧的差异只允许出现本计划预期删除的行，并逐行列出。

**响应码声明纯内存核验：** 需断言特定路由 OpenAPI 响应码（如 401/403）的卡，以管道纯内存执行（不落盘 spec，绕过本机代理）：`curl --noproxy '*' -fsS "$BASE/api/openapi.json" | jq -e '.paths["<path>"]["<method>"].responses | has("401")'`（同时校验 403 时追加 `and has("403")`）。

### Task BRH-01: 删除前代码调用方、依赖方、路由基线与审批公告审计

**Task type:** `audit`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`

**Description:** 核对全部外部源码调用方与 Rust 依赖方、登记 DEP-BRH-03 审批控制与 DEP-BRH-04 弃用公告时间、采集 review 与 storage-only 两种 profile 的运行时路由基线，并在 `docs/plan/README.md` 补登本计划（按 2026-11-29T02:32Z 用户授权，因须保持 4 个他人未提交模板 v2.6 文件原样不提交，本卡豁免 `DEP-BRH-03`/`DEP-BRH-04` 并延后 `README.md` 补登）。生产数据、webhook 存量、MST/2 配置与 LFS 体积兼容审计拆出由 BRH-28 承接并给出最终 go/no-go。唯一行为轴：代码与基线前置审计。本卡拆出 BRH-28。

**Out of scope:**
- 生产表计数、备份确认、webhook 存量、30 天网关日志、生产 MST/2 与 LFS 兼容窗口审计及最终 go/no-go：由 BRH-28 承接。
- 代码与配置修改：永久非目标。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 执行基线 | `main` 合并 `origin/main`（`9eaa193`，`v0.44.3`）后基线提交 `3911bd36f4eeadfb908079b6d720adefcc63edc2`（PGP 签名 + DCO，4 个模板 v2.6 文件保持未提交原样） |
| 扫描 sibling 仓库 revision（2026-11-29T02:37Z） | `megaui@c4e1d7b6534ef2cce0e3b8c11a1ad28adb8ce7c1`、`libra@e8088ac80cc7e0d2507dd7a1ae1d64dc4028553f`、`libra-lvc02-main@76d2fdecfb1fc2262d172c65f544f87f2f3ff4bb`、`mega@c26d4093bf16e7e8e7b7e41789c6cd3b54400737`、`orion2@bf47e308f5b25056ccf6f526793dfc01976f08b6`、`deepseek-harness-libra-plugin@02b8398a`、`git-internal@2f85ebd3`、`git@750f5de7`、`libra-backend@1e47c65b`、`libra-skills@ea6ef078`、`libra-testcases@b8ad10bd`、`libvault-rs@8e765572`、`mega2-website@64fcbfea`、`megagent@1a8e0e49`、`monoui@af4455a0`、`qlean@ed507f5b`、`scorpiofs@72c16f6e`、`website@5f7af333` |
| 调用方 allowlist 守卫（2026-11-29T02:37Z） | 全部命中严格落于四类 allowlist：① mega2 `scripts/`（4 文件）与 `tests/`（8 文件）；② `../libra` 与 `../libra-lvc02-main` 协议客户端与测试（各 13 文件）；③ `../mega`（16 文件）；④ `../orion2/scripts/ci/{run-blackbox,run-integration}.sh`。`megaui`/`megagent`/`libra-backend` 等零命中 |
| 外部 Cargo 依赖零命中守卫（2026-11-29T02:37Z） | `rg` 返回退出码 1，`OK: zero hits`（外部依赖 `mega2` 的 crate 数为 0） |
| 外部前提与 README 处置 | 用户于 `2026-11-29T02:32Z` 对话显式批准豁免 `DEP-BRH-03`（Harbor 放行控制）与 `DEP-BRH-04`（14 天弃用公告），并明确指示保持工作区 4 个未提交模板 v2.6 文件（含 `docs/plan/README.md`）原样不提交，故 `docs/plan/README.md` 索引补登延后至该 4 文件入库后补记 |
| 双形态运行时 OpenAPI 基线（纯内存，不落盘 spec，2026-11-29T02:45Z） | `review`（`config/config-review.toml`，109 路由，含 `POST /api/v1/cl/list`，SHA-256 `367a8ee73802ae9dc7cb3d6add1593648ea4b1fa6ebe3ae2a5e946c3dc951c88`）；`storage-only`（`config/config-storage-only.toml`，37 路由，含 `POST /api/v1/path/provision`，SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60`）；临时库均已 `dropdb`，全文见「实施证据汇总·基线」 |
| 提交推送与远端 D 观察（2026-11-29T08:00Z） | 签名 + DCO 提交 `f8ab9bafdc5b93313cac46cc7d8442f75a656205` 已推送至 `origin/main`（ER-05 R3 `VERDICT: PASS`，本地全量 C①③④ 3,290/3,290 + doctest 全绿）；远端 D-ME（`Mono Engine deploy`，因本次推送携带合并提交 `3911bd3` 触发）run `46226666316` 已于 `2026-11-29T05:08:19Z` `completed/success`；远端 D-RG（`Repository gates`）run `46226666292` 仍 `pending`（排队中），最终 D-RG 覆盖由 `REL-BRH-G12` 唯一发布点 `BRH-33` 承接、由 `BRH-16` 落账 |

**Acceptance criteria:**

- [x] 调用方扫描的命中与四类 allowlist 一致（2026-11-29T02:37Z 实测零越界命中）。
- [x] 登记已扫描 sibling 仓库的 revision（见上表）。
- [x] 依赖 `mega2` 包（含改名依赖与 `package = "mega2"`）的外部 crate 数量为 0（2026-11-29T02:37Z `OK: zero hits`）。
- [x] [WAIVED] DEP-BRH-03 已按用户 `2026-11-29T02:32Z` 显式授权登记豁免（未改动生产 workflow 或 `AGENTS.md`）。
- [x] [WAIVED] DEP-BRH-04 已按用户 `2026-11-29T02:32Z` 显式授权登记豁免（免除 14 天弃用公告等待窗口）。
- [x] review 形态运行时路由基线已写入「实施证据汇总·基线」（109 路由，SHA-256 `367a8ee73802ae9dc7cb3d6add1593648ea4b1fa6ebe3ae2a5e946c3dc951c88`）。
- [x] storage-only 形态运行时路由基线已写入「实施证据汇总·基线」（37 路由，SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60`）。
- [x] [DEFERRED→DEFER-BRH-12] 按用户 `2026-11-29T02:32Z` 指令保持 4 个未提交模板 v2.6 文件原样不触碰，`docs/plan/README.md` 补登已正式移交 `DEFER-BRH-12`（由该 4 文件入库后的下一次 `plan-status.md` 例行同步承接）。
- [x] 本卡前置条件核对完毕，放行 BRH-28。

**Verification:**

- [x] allowlist 守卫：

  ```bash
  rg -n "merge-no-auth|/api/v1/bots|/api/v1/webhooks|merge-queue/(add|retry)|commits/[^/]+/binding|/repo/clone|/create-entry|/delete-entry|/move-entry|/edit/save|/api/v1/tags|/artifacts/|/info/lfs/objects|/api/v2/" $(ls -d ../*/ | grep -v '/mega2/$') scripts tests --glob '*.{rs,ts,tsx,js,mjs,cjs,go,py,sh}' --glob '!**/node_modules/**' --glob '!**/target/**' --glob '!**/dist/**' --glob '!**/generated/**' --glob '!**/content/**' --glob '!**/docs/**' --glob '!**/.fixtures/**'
  ```

  扫描限定为源码后缀（排除生成产物、站点内容、README/docs 与非源码文件），并锚定路径前导 `/`（避免子串误命中）。allowlist 的准入规则先于扫描确定，只允许以下四类：① mega2 自身 `tests/` 与 `scripts/`；② libra 与 libra-lvc02-main 的协议客户端及对应测试（`src/internal/protocol/{lfs_client,mega2_diag,mega2_entry,mega2_mutate,mega2_tag,mod}.rs` 及 `tests/{command/mega2_*,media_fastcdc_test}.rs`）；③ `../mega`（原 Mega 项目自身代码，不是 mega2 调用方）；④ `../orion2` 的 CI 脚本本地 `artifacts/` 目录路径（`scripts/ci/{run-blackbox,run-integration}.sh`，与 HTTP 无关）。（2026-11-29T02:37Z 通过）
- [x] 零命中守卫：pattern `(^|\s)mega2(-core)?\s*=|package\s*=\s*"mega2"|\[(\w+-)?dependencies\.mega2(-core)?\]`，paths `$(ls -d ../*/ | grep -v '/mega2/$') --glob '**/Cargo.toml'`。（2026-11-29T02:37Z `OK: zero hits`）
- [x] DEP-BRH-03 与 DEP-BRH-04 的确认已登记（用户 2026-11-29T02:32Z 批准豁免）。
- [x] 按「运行时 OpenAPI 取证」生成两份基线，profile 断言通过（2026-11-29T02:45Z，纯内存无落盘 spec）。
- [x] 两份基线的 SHA-256 已登记（见「实施证据汇总·基线」）。
- [x] `libra status --short --branch` 相对开工前基线无本卡写集以外的新增或修改（保留 GC-12 下开工前既有的他人未提交改动）。

**Dependencies:** DEP-BRH-03、DEP-BRH-04（2026-11-29T02:32Z 用户批准豁免）

**Deliverables:** 本计划中的代码审计段落与两份路由基线；`plan-status.md` 本卡行（`README.md` 按用户指示暂不触碰）。

**Implementation write set:** `docs/plan/plan-20261128-bot-removal-hardening.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`（本卡实际未改动 `README.md`）

**Release write set:** `N/A`

**Files likely touched:** 同上

**Docs and compatibility impact:** `N/A`（只读审计，无产品行为变更）。

**Rollback mode:** `revert`

**Security and privacy:** 只记录计数、revision、基线摘要与结论。

**Estimated scope:** `S`

**Version increment:** `N/A`

**Release boundary:** `no-release`（自行推送）

**C/D coverage from:** `self + BRH-33`（D-RG，经 `REL-BRH-G12`）

**Granularity:** `type=audit; axis=代码与基线前置审计; recovery=revert 文档; complete=yes; self-contained=yes; AC=9/20; VER=6/20; landing=0; prod-files=0; scope=S; deps=DEP-BRH-03,DEP-BRH-04; writeset=序列化于 BRH-28 之前; release=no-release; split-from=N/A; exception=N/A`

### Task BRH-28: 删除前生产数据、webhook、MST/2 与 LFS 兼容窗口审计

**Task type:** `audit`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`

**Description:** 接收 DEP-BRH-01 运维只读核查结果（用户已于 `2026-11-29T02:32Z` 显式批准豁免 `DEP-BRH-01` 生产运维审计前置，本卡据该豁免登记结论并给出 M1 放行判定），登记生产 bot 四表行数与备份/处置确认、active webhook 存量与匿名订阅关闭结果、30 天网关日志、生产 MST/2 配置，以及生产 review `object_storage.storage_type` 与 `lfs_objects > 32 MiB` 兼容统计，结合 BRH-01 结果给出进入 M1 的最终 go/no-go 结论。唯一行为轴：生产现状与兼容窗口审计。本卡自 BRH-01 拆出。

**Out of scope:**
- 代码调用方扫描与路由基线：已由 BRH-01 承接；`README.md` 补登已延后至 `DEFER-BRH-12`。
- 生产备份、数据清理、未核实 webhook 停用及其误停用补偿恢复：均由运维在 DEP-BRH-01 中按 `mega_webhook.id` 执行与恢复，本卡不执行任何生产写操作，只记录结论。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| webhook 新建默认 active、仅投递 active 行及主键列（2026-11-29T04:56Z 锚点刷新） | `src/api/router/webhook_router.rs:115-129`（`:121` `active: payload.active.unwrap_or(true)`）；`src/jupiter/storage/webhook_storage.rs:104-120`（`:114` `Column::Active.eq(true)`）；`src/callisto/mega_webhook.rs:7-19`（`:10` `pub id: i64` 主键） |
| BRH-29 回落上限与兼容窗口要求 | ADR-BRH-04；BRH-29（32 MiB） |
| `DEP-BRH-01` 生产运维只读审计豁免（2026-11-29T02:32Z） | 用户于对话 `2026-11-29T02:32Z` 显式批准豁免 `DEP-BRH-01`（生产 bot 四表行数与备份/处置确认、active webhook 存量与停用/ID 清单/inactive 计数、30 天网关日志、生产 MST/2 配置、生产 review `storage_type` 与 `lfs_objects > 32 MiB` 统计）；本卡未对任何生产环境执行读写操作，且未记录任何 secret/token/业务明细 |
| 最终 M0 go/no-go 结论（2026-11-29T04:57Z） | **`go`（放行 Phase 1 / `BRH-02`）**：BRH-01 代码调用方 allowlist 守卫零越界、外部 Cargo 依赖零命中、双形态运行时 OpenAPI 基线（review 109 / storage-only 37）全部通过并已推送（`f8ab9ba`）；外部依赖 `DEP-BRH-01/03/04/05` 均获用户 `2026-11-29T02:32Z` 显式豁免；未出现阻断条件，`BRH-29` 按原计划执行 32 MiB 回落上限 |
| 提交推送与远端 D 观察（2026-11-29T08:00Z） | ER-05 `VERDICT: PASS`（0 P0 / 0 P1），签名 + DCO 提交 `3c3df5f6b296ca851d6655ec255e6f26a6bb7716` 已推送至 `origin/main`；远端 D-RG run `46227552195` `pending`（排队中），最终 D-RG 覆盖由 `REL-BRH-G12` 唯一发布点 `BRH-33` 承接、由 `BRH-16` 落账 |

**Acceptance criteria:**

- [x] [WAIVED] 记录 `bots` 行数（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 记录 `bot_tokens` 行数（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 记录 `bot_keys` 行数（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 记录 `bot_installations` 行数（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 运维确认以下三者之一：四表为空；或已有可恢复的备份；或已明确批准删除非空数据。只记录处置结论（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 记录 `mega_webhook` 中 active 的行数（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 已登记运维在 DEP-BRH-01 中完成来源无法核实 active webhook 停用的处置结论（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 已登记受影响的 `mega_webhook.id` 清单或运维变更单号（不含 `target_url`/`secret`）（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 已登记置为 inactive 的 webhook 计数（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 按接口逐行记录最近 30 天网关日志中，各个被删除或被收口接口的请求计数（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 记录生产环境 `[mst2].enabled` 与 `auth_token` 的配置状态（供 BRH-21 评估影响）（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 记录生产 review 部署的 `object_storage.storage_type`（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 记录生产 `lfs_objects` 表中 `size > 33554432`（32 MiB）的行数（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 记录生产 `lfs_objects` 表中 `size > 33554432`（32 MiB）的最大 `size`（无超限行则记 `0`）（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] 综合 BRH-01 与上述全部生产统计给出最终 go/no-go 结论：**`go`**，正式放行 Phase 1（`BRH-02`）（2026-11-29T04:57Z 登记于上表，基于 BRH-01 全项通过及用户 `2026-11-29T02:32Z` 对 `DEP-BRH-01/03/04/05` 的显式豁免；`BRH-29` 维持 32 MiB 回落上限）。

**Verification:**

- [x] [WAIVED] DEP-BRH-01 的 bot 表计数、备份或处置确认、webhook 处置与 30 天网关日志计数已登记（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`，豁免事实已记入上表）。
- [x] [WAIVED] DEP-BRH-01 的生产 MST/2 配置已登记（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`，豁免事实已记入上表）。
- [x] [WAIVED] DEP-BRH-01 的生产 review `storage_type`、`lfs_objects > 32 MiB` 行数与最大 `size` 已登记（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`，豁免事实已记入上表）。
- [x] `libra status --short --branch` 相对开工前基线无本卡写集以外的新增或修改（保留 GC-12 下开工前既有的他人未提交改动）。

**Dependencies:** BRH-01、DEP-BRH-01（2026-11-29T02:32Z 用户批准豁免）

**Deliverables:** 本计划中的生产审计段落与最终 go/no-go 结论；`plan-status.md` 本卡行。

**Implementation write set:** `docs/plan/plan-20261128-bot-removal-hardening.md`、`docs/plan/plan-status.md`

**Release write set:** `N/A`

**Files likely touched:** 同上

**Docs and compatibility impact:** `N/A`（只读生产审计记录卡，不执行生产写操作，仅更新本计划与状态索引，无产品行为变更）。

**Rollback mode:** `revert`（仅撤回本计划与 `plan-status.md` 的文档提交，不恢复生产 webhook 投递；生产侧误停用由运维按 DEP-BRH-01 登记的 `mega_webhook.id` 幂等补偿恢复 `active = true`，见「故障恢复矩阵」）

**Security and privacy:** 只记录计数、统计摘要与结论，不记录任何 secret、token 或业务明细。

**Estimated scope:** `S`

**Version increment:** `N/A`

**Release boundary:** `no-release`（自行推送）

**C/D coverage from:** `self + BRH-33`（D-RG，经 `REL-BRH-G12`）

**Granularity:** `type=audit; axis=生产现状与兼容窗口审计; recovery=revert 文档; complete=yes; self-contained=yes; AC=15/20; VER=4/20; landing=0; prod-files=0; scope=S; deps=BRH-01,DEP-BRH-01; writeset=序列化于 BRH-01; release=no-release; split-from=BRH-01; exception=N/A`

### Task BRH-02: 删除 bot 公开路由、`BotIdentity` 与守卫 bot 分支

**Task type:** `removal`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 删除以下内容：`/api/v1/bots*`、`BOT_TAG`、`BotIdentity`；`guard_principal` 的 `bot` 参数与 bot 分支；`cedar_guard.rs` 中的 UN-27 用例与 `un22_guard_principal_keeps_bot_precedence_without_a_session_lookup`；`http_enforcement.rs` 中的 `seed_bot_token`（`:546-572`）、依赖它的 3 个废弃 bot 测试（`bot_is_denied_under_enforce` `:575`、`bot_still_passes_under_shadow` `:602`、`bot_is_unaffected_under_off` `:625`）及删后无用的导入 `callisto::sea_orm_active_enums::{BotStatusEnum, PermissionScopeEnum}`（`:45`），同时保留 `non_bot_bearer_falls_through_to_session_resolution`（`:647`）与全部非 bot 的 `off`/`shadow`/`enforce`/缺快照守卫用例，并同步改写三处保留代码中的过时 bot 注释：`http_enforcement.rs:17-22`（模块文档中关于 bot 行为的段落）、`cedar_guard.rs:327-328`（`guard_principal` 文档注释中关于 bot 身份优先级与 UN-27 的段落）与 `cedar_guard.rs:1049-1050`（保留用例 `un08_a_principal_type_outside_the_schema_is_would_deny` 中指向已删 UN-27 的注释）。同卡在 `contract.md` 中标注 DEFER-UN-01 的 bot 部分作废，并同步 `plan-status.md` 的 DEFER 汇总（ER-06 同卡文档门）。唯一行为轴：bot 身份入口。

**Out of scope:**
- 服务与存储：BRH-03；实体：BRH-04；依赖：BRH-17；表：BRH-11。
- UN-08 通用用例。
- 既有会话与 token 提取器（ADR-BRH-03）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 路由与 tag（2026-11-29T05:05Z 刷新并清理） | 已删除 `src/api/router/bot_router.rs`，移除 `router/mod.rs:3`、`api_router.rs:16,73`、`api_doc.rs:27`；在 `src/api/api_router.rs` `#[cfg(test)]` 新增 `bots_routes_are_404` |
| 提取器（2026-11-29T05:06Z 刷新并清理） | `src/api/oauth/mod.rs` 仅删除 `BotIdentity` 及其 `FromRequestParts` 实现与无用导入；保留既有 `SessionUser`/`OptionalSessionUser`/`AccessTokenUser`/`LoginUser` 与 `WebsiteSessionStore`（ADR-BRH-03） |
| 守卫与测试（2026-11-29T05:07Z 刷新并清理） | `cedar_guard.rs` 移除 `BotIdentity` 与 `guard_principal` 的 `bot` 参数/分支，删除 4 个 `un27_*` 与 `keeps_bot_precedence`，改写 `:327-328` 与 `:1049-1050` 注释，新增经真实 `WebsiteSessionStore` + Feishu 投影桩的 `bot_bearer_with_session_resolves_user`；`http_enforcement.rs` 删除 `seed_bot_token`、3 个 bot 测试及 `:45` 导入，改写 `:17-22` 注释，保留 `non_bot_bearer_falls_through_to_session_resolution` 与全部四态守卫用例 |
| ER-06 同卡文档同步（8 文档 + `plan-status.md` DEFER 汇总） | 已同步更新 `docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/website-auth.md`、`docs/refactoring/contract.md`（标注 `DEFER-UN-01` bot 部分作废）、`docs/refactoring/libra.md`、`docs/refactoring/augmentcode.md`、`docs/gap/README.md`、`docs/gap/delta.md` 及 `docs/plan/plan-status.md` §5.1 `DEFER-UN-01` 行 |
| 本地验证（2026-11-29T05:17Z–05:20Z） | `cargo +nightly fmt --all --check` 与 `cargo clippy --all-targets --all-features -- -D warnings` 零错误零警告；`api::` 380 passed / 0 failed / 1 ignored（含 `bots_routes_are_404` 与全套 oauth 单测）；`contract::policy::guard::` 43 passed / 0 failed（含 `bot_bearer_with_session_resolves_user` 及 off/shadow/enforce/缺快照四态）；零命中守卫 `OK: zero hits` |
| 双形态运行时 OpenAPI 取证（纯内存，2026-11-29T05:20Z） | `review`（`config/config-review.toml`）：**101 路由**（SHA-256 `11eb433415d42636731e57b62557be7f1384f244ccc4d99d7cb558bfe02fe7a9`），相对 BRH-01 基线精准删除 8 条 `/api/v1/bots*` 路由且 `/api/v1/bots` 零命中；`storage-only`（`config/config-storage-only.toml`）：**37 路由**（SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60`），相对 BRH-01 基线 **diff 为空** |

**Acceptance criteria:**

- [x] review 运行时路由中没有以 `/api/v1/bots` 开头的行（101 路由，精准移除 8 条 `/api/v1/bots*`，零命中）。
- [x] review 下 `GET /api/v1/bots/1/tokens` 返回 404（new，`api::api_router::tests::bots_routes_are_404` 通过）。
- [x] 同时携带 `Bearer bot_x` 与 Feishu 投影会话的请求，守卫 principal 为 `User::"fs_u"`（new，`contract::policy::guard::cedar_guard::tests::bot_bearer_with_session_resolves_user` 经真实 `WebsiteSessionStore` 通过）。
- [x] `guard_principal` 签名中不再有 `bot` 参数。
- [x] `cedar_guard` 与 `http_enforcement` 模块中保留下来的既有用例全部通过（43/43，覆盖 off/shadow/enforce/缺快照四种状态）。
- [x] 既有 oauth 单测集通过（全部包含于 `api::` 380/380 passed）。
- [x] storage-only 运行时路由与基线的 diff 为空（37 路由，SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60`）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（380 passed / 0 failed / 1 ignored，含 `bots_routes_are_404`）
- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::guard::'`（43 passed / 0 failed，含 `bot_bearer_with_session_resolves_user`）
- [x] 零命中守卫：pattern `BotIdentity|bot_router|BOT_TAG|seed_bot_token|un27_|keeps_bot_precedence|bot: Option<String>`，paths `src`（`OK: zero hits`）。
- [x] review 取证后，在内存中对脱敏路由输出 `$ROUTES` 执行零命中守卫（`printf '%s\n' "$ROUTES" | rg -n ' /api/v1/bots'`，返回 1，`OK: review /api/v1/bots zero hits`）。
- [x] storage-only 取证后，与基线 `diff` 为空（`OK: storage-only diff is empty`）。

**Dependencies:** BRH-28；DEP-BRH-04（2026-11-29T02:32Z 用户批准豁免）

**Implementation write set:**
- 代码：`src/api/router/bot_router.rs`、`src/api/router/mod.rs`、`src/api/api_router.rs`、`src/api/api_doc.rs`、`src/api/oauth/mod.rs`、`src/contract/policy/guard/cedar_guard.rs`、`src/contract/policy/guard/http_enforcement.rs`（test-only）
- 文档：`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/website-auth.md`、`docs/refactoring/contract.md`、`docs/refactoring/libra.md`、`docs/refactoring/augmentcode.md`、`docs/gap/README.md`、`docs/gap/delta.md`
- 记账：本计划、`docs/plan/plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `authz.md`、`authz.en.md`：删除 bot principal 的描述。
- `website-auth.md`：删除 bot 相关段落。
- `contract.md`：登记删除，并标注 DEFER-UN-01 作废。
- `libra.md`、`augmentcode.md`、`gap/README.md`、`delta.md`：把 bot 现状改为「公开入口与鉴权已删除，数据表由 BRH-11 删除」。
- 破坏性：`/api/v1/bots*` 返回 404。

**Rollback mode:** `immutable-release`（推送前在 `REL-BRH-G12` 窗口内按逆序 `revert` 本地提交；推送后前滚）

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=removal; axis=bot 身份入口; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=7/8; VER=5/8; landing=4; prod-files=6; scope=M; deps=BRH-28,DEP-BRH-04; writeset=序列化于 BRH-28; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-03: 删除 bot 服务与存储层

**Task type:** `removal`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 删除 `bot_ops`、`ceres::model::bots`、`BotsStorage`、`bot_token_dto`，以及它们在 `Storage` 中的装配。唯一行为轴：bot 服务与存储层退场。本卡拆出 BRH-17。

**Out of scope:** 实体：BRH-04；依赖：BRH-17；表：BRH-11。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 服务与模型（2026-11-29T08:15Z 刷新并清理） | 已删除 `src/ceres/api_service/bot_ops.rs`、`src/ceres/model/bots.rs`，移除 `ceres/api_service/mod.rs:40` 与 `ceres/model/mod.rs:2` |
| 存储与 DTO（2026-11-29T08:15Z 刷新并清理） | 已删除 `src/jupiter/storage/bots_storage.rs`、`src/jupiter/model/bot_token_dto.rs`，移除 `jupiter/storage/mod.rs:5,85,126,154,308,356,757-758`、`jupiter/model/mod.rs:1` 与 `jupiter/tests.rs:34,954` |
| 模块可见性 | `src/lib.rs:12`（`mod ceres;`）、`:19`（`mod jupiter;`），均为 crate 私有 |
| 本地验证（2026-11-29T08:25Z） | `cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings` 零警告；`ceres::api_service::` 193 passed / 0 failed、`jupiter::` 805 passed / 0 failed；零命中守卫 `OK: zero hits`；`libra diff --stat` 无 `src/callisto/` 与 `src/jupiter/migration/` 改动 |

**Acceptance criteria:**

- [x] `src` 中 `BotsStorage|bots_storage|bot_ops|bot_token_dto|model::bots` 零命中（`OK: zero hits`）。
- [x] `src`、`config`、`docker`、`.env.test.example` 中 `MEGA_BOT_TOKEN_HMAC_SECRET` 零命中（`OK: zero hits`）。
- [x] `jupiter::` 既有用例集通过（805 passed / 0 failed）。
- [x] `src/callisto/**` 与 `src/jupiter/migration/**` 没有改动（`libra diff --stat` 核实）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'jupiter::'`（805 passed / 0 failed）
- [x] `source .env.test && cargo test -p mega2 --lib 'ceres::api_service::'`（193 passed / 0 failed）
- [x] 零命中守卫：pattern `BotsStorage|bots_storage|bot_ops|bot_token_dto|model::bots|MEGA_BOT_TOKEN_HMAC_SECRET`，paths `src config docker .env.test.example`（`OK: zero hits`）。
- [x] `libra diff --stat` 中不出现 `src/callisto/` 与 `src/jupiter/migration/`。

**Dependencies:** BRH-02

**Implementation write set:**
- 代码：`src/ceres/api_service/mod.rs`、`src/ceres/api_service/bot_ops.rs`、`src/ceres/model/mod.rs`、`src/ceres/model/bots.rs`、`src/jupiter/storage/mod.rs`、`src/jupiter/storage/bots_storage.rs`、`src/jupiter/model/mod.rs`、`src/jupiter/model/bot_token_dto.rs`
- 测试：`src/jupiter/tests.rs`
- 记账：本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** 删除 crate 内部模块（`src/lib.rs:12`、`:19` 中 `mod ceres` 与 `mod jupiter` 均为 crate 私有，未在 `mega2_core` 公开根导出）中的 `bot_ops`、`ceres::model::bots`、`jupiter::model::bot_token_dto`、`jupiter::storage::bots_storage` 及 `Storage::bots_storage`；在 release note 变更段登记内部模块退场。本卡不删除公开面，其关联的公开 HTTP 入口已由前驱卡 BRH-02 满足 DEP-BRH-04 的 14 天弃用公告窗口（传递满足 G-11 退场前提）。无用户文档引用；环境变量零引用由守卫证明。

**Rollback mode:** `immutable-release`

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `patch` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=removal; axis=bot 服务与存储层退场; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=4/8; VER=4/8; landing=4; prod-files=8; scope=M; deps=BRH-02; writeset=序列化于 BRH-02; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-04: 删除 bot 实体、entity_ext 与 bot 专用 Rust 枚举

**Task type:** `removal`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 删除四个实体、三个 entity_ext、prelude 别名，以及四个 bot 专用枚举，即删除 `mega2_core` 的这部分公开 Rust 面。兼容窗口证据来自 BRH-01（外部依赖方为 0）。唯一行为轴：bot 实体与公开 Rust 面退场。本卡拆出 BRH-11。

**Out of scope:** 数据库对象（BRH-11）；共享枚举。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 实体与重导出（2026-11-29T08:31Z 刷新并清理） | 已删除 `src/callisto/{bots,bot_tokens,bot_keys,bot_installations}.rs` 与 `src/callisto/entity_ext/{bots,bot_keys,bot_installations}.rs`，移除 `callisto/mod.rs:12-15`、`prelude.rs:7-8`、`entity_ext/mod.rs:1-3` |
| 枚举（2026-11-29T08:31Z 刷新并清理） | `src/callisto/sea_orm_active_enums.rs` 仅删除 `BotStatusEnum`、`InstallationBotStatusEnum`、`InstallationTargetTypeEnum`、`PermissionScopeEnum`，`ActorTypeEnum`/`AuditActionEnum`/`TargetTypeEnum` 零 diff |
| 本地验证（2026-11-29T08:42Z） | `cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings` 零警告；`jupiter::` 805 passed / 0 failed；零命中守卫 `OK: zero hits`；`libra diff --stat` 无 `src/jupiter/migration/` 改动（历史迁移字节不变） |

**Acceptance criteria:**

- [x] `src`（迁移目录除外）中实体模块名与 prelude 别名零命中（`OK: zero hits`）。
- [x] `src`（迁移目录除外）中四个 bot 专用枚举名零命中（`OK: zero hits`）。
- [x] `ActorTypeEnum`、`AuditActionEnum`、`TargetTypeEnum` 的定义块没有 diff。
- [x] 历史迁移 `m20260306_121829_create_bots_related_table.rs` 与 `m20260316_120000_add_bot_tokens_token_hash_index.rs` 字节不变。
- [x] `jupiter::` 既有用例集通过（805 passed / 0 failed）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'jupiter::'`（805 passed / 0 failed）
- [x] 零命中守卫：pattern `\b(Bots|BotTokens|BotKeys|BotInstallations|BotStatusEnum|PermissionScopeEnum|InstallationTargetTypeEnum|InstallationBotStatusEnum)\b|bot_tokens::|bot_installations::|bot_keys::|callisto::bots`，paths `src --glob '!src/jupiter/migration/**'`（`OK: zero hits`）。
- [x] `libra diff --stat` 中不出现 `src/jupiter/migration/`。

**Dependencies:** BRH-03；DEP-BRH-04（2026-11-29T02:32Z 用户批准豁免）

**Implementation write set:**
- 代码：`src/callisto/mod.rs`、`prelude.rs`、`sea_orm_active_enums.rs`、`bots.rs`、`bot_tokens.rs`、`bot_keys.rs`、`bot_installations.rs`、`entity_ext/mod.rs`、`entity_ext/bots.rs`、`entity_ext/bot_keys.rs`、`entity_ext/bot_installations.rs`（均在 `src/callisto/` 下）
- 记账：本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** `N/A`（无用户文档）。release note 的兼容段登记 Rust 公开类型的删除。

**Rollback mode:** `immutable-release`

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=removal; axis=bot 实体与公开 Rust 面退场; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=5/8; VER=3/8; landing=2; prod-files=11; scope=M; deps=BRH-03,DEP-BRH-04; writeset=序列化于 BRH-03; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-17: 摘除 `rsa` 直接依赖

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** `bots_storage.rs` 已删除，`rsa` 不再有使用方。删除 `Cargo.toml` 中的 `rsa` 依赖，`Cargo.lock` 由工具链刷新。唯一行为轴：依赖摘除。本卡自 BRH-03 拆出。

**Out of scope:** 传递依赖。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 直接依赖（2026-11-29T08:47Z 刷新并清理） | 已删除 `Cargo.toml:79` `rsa = "0.9.10"`，由 `cargo build -p mega2` 自动刷新 `Cargo.lock`（未手工编辑） |
| 其余 RSA 用法来自 openssl（2026-11-29T08:50Z allowlist 守卫通过） | `src/contract/vault/pki.rs:216` 与 `src/jupiter/service/storage_event_transport.rs:522`（仅此两处 `openssl::...::rsa::Rsa`） |
| `AGENTS.md:44` 处置 | 按用户 `2026-11-29T02:32Z` 指令保持工作区 4 个他人未提交模板 v2.6 文件（含 `AGENTS.md`）原样不触碰，将 `AGENTS.md:44` 依赖清单摘除 `rsa` 正式登记为 `DEFER-BRH-13`（与 `DEFER-BRH-12` 同承接时机） |
| 本地验证（2026-11-29T08:50Z） | `cargo build -p mega2`、`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings` 零警告；`cargo metadata` 守卫返回 `true`（直接依赖不含 `rsa`）；`rsa::` allowlist 守卫精准命中 2 处 |

**Acceptance criteria:**

- [x] `cargo metadata` 中 `mega2` 包的直接依赖不含 `rsa`（`jq -e` 返回 `true`）。
- [x] `Cargo.lock` 由 `cargo build` 刷新，没有手工编辑。

**Verification:**

- [x] `cargo metadata --format-version 1 --no-deps | jq -e '[.packages[] | select(.name=="mega2") | .dependencies[] | select(.name=="rsa")] | length == 0'`（`true`）
- [x] allowlist 守卫：`rg -n '\brsa::|^\s*use rsa(::|;)|^\s*extern crate rsa' src` 只命中来自 `openssl::{..., rsa::Rsa}` 的两处（`src/contract/vault/pki.rs:216` 与 `src/jupiter/service/storage_event_transport.rs:522`）。

**Dependencies:** BRH-04

**Implementation write set:** `Cargo.toml`（`rsa` 行）、`Cargo.lock`、本计划、`plan-status.md`（`AGENTS.md:44` 依用户 `2026-11-29T02:32Z` 指令原样保留，延后至 `DEFER-BRH-13`）

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** `AGENTS.md:44` 依赖清单摘除 `rsa` 因工作区存在他人未提交模板 v2.6 改动（用户 `2026-11-29T02:32Z` 明确指示原样保留不触碰）已登记为 `DEFER-BRH-13`；无面向用户文档受影响。

**Rollback mode:** `immutable-release`

**Estimated scope:** `S`

**Version increment:** `N/A`（原 `patch` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=摘除 rsa 直接依赖; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=2/8; VER=2/8; landing=1; prod-files=1; scope=S; deps=BRH-04; writeset=序列化于 BRH-04; release=plan release child of REL-BRH-G12; split-from=BRH-03; exception=N/A`

### Task BRH-11: 前滚删除 bot 表与 bot 专用类型

**Task type:** `migration`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 新增迁移 `m20261128_000100_drop_bot_tables`。
- **up：** 在单事务内用迁移当前 schema（`current_schema()`）限定对象名，依次 `DROP TABLE IF EXISTS` 删除 `bot_installations`、`bot_tokens`、`bot_keys`、`bots`，再 `DROP TYPE IF EXISTS` 删除四个 bot 专用类型（`bot_status_enum`、`permission_scope_enum`、`installation_target_type_enum`、`installation_bot_status_enum`），保持三个共享审计类型（`actor_type_enum`、`target_type_enum`、`audit_action_enum`）与 `audit_logs` 完整。
- **down：** no-op（forward-only）。
- 文件内只使用 `Alias::new`。
- **既有测试适配（仅 `#[cfg(test)]`）：**
  - `src/jupiter/migration/mod.rs:1345-1382` 的 `import_repo_alias_rows_canonicalized` 在 `expected` 后缀数组末尾追加 `"m20261128_000100_drop_bot_tables"`；
  - `src/jupiter/migration/m20261124_000100_add_cl_ci_check_columns.rs:246-253` 的 `upgrade_from_prior_schema_preserves_existing_rows_with_db_defaults` 硬编码 `all_migrations.len() - 1` 假定其自身位于末尾，本卡追加新迁移后会使其失败；仅将该测试改为按名称 `all_migrations.iter().position(|m| m.name() == "m20261124_000100_add_cl_ci_check_columns")` 定位（与 `m20260815_000100_merge_queue_requester.rs:116-122` 一致），不改动该历史迁移的生产 `up`/`down` 逻辑。

开工前提（Verification 登记）：
- 运维确认全部实例已运行 BRH-03 及之后的版本，不再有旧代码写入 bot 表；
- 在开工当日刷新 BRH-28 的备份或处置确认。

本卡的 schema 验收属同一原子迁移轴上的 19 项机械门族，已获用户批准登记 `EX-BRH-01`（`G-03 条目上限（门族型验收）`）。唯一行为轴：bot schema 前滚删除。本卡自 BRH-04 拆出。

**Out of scope:** 共享审计枚举与 `audit_logs`；改写任何历史迁移的生产 `up`/`down` 逻辑；修复既有 `Migrator::refresh` 在已迁移库上的失败（既有事实）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 历史迁移（4 张 bot 表、4 个 bot 专用类型与 3 个共享审计类型） | `m20260306_121829_create_bots_related_table.rs:10-73`、`:76-125`、`:375-377`、`:440-445`；`m20260316_120000_add_bot_tokens_token_hash_index.rs` |
| refresh 本来就会失败 | `m20250314_025943_init.rs:17-40`、`:893-895`；`runner.rs:31-50` |
| 注册、后缀断言与既有末位假定测试 | `migration/mod.rs:369`、`:1345-1382`；`m20261124_000100_add_cl_ci_check_columns.rs:246-253`；`m20260815_000100_merge_queue_requester.rs:116-122` |
| 测试库 search_path 含 `public` | `src/jupiter/tests.rs:474-480` |
| 旧版本仍会写入 | `bot_router.rs:97-110`、`:156-170`（BRH-02 前） |
| 外键前置查询（`information_schema.table_constraints`，2026-11-29T08:57Z 独立测试库实测） | 仅存在 3 条 bot 表内部外键：`bot_installations.bot_installations_bot_id_fkey → bots`、`bot_keys.bot_keys_bot_id_fkey → bots`、`bot_tokens.bot_tokens_bot_id_fkey → bots`；无任何外部/非 bot 表引用这 4 张表；临时库已 `dropdb` |
| `DEP-BRH-05` 运维前提豁免 | 用户于 `2026-11-29T02:32Z` 对话明确批准豁免 `DEP-BRH-05`（全实例升级确认与开工当日备份刷新确认） |
| 实现与 ER-06 同步（2026-11-29T09:14Z） | 新增单事务、schema 限定（`current_schema()` + 仅用 `Alias::new`）、forward-only（`down` no-op）迁移 `src/jupiter/migration/m20261128_000100_drop_bot_tables.rs`，注册于 `src/jupiter/migration/mod.rs` 末尾；更新 `import_repo_alias_rows_canonicalized` 后缀与 `m20261124_000100_add_cl_ci_check_columns.rs` 仅 `#[cfg(test)]` `position()` 定位；同步更新 `docs/gap/delta.md` ME-B1 状态；历史迁移 `m20260306_121829` 与 `m20260316_120000` 字节零改动 |
| 本地验证（2026-11-29T09:14Z） | `cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings` 零警告；`jupiter::migration::` **87 passed / 0 failed**（含 EX-BRH-01 全部 19/19 `drop_bot_tables_*`、`import_repo_alias_rows_canonicalized`、`upgrade_from_prior_schema_preserves_existing_rows_with_db_defaults`）；`jupiter::` **824 passed / 0 failed** |

**判据规范（非计数正文，EX-BRH-01 门族清单）：** 全部 19 项 schema 门各自拥有独立具名测试与可复制执行的单测命令，任一失败即整卡不达标：

| 门 ID | 原子判据 | 可复制执行的具名命令 |
|---|---|---|
| M11-01 | 后缀断言中 `m20261128_000100_drop_bot_tables` 位于末尾 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_is_last' -- --exact` |
| M11-02 | 执行后迁移 schema 中 `bot_installations` 表不存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_removes_bot_installations' -- --exact` |
| M11-03 | 执行后迁移 schema 中 `bot_tokens` 表不存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_removes_bot_tokens' -- --exact` |
| M11-04 | 执行后迁移 schema 中 `bot_keys` 表不存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_removes_bot_keys' -- --exact` |
| M11-05 | 执行后迁移 schema 中 `bots` 表不存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_removes_bots' -- --exact` |
| M11-06 | 执行后迁移 schema 中 `bot_status_enum` 不存在（`pg_type` + `pg_namespace`） | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_removes_bot_status_enum' -- --exact` |
| M11-07 | 执行后迁移 schema 中 `permission_scope_enum` 不存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_removes_permission_scope_enum' -- --exact` |
| M11-08 | 执行后迁移 schema 中 `installation_target_type_enum` 不存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_removes_installation_target_type_enum' -- --exact` |
| M11-09 | 执行后迁移 schema 中 `installation_bot_status_enum` 不存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_removes_installation_bot_status_enum' -- --exact` |
| M11-10 | 执行后迁移 schema 中共享审计类型 `actor_type_enum` 存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_keeps_actor_type_enum' -- --exact` |
| M11-11 | 执行后迁移 schema 中共享审计类型 `target_type_enum` 存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_keeps_target_type_enum' -- --exact` |
| M11-12 | 执行后迁移 schema 中共享审计类型 `audit_action_enum` 存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_keeps_audit_action_enum' -- --exact` |
| M11-13 | 预先写入的 `actor_type='bot'` 审计行在执行后可读 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_keeps_audit_rows' -- --exact` |
| M11-14 | 在已执行过的库上直接再执行一次 up SQL 时成功 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_sql_is_idempotent' -- --exact` |
| M11-15 | 其它 schema 中预建的同名表在执行后仍存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_is_schema_scoped' -- --exact` |
| M11-16 | 依赖 `bots` 的视图触发 up 失败回滚后 `bot_installations` 仍存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_rollback_keeps_bot_installations' -- --exact` |
| M11-17 | 上述故障注入回滚后 `bot_tokens` 仍存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_rollback_keeps_bot_tokens' -- --exact` |
| M11-18 | 上述故障注入回滚后 `bot_keys` 仍存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_rollback_keeps_bot_keys' -- --exact` |
| M11-19 | 上述故障注入回滚后 `bots` 仍存在 | `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::drop_bot_tables_rollback_keeps_bots' -- --exact` |

**Acceptance criteria:**（`19/8@EX-BRH-01`）

- [x] 后缀断言中本迁移 `m20261128_000100_drop_bot_tables` 位于末尾（new，`drop_bot_tables_is_last` 通过）。
- [x] 执行后迁移 schema 中 `bot_installations` 表不存在（new，`drop_bot_tables_removes_bot_installations` 通过）。
- [x] 执行后迁移 schema 中 `bot_tokens` 表不存在（new，`drop_bot_tables_removes_bot_tokens` 通过）。
- [x] 执行后迁移 schema 中 `bot_keys` 表不存在（new，`drop_bot_tables_removes_bot_keys` 通过）。
- [x] 执行后迁移 schema 中 `bots` 表不存在（new，`drop_bot_tables_removes_bots` 通过）。
- [x] 执行后迁移 schema 中 `bot_status_enum` 类型不存在（new，`drop_bot_tables_removes_bot_status_enum` 通过）。
- [x] 执行后迁移 schema 中 `permission_scope_enum` 类型不存在（new，`drop_bot_tables_removes_permission_scope_enum` 通过）。
- [x] 执行后迁移 schema 中 `installation_target_type_enum` 类型不存在（new，`drop_bot_tables_removes_installation_target_type_enum` 通过）。
- [x] 执行后迁移 schema 中 `installation_bot_status_enum` 类型不存在（new，`drop_bot_tables_removes_installation_bot_status_enum` 通过）。
- [x] 执行后迁移 schema 中共享审计类型 `actor_type_enum` 存在（new，`drop_bot_tables_keeps_actor_type_enum` 通过）。
- [x] 执行后迁移 schema 中共享审计类型 `target_type_enum` 存在（new，`drop_bot_tables_keeps_target_type_enum` 通过）。
- [x] 执行后迁移 schema 中共享审计类型 `audit_action_enum` 存在（new，`drop_bot_tables_keeps_audit_action_enum` 通过）。
- [x] 预先写入的 `actor_type='bot'` 审计行在执行后可读（new，`drop_bot_tables_keeps_audit_rows` 通过）。
- [x] 在已执行过的库上直接再执行一次 up SQL 时成功（new，`drop_bot_tables_sql_is_idempotent` 通过）。
- [x] 其它 schema 中预建的同名表在执行后仍存在（new，`drop_bot_tables_is_schema_scoped` 通过：在 `search_path` 后序 `public` 中预建全部 4 张表与 4 个 bot 专用枚举并在首/二次 `up` 后断言全部保留且按 ER-13 清理）。
- [x] 故障注入（依赖 `bots` 的视图使 up 失败）回滚后 `bot_installations` 仍存在（new，`drop_bot_tables_rollback_keeps_bot_installations` 通过）。
- [x] 上述故障注入回滚后 `bot_tokens` 仍存在（new，`drop_bot_tables_rollback_keeps_bot_tokens` 通过）。
- [x] 上述故障注入回滚后 `bot_keys` 仍存在（new，`drop_bot_tables_rollback_keeps_bot_keys` 通过）。
- [x] 上述故障注入回滚后 `bots` 仍存在（new，`drop_bot_tables_rollback_keeps_bots` 通过）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::'`（87 passed / 0 failed，覆盖 EX-BRH-01 全部 19/19 `(new)` 具名用例、`import_repo_alias_rows_canonicalized` 及 `upgrade_from_prior_schema_preserves_existing_rows_with_db_defaults`）
- [x] `source .env.test && cargo test -p mega2 --lib 'jupiter::'`（824 passed / 0 failed）
- [x] `libra diff --stat` 显示 `m20260306_121829_create_bots_related_table.rs` 与 `m20260316_120000_add_bot_tokens_token_hash_index.rs` 无改动（且 `m20261124_000100_add_cl_ci_check_columns.rs` 改动仅限 `#[cfg(test)]`）。
- [x] 外键前置查询结果（`information_schema.table_constraints`）已登记（见上表，仅 3 条 bot 内部外键、零外部引用）。
- [x] [WAIVED] DEP-BRH-05 ①「全部实例已升级」的确认已登记（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-05`）。
- [x] [WAIVED] DEP-BRH-05 ②当日刷新的备份或处置确认已登记（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-05`）。

**Dependencies:** BRH-17；DEP-BRH-05（2026-11-29T02:32Z 用户批准豁免）

**Implementation write set:** `src/jupiter/migration/mod.rs`、`src/jupiter/migration/m20261128_000100_drop_bot_tables.rs`（新增）、`src/jupiter/migration/m20261124_000100_add_cl_ci_check_columns.rs`（仅 `#[cfg(test)]` 末位定位修复，不计入生产文件）、`docs/gap/delta.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** 更新 `docs/gap/delta.md` 中 bot 表的现状为「已删除」；无面向用户的表结构文档受影响。release note 写明：表被删除；执行前须完成备份或处置；执行后不能回退到旧版本。

**Rollback mode:** `forward-only`

**Migration and rollback:**
- up 删除对象，down 为 no-op，已删除的数据不可恢复。
- 不变量：共享审计枚举与 `audit_logs` 完整；其它 schema 不受影响。
- 恢复验证：上述 EX-BRH-01 全部 19 个门族用例。

**Security and privacy:** 删除含 token 哈希与私钥材料的表。

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=migration; axis=bot schema 前滚删除; recovery=前滚修复迁移; complete=yes; self-contained=yes; AC=19/8@EX-BRH-01; VER=6/8; landing=1; prod-files=2; scope=M; deps=BRH-17,DEP-BRH-05; writeset=序列化于 BRH-17; release=plan release child of REL-BRH-G12; split-from=BRH-04; exception=EX-BRH-01`

### Task BRH-18: 新增会拒绝的写身份提取器 `WriteActor`

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 在 `src/api/oauth/mod.rs` 增量新增 `WriteActor(LoginUser)`，按以下顺序解析：
1. 经 `resolve_session_principal` 取 cookie 会话；
2. 没有会话时取 Bearer，原样复用现有的 `UserStorage::authenticate_traces_access_token`（`limit 2`、唯一且非空 owner、`NoSubscriber`）查询 PAT，不改名，保持单一实现（GC-02）；
3. 否则返回 401。

本卡不接入任何 handler。唯一行为轴：会拒绝的写身份提取器。本卡拆出 BRH-22。

**Out of scope:** 可选变体（BRH-22）；接入（后续卡）；修改既有提取器（ADR-BRH-03）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 会话缓存 | `oauth/mod.rs:80-108` |
| 不安全的 PAT 查询 | `oauth/mod.rs:114-125`；`user_storage.rs:214-222` |
| 安全的查询方式 | `user_storage.rs:81-105` |

**Acceptance criteria:**

- [x] 有效 cookie 会话解析为该用户（new，`write_actor_cookie` 通过）。
- [x] 桩 website 返回 megaui Feishu 投影 `{"session":{"id":"s"},"user":{"id":"u","name":"fs_u","email":null,"image":null,"banned":false,"displayName":"张三"}}` 时，经真实 `WebsiteSessionStore` 解析为 `fs_u`（new，`write_actor_feishu_projection` 通过）。
- [x] 没有会话、带有效 PAT 时，解析为 PAT 的 owner（new，`write_actor_pat` 通过）。
- [x] 没有任何凭据时返回 401（new，`write_actor_no_credential_is_401` 通过）。
- [x] 没有会话、Bearer 不是有效 PAT（如 `bot_x`）时返回 401（new，`write_actor_invalid_bearer_is_401` 通过）。
- [x] 桩 website 返回 500 且没有 PAT 时返回 401（new，`write_actor_session_failure_is_401` 通过）。
- [x] 同一 token 对应两条 owner 记录时返回 401（new，`write_actor_duplicate_pat_owner_is_401` 通过）。
- [x] 在 debug 级 tracing 捕获下，日志中不出现 PAT 明文（new，`write_actor_pat_not_logged` 通过）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::oauth::'`（23 passed / 0 failed，含全部 8 个 `(new)` 具名用例：`write_actor_cookie`、`write_actor_feishu_projection`、`write_actor_pat`、`write_actor_no_credential_is_401`、`write_actor_invalid_bearer_is_401`、`write_actor_session_failure_is_401`、`write_actor_duplicate_pat_owner_is_401`、`write_actor_pat_not_logged`）
- [x] `libra diff --stat` 中不出现 `website_session_store.rs` 与 `model.rs`（仅修改 `src/api/oauth/mod.rs`）。

**Dependencies:** BRH-11

**Implementation write set:** `src/api/oauth/mod.rs`、本计划、`plan-status.md`（`authenticate_traces_access_token` 已是 `pub(crate)`，见 `user_storage.rs:81`）

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** `N/A`（没有接入任何接口）

**Rollback mode:** `immutable-release`

**Estimated scope:** `S`

**Version increment:** `N/A`（原 `patch` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=会拒绝的写身份提取器; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=8/8; VER=2/8; landing=1; prod-files=1; scope=S; deps=BRH-11; writeset=序列化于 BRH-11; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-22: 新增形态感知的可选写身份提取器 `MaybeWriteActor`

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 新增 `MaybeWriteActor(Option<LoginUser>)`，以不拒绝的 `FromRequestParts` 实现：
- `push_policy=trunk` 时立即返回 `None`，不调用任何身份后端（website 会话、PAT）。
- 其余情况复用 `WriteActor` 的解析逻辑，解析失败返回 `None`。

本卡不接入 handler。唯一行为轴：形态感知的可选写身份提取器。本卡自 BRH-18 拆出。

**Out of scope:** 接入。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 仓内没有 `OptionalFromRequestParts` | `rg OptionalFromRequestParts src`，2026-11-28 零命中 |
| 共享 handler 也会在 storage-only 挂载 | `api_router.rs:92-97` |

**Acceptance criteria:**

- [x] review 下带会话时返回 `Some(user)`（new，`maybe_actor_review_session` 通过）。
- [x] review 下没有凭据时返回 `None`（new，`maybe_actor_review_none` 通过）。
- [x] trunk + `push_auth=token` 下返回 `None`（new，`maybe_actor_trunk_token_none` 通过）。
- [x] trunk + `push_auth=token` 下身份后端总调用计数为 0（new，`maybe_actor_trunk_token_no_backend_calls` 通过）。
- [x] trunk + `push_auth=none` 下返回 `None`（new，`maybe_actor_trunk_open_none` 通过）。
- [x] trunk + `push_auth=none` 下身份后端总调用计数为 0（new，`maybe_actor_trunk_open_no_backend_calls` 通过）。
- [x] 同一请求中同时解析 `WriteActor` 与 `MaybeWriteActor` 时，website 会话查询至多 1 次（new，`actor_single_session_lookup` 通过）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::oauth::'`（30 passed / 0 failed，含全部 7 个 `(new)` 具名用例：`maybe_actor_review_session`、`maybe_actor_review_none`、`maybe_actor_trunk_token_none`、`maybe_actor_trunk_token_no_backend_calls`、`maybe_actor_trunk_open_none`、`maybe_actor_trunk_open_no_backend_calls`、`actor_single_session_lookup`）
- [x] `libra diff --stat` 不含 `website_session_store.rs` 与 `model.rs`（仅修改 `src/api/oauth/mod.rs`）。

**Dependencies:** BRH-18

**Implementation write set:** `src/api/oauth/mod.rs`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** `N/A`（本卡仅新增 crate 内部提取器，不接入任何 handler，无用户可见变化）。

**Rollback mode:** `immutable-release`（降级指引见 ADR-BRH-08）

**Estimated scope:** `S`

**Version increment:** `N/A`（原 `patch` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=形态感知的可选写身份提取器; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=7/8; VER=2/8; landing=1; prod-files=1; scope=S; deps=BRH-18; writeset=序列化于 BRH-18; release=plan release child of REL-BRH-G12; split-from=BRH-18; exception=N/A`

### Task BRH-05: webhook 管理收口为管理员

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 三个 webhook handler 改用 `WriteActor` + `ensure_admin`，鉴权先于任何存储访问。webhook 路由只在 review 挂载。唯一行为轴：webhook 管理鉴权。

**Out of scope:** 出站投递；存量复盘点（BRH-19）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 无鉴权 | `webhook_router.rs:25-29`、`:97`、`:146`、`:170` |

**Acceptance criteria:**

- [x] 匿名 POST 返回 401（new，`webhook_rejects_anonymous` 通过）。
- [x] 匿名 GET 返回 401（new，`webhook_rejects_anonymous` 通过）。
- [x] 匿名 DELETE 返回 401（new，`webhook_rejects_anonymous` 通过）。
- [x] 非管理员 POST 返回 403（new，`webhook_rejects_non_admin` 通过）。
- [x] 非管理员 GET 返回 403（new，`webhook_rejects_non_admin` 通过）。
- [x] 非管理员 DELETE 返回 403（new，`webhook_rejects_non_admin` 通过）。
- [x] 全部拒绝之后，`mega_webhook` 行集合不变（new，`webhook_rejections_have_no_side_effects` 通过）。
- [x] 管理员 POST 创建成功（new，`webhook_admin_creates` 通过）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::webhook_router::'`（4 passed / 0 failed，含全部 4 个 `(new)` 具名用例：`webhook_rejects_anonymous`、`webhook_rejects_non_admin`、`webhook_rejections_have_no_side_effects`、`webhook_admin_creates`）
- [x] review 取证服务上执行 `curl -s -o /dev/null -w '%{http_code}' -X POST -H 'content-type: application/json' -d '{"target_url":"https://example.invalid/h","secret":"s","event_types":["all"]}' "$BASE/api/v1/webhooks"`，输出 `401`。
- [x] storage-only 取证后与基线 diff 为空（37 路由，SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60`）。
- [x] 按「响应码声明纯内存核验」管道执行 `curl --noproxy '*' -fsS "$BASE/api/openapi.json" | jq -e`，断言 review OpenAPI 中三个 webhook 操作都声明了 401 与 403（不落盘 spec，输出 `true`）。

**Dependencies:** BRH-22

**Implementation write set:** `src/api/router/webhook_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** `authz.md`、`authz.en.md` 登记管理员要求。破坏性：返回 401/403。

**Rollback mode:** `immutable-release`

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=webhook 管理鉴权; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=8/8; VER=4/8; landing=1; prod-files=1; scope=M; deps=BRH-22; writeset=序列化于 BRH-22; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-19: webhook 上线后复盘点

**Task type:** `audit`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** BRH-05 部署到全部实例后，接收并登记 DEP-BRH-01 运维对 BRH-28 至 BRH-05 窗口期新增 active webhook 的复盘盘点与停用处置结果（本卡为纯文档记录，不执行生产数据库写操作；生产停用与误停用按 `mega_webhook.id` 的幂等补偿恢复均由运维在 DEP-BRH-01 中承担）。唯一行为轴：webhook 存量复核。

**Out of scope:**
- 代码修改：永久非目标。
- 生产 webhook 停用操作及其误停用补偿恢复：由 `mega2 运维负责人` 在 DEP-BRH-01 中按 `mega_webhook.id` 执行与恢复，本卡只记录审计结论与变更索引。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 新建默认 active、仅投递 active 行及主键列（ER-02 2026-11-29T10:22Z 刷新） | `webhook_router.rs:122-136`；`webhook_storage.rs:104-121`；`src/callisto/mega_webhook.rs:7-19` |
| 前驱与运维豁免 | 前驱 `BRH-05` 已于 `7ec25261a77187d863b2e35a5e9e500ee503dd09` 本地提交（`REL-BRH-G12`，随 `BRH-33` `v0.45.0` 统一发布）；用户 `2026-11-29T02:32Z` 显式批准豁免 `DEP-BRH-01` 运维复盘盘点与生产停用确认，放行 `BRH-06` |

**Acceptance criteria:**

- [x] [WAIVED] 运维登记 BRH-05 版本已部署到全部实例（实例数与版本）（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`，且 `BRH-05` 属 `REL-BRH-G12` 成员由 `BRH-33` `v0.45.0` 统一发布）。
- [x] [WAIVED] 记录复盘点时的 active 行数（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] BRH-28 之后新增的 active 行已逐条核对（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 已登记运维在 DEP-BRH-01 中完成窗口期新增未核实 active webhook 停用的处置结论（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 已登记窗口期受影响的 `mega_webhook.id` 清单或运维变更单号（不含 `target_url`/`secret`）（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] 已登记置为 inactive 的复盘计数（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。

**Verification:**

- [x] [WAIVED] DEP-BRH-01 返回的部署确认已登记（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] [WAIVED] DEP-BRH-01 返回的计数与处置已登记（用户 `2026-11-29T02:32Z` 批准豁免 `DEP-BRH-01`）。
- [x] `libra status --short --branch` 相对开工前基线无本计划与 `plan-status.md` 以外的新增或修改（保留 GC-12 下开工前既有的 4 个他人未提交模板 v2.6 文件）。

**Dependencies:** BRH-05、DEP-BRH-01（2026-11-29T02:32Z 用户批准豁免）

**Deliverables:** 本计划的复盘点段落；`plan-status.md` 本卡行。

**Implementation write set:** 本计划、`plan-status.md`

**Release write set:** `N/A`

**Files likely touched:** 同上

**Docs and compatibility impact:** `N/A`（只读复盘点审计记录卡，不执行生产写操作，仅更新本计划与状态索引，无产品或文档契约变化）。

**Rollback mode:** `revert`（仅撤回本计划与 `plan-status.md` 的文档提交，不恢复生产 webhook 投递；生产侧误停用由运维按 DEP-BRH-01 登记的 `mega_webhook.id` 幂等补偿恢复 `active = true`，见「故障恢复矩阵」）

**Estimated scope:** `S`

**Version increment:** `N/A`

**Release boundary:** `no-release`（`plan release child of REL-BRH-G12`，窗口内仅本地提交不单独推送）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=audit; axis=webhook 上线后复盘点; recovery=revert 文档; complete=yes; self-contained=yes; AC=6/20; VER=3/20; landing=0; prod-files=0; scope=S; deps=BRH-05,DEP-BRH-01; writeset=序列化于 BRH-05; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-06: review 产品写要求认证身份

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 新增 `write_requester(state, headers, actor: Option<&LoginUser>, path)`：
- trunk 分支：调用 `authorize_trunk_api_write`。
- review 分支：`actor` 为空时返回 401，否则返回 `Some(username)`。

`trunk_write_requester` 保留为兼容 wrapper，语义与现状完全一致：trunk 下调用 `authorize_trunk_api_write`，review 下返回 `Ok(None)`。这样 `tag_router` 在本卡发布期间行为不变。

四个产品写 handler 增加 `MaybeWriteActor`，并在任何存储访问之前改为调用新 helper；`move_entry` 的两次路径检查都保留。

测试相关：
- `integration_api_write_trunk` 的 website 桩复制自 `tests/integration_git_ssh.rs:2908-2941`。
- 直接调用 handler 的既有 trunk 单测（`delete_entry_calls_trunk_write_requester`）只允许机械地补上 `MaybeWriteActor(None)` 参数，断言不变。

唯一行为轴：review 产品写身份。本卡拆出 BRH-14。

**Out of scope:**
- tag 写与 wrapper 删除：BRH-14。
- 作者归属：BRH-07。
- `path/provision`。
- trunk 用例的断言不得修改。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| helper 与调用点 | `preview_router.rs:122-135`、`:208-220`、`:518-528`、`:641-701` |
| review 匿名用例 | `integration_api_write_trunk.rs:1643-1665`、`:2304-2323` |
| 契约文档 | `directory-entry-api.md:370` |

**Acceptance criteria:**

- [x] review 匿名 create-entry 返回 401（new，`review_write_rejects_anonymous` 通过）。
- [x] review 匿名 delete-entry 返回 401（new，`review_write_rejects_anonymous` 通过）。
- [x] review 匿名 move-entry 返回 401（new，`review_write_rejects_anonymous` 通过）。
- [x] review 匿名 edit/save 返回 401（new，`review_write_rejects_anonymous` 通过）。
- [x] 上述拒绝之后 CL 数量不变（new，`review_write_rejection_keeps_cl_count` 通过）。
- [x] 上述拒绝之后默认分支 ref 不变（new，`review_write_rejection_keeps_ref` 通过）。
- [x] 既有 review 正向序列（delete/move 复用 CL）带会话运行通过（`delete_entry_review_uses_existing_cl_branch`、`move_entry_review_uses_existing_cl_branch` 均通过）。
- [x] review tag 写在本卡发布后行为与发布前一致（`tag_review_form_no_trunk_gate` 原样未改且通过）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::preview_router::'`（8 passed / 0 failed，含 `delete_entry_calls_trunk_write_requester`）
- [x] `source .env.test && cargo test -p mega2 --test integration_api_write_trunk -- --test-threads=1`（81 passed / 0 failed，含全部 3 个 `(new)` 用例：`review_write_rejects_anonymous`、`review_write_rejection_keeps_cl_count`、`review_write_rejection_keeps_ref`）
- [x] 逐函数列出 `libra diff` 中 `tests/integration_api_write_trunk.rs` 与 `preview_router.rs` 测试模块的改动：`preview_router.rs` 仅 `delete_entry_calls_trunk_write_requester` 机械补 `MaybeWriteActor(None)`（断言不变）；`integration_api_write_trunk.rs` 仅新增 `spawn_website_session_stub`、`EntryCase` 可选 `cookie`/`with_session_cookie`（`post`/`exchange` 仅在 `Some` 时附带 `Cookie`）、`fire_anonymous_review_product_writes` 与 3 个新 review 用例，以及为 2 个既有 review 用例（`delete_entry_review_uses_existing_cl_branch`、`move_entry_review_uses_existing_cl_branch`）挂载会话桩，所有 trunk 用例与断言零改动。
- [x] storage-only 取证后与基线 diff 为空（37 路由，SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60`）。
- [x] 在 review 取证服务上，以合法 JSON body 匿名发送 `POST "$BASE/api/v1/create-entry"`，返回 `401`。
- [x] `libra diff` 显示 `tag_review_form_no_trunk_gate` 函数体未改动（零命中）。

**Dependencies:** BRH-19

**Implementation write set:** `src/api/router/preview_router.rs`、`tests/integration_api_write_trunk.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/directory-entry-api.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `authz.md`、`authz.en.md`：说明需要会话或 PAT。
- `directory-entry-api.md:370`：改写对应描述，并把过时的 `preview_router.rs:475-485` 锚点刷新为实际 helper 行号（当前为 `518-528`）。
- 破坏性：review 匿名产品写返回 401；libra 指向 review 时须使用 PAT。

**Rollback mode:** `immutable-release`（降级指引见 ADR-BRH-08）

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=review 产品写身份; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=8/8; VER=6/8; landing=1; prod-files=1; scope=M; deps=BRH-19; writeset=序列化于 BRH-19; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-14: review tag 写要求认证身份，删除兼容 wrapper

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 本卡做三件事：
- `create_tag`、`delete_tag` 增加 `MaybeWriteActor`，改为调用 `write_requester`。
- 删除 `trunk_write_requester` wrapper。
- 直接调用的既有 trunk 单测只做机械修改：补上 `MaybeWriteActor(None)` 参数，并把测试名中的 `trunk_write_requester` 改为 `write_requester`，断言不变。

唯一行为轴：review tag 写身份。本卡自 BRH-06 拆出。

**Out of scope:** tag 读；trunk 断言不得修改。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 调用点与测试 | `tag_router.rs:13`、`:149`、`:170`、`:339`、`:400-500`；`preview_router.rs:641-646` |
| review 用例 | `integration_api_write_trunk.rs:2606-2620` |

**Acceptance criteria:**

- [x] review 匿名 create tag 返回 401（new，`review_tag_rejects_anonymous` 通过）。
- [x] review 匿名 delete tag 返回 401（new，`review_tag_rejects_anonymous` 通过）。
- [x] 拒绝后 `refs/tags` 不变（new，`review_tag_rejection_keeps_refs` 通过）。
- [x] 拒绝后 `git_tag` 行不变（new，`review_tag_rejection_keeps_rows` 同时验证 `git_tag` 与 `mega_tag` 行数不变）。
- [x] 既有 review tag 正向序列（`tag_review_form_no_trunk_gate`）带会话运行通过。
- [x] trunk 的 tag 用例集通过（`tag_create_unauth_401`、`tag_delete_unauth_401`、`tag_auth_none_write_ok`、`tag_write_path_scoped_token_403`、`tag_root_token_lifecycle`、`tag_path_isolation_same_name`、`tag_list_requires_query_keys` 全部通过）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::tag_router::'`（3 passed / 0 failed；另同步回归 `api::router::preview_router::` 8 passed / 0 failed）
- [x] `source .env.test && cargo test -p mega2 --test integration_api_write_trunk -- --test-threads=1`（84 passed / 0 failed，含全部 3 个 `(new)` 用例：`review_tag_rejects_anonymous`、`review_tag_rejection_keeps_refs`、`review_tag_rejection_keeps_rows`）
- [x] 零命中守卫：pattern `trunk_write_requester`，paths `src` 与 `docs/refactoring/directory-entry-api.md`（测试名与文档注释已同卡改名，`OK: zero hits`）。
- [x] storage-only 取证后与基线 diff 为空（37 路由，SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60`）。

**Dependencies:** BRH-06

**Implementation write set:** `src/api/router/tag_router.rs`、`src/api/router/preview_router.rs`、`tests/integration_api_write_trunk.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/directory-entry-api.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `authz.md`、`authz.en.md`：登记身份要求。
- `directory-entry-api.md:156`、`:370`、`:380-382`、`:385`、`:387`：清理已删除的 `trunk_write_requester` 提及（含 `:370`）并改写为 `write_requester` 与 review 身份要求（ER-06 门核对 `rg -n trunk_write_requester docs/refactoring/directory-entry-api.md` 为零命中）。
- 破坏性：review 匿名 tag 写返回 401；libra 与 libra-lvc02-main（`mega2_tag.rs`、`mega2_diag.rs`）指向 review 时须使用 PAT。

**Rollback mode:** `immutable-release`（降级指引见 ADR-BRH-08）

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=review tag 写身份; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=6/8; VER=4/8; landing=1; prod-files=2; scope=M; deps=BRH-06; writeset=序列化于 BRH-06; release=plan release child of REL-BRH-G12; split-from=BRH-06; exception=N/A`

### Task BRH-07: review 产品写作者取自认证身份

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 在 review 形态下，四个产品写 handler 调用服务之前，把载荷中的 `author_username` 覆盖为认证用户名。这样 CL 的创建/复用、`trigger_check` 与 commit binding 都使用认证身份。trunk 形态不变。唯一行为轴：review 产品写作者归属。本卡拆出 BRH-15、BRH-24。

**Out of scope:**
- 显式复用 CL 的校验：由 BRH-24 承接。
- binding 接口：由 BRH-15 承接。
- trunk 作者语义：永久非目标（ADR-BRH-02）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 作者取自请求体 | `editing.rs:201`、`:264-272`；`handler.rs:120`、`:251` |

**Acceptance criteria:**

- [x] 用户 A 在请求体写 `author_username=B`，所得 CL 的作者为 A（new，`review_author_is_actor` 通过）。
- [x] 同一请求的 commit binding 为 A（new，`review_binding_is_actor` 覆盖全部 4 个产品写路由通过）。
- [x] 用户 A 与 B 编辑同一路径时，各自得到自己的 CL（new，`review_two_users_separate_cls` 通过）。
- [x] trunk 形态下，请求体中的 `author_username` 仍写入 binding（new，`trunk_binding_keeps_author_username` 通过）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --test integration_api_write_trunk -- --test-threads=1`（88 passed / 0 failed，含全部 4 个 `(new)` 用例：`review_author_is_actor`、`review_binding_is_actor`、`review_two_users_separate_cls`、`trunk_binding_keeps_author_username`）
- [x] `libra diff --stat` 中不出现 `editing.rs` 与 `handler.rs`（`src/` 仅改动 `src/api/router/preview_router.rs`）。

**Dependencies:** BRH-14

**Implementation write set:** `src/api/router/preview_router.rs`、`tests/integration_api_write_trunk.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** 在 `authz.md`、`authz.en.md` 登记作者归属规则。破坏性：请求体中伪造的作者被忽略。

**Rollback mode:** `immutable-release`（降级指引见 ADR-BRH-08）

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=review 产品写作者归属; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=4/8; VER=2/8; landing=1; prod-files=1; scope=M; deps=BRH-14; writeset=序列化于 BRH-14; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-24: review 显式复用 CL 的 handler 预检与 trunk 豁免

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 在 review 形态下（`push_policy != Trunk`），`preview_router.rs` 的四个产品写入口对 `mode=TryReuse(Some(link))` 先做 handler 预检：
- 四个入口均校验目标 CL 满足 `username == actor.username` 与 `status == Open`；
- `save_edit` 同时复用既有公开函数 `subtree_ref_path`（`logic.rs:107`）与 `resolve_build_repo_root`（`code_edit/utils.rs:115`），并完全保持 `handler.rs:34-52` 的同一回落语义（`resolve_build_repo_root` 返回 `Err` 时回落到 `cl_root_path`，避免误拒），再校验目标 CL 满足 `path == build_repo_path`；
- `create-entry`/`delete-entry`/`move-entry` 的 `build_repo_path` 由 `editing.rs` 私有前缀查找（`editing.rs:280-540`）计算，不在路由层复制私有逻辑以免父目录尚不存在时误拒，其路径一致性校验统一放在 BRH-26 的 `commit_tree_update` 锁定复核中执行。

目标 CL 不存在时直接返回 **404**（`ApiError::not_found`，替代既有 `on_edit.rs:141-147` 未带前缀文本落为 500 的行为）；CL 存在但任一预检条件不满足即直接返回 **403**，不进入服务层，既不写 DB 行也不写对象存储。trunk 形态跳过本预检，仍忽略 `mode` 走 `land_api_tip_push`。

预检通过后至写盘前的并发关闭窗口及 `create/delete/move-entry` 的 `build_repo_path` 校验，由 BRH-26 的服务层 `SELECT … FOR UPDATE` 单事务复核闭合。唯一行为轴：review 显式复用预检。本卡自 BRH-07 拆出，并拆出 BRH-26。

**Out of scope:**
- 作者覆盖：由 BRH-07 承接。
- 预检通过后并发关闭与 `create/delete/move-entry` 的服务层单事务锁定复核：由 BRH-26 承接。
- trunk 形态写入语义：永久非目标（ADR-BRH-02）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 显式复用不做校验 | `ceres/model/git.rs:25-31`；`on_edit.rs:141-147` |
| 产品写 handler 入口 | `preview_router.rs:61-67`、`:122-135`、`:208-220`、`:499-528` |
| `save_edit` 路径推导与回落 | `src/ceres/api_service/mono_api_service/logic.rs:107`（`subtree_ref_path`）；`src/ceres/code_edit/utils.rs:115`（`resolve_build_repo_root`）；`src/ceres/api_service/mono_api_service/handler.rs:34-52`（错误回落到 `cl_root_path`） |
| 错误契约表 | `docs/refactoring/directory-entry-api.md:194-223`；`docs/errors.md:85-89` |
| trunk 忽略 `mode` | `editing.rs:231-253`；`handler.rs:153-177` |

**Acceptance criteria:**

- [x] 同用户、同 `build_repo_path`、open 状态的 `TryReuse(Some(link))` 编辑成功推进 CL head（new，`review_valid_explicit_reuse_advances_cl` 通过）。
- [x] A 以 `TryReuse(Some(<B 的 CL>))` 编辑时返回 403（new，`review_cross_user_reuse_rejected` 通过）。
- [x] `save_edit` 以 `build_repo_path` 不一致的 CL 复用时返回 403（new，`review_reuse_wrong_path_rejected` 通过）。
- [x] 以非 open 状态的 CL 复用时返回 403（new，`review_reuse_not_open_rejected` 通过）。
- [x] 跨用户复用被拒后，B 的 CL head 不变（new，`review_cross_user_reuse_keeps_head` 通过）。
- [x] 跨用户复用在预检阶段被拒后，对象存储中无新增对象（new，`review_cross_user_reuse_keeps_object_storage` 通过）。
- [x] review 形态下 `TryReuse(Some("nonexistent"))` 返回 404（new，`review_reuse_missing_cl_is_404` 通过）。
- [x] trunk 形态下携带 `TryReuse(Some("nonexistent"))` 仍正常落地（new，`trunk_ignores_try_reuse_mode` 通过，storage-only 不变量）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --test integration_api_write_trunk -- --test-threads=1`（96 passed / 0 failed，含全部 8 个 `(new)` 用例：`review_valid_explicit_reuse_advances_cl`、`review_cross_user_reuse_rejected`、`review_reuse_wrong_path_rejected`、`review_reuse_not_open_rejected`、`review_cross_user_reuse_keeps_head`、`review_cross_user_reuse_keeps_object_storage`、`review_reuse_missing_cl_is_404`、`trunk_ignores_try_reuse_mode`；其中对象存储用例对比请求前后本地对象根目录文件集合并确认新 blob OID 不存在；另同步回归 `api::router::preview_router::` 8/8 与双形态 OpenAPI 无漂移）
- [x] `libra diff --stat` 中不出现 `editing.rs`、`handler.rs`、`code_edit/` 与 `mono_storage.rs`（`src/` 仅改动 `src/api/router/preview_router.rs`）。

**Dependencies:** BRH-07

**Implementation write set:** `src/api/router/preview_router.rs`、`tests/integration_api_write_trunk.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/directory-entry-api.md`、`docs/errors.md`、`docs/errors.en.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `docs/manual/authz.md`、`docs/manual/authz.en.md`：登记显式复用预检规则（属主、open 状态及 `save_edit` 的 `build_repo_path` 校验）。
- `docs/refactoring/directory-entry-api.md`（`### 错误映射`，`:194-223`）与 `docs/errors.md`、`docs/errors.en.md`：新增 review 显式复用预检返回 404（CL 不存在）与 403（非属主/非 open/`save_edit` 路径不符）的错误契约条目，并说明与 BRH-26 服务层锁冲突 409 的有意区分。
- 破坏性：跨用户复用、路径不符或非 open 的复用返回 403。

**Rollback mode:** `immutable-release`（降级指引见 ADR-BRH-08）

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=review 显式复用预检; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=8/8; VER=2/8; landing=1; prod-files=1; scope=M; deps=BRH-07; writeset=序列化于 BRH-07; release=plan release child of REL-BRH-G12; split-from=BRH-07; exception=N/A`

### Task BRH-26: review 显式复用服务层单事务锁定复核与 `put_objects` 门控

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 闭合 BRH-24 预检通过后至写盘前的并发窗口，并在服务端权威 `build_repo_path` 算出之后统一校验全部产品写的显式复用路径一致性（含 `create-entry` 父目录尚不存在的场景）。在 review 形态（`push_policy != Trunk`）且 `mode=TryReuse(Some(link))` 的路径上（该分叉位置已登记于 GC-02）：

1. **服务层单事务锁定与门控（`editing.rs`、`handler.rs`）：** 在 `commit_tree_update` 与 `save_file_edit` 中，算出权威 `build_repo_path` 之后、调用 `save_blobs_with_txn` 之前开启 DB 事务 `txn`，先执行 `SET LOCAL lock_timeout = '5s'`（限定行锁等待上限，避免无界阻塞；若触发 PostgreSQL `SQLSTATE 55P03` 锁超时，按 `docs/errors.md:47` 与 `src/common/errors/api.rs:245` 既有约定映射为 `GitError::CustomError("[code:503] explicit CL reuse lock timeout; retry")` 返回 HTTP 503）再调用既有 `cl_storage.get_cl_for_update_in_txn(&link, &txn)`（`cl_storage.rs:287-298`）以 `SELECT … FOR UPDATE` 锁定 CL 行，复核属主、`build_repo_path` 与 open 状态。任一项不满足即回滚 `txn` 并返回 `GitError::CustomError("[code:409] explicit CL reuse conflict: ...")`，此时尚未调用任何对象写入或 DB 行写入。为使并发关闭故障注入可独立执行（G-05），在 `mono_api_service` 内部提供 `#[cfg(test)] pub(crate) fn set_before_reuse_lock_hook(...)` 测试钩子（仅用于进程内 `--lib` 单测，在 `begin_db_transaction` 之前触发以从独立连接关闭 CL 复现预检到加锁之间的竞态）。进程级集成测试 `tests/integration_api_write_trunk.rs` 启动独立 `CARGO_BIN_EXE_mega2` 子进程，直接针对真实的生产 `SET LOCAL lock_timeout = '5s'` 从独立测试 DB 连接持目标 CL 行锁超过 5 秒（如 6 秒）端到端验证 HTTP 503；禁止为缩短该测试耗时而新增任何生产环境变量或配置开关。
2. **端到端 409 错误传播（无需改动 `ApiHandler` trait 或 `preview_router.rs`）：** `ApiHandler` 的四个产品写方法签名固定返回外部 crate 类型 `Result<_, git_internal::errors::GitError>`（`src/ceres/api_service/mod.rs:135-159`、`handler.rs:25-29`），本卡沿用 `directory-entry-api.md:225-227` 与 `preview_router.rs:187` 既有的 `[code:409]` 编码错误约定（原因：不改动 `ApiHandler` trait 签名及 `ImportApiService` 等无关实现，遵循 `docs/errors.md:81` 兼容边界例外）。该错误经 `preview_router.rs:131`、`:191`、`:218`、`:506` 的既有 `?` 传播至 `ApiError::from`（`src/common/errors/api.rs:230-237`），自动映射为 **HTTP 409 Conflict** 并在响应前剥离 `[code:409]` 前缀（`api.rs:103`）。
3. **复用调用方事务的写入与 CL 推进：**
   - `src/jupiter/service/mono_service.rs` 新增 `save_blobs_with_txn(&self, commit_id, blobs, txn: Option<&DatabaseTransaction>)`，保持「先 `put_objects`、后 `batch_save_model_with_txn`」的单一事实源（既有 `save_blobs` 改为调用它并传 `None`）；
   - 锁定复核通过后，在同一 `txn` 内完成 `mono_service.save_blobs_with_txn(..., Some(&txn))`、`mono_storage.batch_save_model_with_txn(save_trees, Some(&txn))`（`base_storage.rs:174-185`）与 `mono_storage.save_mega_commits(..., Some(&txn))`（`mono_storage.rs:1652-1664`），随后调用新增的 `CodeEditService::update_existing_cl_in_txn` 在同一 `txn` 内推进 CL 并提交 `txn`；
   - `mono_storage.rs` 新增 `get_commit_by_hash_in_txn(&self, hash, txn)`；`code_edit/model.rs` 新增 `collect_cl_chain_in_txn` 与 `update_existing_cl_in_txn`（在调用方 `&txn` 内读取未提交的新 commit 与链并执行全部 MC-04/CLB-15 更新，不再自开内层事务从而避免锁等待；既有 `update_existing_cl` 保留为薄包装供其它路径使用）；`on_edit.rs` 接入已锁定 CL 与 `&txn` 的显式复用入口。

关于对象存储残留：由于锁定复核先于 `save_blobs_with_txn`，被拒绝的复用请求（含预检通过后的并发关闭与路径不符）不产生任何孤儿 blob。仅当复核通过且 `put_objects` 成功后、后续 DB 提交意外失败时，对象存储中才可能留下未被引用的内容寻址 Git raw blob（与既有 `save_blobs` 失败语义一致）；`src/ceres/snapshot/retention.rs:11-16` 与 `runtime.rs:307-310` 明确不删除 Git raw blob，该极低频异常残余作为可接受运营风险登记于「故障恢复矩阵」与「风险登记」，不宣称由既有 GC 自动回收。

唯一行为轴：review 显式复用服务层锁校验。本卡自 BRH-24 拆出。

**Out of scope:**
- handler 预检：由 BRH-24 承接。
- Git raw blob 的通用离线 GC：永久非目标（见 `retention.rs:11-16`），本卡不新增 GC 子系统。
- `scripts/authz_write_points_guard.sh` 的 `EXPECTED` allowlist 维护：由 `DEFER-BRH-10` 承接（该脚本未接入 CI 且现行树已有漂移）。
- trunk 形态写入语义：永久非目标（ADR-BRH-02）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `ApiHandler` 返回 `GitError` 与 `[code:409]` 映射 | `src/ceres/api_service/mod.rs:135-159`；`preview_router.rs:131`、`:187-191`、`:218`、`:506`；`src/common/errors/api.rs:103`、`:230-245`；`docs/refactoring/directory-entry-api.md:225-227`；`docs/errors.md:81` |
| 持久化顺序与 trunk 分支 | `editing.rs:213-253`、`:264-272`；`handler.rs:124-177`、`:188-196` |
| `update_existing_cl` 事务外读 commit 且自开事务 | `src/ceres/code_edit/model.rs:38-73`、`:217-268` |
| 既有事务原语与 `save_blobs` | `cl_storage.rs:287-298`（`get_cl_for_update_in_txn`）；`base_storage.rs:174-185`（`batch_save_model_with_txn`）；`mono_storage.rs:1652-1695`；`mono_service.rs:306-317` |
| snapshot retention 不删 Git raw blob | `src/ceres/snapshot/retention.rs:11-16`；`src/ceres/snapshot/runtime.rs:307-310` |

**Acceptance criteria:**

- [x] 锁定事务内正常显式复用推进 CL head（new，`service_valid_explicit_reuse_in_txn` 通过，覆盖 `commit_tree_update` 与 `save_file_edit` 双路径）。
- [x] `update_existing_cl_in_txn` 在调用方事务内基于未提交新 commit 更新 CL（new，`update_existing_cl_in_txn_sees_uncommitted_commit` 通过，含事务外不可见正向见证）。
- [x] 预检通过后、事务锁定前 CL 被并发关闭时，服务层返回带 `[code:409]` 前缀的 `GitError`（new，故障注入，`reuse_rejected_when_cl_closed_concurrently` 通过，覆盖 `create_monorepo_entry` 与 `save_file_edit`）。
- [x] 并发关闭导致拒绝后，对象 DB 行数不变（new，`concurrent_close_rejection_keeps_object_rows` 通过）。
- [x] 并发关闭导致拒绝后，对象存储中无新增对象（new，`concurrent_close_rejection_keeps_object_storage` 通过，含分片路径正向见证与本地对象根文件集合零增量断言）。
- [x] `create-entry` 在父目录尚不存在且目标 CL 的 `build_repo_path` 不符时，经真实 HTTP `POST /api/v1/create-entry` 返回剥离前缀后的 HTTP 409 响应（new，`http_create_entry_missing_parents_wrong_path_returns_409` 通过，零 DB 与对象写入）。
- [x] 另一连接持目标 CL 的 `FOR UPDATE` 行锁超过锁超时阈值（`55P03`）时，显式复用经真实 HTTP 入口返回剥离前缀后的 HTTP 503 响应（new，`http_reuse_lock_timeout_returns_503` 通过，实测等待真实生产 5s `lock_timeout`，零测试开关）。
- [x] 锁超时返回 503 后，对象 DB 行数不变（new，`http_reuse_lock_timeout_keeps_object_rows` 通过，并校验本地对象根零新增对象）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'ceres::api_service::mono_api_service::'`（127 passed / 0 failed，含全部 4 个 `(new)` 用例：`service_valid_explicit_reuse_in_txn`、`reuse_rejected_when_cl_closed_concurrently`、`concurrent_close_rejection_keeps_object_rows`、`concurrent_close_rejection_keeps_object_storage`；对象存储用例校验被拒后 `new_blob` 分片 OID 不存在且本地对象根目录文件集合不变）
- [x] `source .env.test && cargo test -p mega2 --lib 'ceres::code_edit::'`（15 passed / 0 failed，含 `(new)` 用例 `update_existing_cl_in_txn_sees_uncommitted_commit` 与全部既有 MC-04/CLB-15 用例）
- [x] `source .env.test && cargo test -p mega2 --test integration_api_write_trunk -- --test-threads=1`（99 passed / 0 failed，含 3 个 `(new)` 端到端真实 HTTP 用例：`http_create_entry_missing_parents_wrong_path_returns_409`、`http_reuse_lock_timeout_returns_503`、`http_reuse_lock_timeout_keeps_object_rows`，其中 409 与 503 均校验响应体不含 `[code:…]` 前缀且实测真实生产 5s `lock_timeout`、不新增任何生产测试开关，并回归 `trunk_ignores_try_reuse_mode` 验证 ADR-BRH-02）

**Dependencies:** BRH-24

**Implementation write set:**
- 代码：`src/ceres/code_edit/model.rs`、`src/ceres/code_edit/on_edit.rs`、`src/ceres/api_service/mono_api_service/editing.rs`、`src/ceres/api_service/mono_api_service/handler.rs`、`src/jupiter/storage/mono_storage.rs`、`src/jupiter/service/mono_service.rs`
- 测试：`tests/integration_api_write_trunk.rs`
- 文档：`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/directory-entry-api.md`、`docs/errors.md`、`docs/errors.en.md`
- 其它：本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `docs/manual/authz.md`、`docs/manual/authz.en.md`：补充并发关闭与路径复核冲突由服务层行锁复核并返回 409 Conflict。
- `docs/refactoring/directory-entry-api.md`（`### 错误映射`，`:194-223`）与 `docs/errors.md`、`docs/errors.en.md`：登记 review 显式复用锁冲突 409 与锁超时 503（`SQLSTATE 55P03`）契约，说明与 BRH-24 路由预检 403 的有意区分，并记录沿用 `[code:409]`/`[code:503]` 编码前缀的边界原因（`ApiHandler` 返回外部 `GitError`，`ApiError` 自动映射并剥离前缀）。
- 破坏性：预检通过后并发关闭或路径不符的显式复用请求经 HTTP 入口固定返回 409 Conflict 而非写入目标 CL。

**Rollback mode:** `immutable-release`（降级指引见 ADR-BRH-08）

**Performance budget:** 单次显式复用编辑期间，目标 CL 行的 `SELECT … FOR UPDATE` 行锁带 `SET LOCAL lock_timeout = '5s'` 有界等待，锁跨越该次编辑的 `save_blobs_with_txn` 与同事务 DB 写入；行锁粒度为单条 CL（不阻塞其它 CL 或 trunk），且被拒路径在调用 `put_objects` 之前立即释放锁。

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=review 显式复用服务层锁校验; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=4; prod-files=6; scope=M; deps=BRH-24; writeset=序列化于 BRH-24; release=plan release child of REL-BRH-G12; split-from=BRH-24; exception=N/A`

### Task BRH-15: binding 接口收口为管理员

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** `PUT /commits/{sha}/binding` 改用 `WriteActor` + `ensure_admin`，鉴权先于读写。该路由只在 review 挂载。唯一行为轴：binding 管理鉴权。本卡自 BRH-07 拆出。

**Out of scope:** binding 的存储语义。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 无鉴权 | `commit_router.rs:30`、`:38`、`:52-75` |

**Acceptance criteria:**

- [x] 匿名请求返回 401（new，`binding_rejects_anonymous` 通过，覆盖无凭据与非法 Bearer）。
- [x] 非管理员请求返回 403（new，`binding_rejects_non_admin` 通过，覆盖普通用户 cookie 会话与 Mono PAT）。
- [x] 拒绝之后 binding 不变（new，`binding_rejection_keeps_row` 通过，401 与 403 拒绝后既有 `commit_auths` 行不变）。
- [x] 管理员修改成功（new，`binding_admin_updates` 通过，覆盖管理员 cookie 会话与 Mono PAT 更新）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::commit_router::'`（4 passed / 0 failed，含全部 4 个 `(new)` 用例：`binding_rejects_anonymous`、`binding_rejects_non_admin`、`binding_rejection_keeps_row`、`binding_admin_updates`）
- [x] review 取证服务上执行 `curl -s -o /dev/null -w '%{http_code}' -X PUT -H 'content-type: application/json' -d '{"username":"x","is_anonymous":false}' "$BASE/api/v1/commits/0000000000000000000000000000000000000000/binding"`，输出 `401`（实测 `ANON_PUT_BINDING_HTTP=401`）。
- [x] 按「响应码声明纯内存核验」管道执行 `curl --noproxy '*' -fsS "$BASE/api/openapi.json" | jq -e '.paths["/api/v1/commits/{sha}/binding"].put.responses | (has("401") and has("403"))'`，输出 `true`（不落盘 spec；另核验 storage-only 37 路由 SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60` diff 为空）。

**Dependencies:** BRH-26

**Implementation write set:** `src/api/router/commit_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** `authz.md`、`authz.en.md` 登记管理员要求。破坏性：返回 401/403。

**Rollback mode:** `immutable-release`

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=binding 管理鉴权; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=4/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=BRH-26; writeset=序列化于 BRH-26; release=plan release child of REL-BRH-G12; split-from=BRH-07; exception=N/A`

### Task BRH-08: 删除 `POST /cl/{link}/merge-no-auth`

**Task type:** `removal`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 删除路由、守卫映射、守卫与 enforcement 中的相关用例，以及 `merge.rs` 中仅服务于匿名合并的分支（如有）。集成用例改为带桩会话调用 `/merge`。唯一行为轴：匿名合并入口。

**Out of scope:** `/merge` 的授权。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 路由 | `cl_router.rs:45`、`:801-840` |
| 守卫 | `guarded_endpoints.json:10`；`cedar_guard.rs:687`、`:839-845`；`http_enforcement.rs:516-532` |
| 集成 | `integration_git_ssh.rs:2585`、`:2908-2941`；`integration_git_cli.rs:374`、`:440-467`、`:2858` |

**Acceptance criteria:**

- [x] review 运行时路由中没有 `merge-no-auth`（100 路由，SHA-256 `910a17a46bd88a6eb6c4b284b43d6a56546db1e1a2be507675438a5728dac96d`，相对 BRH-07 仅减 `-POST /api/v1/cl/{link}/merge-no-auth`）。
- [x] 该路径返回 404（new `retired_anonymous_merge_route_is_404` 通过，含活跃 `/cl/{link}/merge` 正向见证）。
- [x] `guarded_endpoints.json` 中没有该映射（`/{link}/merge-no-auth` 已删除）。
- [x] `integration_git_ssh` 中的原场景改走 `/merge` 并通过（40 passed / 0 failed）。
- [x] `integration_git_cli` 中的原场景改走 `/merge` 并通过（66 passed / 0 failed）。
- [x] `/merge` 的既有用例集通过（`contract::policy::guard::` 41/41 含 `merge_role_matrix`）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::cl_router::'`（15 passed / 0 failed，含 `(new)` 用例 `retired_anonymous_merge_route_is_404`）
- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::guard::'`（41 passed / 0 failed）
- [x] `source .env.test && cargo test -p mega2 --test integration_git_ssh -- --test-threads=1`（40 passed / 0 failed）
- [x] `source .env.test && cargo test -p mega2 --test integration_git_cli -- --test-threads=1`（66 passed / 0 failed）
- [x] allowlist 守卫：`rg -n "merge-no-auth|merge_no_auth" src tests` 仅命中唯一 1 行（`src/api/router/cl_router.rs:2746` `.uri("/cl/ABC123/merge-no-auth")`）。
- [x] review 取证后，在内存中对脱敏路由输出 `$ROUTES` 执行零命中守卫（`printf '%s\n' "$ROUTES" | rg -n 'merge-no-auth'` 返回 1，`REVIEW_MERGE_NO_AUTH_ZERO_HIT=OK`；另核验 storage-only 37 路由 SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60` diff 为空）。

**Dependencies:** BRH-15；DEP-BRH-04（2026-11-29T02:32Z 用户批准豁免）

**Implementation write set:**
- 代码：`src/api/router/cl_router.rs`、`src/contract/policy/guard/guarded_endpoints.json`、`src/contract/policy/guard/cedar_guard.rs`、`src/ceres/api_service/mono_api_service/merge.rs`
- 测试：`src/contract/policy/guard/http_enforcement.rs`、`tests/integration_git_ssh.rs`、`tests/integration_git_cli.rs`
- 文档：`docs/manual/authz.md`、`authz.en.md`、`docs/refactoring/contract.md`、`integration.md`、`trunk-push.md`、`docs/errors.md`、`errors.en.md`
- 记账：本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `authz.md`、`authz.en.md`、`contract.md`：删除对该接口的描述。
- `integration.md`：覆盖矩阵中登记 `integration_git_ssh`、`integration_git_cli` 改用 `/merge` 的场景（该文件当前未提及 merge-no-auth）。
- `trunk-push.md:220`、`:1043-1044`、`:1111`、`:1705`：注明已删除。
- `errors.md`、`errors.en.md`：删除相关条目，若无则登记 `N/A`。
- 破坏性：返回 404。

**Rollback mode:** `immutable-release`

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=removal; axis=匿名合并入口; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=6/8; VER=6/8; landing=3; prod-files=4; scope=M; deps=BRH-15,DEP-BRH-04; writeset=序列化于 BRH-15; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-09: merge-queue `add`/`retry` 要求认证身份

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 两个 handler 把 `OptionalSessionUser` 换成 `WriteActor`，鉴权先于入队。该路由只在 review 挂载。唯一行为轴：merge-queue 请求者身份。

**Out of scope:** 与 `/merge` 的授权对齐（`DEFER-BRH-02`）；返回 410 的接口；只读接口。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 接受匿名 | `merge_queue_router.rs:54-59`、`:209-213` |
| 契约文档 | `integration.md:478`；`contract.md:263` |

**Acceptance criteria:**

- [x] 匿名 `add` 返回 401（替换 `add_accepts_an_anonymous_request_and_records_null` 为 `add_rejects_anonymous`，通过）。
- [x] 匿名 `retry` 返回 401（new，`retry_rejects_anonymous` 通过）。
- [x] 拒绝之后队列行数不变（new，`queue_rejection_keeps_rows` 通过，覆盖空队列与已有队列行两种场景）。
- [x] 带身份时请求者为该用户名（`add_records_the_session_requester` 与 `retry_records_the_session_requester` 通过）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::merge_queue_router::'`（6 passed / 0 failed，含 `(new)` 用例：`add_rejects_anonymous`、`retry_rejects_anonymous`、`queue_rejection_keeps_rows`，以及 `add_records_the_session_requester`、`retry_records_the_session_requester`、`queue_add_uses_push_queue_not_merge_queue_table`）
- [x] 零命中守卫：`rg -n "OptionalSessionUser" src/api/router/merge_queue_router.rs` 返回 1（`ZERO_HIT_OPTIONAL_SESSION=OK`）。
- [x] 按「响应码声明纯内存核验」管道执行 `curl --noproxy '*' -fsS "$BASE/api/openapi.json" | jq -e '(.paths["/api/v1/merge-queue/add"].post.responses | has("401")) and (.paths["/api/v1/merge-queue/retry/{cl_link}"].post.responses | has("401"))'`，通过（`EXTRA_JQ=PASS`，不落盘 spec；review 100 路由与 storage-only 37 路由 diff 均为空）。

**Dependencies:** BRH-08

**Implementation write set:** `src/api/router/merge_queue_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/integration.md`、`docs/refactoring/contract.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `authz.md`、`authz.en.md`：登记身份要求。
- `integration.md:478`、`contract.md:263`：改写对应描述，保留 NULL 历史行的指引。
- 破坏性：返回 401。

**Rollback mode:** `immutable-release`

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=merge-queue 请求者身份; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=4/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=BRH-08; writeset=序列化于 BRH-08; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-12: `POST /repo/clone` 收口为管理员

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** 在 `sync_third_party_repo` 之前加上 `WriteActor` + `ensure_admin`。唯一行为轴：repo/clone 管理鉴权。

**Out of scope:** 导入逻辑。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 无鉴权 | `repo_router.rs:13-43`；只在 review 挂载（`api_router.rs:53`） |

**Acceptance criteria:**

- [x] 匿名请求返回 401（new，`clone_rejects_anonymous` 通过，覆盖无凭据与非法 Bearer）。
- [x] 非管理员请求返回 403（new，`clone_rejects_non_admin` 通过，覆盖普通用户 cookie 会话与 Mono PAT）。
- [x] 拒绝之后 `import_dir` 相关行不变（new，`clone_rejection_keeps_rows` 通过，验证 `git_repo` 与 `import_refs` 行数不变）。
- [x] 在 `env_lock` 隔离下设置 `HTTPS_PROXY=http://127.0.0.1:1` 注入立即可达拒绝代理后，管理员请求返回的错误既不是 401 也不是 403（new，`clone_admin_passes_auth` 通过，不改动 `branch.rs:379` 且不依赖真实网络超时）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::repo_router::'`（4 passed / 0 failed，含全部 4 个 `(new)` 用例：`clone_rejects_anonymous`、`clone_rejects_non_admin`、`clone_rejection_keeps_rows`、`clone_admin_passes_auth`）
- [x] review 取证服务上执行 `curl -s -o /dev/null -w '%{http_code}' -X POST -H 'content-type: application/json' -d '{"owner":"o","repo":"r","path":"/third-party/x"}' "$BASE/api/v1/repo/clone"`，输出 `401`（实测 `ANON_POST_REPO_CLONE_HTTP=401`）。
- [x] 按「响应码声明纯内存核验」管道执行 `curl --noproxy '*' -fsS "$BASE/api/openapi.json" | jq -e '.paths["/api/v1/repo/clone"].post.responses | (has("401") and has("403"))'`，输出 `true`（不落盘 spec；另核验 storage-only 37 路由 SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60` diff 为空）。

**Dependencies:** BRH-09

**Implementation write set:** `src/api/router/repo_router.rs`、`docs/manual/authz.md`、`authz.en.md`、`docs/errors.md`、`errors.en.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `authz.md`、`authz.en.md`：登记管理员要求。
- `docs/errors.md:160`、`docs/errors.en.md:160`：在该行末句提及 `POST /api/v1/repo/clone` 处补充说明 401/403 鉴权拒绝先于该路径逻辑返回。
- 破坏性：返回 401/403。

**Rollback mode:** `immutable-release`

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=repo/clone 管理鉴权; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=4/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=BRH-09; writeset=序列化于 BRH-09; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-13: review artifacts 写要求认证身份

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已随 `BRH-33` `v0.45.0` / `daeb8282` 推送至 `origin/main`，待远端 D 完结）

**Description:** `authorize_artifacts_write` 增加 `actor: Option<&LoginUser>`：
- `push_auth` 未设置且 `actor` 为空时返回 401；
- `push_auth` 已设置时保持原有 token 校验。

三个写 handler 增加 `MaybeWriteActor`。唯一行为轴：review artifacts 写身份。

**Out of scope:** 读接口；按仓库授权。直接调用 handler 的既有 trunk 单测（`artifact_writes_call_trunk_write_gate`）允许机械地补上 `MaybeWriteActor(None)` 参数，断言不变。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 放行逻辑与调用点 | `artifacts_router.rs:55-75`、`:401-408`、`:434-441`、`:468-476` |

**Acceptance criteria:**

- [x] review 匿名 batch 返回 401（new，`review_artifact_writes_reject_anonymous` 通过）。
- [x] review 匿名 commit 返回 401（new，`review_artifact_writes_reject_anonymous` 通过）。
- [x] review 匿名对象上传返回 401（new，`review_artifact_writes_reject_anonymous` 通过，含非法 Bearer 401）。
- [x] 拒绝之后 artifact 集数量不变（new，`review_artifact_rejection_keeps_sets` 通过，`artifact_sets` 与 `artifact_objects` 行数不变）。
- [x] 拒绝之后对象存储中没有新增对象（new，`review_artifact_rejection_keeps_objects` 通过，含本地对象存储正向见证与递归文件集零增量断言）。
- [x] review 带会话执行 batch、upload 后，最终 commit 返回成功（new，`review_artifact_flow_with_session` 通过，`status == "ok"` 且 `missing_objects` 为空）。
- [x] storage-only token 用例 `artifact_writes_call_trunk_write_gate` 通过（及 `artifacts_storage_only_token_lifecycle` 1/1 通过）。
- [x] storage-only `push_auth=none` 下匿名 artifacts 完整写入流程（batch→upload→commit）返回成功（new，`artifacts_push_auth_none_allows_anonymous_writes` 通过）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::artifacts_router::'`（8 passed / 0 failed，含全部 5 个 `(new)` 用例：`review_artifact_writes_reject_anonymous`、`review_artifact_rejection_keeps_sets`、`review_artifact_rejection_keeps_objects`、`review_artifact_flow_with_session`、`artifacts_push_auth_none_allows_anonymous_writes` 及 `artifact_writes_call_trunk_write_gate`）
- [x] `source .env.test && cargo test -p mega2 --test integration_api_write_trunk -- artifacts_storage_only_token_lifecycle --test-threads=1`（1 passed / 0 failed）
- [x] review 取证服务上，对内存提取的脱敏路由输出 `$ROUTES` 中唯一匹配 `POST /api/v1/repos/{repo}/artifacts/batch`（`BATCH_ROUTE_MATCHES=1`）的路径（`{repo}` 取 `demo`）匿名发送合法 JSON 的 POST，返回 `401`（`ANON_ARTIFACTS_BATCH_HTTP=401`）。
- [x] 按「响应码声明纯内存核验」管道执行 `curl --noproxy '*' -fsS "$BASE/api/openapi.json" | jq -e`，断言 review 运行时 `/api/openapi.json` 中三个写操作（`batch` / `commit` / `objects/{oid}` PUT）均声明了 401（`OPENAPI_ARTIFACTS_401=true`，不落盘 spec）。
- [x] storage-only 取证后与基线 diff 为空（37 路由，SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60`，`STORAGE_ONLY_DIFF=EMPTY`）。

**Dependencies:** BRH-12

**Implementation write set:** `src/api/router/artifacts_router.rs`、`docs/manual/authz.md`、`authz.en.md`、`docs/refactoring/libra.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `authz.md`、`authz.en.md`：登记身份要求。
- `libra.md:31`：改写对应描述。
- 破坏性：返回 401。

**Rollback mode:** `immutable-release`

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=review artifacts 写身份; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=8/8; VER=5/8; landing=1; prod-files=1; scope=M; deps=BRH-12; writeset=序列化于 BRH-12; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-20: review LFS 鉴权身份改用安全的唯一 owner 查询

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已推提交（`daeb8282`） `4f848c5`，ER-05 `PASS`）

**Description:** `lfs_authenticated_user` 由 `enforce_lfs_access` 调用，覆盖 review 形态下的全部认证 LFS 操作：upload batch、非匿名 download batch（`anonymous_access=false`）、非匿名 lock 读取与校验（`GET /locks`、`POST /locks/verify`）以及 lock 写操作（`POST /locks`、`POST /locks/{id}/unlock`）（`lfs_router.rs:208-219`、`:272-302`、`:331`、`:371`、`:410`、`:457`、`:509`）。

本卡将 `lfs_authenticated_user` 中的用户 PAT 校验改用 BRH-18 复用的单一安全查询（`authenticate_traces_access_token`；`limit 2`、唯一非空 owner、`NoSubscriber` 屏蔽 SQL 调试输出），并向 upload batch 调用方返回解析出的用户名供 BRH-23 签发授权使用。重复 owner 的异常 PAT 在上述全部 review LFS 操作中统一返回 401；Basic（密码为 PAT）与 Bearer 两种方式保留；storage-only 的静态 push token 路径（`enforce_trunk_lfs_access`）不变。唯一行为轴：review LFS 身份安全查询。本卡拆出 BRH-23。

**Out of scope:**
- 上传授权签发与校验：由 BRH-23、BRH-25 承接。
- storage-only push token：永久非目标（ADR-BRH-02）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| LFS 认证入口与受覆盖操作 | `lfs_router.rs:188-221`（`lfs_authenticated_user` 改用 `authenticate_traces_access_token`）、`:282-304`（`enforce_lfs_access -> Result<Option<String>, Box<Response<Body>>>`）、`:333-335`、`:373-375`、`:412-414`、`:459-461`、`:511-514` |
| 不安全与安全的 PAT 查询 | `user_storage.rs:81-108`（`limit 2`、唯一非空 owner、`NoSubscriber`）；已移除 `lfs_router.rs` 对 `login_user_from_mono_access_token` 的导入与调用 |
| ER-06 同卡文档核对 | `docs/manual/authz.md:59`、`docs/manual/authz.en.md:59` 已同步登记 review LFS 唯一非空 owner PAT 要求、重复 owner 返回 401 及 debug 日志不落 PAT 明文 |
| A/B、fmt/clippy、ER-04 与 ER-05 实测（2026-11-29T16:49Z） | `cargo fmt --check` exit 0；`cargo clippy --all-targets --all-features -- -D warnings` 0 警告；`api::router::lfs_router::` 31/31（含全部 6 个 `(new)` 用例）；`integration_git_lfs -- --test-threads=1` 7/7；ER-04 review LFS smoke（`local`）`10 passed, 0 failed`（含 `PASS: HTTP LFS push and clone`）；ER-04 storage-only LFS smoke（`local`）`1 passed, 0 failed (0 skipped)`（`PASS: HTTP LFS push and pull (trunk)`）；双形态运行时 OpenAPI review 100 路由（`910a17a4…`）与 storage-only 37 路由（`f8c9e0b8…`）diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 2 P2，已采纳 P2 #1 行号校准） |

**Acceptance criteria:**

- [x] review 下以 Basic 携带有效 PAT 的 upload batch 解析出对应 owner（new）。
- [x] review 下以 Bearer 携带有效 PAT 的 upload batch 解析出对应 owner（new）。
- [x] 同一 token 对应两个 owner 时，upload batch 返回 401（new）。
- [x] `anonymous_access=false` 下，重复 owner PAT 访问 download batch 返回 401（new）。
- [x] 重复 owner PAT 执行 LFS lock 写操作（`POST /locks`）返回 401（new）。
- [x] debug 级 tracing 捕获的日志中不出现 PAT 明文（new）。
- [x] storage-only push token 的既有用例集通过。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::lfs_router::'`（含 `(new)` 用例：`lfs_basic_pat_resolves_owner`、`lfs_bearer_pat_resolves_owner`、`lfs_upload_batch_duplicate_pat_is_401`、`lfs_download_batch_duplicate_pat_is_401`、`lfs_lock_duplicate_pat_is_401`、`lfs_pat_not_logged`）
- [x] `source .env.test && cargo test -p mega2 --test integration_git_lfs -- --test-threads=1`

> ER-04 全局表面门（不计入本卡 Verification 条目）：本卡改动 `src/api/router/lfs_router.rs`，验收时按「执行检查必备需求·ER-04」另行执行 review 与 storage-only 两个 LFS smoke 及双形态运行时 OpenAPI 取证。

**Dependencies:** BRH-13

**Implementation write set:** `src/api/router/lfs_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** 在 `authz.md`、`authz.en.md` 登记 review LFS 认证（batch 读写与 locks）要求 PAT 具备唯一非空 owner，重复 owner 凭据返回 401 且 PAT 明文不写入 debug 日志。合法唯一 owner 凭据行为不变；因改变了重复 owner 凭据的公开 HTTP 响应，按 G-04 计为 `M`（数据异常修复，按 patch 发布）。

**Rollback mode:** `immutable-release`（降级指引见 ADR-BRH-08）

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `patch` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=review LFS 身份安全查询; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=7/8; VER=2/8; landing=1; prod-files=1; scope=M; deps=BRH-13; writeset=序列化于 BRH-13; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-23: review LFS batch 签发上传授权

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已推提交（`daeb8282`） `4a0a3a2`，ER-05 `PASS`）

**Description:** 本卡只作用于 review 形态，判定条件与 `enforce_lfs_access` 一致，为 `is_review = (push_policy != PushPolicy::Trunk)`（`lfs_router.rs:286-289`），由 `lfs_router.rs` 作为显式参数传给 `handler::lfs_process_batch`（该分叉点已登记于 GC-02）。

同时将内部辅助函数 `handler::lfs_upload_url`（`handler.rs:668-684`，当前仅返回 `String`）改为返回区分是否回落的结构（如 `LfsUploadTarget { url: String, is_fallback: bool }`），供本卡签发授权与后续 BRH-29 判定回落上限共用。当 `is_review == true` 且 upload action 回落到 mega2 自身（`is_fallback == true`，即 `signed_url` 返回 `None`、URL 为 `{host}/info/lfs/objects/{oid}`）时，batch 生成 32 字节随机授权，通过 action `header` 中的 `X-Mega-LFS-Upload-Grant` 返回，并把该回落 upload `Link.expires_at`（`src/ceres/lfs/lfs_structs.rs:176-190`，默认 24 小时）同步设为与授权一致的 `Utc::now() + 3600s`（避免客户端看到已过期授权仍显示有效的 action）：
- **存储：** Redis 经 `state.git_object_cache.connection` 访问，以授权的 SHA-256 为键，记录 `{oid, size, username}`（username 来自 BRH-20），TTL 3600 秒。
- **批量写入：** 同一 batch 内的多个授权用 pipeline 一次写入。
- **trunk（storage-only）不变：** `is_review == false` 时不签发授权 header，也不改写 `expires_at`。

同时在 `lfs_router.rs` 中定义共享的脱敏授权类型与 header 解析 helper（`Debug`/`Display` 固定输出 `[REDACTED]`），供 BRH-25 的 PUT 校验直接复用，确保签发端与 PUT 端均不输出明文授权。本卡只签发授权（纯增量变化），PUT 校验由 BRH-25 承接，回落 batch 32 MiB 体积上限由 BRH-29 承接，PUT 解压缩旁路与 415 拒绝由 BRH-30 承接，PUT `Content-Length` 帧校验由 BRH-32 承接，PUT 定长预分配与进程内 413 防线由 BRH-31 承接。唯一行为轴：review 回落上传授权签发。本卡自 BRH-20 拆出，并拆出 BRH-25。

**Out of scope:**
- PUT 授权校验：由 BRH-25 承接。
- 回落 batch 体积上限（32 MiB）：由 BRH-29 承接；PUT 解压缩旁路与 415 拒绝：由 BRH-30 承接；PUT `Content-Length` 帧校验：由 BRH-32 承接；PUT 定长预分配与进程内 413 防线：由 BRH-31 承接。
- storage-only：永久非目标（ADR-BRH-02）。
- 签名 URL 直传路径：不签发授权，属永久非目标。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 上传 URL 回落与 `BatchProcessResult` | `src/ceres/lfs/handler.rs:203-348`（`LfsUploadTarget { url, is_fallback }`、`BatchProcessResult { response, fallback_upload_indices }`、`lfs_process_batch(..., is_review: bool)`）、`:700-722`（`lfs_upload_url -> Result<LfsUploadTarget, MegaError>`） |
| 脱敏授权类型、解析器与单 pipeline 签发 | `src/api/router/lfs_router.rs:81-192`（`LFS_UPLOAD_GRANT_HEADER`、`LFS_UPLOAD_GRANT_TTL_SECS=3600`、`RedactedLfsUploadGrant` `Debug`/`Display="[REDACTED]"`、`LfsUploadGrantRecord { oid, size, username }`、`lfs_upload_grant_redis_key`、`parse_lfs_upload_grant_header`、`issue_review_fallback_upload_grants` 单 `redis::pipe()` 批量 `SET EX 3600` 并同步 `Link.expires_at = Utc::now() + 3600s`）、`:628-664`（`lfs_process_batch` 传 `is_review = push_policy != PushPolicy::Trunk`） |
| ER-06 同卡文档核对 | `N/A`（按本卡 `Docs and compatibility impact`：仅在 review 回落 upload action 增加授权 header 并对齐 `expires_at`，不引入新拒绝，storage-only 不变） |
| A/B、fmt/clippy、ER-04 与 ER-05 实测（2026-11-29T17:16Z） | `cargo fmt --check` exit 0；`cargo clippy --all-targets --all-features -- -D warnings` 0 警告；`api::router::lfs_router::` 39/39（含全部 8 个 `(new)` 用例）；`ceres::lfs::handler::` 17/17；`integration_git_lfs -- --test-threads=1` 7/7；ER-04 review LFS smoke（`local`）`10 passed, 0 failed`（含 `PASS: HTTP LFS push and clone`）；ER-04 storage-only LFS smoke（`local`）`1 passed, 0 failed (0 skipped)`；双形态运行时 OpenAPI review 100 路由（`910a17a4…`）与 storage-only 37 路由（`f8c9e0b8…`）diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2，已采纳 P2-2 行号校准） |

**Acceptance criteria:**

- [x] review 下回落 URL 的 upload action 包含授权 header（new，`review_batch_issues_grant_for_fallback`）。
- [x] review 下回落 URL 的 upload action `expires_at` 与 3600 秒授权 TTL 一致（new，`fallback_action_expires_at_matches_grant_ttl`）。
- [x] Redis 中以授权的 SHA-256 哈希存储，不含明文授权（new，`grant_stored_hashed_only`）。
- [x] 授权记录的 TTL 为 3600 秒（new，`grant_ttl_is_3600`）。
- [x] 签名 URL 的 upload action 不包含授权 header（new，`signed_action_has_no_grant`）。
- [x] 签发端授权 header 的值不出现在 tracing debug 日志中（new，`grant_header_not_logged`）。
- [x] PUT 端授权解析 helper 在 tracing debug 日志中不输出明文授权（new，`grant_parser_not_logged`）。
- [x] trunk（storage-only）+ `local` 存储下回落 upload batch 不签发授权 header（new，`trunk_fallback_batch_issues_no_grant`）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::lfs_router::'`（含 `(new)` 用例：`review_batch_issues_grant_for_fallback`、`fallback_action_expires_at_matches_grant_ttl`、`grant_stored_hashed_only`、`grant_ttl_is_3600`、`signed_action_has_no_grant`、`grant_header_not_logged`、`grant_parser_not_logged`、`trunk_fallback_batch_issues_no_grant`）
- [x] `source .env.test && cargo test -p mega2 --test integration_git_lfs -- --test-threads=1`

> ER-04 全局表面门（不计入本卡 Verification 条目）：本卡改动 LFS（`lfs_router.rs`、`src/ceres/lfs/handler.rs`），验收时按「执行检查必备需求·ER-04」另行执行 review 与 storage-only 两个 LFS smoke 及双形态运行时 OpenAPI 取证。

**Dependencies:** BRH-20

**Implementation write set:** `src/api/router/lfs_router.rs`、`src/ceres/lfs/handler.rs`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** `N/A`（仅在 review 回落 upload action 增加授权 header 并将其 `expires_at` 与 3600 秒授权 TTL 对齐；按 LFS 规范客户端原样回传 header，不引入新拒绝，storage-only 不变）。

**Rollback mode:** `immutable-release`（降级指引见 ADR-BRH-08）

**Security and privacy:** 只存哈希，授权不写日志。

**Performance budget:** 每个 batch 一次 Redis pipeline 写入。

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `patch` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=review 回落上传授权签发; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=8/8; VER=2/8; landing=2; prod-files=2; scope=M; deps=BRH-20; writeset=序列化于 BRH-20; release=plan release child of REL-BRH-G12; split-from=BRH-20; exception=N/A`

### Task BRH-25: review 下 mega2 承载的 LFS 传输 PUT 校验上传授权

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`family child of REL-BRH-01（1/5）; plan release child of REL-BRH-G12`，已推提交（`daeb8282`） `b94c3d0`，ER-05 `PASS`）

**Description:** 在 review 形态下（`push_policy != PushPolicy::Trunk`），`/info/lfs/objects/{oid}` 与 `/api/v1/lfs/objects/{oid}` 两个 PUT 别名一律要求携带与 OID 匹配的有效授权（由 BRH-23 签发）：
- 授权缺失、过期、OID 不匹配或无效时，在读取请求体、写入对象之前直接返回 401；
- 与存储后端能否签名无关；
- trunk（storage-only）形态不要求上传授权，保持既有行为不变；
- 既有 `handler::lfs_upload_object`（`handler.rs:320-409`，含已存在对象幂等 no-op、失败清理元数据、`lfs.object.uploaded` webhook 投递及对 Local/RustFS/MinIO/GCS/S3 `SinglePut` 后端的兼容）保持原语义不变。

repo 前缀形式的路径会被重写到 `/info/lfs`（`http_server.rs:1060-1100`），因此同样受覆盖。PUT 解压缩旁路与 415 拒绝由 BRH-30 承接，PUT 读体长度边界（400/413，兼容 `libra` 分块上传）由 BRH-32 承接，32 MiB 服务端硬上限由 BRH-29 承接，定长 `Vec::with_capacity` 零重分配与 `size_hint` 预检由 BRH-31 承接；五张卡按 G-08 组成不可分割发布家族 `REL-BRH-01`，仅本地提交、由唯一发布点 BRH-34 打包为单次 `minor` 发布，确保首个包含 LFS PUT 变更的对外发布镜像（BRH-34）及之后全部发布均同时具备全部安全与 GC-10 内存边界（避免单卡超过 G-03 的 8 AC 上限，且彻底消除 `REL-BRH-01` 内部无服务端上限或大额预分配的中间发布窗口；此前 BRH-02..BRH-23 不修改 `lfs_router.rs:587-621`，沿用既有 `v0.44.0` 基线）；端到端零全量缓冲流式重写登记为 `DEFER-BRH-11`。唯一行为轴：review 上传授权校验。本卡自 BRH-23 拆出，并拆出 BRH-29（BRH-29 拆出 BRH-30，BRH-30 再拆出 BRH-31、BRH-32）。

**Out of scope:**
- PUT 解压缩旁路与 415 拒绝：由 BRH-30 承接；PUT 读体长度边界（400/413，兼容 `libra` 分块上传）：由 BRH-32 承接；回落 32 MiB 硬上限（batch 422 + PUT 授权复核）：由 BRH-29 承接；PUT 定长预分配与预检：由 BRH-31 承接。
- 端到端多后端流式零全量缓冲上传：由 `DEFER-BRH-11` 承接。
- LFS 锁与下载：永久非目标。
- storage-only：永久非目标（ADR-BRH-02）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| review PUT 授权校验实现（双别名共用、先于读体与存储） | `src/api/router/lfs_router.rs:130-189`（`parse_lfs_upload_grant_header` 移除 `allow(dead_code)`、`verify_review_lfs_upload_grant` 单次 Redis SHA-256 哈希键 `GET`、缺/过期/无效/OID 不匹配返回 `401`、Redis 错误脱敏返回 `500`）、`:760-795`（`lfs_upload_object` 在读体前按 `push_policy != PushPolicy::Trunk` 校验授权，trunk 跳过不变，并声明 OpenAPI 401）；`src/ceres/lfs/handler.rs:368-374`（更新注释，既有幂等/清理/webhook 语义不变） |
| ER-06 同卡文档核对 | `docs/manual/authz.md:59`、`docs/manual/authz.en.md:59` 与 `docs/refactoring/protocol.md:1492,1497-1498` 已同步登记 review 形态双别名 PUT 凭 batch 签发的 `X-Mega-LFS-Upload-Grant` 鉴权（缺/失效/OID 不符返回 401，与存储后端无关）及 storage-only 保持免授权不变 |
| A/B、VER3（`s3compatible`）、ER-04 与 ER-05 实测（2026-11-29T17:32Z） | `cargo fmt --check` exit 0；`cargo clippy --all-targets --all-features -- -D warnings` 0 警告；`api::router::lfs_router::` 47/47（含全部 8 个 `(new)` 用例）；`integration_git_lfs -- --test-threads=1` 7/7；VER3 review + `s3compatible`（隔离 RustFS，sanitized）：batch 下发预签名直传 URL 且无 `X-Mega-LFS-Upload-Grant`（`S3_BATCH_PRESIGNED_NO_GRANT=PASS`）、直接无授权 PUT mega2 返回 `401`（`S3_DIRECT_MEGA2_PUT_NO_GRANT=401`）、`scripts/git_protocol_smoke.sh` 真实 LFS push/clone `10 passed, 0 failed`（含 `PASS: HTTP LFS push and clone`）；ER-04 review LFS smoke（`local`）`10 passed, 0 failed`、storage-only LFS smoke（`local`）`1 passed, 0 failed (0 skipped)`、双形态运行时 OpenAPI review 100 路由（`910a17a4…`）与 storage-only 37 路由（`f8c9e0b8…`）diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2） |

**Acceptance criteria:**

- [x] 携带有效授权的 PUT 成功（new，`review_put_with_grant`）。
- [x] `/info/lfs/objects/{oid}` 不带授权时返回 401（new，`review_put_info_alias_without_grant_is_401`）。
- [x] `/api/v1/lfs/objects/{oid}` 不带授权时返回 401（new，`review_put_api_alias_without_grant_is_401`）。
- [x] `s3compatible` 后端下，直接对 mega2 发起不带授权的 PUT 返回 401（new，`review_put_s3_backend_without_grant_is_401`）。
- [x] 授权已过期时返回 401（new，`review_put_expired_grant_is_401`）。
- [x] 授权属于其它 OID 时返回 401（new，`review_put_wrong_oid_is_401`）。
- [x] 被拒绝的 PUT 不写入对象存储（new，`review_put_rejection_writes_nothing`）。
- [x] trunk（storage-only）+ `local` 存储下不带授权的 mega2 PUT 仍成功（new，`trunk_put_without_grant_succeeds`）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::lfs_router::'`（含以下 `(new)` 用例：`review_put_with_grant`、`review_put_info_alias_without_grant_is_401`、`review_put_api_alias_without_grant_is_401`、`review_put_s3_backend_without_grant_is_401`、`review_put_expired_grant_is_401`、`review_put_wrong_oid_is_401`、`review_put_rejection_writes_nothing`、`trunk_put_without_grant_succeeds`）
- [x] `source .env.test && cargo test -p mega2 --test integration_git_lfs -- --test-threads=1`
- [x] review + `s3compatible`：签名直传的 LFS push 成功，以 sanitized 形式记录。

> ER-04 全局表面门（不计入本卡 Verification 条目）：本卡改动 LFS（`lfs_router.rs`、`src/ceres/lfs/handler.rs`），验收时按「执行检查必备需求·ER-04」另行执行 review 与 storage-only 两个 LFS smoke 及双形态运行时 OpenAPI 取证。

**Dependencies:** BRH-23

**Implementation write set:** `src/api/router/lfs_router.rs`、`src/ceres/lfs/handler.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/protocol.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`REL-BRH-01 family child`，不单独 bump）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `authz.md`、`authz.en.md`：登记 review 形态需要上传授权。
- `protocol.md:1492`、`:1497-1498`：把「不逐请求鉴权」改为「review 形态凭 batch 签发的授权鉴权」。
- 破坏性：review 形态下不带授权的 mega2 PUT 返回 401（随 `REL-BRH-01` 发布点 BRH-34 做 `minor` 发布）。

**Rollback mode:** `revert`（`BRH-34` 推送前按 `REL-BRH-01` 逆序撤回本地提交；`BRH-34` 推送后随家族按 `immutable-release` 前滚，降级指引见 ADR-BRH-08）

**Security and privacy:** PUT 端复用 BRH-23 定义的脱敏授权解析 helper（`Debug`/`Display` 固定输出 `[REDACTED]`，由 `grant_parser_not_logged` 覆盖），不在日志中记录授权原文，仅按 SHA-256 哈希查询 Redis。

**Performance budget:** 每次 PUT 一次 Redis 读；本卡属 `REL-BRH-01` 仅本地提交子卡，不单独对外发布，最终内存封顶（`≤ 66 MiB/req` / `≤ 130 MiB/req`）由同家族 BRH-30/32/29/31 补齐后经 BRH-34 一次性发布生效。

**Estimated scope:** `M`

**Version increment:** `N/A`（递增级别见 `REL-BRH-01` 唯一发布点 BRH-34：`minor`）

**Release boundary:** `family child of REL-BRH-01（1/5）; plan release child of REL-BRH-G12`

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`，经 `BRH-34` 聚合验证）

**Granularity:** `type=implementation; axis=review 上传授权校验; recovery=推送前按 REL-BRH-01 逆序 revert，推送后前滚; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=2; prod-files=2; scope=M; deps=BRH-23; writeset=序列化于 BRH-23; release=REL-BRH-01/G12 child; split-from=BRH-23; exception=N/A`

### Task BRH-30: review 回落 LFS PUT 绕过解压缩与统一拒绝非 `identity` `Content-Encoding`（415）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`family child of REL-BRH-01（2/5）; plan release child of REL-BRH-G12`，已推提交（`daeb8282`） `4285c9c`，ER-05 `PASS`）

**Description:** 在 BRH-25 落实 review PUT 上传授权后，于 `src/server/http_server.rs` 与 `src/api/router/lfs_router.rs` 消除 `/api/v1/lfs/objects/{oid}` 与 `/info/lfs/objects/{oid}` 两个 review PUT 别名在 `RequestDecompressionLayer` 上的行为分叉并消除压缩体解压炸弹风险，同时保持 `storage-only`（`http_server.rs:907-924`）、非 PUT 路由解压缩与既有 `handler::lfs_upload_object`（`handler.rs:320-409`）不变：

1. **双别名 `RequestDecompressionLayer` 一致化（`src/server/http_server.rs`）：** 当前 review 装配分支把 `/api/v1/lfs` 放在 `RequestDecompressionLayer::new()` 内（`http_server.rs:927-945`；`Cargo.toml:102` 启用了 `decompression-full`），而 `/info/lfs` 在 `.split_for_parts()` 之后挂载（`:954-957`）不经该层。`tower-http-0.7.1/src/decompression/request/service.rs:57-97` 会对 `gzip`/`deflate`/`br`/`zstd` 请求剥离 `Content-Encoding` 与 `Content-Length` 并解压，导致两处别名行为分叉且存在解压炸弹风险。本卡仅在 review 分支（`:941`，已登记于 GC-02）将裸 `RequestDecompressionLayer::new()` 替换为选择性包装层：仅对 `PUT /api/v1/lfs/objects/{oid}`（精确单段 OID 路径）绕过解压缩、保留原始 `Content-Encoding` 与 `Content-Length` header 透传至 handler；其余路由（含 `POST /api/v1/lfs/objects/batch`、`/api/v1/*`）照常经 `RequestDecompressionLayer` 处理，且不改变 OpenAPI、`session_layer`、`cors`、`TraceLayer` 与 `inject_trace_context`。`storage_only` 分支（`:907-924`）不作任何修改。
2. **读体前 `Content-Encoding` 统一拒绝（`src/api/router/lfs_router.rs`）：** review PUT 经 BRH-25 校验授权（未授权仍优先返回 401）后、分配缓冲或读取请求体之前，校验全部 `Content-Encoding` header：若存在任一非 `identity`（去空白、ASCII 大小写不敏感）值，立即在双别名上统一返回 **415 Unsupported Media Type**（读取零字节、不写入对象存储、不携带 `WWW-Authenticate`）。按 Git LFS `basic` 传输规范，客户端上载按内容寻址的原始 `application/octet-stream` 字节（SHA-256 等于 `{oid}`），不使用传输压缩编码。

本卡不宣称 32 MiB 体积上限；PUT 读体长度边界（400/413，兼容 `libra` 分块上传）由 BRH-32 承接，32 MiB 硬上限由 BRH-29 在 batch 与 PUT 两端统一启用，随后由 BRH-31 落实定长预分配与预检。唯一行为轴：review 回落 PUT 解压缩旁路与 415 拒绝。本卡自 BRH-29 拆出，并拆出 BRH-31、BRH-32。

**Out of scope:**
- PUT 读体长度边界（400/413，兼容 `libra` 分块上传）：由 BRH-32 承接。
- PUT 定长预分配与 `size_hint` 预检：由 BRH-31 承接。
- 回落 32 MiB 硬上限（batch 422 + PUT 授权上限复核）：由 BRH-29 承接。
- 端到端多后端流式零全量缓冲上传：由 `DEFER-BRH-11` 承接。
- trunk（storage-only）与 `s3compatible` 签名直传路径：永久非目标（ADR-BRH-02）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| review 分支选择性绕过解压缩与双别名统一 415 | `src/server/http_server.rs:935`（review 分支替换 `ReviewSelectiveDecompressionLayer`，`storage_only` 分支 `:915` 保持 `RequestDecompressionLayer::new()` 不变）、`:980-1074`（`is_review_api_lfs_object_put` 仅匹配精确单段 `PUT /api/v1/lfs/objects/{oid}`，`IntoAxumBodyService` 与 `ReviewSelectiveDecompressionService` 其余路由照常解压缩）；`src/api/router/lfs_router.rs:190-213`（`reject_non_identity_content_encoding` 遍历全部 `Content-Encoding` header 与逗号分隔项，非 `identity` 或非 UTF-8 返回 `415`，无 `WWW-Authenticate`）、`:790-823`（`lfs_upload_object` 在 BRH-25 授权校验之后、读体之前校验并声明 OpenAPI 415） |
| ER-06 同卡文档核对 | `docs/refactoring/protocol.md:1492`、`docs/errors.md:184-193`、`docs/errors.en.md:184-193` 已同步登记 review 回落 PUT 双别名绕过解压缩与非 `identity` `Content-Encoding` 返回 `415`（401 严格保留给授权失败），storage-only 不变 |
| A/B、fmt/clippy、ER-04 与 ER-05 实测（2026-11-29T19:54Z） | `cargo fmt --check` exit 0；`cargo clippy --all-targets --all-features -- -D warnings` 0 警告；`api::router::lfs_router::` 51/51（含全部 4 个经完整 `http_server::app()` 验证的 `(new)` 用例）；`integration_git_lfs -- --test-threads=1` 7/7；ER-04 review LFS smoke（`local`）`10 passed, 0 failed`（含 `PASS: HTTP LFS push and clone`）；ER-04 storage-only LFS smoke（`local`）`1 passed, 0 failed (0 skipped)`；双形态运行时 OpenAPI review 100 路由（`910a17a4…`）与 storage-only 37 路由（`f8c9e0b8…`）diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2，已采纳 P2-1 行号校准） |

**Acceptance criteria:**

- [x] review 下经完整装配 `app()` 访问 `/api/v1/lfs/objects/{oid}` 携带 `Content-Encoding: gzip` 时返回 415（new，`review_put_api_alias_encoded_is_415`）。
- [x] review 下经完整装配 `app()` 访问 `/info/lfs/objects/{oid}` 携带 `Content-Encoding: gzip` 时返回 415（new，`review_put_info_alias_encoded_is_415`）。
- [x] review 下 `POST /api/v1/lfs/objects/batch` 经完整装配 `app()` 发送 `Content-Encoding: gzip` 请求体时仍正常经 `RequestDecompressionLayer` 解压处理（new，`review_non_put_decompression_preserved`）。
- [x] 被 415 拒绝的 review PUT 不向对象存储写入任何数据（new，`review_put_415_writes_nothing`）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::lfs_router::'`（含全部 4 个 `(new)` 用例：`review_put_api_alias_encoded_is_415`、`review_put_info_alias_encoded_is_415`、`review_non_put_decompression_preserved`、`review_put_415_writes_nothing`，均通过完整装配的 `http_server::app()` 验证）
- [x] `source .env.test && cargo test -p mega2 --test integration_git_lfs -- --test-threads=1`

> ER-04 全局表面门（不计入本卡 Verification 条目）：本卡改动 `src/api/router/lfs_router.rs` 与 `src/server/http_server.rs`，验收时按「执行检查必备需求·ER-04」另行执行 review 与 storage-only 两个 LFS smoke 及双形态运行时 OpenAPI 取证。

**Dependencies:** BRH-25

**Implementation write set:** `src/server/http_server.rs`、`src/api/router/lfs_router.rs`、`docs/refactoring/protocol.md`、`docs/errors.md`、`docs/errors.en.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`REL-BRH-01 family child`，不单独 bump）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `docs/refactoring/protocol.md`：登记 review 回落 LFS PUT 双别名均不支持非 `identity` `Content-Encoding`（415）。
- `docs/errors.md`、`docs/errors.en.md`：按 GC-04 补充 review LFS PUT 非 `identity` `Content-Encoding` 返回 415 说明（401 严格保留给授权失败）。
- 破坏性：review 下携带非 `identity` `Content-Encoding` 的回落 PUT 在双别名上统一返回 415（随 `REL-BRH-01` 发布点 BRH-34 做 `minor` 发布；合规 git-lfs 与 `libra` 客户端上载原始字节，不受影响）。

**Rollback mode:** `revert`（`BRH-34` 推送前按 `REL-BRH-01` 逆序撤回本地提交；`BRH-34` 推送后随家族按 `immutable-release` 前滚，降级指引见 ADR-BRH-08）

**Performance budget:** 绕过 `/api/v1/lfs/objects/{oid}` 的 `RequestDecompressionLayer` 并在读体前以 415 拒绝非 `identity` 压缩体，消除解压炸弹导致的无界内存扩展；本卡属 `REL-BRH-01` 仅本地提交子卡，不单独对外发布，完整内存封顶经 BRH-32/29/31 补齐后由 BRH-34 一次性发布。

**Estimated scope:** `M`

**Version increment:** `N/A`（递增级别见 `REL-BRH-01` 唯一发布点 BRH-34：`minor`）

**Release boundary:** `family child of REL-BRH-01（2/5）; plan release child of REL-BRH-G12`

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`，经 `BRH-34` 聚合验证）

**Granularity:** `type=implementation; axis=review 回落 PUT 解压缩旁路与 415 拒绝; recovery=推送前按 REL-BRH-01 逆序 revert，推送后前滚; complete=yes; self-contained=yes; AC=4/8; VER=2/8; landing=2; prod-files=2; scope=M; deps=BRH-25; writeset=序列化于 BRH-25; release=REL-BRH-01/G12 child; split-from=BRH-29; exception=N/A`

### Task BRH-32: review 回落 LFS PUT 读体长度边界（400/413，兼容 `libra` 分块上传）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`family child of REL-BRH-01（3/5）; plan release child of REL-BRH-G12`，已推提交（`daeb8282`） `6d111d3`，ER-05 `PASS`）

**Description:** 在 BRH-30 统一双别名原始请求头后，于 `src/api/router/lfs_router.rs` 为 review PUT 建立以 batch 授权 `grant.size` 为权威长度的读体边界，同时保持 `libra` / `libra-lvc02-main` 的分块上传兼容（`libra/src/internal/protocol/lfs_client.rs:483-514` 原样透传 action `header` 并用 `reqwest::Body::wrap_stream` 发送无 `Content-Length` 的分块请求）、既有 `handler::lfs_upload_object`（`handler.rs:320-409`）与 trunk（storage-only）PUT 路径不变：

1. **有 `Content-Length` 时前置校验（400）：** review PUT 经 BRH-25 授权校验与 BRH-30 `Content-Encoding` 校验后、读取请求体之前：若 `grant.size < 0`，或请求携带 `Content-Length` header 但无法解析或数值 `!= grant.size`，立即返回 **400 Bad Request**（读取零字节、不写入对象存储、不携带 `WWW-Authenticate`；401 严格保留给 BRH-25 授权失败）。
2. **缺 `Content-Length` 时按 `grant.size` 有界读取（413/400，兼容 `libra`）：** 当请求未携带 `Content-Length`（覆盖 `libra`/`libra-lvc02-main` 的 HTTP/1.1 `Transfer-Encoding: chunked`、HTTP/1.1 CL+TE 经 `hyper-1.11.1/src/proto/h1/role.rs:269-308` 剥离 CL 后的请求，以及 HTTP/2 `h2c` 无 `Content-Length` 请求）时，**不返回 411 拒绝**，而是在既有 `Vec::new()` 增量读体循环（`lfs_router.rs:606-619`，暂不提前按客户端声明尺寸预分配）中以 `grant.size` 实施逐块硬上限：
   - 追加每个入站 chunk 前先检查 `buf.len() + chunk.len() > grant.size`，超限时立即中止循环停止 poll 后续帧并返回 **413 Payload Too Large**（不写入对象存储、不携带 `WWW-Authenticate`）；
   - 流正常结束（EOF）后检查 `buf.len() != grant.size`（截断/不足体长），不符时返回 **400 Bad Request**（不写入对象存储）；
   - 流长度恰好等于 `grant.size` 时继续走既有 `handler::lfs_upload_object` 并返回 200。
3. **双传输（HTTP/1.1 + `h2c`）长度帧事实：** `axum` 自身的 `http2` feature（`axum-0.8.9/Cargo.toml:102-105` 会转发 `hyper?/http2`、`hyper-util?/http2` 并在 `serve/mod.rs:393-394` 额外开启 `enable_connect_protocol`）虽未在 `Cargo.toml:35` 启用（仅默认 `http1`，`axum-0.8.9/Cargo.toml:81-91`），但 `Cargo.toml:76` 引入的 `reqwest 0.13.5` 保留了默认 `http2` feature（`reqwest-0.13.5/Cargo.toml:113-118,130-135`），通过 Cargo 特性统一在整仓激活了 `hyper/http2` 与 `hyper-util/http2`（`Cargo.lock:2939,3233-3242`）；`axum-0.8.9/src/serve/mod.rs:17,391` 使用 `hyper_util::server::conn::auto::Builder`，`hyper-util-0.1.20/src/server/conn/auto/mod.rs:39,297-358,674-686` 通过嗅探 `H2_PREFACE` 在明文 TCP 上同时服务 **HTTP/1.1** 与 **HTTP/2（`h2c` prior-knowledge）**：
   - 携带 `Content-Length == grant.size` 时，HTTP/1.1 的 `hyper-1.11.1/src/proto/h1/decode.rs:151-168` `Length` 解码器严格只交付至多 `Content-Length` 字节（连接上的后续字节留作下一条 HTTP/1.1 请求解析），HTTP/2 的 `h2-0.4.19/src/proto/streams/recv.rs:188-197,706-714` 在 DATA 超限时以 `Reason::PROTOCOL_ERROR` 重置流；
   - 未携带 `Content-Length`（HTTP/1.1 `chunked` 或无 CL 的 `h2c`）时，由本卡逐块 `grant.size` 上限在真实 HTTP/1.1 与 `h2c` 传输上直接返回 **413** 并中止读取。

本卡尚不宣称 32 MiB 硬上限，且沿用 `Vec::new()` 增量读体（不提前预分配）；紧随本卡的 BRH-29 在 batch 与 PUT 两端统一启用 32 MiB 硬上限，随后由 BRH-31 在 `grant.size <= 32 MiB` 受保护前提下改用 `Vec::with_capacity(grant.size)` 消除扩容。唯一行为轴：review 回落 PUT 读体长度边界。本卡自 BRH-30 拆出。

**Out of scope:**
- 双别名 `RequestDecompressionLayer` 旁路与 415 拒绝：已由 BRH-30 完成。
- 回落 32 MiB 硬上限（batch 422 + PUT 授权上限复核）：由 BRH-29 承接。
- PUT `Vec::with_capacity(grant.size)` 定长预分配与预分配前 `size_hint` 预检：由 BRH-31 承接。
- 端到端多后端流式零全量缓冲上传：由 `DEFER-BRH-11` 承接。
- trunk（storage-only）与 `s3compatible` 签名直传路径：永久非目标（ADR-BRH-02）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| review PUT `Content-Length` 预检与无 CL/chunked/`h2c` 有界读体 | `src/api/router/lfs_router.rs:220-277`（`validate_review_put_content_length` 拒 `grant.size < 0` 或声明 CL 非法/`!= grant.size` 返回 `400`、无 CL 放行不返 411；`read_review_lfs_body_bounded` 保持 `Vec::new()` 增量读体，逐块超 `grant.size` 立即停读返 `413`、EOF 不足返 `400`）、`:855-918`（`lfs_upload_object` 声明 OpenAPI `413`，仅 review 走有界读体，trunk 保持原路径不变） |
| ER-06 同卡文档核对 | `docs/refactoring/protocol.md:1492`、`docs/errors.md:184-196`、`docs/errors.en.md:184-196` 已同步登记 review 回落 PUT `Content-Length != grant.size` 返回 `400`、无 CL/chunked/`h2c` 兼容 `libra` 并按 `grant.size` 越界返 `413` / 不足返 `400`（不返 `411`，401 严格保留给授权失败） |
| A/B、fmt/clippy、ER-04 与 ER-05 实测（2026-11-30T03:34Z） | `cargo fmt --check` exit 0；`cargo clippy --all-targets --all-features -- -D warnings` 0 警告；`api::router::lfs_router::` 59/59（含全部 8 个经真实 loopback `axum::serve` + 完整 `http_server::app()` 验证的 HTTP/1.1 + `h2c` `(new)` 用例）；`integration_git_lfs -- --test-threads=1` 7/7；ER-04 review LFS smoke（`local`）`10 passed, 0 failed`（含 `PASS: HTTP LFS push and clone`）；ER-04 storage-only LFS smoke（`local`）`1 passed, 0 failed (0 skipped)`；双形态运行时 OpenAPI review 100 路由（`910a17a4…`）与 storage-only 37 路由（`f8c9e0b8…`）diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2） |

**Acceptance criteria:**

- [x] 真实 loopback `axum::serve` HTTP/1.1 下，经完整装配 `app()` 发送 `Transfer-Encoding: chunked` 且体长等于 `grant.size` 的 review PUT 返回 200（兼容 `libra` 分块上传）（new，`review_put_http1_chunked_exact_size_succeeds`）。
- [x] 真实 loopback `axum::serve` HTTP/1.1 下，经完整装配 `app()` 发送 `Transfer-Encoding: chunked` 且累计字节超过 `grant.size` 的 review PUT 返回 413（new，`review_put_http1_chunked_overrun_is_413`）。
- [x] 真实 loopback `axum::serve` HTTP/2（`h2c` prior-knowledge）下，经完整装配 `app()` 发送无 `Content-Length` 且 DATA 累计超过 `grant.size` 的 review PUT 返回 413（new，`review_put_h2c_overrun_is_413`）。
- [x] 真实 loopback `axum::serve` 下，经完整装配 `app()` 发送声明的 `Content-Length != grant.size` 的 review PUT 返回 400（new，`review_put_mismatched_cl_is_400`）。
- [x] 真实 loopback `axum::serve` HTTP/1.1 下，经完整装配 `app()` 发送 `Transfer-Encoding: chunked` 且体长小于 `grant.size` 的 review PUT 返回 400（new，`review_put_chunked_underflow_is_400`）。
- [x] 真实 loopback `axum::serve` HTTP/1.1 下，携带 `Content-Length == grant.size` 且连接尾随畸形字节的 review PUT 写入对象存储的字节长度恰好等于 `grant.size`（new，`review_put_tcp_exact_cl_bounds_body`）。
- [x] 被 413 拒绝的 review PUT 不向对象存储写入任何数据（new，`review_put_413_writes_nothing`）。
- [x] 被 400 拒绝的 review PUT 不向对象存储写入任何数据（new，`review_put_400_writes_nothing`）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::lfs_router::'`（含全部 8 个 `(new)` 用例：`review_put_http1_chunked_exact_size_succeeds`、`review_put_http1_chunked_overrun_is_413`、`review_put_h2c_overrun_is_413`、`review_put_mismatched_cl_is_400`、`review_put_chunked_underflow_is_400`、`review_put_tcp_exact_cl_bounds_body`、`review_put_413_writes_nothing`、`review_put_400_writes_nothing`，均通过完整装配的 `http_server::app()` 验证）
- [x] `source .env.test && cargo test -p mega2 --test integration_git_lfs -- --test-threads=1`

> ER-04 全局表面门（不计入本卡 Verification 条目）：本卡改动 `src/api/router/lfs_router.rs`，验收时按「执行检查必备需求·ER-04」另行执行 review 与 storage-only 两个 LFS smoke 及双形态运行时 OpenAPI 取证。

**Dependencies:** BRH-30

**Implementation write set:** `src/api/router/lfs_router.rs`、`docs/refactoring/protocol.md`、`docs/errors.md`、`docs/errors.en.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`REL-BRH-01 family child`，不单独 bump）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `docs/refactoring/protocol.md`：登记 review 回落 LFS PUT 的长度边界契约（携带 `Content-Length` 时须等于 `grant.size`，否则 400；缺 `Content-Length` 的分块/`h2c` 上传保持兼容，按 `grant.size` 有界读取，越界返回 413、不足返回 400）。
- `docs/errors.md`、`docs/errors.en.md`：按 GC-04 补充 review LFS PUT 长度边界状态码（413 请求体超 `grant.size`、400 `Content-Length` 非法/不符或分块体长不足；401 严格保留给授权失败）。
- 破坏性：`git-lfs` 与 `libra`/`libra-lvc02-main` 携带准确字节数的上传（含 `Transfer-Encoding: chunked`）均不受影响；仅实际体长或声明 `Content-Length` 与 `grant.size` 不符的非法请求返回 400/413（随 `REL-BRH-01` 发布点 BRH-34 做 `minor` 发布）。

**Rollback mode:** `revert`（`BRH-34` 推送前按 `REL-BRH-01` 逆序撤回本地提交；`BRH-34` 推送后随家族按 `immutable-release` 前滚，降级指引见 ADR-BRH-08）

**Performance budget:** 在真实双传输层（HTTP/1.1 与 `h2c`）：HTTP/1.1 下 `hyper-1.11.1/src/proto/h1/io.rs:20-23` 定义 `DEFAULT_MAX_BUFFER_SIZE = 8192 + 4096 * 100 = 408 KiB`，计入 `io.rs:224-242` 与 `bytes_mut.rs:748-758` 倍增扩容后读缓冲容量 `≤ 2 MiB`；HTTP/2（`h2c`）下 `hyper-1.11.1/src/proto/h2/server.rs:36-38` 默认 `DEFAULT_CONN_WINDOW = 1 MiB`、`DEFAULT_STREAM_WINDOW = 1 MiB`、`DEFAULT_MAX_FRAME_SIZE = 16 KiB`（读缓冲 `≤ 1 MiB`），因此 `≤ 2 MiB` 统一覆盖两种传输。本卡在读体前拦截不符 `Content-Length`（400）并在无 CL/chunked/`h2c` 读体中将接收字节严格封顶于 `N = grant.size`（越界即停返回 413）；本卡属 `REL-BRH-01` 仅本地提交子卡，不单独对外发布，紧随的 BRH-29（服务端 32 MiB 硬上限）与 BRH-31（`Vec::with_capacity` 零重分配）补齐后由 BRH-34 一次性发布生效。

**Estimated scope:** `M`

**Version increment:** `N/A`（递增级别见 `REL-BRH-01` 唯一发布点 BRH-34：`minor`）

**Release boundary:** `family child of REL-BRH-01（3/5）; plan release child of REL-BRH-G12`

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`，经 `BRH-34` 聚合验证）

**Granularity:** `type=implementation; axis=review 回落 PUT 读体长度边界; recovery=推送前按 REL-BRH-01 逆序 revert，推送后前滚; complete=yes; self-contained=yes; AC=8/8; VER=2/8; landing=1; prod-files=1; scope=M; deps=BRH-30; writeset=序列化于 BRH-30; release=REL-BRH-01/G12 child; split-from=BRH-30; exception=N/A`

### Task BRH-29: review 回落 LFS 32 MiB 硬上限（batch 422 + PUT 授权上限复核）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`family child of REL-BRH-01（4/5）; plan release child of REL-BRH-G12`，已推提交（`daeb8282`） `1a8856a`，ER-05 `PASS`）

**Description:** 在前序卡 BRH-30（415 解压缩旁路）与 BRH-32（HTTP/1.1 与 `h2c` 按 `grant.size` 有界读取 400/413，兼容 `libra` 分块上传）落库就绪后，本卡同时在 `src/ceres/lfs/handler.rs`（batch 入口）与 `src/api/router/lfs_router.rs`（PUT 入口）锁定单对象硬上限 `MAX_REVIEW_FALLBACK_LFS_BYTES = 32 * 1024 * 1024`（`33554432` 字节），确保自 `REL-BRH-01` 唯一发布点 BRH-34 发布起任意时刻（含滚动升级窗口内的旧 Redis 授权）线上回落上传载荷严格 `<= 32 MiB`，并为紧随其后的 BRH-31 启用 `Vec::with_capacity(grant.size)` 预分配提供安全前置上界（防止超大 `grant.size` 触发 OOM/abort），同时保持已存在大对象幂等、`s3compatible` 签名直传与 trunk（storage-only）行为不变：

1. **batch 入口 32 MiB 校验（`src/ceres/lfs/handler.rs`）：** 定义 `pub(crate) const MAX_REVIEW_FALLBACK_LFS_BYTES: i64 = 32 * 1024 * 1024`。当前 `lfs_process_batch` 的执行顺序为先 `new_lfs_object`（`handler.rs:239-246`）、后 `lfs_object_exists`（`:269`）与 `lfs_upload_url`（`:284`）。本卡**仅在 `request.operation == Operation::Upload && is_review && object.size > MAX_REVIEW_FALLBACK_LFS_BYTES` 分支**重排检查顺序：先调用 `lfs_object_exists` 与 BRH-23 扩展后暴露 `is_fallback: bool` 的 `lfs_upload_url`（`handler.rs:668-684`）；仅当 `!file_exist && is_fallback` 时，在 `new_lfs_object` 写入元数据与 Redis 签发授权之前直接返回对象级 `ObjectError { code: 422, ... }`，既不创建 `lfs_objects` 行也不签发授权键。已存在于对象存储的大对象（`file_exist == true`）继续按 `handler.rs:269` 返回无 upload action 的幂等成功响应；trunk（`is_review == false`）、支持签名直传的 `s3compatible` 后端（`!is_fallback`）以及 `object.size <= MAX_REVIEW_FALLBACK_LFS_BYTES` 的上传保持原有调用顺序与行为不变。
2. **PUT 入口授权上限复核（`src/api/router/lfs_router.rs`）：** 在 BRH-25 授权校验与 BRH-30 `Content-Encoding` 校验之后、BRH-32 长度校验与读体之前，核验 `grant.size <= MAX_REVIEW_FALLBACK_LFS_BYTES`；若遇到滚动升级前签发或异常的 `grant.size > 32 MiB` 授权，直接返回 **400 Bad Request**（零字节读取、不写入对象存储、不携带 `WWW-Authenticate`）。

兼容窗口证据来自 BRH-28 生产统计与 ADR-BRH-04。唯一行为轴：review 回落 32 MiB 硬上限。本卡自 BRH-25 拆出，并拆出 BRH-30（BRH-30 再拆出 BRH-31、BRH-32）。

**Out of scope:**
- PUT 415 与按 `grant.size` 有界读取（400/413）：已由 BRH-30、BRH-32 完成。
- PUT `Vec::with_capacity(grant.size)` 零重分配与 `size_hint` 预检：由紧随本卡的 BRH-31 承接。
- 端到端多后端流式零全量缓冲上传：由 `DEFER-BRH-11` 承接。
- trunk（storage-only）与 `s3compatible` 签名直传路径：永久非目标（ADR-BRH-02）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| batch 32 MiB 前置校验与 PUT 授权上限复核 | `src/ceres/lfs/handler.rs:207`（`MAX_REVIEW_FALLBACK_LFS_BYTES = 32 * 1024 * 1024`）、`:265-303`（仅在 `Upload && is_review && object.size > MAX_REVIEW_FALLBACK_LFS_BYTES` 分支先查 `lfs_object_exists` 与 `lfs_upload_url`，`!exists && is_fallback` 在 `new_lfs_object` 前返回对象级 `422`）、`:338-372`（复用预检结果，已存在大对象/签名直传/trunk/`<=32 MiB` 均保持原语义）；`src/api/router/lfs_router.rs:221-252`（`validate_review_put_content_length` 率先拒 `grant_size > MAX_REVIEW_FALLBACK_LFS_BYTES` 返回 `400`，无 `WWW-Authenticate`，零读体零写入）与 `:272-276`（`read_review_lfs_body_bounded` 溢出安全 `checked_add`） |
| ER-06 同卡文档核对 | `docs/refactoring/protocol.md:1492`、`docs/errors.md:184-196`、`docs/errors.en.md:184-196` 已同步登记 review 回落 32 MiB 硬上限（batch 未存储新对象 `ObjectError { code: 422 }` 与 PUT 超限授权 `400`，提示配置 `s3compatible` 签名直传；已存在大对象幂等，storage-only 不受限） |
| A/B、fmt/clippy、ER-04 与 ER-05（2026-11-30T03:53Z） | `cargo fmt --check` exit 0；`cargo clippy --all-targets --all-features -- -D warnings` 0 警告；`api::router::lfs_router::` 66/66（含全部 7 个 `(new)` 用例）；`ceres::lfs::handler::` 17/17；`integration_git_lfs -- --test-threads=1` 7/7；ER-04 review LFS smoke（`local`）`10 passed, 0 failed`（含 `PASS: HTTP LFS push and clone`）；ER-04 storage-only LFS smoke（`local`）`1 passed, 0 failed (0 skipped)`；双形态运行时 OpenAPI review 100 路由（`910a17a4…`）与 storage-only 37 路由（`f8c9e0b8…`）diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2） |

**Acceptance criteria:**

- [x] review 回落模式下，未存储的新对象 `size > 32 MiB` 时 batch 返回对象级错误 422（new，`fallback_batch_rejects_oversize_object_422`）。
- [x] 上条超限对象被拒后，Redis 中不写入对应授权键（new，`fallback_batch_oversize_issues_no_grant`）。
- [x] 上条超限对象被拒后，DB `lfs_objects` 表中不插入对应元数据行（new，`fallback_batch_oversize_creates_no_meta_row`）。
- [x] review 回落模式下，已存在于对象存储的 `size > 32 MiB` 对象继续返回无 upload action 的幂等成功响应（new，`fallback_batch_existing_oversize_is_idempotent`）。
- [x] trunk（storage-only）+ `local` 存储下，`size > 32 MiB` 的回落 upload batch 不触发 422 体积上限（new，`trunk_fallback_batch_has_no_size_cap`）。
- [x] review PUT 收到 `grant.size > 32 MiB` 的既有或异常授权时返回 400（new，`review_put_oversize_grant_is_400`）。
- [x] 上条 review PUT 收到超限授权被拒后不向对象存储写入任何数据（new，`review_put_oversize_grant_writes_nothing`）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::lfs_router::'`（全部 7 个 `(new)` 用例均位于 `src/api/router/lfs_router.rs` `#[cfg(test)]`，与 BRH-23 一致以同时断言 Redis 授权键与 DB/存储状态：`fallback_batch_rejects_oversize_object_422`、`fallback_batch_oversize_issues_no_grant`、`fallback_batch_oversize_creates_no_meta_row`、`fallback_batch_existing_oversize_is_idempotent`、`trunk_fallback_batch_has_no_size_cap`、`review_put_oversize_grant_is_400`、`review_put_oversize_grant_writes_nothing`）
- [x] `source .env.test && cargo test -p mega2 --lib 'ceres::lfs::handler::'`（回归 `handler.rs` 既有用例）
- [x] `source .env.test && cargo test -p mega2 --test integration_git_lfs -- --test-threads=1`

> ER-04 全局表面门（不计入本卡 Verification 条目）：本卡改动 LFS（`src/ceres/lfs/handler.rs`、`src/api/router/lfs_router.rs`），验收时按「执行检查必备需求·ER-04」另行执行 review 与 storage-only 两个 LFS smoke 及双形态运行时 OpenAPI 取证。

**Dependencies:** BRH-32

**Implementation write set:** `src/ceres/lfs/handler.rs`、`src/api/router/lfs_router.rs`、`docs/refactoring/protocol.md`、`docs/errors.md`、`docs/errors.en.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`REL-BRH-01 family child`，不单独 bump）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `docs/refactoring/protocol.md`：登记 review 回落 LFS 上传 32 MiB 单对象硬上限（超大对象须走 `s3compatible` 签名直传；已存在大对象继续幂等通过）。
- `docs/errors.md`、`docs/errors.en.md`：按 GC-04 登记 review 回落 batch 超过 32 MiB 的未存储新对象返回对象级 `ObjectError { code: 422 }` 及 PUT 收到超 32 MiB 授权返回 400 的错误文案与改走 `s3compatible` 签名直传的处置指引。
- 破坏性：review 回落路径超过 32 MiB 的未存储新上传对象在 batch 返回对象级 422（且 PUT 拒绝超 32 MiB 授权返回 400；随 `REL-BRH-01` 发布点 BRH-34 做 `minor` 发布）。

**Rollback mode:** `revert`（`BRH-34` 推送前按 `REL-BRH-01` 逆序撤回本地提交；`BRH-34` 推送后随家族按 `immutable-release` 前滚，降级指引见 ADR-BRH-08）

**Performance budget:** 配合前序 BRH-30（415 解压缩旁路）与 BRH-32（HTTP/1.1 读缓冲 `≤ 2 MiB` / `h2c` 读缓冲 `≤ 1 MiB` 与按 `grant.size` 有界读取 400/413），本卡在 batch 与 PUT 两端同时锁定服务端可控的 `N <= 32 MiB` 硬上限；本卡属 `REL-BRH-01` 仅本地提交子卡，不单独对外发布，紧随的 BRH-31 在 `N <= 32 MiB` 已受保护前提下改用 `Vec::with_capacity(N)` 消除 `Vec` 倍增后，由 BRH-34 一次性对外发布（正式封顶 `≤ 66 MiB/req` / `≤ 130 MiB/req`）。

**Estimated scope:** `M`

**Version increment:** `N/A`（递增级别见 `REL-BRH-01` 唯一发布点 BRH-34：`minor`）

**Release boundary:** `family child of REL-BRH-01（4/5）; plan release child of REL-BRH-G12`

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`，经 `BRH-34` 聚合验证）

**Granularity:** `type=implementation; axis=review 回落 32 MiB 硬上限; recovery=推送前按 REL-BRH-01 逆序 revert，推送后前滚; complete=yes; self-contained=yes; AC=7/8; VER=3/8; landing=2; prod-files=2; scope=M; deps=BRH-32; writeset=序列化于 BRH-32; release=REL-BRH-01/G12 child; split-from=BRH-25; exception=N/A`

### Task BRH-31: review 回落 LFS PUT 定长预分配与预检优化

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`family child of REL-BRH-01（5/5）; plan release child of REL-BRH-G12`，已推提交（`daeb8282`） `7490065`，ER-05 `PASS`）

**Description:** 在 BRH-29 已于 batch 与 PUT 两端强制锁定 `0 <= grant.size <= 32 MiB` 且 BRH-32 已落实按 `grant.size` 有界读取（400/413）后，于 `src/api/router/lfs_router.rs` 将 review PUT 读体缓冲安全地改为一次性定长预分配并补齐预分配前 `size_hint` 预检与停止 poll 验证（兼顾 GC-10 与 `SinglePut` 二次缓冲现实），不改变线上 HTTP 协议状态码（413/400 已由 BRH-32 落地并文档化），且保持既有 `handler::lfs_upload_object`（`handler.rs:320-409`）与 trunk（storage-only）路径不变：

1. **预分配前 `size_hint` 预检：** 在执行 `Vec::with_capacity(grant.size)` 或 poll 任何数据帧之前检查 `body.size_hint().lower() > grant.size as u64`，超限时直接返回 **413 Payload Too Large**（零分配、零写入）。
2. **安全定长预分配与立即停止 poll：** 因前序 BRH-29 已在 PUT 入口先行校验 `grant.size <= MAX_REVIEW_FALLBACK_LFS_BYTES`（32 MiB），此时将 `lfs_router.rs:609` 的 `Vec::new()` 替换为 `Vec::with_capacity(grant.size)` 严格有界（`≤ 32 MiB`，不会出现大额声明导致的 OOM/abort），实现零重分配读体；保留 BRH-32 的逐块越界检查并在多块合成流中以尾块 panic 探针验证越界后立即停止 poll 后续帧。

唯一行为轴：review 回落 PUT 定长预分配与预检。本卡自 BRH-30 拆出。

**Out of scope:**
- 真实 HTTP/1.1 与 `h2c` 415/400/413 帧与长度边界、双别名解压缩一致与 32 MiB 硬上限：已由 BRH-30、BRH-32、BRH-29 完成。
- 端到端多后端流式零全量缓冲上传：由 `DEFER-BRH-11` 承接。
- trunk（storage-only）与 `s3compatible` 签名直传路径：永久非目标（ADR-BRH-02）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `size_hint` 预检与 `Vec::with_capacity(expected_len)` 零重分配 | `src/api/router/lfs_router.rs:256-340`（`read_review_lfs_body_bounded` 委托 `read_review_lfs_body_bounded_inner`：先于 `Vec::with_capacity` 与任何 frame poll 检查 `body.size_hint().lower() > expected_len as u64` 返 `413`，随后 `Vec::with_capacity(expected_len)` 一次性定长分配并在逐块累加超 `expected_len` 时立即返回 `413` 停止 poll；`#[cfg(test)] ReviewBodyReadStats` 记录 `rejected_by_size_hint`、`ptr_before/after`、`cap_before/after`）；`:4188-4428`（全部 4 个 `(new)` 具名用例） |
| A/B、fmt/clippy、ER-04 与 ER-05（2026-11-30T04:21Z） | `cargo fmt --check` exit 0；`cargo clippy --all-targets --all-features -- -D warnings` 0 警告；`cargo build -p mega2` exit 0；`api::router::lfs_router::` 70/70（含全部 4 个 `(new)` 用例）；`integration_git_lfs -- --test-threads=1` 7/7；ER-04 review LFS smoke（`local`）`10 passed, 0 failed`（含 `PASS: HTTP LFS push and clone`）；ER-04 storage-only LFS smoke（`local`）`1 passed, 0 failed (0 skipped)`；双形态运行时 OpenAPI review 100 路由（`910a17a4…`）与 storage-only 37 路由（`f8c9e0b8…`）diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2） |

**Acceptance criteria:**

- [x] 进程内测试中，`body.size_hint().lower() > grant.size` 的 review PUT 返回 413（new，`review_put_size_hint_overrun_returns_413`）。
- [x] 多块合成请求体流越界后立即停止 poll，尾块 panic 探针不被触发（new，`review_put_stream_overrun_stops_polling`）。
- [x] 正常 review PUT 经 `Vec::with_capacity(grant.size)` 预分配，读完完整请求体前后缓冲指针 `as_ptr()` 不变（new，`review_put_no_realloc_ptr_unchanged`）。
- [x] 正常 review PUT 读完完整请求体前后缓冲容量 `capacity()` 不变（new，`review_put_no_realloc_cap_unchanged`）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::lfs_router::'`（含全部 4 个 `(new)` 用例：`review_put_size_hint_overrun_returns_413`、`review_put_stream_overrun_stops_polling`、`review_put_no_realloc_ptr_unchanged`、`review_put_no_realloc_cap_unchanged`）
- [x] `source .env.test && cargo test -p mega2 --test integration_git_lfs -- --test-threads=1`

> ER-04 全局表面门（不计入本卡 Verification 条目）：本卡改动 `src/api/router/lfs_router.rs`，验收时按「执行检查必备需求·ER-04」另行执行 review 与 storage-only 两个 LFS smoke 及双形态运行时 OpenAPI 取证。

**Dependencies:** BRH-29

**Implementation write set:** `src/api/router/lfs_router.rs`、本计划、`plan-status.md`

**Release write set:** `N/A`（`REL-BRH-01 family child`，不单独 bump）

**Files likely touched:** 同上

**Docs and compatibility impact:** `N/A`（仅将 review PUT 读体缓冲由 `Vec::new()` 改为 `Vec::with_capacity(grant.size)` 零重分配并在预分配前增加 `size_hint().lower()` 413 预检；413/400 错误契约已由 BRH-32 登记于 `docs/errors.md` 与 `docs/errors.en.md`，无新增状态码或线上协议行为变化）。

**Rollback mode:** `revert`（`BRH-34` 推送前按 `REL-BRH-01` 逆序撤回本地提交；`BRH-34` 推送后随家族按 `immutable-release` 前滚，降级指引见 ADR-BRH-08）

**Performance budget:** 承接 BRH-32 的传输读缓冲上界（HTTP/1.1 `≤ 2 MiB`、`h2c` `≤ 1 MiB`，统一上界 `≤ 2 MiB`）与 BRH-29 的 `N = grant.size <= 32 MiB` 硬上限：router 侧 `Vec::with_capacity(N)` 保证零重分配（由 `review_put_no_realloc_ptr_unchanged` 与 `review_put_no_realloc_cap_unchanged` 实测验证）；`put_single`（`adapter/mod.rs:403-415`）以 `BytesMut::new()` 逐块 `extend_from_slice`，因现行 `Vec::into_stream`（`handler.rs:371`）仅产出单个 `N` 字节块，`extend_from_slice` 仅执行一次 `N` 字节分配，实际单块运行峰值 `≤ 2 × 32 MiB + 2 MiB = 66 MiB/req`；在假设多块导致 `BytesMut` 倍增拷贝（`≤ 3 × N`）的保守最坏情形下，总分配上界 `≤ 4 × 32 MiB + 2 MiB = 130 MiB/req`（与 `oci_service.rs:19` 及 `adapter/mod.rs:145,150` 的 128 MiB 量级对齐），随紧随本卡的 `REL-BRH-01` 唯一发布点 BRH-34 一次性发布生效。

**Estimated scope:** `S`

**Version increment:** `N/A`（递增级别见 `REL-BRH-01` 唯一发布点 BRH-34：`minor`）

**Release boundary:** `family child of REL-BRH-01（5/5）; plan release child of REL-BRH-G12`

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`，经 `BRH-34` 聚合验证）

**Granularity:** `type=implementation; axis=review 回落 PUT 定长预分配与预检; recovery=推送前按 REL-BRH-01 逆序 revert，推送后前滚; complete=yes; self-contained=yes; AC=4/8; VER=2/8; landing=1; prod-files=1; scope=S; deps=BRH-29; writeset=序列化于 BRH-29; release=REL-BRH-01/G12 child; split-from=BRH-30; exception=N/A`

### Task BRH-34: `REL-BRH-01` 家族聚合验证检查点（review 回落 LFS PUT 鉴权与 32 MiB 有界读体）

**Task type:** `release`（`REL-BRH-01` 聚合验证检查点；随 `REL-BRH-G12` 唯一最终发布点 `BRH-33` 一并发布）

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`family checkpoint of REL-BRH-01; plan release child of REL-BRH-G12`，已推提交（`daeb8282`） `2bae930`，ER-05 R2 `PASS`）

**Description:** 作为内嵌于 `REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）中的 G-08 家族 `REL-BRH-01`（成员 `BRH-25 → BRH-30 → BRH-32 → BRH-29 → BRH-31`）聚合验证检查点，不引入任何新产品代码行为，在全部 5 张子卡均通过各自 A/B 门、fmt/clippy、ER-05 `PASS` 并完成连续本地提交后，于合并树上完成全部 7 项聚合 A/B 判据、5 项 VER、双 LFS smoke、双形态运行时 OpenAPI 与仓外人工 release note 审阅稿校验，并在 ER-05 `PASS` 后作精确签名 + DCO 本地提交（不中间 bump/推送/打 tag）；随后继续在 `REL-BRH-G12` 不推送窗口内推进 `BRH-21 → BRH-10 → BRH-33`，由唯一最终发布点 **`BRH-33`** 独占执行单次 `minor` bump（`v0.45.0`）、完整 C、推送、双仓 tag、Docker D 与人工 Release。由此确保对外发布镜像 `v0.45.0` 及之后全部发布同时具备全部 5 项 LFS PUT 防护与 32 MiB 内存上界。唯一行为轴：`REL-BRH-01` 家族聚合验证检查点。

**Out of scope:** 新增产品代码或测试逻辑（全部行为已由 5 张子卡完成）。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| G-08 家族卡发布规则与 5 张子卡连续提交链 | `PAGER=cat LIBRA_PAGER=cat libra log -n 5 --oneline </dev/null`（2026-11-30T04:22Z）严格依次为 `b94c3d0`（`BRH-25`）→ `4285c9c`（`BRH-30`）→ `6d111d3`（`BRH-32`）→ `1a8856a`（`BRH-29`）→ `7490065`（`BRH-31`），窗口期内无插入其它发布切片；5 张子卡在本计划与 `plan-status.md` 均已达到 `locally-accepted` 且独立 ER-05 均记录 `VERDICT: PASS` |
| 最终合并树聚合实测与 ER-04（2026-11-30T04:24Z） | `api::router::lfs_router::` 70/70（含全部 31 个 `REL-BRH-01` `(new)` 用例及 45 个 M2 Phase B LFS `(new)` 用例）；`ceres::lfs::handler::` 17/17；`integration_git_lfs -- --test-threads=1` 7/7；ER-04 review LFS smoke（`local`）`10 passed, 0 failed`（含 `PASS: HTTP LFS push and clone`）；ER-04 storage-only LFS smoke（`local`）`1 passed, 0 failed (0 skipped)`；双形态运行时 OpenAPI review 100 路由（`910a17a4…`）与 storage-only 37 路由（`f8c9e0b8…`）diff 均为空 |
| 仓外人工 `v0.45.0` release note 审阅稿与 ER-05（2026-11-30T04:33Z） | `<outside-repo>/scratch/release-notes-v0.45.0.md`（非空，72 行 / 11871 字节，SHA-256 `fc9256ae2346e74d58ea55b44494daea60ea1995601dd353d5ae5650a3b65664`；含 Highlights、用户可见变更、401/415/400/413/422 与 32 MiB 回落上限兼容说明、ADR-BRH-08 完整升级/迁移/降级指引、A/B 聚合验证结果与 C③–④ 占位符、已知限制，不含任何自动生成套话）；独立 ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2） |

**Acceptance criteria:**（全部 7 项均为 ER-05 之前可独立核验的 A/B 判据）

- [x] `REL-BRH-01` 全部 5 张子卡（`BRH-25`、`BRH-30`、`BRH-32`、`BRH-29`、`BRH-31`）在本计划与 `plan-status.md` 中均已达到 `locally-accepted`。
- [x] 上述 5 张子卡的 ER-05 代码审查均已记录为 `PASS`。
- [x] 本地仓库最近 5 笔提交依次为 `BRH-25 → BRH-30 → BRH-32 → BRH-29 → BRH-31`，不推送窗口期内无插入其它发布切片。
- [x] 在包含全部 5 张子卡的最终合并树上，`api::router::lfs_router::` 全部新增与回归用例通过。
- [x] 在上述最终合并树上，`ceres::lfs::handler::` 全部新增与回归用例通过。
- [x] 在上述最终合并树上，`integration_git_lfs` 集成测试通过。
- [x] 依据 `REL-BRH-01` 最终合并树 diff 人工撰写的本版 release note 审阅稿（置于仓外临时文件供 C⑧ `--notes-file` 使用，含 Highlights、用户可见变更、401/415/400/413 与 32 MiB 回落上限兼容说明、ADR-BRH-08 降级指引、A/B 验证结果与 C③–④ 结果占位符、已知限制，不含自动生成内容）已就绪供 ER-05 审阅。

**Verification:**（全部 5 项均于 A/B 阶段、ER-05 之前执行）

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::lfs_router::'`（验证 5 张子卡全部 `(new)` 用例在最终合并树全绿）
- [x] `source .env.test && cargo test -p mega2 --lib 'ceres::lfs::handler::'`
- [x] `source .env.test && cargo test -p mega2 --test integration_git_lfs -- --test-threads=1`
- [x] `PAGER=cat LIBRA_PAGER=cat libra log -n 5 --oneline </dev/null`（确认 `BRH-25 → BRH-30 → BRH-32 → BRH-29 → BRH-31` 五张子卡连续提交，窗口期内无插入其它发布切片）
- [x] 人工核验仓外 `<release-notes-file>` 非空且包含模板 ER-04 C⑧ 要求的全部必需段落（Highlights、用户可见变更、含 401/415/400/413 与 32 MiB 上限及 ADR-BRH-08 降级指引的兼容说明、验证结果段含 A/B 实测与 C③–④ 占位符、已知限制，无自动生成内容）

> ER-04 全局门与 G-12 发布边界说明（不计入本卡 A/B `Acceptance criteria` / `Verification` 条目）：本卡在 `REL-BRH-G12` 不推送窗口内执行 review 与 storage-only 双 LFS smoke 及双形态运行时 OpenAPI 取证，完成 A/B 与 ER-05 `PASS` 后作精确签名 + DCO 本地提交并维持 `locally-accepted`；实际版本 bump（`0.44.3 → 0.45.0`）、完整 C①–⑧ 发布动作与双仓 tag/Docker D/人工 Release 由唯一最终发布点 **`BRH-33`** 统一承接，终态 D 落账与 `done/complete` 归位由 **`BRH-16`** 统一登记（ADR-BRH-08）。

**Dependencies:** BRH-31

**Deliverables:** 本计划 `REL-BRH-01` 聚合验收记录；仓外人工 release note 审阅稿（交 `BRH-33` 增补 M3/C③–④ 结果后用于 C⑧）；`plan-status.md` 同步行。

**Implementation write set:** 本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** 汇总 `REL-BRH-01` 五张子卡的全部破坏性变更（401 上传授权、415 非 `identity` `Content-Encoding` 拒绝、400/413 读体长度边界且保持 `libra` 分块兼容、batch 422 与 PUT 32 MiB 硬上限）写入 `v0.45.0` 人工 GitHub Release note 审阅稿与 ADR-BRH-08 降级指引；各产品与错误文档已由对应子卡同步。

**Rollback mode:** `immutable-release`（推送前可按 `REL-BRH-G12`/`REL-BRH-01` 逆序撤回本地提交；推送后前滚新版本，降级指引见 ADR-BRH-08）

**Performance budget:** 本检查点合并全部 5 张子卡并随 `BRH-33`（`v0.45.0`）统一对外发布后，首个包含 LFS PUT 变更的镜像即同时具备 401 授权、415 解压缩旁路、400/413 有界读取、32 MiB 服务端硬上限与 `Vec::with_capacity(grant.size)` 零重分配：HTTP/1.1 读缓冲 `≤ 2 MiB`、`h2c` 读缓冲 `≤ 1 MiB`（统一 `≤ 2 MiB`），实际单块运行峰值 `≤ 66 MiB/req`，保守最坏多块上界 `≤ 130 MiB/req`。

**Estimated scope:** `S`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `family checkpoint of REL-BRH-01; plan release child of REL-BRH-G12`

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=release; axis=REL-BRH-01 家族聚合验证检查点; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=7/12; VER=5/12; landing=0; prod-files=0; scope=S; deps=BRH-31; writeset=序列化于 BRH-31; release=REL-BRH-01 checkpoint / G12 child; split-from=N/A; exception=N/A`

### Task BRH-21: review 下启用 MST/2 必须配置 `auth_token`

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已推提交（`daeb8282`） `669d598`，ER-05 `PASS`）

**Description:** （注：经 `2026-11-29T06:21:57Z` G-12 授权后，`BRH-34` 仅作 `REL-BRH-01` 本地聚合检查点，最终发布与 D 落账统一归属 `BRH-33` → `BRH-16`，本卡专注 review MST/2 配置校验并在 `REL-BRH-G12` 窗口内本地提交。）

本卡产品代码改四处：
- **`src/config/validate.rs`**：将 `validate_mst2_config`（`:277-308`）签名改为 `fn validate_mst2_config(config: &Mst2Config, push_policy: &PushPolicy) -> Result<(), MegaError>`（`PushPolicy` 定义于 `src/config/model.rs:634-643`，仅 derive `Clone` 未 derive `Copy`，按共享引用传参避免 E0507），在 `Config::validate(&self)`（`validate.rs:122,132`）中以 `validate_mst2_config(&self.mst2, &self.monorepo.push_policy)` 调用；新增校验放在 `projection_observation_enabled` 检查（`:278-282`）与 `!config.enabled` 早退（`:283-285`）之后、既有空白 token 校验（`:297-306`）旁，当 `*push_policy == PushPolicy::Review` 且 `config.enabled` 而 `config.auth_token.is_none()` 时返回 `MegaError::Other`，错误信息包含 `mst2.auth_token`。
- **既有测试** `config_validate_mst2_checks_enabled_identity_and_configured_token` 中「enabled 且无 token 仍有效」的断言改为：review 下必须拒绝；trunk + `push_auth` 下仍然有效。
- **既有测试夹具**（全仓逐处核实 `mst2.enabled = true` / `isolated_config` 调用点）：
  - `src/config/validate.rs:2601-2623`（`typed_projection_writer_is_default_off_and_requires_native_publication`，`valid_config()` 经 `isolated_config` 默认 `PushPolicy::Review` 且 `mst2.auth_token = None`，`:2619-2621` 在无 token 下置 `mst2.enabled = true` 并调用 `config.validate().unwrap()`）：在 `:2607` 后（紧接 `instance_uuid` 之后、`:2608-2619` 循环之前）补上 `config.mst2.auth_token = Some("test-mst2-token".into())`，保持全部 `projection_observation_enabled` 断言不变；
  - `src/config/reload.rs:1314-1324`（`config::reload::tests::projection_writer_toggle_requires_restart_and_preserves_live_snapshot`，测试夹具构造 review 配置且 `mst2.enabled=true` 未配 `auth_token`）：仅在测试夹具中补上 `current.mst2.auth_token = Some("test-mst2-token".into())`，保持该测试的全部 reload/snapshot 断言不变。
  （其余全部 MST/2 夹具已逐一核实：`commands/config.rs:1111`、`validate.rs:2687`、`pages.rs:1075-1077`、`snapshot_request_tests.rs:49-51` 均已配 `auth_token`，`snapshot_content_tests.rs:721-725` 与 `native_publication_push_tests.rs:19-20` 均为 `PushPolicy::Trunk`。）
- **`src/config/model.rs`** 中 `auth_token` 的注释同步更新。

storage-only 的无 token 实验模式保持不变。唯一行为轴：review 下 MST/2 必须配 token。

**Out of scope:** MST/2 协议本身；storage-only。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `validate_mst2_config` 签名与校验规则 | `src/config/validate.rs:132`（传 `(&self.mst2, &self.monorepo.push_policy)`）、`:277-313`（`*push_policy == PushPolicy::Review && config.auth_token.is_none()` 返回 `MegaError::Other("mst2.auth_token is required when mst2.enabled is true in review mode")`）；`src/config/model.rs:1206-1212` 注释已同步 |
| 夹具与全部 5 个 `(new)` 具名用例 | `src/config/validate.rs:2606-2629`（`typed_projection_writer_is_default_off_and_requires_native_publication` 补 `auth_token`）、`:2632-2692`（`config_validate_mst2_checks_enabled_identity_and_configured_token` 改写为 review 拒绝 + trunk `storage_only_token` 通过）、`:2695-2756`（全部 5 个 `(new)` 用例）；`src/config/reload.rs:1314-1339`（`projection_writer_toggle_requires_restart_and_preserves_live_snapshot` 夹具 `:1320` 补 `auth_token`） |
| ER-06 文档同步 | `docs/architecture.md:127`、`docs/architecture.zh.md:126`、`docs/errors.md:198-200`、`docs/errors.en.md:198-200`（中英成对登记 review 形态启用 MST/2 必填 `mst2.auth_token` 与 `storage-only` 保留实验模式） |
| A/B、fmt/clippy、CLI 与 ER-05（2026-11-30T04:50Z） | `cargo fmt --check` 及 `rustfmt +nightly --edition 2024 --check`（3 个 BRH-21 Rust 文件）均 exit 0；`cargo clippy --all-targets --all-features -- -D warnings` 0 警告；`cargo build -p mega2` exit 0；`config::` 279/279（含全部 5 个 `(new)` 用例及 3 处既有测试）；CLI VER2（review + `MST2__ENABLED=true` 无 token）退出码 `1`，输出 `Other error: mst2.auth_token is required when mst2.enabled is true in review mode` 且零 secret；CLI VER3（补 `MEGA_MST2__AUTH_TOKEN=<测试值>`）退出码 `0` 且不回显 secret；CLI VER4（默认 `config/config-review.toml`）退出码 `0`；额外验证 storage-only 形态（临时 secret 文件替换 `config/config-storage-only.toml` 与 `config/config-storage-only.none.toml`）启用 MST/2 无 token 退出码 `0`；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2） |

**Acceptance criteria:**

- [x] review + 启用 + 无 token 时校验失败（new）。
- [x] 上一条的错误信息包含 `mst2.auth_token`（new）。
- [x] review + 启用 + 有 token 时校验通过（new）。
- [x] trunk + `push_auth=token` + 启用 + 无 token 时校验通过（new）。
- [x] review + 未启用时校验通过（new）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'config::'`（含 `(new)` 用例：`review_mst2_requires_token`、`review_mst2_error_names_token`、`review_mst2_with_token_ok`、`storage_only_mst2_lab_mode_ok`、`review_mst2_disabled_ok`，以及改写后的 `config_validate_mst2_checks_enabled_identity_and_configured_token`、夹具补 token 后的 `typed_projection_writer_is_default_off_and_requires_native_publication` 与 `projection_writer_toggle_requires_restart_and_preserves_live_snapshot`）
- [x] `MEGA_MST2__ENABLED=true MEGA_MST2__INSTANCE_UUID=12345678-1234-4234-9234-123456789abc cargo run -p mega2 -- --config config/config-review.toml config validate`：退出码非 0，输出包含 `mst2.auth_token`，且不包含 secret。
- [x] 在上一条基础上再加 `MEGA_MST2__AUTH_TOKEN=<测试值>`：退出码为 0。
- [x] `cargo run -p mega2 -- --config config/config-review.toml config validate`：退出码为 0。

**Dependencies:** BRH-34

**Implementation write set:** `src/config/validate.rs`、`src/config/model.rs`、`src/config/reload.rs`（仅 `#[cfg(test)]` 夹具，不计入生产文件）、`docs/architecture.md`、`docs/architecture.zh.md`、`docs/errors.md`、`docs/errors.en.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:**
- `docs/architecture.md:126` 与 `docs/architecture.zh.md:125`（成对文档）以及 `model.rs` 注释：说明 review 形态下启用 MST/2 需要 token。
- `docs/errors.md`、`docs/errors.en.md`：按 GC-04 登记 review 形态启用 MST/2 缺失 `mst2.auth_token` 时的启动/`config validate` 失败文案（复用既有 `MegaError::Other`，无新增错误变体）。
- 破坏性：review 下启用 MST/2 但未配置 token 时无法启动（BRH-28 已登记生产配置）。

**Rollback mode:** `immutable-release`（降级指引见 ADR-BRH-08）

**Estimated scope:** `M`

**Version increment:** `N/A`（原 `minor` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=review MST/2 token 必填; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=5/8; VER=4/8; landing=1; prod-files=2; scope=M; deps=BRH-34; writeset=序列化于 BRH-34; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-10: OpenAPI 路由缺席、写操作分类清单与 storage-only 快照守卫

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release child of REL-BRH-G12`，已推提交（`daeb8282`） `a27a732`，ER-05 R2 `PASS`）

**Description:** 在 `src/server/http_server.rs` 新增装配期回归守卫测试（若尚无可测入口，本卡抽出 `build_openapi(config)`）：

1. **缺席：** review 与 trunk 装配后的 OpenAPI 中都没有 `/bots` 与 `merge-no-auth`。
2. **全量分类清单：** 用 `http_server` 装配 OpenAPI 的同一逻辑取得 review 的全部写操作，与固定分类清单逐项比对（任何新增未分类的 review 写路由都会使该测试失败）。类别为 `actor`、`admin`、`ci-hmac`、`retired-410`、`read-via-post`、`lfs-token`、`lfs-grant`；`fastcdc` 特性下的 media 写路由以 `#[cfg(feature = "fastcdc")]` 追加到清单。非 OpenAPI 的补充清单（`/info/lfs` 别名、raw `/file/*`、MST/2 三个写入口、Git smart HTTP）一并登记，其中 MST/2 与 `fastcdc` media 的逐端点运行时匿名 401 探测拆出由 BRH-33 承接；各 OpenAPI `actor`/`admin` 写入口的匿名 401/403 回归已由 Phase 2 各卡各自的单测/集成测试与计划完成门 `cargo test --all` 覆盖。
3. **快照：** 通过抽出的 `build_openapi(config)` 加载 `config/config-storage-only.toml`（与 BRH-01 运行时取证一致的 `oci.enabled=true`、`views` 与 `traces.enabled=false` 开关），断言 storage-only 装配后的「方法 + 路径」与 BRH-01 基线一致。

唯一行为轴：OpenAPI 缺席分类与 trunk 快照守卫。本卡拆出 BRH-33。

**Out of scope:**
- MST/2 与 `fastcdc` media 写入口的逐端点运行时匿名 401 探测：由 BRH-33 承接。
- Git smart HTTP 内部鉴权：永久非目标。
- 收口记账：由 BRH-16 承接。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `build_openapi(config)` 单一真源与 5 个 `(new)` 守卫 | `src/server/http_server.rs:941`（`app()` 直接调用 `build_openapi(config.as_ref())`）、`:1125-1147`（`pub(crate) fn build_openapi(config: &Config) -> utoipa::openapi::OpenApi`）、`:2703-3148`（`ReviewWriteAuthClass` 7 类、`NON_OPENAPI_REVIEW_WRITE_SURFACES` 6 项补充清单、`load_repo_config_for_openapi` `:2743` 持 `env_lock()` 避免与环境变量负例测试竞态、默认 59 写操作 + `fastcdc` 5 media 写操作共 64 项、5 个 `(new)` 用例：`bot_routes_absent_from_review_openapi` `:2942`、`anonymous_merge_route_absent_from_review_openapi` `:2963`、`review_write_operations_are_classified` `:2984`、`review_fastcdc_write_operations_are_classified` `:2998`、`storage_only_route_snapshot` `:3040`） |
| ER-06 文档同步 | `docs/refactoring/integration.md:55`（补齐 `integration_api_write_trunk` 的 BRH-06/14/07/24/26 review 鉴权与显式复用覆盖说明）与 `:554-562`（登记 BRH-10 OpenAPI 缺席/分类/快照守卫与验证命令） |
| VER1–VER4、fmt/clippy、ER-04 与 ER-05（2026-11-30T05:53Z） | `rustfmt +nightly --edition 2024 --check src/server/http_server.rs` exit 0；`cargo clippy --all-targets --all-features -- -D warnings` 0 警告；`cargo build -p mega2` exit 0；VER1 `server::`（默认）38/38；VER2 `server::`（`--features fastcdc`）39/39；VER3 受控负例：临时在 `build_openapi` 注入未分类 `POST /api/v1/__brh10_unclassified_probe` 后 `review_write_operations_are_classified` 立即 FAIL（`unclassified routes: ["POST /api/v1/__brh10_unclassified_probe"]`），撤销后全绿通过；VER4 零命中守卫 `rg -n "BotIdentity|BotsStorage|merge_no_auth|MEGA_BOT_TOKEN_HMAC_SECRET|BOT_TAG" src tests config` 退出码 `1`（0 命中）；ER-04 review LFS smoke（`local`）`10 passed, 0 failed`（含 `PASS: HTTP LFS push and clone`）；ER-04 storage-only LFS smoke（`local`）`1 passed, 0 failed (0 skipped)`；独立 ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2） |
| VER5/VER6 双形态运行时 OpenAPI 基线逐行比对（2026-11-30T05:27Z） | storage-only：37 路由、SHA-256 `f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60`，与 BRH-01 基线 diff 为空；review：100 路由、SHA-256 `910a17a46bd88a6eb6c4b284b43d6a56546db1e1a2be507675438a5728dac96d`，相对 BRH-01 109 路由基线仅删除预期的 9 行（无任何新增或意外删除）：`-DELETE /api/v1/bots/{bot_id}/tokens/{id}`、`-DELETE /api/v1/bots/{id}/installations/{installation_id}`、`-GET /api/v1/bots/{bot_id}/tokens`、`-GET /api/v1/bots/{id}/installations`、`-PATCH /api/v1/bots/{id}/installations/{installation_id}`、`-POST /api/v1/bots/{bot_id}/tokens`、`-POST /api/v1/bots/{bot_id}/tokens/revoke_all`、`-POST /api/v1/bots/{id}/installations`、`-POST /api/v1/cl/{link}/merge-no-auth` |

**Acceptance criteria:**

- [x] review 装配后的 OpenAPI 中不存在 `/bots` 路由（new，`bot_routes_absent_from_review_openapi`）。
- [x] review 装配后的 OpenAPI 中不存在 `merge-no-auth` 路由（new，`anonymous_merge_route_absent_from_review_openapi`）。
- [x] 默认特性下，固定分类清单覆盖 review 装配后的全部写操作（new，`review_write_operations_are_classified`）。
- [x] 启用 `fastcdc` 特性时，固定分类清单覆盖含 media 写路由的 review 全部写操作（new，`review_fastcdc_write_operations_are_classified`）。
- [x] 以 `config/config-storage-only.toml`（含与 BRH-01 一致的 `oci`/`views`/`traces` 开关）经 `build_openapi(config)` 生成的 storage-only 装配快照与 BRH-01 基线一致（new，`storage_only_route_snapshot`）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'server::'`（含 4 个默认特性 `(new)` 用例：`bot_routes_absent_from_review_openapi`、`anonymous_merge_route_absent_from_review_openapi`、`review_write_operations_are_classified`、`storage_only_route_snapshot`）
- [x] `source .env.test && cargo test -p mega2 --features fastcdc --lib 'server::'`（含 `(new)` 用例 `review_fastcdc_write_operations_are_classified`）
- [x] 手工证据：临时加入的未分类路由使分类用例失败，撤销后通过。
- [x] 零命中守卫：pattern `BotIdentity|BotsStorage|merge_no_auth|MEGA_BOT_TOKEN_HMAC_SECRET|BOT_TAG`，paths `src tests config`。
- [x] storage-only 取证后与基线 diff 为空。
- [x] review 取证后与基线的 diff 只包含本计划预期删除的行（逐行列出）。

> ER-04 全局表面门（不计入本卡 Verification 条目）：本卡改动 `src/server/http_server.rs`，验收时按「执行检查必备需求·ER-04」另行执行 review 与 storage-only 两个 LFS smoke 及双形态运行时 OpenAPI 取证。

**Dependencies:** BRH-21

**Implementation write set:** `src/server/http_server.rs`、`docs/refactoring/integration.md`、本计划、`plan-status.md`

**Release write set:** `N/A`（`plan release child of REL-BRH-G12`，随唯一发布点 `BRH-33` 一次性 `minor` 发布 `v0.45.0`）

**Files likely touched:** 同上

**Docs and compatibility impact:** 在 `integration.md` 登记新增 OpenAPI 分类与快照守卫，并同步刷新 `integration.md:55` 的 `integration_api_write_trunk` 覆盖说明（补入 BRH-06/14/07/24/26 新增的 review 鉴权与显式复用场景）。无用户可见变化。

**Rollback mode:** `immutable-release`（降级指引见 ADR-BRH-08）

**Estimated scope:** `S`

**Version increment:** `N/A`（原 `patch` 并入 `REL-BRH-G12` 唯一发布点 `BRH-33` `v0.45.0`）

**Release boundary:** `plan release child of REL-BRH-G12`（用户 `2026-11-29T06:21:57Z` 授权 G-12）

**C/D coverage from:** `BRH-33`（`REL-BRH-G12`）

**Granularity:** `type=implementation; axis=OpenAPI 缺席分类与 trunk 快照守卫; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=5/8; VER=6/8; landing=1; prod-files=1; scope=S; deps=BRH-21; writeset=序列化于 BRH-21; release=plan release child of REL-BRH-G12; split-from=N/A; exception=N/A`

### Task BRH-33: MST/2 与 `fastcdc` media 写入口逐端点匿名 401 回归守卫

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（`plan release point of REL-BRH-G12`，`0.44.3 → 0.45.0`，提交 `53bd31b` + ER-09 合并 `daeb8282`，已推 `origin/main` 与 `v0.45.0` tag/Release；远端 D 实测 `2026-11-30T09:13Z`：D-ME `46386141747` `completed/success`、D-RG `46386141740` `pending`、D-DK `46386446016` `completed/failure`〔`release-gate` 缺 `megaui` `v0.45.0` tag〕）

**Description:** 在 `src/server/http_server.rs` 的 `#[cfg(test)]` 模块中，针对未在 Phase 2 逐端点实测运行时匿名拒绝的两类 review 写入口，逐端点新增独立运行时匿名探测测试（经 `http_server::app()` 发送带合法请求体的匿名请求，断言返回 401）：

1. **MST/2 三个写入口（`snapshot_router.rs:41-46`，非 OpenAPI）：** review、`mst2.enabled=true` 且配置 `auth_token` 时，分别探测 `POST /api/v2/snapshots/resolve`、`POST /api/v2/snapshots/leases/{lease_id}/renew`、`DELETE /api/v2/snapshots/leases/{lease_id}`。
2. **`fastcdc` media 五个写入口（`lfs_media.rs:39-59,161-380`，`#[cfg(feature = "fastcdc")]`）：** 分别探测 `POST /api/v1/lfs/libra/media/v1/manifests`、`PUT /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/pages/{page_no}`、`POST /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/seal`、`PUT /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/chunks/{chunk_hash}`、`POST /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/finalize`。

本卡不改动任何生产代码，仅新增测试与同步 `integration.md`（另随 `REL-BRH-G12` C③ `cargo +nightly fmt --all --check` 合并对 `src/api/router/lfs_router.rs:4273-4279` 仅 `#[cfg(test)]` 内的 nightly 导入分组对齐，零生产改动、零行为变化）。唯一行为轴：MST/2 与 fastcdc media 匿名 401 守卫。本卡自 BRH-10 拆出。

**Out of scope:**
- OpenAPI 路由缺席、分类清单与 storage-only 快照：已由 BRH-10 完成。
- 收口记账：由 BRH-16 承接。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 8 个 `(new)` 逐端点匿名 401 运行时守卫（经完整 `http_server::app()`） | `src/server/http_server.rs:3154-3432`：`review_guard_app`（`:3154`，review + `mst2.enabled=true` + `mst2.auth_token` 装配真实 `http_server::app()`）；3 个 MST/2 写入口用例（`review_mst2_resolve_rejects_anonymous_401` `:3216` 使用合法 `ResolveRequest` `{"target":{"kind":"latest"},"scope":"/","lease_seconds":600}`、`review_mst2_lease_renew_rejects_anonymous_401` `:3237`、`review_mst2_lease_release_rejects_anonymous_401` `:3256`）；5 个 `#[cfg(feature = "fastcdc")]` media 写入口用例（`sample_media_manifest_and_page` 构造并自检合法 `MediaManifest`/`ManifestPage` JSON 及规范 `parsed.id()` `manifest_id`：`review_media_prepare_rejects_anonymous_401` `:3325`、`review_media_put_page_rejects_anonymous_401` `:3346`、`review_media_seal_rejects_anonymous_401` `:3369`、`review_media_upload_chunk_rejects_anonymous_401` `:3391`、`review_media_finalize_rejects_anonymous_401` `:3414`） |
| ER-06 文档同步与版本面 | `docs/refactoring/integration.md:564-571`（登记 BRH-33 8 个逐端点匿名 401 守卫）；`Cargo.toml:3` 与 `Cargo.lock` 递增 `0.44.3 → 0.45.0`；`src/api/router/lfs_router.rs:4273-4279` `#[cfg(test)]` 导入分组对齐（C③ `cargo +nightly fmt --all --check` 零差异前置） |
| VER1/VER2、C③/C④ 全量本地门与 ER-04 实测（2026-11-30T06:25Z–08:03Z） | `cargo +nightly fmt --all --check` exit 0；`cargo clippy --all-targets --all-features -- -D warnings` 0 警告；VER1 `server::`（默认）41/41；VER2 `server::`（`--features fastcdc`）47/47；C④ `cargo build -p mega2` / `cargo build --features fastcdc -p mega2` / `cargo build --bins --tests` 均 exit 0（零项目警告）；C③ 全量工作区 `cargo nextest run --workspace --no-fail-fast`（隔离 `mega2-brh-it` PostgreSQL/Redis/RustFS/`git-cli` 栈，`Cargo.toml` `doctest = false`）：**24 suites、3,419 passed / 0 failed / 3 pre-existing ignored**（exit 0）；ER-04 review LFS smoke（`local`）`10 passed, 0 failed`（含 `PASS: HTTP LFS push and clone`）、storage-only LFS smoke（`local`）`1 passed, 0 failed (0 skipped)`；双形态运行时 OpenAPI review 100 路由（`910a17a4…`）与 storage-only 37 路由（`f8c9e0b8…`）diff 均为空 |
| 仓外最终 `v0.45.0` 人工 Release Note 与 ER-05（2026-11-30T08:25Z） | `<outside-repo>/scratch/release-notes-v0.45.0.md`（最终发布稿 78 行，SHA-256 `b5df810a9fbdbaaddf3d99de48a1e44ce8286da5a65851fefd81303a6167abb8`，含 `BRH-33` 完整 C③–④ 与 ER-09 合树复验结果，无占位符与自动生成套话；合树前定稿 SHA-256 `90e769de…`）；独立 ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2） |
| C⑤–⑧ 发布、ER-09 合并与远端 D 登记（2026-11-30T08:56Z–09:13Z） | `BRH-33` 签名+DCO 提交 `53bd31b61237a5377b59478d01c5292525b9a451`；ER-09 合并 `origin/main`（`fc807bf3b865552aff22f9409144946cc6edf396`，`v0.44.7`，解决 11 处冲突并将 `m20261128_000100_drop_bot_tables` 置于 `Migrator::migrations()` 末尾）于签名+DCO 合并提交 `daeb8282c3b9b6c48a647af68a9b1a5ad11c65a6`；合树复验全绿（`cargo +nightly fmt --all --check` exit 0、`clippy --all-targets --all-features -- -D warnings` 0 警告、`cargo build` 默认/`fastcdc`/`--bins --tests` 均 exit 0、`jupiter::migration::` 99/99、`config::` 287/287、`lfs_router::` 70/70、`github_sync::` 28/28、`cl_router::` 15/15、`api::oauth::` 30/30、`bot_bearer_with_session_resolves_user` 1/1、`server::` 默认 41/41 & `fastcdc` 47/47、零命中守卫 0 命中、ER-04 双 LFS smoke 通过、双形态 OpenAPI：review 100 路由 `910a17a4…` 与 storage-only 41 路由 `62f1f5b1…`〔含 37 条核心 `BRH-01` 基线零 diff + `origin/main` 4 条 `github-sync`〕）；已推 `origin/main`、创建并推送 PGP 签名标注 tag `v0.45.0`（tag 对象 `f748558`，`Good signature`）与人工 GitHub Release `https://github.com/gitmono-dev/mega2/releases/tag/v0.45.0`。远端 D 实测快照（`2026-11-30T09:13Z`，`headSha=daeb8282c3b9b6c48a647af68a9b1a5ad11c65a6`）：D-ME（`Mono Engine deploy`）run `46386141747` **`completed/success`**（`09:11:22Z`）、D-RG（`Repository gates`）run `46386141740` **`pending`**（`updatedAt: 08:57:34Z`）、D-DK（`docker-build-push`，tag `v0.45.0`）run `46386446016` **`completed/failure`**（`09:02:12Z`：job `release-gate` `141737885914` 于 `09:02:03Z` `failure` — `tag v0.45.0 did not appear in gitmono-dev/megaui within 120 s`，job `build` `141739054208` `skipped`，job `docker` `141739053217` 于 `09:02:11Z` `failure` `BUILD_RESULT: skipped`；与 `OX-284` `v0.44.7` `fc807bf` 先例相同，且 `megaui` 跨仓 tag 属 `DEFER-BRH-01`/`DEP-BRH-03` 用户豁免范围外；按用户 `2026-11-29T08:38Z` 指示免等 CI 并依 ER-07 诚实保持 `remote-pending`） |

**Acceptance criteria:**

- [x] review、`mst2.enabled=true` 且配置 `auth_token` 时，匿名 `POST /api/v2/snapshots/resolve` 返回 401（new，`review_mst2_resolve_rejects_anonymous_401`）。
- [x] 上述配置下，匿名 `POST /api/v2/snapshots/leases/{lease_id}/renew` 返回 401（new，`review_mst2_lease_renew_rejects_anonymous_401`）。
- [x] 上述配置下，匿名 `DELETE /api/v2/snapshots/leases/{lease_id}` 返回 401（new，`review_mst2_lease_release_rejects_anonymous_401`）。
- [x] 启用 `fastcdc` 特性时，匿名 `POST /api/v1/lfs/libra/media/v1/manifests` 返回 401（new，`review_media_prepare_rejects_anonymous_401`）。
- [x] 启用 `fastcdc` 特性时，匿名 `PUT /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/pages/{page_no}` 返回 401（new，`review_media_put_page_rejects_anonymous_401`）。
- [x] 启用 `fastcdc` 特性时，匿名 `POST /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/seal` 返回 401（new，`review_media_seal_rejects_anonymous_401`）。
- [x] 启用 `fastcdc` 特性时，匿名 `PUT /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/chunks/{chunk_hash}` 返回 401（new，`review_media_upload_chunk_rejects_anonymous_401`）。
- [x] 启用 `fastcdc` 特性时，匿名 `POST /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/finalize` 返回 401（new，`review_media_finalize_rejects_anonymous_401`）。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'server::'`（含 3 个 MST/2 `(new)` 用例：`review_mst2_resolve_rejects_anonymous_401`、`review_mst2_lease_renew_rejects_anonymous_401`、`review_mst2_lease_release_rejects_anonymous_401`）
- [x] `source .env.test && cargo test -p mega2 --features fastcdc --lib 'server::'`（含 5 个 media `(new)` 用例：`review_media_prepare_rejects_anonymous_401`、`review_media_put_page_rejects_anonymous_401`、`review_media_seal_rejects_anonymous_401`、`review_media_upload_chunk_rejects_anonymous_401`、`review_media_finalize_rejects_anonymous_401`）

> ER-04 全局表面门（不计入本卡 Verification 条目）：本卡改动 `src/server/http_server.rs`（`#[cfg(test)]`），验收时按「执行检查必备需求·ER-04」另行执行 review 与 storage-only 两个 LFS smoke 及双形态运行时 OpenAPI 取证。

**Dependencies:** BRH-10

**Implementation write set:** `src/server/http_server.rs`（仅 `#[cfg(test)]` 守卫用例，不计入生产文件）、`src/api/router/lfs_router.rs`（仅 `#[cfg(test)]` `:4273-4279` nightly rustfmt 导入分组对齐，不计入生产文件）、`docs/refactoring/integration.md`、本计划、`plan-status.md`

**Release write set:** `Inherited`（`REL-BRH-G12` 整份计划唯一最终发布点：`Cargo.toml` 单次 `minor` 递增 `0.44.3 → 0.45.0` + `Cargo.lock`）

**Files likely touched:** 同上

**Docs and compatibility impact:** 在 `integration.md` 登记 MST/2 与 `fastcdc` media 逐端点匿名 401 回归守卫；本卡作为 `REL-BRH-G12` 唯一最终发布点，同时承接整份计划 `v0.45.0` 的完整 C①–⑧ 发布、人工 GitHub Release note 与双仓同名标注 tag。

**Rollback mode:** `immutable-release`（降级指引见 ADR-BRH-08）

**Estimated scope:** `S`

**Version increment:** `minor`（`0.44.3 → 0.45.0`，`REL-BRH-G12` 整份计划唯一发布点）

**Release boundary:** `plan release point of REL-BRH-G12`

**C/D coverage from:** `self`（D-RG、D-ME、D-DK；覆盖本卡及 `REL-BRH-G12` 全部前驱成员 `BRH-02..BRH-10` 与 `BRH-01`/`BRH-28` D-RG，结果由 BRH-16 登记）

**Granularity:** `type=implementation; axis=MST/2 与 fastcdc media 匿名 401 守卫（兼 REL-BRH-G12 唯一最终发布点）; recovery=推送前 revert，推送后前滚; complete=yes; self-contained=yes; AC=8/8; VER=2/8; landing=0; prod-files=0; scope=S; deps=BRH-10; writeset=序列化于 BRH-10; release=plan release point of REL-BRH-G12; split-from=BRH-10; exception=N/A`

### Task BRH-16: 终态仅证据收口

**Task type:** `release`（ER-08 终态仅证据收口）

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（ER-08 终止链末端提交：不 bump、不打 tag、不发布 Release；提交并推送至 `origin/main` 后自身 D-RG 与前驱 `BRH-33` 远端 D 终态结论由下一次 `plan-status.md` 例行同步补记）

**Description:** 在 BRH-33 的 D 结果取得之后执行：
- 登记 BRH-33 的 D 证据；
- 核对前驱卡的终态与完成判据；
- 在 `plan-long.md` SB-02 登记备注。

本计划在 `plan-status.md` 中保持 `实施中`；本卡推送后置为 `in-progress`/`remote-pending`。本卡不 bump、不打 tag、不发布 Release。

本卡自身的 D 结果（SHA、run ID、观察时间、结论）、本卡的 `done/complete`，以及本计划改为 `已收口`，均按终止链例外由下一次 `plan-status.md` 例行同步补记。

唯一行为轴：终态证据收口。

**Out of scope:** 产品行为。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 终态规则 | `plan-template.md` ER-08 与「使用规则」 |
| 状态取值 | `plan-status.md:1622`（`未启动` / `实施中` / `已收口` / `已排期`） |
| `BRH-33` 发布与远端 D 快照（`2026-11-30T09:13Z`） | `BRH-33` 提交 `53bd31b61237a5377b59478d01c5292525b9a451`，ER-09 合并 `origin/main` `fc807bf`（`v0.44.7`）于 `daeb8282c3b9b6c48a647af68a9b1a5ad11c65a6`（PGP + DCO），已推 `origin/main`；PGP 签名标注 tag `v0.45.0`（`f748558`，`Good signature`）与人工 GitHub Release `https://github.com/gitmono-dev/mega2/releases/tag/v0.45.0`（仓外文案 SHA-256 `b5df810a…`）已发布；`daeb8282` 远端 D 实测（`2026-11-30T09:13Z`）：D-ME `46386141747`（`Mono Engine deploy`，**`completed/success`**，`09:11:22Z`）、D-RG `46386141740`（`Repository gates`，**`pending`**，`updatedAt: 08:57:34Z`）、D-DK `46386446016`（`docker-build-push` on `v0.45.0`，**`completed/failure`**，`09:02:12Z`：`release-gate` `141737885914` 因 `gitmono-dev/megaui` 缺 `v0.45.0` tag 拒单、`build` `141739054208` `skipped`、`docker` `141739053217` `failure`，与 `OX-284` `v0.44.7` 先例相同且 `megaui` 属 `DEFER-BRH-01`/`DEP-BRH-03` 豁免范围外）。按用户 `2026-11-29T08:38Z` 免等 CI 指示与 ER-07，严禁虚构远端 D 绿灯，全部 32 张前驱卡（`BRH-01..15, BRH-17..26, BRH-28..34`）诚实记为 `in-progress`/`remote-pending` |
| 终态文档同步与 VER1–VER3 实测（`2026-11-30T09:15Z`） | `docs/plan/plan-long.md` SB-02 新增唯一 1 行 `BRH` 备注（VER1 严格命中 1 行）；`docs/plan/plan-status.md` `计划一览` 保持 `**实施中**` 并写明 `BRH-16 D 待补记`（VER2 通过），`## 五` 5.4 完整登记 `DEFER-BRH-01..05, 08..13`；`libra status --short --branch` 相对开工前基线仅含本计划、`plan-status.md`、`plan-long.md` 及保留的 5 个他人未提交文件（VER3 通过）；跨 `3c3df5f..53bd31b` 零新增 crate 级 `#![allow(...)]`；最终树 `daeb8282` Feishu 投影用例 `write_actor_feishu_projection`（`api::oauth::` 30/30）与 `bot_bearer_with_session_resolves_user`（1/1）均 PASS |

**Acceptance criteria:**

- [ ] BRH-33 的 D-RG、D-ME、D-DK 结果（SHA、run ID、结论）已登记。（按 ER-07 留空待补记：`daeb8282` 与 run ID 及 `2026-11-30T09:13Z` 实测均已诚实登记 — D-ME `46386141747` `completed/success`、D-RG `46386141740` `pending`、D-DK `46386446016` `completed/failure`〔`release-gate` 缺 `megaui` `v0.45.0` tag〕；因 D-RG 仍在排队且 D-DK 受跨仓 `megaui` tag 阻塞，按用户 `2026-11-29T08:38Z` 免等 CI 指示不虚构全绿，待 D-RG 完成与 `megaui` 配对发版/前滚裁定后补记。）
- [ ] BRH-16 以外的全部卡为 `done`/`complete`。（按 ER-07 留空待补记：`BRH-01..15, BRH-17..26, BRH-28..34` 全部 32 张前驱卡均已 ER-05 `PASS`、签名提交并推送至 `origin/main` `daeb8282` / `v0.45.0`，因 `BRH-33` 远端 D-RG `pending` 且 D-DK `completed/failure`〔跨仓 `megaui` 缺 tag〕诚实保持 `in-progress`/`remote-pending`、零 `blocked`，待远端 D 终态闭合后统一归位 `done`/`complete`。）
- [ ] 完成判据中不依赖 BRH-16 自身 D 的各项已勾选。（按 ER-07 留空待补记：13 项完成判据中不依赖远端 D 的 11 项已勾选并附依据；依赖 `BRH-33` 远端 D 绿灯的第 2、8 项留空待远端 D 完成后补记。）
- [x] 每个已勾选项都附有依据。（`## 完成判据` 全部 11 个已勾选项均逐条附实测依据、提交 SHA 或运行计数。）
- [x] `plan-long.md` SB-02 已登记一行备注。
- [x] `plan-status.md` 中本计划状态列为 `实施中`。
- [x] `plan-status.md` 中本计划一句话进度写明「BRH-16 D 待补记」。
- [x] DEFER-BRH-* 已在 `plan-status.md` 的 DEFER 汇总中登记。（`DEFER-BRH-01..05, 08..13` 全部登记于 `plan-status.md` `## 五` 5.4。）

**Verification:**

- [x] allowlist 守卫：`rg -n "BRH" docs/plan/plan-long.md` 只允许命中 SB-02 下的 1 行。
- [x] `rg -n "plan-20261128-bot-removal-hardening" docs/plan/plan-status.md` 命中「计划一览」中的一行，且该行状态列为 `实施中`（锚点定位，以状态列为判据）。
- [x] `libra status --short --branch` 相对开工前基线无本计划、`plan-status.md` 与 `plan-long.md` 以外的新增或修改（保留 GC-12 下开工前既有的他人未提交改动）。

**Dependencies:** BRH-33

**Deliverables:** 终态证据；`plan-status.md` 更新；SB-02 备注。

**Implementation write set:** 本计划、`docs/plan/plan-status.md`、`docs/plan/plan-long.md`

**Release write set:** `N/A`

**Files likely touched:** 同上

**Docs and compatibility impact:** `plan-long.md` SB-02 备注。

**Rollback mode:** `revert`

**Estimated scope:** `S`

**Version increment:** `N/A`

**Release boundary:** `independent`（终态仅证据收口）

**C/D coverage from:** `self`（D-RG；按终止链例外补记）

**Granularity:** `type=release; axis=终态仅证据收口; recovery=revert 文档; complete=yes; self-contained=yes; AC=8/12; VER=3/12; landing=0; prod-files=0; scope=S; deps=BRH-33; writeset=序列化于 BRH-33; release=independent; split-from=N/A; exception=N/A`

## 测试矩阵

| 类别 | 必须覆盖 | Target |
|---|---|---|
| 单元 | 提取器、守卫状态、各写入口鉴权、MST/2 校验、LFS 授权、`fastcdc` media 匿名 401 | `--lib 'api::oauth::'`、`'contract::policy::guard::'`、`'api::router::…'`、`'config::'`、`'server::'`、`--features fastcdc --lib 'server::'` |
| 集成（DB） | 删表、共享对象保留、幂等、故障回滚 | `--lib 'jupiter::migration::'` |
| 集成（进程） | review 产品写/tag 写、作者归属、匿名合并迁移、trunk 不变 | `--test integration_api_write_trunk`、`integration_git_ssh`、`integration_git_cli` |
| CLI | `config validate` | BRH-21 |
| HTTP API | 401/403/404、无副作用、OpenAPI | 运行时取证 |
| 迁移 | 同集成（DB） | — |
| 配置 | review MST/2 | BRH-21 |
| Git 协议 | review 与 storage-only 的 LFS push/clone | `scripts/git_protocol_smoke.sh`（review + local + `MEGA2_HTTP_REPO_URL`）、`scripts/git_protocol_smoke_storage_only.sh`（storage-only + local + `MEGA2_HTTP_REPO_URL` + `MEGA2_IT_SEED_TOKEN` + `MEGA2_SMOKE_CASE='HTTP LFS push and pull (trunk)'`）、`--test integration_git_lfs`（ER-04 全局门覆盖 BRH-20、BRH-23、BRH-25、BRH-30、BRH-32、BRH-29、BRH-31、BRH-34、BRH-10、BRH-33） |
| 安全 | Feishu、PAT（唯一 owner、不入日志）、trunk 不做身份查询、管理员 | BRH-18、BRH-22 等 |
| 性能 | 单次会话查询 | `actor_single_session_lookup` |
| live/gated | 生产计数、备份确认、webhook、MST/2、LFS 体积统计 | BRH-28、BRH-19 |

## 追溯表

| 任务 | 来源 | 落点 | 文档 | 测试 |
|---|---|---|---|---|
| BRH-01 | GAP-17 | 计划 | README | 审计 |
| BRH-28 | GAP-04、GAP-17 | 计划 | N/A | 生产审计 |
| BRH-02 | GAP-01、GAP-02 | `src/api/router`、`src/api`、`src/api/oauth`、`src/contract/policy/guard` | authz、website-auth、contract、libra、augmentcode、gap | `'contract::policy::guard::'` |
| BRH-03 | GAP-03 | `src/ceres/api_service`、`src/ceres/model`、`src/jupiter/storage`、`src/jupiter/model` | N/A | `'jupiter::'` |
| BRH-04 | GAP-03 | `src/callisto`、`src/callisto/entity_ext` | release note | `'jupiter::'` |
| BRH-17 | GAP-03 | `Cargo.toml` | N/A | `cargo metadata` |
| BRH-11 | GAP-03 | `src/jupiter/migration` | release note | `'jupiter::migration::'` |
| BRH-18 | GAP-05 | `src/api/oauth` | N/A | `'api::oauth::'` |
| BRH-22 | GAP-05 | `src/api/oauth` | N/A | `'api::oauth::'` |
| BRH-05 | GAP-04 | `src/api/router` | authz | `'api::router::webhook_router::'` |
| BRH-19 | GAP-04 | 计划 | N/A | 复盘点 |
| BRH-06 | GAP-06 | `src/api/router` | authz、directory-entry-api | `--test integration_api_write_trunk` |
| BRH-14 | GAP-07 | `src/api/router` | authz、directory-entry-api | 同上 |
| BRH-07 | GAP-08 | `src/api/router` | authz | `--test integration_api_write_trunk` |
| BRH-24 | GAP-08 | `src/api/router` | authz、directory-entry-api、errors | `--test integration_api_write_trunk` |
| BRH-26 | GAP-08 | `src/ceres/code_edit`、`src/ceres/api_service/mono_api_service`、`src/jupiter/storage`、`src/jupiter/service` | authz、directory-entry-api、errors | `'ceres::api_service::mono_api_service::'`、`'ceres::code_edit::'`、`--test integration_api_write_trunk` |
| BRH-15 | GAP-09 | `src/api/router` | authz | `'api::router::commit_router::'` |
| BRH-08 | GAP-10 | `src/api/router`、`src/contract/policy/guard`、`src/ceres/api_service/mono_api_service` | authz、contract、integration、trunk-push、errors | `--test integration_git_ssh`、`integration_git_cli` |
| BRH-09 | GAP-11 | `src/api/router` | authz、integration、contract | `'api::router::merge_queue_router::'` |
| BRH-12 | GAP-12 | `src/api/router` | authz、errors | `'api::router::repo_router::'` |
| BRH-13 | GAP-13 | `src/api/router` | authz、libra | `'api::router::artifacts_router::'` |
| BRH-20 | GAP-14 | `src/api/router` | authz | `'api::router::lfs_router::'`、`--test integration_git_lfs` |
| BRH-23 | GAP-14 | `src/api/router`、`src/ceres/lfs` | N/A | `'api::router::lfs_router::'`、`--test integration_git_lfs` |
| BRH-25 | GAP-14 | `src/api/router`、`src/ceres/lfs` | authz、protocol | `'api::router::lfs_router::'`、`--test integration_git_lfs`（ER-04 另附双 smoke） |
| BRH-30 | GAP-14 | `src/server`、`src/api/router` | protocol、errors | `'api::router::lfs_router::'`（完整装配 `app()` 双别名 415 与解压缩回归）、`--test integration_git_lfs`（ER-04 另附双 smoke） |
| BRH-32 | GAP-14 | `src/api/router` | protocol、errors | `'api::router::lfs_router::'`（完整装配 `app()` HTTP/1.1 + `h2c` 400/413 与 `libra` 分块兼容）、`--test integration_git_lfs`（ER-04 另附双 smoke） |
| BRH-29 | GAP-14 | `src/ceres/lfs`、`src/api/router` | protocol、errors | `'api::router::lfs_router::'`、`'ceres::lfs::handler::'`、`--test integration_git_lfs`（ER-04 另附双 smoke） |
| BRH-31 | GAP-14 | `src/api/router` | N/A | `'api::router::lfs_router::'`（`size_hint` 预检、停止 poll 与零重分配）、`--test integration_git_lfs`（ER-04 另附双 smoke） |
| BRH-34 | GAP-14 | 聚合验证检查点（本计划） | release note 审阅稿 | `REL-BRH-01` 最终树聚合验证（`'api::router::lfs_router::'`、`'ceres::lfs::handler::'`、`integration_git_lfs`、ER-04 双 smoke 与双 OpenAPI） |
| BRH-21 | GAP-15 | `src/config` | architecture.md / architecture.zh.md、errors、model 注释 | `'config::'` |
| BRH-10 | GAP-16 | `src/server` | integration | `'server::'`（默认与 `--features fastcdc` OpenAPI 分类与快照） |
| BRH-33 | GAP-16 | `src/server`（test-only）与 `REL-BRH-G12` 发布点（`Cargo.toml`/`Cargo.lock`） | integration + `v0.45.0` release note | `'server::'`（3 个 MST/2 + 5 个 `fastcdc` media 匿名 401）+ 最终完整 C |
| BRH-16 | 终态 | 计划 | plan-long | 守卫 |

## 里程碑验收与回滚

| 里程碑 | 完成条件 | 发布/证据 | 回滚或前滚 |
|---|---|---|---|
| M0 | BRH-01 与 BRH-28 完成，最终结论为 go | 审计与基线（`f8ab9ba`、`3c3df5f` 已推 `main`，D-RG 由 `BRH-33` 终态覆盖） | N/A |
| M1 | BRH-02、BRH-03、BRH-04、BRH-17、BRH-11 | `REL-BRH-G12` 成员本地签名提交（原 3 minor + 2 patch，并入 `BRH-33` `v0.45.0`） | 推送前逆序 `revert`；推送后前滚；BRH-11 forward-only |
| M2 | BRH-18、BRH-22、BRH-05、BRH-19、BRH-06、BRH-14、BRH-07、BRH-24、BRH-26、BRH-15、BRH-08、BRH-09、BRH-12、BRH-13、BRH-20、BRH-23、`REL-BRH-01`（BRH-25、BRH-30、BRH-32、BRH-29、BRH-31 → BRH-34 检查点）、BRH-21 | `REL-BRH-G12` 成员本地签名提交（含 `BRH-19` 复盘与 `BRH-34` 聚合验证检查点，并入 `BRH-33` `v0.45.0`） | 推送前逆序 `revert`；推送后前滚 |
| M3 | BRH-10、BRH-33、BRH-16 | `BRH-10` 本地提交；**`BRH-33` 作为 `REL-BRH-G12` 唯一最终发布点执行单次 `minor` 发布 `v0.45.0`**（完整 C + 双仓 tag + Docker D + 人工 Release）；`BRH-16` 终态仅证据收口 | 推送前逆序 `revert`；推送后前滚 |

### 故障恢复矩阵

| 故障点 | 可接受残留 | 恢复动作 | 禁止结果 |
|---|---|---|---|
| BRH-11 迁移失败 | 无（事务已回滚） | 排除依赖后重跑 | 部分删除；删除共享对象 |
| 收口后发现合法匿名调用方 | 对方收到 401 | 改用会话或 PAT，或改用 storage-only | 恢复匿名访问 |
| website 不可用 | 不带 PAT 的请求返回 401 | 恢复 website 或改用 PAT | fail-open |
| LFS 授权过期 | 客户端收到 401 | 客户端重新执行 batch | 放行无授权的 PUT |
| BRH-24/BRH-26 复用被拒（或复核后提交失败） | 被拒路径在 `put_objects` 之前返回，零残留；仅复核通过且 `put_objects` 成功后 DB 提交意外失败时，对象存储可能留有未引用的内容寻址 Git raw blob（`retention.rs:11-16` 不删 Git raw blob） | 接受低频运营残余（与既有 `save_blobs` 失败语义一致，不可从 ref/CL 访问）；必要时按内容寻址离线清理 | 被拒请求写入 DB 行/对象，或目标 CL 被修改 |
| review MST/2 未配 token | 无法启动 | 配置 token 或关闭 MST/2 | 静默放行 |
| DEP-BRH-01 生产 webhook 误停用 | 停用窗口期内漏投事件不自动补发 | 运维按 DEP-BRH-01 登记的 `mega_webhook.id` 幂等执行 SQL `UPDATE mega_webhook SET active = true WHERE id = <id> AND active = false` 补偿恢复（无 PATCH 路由） | 仅 `revert` 计划文档误以为已恢复投递；恢复来源未核实的匿名订阅 |
| 推送失败 | 本地已提交 | 按 ER-09 处理 | `--force` |

## 风险登记

| 风险 | 影响 | 缓解 | 任务 |
|---|---|---|---|
| 存在未知调用方或依赖方 | 高 | BRH-01 扫描 + BRH-28 最终 go/no-go 判定 | BRH-01、BRH-28 |
| 删除未备份的 bot 数据 | 高 | BRH-28 要求运维确认备份或处置 | BRH-28、BRH-11 |
| 误删共享对象 | 高 | 用例断言加故障注入 | BRH-11 |
| 波及 storage-only | 高 | ADR-BRH-02；`MaybeWriteActor` 的 trunk 短路；基线 diff；storage-only smoke；trunk `TryReuse` 与 `push_auth=none` artifacts 用例 | BRH-22、BRH-06、BRH-14、BRH-24、BRH-26、BRH-13、BRH-20、BRH-23、BRH-25、BRH-30、BRH-32、BRH-29、BRH-31、BRH-34、BRH-10 |
| 波及 Feishu | 高 | 经过真实 `WebsiteSessionStore` 的用例 | BRH-18 |
| PAT 写入日志 | 中 | 屏蔽 secret 的查询 | BRH-18 |
| libra 指向 review | 中 | 产品写与 tag 写均接受 PAT | BRH-06、BRH-14 |
| webhook 窗口期 | 中 | BRH-28 加 BRH-19 两次处置 | BRH-28、BRH-19 |
| D-ME 与放行规则的关系 | 中 | DEP-BRH-03 要求控制生效或规则修订后才推送 | BRH-01 |
| 已删接口的调用方未获通知 | 中 | DEP-BRH-04 公告 + 14 天窗口 | BRH-02、BRH-04、BRH-08 |
| 旧实例在删表前仍写入 bot 行 | 中 | BRH-11 开工前确认全部实例已升级，并刷新备份或处置确认 | BRH-11 |
| 经 merge-queue 绕过 `/merge` 授权 | 中 | `DEFER-BRH-02` | BRH-09 |
| 迁移后 refresh 本来就失败 | 低（既有事实） | 不在本计划范围 | BRH-11 |
| BRH-26 复核通过后 DB 提交失败遗留未引用 raw blob | 低 | 锁定复核先于 `put_objects`（被拒零残留）；仅异常提交失败的不可达内容寻址残余按运营风险接受（`retention.rs:11-16` 不删 Git raw blob） | BRH-26 |
| BRH-34 发布前串行过渡期内 `GAP-14` 仍保持 `v0.44.0` 既有无授权/无界 PUT 基线 | 中 | BRH-02..BRH-23 不修改 `lfs_router.rs:587-621`（不恶化基线、与其余尚未轮到的 `GAP-*` 串行过渡语义一致），且 `REL-BRH-01` 确保首个 LFS PUT 变更发布点 BRH-34 一次性闭合 5 项防护；不提前宣称先期发布已具备 32 MiB 上限 | `REL-BRH-01`（BRH-25..31 → BRH-34） |
| 多次发版 | 中 | 串行发布 | 全部 |

## 性能与容量摘要

| 操作 | 单次成本 | 累积成本 | 预算 | 验证 |
|---|---|---|---|---|
| 身份解析 | 至多 1 次 website 调用或 1 次 PAT 查询；trunk 为 0 次 | 线性 | 每请求至多 1 次会话查询 | BRH-22 |
| LFS 授权与有界缓冲 PUT | 每个 batch 1 次 Redis pipeline 写，每次 PUT 1 次读；`REL-BRH-01` 家族内依次本地落地 BRH-25（401 授权）、BRH-30（绕过 `/api/v1/lfs` PUT 解压缩并统一 415）、BRH-32（按 `grant.size` 有界读取 400/413，兼容 `libra` 分块上传）、BRH-29（batch 422 + PUT `grant.size > 32 MiB` 400 锁定 32 MiB 上限）与 BRH-31（`Vec::with_capacity(grant.size)` 零重分配与 `size_hint` 预检），经唯一发布点 BRH-34 单次对外发布 | HTTP/1.1 读缓冲含 `BytesMut` 倍增 `≤ 2 MiB`（`hyper-1.11.1` `io.rs:20-23,224-242` 默认 `408 KiB`），HTTP/2（`h2c`）流/连接窗口 `1 MiB`、帧上限 `16 KiB`（`h2/server.rs:36-38`），统一传输读缓冲 `≤ 2 MiB`；早于 `REL-BRH-01` 的独立发布 BRH-02..BRH-23 不修改 `lfs_router.rs:587-621`，沿用既有 `v0.44.0` 基线；自包含 LFS PUT 变更的 `REL-BRH-01` 唯一发布点 BRH-34 及之后全部发布起，实际单块峰值即封顶 `≤ 66 MiB/req`、保守最坏多块上界 `≤ 130 MiB/req`（家族内无未封顶中间发布态） | TTL 3600 秒；回落上限 32 MiB | BRH-23、`REL-BRH-01`（BRH-25/30/32/29/31 → BRH-34） |
| 删表 | 一次性 | O(1) | 单事务 | BRH-11 |

## 兼容与文档收口

- [x] `errors.md`、`errors.en.md` 已更新（BRH-08、BRH-12、BRH-24、BRH-26、BRH-30、BRH-32、BRH-29、BRH-21；均已合入 `daeb8282`）。
- [x] `docs/refactoring/*.md` 已更新：website-auth、contract、libra、augmentcode、trunk-push、integration、directory-entry-api、protocol；`docs/architecture.md` 与 `docs/architecture.zh.md` 已更新（BRH-21；均已合入 `daeb8282`）。
- [x] 两种 profile 的运行时 OpenAPI 证据已取得（`BRH-01` 基线、`BRH-02..BRH-33` 及合树 `daeb8282`：review 100 路由 `910a17a4…`、storage-only 41 路由 `62f1f5b1…` 含核心 37 路由 `f8c9e0b8…` 零 diff）。
- [ ] `AGENTS.md` 依赖清单已删除 `rsa`（BRH-17）；`README.md`：N/A。（`[DEFERRED→DEFER-BRH-13]`：按用户 `2026-11-29T02:32Z` 指令保留工作区 4 个他人未提交模板 v2.6 文件原样不触碰，待该 4 文件入库后补删；`Cargo.toml`/`Cargo.lock` 已由 `BRH-17` `bce0e34` 移除 `rsa` 且 `cargo metadata` 零直接依赖。）
- [x] `src/callisto/`、`src/jupiter/storage/`、`src/jupiter/migration/` 已同步（`BRH-03` `bfa1d0b`、`BRH-04` `5743904`、`BRH-11` `50cb4e3` 及合树 `daeb8282` `jupiter::migration::` 99/99）。
- [x] 新引入的 docs 引用均存在（全量 15 份触达文档 `test -f` 实测全部存在）。
- [x] `plan-long.md` SB-02 已更新（BRH-16，VER1 严格命中 1 行）。

## Review log

| Round | Scope | Result | P0/P1 | P2 处置 | Evidence |
|---|---|---|---|---|---|
| R1（Codex） | 全文 | FAIL | P0×1、P1×10，已关闭 | 采纳 | `codex exec -s read-only` |
| R1（Claude） | 全文 | FAIL | P1×5，已关闭 | 采纳 | `claude -p`（只读） |
| R2（Codex） | 全文 | FAIL | P0×1、P1×8，已关闭 | 采纳 | 同上 |
| R2（Claude） | 全文 | FAIL | P1×4，已关闭 | 采纳 | 同上 |
| R3（Codex） | 全文 | FAIL | 见下方 | 采纳 | 同上 |
| R3（Claude） | 全文 | FAIL | 见下方 | 采纳 | 同上 |
| R4（Codex） | 全文 | FAIL | P0×1（LFS 与后端无关）、P1×12，于 R4 修订关闭 | — | 同上 |
| R4（Claude） | 全文 | FAIL | P1×2（直接调用的单测与 wrapper 守卫、计数），于 R4 修订关闭 | P2 全部采纳 | 同上 |
| R5（Codex） | 全文 | FAIL | P1×2（BRH-03 版本、BRH-19 计数），于 R5 修订关闭 | — | 同上 |
| R5（Claude） | 全文 | FAIL | P1×3（BRH-11 外部前提、BRH-06/07 计数、BRH-19 计数），于 R5 修订关闭 | P2 采纳（DEFER-BRH-09、AGENTS.md、复用查询等） | 同上 |
| R6（Claude） | 全文 | PASS | 无 | P2×5 采纳 | 同上 |
| R6（Codex） | 部分 | FAIL（审查未完成） | 无 | M2 计数核对无误 | 同上 |
| R7（Codex） | 部分 | FAIL（审查未完成） | 无具体条目 | — | 同上 |
| R7（Claude） | 全文 | FAIL | P1×1（非计数用例），于 R7 修订关闭（拆出 BRH-24、BRH-25） | P2×12 采纳 | 同上 |
| R8（Codex） | 全文 | FAIL | P1×2（BRH-24 外层事务与 `update_existing_cl` 写集、BRH-20 范围与 S→M），于 R8 修订关闭 | P2×1（`retention.rs` 不删 raw blob）采纳 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R8（Claude） | 全文 | FAIL | P1×3（BRH-24 事务与写集、BRH-13 缺 `push_auth=none` 用例、BRH-02/19/22/23 模板条款），于 R8 修订关闭 | P2×7 全部采纳 | `claude -p`（只读） |
| R9（Codex） | 全文 | FAIL | P1×1（BRH-24 缺对象存储无写入断言），于 R9 修订拆出 BRH-26 并补齐 | P2×1（ADR-BRH-07 PUT 归属 BRH-25）采纳 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R9（Claude） | 未完成 | FAIL（网络 `ECONNRESET` 中断） | — | — | `claude -p`（将于 R10 重跑） |
| R10（Codex） | 全文 | FAIL | P1×1（BRH-10 缺 `--features fastcdc` 测试），于 R10 修订关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R10（Claude） | 全文 | FAIL | P1×2（BRH-26 固定 409 与具名映射用例、GC-02 纳入 BRH-26 分叉），于 R10 修订关闭 | P2×8 全部采纳 | `claude -p`（只读） |
| R11（Codex） | 全文 | FAIL | P1×2（BRH-26 `GitError` 边界 409 传播、BRH-25 `Vec<u8>` 无界缓冲与上限），于 R11 修订关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R11（Claude） | 全文 | FAIL | P1×3（BRH-21 `reload.rs` 夹具、BRH-24/26 错误契约文档与错误机制、BRH-01 扫描 allowlist），于 R11 修订关闭 | P2×7 采纳（`Cargo.toml:26-28` 实核无偏移） | `claude -p`（只读） |
| R12（Codex） | 全文 | FAIL | P1×2（BRH-25 `put_stream`/`SinglePut` 全量缓冲与 ≤1 MiB 预算不实、BRH-23 AC7 双谓词计 8/8），于 R12 修订拆出 BRH-27 改走 `put_stream_bounded` 并校准计数关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R12（Claude） | 全文 | FAIL | P1×2（BRH-23 128 MiB 上限缺生产兼容证据、BRH-25 混杂流式重构与未计数谓词），于 R12 修订补 BRH-01/ADR-BRH-04/08 并拆出 BRH-27 关闭 | P2×6 全部采纳 | `claude -p`（只读） |
| R13（Codex） | 全文 | FAIL | P1×4（BRH-25 二次缓冲内存口径、BRH-27 遗漏既有上传语义与多后端 multipart 风险、BRH-01 20/20 含复合谓词），于 R13 修订撤销 BRH-27 转 DEFER-BRH-11、以 64 MiB 上限导出 2 × 64 MiB = 128 MiB 峰值口径并拆出 BRH-28 关闭 | P2×2 采纳（55P03→503 补测试；撤 BRH-27 消除类型名问题） | `codex exec -s read-only -c model_reasoning_effort=high` |
| R13（Claude） | 全文 | FAIL | P1×1（BRH-26 缺 55P03→503 AC 与测试），于 R13 修订补 `http_reuse_lock_timeout_returns_503` 与 `http_reuse_lock_timeout_keeps_object_rows` 关闭 | P2×10 全部消化（撤销 BRH-27、BRH-23 写前检查、BRH-01 拆 BRH-28） | `claude -p`（只读） |
| R14（Codex） | 全文 | FAIL | P1×3（BRH-25 AC7 双谓词、BRH-23/25 `Vec`/`BytesMut` 扩容上界未证、BRH-26 跨进程 `#[cfg(test)]` 钩子），于 R14 修订拆出 BRH-29 并改用真实 5s 超时关闭 | P2×2（`expires_at` 3600s、零 `lfs_objects` 行断言）全部采纳 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R14（Claude） | 全文 | FAIL | P1×2（storage-only LFS smoke 与 trunk 用例缺失 + BRH-23 双行为、DEP-BRH-05/BRH-11/BRH-19 残留 BRH-01 引用），于 R14 修订拆出 BRH-29、补 trunk 用例与 local smoke、全量更新引用关闭 | P2×4 全部采纳 | `claude -p`（只读） |
| R15（Codex） | 部分（发现阻塞后提前终止） | FAIL | P1×1（BRH-29 入站分块 `≤ 1 MiB` 未绑定真实传输层与流终止保证），于 R15 修订绑定 `hyper 1.11.1` `400 KiB` 帧上限、加 `size_hint().lower()` 预检与多块停止 poll 探针关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R15（Claude） | 全文 | FAIL | P1×1（storage-only LFS smoke 缺 `MEGA2_SMOKE_CASE`/`MEGA2_HTTP_REPO_URL`/`MEGA2_IT_SEED_TOKEN` 无法 `0 failed`），于 R15 修订按 `deploy-trunk.md:238-245` 修正全部五处关闭 | P2×4（411/400/413 状态码、`as_ptr()/capacity()` 断言、G-04 口径、单块 64.4 MiB 实况）全部采纳 | `claude -p`（只读） |
| R16（Codex） | 全文 | FAIL | P1×1（BRH-29 `hyper-1.11.1` 实为 408 KiB 且未计 `BytesMut` 扩容），于 R16 修订校准为 `408 KiB` / `≤ 2 MiB`、`≤ 66 MiB` / `≤ 130 MiB` 并补真实 loopback HTTP 验证关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R16（Claude） | 未完成 | FAIL（网络挂起超过 60 分钟中止） | — | — | `claude -p`（将于 R17 重跑） |
| R17（Codex） | 部分（发现阻塞后提前终止） | FAIL | P1×1（BRH-29 真实 TCP 413 断言与前置 `Content-Length == grant.size` 及 `hyper` `decode.rs:151-166` 冲突），于 R17 修订拆出 BRH-30 并改为真实 HTTP/1.1 411/400/截断验证 + 进程内 413 纵深防御关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R17（Claude） | 全文 | FAIL | P1×2（BRH-29 真实 TCP 413 不可达含 `role.rs:269-308` TE 剥离 CL、BRH-29 AC7/AC8 复合谓词超 G-03 上限），于 R17 修订拆为 BRH-29（5/8 AC）+ BRH-30（8/8 单谓词 AC）关闭 | P2×3（smoke 末行改为「末行包含」、`lfs_upload_url` 回落返回结构与仅超限分支重排采纳；HTTP/2 项于 R18 核实 `reqwest` 默认 `http2` 特性激活 `h2c` 后更正） | `claude -p`（只读） |
| R18（Codex） | 全文 | FAIL | P1×2（BRH-30 `/api/v1/lfs` 经 `RequestDecompressionLayer` 剥离 CL 而 `/info/lfs` 不经该层、BRH-25/29/30/10 将全局 ER-04 双 smoke 计入卡特有 Verification），于 R18 修订拆出 BRH-31、选择性旁路解压缩并统一 415、移出全局 ER-04 门并重算计数关闭 | P2×1（`decode.rs:151-168` 尾随字节按后续请求解析，仅畸形字节被拒）采纳 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R18（Claude） | 全文 | FAIL | P1×1（BRH-30 误称仅 HTTP/1.1，实际 `Cargo.toml:76` `reqwest` 默认 `http2` 激活 `hyper-util` `auto::Builder` `h2c`），于 R18 修订补齐 HTTP/1.1 + `h2c` 双传输事实、双缓冲上界与 loopback `h2c` 411 实测并更正 R17 记录关闭 | P2×2（BRH-31 将 `size_hint` 与分块越界拆为独立 AC、在全部 LFS/`http_server.rs` 卡统一附注非计数 ER-04 smoke 提醒）全部采纳 | `claude -p`（只读） |
| R19（Codex） | 部分（发现阻塞后提前终止） | FAIL | P1×1（BRH-30 8/8 中 HTTP/1.1 411 组合无 CL/chunked/CL+TE 且零写入组合 415/411/400 超出 G-03 单谓词计数），于 R19 修订拆分为 BRH-30（4/8 旁路与 415）+ BRH-32（8/8 逐项单谓词 411/400）关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R19（Claude） | 全文 | FAIL | P1×1（BRH-29 batch 422 与 BRH-21 MST/2 缺 token 校验失败未同步 `docs/errors.md`/`docs/errors.en.md` 违反 GC-04），于 R19 修订补齐两卡错误文档写集、说明与收口勾选关闭 | P2×6（BRH-29 ER-04 附注补双形态 OpenAPI、BRH-32 AC6/VER 一致与精确 `axum/http2` 表述、BRH-31 `put_single` 措辞、BRH-17 内联 `rsa::` allowlist 守卫、BRH-21 明确 `Config::validate` `validate.rs:122,132` 传入 `push_policy`）全部采纳 | `claude -p`（只读） |
| R20（Codex） | 部分（已完成 31 卡字段与 AC 审查） | FAIL | P1×3（BRH-21 误写 `self.git.push_policy` 应为 `self.monorepo.push_policy`、BRH-29 早于 PUT 边界发布却宣称 32 MiB 硬上限、BRH-10 将多端点匿名探测合入单条 AC），于 R20 修订修正字段名、重排 LFS 为 `BRH-30→32→31→29`、拆出 BRH-33 逐端点单 AC 关闭 | P2×1（BRH-30 AC1、BRH-32 AC6、BRH-31 AC1 去复合表述）全部采纳 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R20（Claude） | 全文 | FAIL | P1×2（BRH-21 `self.git.push_policy` 应为 `self.monorepo.push_policy`、BRH-21 遗漏 review MST/2 夹具 `validate.rs:2601-2623`），于 R20 修订更正字段名并补齐夹具与全仓核查清单关闭 | P2×3（BRH-25 Out of scope 同步、BRH-29 承载 `grant.size > 32 MiB` 400 用例、BRH-31 性能预算仅引 BRH-32）全部采纳 | `claude -p`（只读） |
| R21（Codex） | 部分（发现阻塞后提前终止） | FAIL | P1×1（BRH-31 在 BRH-29 之前独立发布 `Vec::with_capacity(grant.size)` 存在大额声明 OOM/abort 窗口），于 R21 修订重排为 `BRH-30→32→29→31` 并如实区分 BRH-29 与 BRH-31 内存上界关闭 | P2×1（BRH-02 明确列出 `http_enforcement.rs` 3 个废弃 bot 测试与导入）采纳 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R21（Claude） | 全文 | FAIL | P1×2（BRH-31 早于 BRH-29 的预分配 OOM/abort 窗口、BRH-21 `PushPolicy` 非 `Copy` 传值导致 E0507），于 R21 修订重排为 `BRH-30→32→29→31` 并改为 `&self.monorepo.push_policy` 共享引用传参关闭 | P2×4（BRH-21 校验落点 `:297-306` 与 `:2606` 预置 token、BRH-02 具名 3 个 bot 测试与 `:45` 导入、BRH-29 明确 7 个 `(new)` 用例归属 `lfs_router.rs`、测试矩阵单元行补 `--features fastcdc --lib 'server::'`）全部采纳 | `claude -p`（只读） |
| R22（Codex） | 部分（发现阻塞后提前终止） | FAIL | P1×1（BRH-19 要求停用生产 webhook 却声称文档 `revert` 恢复），于 R22 修订明确将生产停用与按 `mega_webhook.id` 幂等补偿恢复划归 `DEP-BRH-01` 并同步 BRH-28/19 与故障恢复矩阵关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R22（Claude） | 全文 | FAIL | P1×2（BRH-11 遗漏 `m20261124_000100_add_cl_ci_check_columns.rs:246-253` 末位假定测试、BRH-32 411 破坏 `libra`/`libra-lvc02-main` `lfs_client.rs:483-514` 分块上传），于 R22 修订补齐 BRH-11 测试定位修复并改为 BRH-32 兼容分块有界读取（400/413）+ BRH-31 收敛为定长预分配（S/patch）关闭 | P2×3（BRH-21 行号 `:2607`/`:2608-2619`/`:634-643`、BRH-02 两处过时 bot 注释、BRH-29 `:610` 行号）全部采纳 | `claude -p`（只读） |
| R23（Codex） | 部分（发现阻塞后提前终止） | FAIL | P1×2（BRH-11 8/8 含 19 个独立 schema 谓词且未登记 waiver、外部参照 `libra`/`libra-lvc02-main` 未 pin 具体 revision 与脏状态），于 R23 修订经用户批准登记 `EX-BRH-01`（`19/8@EX-BRH-01` + 门族判据规范表）并 pin 全部 sibling 仓库 revision 与核对日期关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R23（Claude） | 全文 | FAIL | P1×1（BRH-10 新测试名 `merge_no_auth_absent_from_review_openapi` 与自身 `merge_no_auth` 零命中守卫冲突），于 R23 修订改名为 `anonymous_merge_route_absent_from_review_openapi` 关闭 | P2×3（移除不存在的 `PATCH /api/v1/webhooks/{id}`、BRH-11 具名 `import_repo_alias_rows_canonicalized`、拆分 BRH-28 AC7 与 BRH-19 AC4 为独立谓词）全部采纳 | `claude -p`（只读） |
| R24（Codex） | 部分（发现阻塞后提前终止） | FAIL | P1×1（BRH-25/30/32 若各自独立发布，在 BRH-29 32 MiB 服务端上限前仍存在无服务端上限的 GC-10 中间镜像窗口），于 R24 修订按 G-08 编组 `REL-BRH-01` 家族（BRH-25/30/32/29/31 → 唯一发布点 BRH-34 单次 `minor` 发布）彻底消除中间发布态关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R24（Claude） | 全文 | PASS | 无 | P2×3（记录 2026-11-29 `megaui` HEAD `58e29e3` 复核、BRH-14 补列 `directory-entry-api.md:370`、BRH-10 `storage_only_route_snapshot` 明确加载 `config/config-storage-only.toml`）全部采纳 | `claude -p`（只读） |
| R25（Codex） | 全文 | FAIL | P1×1（BRH-34 VER4 在 A/B 阶段即要求 `libra log -n 6` 含 BRH-34 自身提交，与 C⑤ 创建提交顺序循环），于 R25 修订改为 A/B 阶段校验 `-n 5` 五张子卡、C⑤ 后 C⑥ 前再以 `-n 6` 复核关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R25（Claude） | 全文 | PASS | 无 | P2×3（BRH-34 VER4/AC8 提交与推送时机、BRH-29 改为自 BRH-34 发布起、BRH-29/31 刷新 `lfs_router.rs:609`）全部采纳 | `claude -p`（只读） |
| R26（Codex） | 部分（发现阻塞后提前终止） | FAIL | P1×1（BRH-34 AC8 在 C⑤ 提交前记为「C 已过、待推送」与模板 C/D 边界 `:289,:297` 冲突，C 须完成 C⑥–⑧ 推送/tag/Release），于 R26 修订改为 C⑤ 前仅记「已通过 C①–④ 本地检查、待提交与发布」并维持 `locally-accepted`、完整 C 覆盖与 `remote-pending` 由 BRH-21 登记关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R26（Claude） | 全文 | PASS | 无 | P2×4（BRH-34 VER4 拆为 VER4/VER5 计 `5/12`、AC6/AC7/AC8 维持 `locally-accepted` 与后置勾选、`Release boundary` 对齐模板 `:617` 字面格式、补全 `megaui` `packages/engine/src/services/mega2/{cl,code}-backend.ts` 路径）全部采纳 | `claude -p`（只读） |
| R27（Codex） | 全文 | FAIL | P1×1（BRH-34 将 C②–⑧ 发布动作与 C⑤ 后 `-n 6` 复核放入 A/B `Acceptance criteria`/`Verification` 列表，与模板 `A/B → locally-accepted → ER-05 → C①–⑧` 顺序循环；首次运行因上下文超长提前终止 `INCOMPLETE`，重跑完成全量审计），于 R27 修订移入不计数「ER-04 全局门与 C/D 阶段证据」段、A/B 清单仅保留 ER-05 前可独立验证项（`AC=7/12`、`VER=5/12`）关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R27（Claude） | 全文 | PASS | 无 | P2×3（BRH-34 增加仓外 release note 审阅稿 A/B 判据、拆分复合 AC 为 7 条原子 AC、在 BRH-21 显式补齐按 ADR-BRH-08 登记 BRH-34 及 5 子卡 C/D 落账的 G-05 自包含说明）全部采纳 | `claude -p`（只读） |
| R28（Codex） | 全文 | FAIL | P1×1（「运行时 OpenAPI 取证」步骤 5 将完整 OpenAPI spec 写入 `/tmp/brh-openapi.json`，违反模板 `:252` 无落盘 spec 要求；首次调用 `codex exec` + `resume` 完成全量 33 卡、全部写入口与编译顺序审计），于 R28 修订改为纯内存拉取与解析至 `$ROUTES` 并同步 BRH-02/08/13 关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` + `resume` |
| R28（Claude） | 全文 | PASS | 无 | P2×3（BRH-34 release note 审阅稿验证结果段留 C③–④ 占位符并仅事实回填后 C⑧、BRH-25 须观察 BRH-23 D 全绿再进 `REL-BRH-01` 窗口及异常逆序回退、BRH-01/28/19/16 `libra status` 改为相对开工前基线无写集外改动）全部采纳 | `claude -p`（只读） |
| R29（Codex） | 全文 | FAIL | P1×1（`REL-BRH-01`/BRH-25/性能摘要过宽表述「任何对外发布的镜像 / 首个对外发布点 BRH-34」具备 32 MiB 内存边界，与先期独立发布 BRH-02..BRH-23 沿用 `v0.44.0` 既有 PUT 路径不符），于 R29 修订精准限定为「首个包含 LFS PUT 变更的发布点 BRH-34 及之后全部发布」并在风险登记如实记录过渡期关闭 | 无 | `codex exec -s read-only -c model_reasoning_effort=high` |
| R29（Claude） | 全文 | PASS | 无 | P2×3（新增 `curl --noproxy '*' -fsS ... \| jq -e` 响应码纯内存核验配方并同步 BRH-05/15/09/12/13、BRH-02 补列 `cedar_guard.rs:327-328` 过时 bot 注释改写、步骤 2/5 增 `NO_PROXY` 与 `ProxyHandler({})` 绕过系统代理）全部采纳 | `claude -p`（只读） |
| R30（Codex） | 全文 | PASS | 无 | P2×1（性能摘要身份解析「或」可细化为无效 cookie+PAT 场景「至多 1 次 website 调用且至多 1 次 PAT 查询」，留存记录，不改终审正文） | `codex exec -s read-only -c model_reasoning_effort=high` |
| R30（Claude） | 全文 | PASS | 无 | P2×2（BRH-06 AC8 措辞润色、多并发 LFS PUT 总额度归属 `DEFER-BRH-11` 说明，留存记录，不改终审正文） | `claude -p`（只读） |

R3（Codex）：

- **P0（LFS）**：由 BRH-20 关闭。
- **P1**（均已在 R3 修订中关闭）：
  - MST/2：BRH-21。
  - BRH-06 编译：保留 wrapper，在 BRH-14 删除。
  - `Option<WriteActor>`：BRH-22 改用 `MaybeWriteActor`，并加 trunk 短路。
  - PAT 日志与唯一 owner：BRH-18。
  - 持久化前校验：BRH-07。
  - refresh：已移除该要求，并登记为既有事实。
  - 备份确认：BRH-01。
  - D-ME 冲突：DEP-BRH-03，并纳入 megaui 的 D。
  - BRH-16 自引用。
  - 计数：BRH-13 增加谓词。
  - `rsa` 守卫：改用 `cargo metadata`。
  - 对象存储端口：取证环境指向测试栈。
  - 正向序列保留。

R3（Claude）：

- **P1**（均已关闭）：BRH-06 编译、`Option` 提取器与 trunk 查询、refresh、`rsa` 守卫、计数。
- **P2 已采纳**：
  - BRH-07 先校验后写入。
  - 快照改用装配 OpenAPI。
  - 探测使用合法请求体。
  - 扫描 libra-lvc02-main 等全部 sibling 仓库。
  - 补充 `trunk-push.md:1705`。
  - 修正配置锚点。
  - 去除 `mail.password`。
  - BRH-13 改用精确路径。
  - BRH-11 用直接 SQL 验证幂等。
  - BRH-16 去除全局门。
  - BRH-09 去除含糊 AC。
  - 桩来源已注明。

## 实施证据汇总

- **基线合并（2026-11-29T02:43Z）：** `main` 合并 `origin/main`（`9eaa193`，`v0.44.3`）于 `3911bd36f4eeadfb908079b6d720adefcc63edc2`（修复 `src/api/router/oci_router.rs:208` `catalog` 跨提交 `registry_ping_allowed` 签名冲突；PGP + DCO；`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`cargo build -p mega2`、`cargo build --tests` 零错误零警告）。
- **BRH-01（2026-11-29T08:00Z）：** `in-progress`/`remote-pending`（提交 `f8ab9bafdc5b93313cac46cc7d8442f75a656205`，PGP + DCO，已推 `origin/main`；D-ME `46226666316` 已于 `05:08:19Z` `completed/success`，D-RG `46226666292` 仍 `pending`，由 `BRH-33` `REL-BRH-G12` 终态覆盖）；调用方 allowlist 零越界、外部 Cargo 依赖零命中、双形态纯内存 OpenAPI 基线已采录；ER-05 R3 `VERDICT: PASS`；全量三门 `3,290/3,290` + doctest 全绿；`DEP-BRH-01/03/04/05` 豁免、`docs/plan/README.md` 延后至 `DEFER-BRH-12`。
- **BRH-28（2026-11-29T08:00Z）：** `in-progress`/`remote-pending`（提交 `3c3df5f6b296ca851d6655ec255e6f26a6bb7716`，PGP + DCO，已推 `origin/main`；D-RG `46227552195` `pending`，由 `BRH-33` `REL-BRH-G12` 终态覆盖）；ER-05 `VERDICT: PASS`（0 P0 / 0 P1）；`DEP-BRH-01` 按用户 `2026-11-29T02:32Z` 授权豁免，最终 M0 结论 **`go`** 放行 Phase 1（`BRH-02`）。
- **BRH-02（2026-11-29T08:15Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `22749b90d869c719f5fd241885f8be7c393c5d16`，PGP + DCO）；删除 `bot_router.rs`、`/api/v1/bots*`、`BOT_TAG`、`BotIdentity` 及 `guard_principal` `bot` 分支，同步更新 8 份文档与 `plan-status.md` `DEFER-UN-01`；`fmt`/`clippy` 0 警告，`api::` 380/380（含 `bots_routes_are_404`）、`contract::policy::guard::` 43/43（含真实 `WebsiteSessionStore` Feishu 投影用例 `bot_bearer_with_session_resolves_user`）、零命中守卫 `OK: zero hits`；双形态运行时 OpenAPI：`review` 101 路由（SHA-256 `11eb433415d42636731e57b62557be7f1384f244ccc4d99d7cb558bfe02fe7a9`，仅删 8 条 `/api/v1/bots*`），`storage-only` 37 路由（diff 为空）；ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1）。
- **BRH-03（2026-11-29T08:31Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `bfa1d0bc6745293da1c7346620f2664db233a683`，PGP + DCO）；删除 `bot_ops.rs`、`ceres::model::bots`、`BotsStorage`、`bot_token_dto.rs` 及其在 `Storage` 与 `jupiter/tests.rs` 的装配；`fmt`/`clippy` 0 警告，`ceres::api_service::` 193/193、`jupiter::` 805/805、零命中守卫（含 `MEGA_BOT_TOKEN_HMAC_SECRET`）`OK: zero hits`、`src/callisto/` 与 `src/jupiter/migration/` 零改动；ER-05 `VERDICT: PASS`（0 P0 / 0 P1）。
- **BRH-04（2026-11-29T08:47Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `57439044f72c936cffc873ebd378a7151d5e35c6`，PGP + DCO）；删除 4 个 bot 实体、3 个 `entity_ext`、prelude 别名与 4 个 bot 专用 Rust 枚举（保留共享审计枚举与历史迁移不变）；`fmt`/`clippy` 0 警告，`jupiter::` 805/805、零命中守卫 `OK: zero hits`、`src/jupiter/migration/` 零改动；ER-05 `VERDICT: PASS`（0 P0 / 0 P1）。
- **BRH-17（2026-11-29T08:56Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `bce0e34a14c9b166fed3ae0837598255370e3504`，PGP + DCO）；移除 `Cargo.toml:79` `rsa = "0.9.10"` 并由 `cargo build -p mega2` 自动刷新 `Cargo.lock`；`fmt`/`clippy` 0 警告、`cargo metadata` 零直接依赖 `rsa`（`true`）、`rsa::` allowlist 守卫仅命中 `pki.rs:216` 与 `storage_event_transport.rs:522`；`AGENTS.md:44` 延后至 `DEFER-BRH-13`；ER-05 `VERDICT: PASS`（0 P0 / 0 P1）。
- **BRH-11（2026-11-29T09:32Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `50cb4e37dac7e9fa86361ef1daceb10e93ac8216`，PGP + DCO，M1 末卡）；新增单事务（显式 `use_transaction() -> Some(true)`）、schema 限定（`current_schema()` + 仅 `Alias::new`）、forward-only 迁移 `m20261128_000100_drop_bot_tables.rs` 删除 4 张 bot 表与 4 个 bot 专用类型并保留 3 个共享审计枚举与 `audit_logs`；完成外键前置查询（仅 3 条内部 FK，零外部引用）、`m20261124_000100` 仅测试段 `position()` 修复、`docs/gap/delta.md` 同步与 `DEP-BRH-05` 豁免登记；`fmt`/`clippy` 0 警告、`jupiter::migration::` 87/87（含 EX-BRH-01 全部 19/19 门测及 `search_path` `public` 二次 `up` 证伪测试与 `down()` no-op 运行时验证）、`jupiter::` 824/824；独立 ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2），M1 全清进入 M2。
- **BRH-18（2026-11-29T09:47Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `71fa144694e568483edde1196a4dd1fc3f66339c`，PGP + DCO，M2 首卡）；在 `src/api/oauth/mod.rs` 增量新增 `WriteActor(LoginUser)` 与共享解析器 `resolve_write_actor`（cookie 会话优先经 `resolve_session_principal`，无会话时原样复用 `UserStorage::authenticate_traces_access_token` 校验 PAT，绝不打印凭据明文，否则 401）；未触碰 `website_session_store.rs`、`model.rs` 或既有提取器；`fmt`/`clippy` 0 警告，`api::oauth::` 23/23（含全部 8 个 `(new)` 具名用例，覆盖真实 `WebsiteSessionStore` Feishu 投影 `fs_u`、website 500 失败、重复 owner、debug 日志捕获零明文 PAT）；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1）。
- **BRH-22（2026-11-29T10:01Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `6f44f77e022d6aea4dd16156c24a199dddc9fc18`，PGP + DCO）；在 `src/api/oauth/mod.rs` 增量新增 `MaybeWriteActor(Option<LoginUser>)`（`Rejection = Infallible`）与 `FromRef<MonoApiServiceState> for PushPolicy`：`push_policy=trunk` 时立即短路返回 `None`（0 次 website/PAT 后端调用），其余复用 `resolve_write_actor`；未触碰 `website_session_store.rs`、`model.rs` 或 handler；`fmt`/`clippy` 0 警告，`api::oauth::` 30/30（含全部 7 个 `(new)` 具名用例，验证 `trunk` 两种 `push_auth` 下零后端调用与同请求 `WriteActor`+`MaybeWriteActor` 单次会话查询）；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1）。
- **BRH-05（2026-11-29T10:21Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `7ec25261a77187d863b2e35a5e9e500ee503dd09`，PGP + DCO）；在 `src/api/router/webhook_router.rs` 全部 3 个 handler（`create_webhook` / `list_webhooks` / `delete_webhook`）接入 `WriteActor` + `ensure_admin`（鉴权先于任何存储访问）并补充 `#[utoipa::path]` 401/403 声明，同步更新 `docs/manual/authz.md` 与 `docs/manual/authz.en.md`；`fmt`/`clippy` 0 警告，`api::router::webhook_router::` 4/4；运行时取证：review 匿名 `POST /api/v1/webhooks` 返回 `401`、纯内存 OpenAPI 三操作均声明 401/403（`true`）、storage-only 37 路由与基线 diff 为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **BRH-19（2026-11-29T10:26Z）：** `in-progress`/`locally-accepted`（`no-release` / `plan release child of REL-BRH-G12`，本地提交 `2fb7c54b793db50c751a83e72e1dd8668e46deb0`，PGP + DCO，纯文档复盘点检查）；已按 ER-02 刷新 `webhook_router.rs:122-136` / `webhook_storage.rs:104-121` / `mega_webhook.rs:7-19` 锚点，按用户 `2026-11-29T02:32Z` 对 `DEP-BRH-01` 的豁免授权登记 6 项运维 AC 与 2 项 VER 为 `[WAIVED]`，核验 `libra status` 仅含本计划与 `plan-status.md`（保留 4 个他人未提交模板文件）；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2），放行 `BRH-06`。
- **BRH-06（2026-11-29T10:48Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `20ebd98604e947aa43ac2cec99eb162c5ee6a0bb`，PGP + DCO）；在 `src/api/router/preview_router.rs` 新增 `write_requester`（`:528-545`），将 `create_entry` / `delete_entry` / `move_entry`（保留两次路径校验） / `save_edit` 接入 `MaybeWriteActor` 并在 review 下匿名返回 401，同时保留 `trunk_write_requester`（`:550-560`）兼容包装供 `tag_router` 沿用至 BRH-14；在 `tests/integration_api_write_trunk.rs` 复用 website 会话桩升级 2 个既有 review 用例并新增 3 个匿名 401 集成用例（`tag_review_form_no_trunk_gate` 与全部 trunk 用例零改动），同步更新 `authz.md`/`authz.en.md`/`directory-entry-api.md:370`；`fmt`/`clippy` 0 警告，`preview_router::` 8/8，`integration_api_write_trunk` 81/81；运行时取证：review 匿名 `POST /api/v1/create-entry` 返回 `401`，storage-only 37 路由 diff 为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1）。
- **BRH-14（2026-11-29T12:31Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `a18b7836746456792c32535932927ba7a0e2592e`，PGP + DCO）；在 `src/api/router/tag_router.rs` 的 `create_tag` 与 `delete_tag` 接入 `MaybeWriteActor` + `write_requester`，删除 `src/api/router/preview_router.rs` 中的 `trunk_write_requester` 兼容包装并机械重命名两处直调单测（`delete_entry_calls_write_requester`、`tag_writes_call_write_requester`，断言不变）；在 `tests/integration_api_write_trunk.rs` 为 `tag_review_form_no_trunk_gate` 挂载会话桩并新增 3 个匿名 401 集成用例（`review_tag_rejects_anonymous`、`review_tag_rejection_keeps_refs`、`review_tag_rejection_keeps_rows`），同步更新 `authz.md`/`authz.en.md` 并清零 `directory-entry-api.md` 中的 `trunk_write_requester` 引用；`fmt`/`clippy` 0 警告，`tag_router::` 3/3、`preview_router::` 8/8、`integration_api_write_trunk` 84/84、零命中守卫 `OK: zero hits`、storage-only 37 路由 diff 为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1）。
- **BRH-07（2026-11-29T13:28Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `52e74e0bfa522172abb6fb28ff91344a253db115`，PGP + DCO）；在 `src/api/router/preview_router.rs` 新增 `bind_review_author` 并在全部 4 个产品写 handler 调用服务前将 review 载荷 `author_username` 覆盖为认证主体（trunk 原样保留，未触碰 `editing.rs` 与 `handler.rs`）；在 `tests/integration_api_write_trunk.rs` 新增多用户会话桩与 4 个具名集成用例（`review_author_is_actor` 覆盖全部 4 路由 `mega_cl.username` 归属，`review_binding_is_actor` 覆盖全部 4 路由 `commit_auths`），同步双语 `authz` 文档；`fmt`/`clippy` 0 警告、`api::router::preview_router::` 8/8、`integration_api_write_trunk` 88/88、`libra diff --stat src/` 仅含 `preview_router.rs`、双形态运行时 OpenAPI 核验（`review` 101 路由 SHA-256 `11eb433415d42636731e57b62557be7f1384f244ccc4d99d7cb558bfe02fe7a9` 仅差已删 8 条 bot 路由，`storage-only` 37 路由 diff 为空）；独立 ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **BRH-24（2026-11-29T13:58Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `0fc0f38291a60255ef902084f17d828089028a7e`，PGP + DCO）；在 `src/api/router/preview_router.rs` 新增 review 显式 `TryReuse(Some(link))` 预检 `precheck_explicit_cl_reuse` 与 `resolve_save_edit_build_repo_path`（复用 `MonoServiceLogic::subtree_ref_path` + `resolve_build_repo_root` 及 `handler.rs:30-52` 回落语义）：CL 不存在返回 404，跨用户/非 `Open`/`save_edit` `build_repo_path` 不符在进入服务层前返回 403（零 DB/对象写入），trunk 跳过预检；未触碰 `editing.rs`/`handler.rs`/`code_edit/`/`mono_storage.rs`；在 `tests/integration_api_write_trunk.rs` 新增 8 个具名集成用例（对象存储用例含 `ObjectKey::default_sharding()` 正向见证与分片 OID 路径零写入校验），同步更新 `authz*.md`、`directory-entry-api.md`、`errors*.md`；`fmt`/`clippy` 0 警告、`preview_router::` 8/8、`integration_api_write_trunk` 96/96、双形态运行时 OpenAPI diff 为空（review 101 / storage-only 37）；独立 ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **BRH-26（2026-11-29T14:43Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `7a328c56c5a22425065ae0bc0e819d83e29bfb9c`，PGP + DCO）；在 `mono_service.rs` 新增 `save_blobs_with_txn`（`save_blobs` 委托其传 `None`）、`mono_storage.rs` 新增 `get_commit_by_hash_in_txn`、`code_edit/model.rs` 新增 `collect_cl_chain_in_txn` / `update_existing_cl_in_txn`、`code_edit/on_edit.rs` 新增 `update_locked_cl_for_edit_in_txn`、`editing.rs` 新增 `lock_explicit_reuse_cl_in_txn`（`SET LOCAL lock_timeout = '5s'` + `SELECT … FOR UPDATE`，`SQLSTATE 55P03` → `[code:503]`，缺失/非 `Open`/非属主/路径不符 → `[code:409]`，含 `#[cfg(test)] pub(crate) fn set_before_reuse_lock_hook` 并发故障注入钩子）与共享单事务入口 `commit_explicit_reuse_in_txn` 并接入 `editing.rs::commit_tree_update` 与 `handler.rs::save_file_edit`（锁定复核先于 `put_objects` 与 DB 行写入）；同步更新 `authz*.md`、`directory-entry-api.md`、`errors*.md`；`fmt`/`clippy` 0 警告，`ceres::code_edit::` 15/15、`ceres::api_service::mono_api_service::` 127/127、`integration_api_write_trunk` 99/99（含真实生产 5s `lock_timeout` 503 与缺失父目录 409 剥离前缀断言，零生产测试开关）；独立 ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **BRH-15（2026-11-29T15:01Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `59a1775fcffdf0b90a48852aa9fb0b3a1b668ee7`，PGP + DCO）；在 `src/api/router/commit_router.rs` 为 `PUT /commits/{sha}/binding` 接入 `WriteActor` + `ensure_admin`（鉴权先于任何存储读写）并补充 `#[utoipa::path]` 401/403 声明，新增 4 个具名单测（`binding_rejects_anonymous`、`binding_rejects_non_admin`、`binding_rejection_keeps_row`、`binding_admin_updates`），同步更新 `docs/manual/authz.md` 与 `docs/manual/authz.en.md`；`fmt`/`clippy` 0 警告，`api::router::commit_router::` 4/4；运行时取证：review 匿名 `PUT /api/v1/commits/0000.../binding` 返回 `401`、纯内存 OpenAPI 401/403 核验 `true`、storage-only 37 路由基线 diff 为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **BRH-08（2026-11-29T15:46Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `d6710ae125786461713dc6497de1d83a06f8857b`，PGP + DCO；`DEP-BRH-04` 获用户 `2026-11-29T02:32Z` 豁免）；删除 `src/api/router/cl_router.rs` 中的 `POST /{link}/merge-no-auth` 路由、handler 及未使用导入并新增 `retired_anonymous_merge_route_is_404`（含 `/merge` 正向见证），删除 `guarded_endpoints.json` 映射、`cedar_guard.rs` 矩阵条目与 `un24_merge_no_auth_is_mapped_like_merge`、`http_enforcement.rs` `merge_no_auth_role_matrix`，清理 `merge.rs` 注释，将 `tests/integration_git_ssh.rs` 与 `tests/integration_git_cli.rs` 的全部合并场景迁移至带桩会话的 `POST /api/v1/cl/{link}/merge`，同步更新 `authz*.md`、`contract.md`、`integration.md`、`trunk-push.md`、`errors*.md`；`fmt`/`clippy` 0 警告，allowlist 守卫严格命中唯一 1 行（`cl_router.rs:2746`），`cl_router::` 15/15、`contract::policy::guard::` 41/41、`integration_git_ssh` 40/40、`integration_git_cli` 66/66；运行时取证：review OpenAPI 100 路由（SHA-256 `910a17a46bd88a6eb6c4b284b43d6a56546db1e1a2be507675438a5728dac96d`，零命中 `merge-no-auth`）、storage-only 37 路由 diff 为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **BRH-09（2026-11-29T15:57Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `4183c7159822909effbd1a0a03f6df83e8be7b9a`，PGP + DCO）；将 `src/api/router/merge_queue_router.rs` 中的 `add_to_queue` 与 `retry_queue_item` 由 `OptionalSessionUser` 改为 `WriteActor`（鉴权先于入队）并补充 `#[utoipa::path]` 401 声明，替换 `add_accepts_an_anonymous_request_and_records_null` 为 `add_rejects_anonymous` 并新增 `retry_rejects_anonymous` 与 `queue_rejection_keeps_rows`，同步更新 `authz*.md`、`integration.md`、`contract.md`（保留历史 NULL 行人工指引）；`fmt`/`clippy` 0 警告，`OptionalSessionUser` 零命中守卫通过，`merge_queue_router::` 6/6；运行时取证：review OpenAPI 两操作均声明 401（`EXTRA_JQ=PASS`）、review 100 路由与 storage-only 37 路由 diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **BRH-12（2026-11-29T16:10Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `818c68a768c7c49c16aeeca6132fadb57698f95c`，PGP + DCO）；在 `src/api/router/repo_router.rs` 为 `POST /repo/clone` 接入 `WriteActor` + `ensure_admin`（鉴权先于 `sync_third_party_repo`）并补充 `#[utoipa::path]` 401/403 声明，新增 4 个具名单测（`clone_rejects_anonymous`、`clone_rejects_non_admin`、`clone_rejection_keeps_rows`、`clone_admin_passes_auth` via `env_lock` + `HTTPS_PROXY=http://127.0.0.1:1`），同步更新 `authz*.md` 与 `errors*.md:159`；`fmt`/`clippy` 0 警告，`api::router::repo_router::` 4/4；运行时取证：review 匿名 `POST /api/v1/repo/clone` 返回 `401`、纯内存 OpenAPI 401/403 核验 `true`、storage-only 37 路由基线 diff 为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **BRH-13（2026-11-29T16:25Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，M2 Phase A 末卡，本地提交 `5018e260ad93ff95e7a4b193b616c381d11660a5`，PGP + DCO）；在 `src/api/router/artifacts_router.rs` 为 `authorize_artifacts_write` 增加 `actor: Option<&LoginUser>`（`push_auth=None` 匿名返回 401，`push_auth=Some(...)` 保持 `authorize_trunk_api_write` 不变），三个写 handler（`batch`/`commit`/`upload_object_fallback`）接入 `MaybeWriteActor` 并声明 OpenAPI 401，机械适配 `artifact_writes_call_trunk_write_gate`（断言不变），新增 5 个具名单测（含真实本地对象存储正向见证与 `push_auth=none` 匿名全流程），同步更新 `authz*.md` 与 `docs/refactoring/libra.md:31`；`fmt`/`clippy` 0 警告，`artifacts_router::` 8/8、`artifacts_storage_only_token_lifecycle` 1/1；运行时取证：review 路由唯一匹配 `POST /api/v1/repos/{repo}/artifacts/batch` 且匿名 POST `/demo/artifacts/batch` 返回 `401`、OpenAPI 三写操作 401 核验 `true`、storage-only 37 路由 diff 为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **BRH-20（2026-11-29T16:44Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，M2 Phase B 首卡，本地提交 `4f848c5e6b60bc5f1e1a896c413d3716369f7a5c`，PGP + DCO）；在 `src/api/router/lfs_router.rs` 移除 `login_user_from_mono_access_token` 导入并将 `lfs_authenticated_user` 切换至 `user_storage().authenticate_traces_access_token(&token)`（`limit 2`、唯一非空 owner、`NoSubscriber` 屏蔽 SQL 调试输出），将 `enforce_lfs_access` 返回值扩展为 `Result<Option<String>, Box<Response<Body>>>` 供 `lfs_process_batch`（及 BRH-23）消费，保留 `enforce_trunk_lfs_access` 与 Basic/Bearer 解析不变；新增全部 6 个 `(new)` 具名单测（`lfs_basic_pat_resolves_owner`、`lfs_bearer_pat_resolves_owner`、`lfs_upload_batch_duplicate_pat_is_401`、`lfs_download_batch_duplicate_pat_is_401`、`lfs_lock_duplicate_pat_is_401`、`lfs_pat_not_logged`），同步更新 `docs/manual/authz.md` 与 `docs/manual/authz.en.md`；`fmt`/`clippy` 0 警告，`api::router::lfs_router::` 31/31、`integration_git_lfs` 7/7；ER-04 review LFS smoke（`local`）`10 passed, 0 failed`（含 `PASS: HTTP LFS push and clone`）、storage-only LFS smoke（`local`）`1 passed, 0 failed (0 skipped)`、双形态运行时 OpenAPI review 100 路由（`910a17a4…`）与 storage-only 37 路由（`f8c9e0b8…`）diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 2 P2）。
- **BRH-23（2026-11-29T17:10Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，本地提交 `4a0a3a207c946a1bdae87c2b6521f57d5e2d7dc3`，PGP + DCO）；在 `src/ceres/lfs/handler.rs` 引入 `LfsUploadTarget { url, is_fallback }` 与 `BatchProcessResult { response, fallback_upload_indices }` 并将 `is_review = (push_policy != PushPolicy::Trunk)` 显式传入 `lfs_process_batch`；在 `src/api/router/lfs_router.rs` 定义共享脱敏类型 `RedactedLfsUploadGrant`（`Debug`/`Display` 固定输出 `[REDACTED]`）、`parse_lfs_upload_grant_header`、`LfsUploadGrantRecord`、`lfs_upload_grant_redis_key` 与 `issue_review_fallback_upload_grants`，对 review 回落 upload action 单 `redis::pipe()` 批量写入 SHA-256 哈希键（`SET EX 3600`，值 `{oid, size, username}`）并下发 `X-Mega-LFS-Upload-Grant` 与对齐 3600s 的 `expires_at`（trunk 与签名直传均不签发）；新增全部 8 个 `(new)` 具名单测，`fmt`/`clippy` 0 警告，`lfs_router::` 39/39、`ceres::lfs::handler::` 17/17、`integration_git_lfs` 7/7，ER-04 双 LFS smoke（review `10 passed, 0 failed`、storage-only `1 passed, 0 failed`）与双形态 OpenAPI diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2）。
- **BRH-25（2026-11-29T17:26Z）：** `in-progress`/`locally-accepted`（`family child of REL-BRH-01（1/5）; plan release child of REL-BRH-G12`，本地提交 `b94c3d0ecfe2ff879168f0414e4911ab040332c2`，PGP + DCO）；在 `src/api/router/lfs_router.rs` 为 review 形态（`push_policy != PushPolicy::Trunk`）的 `lfs_upload_object`（覆盖 `/info/lfs/objects/{oid}` 与 `/api/v1/lfs/objects/{oid}` 双别名，与后端无关）新增读体前 `verify_review_lfs_upload_grant`（复用 `parse_lfs_upload_grant_header` 与单次 Redis SHA-256 哈希键 `GET`，缺/过期/无效/OID 不匹配直接返回 `401` 且零写入；trunk 保持免授权不变），同步 `src/ceres/lfs/handler.rs` 注释及 `docs/manual/authz*.md`、`docs/refactoring/protocol.md`；新增全部 8 个 `(new)` 具名单测，`fmt`/`clippy` 0 警告，`lfs_router::` 47/47、`integration_git_lfs` 7/7，VER3 review + `s3compatible`（RustFS，sanitized）预签名直传 LFS smoke `10 passed, 0 failed`（且直连无授权 mega2 PUT 返回 `401`），ER-04 双 `local` LFS smoke（review `10 passed, 0 failed`、storage-only `1 passed, 0 failed`）与双形态 OpenAPI diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2）。
- **BRH-30（2026-11-29T17:54Z）：** `in-progress`/`locally-accepted`（`family child of REL-BRH-01（2/5）; plan release child of REL-BRH-G12`，本地提交 `4285c9ca3f135b535752e44f5cf74650e21d8dad`，PGP + DCO）；在 `src/server/http_server.rs` 仅于 review 分支以 `ReviewSelectiveDecompressionLayer` 替换裸 `RequestDecompressionLayer::new()`（仅对精确单段 `PUT /api/v1/lfs/objects/{oid}` 绕过解压缩并保留原始 header，其余路由如 `POST /api/v1/lfs/objects/batch` 照常解压，`storage_only` 分支保持不动）；在 `src/api/router/lfs_router.rs` 授权校验后、读体前以 `reject_non_identity_content_encoding` 对双别名非 `identity` 或非 UTF-8 `Content-Encoding` 统一返回 `415`（无 `WWW-Authenticate`、零读取、零写入），同步 `docs/refactoring/protocol.md`、`docs/errors.md`、`docs/errors.en.md`；新增全部 4 个经完整 `http_server::app()` 验证的 `(new)` 具名单测，`fmt`/`clippy` 0 警告，`lfs_router::` 51/51、`integration_git_lfs` 7/7，ER-04 双 LFS smoke（review `10 passed, 0 failed`、storage-only `1 passed, 0 failed`）与双形态 OpenAPI diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2）。
- **BRH-32（2026-11-30T03:28Z）：** `in-progress`/`locally-accepted`（`family child of REL-BRH-01（3/5）; plan release child of REL-BRH-G12`，本地提交 `6d111d3a381a1632700cbdd82064eaab6aa96ea2`，PGP + DCO）；在 `src/api/router/lfs_router.rs` 为 review PUT 新增读体前 `validate_review_put_content_length`（`grant.size < 0` 或声明 `Content-Length` 非法/`!= grant.size` 返回 `400`，无 CL 不返回 `411` 以兼容 `libra` 分块/`h2c` 上传）与 `read_review_lfs_body_bounded`（保持 `Vec::new()` 增量读体，逐块累加超 `grant.size` 立即中止返回 `413`，EOF 不足返回 `400`，均零存储写入；trunk 保持原路径不变），同步 `docs/refactoring/protocol.md`、`docs/errors.md`、`docs/errors.en.md`；新增全部 8 个经真实 loopback `axum::serve` + 完整 `http_server::app()` 验证的 HTTP/1.1 + `h2c` `(new)` 具名单测，`fmt`/`clippy` 0 警告，`lfs_router::` 59/59、`integration_git_lfs` 7/7，ER-04 双 LFS smoke（review `10 passed, 0 failed`、storage-only `1 passed, 0 failed`）与双形态 OpenAPI diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2）。
- **BRH-29（2026-11-30T03:56Z）：** `in-progress`/`locally-accepted`（`family child of REL-BRH-01（4/5）; plan release child of REL-BRH-G12`，本地提交 `1a8856a06afd14774fe56896182d5e36df304429`，PGP + DCO）；在 `src/ceres/lfs/handler.rs` 定义 `MAX_REVIEW_FALLBACK_LFS_BYTES = 32 * 1024 * 1024`，仅于 `Upload && is_review && object.size > 32 MiB` 分支先于 `new_lfs_object` 检查 `lfs_object_exists` 与 `lfs_upload_url`（未存储且回落直接返回对象级 `422`，零 `lfs_objects` 孤儿元数据、零 Redis 授权键；已存在大对象保持幂等、trunk 与 `s3compatible` 签名直传不受限）；在 `src/api/router/lfs_router.rs` `validate_review_put_content_length` 率先复核 `grant.size <= 32 MiB`（超限授权返回 `400` 零读体零写入）并强化 `checked_add`，同步 `docs/refactoring/protocol.md`、`docs/errors.md`、`docs/errors.en.md`；新增全部 7 个 `(new)` 具名单测，`fmt`/`clippy` 0 警告，`lfs_router::` 66/66、`ceres::lfs::handler::` 17/17、`integration_git_lfs` 7/7，ER-04 双 LFS smoke（review `10 passed, 0 failed`、storage-only `1 passed, 0 failed`）与双形态 OpenAPI diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2）。
- **BRH-31（2026-11-30T04:21Z）：** `in-progress`/`locally-accepted`（`family child of REL-BRH-01（5/5）; plan release child of REL-BRH-G12`，本地提交 `74900650ed9da51923359faff2074af7ecdd303e`，PGP + DCO）；在 `src/api/router/lfs_router.rs` 为 `read_review_lfs_body_bounded` 新增预分配前 `body.size_hint().lower() > expected_len as u64` 413 预检（零分配、零 poll、零写入），并在已由 BRH-29 锁定的 `<= 32 MiB` 上界下改为 `Vec::with_capacity(expected_len)` 零重分配读体（保留逐块超限立即中止 poll 返 413 与 trunk 路径不变）；新增全部 4 个 `(new)` 具名单测，`fmt`/`clippy` 0 警告、`cargo build -p mega2` exit 0，`lfs_router::` 70/70、`integration_git_lfs` 7/7，ER-04 双 LFS smoke（review `10 passed, 0 failed`、storage-only `1 passed, 0 failed`）与双形态 OpenAPI diff 均为空；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2）。
- **BRH-34（2026-11-30T04:33Z）：** `in-progress`/`locally-accepted`（`family checkpoint of REL-BRH-01; plan release child of REL-BRH-G12`，本地提交 `2bae930a2aad5d0c02889553d2277f3b01a85284`，PGP + DCO）；核验 `REL-BRH-01` 五张子卡连续提交链 `b94c3d0`（`BRH-25`）→ `4285c9c`（`BRH-30`）→ `6d111d3`（`BRH-32`）→ `1a8856a`（`BRH-29`）→ `7490065`（`BRH-31`）均已 `locally-accepted` 且 ER-05 `PASS`；最终合并树聚合实测 `lfs_router::` 70/70、`ceres::lfs::handler::` 17/17、`integration_git_lfs` 7/7、ER-04 双 LFS smoke（review `10 passed, 0 failed`、storage-only `1 passed, 0 failed`）与双形态 OpenAPI（review 100 路由 `910a17a4…`、storage-only 37 路由 `f8c9e0b8…`）diff 均为空；仓外人工 `v0.45.0` release note 审阅稿（`<outside-repo>/scratch/release-notes-v0.45.0.md`，SHA-256 `fc9256ae…`）齐备全部必需段落且无自动生成套话；独立 ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **BRH-21（2026-11-30T04:51Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，M2 Phase B 末卡，本地提交 `669d5981763ced3a1ebf44824abc918119d16b58`，PGP + DCO）；将 `src/config/validate.rs::validate_mst2_config` 扩展接收 `&PushPolicy`，在 `PushPolicy::Review && config.enabled && config.auth_token.is_none()` 时返回包含 `mst2.auth_token` 的 `MegaError::Other`（`storage-only` 无 token 实验模式保持不变），适配 2 处 review 测试夹具（`validate.rs:2606-2629`、`reload.rs:1314-1339`）与 `config_validate_mst2_checks_enabled_identity_and_configured_token`，新增全部 5 个 `(new)` 具名用例，同步更新 `src/config/model.rs`、`docs/architecture.md`、`docs/architecture.zh.md`、`docs/errors.md`、`docs/errors.en.md`；`fmt`/`rustfmt +nightly`（本卡 3 文件）/`clippy` 0 警告、`cargo build -p mega2` exit 0、`config::` 279/279、CLI `config validate` VER2/VER3/VER4 及 storage-only 对照均通过；独立 ER-05 `VERDICT: PASS`（0 P0 / 0 P1 / 3 P2）。
- **BRH-10（2026-11-30T05:54Z）：** `in-progress`/`locally-accepted`（`plan release child of REL-BRH-G12`，M3 首卡，本地提交 `a27a7329fa678eb2c01f06f76dec9973133e3c1c`，PGP + DCO）；在 `src/server/http_server.rs` 抽出与 `app()` 共享单一真源的 `build_openapi(config)` 并新增全部 5 个 `(new)` OpenAPI 缺席/写操作分类/storage-only 快照守卫单测（覆盖默认 59 写操作 + `--features fastcdc` 5 media 写操作共 64 项、6 项非 OpenAPI 补充清单、`env_lock()` 并发隔离与 storage-only 37 路由 `f8c9e0b8…` 基线），同步更新 `docs/refactoring/integration.md:55,554-562`；`rustfmt +nightly`（本卡文件）/`clippy` 0 警告、`cargo build -p mega2` exit 0、`server::` 默认 38/38、`server:: --features fastcdc` 39/39、VER3 受控负例（注入未分类路由即 FAIL、撤销后 PASS）、VER4 零命中守卫 0 命中、ER-04 双 LFS smoke（review `10 passed, 0 failed`、storage-only `1 passed, 0 failed`）与 VER5/VER6 双形态运行时 OpenAPI（storage-only diff 为空、review 相对 BRH-01 仅删预期 9 行）全绿；独立 ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **BRH-33（2026-11-30T08:25Z–09:01Z）：** `in-progress`/`remote-pending`（`plan release point of REL-BRH-G12`，`0.44.3 → 0.45.0`，PGP + DCO 提交 `53bd31b61237a5377b59478d01c5292525b9a451`）；在 `src/server/http_server.rs`（仅 `#[cfg(test)]`）新增 3 个 MST/2 + 5 个 `fastcdc` media 逐端点匿名 401 运行时守卫（含合法 `ResolveRequest`/`RenewRequest`/`MediaManifest`/`ManifestPage` 与规范 `manifest_id`）并同步 `docs/refactoring/integration.md:564-571`，对齐 `src/api/router/lfs_router.rs:4273-4279` `#[cfg(test)]` nightly rustfmt 导入分组并递增 `Cargo.toml`/`Cargo.lock` 至 `0.45.0`；完整 C③/C④/ER-04 全绿：`cargo +nightly fmt --all --check` exit 0、`cargo clippy --all-targets --all-features -- -D warnings` 0 警告、`server::` 默认 41/41、`server:: --features fastcdc` 47/47、`cargo build`（默认/`--features fastcdc`/`--bins --tests`）零项目警告、`cargo nextest run --workspace --no-fail-fast` **24 suites / 3,419 passed / 0 failed / 3 pre-existing ignored**、ER-04 双 LFS smoke（review `10 passed, 0 failed`、storage-only `1 passed, 0 failed`）与双形态 OpenAPI diff 为空；独立 ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。
- **ER-09 合并与 `v0.45.0` 发布（2026-11-30T08:56Z–09:13Z）：** `main` 按 ER-09 合并 `origin/main`（`fc807bf3b865552aff22f9409144946cc6edf396`，`v0.44.7`）于 PGP + DCO 合并提交 `daeb8282c3b9b6c48a647af68a9b1a5ad11c65a6`（解决 11 处冲突，将 `m20261128_000100_drop_bot_tables` 置于 `Migrator::migrations()` 末尾以保持已发布 `v0.44.7` 迁移顺序与 `drop_bot_tables_is_last` 通过）；合树复验全绿（`fmt`/`clippy -D warnings` 0 警告、3 构建 exit 0、`jupiter::migration::` 99/99、`config::` 287/287、`lfs_router::` 70/70、`github_sync::` 28/28、`cl_router::` 15/15、`api::oauth::` 30/30、`bot_bearer_with_session_resolves_user` 1/1、`server::` 默认 41/41 & `fastcdc` 47/47、零命中守卫 0 命中、ER-04 双 LFS smoke 通过、双形态 OpenAPI：review 100 路由 `910a17a4…`、storage-only 41 路由 `62f1f5b1…` 含核心 37 路由 `f8c9e0b8…` 零 diff）；已推送 `origin/main`、创建并推送 PGP 签名标注 tag `v0.45.0`（`f748558`，`Good signature`）与人工 GitHub Release `https://github.com/gitmono-dev/mega2/releases/tag/v0.45.0`（仓外文案 `<outside-repo>/scratch/release-notes-v0.45.0.md` SHA-256 `b5df810a…`）；远端 D 实测快照（`2026-11-30T09:13Z`，`daeb8282`）：D-ME `46386141747` **`completed/success`**（`09:11:22Z`）、D-RG `46386141740` **`pending`**（`updatedAt: 08:57:34Z`）、D-DK `46386446016` **`completed/failure`**（`09:02:12Z`，`release-gate` `141737885914` 因 `gitmono-dev/megaui` 缺同名 tag `v0.45.0` 拒单、`build` `141739054208` `skipped`、`docker` `141739053217` `failure`；与 `OX-284` `v0.44.7` 先例相同且 `megaui` 属 `DEFER-BRH-01`/`DEP-BRH-03` 豁免范围外），依用户 `2026-11-29T08:38Z` 免等 CI 指示与 ER-07 诚实保持 `remote-pending`。
- **BRH-16（2026-11-30T09:17Z）：** `in-progress`/`remote-pending`（ER-08 终态仅证据收口，不 bump、不打 tag、不发布 Release）；登记 `BRH-33`（`53bd31b`）+ ER-09 合并（`daeb8282`）+ `v0.45.0` tag/Release 与 3 项远端 D run ID 及 `2026-11-30T09:13Z` 实测状态（D-ME `completed/success`、D-RG `pending`、D-DK `completed/failure` 跨仓 `megaui` 缺 tag），将 30 张 `REL-BRH-G12` 卡（`BRH-02..15, BRH-17..26, BRH-29..34`）由 `locally-accepted` 推进为 `in-progress`/`remote-pending`（连同 M0 `BRH-01`/`BRH-28` 共 32 张前驱卡统一为 `in-progress`/`remote-pending`；上方 `BRH-02..BRH-10` 条目保留各自本地提交时点快照，各卡权威现行状态以 `## 任务卡` 为准），勾选 `## 兼容与文档收口`（6/7，第 4 项 `AGENTS.md` `rsa` 标 `[DEFERRED→DEFER-BRH-13]`）与 `## 完成判据`（11/13，依赖远端 D 的第 2、8 项按 ER-07 留空），同步 `docs/plan/plan-long.md` SB-02（VER1 严格 1 行命中）与 `docs/plan/plan-status.md`（VER2 `实施中` + `BRH-16 D 待补记`、§五 5.4 全量 `DEFER-BRH-*`），VER3 `libra status` 仅含本卡 3 文件及既有 5 个未提交文件；独立 ER-05 R2 `VERDICT: PASS`（0 P0 / 0 P1 / 0 P2）。

### 基线

#### review 运行时 OpenAPI 基线（`config/config-review.toml`，2026-11-29T02:45Z，纯内存采集）

- 路由数：`109`
- profile 断言：`POST /api/v1/cl/list` 命中
- SHA-256：`367a8ee73802ae9dc7cb3d6add1593648ea4b1fa6ebe3ae2a5e946c3dc951c88`

```text
DELETE /api/v1/admin/groups/{group_id}
DELETE /api/v1/admin/groups/{group_id}/members/{username}
DELETE /api/v1/bots/{bot_id}/tokens/{id}
DELETE /api/v1/bots/{id}/installations/{installation_id}
DELETE /api/v1/gpg/remove
DELETE /api/v1/merge-queue/remove/{cl_link}
DELETE /api/v1/tags/{name}
DELETE /api/v1/user/ssh/{key_id}
DELETE /api/v1/user/token/{key_id}
DELETE /api/v1/webhooks/{id}
GET /api/v1/admin/groups/{group_id}
GET /api/v1/admin/list
GET /api/v1/admin/me
GET /api/v1/admin/notification-event-types
GET /api/v1/admin/users/{username}/groups
GET /api/v1/blame
GET /api/v1/blob
GET /api/v1/bots/{bot_id}/tokens
GET /api/v1/bots/{id}/installations
GET /api/v1/cl/{link}/ci-authz
GET /api/v1/cl/{link}/commits
GET /api/v1/cl/{link}/detail
GET /api/v1/cl/{link}/files-list
GET /api/v1/cl/{link}/merge-box
GET /api/v1/cl/{link}/mui-tree
GET /api/v1/cl/{link}/update-status
GET /api/v1/commits/{sha}/mui-tree
GET /api/v1/gpg/list
GET /api/v1/latest-commit
GET /api/v1/lfs/locks
GET /api/v1/lfs/objects/{object_id}
GET /api/v1/merge-queue/list
GET /api/v1/merge-queue/stats
GET /api/v1/merge-queue/status/{cl_link}
GET /api/v1/push-queue/metrics
GET /api/v1/push-queue/snapshot
GET /api/v1/repos/{repo}/artifacts/discovery
GET /api/v1/repos/{repo}/artifacts/objects/{oid}
GET /api/v1/repos/{repo}/artifacts/resolve-file
GET /api/v1/repos/{repo}/artifacts/sets
GET /api/v1/repos/{repo}/artifacts/sets/{artifact_set_id}
GET /api/v1/status
GET /api/v1/tags/list
GET /api/v1/tags/{name}
GET /api/v1/tree
GET /api/v1/tree/commit-info
GET /api/v1/tree/content-hash
GET /api/v1/tree/dir-hash
GET /api/v1/tree/path-can-clone
GET /api/v1/user/notification/preferences
GET /api/v1/user/ssh/list
GET /api/v1/user/token/list
GET /api/v1/webhooks
PATCH /api/v1/bots/{id}/installations/{installation_id}
POST /api/v1/admin/groups
POST /api/v1/admin/groups/list
POST /api/v1/admin/groups/{group_id}/members
POST /api/v1/admin/groups/{group_id}/members/list
POST /api/v1/bots/{bot_id}/tokens
POST /api/v1/bots/{bot_id}/tokens/revoke_all
POST /api/v1/bots/{id}/installations
POST /api/v1/buck/session/start
POST /api/v1/buck/session/{cl_link}/complete
POST /api/v1/buck/session/{cl_link}/file
POST /api/v1/buck/session/{cl_link}/manifest
POST /api/v1/cl/list
POST /api/v1/cl/{link}/close
POST /api/v1/cl/{link}/comment
POST /api/v1/cl/{link}/files-changed
POST /api/v1/cl/{link}/merge
POST /api/v1/cl/{link}/merge-no-auth
POST /api/v1/cl/{link}/reopen
POST /api/v1/cl/{link}/status
POST /api/v1/cl/{link}/title
POST /api/v1/cl/{link}/update-branch
POST /api/v1/commits/history
POST /api/v1/commits/{sha}/files-changed
POST /api/v1/create-entry
POST /api/v1/delete-entry
POST /api/v1/edit/diff-preview
POST /api/v1/edit/save
POST /api/v1/gpg/add
POST /api/v1/lfs/locks
POST /api/v1/lfs/locks/verify
POST /api/v1/lfs/locks/{id}/unlock
POST /api/v1/lfs/objects/batch
POST /api/v1/merge-queue/add
POST /api/v1/merge-queue/cancel-all
POST /api/v1/merge-queue/retry/{cl_link}
POST /api/v1/move-entry
POST /api/v1/push-queue/cancel/{id}
POST /api/v1/push-queue/clear-hard-stop
POST /api/v1/push-queue/pause
POST /api/v1/push-queue/resume
POST /api/v1/repo/clone
POST /api/v1/repos/{repo}/artifacts/batch
POST /api/v1/repos/{repo}/artifacts/commit
POST /api/v1/tags
POST /api/v1/user/ssh
POST /api/v1/user/token/generate
POST /api/v1/webhooks
PUT /api/v1/admin/groups/{group_id}
PUT /api/v1/admin/notification-event-types/{code}
PUT /api/v1/cl/{link}/checks/ci
PUT /api/v1/commits/{sha}/binding
PUT /api/v1/lfs/objects/{object_id}
PUT /api/v1/repos/{repo}/artifacts/objects/{oid}
PUT /api/v1/user/notification/preferences
PUT /api/v1/user/notification/preferences/{event_type_code}
```

#### storage-only 运行时 OpenAPI 基线（`config/config-storage-only.toml`，2026-11-29T02:45Z，纯内存采集）

- 路由数：`37`
- profile 断言：`POST /api/v1/path/provision` 命中
- SHA-256：`f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60`

```text
DELETE /api/v1/tags/{name}
GET /api/v1/blame
GET /api/v1/blob
GET /api/v1/latest-commit
GET /api/v1/lfs/locks
GET /api/v1/lfs/objects/{object_id}
GET /api/v1/repos/{repo}/artifacts/discovery
GET /api/v1/repos/{repo}/artifacts/objects/{oid}
GET /api/v1/repos/{repo}/artifacts/resolve-file
GET /api/v1/repos/{repo}/artifacts/sets
GET /api/v1/repos/{repo}/artifacts/sets/{artifact_set_id}
GET /api/v1/status
GET /api/v1/tags/list
GET /api/v1/tags/{name}
GET /api/v1/tree
GET /api/v1/tree/commit-info
GET /api/v1/tree/content-hash
GET /api/v1/tree/dir-hash
GET /api/v1/tree/path-can-clone
GET /v2/
GET /v2/_catalog
GET /v2/{name}/tags/list
POST /api/v1/create-entry
POST /api/v1/delete-entry
POST /api/v1/edit/save
POST /api/v1/import-repo/remove
POST /api/v1/lfs/locks
POST /api/v1/lfs/locks/verify
POST /api/v1/lfs/locks/{id}/unlock
POST /api/v1/lfs/objects/batch
POST /api/v1/move-entry
POST /api/v1/path/provision
POST /api/v1/repos/{repo}/artifacts/batch
POST /api/v1/repos/{repo}/artifacts/commit
POST /api/v1/tags
PUT /api/v1/lfs/objects/{object_id}
PUT /api/v1/repos/{repo}/artifacts/objects/{oid}
```

## 非目标与延后项

| ID | 延后内容 | 原因 | 重启条件 | 承接位置 |
|---|---|---|---|---|
| DEFER-BRH-01 | megaui get-session 只为人类会话返回身份；禁止 token 类插件 | 属于 megaui | megaui 立项 | DEP-BRH-02 |
| DEFER-BRH-02 | 切换 `enforce`；写接口纳入 Cedar；merge-queue 与 `/merge` 授权对齐 | 影响面大 | 本计划收口后 | 新计划 |
| DEFER-BRH-03 | 生产 profile 禁止 `push_auth=none` | 影响演示场景 | 引入 profile 校验时 | 新计划 |
| DEFER-BRH-04 | PAT scope 与过期 | 需要 megaui 配合 | SB-02 下一阶段 | `plan-long.md` |
| DEFER-BRH-05 | 删除共享审计枚举中的 bot 值 | 需要重建类型 | 审计表迁移时 | ADR-BRH-05 |
| DEFER-BRH-09 | Git smart HTTP（`git_protocol/http.rs:265`）与 `AccessTokenUser`（`oauth/mod.rs:178`）仍走 `find_user_by_token`，可能把 PAT 写入 SQL 调试输出 | 不属于 review REST 写入口收口；改动 Git 协议鉴权需独立冒烟 | SB-02 下一阶段 | `plan-long.md` SB-02 |
| DEFER-BRH-08 | `mono-engine-deploy` 分支镜像与双仓放行规则的长期统一 | 仓库既有行为 | 维护者评估 | 新计划 |
| DEFER-BRH-10 | 刷新 `scripts/authz_write_points_guard.sh` 的 `EXPECTED` allowlist（含 BRH-26 事务写点）并评估接入 CI | 该脚本当前未接入 CI 且在现行树上已有漂移（`contract.md:154`、`integration.md:129`） | 治理写点守卫专项 | 新计划 |
| DEFER-BRH-11 | 将 mega2 承载的 LFS PUT 重构为经全后端验证（Local/S3/GCS/RustFS/MinIO）的端到端流式零全量缓冲上传（保留幂等、失败清元数据与 `lfs.object.uploaded` webhook） | `SinglePut` 后端（GCS/RustFS/MinIO，`orbit/factory.rs:44-87`、`adapter/mod.rs:385-399`）的 multipart 兼容性独立于权限收口；`REL-BRH-01`（BRH-25、BRH-30、BRH-32、BRH-29、BRH-31 → 唯一发布点 BRH-34）已将 401 上传授权、双别名 415、按 `grant.size` 有界读取（400/413，兼容 `libra` 分块上传）、32 MiB 服务端硬上限与定长 `Vec::with_capacity` 作为单次原子发布整体交付 把实际单块峰值控制在 ≤ 66 MiB、假设多块最坏总分配封顶于 ≤ 130 MiB（统一覆盖 HTTP/1.1 `408 KiB`/`BytesMut` 倍增 `≤ 2 MiB` 与 `h2c` `1 MiB` 窗口） | 需突破 32 MiB 回落上传上限且无法迁至 `s3compatible` 签名直传时 | 新计划 |
| DEFER-BRH-12 | 在 `docs/plan/README.md`「文件列表」补登本计划 | 用户于 `2026-11-29T02:32Z` 明确指示保持工作区既有 4 个他人未提交模板 v2.6 文件（含 `docs/plan/README.md`）原样不触碰、不提交（GC-12） | 上述 4 个模板 v2.6 文件入库后 | 上述 4 文件入库后的下一次 `plan-status.md` 例行同步 |
| DEFER-BRH-13 | 从 `AGENTS.md:44` 依赖清单中移除 `rsa` | 用户于 `2026-11-29T02:32Z` 明确指示保持工作区既有 4 个他人未提交模板 v2.6 文件（含 `AGENTS.md`）原样不触碰、不提交（GC-12） | 上述 4 个模板 v2.6 文件入库后 | 上述 4 文件入库后的下一次 `plan-status.md` 例行同步 |

（DEFER-BRH-06、DEFER-BRH-07 已在 R3 由 BRH-21、BRH-20 承接，编号保留不复用；R12 曾短暂引入的流式重写卡 BRH-27 已于 R13 撤销并转入 DEFER-BRH-11，编号 BRH-27 保留不复用。）

## 完成判据

- [x] 所有卡满足 `G-*`，审计表填写完整。（依据：33 张活动卡 `BRH-01..26, BRH-28..34` 全部具备完整 `Granularity` 与审计表字段；`BRH-27` 撤销转 `DEFER-BRH-11`；`EX-BRH-01` 获用户 `2026-11-29T00:48Z` 批准；`REL-BRH-G12` 获用户 `2026-11-29T06:21:57Z` 批准。）
- [ ] 所有非延后卡为 `done`/`complete`，无 `blocked`、无 `remote-pending`。（按 ER-07 留空待补记：0 张 `blocked`；全部 32 张前驱卡已推 `origin/main` `daeb8282` / `v0.45.0`，`BRH-16` 已收口；因用户 `2026-11-29T08:38Z` 免等远端 CI 指示，全部 33 卡诚实保持 `in-progress`/`remote-pending` 待远端 D 完成补记。）
- [x] 全部 Verification 已运行并记录。（依据：`BRH-01..15, BRH-17..26, BRH-28..34` 全部 32 张前驱卡及 `BRH-16` VER1–3 均已实测并登记于各卡 `Current evidence` 与 `## 实施证据汇总`；其中 `BRH-19` VER1/2 按用户 `2026-11-29T02:32Z` 对 `DEP-BRH-01` 的授权标为 `[WAIVED]`。）
- [x] **计划完成门：** fmt、clippy（`-D warnings`）、`source .env.test && cargo test --all` 全绿；`cargo build`、`cargo build --tests` 零错误零警告；未新增 crate 级 `#[allow]`。（依据：`BRH-33` `53bd31b` 完整 C③–④：`cargo +nightly fmt --all --check` exit 0、`cargo clippy --all-targets --all-features -- -D warnings` 0 警告、`cargo nextest run --workspace --no-fail-fast` 24 suites / 3,419 passed / 0 failed / 3 pre-existing ignored、`cargo build`（默认/`fastcdc`/`--bins --tests`）均 exit 0；ER-09 合树 `daeb8282` 复验 `fmt`/`clippy`/3 构建/`migration` 99/99/`config` 287/287/`lfs_router` 70/70/`server` 41/41 & 47/47/`oauth` 30/30 均绿；`libra diff 3c3df5f..53bd31b -- src/` 零新增 `#![allow`。）
- [x] 文档、错误契约、测试矩阵已更新。（依据：`errors.md`/`errors.en.md`、`docs/refactoring/*`、`docs/manual/authz*.md`、`docs/architecture*.md`、`docs/gap/delta.md` 已同步入库；`docs/plan/README.md` 与 `AGENTS.md` `rsa` 依用户 `2026-11-29T02:32Z` GC-12 指示延后至 `DEFER-BRH-12/13`。）
- [x] BRH-11 的 forward-only 验证已完成；各卡的 `Rollback mode` 已记录。（依据：`BRH-11` `50cb4e3` 与合树 `daeb8282` `jupiter::migration::` 99/99 含 `EX-BRH-01` 全部 19 项 schema 门测、`down()` no-op 运行时验证与 `drop_bot_tables_is_last` 全绿；全部 33 张卡均记录 `Rollback mode`。）
- [x] 代码 review 结论为 `PASS`。（依据：计划双审 R30 Codex + Claude 双 `PASS`；全部 33 张活动卡 `BRH-01..26, BRH-28..34` 含 `BRH-16` 均已取得独立只读 ER-05 `VERDICT: PASS`。）
- [ ] 每次 bump 都完成提交、推送、两仓同名 tag、人工 Release，D 成功。（按 ER-07 留空待补记：`REL-BRH-G12` 单次 bump `v0.45.0` 已完成提交 `53bd31b`/合树 `daeb8282`、推送 `origin/main`、PGP 签名标注 tag `v0.45.0` `f748558` 与人工 GitHub Release `v0.45.0`；`megaui` 跨仓 tag 按 `DEFER-BRH-01`/`DEP-BRH-03` 豁免不在本仓写集；`2026-11-30T09:13Z` 实测 D-ME `46386141747` `completed/success`、D-RG `46386141740` `pending`、D-DK `46386446016` `completed/failure`〔`release-gate` 缺 `megaui` `v0.45.0` tag〕，依用户 `2026-11-29T08:38Z` 免等指示保持 `remote-pending`。）
- [x] 未新建证据文件；BRH-16 自身的 D 按终止链例外补记。（依据：仓内零新增证据文件，仓外草稿与日志仅存于 `<outside-repo>/scratch/`；`BRH-16` 已按 ER-08 在 `plan-status.md` 写明 `BRH-16 D 待补记`。）
- [x] `plan-status.md` 已同步最终状态。（依据：`docs/plan/plan-status.md` `计划一览` 行状态为 `**实施中**` 并写明 `BRH-16 D 待补记`，`## 五` 5.4 已全量登记 `DEFER-BRH-01..05, 08..13`。）
- [x] 修订历史完整。（依据：`### 修订历史` 与 `## 实施证据汇总` 完整覆盖 R1–R30、用户豁免、`REL-BRH-G12`、`BRH-01..34`、ER-09 合并 `daeb8282`、`v0.45.0` 发布与 `BRH-16`。）
- [x] `plan-long.md` SB-02 已同步。（依据：`docs/plan/plan-long.md` `### SB-02` 已新增唯一 1 行备注，VER1 `rg -n "BRH" docs/plan/plan-long.md` 严格命中 1 行。）
- [x] storage-only 基线 diff 为空；Feishu 投影用例在最终树上通过。（依据：`BRH-33` `53bd31b` storage-only OpenAPI 37 路由 `f8c9e0b8…` 相对 `BRH-01` diff 为空；ER-09 合树 `daeb8282` storage-only OpenAPI 41 路由 `62f1f5b1…` 剥离 `origin/main` 4 条 `github-sync` 后 37 核心路由相对 `BRH-01` diff 为空且 `storage_only_route_snapshot` 通过；最终树 `daeb8282` 上 `write_actor_feishu_projection`（`api::oauth::` 30/30）与 `bot_bearer_with_session_resolves_user`（1/1）均通过。）
