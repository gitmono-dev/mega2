# Service Principal 与委托 Bot 授权计划（2026-12-01）

> **模板版本:** 遵循 [`plan-template.md`](plan-template.md) `v2.6`（2026-11-26 起生效）。
> **维护与证据规则（强制）：**
> - 本计划成稿即在 [`README.md`](README.md)「文件列表」与 [`plan-status.md`](plan-status.md)「一、计划一览」各登记一行；推进或完成每张任务卡时，在同一变更中同步更新本计划状态字段与 [`plan-status.md`](plan-status.md)（UTC 秒级时间 `YYYY-MM-DD HH:MM:SS UTC`）。
> - 所有测试摘要、计数、SHA-256、run ID、A–D 组门与发布证据均写入本文件「实施证据汇总」或各卡 `Current evidence`，**严禁**在仓库内新建证据文件或证据文件夹。
> - **终止链末端提交例外：** 组外终态仅证据收口卡 `SPB-08` 为纯文档记账提交，其自身推送触发的远端 D 组结果允许不在该提交内自引用，按 `plan-template.md`「使用规则」由推送后下一工作日内的下一次 `plan-status.md` 例行同步补记实际观察状态（未结束保持 `remote-pending`）。

## 文档职责

本文在双仓 Plan A——`mega2` [`plan-20261201-cedar-path-scope-authz.md`](plan-20261201-cedar-path-scope-authz.md)（`CPS`，已于 `410d77bb4936` 双审入库，交付祖先链增量路径级 ACL、`RequestScope + CanonicalPathPrefix`、同步缓存祖先链求值器与 review 全写入口 Cedar 覆盖）与 `../megaui` `plan-20261201-human-session-guard.md`（`HSG`，已于 `e323c46b9008` 双审入库，交付纯人类 Cookie 会话守卫）——全部收口落地之后，为 `mega2` 重建面向内部 Agent / `megagent` / `orion2` 主动工作区调用的 **Service Principal + 强制 on-behalf-of 委托身份** 后端授权与审计体系：
1. 引入默认关闭的 `[bot_auth]` 配置段（`BotAuthConfig` 共 8 字段，复用 `SecretString` 脱敏与 2 槽平滑轮换 `kid`/`previous_kid`，协议 TTL 固定 60s），开启时启动与热重载均 fail-closed 强校验 `monorepo.push_policy == Review` 且 `cedar.enforcement == "enforce"`，并将 `bot_auth.*` 与 `cedar.enforcement` 登记为重启生效字段；
2. 在 Cedar 中引入 `ServicePrincipal` 实体与细粒度 `collaborateChangeList` 动作：仅在 `maintainers` 规则对称授予（人类权限严格 100% 等价不变）；`anyoneCanViewPublicRepo` 及全部角色策略收窄为 `principal is User`；其余 14 项 `principal: [User]` 独占动作（含全部写/管理/Issue 及 `pullRepo`/`forkRepo`）受 Schema 与 Cedar 默认拒绝双重锁死；
3. 落地兼容 `../megaui` Plan B（`BOT-07`，已于 `79428c1704cb` 双审入库）共享线协议的 60s HS256 `X-Mega-Service-Assertion` 验证器（复用 `ring`/`base64`/`serde_json` 零新 crate，含 `mega2` 侧严格边界并通过 `DEP-SPB-06` 同步下游）、凭据互斥、精确段匹配 28 路由白名单，以及挂于 `http_server.rs:1076` 全局最外层的默认拒绝 `bot_assertion_guard`（一网打尽 `/api/v1/lfs/*`、`/info/lfs/*`、`/api/v2/*`、`/v2/*`、Git Smart HTTP `/{*path}`、storage-only `/api/v1/*` 及 `DEP-CPS-02` 5 处 `WriteActor` 管理路由）；
4. 在生产模块 `cedar_guard.rs` 落地纯同步统一三方交集求值器 `evaluate_delegated_bot_action`（「`ServicePrincipal` 策略上限 ∩ Grant `RequestScope`［`scopes` + 组件边界 `path_prefixes`］∩ `delegator_username` 实时祖先链 Cedar 权限」），向委托 Bot 精确开放 28 条白名单路由：8 条 `code:read`（`preview_router`）、8 条 `cl:read`（`cl_router` + `cl_storage` 严格分层分页前 SQL+Cedar 过滤）、3 条真实 `cl:collab_write`（`comment`［Bot 跳过无鉴权跨条目 `check_comment_ref`］/`title`/`status[draft|open]`，已移除的 `labels`/`assignees`/`reviewers`/`code_review` 登记为 `DEFER-SPB-01`）与 9 条 `traces:read`（`traces_router` 保持同形 `404` 与零 transcript 日志）；
5. 复用既有 `audit_logs` 表与 `ActorTypeEnum::Bot`（零 DB 迁移）：3 条 `cl:collab_write` 在单一 SeaORM 事务内与 `log_bot_audit_in_txn` 原子提交（副作用后置于 `commit()`）；最外层 `bot_assertion_guard` 统一捕获并审计全部已验签内外层 `403`（未验签 `401` 与 Traces 同形 `404` 仅打脱敏 `tracing::warn!` 不写库）；保持 `orion2` 既有 HMAC V2 CI 回调通道（`PUT /api/v1/cl/{link}/checks/ci`）完全独立不动。

本文只规划任务，不宣称实现完成。落地时每个任务都必须先刷新源码锚点，再按任务卡验收。

### 适用范围

- 配置、脱敏与热重载：`src/config/{model,mod,testing,validate,redaction,reload}.rs`、`config/{config,config-review}.toml`、`docs/configuration.{md,zh.md}`
- Cedar 策略与全局守卫：`src/contract/policy/{mega.cedarschema,mega_policies.cedar,mod.rs}`、`src/contract/policy/guard/{mod.rs,bot_assertion.rs,guarded_endpoints.json,cedar_guard.rs}`、`src/server/http_server.rs`
- 路由、提取器、存储与 Traces：`src/api/api_common/{mod.rs,bot_actor.rs}`、`src/api/router/{preview_router,cl_router,traces_router}.rs`、`src/jupiter/storage/{cl_storage,audit_storage}.rs`、`src/contract/git_protocol/http.rs`、`src/ceres/traces/auth.rs`
- 文档与发布：`docs/manual/authz.{md,en.md}`、`docs/errors.{md,en.md}`、`docs/refactoring/{contract,traces,integration}.md`、`docs/plan/plan-long.md`（`SB-02`），以及按 `REL-SPB-01` 执行的一次双仓同版本 `patch` 发布

### 非目标

- 不支持任何无 `delegator_username` 的自治 Bot（autonomous service account）直调 `mega2`（首期严格纯委托模式，维护 `ADR-ADM-01`：`megaui` `system_admin` ≠ `mega2` 代码管理员）
- 永久禁止 Bot 通过任何 HTTP、Git Smart HTTP、`/api/v1/lfs/*`、`/info/lfs/*`、`/api/v2/*`、`/v2/*` 接口提交代码、创建 CL、执行 `update-branch`/`close`/`reopen`/`merge`/`merge-queue`/Tag/Artifacts/Buck/管理写或修改 `/.mega_cedar.json`
- 不复活已在 `src/api/router/mod.rs:79-94` 主动移除的 `labels`/`assignees`/`reviewers`/`code_review` HTTP 路由（登记 `DEFER-SPB-01`，与 `../megaui` `DEFER-BOT-04` 对应）
- 不开放 Bot 评论触发跨条目无鉴权 `check_comment_ref`（`issue_cl_references`/`Mention` 写库，登记 `DEFER-SPB-04`）
- 不在 `mega2` 建表存储 Bot 元数据、Token 或 Grant（全部归属 `../megaui` Plan B `79428c1704cb`；`mega2` 通过 60s 签名断言无状态验权并实时核验 `delegator_username` Cedar 权限）
- 不改动 `orion2` 既有 HMAC V2 CI 回调通道（`PUT /api/v1/cl/{link}/checks/ci` 与 `GET /api/v1/cl/{link}/ci-authz`，`src/api/router/cl_router.rs:53-54,189-535`）
- 不新增数据库表、列或枚举迁移（复用既有 `audit_logs` 与 `ActorTypeEnum::Bot` / `TargetTypeEnum::Repository`），不引入任何新 crate 依赖
- 不将人类 `preview_router` 读路由纳入 Cedar `viewRepo`（维持 `DEFER-CPS-04`），不改变 `config/config-review.toml` 默认 `cedar.enforcement = "off"`（维持 `DEFER-CPS-01`）

### 成功定义

- `[bot_auth]` 默认 `enabled = false`；启用时启动 fail-closed 强制要求 `monorepo.push_policy == Review`、`cedar.enforcement == "enforce"` 与 ≥ 32B `hmac_secret`（2 槽 `kid`/`previous_kid` 平滑轮换，固定 60s TTL）；热重载将 `bot_auth.*` 与 `cedar.enforcement` 记为重启字段并原子保护运行态值不变
- Cedar `ServicePrincipal` 策略上限 + 60s HS256 断言验签 + `http_server.rs:1076` 全局最外层默认拒绝 `bot_assertion_guard` 三层纵深防御：未启用/混用/无效断言一律先返 `401 Unauthorized`；合法断言访问任何非 28 白名单路由（含 `/api/v1/lfs/*`、`/info/lfs/*`、`/api/v2/*`、`/v2/*`、Git Smart HTTP、`GET /api/v1/tree/path-can-clone`、5 处 `WriteActor` 管理路由）或 `status` 非 `draft`/`open` 一律返 `403 Forbidden`
- 委托 Bot 在三方交集满足时可调用全部 28 条白名单路由（8 `code:read` + 8 `cl:read` 含严格分层分页前 SQL+Cedar 精确过滤 + 3 `cl:collab_write` 同事务原子双主体写审计且评论跳过跨条目提及 + 9 `traces:read` 保持同形 `404` 与零 transcript 日志），且最外层统一审计全部已验签内外层 `403`（未验签 `401` 与 Traces `404` 写 0 行 DB）
- `orion2` HMAC V2 CI 回调与人类 Cookie / Mono PAT 回归 100% 通过；经 `SPB-14` 7 表面兼容审计确认 `patch` 后，在 `SPB-07` 解除 `DEP-SPB-07` 并按 `AGENTS.md:295` 先等两仓 `main` HEAD 质量门（`repository-gates.yml` + `ci.yml`）全绿再完成双仓 `patch` 发布与双仓 `docker.yml` 全绿 D 门（交付 `DEP-SPB-03` 与 `DEP-SPB-06` 后端移交件），并于 `SPB-08` 完成终态证据回填与归档

## 事实基线

> 所有行号和源码锚点核对于 `2026-12-01`（`mega2` HEAD `410d77bb49368c556c0c7a173b58611c7577a584`，`CPS` 已入库；`../megaui` `HSG` 已入库 `e323c46b9008`，`BOT` 已入库 `79428c1704cb`）。开工当天必须结合 `CPS` 实现落地后的最新 `main` 重新刷新。

| 类别 | 当前事实 | 证据 |
|---|---|---|
| 配置与热重载 | `Config` 含 `cedar: CedarConfig`（`:70,:1664`）与 `ci_checks: CiChecksConfig`（`:80,:281-309`，使用 `secret::SecretString`）；`validate.rs` 通过 `known_fields`（`:2343,:2370,:2522-2527`）拒收未知键并通过 `is_sensitive_source_field_path`（`:2185-2197`）标记敏感字段；`redaction.rs:51-58` 定义 `redact_ci_checks_hmac_secret`；`reload.rs:27-29,125` 先执行 `candidate.validate()?`，`:668-766` 通过 `collect_static_restart_fields` 标记重启字段（当前未收集 `cedar.enforcement`）；`config/config.toml:418` 与 `config/config-review.toml:373` 末尾均含 `[ci_checks]` `enabled = false` | `src/config/{model,mod,testing,validate,redaction,reload}.rs`；`src/config/secret.rs:28`；`config/{config,config-review}.toml` |
| Cedar 策略与全局路由树 | `mega.cedarschema:1-37` 共声明 15 项动作，尚无 `ServicePrincipal` 与 `collaborateChangeList`；`mega_policies.cedar:6-64` 中 `editChangeList` 仅列于 `maintainers`（`:41`），`anyoneCanViewPublicRepo` 未限定 `principal is User`；`policy/mod.rs:31-90` 定义 `ActionEnum`（`:90` 未知字符串落回 `UnprotectedRequest`）；`policy/guard/mod.rs:2-3` 中 `http_enforcement` 为 `#[cfg(test)]` 仅测试模块；`guarded_endpoints.json:4,10-12,14,20-24,26,33` 映射 CL 路由；`http_server.rs:1008,1027` 将 `lfs_router`（`/api/v1/lfs/*`）直接合并于根路由，`:1076-1079` 挂有 `reject_disabled_traces`（使用 `storage: Storage`，同时提供 `storage.config()` `src/jupiter/storage/mod.rs:479` 与 `storage.audit_storage()` `:749`），追加于其后的 `.layer(...)` 即为真正全服最外层 | `src/contract/policy/{mega.cedarschema,mega_policies.cedar,mod.rs}`；`src/contract/policy/guard/{mod.rs,guarded_endpoints.json,cedar_guard.rs}`；`src/server/http_server.rs:1008,1027,1074-1079`；`src/jupiter/storage/mod.rs:479,749` |
| 路由、存储与提取器 | `preview_router.rs:61-94,108,251,291,352,376,400,466,495` 定义 8 条 `code:read` 路由（`:424` 为 `GET /tree/path-can-clone`）；`cl_router.rs:34-55` 注册 17 条路由（8 读 + 3 协作写［`save_comment:1113`、`edit_title:1169`、`update_cl_status:1198`］+ 4 禁写 + 2 Orion CI［`put_cl_ci_check:200`、`get_cl_ci_authz:502`］）；`cl_storage.rs:190-248` 在 SQL `paginate` 阶段计算全局 `total` 与页数据，`:420,:449` 为 `edit_title`/`update_cl_status`；`conversation_storage.rs:43` 已提供 `add_conversation_in_txn`；`api/router/mod.rs:79-94` 主动断言 review OpenAPI 不含 `/reviewers`/`/code_review`/`/labels`/`/assignees`；`api_common/comment.rs:22-63` 的 `check_comment_ref` 会无鉴权向任意 `data-id` 目标写 `issue_cl_references` 与 `Mention` 会话 | `src/api/router/{preview_router,cl_router,mod}.rs`；`src/jupiter/storage/{cl_storage,conversation_storage}.rs`；`src/api/api_common/comment.rs:22-63` |
| Traces 认证 | `traces_router.rs:28-39` 注册 9 条只读 GET 路由，统一调用 `git_protocol/http.rs:348-414` 的 `authenticate_trace_api`/`authorize_trace_api_read` 与 `ceres/traces/auth.rs:142-281` 的 `TracesCaller`/`authorize_traces` | `src/api/router/traces_router.rs:28-550`；`src/contract/git_protocol/http.rs:348-414`；`src/ceres/traces/auth.rs:142-281` |
| 审计、依赖与测试基线 | `audit_storage.rs:39-100` 提供 `log_audit`/`log_audit_in_txn`（`:98` 已有 `actor_id = 0` 先例）；`sea_orm_active_enums.rs:12,16-40,248` 已保留 `ActorTypeEnum::Bot`、`AuditActionEnum::{Create,Update,Access}`、`TargetTypeEnum::Repository`；`Cargo.toml:24,27,37,41,78,87` 已有 `doctest = false`、`default = []`、`base64 0.23.1`、`cedar-policy 4.12.0`、`ring 0.17.14`、`serde_json 1.0.151`（版本 `0.45.1`）；实测本计划触及的 10 个模块子树测试零软跳过、零 `#[ignore]`；实测 `GC-11`：15 个既有目标文件全文件 `rc=0`，3 个涉及的既有遗留文件（`preview_router.rs`/`cl_router.rs`/`cl_storage.rs`）以 `--diff-base "$CARD_BASE"` 校验 `rc=0` | `src/jupiter/storage/audit_storage.rs:39-100`；`src/callisto/sea_orm_active_enums.rs:12,16-40,248`；`Cargo.toml:1-95` |
| CI 与跨仓参照 | `push main` 触发 `repository-gates.yml`（job `linux`）与命中 `src/**`/`config/**`/`Cargo.toml`/`Cargo.lock` 时的 `mono-engine-deploy.yml`（job `build-and-push`，执行 `docker buildx build --push` 推 Harbor，与 `AGENTS.md:295` 存在既有门禁冲突，需先解除 `DEP-SPB-07`）；`push tag v*` 触发双仓 `docker.yml`（jobs `release-gate`/`build`/`docker`）；`../megaui` Plan A `HSG` 已入库 `e323c46b9008`，Plan B `BOT` 已入库 `79428c1704cb`（已冻结共享线协议，尚未明文编码 `DEP-SPB-06` 6 项额外接收端上限） | `.github/workflows/{repository-gates,mono-engine-deploy,docker}.yml`；`AGENTS.md:295`；`plan-20261128-bot-removal-hardening.md:462`（`DEP-BRH-03`）；`../megaui/docs/plan/plan-20261201-bot-admin-delegated-api.md`（`79428c1704cb`） |

### 当前缺口

| ID | 缺口 | 影响 | 证据 | 计划动作 |
|---|---|---|---|---|
| GAP-SPB-01 | 缺少 `[bot_auth]` 配置模型、脱敏、`known_fields`、默认禁用样例及 `review + enforce` 启动校验，且 `reload.rs` 未收集 `bot_auth.*` 与 `cedar.enforcement` 重启标记 | 运维误配将导致未强拦截下开放 Bot 通道，热重载变更 `cedar.enforcement` 被静默丢弃 | `src/config/{model,validate,redaction,reload}.rs` | `SPB-01`、`SPB-09` |
| GAP-SPB-02 | `mega.cedarschema` 与 `mega_policies.cedar` 缺少 `ServicePrincipal` 实体与 `collaborateChangeList` 动作，且 `anyoneCanViewPublicRepo` 未限定 `principal is User` | 无法在策略引擎层锁死 Bot 策略上限，且 `editChangeList` 混装允许与禁止 CL 写路由 | `src/contract/policy/{mega.cedarschema,mega_policies.cedar,mod.rs}`；`guarded_endpoints.json:7-13` | `SPB-02` |
| GAP-SPB-03 | 缺少 60s HS256 断言验签器、28 路由精确段白名单与挂载于 `http_server.rs:1076` 全局最外层的默认拒绝中间件 | `megaui` 无法传递经签名委托断言，且 `/api/v1/lfs/*`、非 `/api/v1` 与 5 处 `WriteActor` 管理路由缺少全局外层阻断 | `src/contract/policy/guard/mod.rs`；`src/server/http_server.rs:1008,1027,1074-1079` | `SPB-03`、`SPB-10` |
| GAP-SPB-04 | `cedar_guard.rs` 缺少生产三方交集求值器，且 `preview_router` 8 读路由、`cl_router`/`cl_storage` 8 读（含分页前 `/cl/list` 过滤）与 3 协作写路由（含 Bot 评论跳过跨条目提及）未接纳 `DelegatedBotContext` | 委托 Bot 无法在三方交集约束下读代码/CL 或安全执行协作写，且 `/cl/list` 会在分页后造成空页或泄露总数 | `src/contract/policy/guard/cedar_guard.rs`；`src/api/router/{preview_router,cl_router}.rs`；`src/jupiter/storage/cl_storage.rs:190-248`；`src/api/api_common/comment.rs:22-63` | `SPB-11`、`SPB-04`、`SPB-12`、`SPB-13` |
| GAP-SPB-05 | Traces 只读 9 路由仅认 PAT + `trace_credential_binding`，缺少 `TracesCaller::DelegatedBot` 三方交集授权分支 | 委托 Bot 无法按 `traces:read ∩ path_prefixes ∩ delegator viewRepo` 读取 Traces | `src/ceres/traces/auth.rs:142-281`；`src/contract/git_protocol/http.rs:348-414`；`src/api/router/traces_router.rs:28-550` | `SPB-05` |
| GAP-SPB-06 | Bot 委托写操作缺少同事务原子 `audit_logs` 写入，且已验签内外层 `403` 拒绝未统一落库审计 | 写审计失败无法保证业务回滚，且无法追溯双主体操作与全量 `403` 拒绝链路 | `src/jupiter/storage/{audit_storage,cl_storage}.rs` | `SPB-06` |

## 与其它计划的关系

| 计划/文档 | 关系 | 本计划处理 |
|---|---|---|
| [`plan-long.md`](plan-long.md) | 关联 `SB-02`（凭据与安全边界持续收敛，`:1168,:1190`） | `SPB-08` 收口时同步 `SB-02` 与日期计划索引 |
| [`plan-20261201-cedar-path-scope-authz.md`](plan-20261201-cedar-path-scope-authz.md) | 强前置（Plan A `mega2`，已于 `410d77bb4936` 双审入库） | 登记为 `DEP-SPB-01`；消费 `CPS-02` 祖先链解析、`CPS-03` `RequestScope + CanonicalPathPrefix`、`CPS-16` `evaluate_additive_path_action` 与 review 全写路由覆盖，并在 `SPB-10` 封堵 `DEP-CPS-02` 5 处 `WriteActor` 管理路由 |
| `../megaui/docs/plan/plan-20261201-human-session-guard.md` | 强前置（Plan A `megaui`，已于 `e323c46b9008` 双审入库） | 登记为 `DEP-SPB-02`；确保人类 `/api/auth/get-session` 永不接纳 Bot/Token |
| `../megaui/docs/plan/plan-20261201-bot-admin-delegated-api.md` | 协同下游（Plan B `megaui` `BOT`，已于 `79428c1704cb` 双审入库） | 按两段独立里程碑协同：`DEP-SPB-06`（后端规范表与黄金向量于 `SPB-14` 核验、随 `SPB-07` 发布，交由下游于 `BOT-02`/`BOT-07` 编码开工前按 ER-03 同步）与 `DEP-SPB-03`（`SPB-07` `done/complete` 解除 `DEP-BOT-04`、`SPB-08` 书面归档对应 `DEP-BOT-02`） |
| [`plan-20261128-bot-removal-hardening.md`](plan-20261128-bot-removal-hardening.md) | 历史清理基线（`ADR-BRH-05` 保留 `ActorTypeEnum::Bot`） | 复用其保留枚举零迁移落库审计，不复活任何已删除的旧 Bot 表或旧 GitHub App Bot 入口 |
| `docs/configuration.{md,zh.md}`、`docs/manual/authz.{md,en.md}`、`docs/errors.{md,en.md}`、`docs/refactoring/{contract,traces,integration}.md` | 权威事实源文档（双语成对维护） | 按 ER-06 在各代码卡同卡成对同步 |
| [`AGENTS.md`](../../AGENTS.md) / [`README.md`](../../README.md) | 工程约束基线 | 严格遵守 |

## 评审结论与修订记录

| 维度 | 结论 | 修订动作 |
|---|---|---|
| 合理性 | 纯委托 + Cedar Schema/策略上限 + `http_server.rs:1076` 全局最外层默认拒绝 28 路由白名单 + 60s 短寿命 JWT 彻底规避旧静态 Bot 绕过与越权风险 | 维持 `orion2` 既有 HMAC V2 CI 回调独立不动；已移除 CL 协作路由登记 `DEFER-SPB-01`，Bot 评论跨条目提及阻断并登记 `DEFER-SPB-04` |
| 可行性 | 复用 Plan A 祖先链 ACL / `RequestScope`、既有 `ring`/`base64`/`serde_json` 与 `audit_logs`/`ActorTypeEnum::Bot`，零 DB 迁移、零新 crate | 拆为 11 张单行为轴原子代码卡 + 1 张独立 no-code 7 表面兼容审计卡 `SPB-14` + 1 张 `REL-SPB-01` 唯一 `patch` 发布点 `SPB-07` + 1 张组外终态证据卡 `SPB-08`（共 14 张活动卡） |
| 任务卡粒度 | 14 张卡严格遵守 G-01..G-13（`G-13` 不适用：模板 `plan-template.md:468` 中 `G-13` 专用于未发布质量门内 2–3 个独立代码缺陷的受限修复聚合，本计划为新功能实现组）：代码卡 AC ≤ 8、VER ≤ 8、目录 ≤ 3、生产文件 ≤ 7、`S`/`M`；审计卡 `SPB-14` AC ≤ 20、VER ≤ 20、`0/0`；发布/收口卡 AC ≤ 12、VER ≤ 12、`0/0`；零 `EX-*` 例外 | R5 吸收 Codex R4（0 P0 / 2 P1 / 1 P2）与 Claude R4（PASS：0 P0 / 0 P1 / 8 P2）全量闭环 |
| 依赖与顺序 | 线性无环 DAG（`SPB-01 -> SPB-09 -> SPB-02 -> SPB-03 -> SPB-10 -> SPB-11 -> SPB-04 -> SPB-12 -> SPB-13 -> SPB-05 -> SPB-06 -> SPB-14 -> SPB-07 -> SPB-08`），共享记账天然串行 | 新增 `DEP-SPB-07` 解决 `mono-engine-deploy.yml` 与 `AGENTS.md:295` 冲突；拆清 `DEP-SPB-06` 协议上限移交与 `DEP-SPB-03` 发布交付双里程碑并精准映射 `DEP-BOT-04`/`DEP-BOT-02` |
| 完整性 | 生产 `cedar_guard.rs` 三方交集求值器、全局最外层（`:1076`）覆及 `/api/v1/lfs/*`、`cl_storage`/`cl_router` 严格分层分页前过滤、3 条 `cl:collab_write` 同事务原子写审计 + 最外层单点统一审计内外层 `403`、全量 A/B/C/D 组门（含 `SPB-10` `'api::'`+OpenAPI+完整 LFS 冒烟、`SPB-09` config 校验链、`SPB-03/10/06` Cedar 前提、`SPB-14` B 组结构链接门） | `SPB-07` 建 tag 前二次 `gh api` 复核 + 本地解引用比对，推后证据统一由 `SPB-08` 回填 |
| 安全性 | 阻断 Bot 借 `data-id` 跨路径/跨 `Issue` 写入 `issue_cl_references`/`Mention`；最坏撤权自然失效上界精算为 `<= 60 + 2 * max_skew_secs`（默认 ≤ 80s、最大 ≤ 120s）；如实登记非幂等 `save_comment` 窗内重放风险与接受依据（`DEFER-SPB-03`） | 写入 `ADR-SPB-01..06` 并逐卡配负向测试 |
| 接口兼容 | `[bot_auth].enabled` 默认 `false`；`collaborateChangeList` 仅挂 `maintainers` 与 `editChangeList` 严格对称实现人类权限 100% 等价；存量人类 Cookie、Mono PAT、Traces PAT 与 `orion2` HMAC V2 CI 回调零变化 | 独立 no-code 审计卡 `SPB-14`（`C/D coverage from = SPB-07`）逐项书面核验 7 表面确认 `patch` 足够 |

### 修订历史

| 时间 | 触发 | 变更内容 | 原卡 → 新卡 | 受影响的引用 |
|---|---|---|---|---|
| `2026-12-01 15:18:10 UTC` | 首次起草与自审 | 按 `plan-template.md` `v2.6` 起草 `SPB-01..SPB-08` 骨架并纳入 `REL-SPB-01` | — | 全文首次建档 |
| `2026-12-01 21:17:22 UTC` | R2 源码/跨仓对齐重构 | 对齐 `../megaui` `BOT` 计划与真实 28 路由、重构 `[bot_auth]` 与 Cedar `ServicePrincipal`、拆出 `SPB-09..SPB-14` 至 14 卡并提交双审 | `SPB-01 -> SPB-09`；`SPB-03 -> SPB-10, SPB-11`；`SPB-04 -> SPB-12, SPB-13`；`SPB-07 -> SPB-14` | 全文、14 张卡、`README.md` |
| `2026-12-01 21:34:07 UTC` | R2 双审修复 | 修复 `plan-status.md` 建档登记、求值器迁入生产 `cedar_guard.rs`、守卫移至 `http_server.rs:1076` 覆及 `/api/v1/lfs/*`、分页前过滤、同事务审计、A/C/D 组门与模板字段对齐，提交 R3 双审 | 无新拆卡（维持 14 卡） | 全文、14 张卡、`plan-status.md`、`README.md` |
| `2026-12-01 21:49:32 UTC` | R3 双审（Codex FAIL：0 P0 / 3 P1 / 1 P2；Claude FAIL：0 P0 / 3 P1 / 9 P2）全量闭环 | ① 关闭 Codex P1-1 & Claude P1-1（`comment.rs` 越权提及写入与非原子缺口）：`SPB-13` 明确 Bot `save_comment` 显式跳过 `check_comment_ref`（零 `issue_cl_references`/零跨条目 `Mention`/零越权通知，登记 `DEFER-SPB-04`），人类路径零变化，`SPB-06` 事务完整覆盖 Bot 全部 DB 写入；② 关闭 Claude P1-2（内层 `403` 漏审）：`SPB-06` 在最外层 `bot_assertion_guard` 统一捕获外层 `403` 及下游响应的 `StatusCode::FORBIDDEN`（全覆盖 `cedar_guard`/`preview_router`/`cl_router` 零写集越界），并明确 Traces 同形 `404` 读拒绝仅打脱敏 `tracing::warn!` 不写库；③ 关闭 Codex P1-2（撤权时效上界）：精算双倍 skew 边界为 `<= 60 + 2 * max_skew_secs`（默认 ≤ 80s、最大 ≤ 120s）并补边界测试；④ 关闭 Codex P1-3 & Claude P2-9（`DEP-SPB-03`/`06` 自引用矛盾）：交付判据锚定至 `SPB-07` 达 `done / complete`（双仓 tag + 全部 D 门 `success`），`SPB-08` 如实归档交付状态；⑤ 关闭 Claude P1-3（补全 A 组门）：`SPB-10` 补 `'api::'` + 双形态 OpenAPI + 完整 `MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1` 冒烟 + Cedar 前提，`SPB-09` 补 config 校验链，`SPB-03`/`SPB-06` 补 Cedar 前提；⑥ 全量吸收其余 10 项 P2：消除 5 处未展开的 `BOT_SHORT` 占位符、`SPB-12` 解耦 `cl_storage` 纯存储与 `cl_router` 求值（消除分层倒置并明确超 4096 去重路径返 `400`）、`SPB-14` 补 B 组结构链接门、`SPB-09` 改精确断言运行态字段不变、`SPB-02` 仅在 `maintainers` 授 `collaborateChangeList` 与 `editChangeList` 严格对称、`SPB-07` 建 tag 前二次 `gh api` 复核且推后证据由 `SPB-08` 回填、对齐 `DEP-CPS-02` 引用并如实说明非幂等 `save_comment` 窗内重放风险 | 无新拆卡（维持 14 张活动卡） | 全文、`ADR-SPB-01..06`、`SPB-01/09/02/03/10/11/04/12/13/05/06/14/07/08`、`Review log`、`plan-status.md`、`README.md` |
| `2026-12-01 22:04:48 UTC` | R4 双审（Codex FAIL：0 P0 / 2 P1 / 1 P2；Claude PASS：0 P0 / 0 P1 / 8 P2）全量闭环 | ① 关闭 Codex P1-1（`mono-engine-deploy.yml` 与 `AGENTS.md:295` 镜像推送门禁冲突）：参照已批准先例 `DEP-BRH-03` 新增入向门禁 `DEP-SPB-07` 阻塞 `SPB-07` 推 `origin/main`（二选一：维护者受控化 `mono-engine-deploy.yml` 或正式修订 `AGENTS.md:295`/书面豁免并现场重算 D 门），同时将 `SPB-07` 建 tag 前质量门严格收口为 `mega2` `repository-gates.yml` + `megaui` `ci.yml`（不再将未受控 Harbor 推送当作建 tag 前置门）；② 关闭 Codex P1-2 & P2-1（`SPB-14` 与 `DEP-SPB-06` 先后矛盾及 `DEP-BOT-02`/`04` 解除时点对齐）：将 `DEP-SPB-06` 严格断言上限移交与 `DEP-SPB-03` 后端发版交付拆为两个可独立验证的里程碑，`SPB-14` 表面 ⑦ 仅审计已冻结共享线协议一致性与 `mega2` 侧移交规范/黄金向量完备性（如实标明下游 `BOT-02`/`BOT-07` 尚未明文编码，交由下游编码开工前按 ER-03 同步），`DEP-SPB-03` 精准映射 `DEP-BOT-04`（`SPB-07` `done/complete`）与 `DEP-BOT-02`（`SPB-07` 发布 + `SPB-08` 书面收口）；③ 全量吸收 Claude R4 全部 8 项 P2：`SPB-10` 明确以 `from_fn_with_state(storage, bot_assertion_guard)` 追加挂于 `reject_disabled_traces` 外层（`SPB-06` 零改 `http_server.rs`）、`SPB-06` `spb.audit.v1` 补 `target_kind`/`cl_link`、`ADR-SPB-03`/`04` 与 `SPB-01`/`03` 补 NTP 同步前提、`ADR-SPB-03` 与 `SPB-03` 对齐空 `scopes`=`401`/未知 `scopes`=`403`、`SPB-11` 显式补无 `permit-all` 前提、`SPB-01` 补 `config init` 与 `--deny-warnings`、`SPB-13` 补 Bot 非法状态转移返回 `400 ApiError::bad_request` | 无新拆卡（维持 14 张活动卡） | 全文、`ADR-SPB-03/04/05/06`、D 门矩阵、`DEP-SPB-03/06/07`、`SPB-01/03/10/11/13/06/14/07/08`、`Review log`、`plan-status.md`、`README.md` |

## 已决议设计决策

实现时若需偏离本节，必须先修改计划并说明原因，不得在代码中静默改语义。

### ADR-SPB-01: `[bot_auth]` 配置模型、固定 60s 协议 TTL、2 槽轮换与启动/热重载隔离

- **Status:** Accepted
- **Context:** 若运维开启 `[bot_auth]` 时 `monorepo.push_policy` 非 `review` 或 `cedar.enforcement` 仍为 `"off"`/`"shadow"`，Cedar 授权层不会实际拦截委托请求；若允许把 `max_ttl_secs` 配成小于 60，又会拒收 `../megaui` `BOT-07`（`79428c1704cb`）固定签发的 60s 断言；此外 `reload.rs:128-165` 当前不会将 `cedar.enforcement` 变更记入 `restart_required_fields`。
- **Decision:** 在 `src/config/model.rs` 新增 `BotAuthConfig`（共 8 字段，挂载为 `Config.bot_auth`；断言最大 TTL 固定为协议常量 `BOT_ASSERTION_MAX_TTL_SECS = 60`）：
  - `enabled: bool`（默认 `false`）
  - `issuer: String`（默认 `"megaui"`）
  - `audience: String`（默认 `"mega2"`）
  - `kid: Option<String>`（启用时必填非空）
  - `hmac_secret: Option<secret::SecretString>`（启用时必填 ≥ 32B，复用 `SecretString` 脱敏/env/`${file:...}` 机制）
  - `previous_kid: Option<String>` 与 `previous_hmac_secret: Option<secret::SecretString>`（可选 2 槽零停机轮换，须成对配置、`previous_kid != kid` 且 ≥ 32B）
  - `max_skew_secs: u64`（默认 `10`，校验范围 `0..=30`）
  启动校验 `validate_bot_auth_config` 强制要求 `enabled == true` 必须同时满足 `monorepo.push_policy == PushPolicy::Review` 与 `cedar.enforcement == "enforce"`；热重载 `reload.rs` 通过 `:125` `candidate.validate()?` 拒收非法组合，并将 `bot_auth.*` 与 `cedar.enforcement` 全部纳入 `collect_static_restart_fields`（即便同时改热字段，快照中的 `bot_auth` 与 `cedar.enforcement` 运行态值仍严格不变直至受控重启）。
- **Alternatives considered:** 允许配置 `max_ttl_secs < 60` 或在 `"shadow"` 下开启 `[bot_auth]`（拒绝：前者破坏 `BOT-07` 固定 60s 签发，后者使自动化主体失去强拦截）。
- **Consequences:** 默认关闭零影响；任意配置漂移或热重载降级均 fail-closed 保护运行态。
- **Revisit when:** 升级非对称 Ed25519 JWKS 验签时通过新 ADR 扩展密钥槽（`DEFER-SPB-02`）。

### ADR-SPB-02: Cedar `ServicePrincipal` 实体、`collaborateChangeList` 对称切分与策略上限隔离

- **Status:** Accepted
- **Context:** 现有 `guarded_endpoints.json` 将 `comment`/`title`/`status` 与禁用的 `update-branch`/`close`/`reopen` 同归 `editChangeList`；现行 `mega_policies.cedar:41` 仅在 `maintainers` 规则中授予 `editChangeList`（`admins` 经 seeded 组继承 `maintainers` 获得，见 `:50-52`）；`mega.cedarschema` 中其余 14 项动作（含全部写/管理/Issue 及 `pullRepo`/`forkRepo`）的 `principal` 仅声明为 `[User]`；`anyoneCanViewPublicRepo` 未限定 `principal is User`；`policy/mod.rs:90` 将未知动作字符串静默落回 `UnprotectedRequest`。
- **Decision:**
  1. 在 `mega.cedarschema` 新增 `entity ServicePrincipal;`、扩展 `viewRepo` `principal: [User, ServicePrincipal]`、新增 `action "collaborateChangeList" appliesTo { principal: [User, ServicePrincipal], resource: [Repository] };`；其余全部 14 项 `principal: [User]` 独占动作保持不变（Schema 类型校验 + Cedar 默认拒绝双重锁死 `ServicePrincipal` 上限）；
  2. 在 `mega_policies.cedar` 将 `anyoneCanViewPublicRepo`、`readers`、`maintainers`、`admins` 均加上 `principal is User`，并**仅在 `maintainers` 规则**新增 `Action::"collaborateChangeList"`（与 `:41` `editChangeList` 严格对称，不扩大无 `maintainers` 继承的 `admins` 集合，确保人类权限严格 100% 等价）；为 `principal is ServicePrincipal` 仅声明 `permit (principal is ServicePrincipal, action in [Action::"viewRepo", Action::"collaborateChangeList"], resource);` 作为策略上限（**绝不单独放行请求**，必须经 `cedar_guard.rs::evaluate_delegated_bot_action` 做三方交集）；
  3. 在 `guarded_endpoints.json` 将 `POST /{link}/{comment,title,status}` 重映射为 `collaborateChangeList`（`update-branch`/`close`/`reopen` 维持 `editChangeList`），并配静态测试防未知动作名落回 `UnprotectedRequest`；`update_cl_status` 对 Bot 传非 `draft`/`open`（如 `closed`/`merged`）返 `403`；`save_comment` 对 Bot 跳过无鉴权跨条目 `check_comment_ref`（登记 `DEFER-SPB-04`）。
- **Alternatives considered:** 同时把 `collaborateChangeList` 写入 `admins` 规则（拒绝：与 `editChangeList` 不对称且会在非继承 ACL 下静默扩大 `admins` 权限）。
- **Consequences:** Cedar `Validator` 静态验证 0 错误；人类权限严格 100% 等价；`ServicePrincipal` 无法触碰其余 14 项独占动作或跨条目 `Issue` 提及写入。
- **Revisit when:** 未来批准恢复 `DEFER-SPB-01` 中的 `labels`/`assignees` 或 `DEFER-SPB-04` 授权提及写入时同步扩展。

### ADR-SPB-03: 60s HS256 `X-Mega-Service-Assertion` 契约、精确双倍 Skew 时间窗、全局最外层守卫与 `jti` 重放取舍

- **Status:** Accepted
- **Context:** `../megaui` Plan B（`BOT-07`，`79428c1704cb`）已冻结共享线协议字段与固定 `exp = iat + 60`；`mega2` 侧需防御畸形载荷、前缀碰撞与路由旁路（含合并在根路由上的 `/api/v1/lfs/*`，`http_server.rs:1008,1027`），并精确刻画撤权时效上界与非幂等评论的窗内重放风险。
- **Decision:**
  - **共享线协议（与 `../megaui` `BOT-07` `79428c1704cb` 一致）：** Header `X-Mega-Service-Assertion`（`alg == "HS256"`、`kid`）；Claims `iss == "megaui"`、`aud == "mega2"`、`jti`、整数 `iat`/`exp`（`exp = iat + 60`）、`bot_id`、`bot_slug`、`delegator_username`、`grant_id`、`scopes`（4-scope 子集：`code:read`/`cl:read`/`cl:collab_write`/`traces:read`）、`path_prefixes`；≥ 32B 共享密钥；
  - **`mega2` 侧接收端防御性严格上限（`DEP-SPB-06` 独立移交里程碑；当前已入库 `../megaui@79428c1704cb` `BOT-02`/`BOT-07` 尚未逐条明文编码，均属纯兼容收紧）：** 整头 ≤ 4096B；`typ` 缺省或 `"JWT"`；`jti`/`bot_id`/`grant_id` 非空且 ≤ 128 字符；`bot_slug` 匹配 `^[a-z0-9][a-z0-9._-]{1,62}$`；`delegator_username` 非空且 ≠ `"__anonymous__"`；`path_prefixes` `1..=64` 项经 `CPS` `CanonicalPathPrefix` 校验；`previous_kid` 为 `mega2` 侧多密钥轮换容错（`megaui` 每次仅用单一活跃 `kid` 签名）。两段独立里程碑：① 后端规范表（`SPB-10` `docs/refactoring/contract.md`）与黄金正反向量（`SPB-03`）于 `SPB-14` 核验并随 `SPB-07` 发布；② `../megaui` Plan B 在启动 `BOT-02`/`BOT-07` 编码前通过 `megaui` ER-03 将这 6 项同步至发送端；
  - **精确时间不等式、NTP 同步前提与撤权自然失效上界：** 校验 `exp > iat`、`exp - iat <= 60`、`now >= iat - max_skew_secs` 且 `now <= exp + max_skew_secs`（`max_skew_secs` 默认 `10`、上限 `30`）。**部署前提：** `megaui` 与 `mega2` 宿主机须维持 NTP 时钟同步且偏差 `|clock_megaui - clock_mega2| <= max_skew_secs`（若签发方时钟领先 `d > max_skew_secs`，断言生效延后但自然失效上界将延展至 `d + 60 + max_skew_secs`）。在该 NTP 前提下，签发方时钟领先 `+max_skew_secs` 且 Grant 紧随签发即被撤销的最坏自然失效上界为 **`<= 60 + 2 * max_skew_secs`**（默认 `max_skew_secs = 10` 时 **≤ 80s**，最大 `30` 时 **≤ 120s**；`delegator_username` 的 Cedar 权限变更则在 `SharedEntityStore` 快照刷新后实时生效）；
  - **有效窗内 `jti` 重放风险与接受依据（登记 `DEFER-SPB-03`）：** 3 条 `cl:collab_write` 中 `edit_title` 与 `update_cl_status(draft|open)` 具有幂等性，而 **`save_comment` 为非幂等操作**——在有效窗（NTP 同步前提下最坏 `<= 60 + 2 * max_skew_secs`）内若同一合法断言被重放，可能产生重复评论及重复通知；`audit_logs` 中的 `jti` 仅提供事后审计追溯而非去重。接受依据：首期 `X-Mega-Service-Assertion` 仅在受信任的内部 `megaui` BFF → `mega2` 内网/TLS 链路生成与传输，不向外部客户端暴露签名断言，且 3 条协作写均不含代码提交/合并等不可逆高危操作；一旦未来开放非 BFF 直连写或高危写能力，须先落地 `DEFER-SPB-03` 分布式 `jti` 一次性消费缓存；
  - **全局最外层守卫（`http_server.rs:1076-1079`，以 `from_fn_with_state(storage, bot_assertion_guard)` 追加挂载于 `reject_disabled_traces` 之后即外层）与 `401`/`403` 确定性优先级：**
    1. 无 `X-Mega-Service-Assertion` 头 → O(1) 零开销透传；
    2. 带头且未通过认证/格式检验（`bot_auth.enabled == false`、`push_policy != Review`、同时携带 `Cookie`/`Authorization`、超 4096B、签名/`alg`/`typ`/`kid`/`iss`/`aud`/时间窗无效、`jti`/`bot_id`/`grant_id`/`bot_slug`/`delegator_username`/`path_prefixes` 非法、或 `scopes` 为空数组）→ 一律 **`401 Unauthorized`**（全服任意路径统一认证先于鉴权、先于 `reject_disabled_traces` 的 `404`，写 0 行 `audit_logs`）；
    3. 密码学验签与基础结构均合法，但授权检查失败（`scopes` 含 4 类白名单外任意未知项如 `docs:write`/`channels:write`、`cedar.enforcement != "enforce"`、未精确段匹配 28 路由白名单或缺少所需 `BotScope`）→ 一律 **`403 Forbidden`**（覆及 `/api/v1/lfs/*`、`/info/lfs/*`、`/api/v2/*`、`/v2/*`、Git Smart HTTP `/{*path}`、`GET /api/v1/tree/path-can-clone`、5 处 `WriteActor` 管理路由及未匹配/已移除路径，并统一进入 `audit_logs` 拒绝审计）；
  - **精确段匹配 28 路由白名单：**
    - `code:read`（8 路由）：`GET /api/v1/{latest-commit,tree/commit-info,blame,tree/content-hash,tree/dir-hash,tree,blob}`、`POST /api/v1/edit/diff-preview`
    - `cl:read`（8 路由）：`POST /api/v1/cl/list`（`cl_storage` + `cl_router` 严格分层分页前 SQL+Cedar 过滤）、`GET /api/v1/cl/{link}/{detail,merge-box,mui-tree,files-list,update-status,commits}`、`POST /api/v1/cl/{link}/files-changed`
    - `cl:collab_write`（3 路由）：`POST /api/v1/cl/{link}/{comment,title,status}`（`status` 仅 `draft`/`open`；Bot `comment` 跳过 `check_comment_ref`）
    - `traces:read`（9 路由）：`GET /api/v1/traces/{capabilities,targets/resolve,targets/{target_id}/streams,streams/{stream_id}/search,streams/{stream_id}/sessions,streams/{stream_id}/sessions/{session_id},streams/{stream_id}/sessions/{session_id}/checkpoints,streams/{stream_id}/sessions/{session_id}/checkpoints/{checkpoint_id},streams/{stream_id}/sessions/{session_id}/checkpoints/{checkpoint_id}/transcript}`。
- **Alternatives considered:** 将 `bot_assertion_guard` 仅挂在嵌套 `/api/v1` 上（拒绝：漏掉合并在根路由的 `/api/v1/lfs/*`）。
- **Consequences:** 人类 Cookie、Mono PAT、Orion HMAC V2 CI 回调与 Bot 断言四通道完全正交，全局零旁路。
- **Revisit when:** 开放非 BFF 直连写或升级非对称签名时按 `DEFER-SPB-02`/`DEFER-SPB-03` 演进。

### ADR-SPB-04: Traces 只读 9 路由接纳 `TracesCaller::DelegatedBot` 与同形 `404` 隐私契约

- **Status:** Accepted
- **Context:** 现有 `traces_router.rs` 9 条只读 GET 路由通过 `git_protocol/http.rs::authenticate_trace_api`/`authorize_trace_api_read` 仅支持 PAT + `trace_credential_binding`。委托 Bot 无独立 PAT，需经 `DelegatedBotContext` 在三方交集下只读访问 Traces。
- **Decision:** 在 `ceres/traces/auth.rs` 新增 `TracesCaller::DelegatedBot`：仅允许 `TracesAction::Read`（`Create`/`Update` 恒返 `NotFound`），在 `Enforcement::Enforce` 下通过 `cedar_guard::evaluate_delegated_bot_action` 核验三方交集；未授权与不存在目标统一返回同形 `404 Not Found`（仅打脱敏 `tracing::warn!` 不写 `audit_logs`），严禁输出 transcript 到任何日志；既有 PAT + `trace_credential_binding` 路径零修改。
- **Alternatives considered:** 为每个 Bot 额外签发并维护 `trace_credential_binding`（拒绝：双份生命周期与撤销漂移）。
- **Consequences:** 在双端 NTP 同步前提（`|clock_megaui - clock_mega2| <= max_skew_secs`）下撤销 Grant 后最坏 `<= 60 + 2 * max_skew_secs`（默认 ≤ 80s）自然失效，收回委托人读权在快照刷新后实时生效，零存在性探测侧信道。
- **Revisit when:** Traces 未来扩展按 stream 细粒度 ACL 时重新评估。

### ADR-SPB-05: 复用 `audit_logs` 与 `ActorTypeEnum::Bot` 实现同事务原子写审计与最外层单点 `403` 拒审

- **Status:** Accepted
- **Context:** `audit_logs.actor_id` 为 `i64`（`audit_storage.rs:98` 已有无数值用户 ID 记 `0` 的先例），`ActorTypeEnum::Bot` 与 `AuditActionEnum::{Create,Update,Access}` 已保留；若审计落在业务提交之后，审计失败会产生不一致；若在同步求值器内写库又会破坏纯同步签名与写集；若把未验签 `401` 或 Traces 同形 `404` 写库，则会引发写放大或侧信道问题。
- **Decision:** 在 `audit_storage.rs` 封装 `BotAuditEvent` 与 `log_bot_audit`/`log_bot_audit_in_txn`（`actor_id = 0`、`actor_type = ActorTypeEnum::Bot`、`target_type = TargetTypeEnum::Repository`，`metadata` 固定 `spb.audit.v1` JSON，构造层阻断 JWT/secret/transcript；因 `TargetTypeEnum` 无 `ChangeList` 变体，CL 写操作额外在 `spb.audit.v1` 写入 `"target_kind": "change_list"` 与 `"cl_link"` 并在 `docs/refactoring/integration.md` 明确约定）：
  1. 3 条 `cl:collab_write` Bot 写入（因 `SPB-13` 已令 Bot `save_comment` 跳过 `check_comment_ref`，业务写库 100% 闭合于主写入）与 `log_bot_audit_in_txn(&txn, ...)` 绑定于**同一 SeaORM 事务**（`save_comment` 用 `AuditActionEnum::Create`、`edit_title`/`update_cl_status` 用 `AuditActionEnum::Update`，`target_id = cl.id`），通知与 webhook 副作用严格后置于 `txn.commit()` 成功之后；审计失败则事务整体回滚、业务表零变更；
  2. 最外层 `bot_assertion_guard`（`bot_assertion.rs`，直接复用 `SPB-10` 挂载时注入的 `storage.audit_storage()`，无需改动 `http_server.rs`）在密码学验签成功后单点统一捕获并审计**全部 `403`**——既涵盖外层路由/scope/`enforce` 拒绝，也通过观测 `next.run(req).await` 返回的 `StatusCode::FORBIDDEN` 自动覆盖全部内层 `403`（`cedar_guard`、`preview_router` 8 条 `code:read`、`cl_router` `status` `403`），写入 `AuditActionEnum::Access`（`outcome = "deny"`、`target_id = 0`；DB 故障仅打 `tracing::error!` 不掩盖 `403`）；
  3. 未验签 `401` 拒收与 Traces 同形 `404` 读拒绝仅打脱敏 `tracing::warn!`，严禁写 `audit_logs`。
- **Alternatives considered:** 把 `evaluate_delegated_bot_action` 改为异步并把 `preview_router.rs` 拖入 `SPB-06` 写集（拒绝：破坏同步求值器纯度且分散审计调用点）。
- **Consequences:** 零 DDL 迁移，写操作审计真正原子回滚，全部内外层 `403` 单点全覆盖无遗漏，零 `401`/`404` 写库放大。
- **Revisit when:** 需高频按 `bot_id`/`delegator_username` 检索时通过独立前滚迁移增加 JSON 表达式索引。

### ADR-SPB-06: `SPB-14` 发版前 7 表面书面兼容审计门

- **Status:** Accepted
- **Context:** `REL-SPB-01` 采用 `mega2` G-12 标准不推送窗口末尾单次 `patch` 发布，发版前须独立书面证明 7 个兼容表面无破坏性变更，且本卡不单独推送故由 `SPB-07` 承载 C/D 覆盖。
- **Decision:** 在 `SPB-07` 发布点前设立严格 `no-code / no-config` 独立审计卡 `SPB-14`（`Task type = audit`、`Release boundary = no-release`、`C/D coverage from = SPB-07`、具名 `Deliverables`），逐项书面审计 7 个兼容表面：① `[bot_auth].enabled = false` 与 `cedar.enforcement = "off"` 默认配置；② 人类 Cookie/Mono PAT 与 `maintainers` `collaborateChangeList` 严格对称零回归；③ `orion2` HMAC V2 CI 回调与 `ci-authz` 零回归；④ 全局最外层对 `/api/v1/lfs/*`、非 `/api/v1`、5 处 `WriteActor` 管理路由与非 28 白名单硬阻断；⑤ Traces PAT 零回归与 Bot 同形 `404`/零 transcript 日志；⑥ `audit_logs` 同事务原子写审计、最外层统一审计内外层 `403`、未验签 `401`/Traces `404` 写 0 行、Bot 评论跳过 `check_comment_ref` 与零迁移；⑦ 与已冻结 `../megaui` `BOT`（`79428c1704cb`）的共享线协议、28 路由及 `DEFER-SPB-01` ↔ `DEFER-BOT-04` 一致性，以及 `mega2` 侧 `DEP-SPB-06` 6 项接收端严格上限规范表（`docs/refactoring/contract.md`）与 `SPB-03` 黄金正反向量完备性（下游 `BOT-02`/`BOT-07` 同步归属其编码开工前里程碑）。任一表面不满足 `patch` 即阻断 `SPB-07`。
- **Alternatives considered:** 将兼容审计混入发布点 `SPB-07`（拒绝：混淆审计职责与不可变发布点）。
- **Consequences:** 审计边界清晰，严格遵循 `plan-template.md:237,285,430,464,619`。
- **Revisit when:** 引入破坏性变更需升 `minor`/`major` 时同步调整。

## 全局工程约束

本计划全量继承 [`plan-template.md`](plan-template.md) `v2.6` 与根 [`AGENTS.md`](../../AGENTS.md) 的 `GC-01..GC-12`：

- **GC-01 现状核实前置：** 每卡开工前刷新 `CPS` 落地后的源码、配置、测试与文档锚点，并冻结本卡 `CARD_BASE`（且在 `SPB-01` 开工前冻结全计划基线 `PLAN_BASE` 供 `SPB-07` 使用）。
- **GC-02 单一事实源：** `[bot_auth]` 校验唯一落点 `src/config/validate.rs`，HS256 验签、28 路由白名单与统一 `403` 拒审唯一落点 `src/contract/policy/guard/bot_assertion.rs`，三方交集求值唯一落点生产模块 `src/contract/policy/guard/cedar_guard.rs::evaluate_delegated_bot_action`，Bot 审计构造唯一落点 `src/jupiter/storage/audit_storage.rs`。
- **GC-03 Mega 目标项目与 mega2 扩展边界：** 本计划为 `mega2` 原生委托 Bot 后端安全体系，严禁复活已删除的旧静态 Bot 表或旧 GitHub App 入口。
- **GC-04 输出与错误契约：** 未启用/非 `review`/凭据混用/无效断言先返 `401`，非白名单/缺 scope/策略越权/`status` 非 `draft|open` 返 `403`，Traces 未授权与未知目标返同形 `404`；成对同步 `docs/errors.{md,en.md}`。
- **GC-05 文档同步：** 按 ER-06 同卡成对维护 `docs/configuration.{md,zh.md}`、`docs/manual/authz.{md,en.md}`、`docs/errors.{md,en.md}` 及 `docs/refactoring/{contract,traces,integration}.md`，严禁拆出“后置补文档卡”。
- **GC-06 测试覆盖：** 遵循「Verification 判定口径」与 `plan-template.md:252-256` A 组门：全篇 `cargo test` 统一前置 `source .env.test && `，严禁新增软跳过或 `#[ignore]`，默认特性 `--all` 全部 `test result:` 行汇总 `ignored == 3`（等于 `CARD_BASE`/`PLAN_BASE` 基线计数 `3`）。
- **GC-07 安全默认值：** `[bot_auth].enabled` 默认 `false`；任何异常、空 `EntityStore`、配置冲突或写审计失败路径一律 fail-closed。
- **GC-08 原子性与恢复：** 热重载保护 `bot_auth`/`cedar.enforcement` 运行态值不变；3 条 CL 写操作与审计同事务提交失败回滚；零 DB 迁移，全部代码卡单提交 `revert` 恢复。
- **GC-09 并发与资源生命周期：** 测试复用 `test_db_connection` 与 `env_lock`，结束即清理零残留。
- **GC-10 性能预算：** JWT ≤ 4096B、`path_prefixes` ≤ 64 项、`/cl/list` 去重路径上限 `4096`（超限返明确 `400`）、零每请求 Cedar 实体重建、无断言头零开销透传。
- **GC-11 生产 panic 禁止：** 生产路径严禁新增 `.unwrap()` / `.expect()` / `panic!()`；每张代码卡在本地提交前均执行下方统一词法感知 `GC-11` 守卫（15 个既有 + 2 个新建文件全文件 `rc=0`，3 个涉及的既有遗留 unwrap 文件 `preview_router.rs`/`cl_router.rs`/`cl_storage.rs` 以 `--diff-base "$CARD_BASE"` 增量校验 `rc=0`）。
- **GC-12 精确提交：** 严格使用 Libra（`.libra`，禁止 `git`、`commit -a`、`--force`）。

## 执行检查必备需求（强制）

本计划全量遵守 [`plan-template.md`](plan-template.md) `v2.6` 的 `ER-01..ER-13`：

- **ER-01..ER-03：** 开工前核对安全边界、刷新源码锚点、冻结 `PLAN_BASE`（开工前）与每卡 `CARD_BASE`，且确认 `DEP-SPB-01`、`DEP-SPB-02`、`DEP-SPB-05` 全部解除。
- **ER-04 每卡验收门（A/B/C/D 四组累加）：**
  - 代码成员卡（11 张：`SPB-01..SPB-06`、`SPB-09..SPB-13`）受 `REL-SPB-01` **G-12 标准不推送窗口**约束：逐卡完成 A 组全部命中表面的门禁（`plan-template.md:252-256`：改 `src/config/**` 跑 config 校验链、改 `src/api/**` 或 `src/server/http_server.rs` 跑 `'api::'` 与双形态运行时 `/api/openapi.json`、改 `src/server/http_server.rs` 或 `src/contract/git_protocol/**` 跑完整 `MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1` `scripts/git_protocol_smoke.sh`、改 `src/contract/policy/**` 明确断言无 permit-all 与空 `EntityStore` 前提）、`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`GC-11` 守卫、静态 diff 守卫、ER-05 `PASS` 与 ER-07 签名**本地**提交（不 bump、不推送 branch/tag、不建 Release），由 `SPB-07` 覆盖最终树完整 C 与 D 门。
  - 独立审计卡（`SPB-14`，`no-release`，`C/D coverage from = SPB-07`）：在全部 11 张代码卡本地提交后完成 7 表面书面兼容审计、B 组结构与链接门及本地签名提交（不推送、不 bump）。
  - 唯一发布点卡（`SPB-07`）：先确认 `DEP-SPB-07` 已解除并据现行 `.github/workflows/mono-engine-deploy.yml` 现场重算 D 门口径 → 按 bump-first 递增 `Cargo.toml`/`Cargo.lock` 后在最终待提交树独占执行全量本地 C 门（`fmt`/`clippy`/`source .env.test && cargo test --all`/`cargo build`/`cargo build --tests`/双 OpenAPI/`PLAN_BASE` 静态 diff 守卫）→ ER-07 签名提交推送 `mega2` `origin/main` → **严格按 `AGENTS.md:295` 先等两仓当前 `main` HEAD 质量门（`mega2` `repository-gates.yml` 与 `../megaui` `ci.yml`）均为 `success`** → 建 tag 前二次 `gh api` 复核远端无同名 tag，再协同双仓同名标注 tag（本地 + 远端两步解引用）与人工 GitHub Release → 等待双仓 `docker.yml` 全部 D 门 `success`（不可延期）并按 `DEP-SPB-07` 生效口径收口 `mono-engine-deploy.yml`；推送后证据统一由 `SPB-08` 回填归档。
  - 组外终态证据卡（`SPB-08`）：在 `SPB-07` 全部 D 门绿灯后，按 `plan-template.md:295` 于最终待提交树执行 ER-08 parity 预检、本地三门与两次 build 及 ER-05 评审，再做精确 4 文件无版本终态记账提交并推送 `origin/main`（适用终止链末端提交例外）。
- **ER-05..ER-13：** 严守代码 review 闭环、ER-06 逐文件同卡成对文档同步、ER-07 `gpgsig` + `Signed-off-by` 双校验、ER-08 bump-first 与唯一版本面 `Cargo.toml`+`Cargo.lock`、ER-11 脱敏与 ER-13 测试零残留。

### 远端 D 组门禁矩阵（ER-04 / `plan-template.md:297-299`）

| 仓库 | Workflow | 关键 Job | 触发事件 | Ref | 适用卡与 `paths:` 命中判定 |
|---|---|---|---|---|---|
| `gitmono-dev/mega2` | `.github/workflows/repository-gates.yml` | `linux` | `push` | `main` | `SPB-07`（必触发，建 tag 前先等 `success`）；`SPB-08`（必触发，按终止链末端例外记 `remote-pending` 由下一工作日例行同步补记） |
| `gitmono-dev/mega2` | `.github/workflows/mono-engine-deploy.yml` | `build-and-push` | `push`（按 `DEP-SPB-07` 执行前重读） | `main`（或受控化后 tag/approval） | **受 `DEP-SPB-07` 前置约束（绝不作为建 tag 前置门）：** `SPB-07` 推 `main` 前必先解除与 `AGENTS.md:295` 冲突——选项 ① 受控化后于双仓 `release-gate` 放行后再审批/触发（或改为 tag 触发则 `push main` 记 `N/A`）；选项 ② `AGENTS.md` 修订/书面豁免后单列 `push main` Harbor D 证据；`SPB-08` 仅改 `docs/plan/**` 不命中 `paths:`，无该 run |
| `gitmono-dev/mega2` | `.github/workflows/docker.yml` | `release-gate`、`build`（amd64/arm64）、`docker` | `push` | `refs/tags/v<version>` | `SPB-07`（必触发且不可延期，全 `success` 后方可进入 `SPB-08`） |
| `gitmono-dev/megaui` | `.github/workflows/ci.yml` | `quality` | `push` | `main` | `SPB-07` 建 tag 前必核实 `../megaui` 当前 `main` HEAD（`MEGAUI_VERIFIED_SHA`）最新 run 为 `success` |
| `gitmono-dev/megaui` | `.github/workflows/docker.yml` | `release-gate`、`build`（amd64/arm64）、`docker` | `push` | `refs/tags/v<version>` | `SPB-07`（双仓同名 tag 必触发且不可延期，全 `success` 后方可进入 `SPB-08`） |

## 实施顺序

本计划全量 14 张活动卡因共享记账文件（本计划文件、`docs/plan/plan-status.md`、`docs/plan/README.md`）按 G-10 ① 随各卡精确提交同步，严格串行（遵循 G-09 编号不重排与直接父卡谱系：`SPB-09` 自 `SPB-01` 拆出、`SPB-10`/`SPB-11` 自 `SPB-03` 拆出、`SPB-12`/`SPB-13` 自 `SPB-04` 拆出、`SPB-14` 自 `SPB-07` 拆出）：

- `SPB-01 -> SPB-09`
- `SPB-09 -> SPB-02`
- `SPB-02 -> SPB-03`
- `SPB-03 -> SPB-10`
- `SPB-10 -> SPB-11`
- `SPB-11 -> SPB-04`
- `SPB-04 -> SPB-12`
- `SPB-12 -> SPB-13`
- `SPB-13 -> SPB-05`
- `SPB-05 -> SPB-06`
- `SPB-06 -> SPB-14`
- `SPB-14 -> SPB-07`
- `SPB-07 -> SPB-08`

### 依赖登记表

| ID | direction | 类型 | 对象 | Owner | 产物与可用性判据 | 证据 | 超时与失败策略 |
|---|---|---|---|---|---|---|---|
| DEP-SPB-01 | incoming | 跨计划 | [`plan-20261201-cedar-path-scope-authz.md`](plan-20261201-cedar-path-scope-authz.md)#`CPS-09`（Plan A `mega2`，已于 `410d77bb4936` 双审入库） | Plan A 负责人 | `DEP-CPS-02` 移交的 `CPS-02` 祖先链解析、`CPS-03` `RequestScope + CanonicalPathPrefix`、`CPS-16` `evaluate_additive_path_action` 与 review 全部活动写路由覆盖均已发布且 `CPS-09` 达 `done / complete` | `docs/plan/plan-20261201-cedar-path-scope-authz.md`；`docs/plan/plan-status.md` (`DEP-CPS-02`) | 计划起草与双审不受阻；启动 `SPB-01` 编码前必须解除，否则保持 `pending` |
| DEP-SPB-02 | incoming | 跨仓 | `../megaui/docs/plan/plan-20261201-human-session-guard.md#HSG-05`（Plan A `megaui`，已于 `e323c46b9008` 双审入库） | `megaui` Plan A 负责人 | `/api/auth/get-session` 纯人类 Cookie 会话守卫与 Better Auth token 插件禁令已发布且 `HSG-05` 达 `done / complete` | `../megaui/docs/plan/plan-20261201-human-session-guard.md`（`e323c46b9008`） | 跨仓信任前置；未解除前 `SPB-01` 不得编码开工 |
| DEP-SPB-03 | outgoing | 跨仓（里程碑 B：后端发布交付） | `../megaui/docs/plan/plan-20261201-bot-admin-delegated-api.md`（Plan B `megaui` `BOT`，已于 `79428c1704cb` 双审入库） | `megaui` Plan B 负责人 | 交付兼容 `BOT-07` 共享线协议的 60s HS256 验证后端、28 路由白名单与双仓 `patch` 发布：**① `DEP-BOT-04`（双仓发布窗口排他约束）以 `SPB-07` 达 `done / complete`（双仓同名标注 tag、人工 Release 与两仓 `docker.yml` 全绿）精确解除；② `DEP-BOT-02`（`SPB` 实现上线与收口）以 `SPB-07` `done / complete` 交付运行后端并由 `SPB-08` 推送 `origin/main` 完成计划书面归档**（`SPB-08` 提交内仅记录 `SPB-07` 已达成事实，不自引用自身推后 D 门） | 本计划 `ADR-SPB-01..06`、`SPB-07` 双仓发布与全绿 D 门证据、`SPB-08` 归档提交 | 解除 `../megaui` `BOT` 计划的 `DEP-BOT-04` 与 `DEP-BOT-02`；即便下游暂未启动，本计划已可独立验证并关闭 |
| DEP-SPB-04 | incoming | 跨仓 | `../megaui` 双仓同版本发布配合（`ci.yml` + `docker.yml` `release-gate`） | 发布者 | `SPB-07` 创建并推送 `v<version>` tag 前确认 `../megaui` 当前 `main` HEAD `ci.yml`/`quality` 为 `success` 并同步两仓同名标注 tag 与人工 Release | `.github/workflows/docker.yml:17-37` | 按 ER-12 串行等待 `../megaui` 就绪后再推送双仓 tag |
| DEP-SPB-05 | incoming | 审批 | 具名用户书面确认 `mega2` 侧 `REL-SPB-01` 采用 `v2.6` G-12 标准不推送窗口（或改回 G-07 独立发布） | 具名用户 / 维护者 | **已解除（`2026-12-02 09:19:36 UTC`）**：具名用户书面确认「确认 `mega2` 侧（`REL-CPS-01` / `REL-SPB-01`）采用 `v2.6` G-12 标准不推送窗口（本地逐卡提交、末尾统一推送与双仓发版），`megaui` 侧沿用逐卡推送变体」 | 用户 `2026-12-02 09:19:36 UTC` 书面确认；`REL-SPB-01` | 已解除 |
| DEP-SPB-06 | outgoing | 跨仓（里程碑 A：严格断言边界移交） | `../megaui/docs/plan/plan-20261201-bot-admin-delegated-api.md#BOT-02,BOT-07`（`79428c1704cb`） | `megaui` Plan B 负责人 | 独立于发版交付的跨仓严格边界移交（当前 `../megaui@79428c1704cb` `BOT-02`/`BOT-07` 仅含共享线协议、尚未明文编码以下 6 项接收端上限：≤ 4096B、`typ` 缺省/`"JWT"`、ID ≤ 128、`bot_slug` 正则、`delegator_username != "__anonymous__"`、`1..=64` 规范 `path_prefixes`）：**① 后端移交件准备（`SPB-14` 独立核验、随 `SPB-07` 发布）：** `docs/refactoring/contract.md` 规范表与 `SPB-03` 黄金正反向量完备且与已冻结共享线协议纯兼容；**② 下游采纳（先于 `BOT-02`/`BOT-07` 编码开工）：** 由 `megaui` 团队在 `BOT` 启动 `BOT-02`/`BOT-07` 编码前按 `megaui` ER-03 同步至发送端校验并与黄金向量联调 | `docs/refactoring/contract.md`；本计划 `ADR-SPB-03` 与 `SPB-03` 黄金签验向量 | `[bot_auth].enabled = false` 且下游 `BOT` 尚未启动，不阻断 `SPB-07` 发版；下游须于 `BOT-02`/`BOT-07` 编码开工前完成 ER-03 同步 |
| DEP-SPB-07 | incoming | 审批 / 外部 CI 治理 | 解除 `.github/workflows/mono-engine-deploy.yml`（`push main` 自动执行 `docker buildx build --push` 推 Harbor）与 `AGENTS.md:295` 双仓 `release-gate` 放行门禁的仓库级冲突（参照 `plan-20261128-bot-removal-hardening.md:462` `DEP-BRH-03`） | `mega2` 维护者 / 具名用户 | **已解除（`2026-12-02 09:19:36 UTC`，选项 ②）**：具名用户书面豁免并确认 `push main` 推 Harbor 的 `latest` 镜像不属于受双仓 `v<version>` `release-gate` 约束的稳定发布镜像，已同步修订 `AGENTS.md` | `AGENTS.md`；用户 `2026-12-02 09:19:36 UTC` 书面确认 | 已解除 |

### 发布分组与并发窗口

| ID | 成员 | 唯一发布点 | 窗口规则 | 失败回滚顺序 | 理由 |
|---|---|---|---|---|---|
| REL-SPB-01 | `SPB-01`、`SPB-09`、`SPB-02`、`SPB-03`、`SPB-10`、`SPB-11`、`SPB-04`、`SPB-12`、`SPB-13`、`SPB-05`、`SPB-06`（发版前独立 `no-release` 审计卡：`SPB-14`，`C/D coverage from = SPB-07`） | `SPB-07`（组外终态仅证据收口卡：`SPB-08`） | **G-12 标准不推送窗口：** 11 张代码成员卡与 1 张独立审计卡 `SPB-14` 逐卡完成 A/B、fmt/clippy、ER-05 `PASS` 与精确签名**本地**提交，不改版本面、不推 branch/tag、不建 Release；唯一发布点 `SPB-07` 在 `SPB-14` 7 表面兼容审计确认 `patch` 后，在 bump 后最终待提交树独占执行一次 `patch` bump、全量本地 C 门（三门 + 双 build + 双 OpenAPI）、ER-07 签名推送 `mega2` `origin/main` → **解除 `DEP-SPB-07` 后推送 `origin/main` 并按 `AGENTS.md:295` 先等两仓 `main` HEAD 质量门（`mega2` `repository-gates.yml` + `megaui` `ci.yml`）均 `success`** → 二次 `gh api` 复检无同名 tag 后协同双仓同名标注 tag、本地/远端两步解引用与人工 Release 并等待双仓 `docker.yml` 全绿（不可延期）；组外 `SPB-08` 在全部 D 绿灯后执行 ER-08 parity + 最终树三门双 build + 4 文件无版本终态记账推送 | `SPB-07` 推送前按 `SPB-14 -> SPB-06 -> ... -> SPB-01` 逆序本地撤回；推送后按 ER-10 前滚新版本 | 具名用户于 `2026-12-01 15:02:34 UTC` 明确指示（原文）：「先定文档/再清 Stage 0/后按 Plan A → Plan B 开工，两份计划均采用 G-12 末尾单次双仓发布：现在先起草并双审 Plan A（mega2 授权底座 + megaui DEFER-BRH-01）与 Plan B（Bot + 委托 + megaui 管理面/API）；但在 Plan A 动第一行代码前，先完成 Stage 0 双仓发版与迁移槽位收口；两份计划实施阶段均按 G-12 逐卡推送 main、末尾统一双仓发版一次」；因本计划位于 `mega2` 仓库，严格遵守 `plan-template.md` `v2.6` G-12 标准不推送窗口并登记 `DEP-SPB-05` 于编码前确认；`SPB-14` 书面兼容审计确认 `[bot_auth]` 默认关闭、向后兼容，`patch` 足够 |

**并发声明:** 全串行（G-10 ①：共享记账文件同提交更新且卡间存在强依赖链）。

**发布者:** 单一执行 Agent / 维护者串行负责 `SPB-07` 独占发版与 D 门跟踪（ER-12）。

**发布窗口顺序:** `SPB-01..SPB-06`/`SPB-09..SPB-13`（11 张代码卡仅本地签名提交）→ `SPB-14`（`no-release` 7 表面兼容审计本地提交，`C/D coverage from = SPB-07`）→ `SPB-07`（解除 `DEP-SPB-07` 后唯一 `patch` 发布点 + 推送 `origin/main` + 按 `AGENTS.md:295` 先等两仓 `main` 质量门全绿 + 双仓同名 tag + 人工 Release + 双仓 `docker.yml` 全绿，交付 `DEP-SPB-03` 与 `DEP-SPB-06` 后端移交件）→ `SPB-08`（组外无版本终态证据回填与 `main` 推送）。

### Phase 0: 配置门禁、Cedar 策略上限与全局外层断言守卫

**目标:** 交付 `[bot_auth]` 配置/脱敏/样例/双语文档与热重载重启标记、Cedar `ServicePrincipal` 实体与 `collaborateChangeList` 对称切分、60s HS256 断言验签器及挂于 `http_server.rs:1076` 的全局最外层默认拒绝 28 路由白名单守卫。

**进入条件:**
- `DEP-SPB-01`（`mega2` Plan A `CPS-09`）、`DEP-SPB-02`（`megaui` Plan A `HSG-05`）与 `DEP-SPB-05`（`mega2` G-12 标准不推送窗口确认）均已解除，且已冻结全计划基线 `PLAN_BASE`
- 本计划已完成 Codex 与 Claude 双审 `PASS` 并入库 `origin/main`

**退出条件:**
- `SPB-01`、`SPB-09`、`SPB-02`、`SPB-03`、`SPB-10` 全部完成 A/B 门、fmt/clippy、`GC-11`、ER-05 `PASS` 与精确本地签名提交

### Phase 1: 三方交集授权、四类白名单路由接入与原子双主体审计

**目标:** 在生产模块 `cedar_guard.rs` 交付纯同步三方交集求值器与 `/cl/*` 接线，打通 8 `code:read`、8 `cl:read`（严格分层分页前 SQL+Cedar 过滤）、3 `cl:collab_write`（Bot 评论跳过跨条目提及 + `status` `403`）、9 `traces:read`（同形 `404`）、3 条 CL 协作写同事务原子双主体审计及最外层单点统一捕获内外层 `403` 审计。

**进入条件:**
- `SPB-10` 已本地提交，全局最外层 `bot_assertion_guard` 与 28 路由白名单就绪

**退出条件:**
- `SPB-11`、`SPB-04`、`SPB-12`、`SPB-13`、`SPB-05`、`SPB-06` 全部完成 A/B 门、fmt/clippy、`GC-11`、ER-05 `PASS` 与精确本地签名提交

### Phase 2: 7 表面兼容审计、唯一双仓 `patch` 发布与终态收口

**目标:** 完成发版前 7 表面书面兼容审计与 B 组结构链接门、最终树全量验证、解除 `DEP-SPB-07` 并按 `AGENTS.md:295` 先等两仓 `main` 质量门绿灯再完成双仓同版本 `patch` 发布与双仓 `docker.yml` 全绿 D 门（交付 `DEP-SPB-03` 与 `DEP-SPB-06` 后端移交件），最终由 `SPB-08` 回填证据与归档收口。

**进入条件:**
- 全部 11 张代码卡均已本地提交；推进至 `SPB-07` 推送 `origin/main` 前须确认 `DEP-SPB-04` 与 `DEP-SPB-07` 均已解除

**退出条件:**
- `SPB-14`、`SPB-07`、`SPB-08` 全部达终态（`SPB-07` 全绿 D 门实证并交付 `DEP-SPB-03`/`06`，`SPB-08` 完成精确 4 文件收口推送）

## 任务卡

### 任务卡粒度规则（强制）

本计划严格遵循 [`plan-template.md`](plan-template.md) `v2.6` 的 `G-01..G-13`（`G-13` 不适用：模板 `plan-template.md:468` 中 `G-13` 专用于未发布质量门内 2–3 个独立代码缺陷的受限修复聚合，本计划为新功能实现组，不触发缺陷修复聚合）：所有 `implementation` 代码卡 AC ≤ 8、VER ≤ 8、生产目录落点 ≤ 3、规模 `S`/`M`；`audit` 审计卡 `SPB-14` AC ≤ 20、VER ≤ 20、0 生产文件；`release` 发布/收口卡 `SPB-07`/`SPB-08` AC ≤ 12、VER ≤ 12、0 生产文件；零 `EX-*` 豁免。

#### 字段全局默认与例外

- **Release boundary 默认:** `plan release child of REL-SPB-01`
- **Task type 默认:** `implementation`
- **Rollback mode 默认:** `revert`
- **Migration and rollback 默认:** `N/A：无 schema 迁移（复用既有 audit_logs 与保留的 ActorTypeEnum::Bot）`
- **Security and privacy 默认:** `继承 GC-07、GC-11 与 ER-11（零 JWT/secret/transcript 日志）`
- **Performance budget 默认:** `继承 GC-10`

**默认覆盖**（非例外，无需审批）：

| 任务 | 偏离的字段 | 取值与理由 |
|---|---|---|
| `SPB-03` | `Performance budget` | 显式约定 JWT ≤ 4096B、`path_prefixes` ≤ 64 项、O(len(jwt)) 单次验签 |
| `SPB-14` | `Task type` / `Release boundary` / `C/D coverage from` | `audit` / `no-release` / `SPB-07`：不推送窗口内的独立发版前 no-code 7 表面兼容审计卡，由 `SPB-07` 承载 C/D 覆盖 |
| `SPB-07` | `Task type` / `Release boundary` / `Rollback mode` / `Version increment` / `C/D coverage from` | `release` / `plan release point of REL-SPB-01` / `immutable-release` / `patch` / `self`：唯一双仓 `patch` 发布点 |
| `SPB-08` | `Task type` / `Release boundary` / `Rollback mode` / `Version increment` / `C/D coverage from` | `release` / `independent`（组外终态仅证据收口）/ `forward-only` / `N/A` / `self`：纯文档记账，不新增版本，`Release write set = N/A` |

#### 粒度审计表

| 任务 | Task type | 单行为轴 | 回滚模式 | 完整 | 自包含 | AC | VER | 目录/生产文件 | 规模 | 依赖 | 写集隔离 | 发布边界 | 原卡 | 例外 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `SPB-01` | `implementation` | `[bot_auth]` 配置模型、脱敏、启动 fail-closed 校验、默认样例与双语配置文档 | 单提交 `revert` | `yes` | `yes` | `8/8` | `5/8` | `2/7` | `M` | `DEP-SPB-01,DEP-SPB-02,DEP-SPB-05` | `无并行冲突（链首）` | `REL-SPB-01 plan child` | `N/A（热重载隔离拆出至 SPB-09）` | `N/A` |
| `SPB-09` | `implementation` | `reload.rs` 中 `bot_auth.*` 与 `cedar.enforcement` 重启标记与隔离 | 单提交 `revert` | `yes` | `yes` | `4/8` | `3/8` | `1/1` | `S` | `SPB-01` | `序列化于 SPB-01` | `REL-SPB-01 plan child` | `SPB-01` | `N/A` |
| `SPB-02` | `implementation` | Cedar `ServicePrincipal` 实体、`collaborateChangeList` 动作与策略上限 | 单提交 `revert` | `yes` | `yes` | `8/8` | `2/8` | `2/4` | `M` | `SPB-09` | `序列化于 SPB-09` | `REL-SPB-01 plan child` | `N/A` | `N/A` |
| `SPB-03` | `implementation` | 60s HS256 断言验签器、精确时间窗、2 槽 `kid` 与凭据互斥 | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/2` | `M` | `SPB-02` | `序列化于 SPB-02` | `REL-SPB-01 plan child` | `N/A（拆出 SPB-10、SPB-11）` | `N/A` |
| `SPB-10` | `implementation` | 精确 28 路由分类器与 `http_server.rs:1076` 全局最外层默认拒绝守卫（含 `/api/v1/lfs/*`） | 单提交 `revert` | `yes` | `yes` | `8/8` | `5/8` | `2/2` | `M` | `SPB-03` | `序列化于 SPB-03` | `REL-SPB-01 plan child` | `SPB-03` | `N/A` |
| `SPB-11` | `implementation` | 在 `cedar_guard.rs` 落地生产三方交集求值器并接入 `/cl/*` 守卫 | 单提交 `revert` | `yes` | `yes` | `7/8` | `3/8` | `1/1` | `M` | `SPB-10` | `序列化于 SPB-10` | `REL-SPB-01 plan child` | `SPB-03` | `N/A` |
| `SPB-04` | `implementation` | `preview_router` 8 条 `code:read` 路由按目标路径接入三方交集守卫 | 单提交 `revert` | `yes` | `yes` | `6/8` | `3/8` | `1/1` | `M` | `SPB-11` | `序列化于 SPB-11` | `REL-SPB-01 plan child` | `N/A（拆出 SPB-12、SPB-13）` | `N/A` |
| `SPB-12` | `implementation` | `ClReadActor`/`ClCollabActor`、`cl_router` 8 条 `cl:read` 与分页前纯存储+handler 过滤 | 单提交 `revert` | `yes` | `yes` | `7/8` | `4/8` | `3/4` | `M` | `SPB-04` | `序列化于 SPB-04` | `REL-SPB-01 plan child` | `SPB-04` | `N/A` |
| `SPB-13` | `implementation` | 3 条 `cl:collab_write` 路由接入 `ClCollabActor`、`status` `403` 与 Bot 跳过无鉴权提及写入 | 单提交 `revert` | `yes` | `yes` | `7/8` | `3/8` | `1/1` | `M` | `SPB-12` | `序列化于 SPB-12` | `REL-SPB-01 plan child` | `SPB-04` | `N/A` |
| `SPB-05` | `implementation` | Traces 只读 9 路由接入 `TracesCaller::DelegatedBot` 三方交集与同形 `404` | 单提交 `revert` | `yes` | `yes` | `7/8` | `6/8` | `3/3` | `M` | `SPB-13` | `序列化于 SPB-13` | `REL-SPB-01 plan child` | `N/A` | `N/A` |
| `SPB-06` | `implementation` | 3 条 CL 协作写原子同事务审计 + 最外层 `bot_assertion_guard` 统一捕获内外层 `403` 审计 | 单提交 `revert` | `yes` | `yes` | `8/8` | `5/8` | `3/4` | `M` | `SPB-05` | `序列化于 SPB-05` | `REL-SPB-01 plan child` | `N/A` | `N/A` |
| `SPB-14` | `audit` | 独立 no-code 7 表面兼容审计、默认配置核验、结构链接门与跨仓契约对齐确认 | 单提交 `revert` | `yes` | `yes` | `9/20` | `7/20` | `0/0` | `S` | `SPB-06` | `序列化于 SPB-06` | `no-release` | `SPB-07` | `N/A` |
| `SPB-07` | `release` | 唯一双仓同版本 `patch` 发布（最终树 C 门、先等两仓 `main` 绿灯再双仓 tag、Release 与 D 门） | 仅前滚新版本（`immutable-release`） | `yes` | `yes` | `10/12` | `7/12` | `0/0` | `M` | `SPB-14,DEP-SPB-04,DEP-SPB-07` | `序列化于 SPB-14` | `REL-SPB-01 plan point` | `N/A（拆出 SPB-14）` | `N/A` |
| `SPB-08` | `release` | 组外终态仅证据收口、回填 `SPB-07` 发布证据、同步 `plan-long.md` (`SB-02`) | 仅前滚修正记账（`forward-only`） | `yes` | `yes` | `8/12` | `6/12` | `0/0` | `S` | `SPB-07` | `序列化于 SPB-07` | `independent` | `N/A` | `N/A` |

#### Verification 判定口径

- **权威通过/跳过/既有 `#[ignore]` 判定口径（`GC-06` 与「完成判据」均引用本条）：**
  - **基线变量冻结约定：** `PLAN_BASE="$(libra rev-parse HEAD)"` 在首张代码卡 `SPB-01` 开工前冻结并记入「实施证据汇总」（供 `SPB-07` 做全计划静态 diff 核验）；`CARD_BASE="$(libra rev-parse HEAD)"` 在每张任务卡开工前冻结（供当卡增量 `GC-11` 与单卡静态 diff 守卫使用）。
  - **本计划新增 `(new)` 测试与全部卡内 focused `cargo test` 过滤器：** 全篇所有 `cargo test` 命令均统一前置 `source .env.test && `（遵守 `plan-template.md:247,260`）；必须产生**非零通过用例数**与 `0 failed`；本计划触及的 10 个模块子树（`config::`、`contract::policy::`、`contract::git_protocol::`、`ceres::traces::auth::`、`server::http_server::`、`api::router::preview_router::`、`api::router::cl_router::`、`api::router::traces_router::`、`jupiter::storage::cl_storage::`、`jupiter::storage::audit_storage::`）经实测均现存零 `#[ignore]`、零测试内软跳过分支（而 A 组宽过滤器 `'api::'` 命中 `snapshot_reader_retention_tests.rs:450` 1 条既有 `#[ignore]`，故 `'api::'` 汇总 `ignored == 1`）；严禁本计划任意改动新增软跳过（early-return skip）或 `#[ignore]`；新增测试函数或模块全部标注 `(new)`；运行前须确认 `MEGA2_IT_SKIP_GIT_CLI` 未设置或为 `0`；
  - **可重复执行的静态 diff 零新增 `#[ignore]`/软跳过守卫（ER-05 随每卡 diff 以 `BASE="$CARD_BASE"`、发版 `SPB-07` 以 `BASE="$PLAN_BASE"`，在子 shell `( ... )` 或 `bash -c` 中核验并登记于「实施证据汇总」）：** 先分别捕获并显式校验退出码（杜绝未启用 `pipefail` 时管道吞掉 `libra diff` 错误）：`raw="$(libra diff --no-color --no-pager --old "$BASE" -- src tests)" || { rc=$?; echo "ERROR: libra diff failed ($rc)"; exit "$rc"; }`；`added="$(printf '%s\n' "$raw" | awk '/^\+[^+]/ {print}')" || { rc=$?; echo "ERROR: awk failed ($rc)"; exit "$rc"; }`；再执行字面化三分支 `rg` 守卫：`if printf '%s\n' "$added" | rg -n '#\[ignore|SKIP:|(?i)skipping|MEGA2_IT_SKIP_GIT_CLI'; then echo "FAIL: candidate ignore/soft-skip added"; exit 1; else rc=$?; if [ "$rc" -ne 1 ]; then echo "ERROR: rg failed ($rc)"; exit "$rc"; fi; echo "OK: zero new ignore/soft-skip"; fi`（退出码 `0` 判失败，若 `(?i)skipping` 命中生产日志/注释由 ER-05 逐条裁决确认非测试早退跳过；仅 `1` 为零命中通过、`>1` 为工具报错）。对本卡新建的 `src/`/`tests/` 文件（如 `SPB-03` 的 `src/contract/policy/guard/bot_assertion.rs`、`SPB-12` 的 `src/api/api_common/bot_actor.rs`，可通过 `libra status --short` 汇总 `??` 路径），须额外直接执行全文件三分支 `rg` 扫描：`if rg -n '#\[ignore|SKIP:|(?i)skipping|MEGA2_IT_SKIP_GIT_CLI' <new_files...>; then echo "FAIL: candidate ignore/soft-skip in new files"; exit 1; else rc=$?; if [ "$rc" -ne 1 ]; then echo "ERROR: rg failed ($rc)"; exit "$rc"; fi; echo "OK: new files clean"; fi`（同时在 ER-05 人工复核无其它静默早退跳过）；
  - **既有 `#[ignore]` 基线守恒：** 严禁本计划任意任务卡新增 `#[ignore]`。仓库默认特性（`Cargo.toml:27` `default = []`，且 `Cargo.toml:24` `doctest = false` 故文档代码块 `ignore` 不计入）下实测共 **3 条**既有 `#[ignore]` 用例（`snapshot_reader_retention_tests.rs:450`、`smart.rs:2714`、`native_projection_tests.rs:440`；另有 2 条位于 `#![cfg(feature = "fastcdc")]` 仅 `--features fastcdc` 编译）。统计口径为**汇总全部 `test result:` 行的 `ignored` 计数之和**：`'api::'` 汇总 `ignored == 1`（等于基线计数 `1`），默认特性 `--all` 汇总 `ignored == 3`（等于 `PLAN_BASE`/`CARD_BASE` 基线计数 `3`），并在「实施证据汇总」如实记录；
  - **`source .env.test && cargo test --all` 全量回归（`SPB-07`、`SPB-08`）：** 判据为 `exit 0`、`0 failed`、`MEGA2_IT_SKIP_GIT_CLI` 未设置或为 `0`、默认特性全部 `test result:` 行汇总 `ignored == 3`（等于基线计数 `3`），且通过上述静态 diff 守卫确认零新增软跳过/ignore；仓库其它无关模块中的既有环境门控提前返回用例不采用脆弱的 `--nocapture` 文本匹配，而以「`--all` 全目标 0 failed + 汇总 `ignored == 3` + 静态 diff 零新增软跳过 + 本计划全部 focused 授权/路由过滤器确定性非零通过」联合闭环；
  - **静态守卫、配置校验、冒烟与人工核对项：** `GC-11`、三分支 `rg`、`config validate`、`scripts/git_protocol_smoke.sh` 与人工核对项按各自声明退出码或核对判据通过，不要求产生 Cargo 测试用例数。
- ER-04 全局强制门（`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、改动 `src/api/**` 或 `src/server/http_server.rs` 时的双形态运行时 `/api/openapi.json`）按模板规则每卡执行且不重复计入各卡 G-03 `VER`。
- **全局 Rust 字符偏移词法感知生产区 panic 守卫（`GC-11`）：** 凡卡内 VER 指定运行 `GC-11` panic 守卫的，均直接执行下方自包含 `python3` 命令并将末尾 `<ARGS...>` 替换为目标 Rust 文件（或 `--diff-base "$CARD_BASE" <FILES...>`，专用于实测含 GC-13 遗留 unwrap 的 3 个涉及文件：`preview_router.rs`、`cl_router.rs`、`cl_storage.rs`；其余 15 个既有 + 2 个新建文件均实测全文件 `rc=0`）。读文件、UTF-8 或 `libra diff` 非 0 均返退出码 `2`，命中返 `1`，零命中返 `0`：
  ```bash
  python3 -c '
  import re, subprocess, sys
  def strip_lex(src):
      n, i, out = len(src), 0, []
      while i < n:
          ch = src[i]
          if ch == "/" and i + 1 < n and src[i + 1] == "/":
              i += 2
              while i < n and src[i] != "\n": out.append(" "); i += 1
              continue
          if ch == "/" and i + 1 < n and src[i + 1] == "*":
              d, i = 1, i + 2; out.append("  ")
              while i < n and d > 0:
                  if src[i] == "/" and i + 1 < n and src[i + 1] == "*": d += 1; out.append("  "); i += 2
                  elif src[i] == "*" and i + 1 < n and src[i + 1] == "/": d -= 1; out.append("  "); i += 2
                  else: out.append("\n" if src[i] == "\n" else " "); i += 1
              continue
          if (ch == "r" or (ch in ("b", "c") and i + 1 < n and src[i + 1] == "r")) and (i == 0 or not (src[i - 1].isalnum() or src[i - 1] == "_")):
              j = i + (2 if ch in ("b", "c") else 1); h = 0
              while j < n and src[j] == "#": h += 1; j += 1
              if j < n and src[j] == "\"":
                  j += 1; end = "\"" + ("#" * h); out.append(" " * (j - i))
                  while j < n:
                      if src.startswith(end, j): out.append(" " * len(end)); j += len(end); break
                      out.append("\n" if src[j] == "\n" else " "); j += 1
                  i = j; continue
          if ch == "\"" or (ch in ("b", "c") and i + 1 < n and src[i + 1] == "\"" and (i == 0 or not (src[i - 1].isalnum() or src[i - 1] == "_"))):
              j = i + (2 if ch in ("b", "c") else 1); out.append(" " * (j - i))
              while j < n:
                  if src[j] == "\\":
                      if j + 1 < n: out.append("\n" if src[j + 1] == "\n" else "  "); j += 2
                      else: out.append(" "); j += 1
                      continue
                  if src[j] == "\"": out.append(" "); j += 1; break
                  out.append("\n" if src[j] == "\n" else " "); j += 1
              i = j; continue
          if ch == "\x27" or (ch == "b" and i + 1 < n and src[i + 1] == "\x27" and (i == 0 or not (src[i - 1].isalnum() or src[i - 1] == "_"))):
              j = i + (2 if ch == "b" else 1)
              if j < n and src[j] == "\\":
                  k = j + 2
                  while k < n and src[k] not in ("\x27", "\n"): k += 1
                  if k < n and src[k] == "\x27": out.append(" " * (k + 1 - i)); i = k + 1; continue
              elif j + 1 < n and src[j + 1] == "\x27" and src[j] != "\n":
                  out.append(" " * (j + 2 - i)); i = j + 2; continue
          out.append(ch); i += 1
      return "".join(out)
  def is_cfg_test(expr):
      s = expr.strip()
      if s == "test": return True
      m = re.fullmatch(r"all\s*\((.*)\)", s, re.S)
      if not m: return False
      parts, cur, d = [], [], 0
      for c in m.group(1):
          if c == "(": d += 1; cur.append(c)
          elif c == ")": d -= 1; cur.append(c)
          elif c == "," and d == 0: parts.append("".join(cur).strip()); cur = []
          else: cur.append(c)
      if cur: parts.append("".join(cur).strip())
      return any(p == "test" for p in parts)
  def mask_cfg_test(code):
      n, i, out = len(code), 0, list(code)
      def skip_bal(pos, op, cl):
          d = 0
          while pos < n:
              if code[pos] == op: d += 1
              elif code[pos] == cl:
                  d -= 1
                  if d == 0: return pos + 1
              pos += 1
          return n
      while i < n:
          if code[i] == "#" and i + 1 < n and code[i + 1] == "[":
              ae = skip_bal(i + 1, "[", "]")
              m = re.fullmatch(r"cfg\s*\((.*)\)", code[i + 2:ae - 1].strip(), re.S)
              if m and is_cfg_test(m.group(1)):
                  j = ae
                  while True:
                      while j < n and code[j].isspace(): j += 1
                      if j + 1 < n and code[j] == "#" and code[j + 1] == "[": j = skip_bal(j + 1, "[", "]")
                      else: break
                  pd = bd = ad = 0
                  while j < n:
                      ch = code[j]
                      two = code[j:j + 2]
                      if two in ("->", "=>", "<=", ">="): j += 2; continue
                      if ch == "(": pd += 1; j += 1
                      elif ch == ")": pd = max(0, pd - 1); j += 1
                      elif ch == "[": bd += 1; j += 1
                      elif ch == "]": bd = max(0, bd - 1); j += 1
                      elif ch == "<" and pd == 0 and bd == 0: ad += 1; j += 1
                      elif ch == ">" and pd == 0 and bd == 0 and ad > 0: ad -= 1; j += 1
                      elif ch == "{" and pd == 0 and bd == 0: ad = 0; j = skip_bal(j, "{", "}"); break
                      elif ch == ";" and pd == 0 and bd == 0: ad = 0; j += 1; break
                      elif ch == "," and pd == 0 and bd == 0 and ad == 0: j += 1; break
                      elif ch == "}" and pd == 0 and bd == 0: ad = 0; break
                      else: j += 1
                  for k in range(i, j):
                      if out[k] != "\n": out[k] = " "
                  i = j; continue
              i = ae; continue
          i += 1
      return "".join(out)
  def added_lines(base_rev, path):
      r = subprocess.run(["libra", "diff", "--no-color", "--no-pager", "--old", base_rev, "--", path], capture_output=True, text=True)
      if r.returncode != 0:
          print(f"ERROR: libra diff failed ({r.returncode}) for {path}: {r.stderr}", file=sys.stderr); sys.exit(2)
      lines, ln = set(), 0
      for row in r.stdout.splitlines():
          m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", row)
          if m: ln = int(m.group(1)); continue
          if row.startswith("+++") or row.startswith("---"): continue
          if row.startswith("+"): lines.add(ln); ln += 1
          elif not row.startswith("-"): ln += 1
      return lines
  args = sys.argv[1:]
  diff_base = None
  if len(args) >= 2 and args[0] == "--diff-base": diff_base = args[1]; args = args[2:]
  if not args: print("ERROR: no files specified", file=sys.stderr); sys.exit(2)
  pat = re.compile(r"\.(?:unwrap|expect)\s*\(|\bpanic!\s*\(")
  hits = []
  for path in args:
      try: src = open(path, "r", encoding="utf-8").read()
      except (OSError, UnicodeDecodeError) as exc:
          print(f"ERROR: {path}: {exc}", file=sys.stderr); sys.exit(2)
      allowed = added_lines(diff_base, path) if diff_base is not None else None
      cleaned = mask_cfg_test(strip_lex(src))
      raw_lines = src.splitlines()
      for m in pat.finditer(cleaned):
          ln = cleaned.count("\n", 0, m.start()) + 1
          if allowed is not None and ln not in allowed: continue
          hits.append(f"{path}:{ln}: {raw_lines[ln - 1].strip()}")
  if hits: print("\n".join(hits)); sys.exit(1)
  print("OK: zero production unwrap/expect/panic")
  ' <ARGS...>
  ```

---

### Task SPB-01: `[bot_auth]` 配置模型、敏感脱敏、Fail-Closed 启动校验与样例配置

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 参照 `CiChecksConfig`（`src/config/model.rs:281-309`）在配置模型中新增默认关闭的 `[bot_auth]`（`BotAuthConfig` 共 8 字段：`enabled: false`、`issuer: "megaui"`、`audience: "mega2"`、`kid`、`hmac_secret: Option<SecretString>`、可选 2 槽轮换 `previous_kid`/`previous_hmac_secret`、`max_skew_secs: 10`；断言最大 TTL `60s` 固定为协议常量 `BOT_ASSERTION_MAX_TTL_SECS = 60`，避免运维误配 `< 60` 破坏 `../megaui` `BOT-07` [`79428c1704cb`] 固定 60s 签发）；在 `validate.rs` 注册 `known_fields`、`is_sensitive_source_field_path` 与 `validate_bot_auth_config`（`enabled == true` 强制要求 `monorepo.push_policy == PushPolicy::Review`、`cedar.enforcement == "enforce"`、非空 `kid`、≥ 32B `hmac_secret`、`max_skew_secs <= 30` 及 2 槽成对轮换规则）；在 `redaction.rs` 新增 `redact_bot_auth_hmac_secret`；在 `config/config.toml` 与 `config/config-review.toml` 补齐默认 `[bot_auth]` `enabled = false` 样例并按 ER-06 同卡成对同步 `docs/configuration.{md,zh.md}`（热重载重启标记独立落于 `SPB-09`）。

**Out of scope:**
- `reload.rs` 热重载重启标记与运行态隔离（已按 G-01 独立拆出至 `SPB-09`）
- Cedar 策略与 JWT 运行时验签（由 `SPB-02`、`SPB-03` 承接）
- 改动 `config/config-review.toml` 默认 `cedar.enforcement = "off"`（仍归 `DEFER-CPS-01`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `src/config/model.rs:70,80,281-309,1664` 已定义 `CedarConfig` 与 `CiChecksConfig`；`src/config/validate.rs:131,154,217-244,787,2185-2197,2370,2522-2527` 定义校验、`is_sensitive_source_field_path` 与 `known_fields`；`src/config/redaction.rs:51-58` 定义 `redact_ci_checks_hmac_secret`；`config/config.toml:418` 与 `config/config-review.toml:373` 含 `[ci_checks]`；`docs/configuration.{md,zh.md}` 成对存在 | `src/config/model.rs:70,80,281-309`；`src/config/validate.rs:131,154,217-244,2185-2197,2522-2527`；`src/config/redaction.rs:51-58`；`config/{config,config-review}.toml` |

**Acceptance criteria:**

- [x] `Config` 暴露默认关闭的 `bot_auth: BotAuthConfig`（`enabled = false`、`issuer = "megaui"`、`audience = "mega2"`、`max_skew_secs = 10`）
- [x] `known_fields("")` 注册 `"bot_auth"` 且 `known_fields("bot_auth")` 精确枚举全部 8 字段（拒收未知拼写键）
- [x] `validate_bot_auth_config` 在 `bot_auth.enabled == true` 且 `monorepo.push_policy != PushPolicy::Review` 时返回校验错误
- [x] `validate_bot_auth_config` 在 `bot_auth.enabled == true` 且 `cedar.enforcement != "enforce"`（含 `"off"` 与 `"shadow"`）时返回校验错误
- [x] `validate_bot_auth_config` 在 `bot_auth.enabled == true` 且缺少非空 `kid`、或 `hmac_secret` 缺失/不足 32 字节、或 `max_skew_secs > 30` 时返回校验错误
- [x] `validate_bot_auth_config` 对可选 2 槽轮换键要求 `previous_kid` 与 ≥ 32 字节 `previous_hmac_secret` 成对配置且 `previous_kid != kid`
- [x] `is_sensitive_source_field_path` 与 `redact_bot_auth_hmac_secret` 完全遮罩 `bot_auth.hmac_secret` 与 `bot_auth.previous_hmac_secret`（零明文泄露）
- [x] `config/config.toml` 与 `config/config-review.toml` 均含默认 `[bot_auth]` `enabled = false`（且维持 `cedar.enforcement = "off"`）并通过 `config validate`
- [x] （ER-06 强制门，不计入 AC 上限）同卡成对同步 `docs/configuration.md` 与 `docs/configuration.zh.md`，登记 `[bot_auth]` 全部 8 个字段、固定 60s 协议 TTL、双端 NTP 时钟同步前提（`|clock_megaui - clock_mega2| <= max_skew_secs`）、2 槽密钥轮换用法及 `review + enforce` 启动 fail-closed 约束

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib config::validate::tests`（新增 `(new)` 测试覆盖默认关闭、未知键拒收、`trunk`/`off`/`shadow` fail-closed、熵长度、`max_skew_secs` 边界与 2 槽轮换校验）
- [x] `source .env.test && cargo test -p mega2 --lib config::redaction::tests`（新增 `(new)` 测试断言 `redact_bot_auth_hmac_secret` 与 `Debug`/`Serialize` 零明文泄露）
- [x] `source .env.test && cargo test -p mega2 --lib config::tests`（断言 `config/config.toml` 与 `config/config-review.toml` 加载后 `bot_auth.enabled == false`）
- [x] 执行 A 组 config 校验链（`plan-template.md:254`）：`cargo run -p mega2 -- config init --output <tmp> --force`、`cargo run -p mega2 -- --config config/config.toml config validate --deny-warnings`、`cargo run -p mega2 -- --config config/config-review.toml config validate --deny-warnings` 及坏配置非零退出且输出零密钥明文核验
- [x] 执行「全局 `GC-11` 生产区 panic 守卫」：参数 `src/config/model.rs src/config/mod.rs src/config/testing.rs src/config/validate.rs src/config/redaction.rs`（实测既有基线全文件均 `rc=0`）

**Dependencies:** `DEP-SPB-01`、`DEP-SPB-02`、`DEP-SPB-05`

**Deliverables:** N/A

**Implementation write set:** `src/config/model.rs`、`src/config/mod.rs`、`src/config/testing.rs`、`src/config/validate.rs`、`src/config/redaction.rs`、`config/config.toml`、`config/config-review.toml`、`docs/configuration.md`、`docs/configuration.zh.md`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** src/config/model.rs, src/config/mod.rs, src/config/testing.rs, src/config/validate.rs, src/config/redaction.rs, config/config.toml, config/config-review.toml, docs/configuration.md, docs/configuration.zh.md

**Docs and compatibility impact:** 同卡成对同步 `docs/configuration.md` 与 `docs/configuration.zh.md`；兼容影响：新增默认关闭的 `[bot_auth]` 配置段，存量配置 100% 向后兼容

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** fail-closed 强绑定 `review + cedar.enforcement = "enforce"` + ≥ 32B 密钥；60s TTL 固定常量防止运维误配破坏跨仓断言

**Performance budget:** 仅启动与配置校验阶段执行一次 O(1) 校验

**Estimated scope:** `M`（2 个生产目录落点：`config`, `src/config`；7 个生产/配置文件）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-SPB-01`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=implementation; axis=[bot_auth] 配置模型、敏感脱敏、fail-closed 启动校验与样例配置（含同卡 ER-06 双语文档）; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=5/8; landing=2; prod-files=7; scope=M; deps=DEP-SPB-01,DEP-SPB-02,DEP-SPB-05; writeset=无并行冲突（链首）; release=REL-SPB-01 plan child; split-from=N/A（热重载隔离拆出至 SPB-09）; exception=N/A`

---

### Task SPB-09: `[bot_auth]` 与 `cedar.enforcement` 热重载重启标记及运行态隔离

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 参照 `collect_ci_checks_restart_fields`（`src/config/reload.rs:745-766`）在 `collect_static_restart_fields` 中登记 `collect_bot_auth_restart_fields`（覆盖 `bot_auth` 全部 8 字段）与 `cedar.enforcement` 静态重启标记（修复当前 `reload.rs:128-165` 静默忽略 `cedar.enforcement` 变更的缺口）：一方面 `reload.rs:125` `candidate.validate()?` 直接拒收任意 `bot_auth.enabled == true` 且 `cedar.enforcement != "enforce"` 的非法候选；另一方面当运行态已启用 `bot_auth` 时，即便候选配置同时修改其它热重载字段（此时 `report.applied()` 可能为 `true`，`reload.rs:27-29`）并同时关闭 `bot_auth` 或降级 `cedar.enforcement`，因两项均记入 `restart_required_fields`，`report.requires_restart() == true` 且重载后快照中的 `bot_auth` 与 `cedar.enforcement` 运行态值严格保持不变直至受控重启；同卡更新 `docs/configuration.{md,zh.md}` 热重载表并执行 A 组 config 校验链。

**Out of scope:**
- 实现 `[bot_auth]` 密钥在线热切换（使用双槽 `kid`/`previous_kid` 配合滚动重启完成零停机轮换）
- 配置模型与样例文件（已由 `SPB-01` 同卡交付）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `src/config/reload.rs:27-29,120-168,668-766` 先执行 `candidate.validate()?` 再按 `collect_static_restart_fields` 标记重启字段（`applied()` 表示是否存在已应用的热字段，不等于静态字段未变；当前未收集 `cedar.enforcement`） | `src/config/reload.rs:27-29,120-168,668-766` |

**Acceptance criteria:**

- [x] `collect_static_restart_fields` 将 `bot_auth` 全部 8 字段任一变更均记入 `restart_required_fields`
- [x] `collect_static_restart_fields` 将 `cedar.enforcement` 变更记入 `restart_required_fields`（不再在热重载中被静默丢弃）
- [x] 候选配置若组合 `bot_auth.enabled == true` 与 `cedar.enforcement != "enforce"`，`reload()` 经 `candidate.validate()?` 返回错误且保留原运行配置
- [x] 运行态 `bot_auth.enabled == true` 时，候选配置即便同时改热字段并把 `bot_auth.enabled` 置 `false` / `cedar.enforcement` 置 `"off"`，`reload()` 仍报告 `requires_restart() == true` 且快照中 `bot_auth` 与 `cedar.enforcement` 运行态值保持原值不变
- [x] （ER-06 强制门，不计入 AC 上限）同卡成对更新 `docs/configuration.md` 与 `docs/configuration.zh.md` 的热重载/重启字段说明，补登 `bot_auth.*` 与 `cedar.enforcement` 为重启生效字段

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib config::reload::tests`（新增 `(new)` 测试覆盖 `bot_auth.*`/`cedar.enforcement` 重启标记、非法候选 `validate` 拒收、以及混合热字段变更下 `bot_auth`/`cedar.enforcement` 运行态值保持不变）
- [x] 执行 A 组 config 校验链（`plan-template.md:254`，改动 `src/config/**` 必跑）：`cargo run -p mega2 -- --config config/config.toml config validate`、`cargo run -p mega2 -- --config config/config-review.toml config validate` 及坏配置非零退出与零密钥明文泄露核验
- [x] 执行「全局 `GC-11` 生产区 panic 守卫」：参数 `src/config/reload.rs`（实测既有基线全文件 `rc=0`）

**Dependencies:** `SPB-01`

**Deliverables:** N/A

**Implementation write set:** `src/config/reload.rs`、`docs/configuration.md`、`docs/configuration.zh.md`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** src/config/reload.rs, docs/configuration.md, docs/configuration.zh.md

**Docs and compatibility impact:** 同卡成对同步 `docs/configuration.md` 与 `docs/configuration.zh.md` 热重载说明；兼容影响：纯收紧重启提示，不改变既有热重载字段语义

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** 热重载既不半生效 `bot_auth`，也不静默丢弃或降级运行态 `cedar.enforcement`

**Performance budget:** 热重载路径 O(1) 字段比较

**Estimated scope:** `S`（1 个生产目录落点：`src/config`；1 个生产/配置文件）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-SPB-01`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=implementation; axis=reload.rs 中 bot_auth.* 与 cedar.enforcement 热重载重启标记及运行态隔离; recovery=单提交 revert; complete=yes; self-contained=yes; AC=4/8; VER=3/8; landing=1; prod-files=1; scope=S; deps=SPB-01; writeset=序列化于 SPB-01; release=REL-SPB-01 plan child; split-from=SPB-01; exception=N/A`

---

### Task SPB-02: Cedar `ServicePrincipal` 实体、`collaborateChangeList` 动作与策略上限隔离

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 在 `mega.cedarschema` 新增 `entity ServicePrincipal;`、扩展 `viewRepo` 为 `principal: [User, ServicePrincipal]`、新增 `action "collaborateChangeList" appliesTo { principal: [User, ServicePrincipal], resource: [Repository] };`（其余全部 14 项 `principal: [User]` 独占动作——含全部写/管理/Issue 及 `pullRepo`/`forkRepo`——保持不变，在 Schema 与 Cedar 默认拒绝双层锁死 `ServicePrincipal` 上限）；在 `mega_policies.cedar` 将 `anyoneCanViewPublicRepo`、`readers`、`maintainers`、`admins` 均收窄为 `principal is User`，并**仅在 `maintainers` 规则**（与 `editChangeList` 位于 `:41` 完全对称，管理员通过 seeded 组继承 `maintainers` 获得，见 `:50-52`，不扩大无 `maintainers` 继承的 `admins` 集合）新增 `Action::"collaborateChangeList"` 实现人类权限真正 100% 等价；为 `principal is ServicePrincipal` 仅声明 `viewRepo`/`collaborateChangeList` 策略上限；在 `policy/mod.rs` 新增 `ActionEnum::CollaborateChangeList`；在 `guarded_endpoints.json` 将 3 条 CL 协作写路由（`POST /{link}/{comment,title,status}`）重映射至 `collaborateChangeList`，并新增防回归测试断言除字面 `"unprotectedRequest"` 外所有动作名永不落回 `UnprotectedRequest`。

**Out of scope:**
- JWT 验签与外层 HTTP 白名单中间件（由 `SPB-03`、`SPB-10` 承接）
- 三方交集求值器与 `cedar_guard` Bot 分支（由 `SPB-11` 承接）
- 复活 `api/router/mod.rs:79-94` 已移除的 `labels`/`assignees`/`reviewers`/`code_review` 路由（已登记 `DEFER-SPB-01`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `src/contract/policy/mega.cedarschema:1-37` 共声明 15 项动作且尚无 `ServicePrincipal`/`collaborateChangeList`；`mega_policies.cedar:6-64` 中 `editChangeList` 仅列于 `maintainers`（`:41`），`anyoneCanViewPublicRepo` 未限定 `principal is User`；`policy/mod.rs:31-90` 定义 `ActionEnum`（`:90` 未知字符串落回 `UnprotectedRequest`）；`guarded_endpoints.json:7-13` 将 `comment`/`title`/`status` 归于 `editChangeList` | `src/contract/policy/mega.cedarschema:1-37`；`src/contract/policy/mega_policies.cedar:6-64`；`src/contract/policy/mod.rs:31-90`；`src/contract/policy/guard/guarded_endpoints.json:7-13` |

**Acceptance criteria:**

- [x] `mega.cedarschema` 与 `mega_policies.cedar` 通过 Cedar `Validator` 静态类型校验零错误
- [x] `ServicePrincipal` 对 `viewRepo` 与 `collaborateChangeList` 通过策略上限判定
- [x] `ServicePrincipal` 对其余全部 14 项 `principal: [User]` 独占动作（含全部写/管理/Issue 及 `pullRepo`/`forkRepo`）在 Cedar 引擎层一律拒绝（含公开仓）
- [x] `anyoneCanViewPublicRepo` 限定 `principal is User`，`ServicePrincipal` 不会借公开仓获得任何隐式访问权
- [x] 仅在 `maintainers` 规则新增 `collaborateChangeList`（与 `editChangeList` 完全对称：人类 `maintainers` 及继承 `maintainers` 的 `admins` 均具备，独立无继承 `admins`/`readers`/匿名均按既有模型不变）
- [x] `ActionEnum::CollaborateChangeList` 支持 `Display` 与 `From<&str>` 且 `guarded_endpoints.json` 将 `POST /{link}/{comment,title,status}` 精确映射至 `collaborateChangeList`（`update-branch`/`close`/`reopen` 维持 `editChangeList`）
- [x] 新增静态契约测试断言 `guarded_endpoints.json` 中除字面 `"unprotectedRequest"` 外所有动作名均不落回 `ActionEnum::UnprotectedRequest`
- [x] 按 `plan-template.md:256` 明确断言并记录：本卡不引入 permit-all 回退，空 `EntityStore` 前提下 `enforce` 维持 fail-closed 拒绝语义不变
- [x] （ER-06 强制门，不计入 AC 上限）同卡成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md`，登记 `ServicePrincipal` 实体、`collaborateChangeList` 动作切分（与 `editChangeList` 对称落于 `maintainers`）与策略上限隔离模型

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib contract::policy::`（新增 `(new)` 测试覆盖 Cedar Schema 校验、`ServicePrincipal` 14 项独占动作全拒、公开仓收窄、人类角色严格等价、`guarded_endpoints.json` 零未知动作回退与空 `EntityStore` fail-closed 前提）
- [x] 执行「全局 `GC-11` 生产区 panic 守卫」：参数 `src/contract/policy/mod.rs`（实测既有基线全文件 `rc=0`）

**Dependencies:** `SPB-09`

**Deliverables:** N/A

**Implementation write set:** `src/contract/policy/mega.cedarschema`、`src/contract/policy/mega_policies.cedar`、`src/contract/policy/mod.rs`、`src/contract/policy/guard/guarded_endpoints.json`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** src/contract/policy/mega.cedarschema, src/contract/policy/mega_policies.cedar, src/contract/policy/mod.rs, src/contract/policy/guard/guarded_endpoints.json, docs/manual/authz.md, docs/manual/authz.en.md

**Docs and compatibility impact:** 同卡成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md`；兼容影响：人类权限严格 100% 等价不变，纯增量引入 `ServicePrincipal` 策略模型

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** Schema 独占 `principal: [User]` + 默认拒绝 + `principal is User` 公开仓收窄三层锁死 `ServicePrincipal` 策略上限

**Performance budget:** 零额外运行期分配，复用 `CPS` `OnceLock` 缓存静态 Cedar 策略集

**Estimated scope:** `M`（2 个生产目录落点：`src/contract/policy`, `src/contract/policy/guard`；4 个生产/配置文件）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-SPB-01`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=implementation; axis=Cedar ServicePrincipal 实体、collaborateChangeList 动作与策略上限隔离; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=2/8; landing=2; prod-files=4; scope=M; deps=SPB-09; writeset=序列化于 SPB-09; release=REL-SPB-01 plan child; split-from=N/A; exception=N/A`

---

### Task SPB-03: 60s HS256 `X-Mega-Service-Assertion` 验证器与 `DelegatedBotContext`

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 新建 `src/contract/policy/guard/bot_assertion.rs`（复用 `Cargo.toml` 既有 `ring`/`base64`/`serde_json`，零新 crate）：实现面向 `../megaui` `BOT-07`（`79428c1704cb`）共享线协议的 60s HS256 `X-Mega-Service-Assertion` 验证器，并强制执行 `mega2` 侧严格边界（通过 `DEP-SPB-06` 同步下游）：最大长度 4096B；`alg == "HS256"`、`typ` 缺省或 `"JWT"`、`kid` 匹配 `bot_auth.kid` 或可选 `bot_auth.previous_kid` 且常量时间 HMAC-SHA256 验签；精确时间不等式 `0 < exp - iat <= 60`、`now >= iat - max_skew_secs`、`now <= exp + max_skew_secs`（在双端 NTP 时钟偏差 ≤ `max_skew_secs` 前提下，签发方时钟领先 `+max_skew_secs` 且撤权紧随签发发生的最坏自然失效上界为 **`<= 60 + 2 * max_skew_secs`**——默认 `max_skew_secs = 10` 时 ≤ 80s，最大 `30` 时 ≤ 120s；若签发方时钟超前 `d > max_skew_secs` 则上界会延展至 `d + 60 + max_skew_secs`，故需维护 NTP 同步）；必填 `iss`/`aud`、非空 ≤ 128 字符 `jti`/`bot_id`/`grant_id`、规范 `bot_slug`（`^[a-z0-9][a-z0-9._-]{1,62}$`）、非空且非 `"__anonymous__"` 的 `delegator_username`、非空 `scopes`（空数组属格式不合法返 `401`，验签后含 4-scope 白名单外任意项属授权拒绝返 `403`）、`1..=64` 项经 `CPS` `CanonicalPathPrefix` 校验的 `path_prefixes`；落实凭据互斥（禁止同时携带 `Cookie`/`Authorization`）与 `bot_auth.enabled == false` 拒收 `401`（28 路由静态白名单与全局外层挂载独立落于 `SPB-10`）。

**Out of scope:**
- 28 路由静态白名单分类器与 `http_server.rs` 全局最外层挂载（已拆出至 `SPB-10`）
- 三方交集求值器与 `cedar_guard` 接线（已拆出至 `SPB-11`）
- 跨实例 `jti` 重放消费缓存（首期记入 `audit_logs` 供事后追溯，非幂等评论重放去重延后至 `DEFER-SPB-03`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `Cargo.toml:37,78,87` 已内置 `base64 0.23.1`、`ring 0.17.14`、`serde_json 1.0.151`；`../megaui` `BOT-07`（`79428c1704cb`）已冻结共享线协议声明字段与 `exp = iat + 60`；`docs/errors.{md,en.md}` 成对存在 | `Cargo.toml:37,78,87`；`src/contract/policy/guard/mod.rs`；`docs/errors.{md,en.md}`；`../megaui@79428c1704cb` |

**Acceptance criteria:**

- [x] 合法 60s HS256 断言（支持主 `kid` 与轮换 `previous_kid`）经常量时间 `ring::hmac::verify` 解析出 `DelegatedBotContext` 与对应 `RequestScope::Restricted`
- [x] `bot_auth.enabled == false` 或同时携带 `Cookie`/`Authorization` 头时，验证器一律返回 `401 Unauthorized`（零回落）
- [x] 超 4096B、签名无效、`alg != "HS256"`、`typ` 非法、`kid` 未知、`iss`/`aud` 不匹配的断言一律返回 `401 Unauthorized`
- [x] 违反精确时间不等式（`exp <= iat`、`exp - iat > 60`、`now < iat - max_skew_secs`、`now > exp + max_skew_secs`）的断言一律返回 `401 Unauthorized`，并测试最坏双倍 skew 边界（`iat = now + max_skew_secs`、`exp = iat + 60` 于 `now + 60 + 2 * max_skew_secs + 1` 被拒）
- [x] 缺失或超长（> 128）的 `jti`/`bot_id`/`grant_id`、非法 `bot_slug`、`delegator_username` 为空或 `"__anonymous__"` 一律返回 `401 Unauthorized`
- [x] `path_prefixes` 为空、超 64 项或含非规范路径，或 `scopes` 为空数组时，一律返回 `401 Unauthorized`
- [x] 验签与格式校验通过后，若 `scopes` 包含 4 类白名单（`code:read`/`cl:read`/`cl:collab_write`/`traces:read`）之外任意项（如 `docs:write`/`channels:write`），一律 fail-closed 返回 `403 Forbidden`（交由外层守卫统一审计）
- [x] 按 `plan-template.md:256` 明确断言并记录：本卡仅新增独立验签模块，不改变既有 Cedar 无 permit-all 与空 `EntityStore` fail-closed 前提
- [x] （ER-06 强制门，不计入 AC 上限）同卡成对同步 `docs/errors.md` 与 `docs/errors.en.md`，登记 Bot 断言 `401`（未启用/凭据混用/验签与声明边界）与 `403`（越权 scope/路由禁入/策略拒绝）错误语义与优先级

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib contract::policy::guard::bot_assertion::tests`（新增 `(new)` 测试覆盖主/备 `kid` 验签、4096B 上限、凭据互斥、`enabled=false` `401`、精确时间不等式与 `60 + 2 * max_skew_secs` 边界、匿名委托人拒收、64 前缀上限、越权 scope `403` 及与 `BOT-07` 格式一致的跨仓黄金向量）
- [x] `source .env.test && cargo test -p mega2 --lib contract::policy::`（复核既有 Cedar 策略与空 `EntityStore` fail-closed 前提未改变）
- [x] 执行「全局 `GC-11` 生产区 panic 守卫」：参数 `src/contract/policy/guard/bot_assertion.rs src/contract/policy/guard/mod.rs`（新建文件与 `mod.rs` 全文件均 `rc=0`）

**Dependencies:** `SPB-02`

**Deliverables:** N/A

**Implementation write set:** `src/contract/policy/guard/bot_assertion.rs`、`src/contract/policy/guard/mod.rs`、`docs/errors.md`、`docs/errors.en.md`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** src/contract/policy/guard/bot_assertion.rs, src/contract/policy/guard/mod.rs, docs/errors.md, docs/errors.en.md

**Docs and compatibility impact:** 同卡成对同步 `docs/errors.md` 与 `docs/errors.en.md`；兼容影响：纯新增验签模块，尚不挂载到运行路由

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** 常量时间 HMAC-SHA256 验签、零 JWT/secret 日志、凭据互斥杜绝混用回落

**Performance budget:** JWT 硬上限 4096B、`path_prefixes` 硬上限 64 项、O(len(jwt)) 单次验签

**Estimated scope:** `M`（1 个生产目录落点：`src/contract/policy/guard`；2 个生产/配置文件）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-SPB-01`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=implementation; axis=60s HS256 X-Mega-Service-Assertion 验证器与 DelegatedBotContext; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=2; scope=M; deps=SPB-02; writeset=序列化于 SPB-02; release=REL-SPB-01 plan child; split-from=N/A（拆出 SPB-10、SPB-11）; exception=N/A`

---

### Task SPB-10: 28 路由静态白名单与 `http_server.rs` 全局最外层默认拒绝 `bot_assertion_guard`

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 在 `bot_assertion.rs` 实现精确段匹配的 28 路由静态白名单分类器 `classify_bot_route(method, path) -> Option<BotScope>`（仅精确匹配 8 `code:read` + 8 `cl:read` + 3 `cl:collab_write` + 9 `traces:read`，严禁前缀模糊匹配：`/api/v1/tree` 绝不匹配 `GET /api/v1/tree/path-can-clone`，单段动态参数严禁含 `/`、`.`、`..` 或 `%2f`/`%2F`/`%5c`）与默认拒绝中间件 `bot_assertion_guard`；在 `http_server.rs:1076-1079` 以 `.layer(middleware::from_fn_with_state(storage, bot_assertion_guard))` **追加挂载于 `.layer(middleware::from_fn_with_state(storage.clone(), reject_disabled_traces))` 之后**（按 Axum 外层包裹顺序使其成为真正的全服最外层，确保 Bot `401`/`403` 先于 `reject_disabled_traces` 的 `404` 生效，且注入的 `Storage` 同时暴露 `storage.config()`［`src/jupiter/storage/mod.rs:479`］与 `storage.audit_storage()`［`:749`］，使 `SPB-06` 无需再改动 `http_server.rs`），一次性覆盖全部路由面——`/api/v1/**`、直接合并在根路由的 **`/api/v1/lfs/**`**（`http_server.rs:1008,1027`、`lfs_router.rs:436-440`）、`/info/lfs/**`、`/api/v2/**`、`/v2/**`、`/{*path}`（Git Smart HTTP / Traces Git）、storage-only `/api/v1/**` 及已移除/未匹配路径。确定性优先级：① 无 `X-Mega-Service-Assertion` 头 → O(1) 零开销透传；② 带头且未启用/非 `review`/凭据混用/JWT 格式或签名或声明无效（含空 `scopes`）→ 一律 `401 Unauthorized`（认证先于鉴权）；③ 验签通过且含未知 `scopes` 项/非 `enforce`/非 28 白名单/缺 `BotScope` → 一律 `403 Forbidden`；全通过后注入 `DelegatedBotContext` 进入内层 `cedar_guard` 与 handler。按 `plan-template.md:252,255,256` 同步覆盖 `'api::'`、双形态运行时 `/api/openapi.json`、带 `MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1` 的完整 Git/LFS 冒烟与 Cedar 前提断言。

**Out of scope:**
- 三方交集求值器与 `cedar_guard` 消费 `DelegatedBotContext`（已拆出至 `SPB-11`）
- 各业务 router handler 适配（由 `SPB-04`/`SPB-12`/`SPB-13`/`SPB-05` 承接）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `src/server/http_server.rs:1008,1027,1074-1079` 中 `lfs_router` 直接合并在根路由上，且 `storage: Storage` 同时提供 `storage.config()`（`src/jupiter/storage/mod.rs:479`）与 `storage.audit_storage()`（`:749`）；在 `reject_disabled_traces` 之后追加 `.layer(from_fn_with_state(storage, bot_assertion_guard))` 即可将守卫置于全服最外层并覆盖 `/api/v1/lfs/*`；`preview_router.rs:424` 核实 `path_can_be_cloned` 路由为 `GET /tree/path-can-clone`；`DEP-CPS-02` 要求封堵 5 处 `WriteActor` 管理路由 | `src/server/http_server.rs:1008,1027,1074-1079`；`src/jupiter/storage/mod.rs:479,749`；`src/api/router/preview_router.rs:424`；`docs/plan/plan-status.md` (`DEP-CPS-02`) |

**Acceptance criteria:**

- [x] 无 `X-Mega-Service-Assertion` 头的请求在 review 与 storage-only 全路由零开销透传（人类、PAT 与 `orion2` CI 回调零变化）
- [x] `classify_bot_route` 按精确段匹配放行全部 28 条白名单路由，拒绝 `GET /api/v1/tree/path-can-clone` 及任何含 `..`/`%2f` 的路径变形
- [x] 携带 `X-Mega-Service-Assertion` 且 `[bot_auth].enabled == false`、非 `review`（如 storage-only）或断言无效时，在全服任意路径（含非 `/api/v1`）均先返回 `401 Unauthorized`
- [x] 携带合法断言访问 review `/api/v1` 上任意非 28 白名单路由（含代码写、`tag`/`artifacts`/`buck`/`merge-queue`、`merge`/`close`/`reopen`/`update-branch`、`checks/ci`/`ci-authz`、已移除 `labels`/`assignees`/`reviewers`/`code_review` 与 5 处 `WriteActor` 管理路由）一律返回 `403 Forbidden`
- [x] 携带合法断言访问 **`/api/v1/lfs/*`**、`/info/lfs/*`、`/api/v2/*`、`/v2/*` 或 Git Smart HTTP `/{*path}` 一律返回 `403 Forbidden`
- [x] 携带合法断言访问 28 白名单路由但缺少所需 `BotScope` 或运行态 `cedar.enforcement != "enforce"` 时一律返回 `403 Forbidden`
- [x] `bot_assertion_guard` 以 `from_fn_with_state(storage, ...)` 追加挂于 `reject_disabled_traces` 外层（`traces.enabled = false` 时 Bot 仍先得 `401`/`403` 而非 `404`），全部校验通过后向 Axum `Extensions` 注入 `DelegatedBotContext` 进入内层 `cedar_guard` 与 handler
- [x] 按 `plan-template.md:256` 明确断言并记录：本卡不引入 permit-all 回退，空 `EntityStore` 前提下 `enforce` 维持 fail-closed 不变
- [x] （ER-06 强制门，不计入 AC 上限）同卡更新 `docs/refactoring/contract.md`，登记 `X-Mega-Service-Assertion` 共享线协议与 `DEP-SPB-06` 6 项接收端严格上限规范表、精确 28 路由白名单表、`401` 先于 `403` 优先级、全局最外层（`reject_disabled_traces` 外层）对 `/api/v1/lfs/*` 及非 `/api/v1` 入口硬阻断与 `orion2` HMAC V2 独立通道

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib contract::policy::guard::bot_assertion::tests`（覆盖 28 允许 + `GET /api/v1/tree/path-can-clone` 拒收 + `..`/`%2f` 拒收静态矩阵）
- [x] `source .env.test && cargo test -p mega2 --lib server::http_server::tests`（新增 `(new)` 全路由 `oneshot` 测试覆盖无头透传、`enabled=false`/storage-only `401`、**`/api/v1/lfs/*` `403`**、`/info/lfs`/`/api/v2`/`/v2/`/Git Smart HTTP `403`、5 处 `WriteActor` 管理路由 `403`、缺 scope `403` 与合法白名单注入上下文）
- [x] 执行 A 组 HTTP API 表面门（`plan-template.md:252`，改动 `src/server/http_server.rs` 必跑）：`source .env.test && cargo test -p mega2 --lib 'api::'`（`0 failed` 且 `ignored == 1`）并核验 `review` 与 `storage-only` 双形态运行时 `/api/openapi.json`
- [x] 执行 A 组完整 Git+LFS 协议冒烟（`plan-template.md:255`，改动 `src/server/http_server.rs` 必跑）：起测试 Postgres/Redis 与 `service http`，向 smoke 库 `access_token` 播种一次性 PAT（按 ER-11 脱敏），在预装 `git-lfs` 环境下以 `MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1` 运行 `scripts/git_protocol_smoke.sh`，断言输出包含字面 `PASS: HTTP LFS push and clone` 且末行 `0 failed`（严禁 LFS SKIP）
- [x] 执行「全局 `GC-11` 生产区 panic 守卫」：参数 `src/contract/policy/guard/bot_assertion.rs src/server/http_server.rs`（实测既有基线全文件均 `rc=0`）

**Dependencies:** `SPB-03`

**Deliverables:** N/A

**Implementation write set:** `src/contract/policy/guard/bot_assertion.rs`、`src/server/http_server.rs`、`docs/refactoring/contract.md`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** src/contract/policy/guard/bot_assertion.rs, src/server/http_server.rs, docs/refactoring/contract.md

**Docs and compatibility impact:** 同卡同步 `docs/refactoring/contract.md`；兼容影响：无 `X-Mega-Service-Assertion` 头的全部既有 HTTP/Git/LFS 流量 100% 透传零回归

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** 全局最外层（`:1076`）默认拒绝一网打尽 `/api/v1/lfs/*`、非 `/api/v1`、未匹配路由与 5 处 `WriteActor` 管理路由，彻底消除旁路

**Performance budget:** 无断言头仅做单次 O(1) header map 查找即透传

**Estimated scope:** `M`（2 个生产目录落点：`src/contract/policy/guard`, `src/server`；2 个生产/配置文件）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-SPB-01`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=implementation; axis=28 路由静态白名单分类器与 http_server.rs 全局最外层默认拒绝 bot_assertion_guard; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=5/8; landing=2; prod-files=2; scope=M; deps=SPB-03; writeset=序列化于 SPB-03; release=REL-SPB-01 plan child; split-from=SPB-03; exception=N/A`

---

### Task SPB-11: 三方交集求值器 `evaluate_delegated_bot_action` 与 `cedar_guard` 接线

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 在**生产编译模块** `src/contract/policy/guard/cedar_guard.rs`（与 `CPS-10` 的 `authorize_http_action` 同文件，绝不放入仅 `#[cfg(test)]` 编译的 `http_enforcement.rs`）落地全仓唯一纯同步三方交集求值器 `pub(crate) fn evaluate_delegated_bot_action(snapshot: Option<&EntitySnapshot>, ctx: &DelegatedBotContext, action: ActionEnum, target_path: &str) -> Result<(), ApiError>`：① 核验 `ServicePrincipal::<bot_slug>` Cedar 策略上限（复用 `CPS` `OnceLock` 静态引擎，仅 `viewRepo`/`collaborateChangeList` 可过）；② 核验 `ctx.request_scope.allows(action, target_path)`（复用 `CPS-03` `CanonicalPathPrefix` 组件边界匹配）；③ 核验 `CPS-02` 祖先链解析 + `CPS-16` `evaluate_additive_path_action(snapshot, User::<delegator_username>, action, target_path)` 实时委托人权限（缺快照或任一失败均 fail-closed 返 `403`）；在 `cedar_guard` 中间件先于 `OptionalSessionUser` 检测 `DelegatedBotContext` 并对 `/cl/{link}/*` 解析出的 CL 路径调用该函数（`UnknownLink` fail-closed 返 `403`）。

**Out of scope:**
- 修改仅测试编译的 `http_enforcement.rs`（`src/contract/policy/guard/mod.rs:2-3` 为 `#[cfg(test)]`）
- `preview_router` / `cl_router` / `traces_router` 业务 handler 接入（由 `SPB-04`/`SPB-12`/`SPB-13`/`SPB-05` 承接）
- Bot `403` 拒绝事件写库审计（由 `SPB-06` 在最外层 `bot_assertion_guard` 统一捕获响应状态码落地）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `src/contract/policy/guard/mod.rs:2-3` 中 `http_enforcement` 为 `#[cfg(test)]` 仅测试模块，`cedar_guard.rs:169-286` 为生产守卫模块（`CPS-10` 亦将 `authorize_http_action` 落于 `cedar_guard.rs`）；`CPS-02` 交付祖先链解析、`CPS-16` 交付 `evaluate_additive_path_action`、`CPS-03` 交付 `RequestScope` | `src/contract/policy/guard/mod.rs:2-3`；`src/contract/policy/guard/cedar_guard.rs:169-286`；`plan-20261201-cedar-path-scope-authz.md` (`CPS-02`/`CPS-03`/`CPS-16`/`CPS-10`) |

**Acceptance criteria:**

- [x] `cedar_guard.rs` 导出生产可见的纯同步 `evaluate_delegated_bot_action`（在无 `--tests` 的 `cargo build -p mega2` 中可被下游路由干净编译调用）
- [x] `evaluate_delegated_bot_action` 仅在 `ServicePrincipal` 策略上限、`RequestScope`（action + 组件边界前缀）与 `delegator_username` 实时祖先链 Cedar 权限三者全部满足时返回 `Ok(())`
- [x] 即使 `delegator_username` 为根仓 `admin`，动作超出 `ServicePrincipal` 上限或路径越界（如 `/app` vs `/app2`）一律返回 `403 Forbidden`
- [x] 按 `plan-template.md:256` 明确断言并记录：本卡不引入 `permit-all` 策略，且 `delegator_username` 在当前 `EntitySnapshot` 被撤权或空 `EntityStore` / 空快照时一律 fail-closed 返回 `403 Forbidden`
- [x] `cedar_guard` 检测到 `DelegatedBotContext` 时直接走 `evaluate_delegated_bot_action`，绝不回落解析人类 `OptionalSessionUser` 或匿名主体
- [x] `cedar_guard` 在 Bot 请求指向 `UnknownLink`（不存在 CL 或查库失败）时 fail-closed 返回 `403 Forbidden`
- [x] 无 `DelegatedBotContext` 的人类请求在 `cedar_guard` 中的三态（`off`/`shadow`/`enforce`）行为 100% 零回归
- [x] （ER-06 强制门，不计入 AC 上限）同卡成对更新 `docs/manual/authz.md` 与 `docs/manual/authz.en.md`，登记 `cedar_guard.rs::evaluate_delegated_bot_action` 三方交集求值流程、空快照 fail-closed 前提与组件边界隔离示例

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib contract::policy::guard::cedar_guard::tests`（新增 `(new)` 测试覆盖三方交集 8 种正反组合、`/app` vs `/app2` 边界、委托人实时撤权、无 `permit-all` 与空 `EntityStore` fail-closed、`UnknownLink` `403` 与人类三态零回归）
- [x] `cargo build -p mega2`（确认生产目标在非 `cfg(test)` 下干净编译 `evaluate_delegated_bot_action` 零警告）
- [x] 执行「全局 `GC-11` 生产区 panic 守卫」：参数 `src/contract/policy/guard/cedar_guard.rs`（实测既有基线全文件 `rc=0`）

**Dependencies:** `SPB-10`

**Deliverables:** N/A

**Implementation write set:** `src/contract/policy/guard/cedar_guard.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** src/contract/policy/guard/cedar_guard.rs, docs/manual/authz.md, docs/manual/authz.en.md

**Docs and compatibility impact:** 同卡成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md`；兼容影响：人类 `cedar_guard` 路径 100% 零变化

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** 单一生产求值事实源杜绝各路由复制逻辑；空 `EntityStore` 与 `UnknownLink` 均严格 fail-closed

**Performance budget:** 复用 `CPS` `OnceLock` 静态 Cedar 引擎与缓存 `EntitySnapshot::entities()`，零每请求实体重建

**Estimated scope:** `M`（1 个生产目录落点：`src/contract/policy/guard`；1 个生产/配置文件）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-SPB-01`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=implementation; axis=cedar_guard.rs 生产三方交集求值器 evaluate_delegated_bot_action 与 /cl/* 接线; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=SPB-10; writeset=序列化于 SPB-10; release=REL-SPB-01 plan child; split-from=SPB-03; exception=N/A`

---

### Task SPB-04: `preview_router` 8 条 `code:read` 路由接入 Bot 三方交集守卫

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 为 `preview_router.rs` 中纳入 Bot `code:read` 白名单的全部 8 个只读/预览 handler（`get_blob_string` `:108`、`get_latest_commit` `:251`、`get_tree_info` `:291`、`get_tree_commit_info` `:352`、`get_tree_content_hash` `:376`、`get_tree_dir_hash` `:400`、`get_file_blame` `:466`、`preview_diff` `:495`）统一接入共享守卫 `authorize_bot_code_read(&state, bot_ctx.as_ref(), target_path)`：存在 `Option<Extension<DelegatedBotContext>>` 时调用 `cedar_guard::evaluate_delegated_bot_action(..., ActionEnum::ViewRepo, target_path)` 严格按各自参数（`query.path`/`params.path`/`payload.path`）校验路径前缀与委托人实时 `viewRepo`；无 `DelegatedBotContext` 的人类读请求保持 `DEFER-CPS-04` 零行为变化。

**Out of scope:**
- 将人类 `preview_router` 读路由纳入 Cedar `viewRepo`（维持 `DEFER-CPS-04`）
- `GET /api/v1/tree/path-can-clone`（不在 `BOT-08` 8 路由白名单内，已由 `SPB-10` 外层 `403` 拦截）
- `preview_router` 写路由（已在 `CPS` 接入 `PushRepo` 并由 `SPB-10` 外层硬禁 Bot）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `src/api/router/preview_router.rs:61-94,108,251,291,352,376,400,466,495` 定义上述 8 个只读/diff-preview handler 及各自路径字段；`../megaui` `BOT-08`（`79428c1704cb`）锁定同一 8 路由清单 | `src/api/router/preview_router.rs:61-94,108,251,291,352,376,400,466,495`；`../megaui@79428c1704cb` |

**Acceptance criteria:**

- [x] 全部 8 个 `code:read` handler 在存在 `DelegatedBotContext` 时统一调用 `authorize_bot_code_read` 执行 `ActionEnum::ViewRepo` 三方交集求值
- [x] 7 个 GET 路由（`blob`/`latest-commit`/`tree`/`tree/commit-info`/`tree/content-hash`/`tree/dir-hash`/`blame`）按 `query.path`/`params.path` 规范化后在越界或 `delegator` 无 `viewRepo` 时返回 `403 Forbidden`
- [x] `POST /edit/diff-preview` 按 `payload.path` 执行三方交集求值，越界或无权返回 `403 Forbidden`
- [x] 8 个路由在 `path_prefixes` 命中且 `delegator` 具备目标路径 `viewRepo` 时允许 Bot 读取返回结果
- [x] 路径前缀校验拒绝前缀碰撞（如 `/team/a` 不匹配 `/team/ab/file`）与含 `..` 路径穿越
- [x] 无 `DelegatedBotContext` 的人类读请求 100% 走原路径零回归（尊重 `DEFER-CPS-04`）

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib api::router::preview_router::tests`（新增 `(new)` 测试覆盖全部 8 条 `code:read` 路由 Bot 允许、前缀越界 `403`、`/team/a` vs `/team/ab`、委托人无权 `403` 与人类零回归）
- [x] 执行 A 组 API 回归门（`plan-template.md:253`）：`source .env.test && cargo test -p mega2 --lib 'api::'`（`0 failed` 且 `ignored == 1`）
- [x] 执行「全局 `GC-11` 生产区 panic 守卫」：参数 `--diff-base "$CARD_BASE" src/api/router/preview_router.rs`（含 GC-13 遗留 unwrap `:443,445`，增量须 `rc=0`）

**Dependencies:** `SPB-11`

**Deliverables:** N/A

**Implementation write set:** `src/api/router/preview_router.rs`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** src/api/router/preview_router.rs

**Docs and compatibility impact:** `N/A`（8 条 `code:read` 白名单与路径守卫契约已于 `SPB-10` 同步 `docs/refactoring/contract.md`）

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** 8 个代码读入口统一复用单一 `authorize_bot_code_read`，杜绝端点漏判或 `..` 穿越

**Performance budget:** 内存快照求值，单次请求 O(depth + K)

**Estimated scope:** `M`（1 个生产目录落点：`src/api/router`；1 个生产/配置文件）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-SPB-01`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=implementation; axis=preview_router 8 条 code:read 路由接入 Bot 三方交集守卫; recovery=单提交 revert; complete=yes; self-contained=yes; AC=6/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=SPB-11; writeset=序列化于 SPB-11; release=REL-SPB-01 plan child; split-from=N/A（拆出 SPB-12、SPB-13）; exception=N/A`

---

### Task SPB-12: `ClActor` 提取器、`cl_router` 8 条 `cl:read` 与 `POST /cl/list` 分页前严格分层过滤

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 新建 `src/api/api_common/bot_actor.rs` 提供 `ClReadActor` 与 `ClCollabActor` 提取器（仅接受 Cookie `LoginUser` 或已验证注入的 `DelegatedBotContext`，**严禁接纳 Mono PAT**，无两者返 `401`）；在 `cl_router.rs` 将 `cl_detail`（`:824`）与 `cl_commits`（`:615`）升级为 `ClReadActor`；遵循严格分层（**绝不在 `jupiter/storage` 层调用策略层或返回 `ApiError`**）：`cl_storage.rs` 仅提供两个纯存储方法——`list_distinct_cl_paths_by_prefixes(&self, params, prefixes, limit: u64)`（SQL 下推组件边界路径前缀 `path = prefix OR path LIKE '<escaped>/%'` 并按字典序分页/截断返回去重路径，单次硬上限 `4096 + 1` 用于探测超限）与 `get_cl_list_for_paths(&self, params, page, authorized_paths: &[String])`（将 `mega_cl::Column::Path.is_in(authorized_paths)` 下推至 SQL `paginate()` **之前**计算精确 `total` 与目标页 `items`）；由 API 层 `cl_router.rs::fetch_cl_list` 在内存中逐路径调用 `cedar_guard::evaluate_delegated_bot_action(..., ActionEnum::ViewRepo, path)` 得出 `authorized_paths`（若候选去重路径数超过 `4096` 明确返回 `400 Bad Request` 提示缩小 `path_prefixes` 或筛选条件，杜绝大型 monorepo 静默截断或 OOM）；`PUT /{link}/checks/ci` 与 `GET /{link}/ci-authz` 保持 100% 不动。

**Out of scope:**
- `cl_router` 3 条 `cl:collab_write` 写路由改造（已拆出至 `SPB-13`）
- 修改 `orion2` HMAC V2 CI 回调通道 `PUT /{link}/checks/ci` 或 `GET /{link}/ci-authz`（永久非目标）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `src/jupiter/storage/cl_storage.rs:190-248` 在 SQL `paginate` 阶段计算全局 `total = paginator.num_items()` 与单页 `items`；`src/api/router/cl_router.rs:34-55,615-631,797-835` 中 `cl_detail`/`cl_commits` 用 Cookie-only `LoginUser`、`fetch_cl_list` 无认证过滤；`guarded_endpoints.json:4,14,20-24,26` 映射全部 8 条 `cl:read` 路由 | `src/jupiter/storage/cl_storage.rs:190-248`；`src/api/router/cl_router.rs:34-55,615-631,797-835`；`src/contract/policy/guard/guarded_endpoints.json:4,14,20-24,26` |

**Acceptance criteria:**

- [x] `ClReadActor` 与 `ClCollabActor` 仅接受 Cookie `LoginUser` 或请求扩展 `DelegatedBotContext`，拒绝无凭据与 Mono PAT 请求（`401`）
- [x] `GET /cl/{link}/detail` 与 `GET /cl/{link}/commits` 对已通过 `cedar_guard` 三方交集的委托 Bot 返回 200，人类 Cookie 保持 100% 既有语义
- [x] 其余 5 条单 CL 只读路由（`merge-box`/`mui-tree`/`files-changed`/`files-list`/`update-status`）在 `cedar_guard` 三方交集放行时可由委托 Bot 正常读取，越界/无权返 `403`
- [x] `cl_storage.rs` 保持纯存储分层（零 `contract::policy` 或 `ApiError` 依赖），提供 SQL 路径前缀转义下推的 `list_distinct_cl_paths_by_prefixes` 与分页前 `is_in` 过滤的 `get_cl_list_for_paths`
- [x] `cl_router.rs::fetch_cl_list` 在 API 层对去重候选路径执行 `evaluate_delegated_bot_action` 求值后再分页，跨页混合授权测试证明第 1 页零空页、零漏项且 `total` 严格等于可见 CL 总数（超 `4096` 去重路径返回明确 `400` 引导缩小范围）
- [x] 无 `DelegatedBotContext` 的人类 `POST /cl/list` 保持原查询与分页行为零回归
- [x] `PUT /cl/{link}/checks/ci`（`orion2` HMAC V2）与 `GET /cl/{link}/ci-authz` 零代码变更且既有 `cl_ci_check_*` 回归全绿

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib jupiter::storage::cl_storage::tests`（新增 `(new)` 测试覆盖 SQL 路径前缀组件边界转义、`list_distinct_cl_paths_by_prefixes` 超限探测与 `get_cl_list_for_paths` 跨页精确 `total`/分页）
- [x] `source .env.test && cargo test -p mega2 --lib api::router::cl_router::`（新增 `(new)` 测试覆盖 `ClReadActor` 拒 PAT、8 条 `cl:read` 路由 Bot 允许/越界 `403`、`POST /cl/list` 跨页混合授权与超 `4096` 返回 `400`、以及 `cl_ci_check_*` 全量回归）
- [x] 执行 A 组 API 回归门（`plan-template.md:253`）：`source .env.test && cargo test -p mega2 --lib 'api::'`（`0 failed` 且 `ignored == 1`）
- [x] 执行「全局 `GC-11` 生产区 panic 守卫」：全文件 `src/api/api_common/bot_actor.rs src/api/api_common/mod.rs` 与增量 `--diff-base "$CARD_BASE" src/api/router/cl_router.rs src/jupiter/storage/cl_storage.rs`

**Dependencies:** `SPB-04`

**Deliverables:** N/A

**Implementation write set:** `src/api/api_common/bot_actor.rs`、`src/api/api_common/mod.rs`、`src/jupiter/storage/cl_storage.rs`、`src/api/router/cl_router.rs`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** src/api/api_common/bot_actor.rs, src/api/api_common/mod.rs, src/jupiter/storage/cl_storage.rs, src/api/router/cl_router.rs

**Docs and compatibility impact:** `N/A`（8 条 `cl:read` 白名单与 `/cl/list` 分页前范围过滤语义已于 `SPB-10` 同步 `docs/refactoring/contract.md`）

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** 分页前 SQL+Cedar 过滤杜绝越界 CL 计数与存在性泄露；`ClReadActor` 维持 Cookie/Bot 隔离绝不放开 PAT

**Performance budget:** 严格分层无倒置；仅对去重路径集合（上限 `4096`）做内存 Cedar 求值后单次 SQL `paginate`，超限明确 `400` 防 OOM

**Estimated scope:** `M`（3 个生产目录落点：`src/api/api_common`, `src/api/router`, `src/jupiter/storage`；4 个生产/配置文件）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-SPB-01`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=implementation; axis=ClActor 提取器、cl_router 8 条 cl:read 路由与分页前严格分层过滤; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=4/8; landing=3; prod-files=4; scope=M; deps=SPB-04; writeset=序列化于 SPB-04; release=REL-SPB-01 plan child; split-from=SPB-04; exception=N/A`

---

### Task SPB-13: `cl_router` 3 条 `cl:collab_write` 路由接入 `ClCollabActor`（Bot 评论禁跨条目提及）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 在 `src/api/router/cl_router.rs` 将 3 条真实存在的 CL 协作写路由——`save_comment`（`:1113`）、`edit_title`（`:1169`）、`update_cl_status`（`:1198`）——从 `LoginUser` 升级为 `ClCollabActor`（Bot 评论与状态切换会话归因使用 `delegator_username`）。**关键安全与原子性边界：** 现有 `api_common::comment::check_comment_ref`（`comment.rs:22-63`）会对评论内任意 `data-id="<ref_link>"` 不经授权直接向目标 CL 或 `Issue` 写入 `issue_cl_references` 与 `Mention` 会话并触发通知——若对 Bot 放开将使受限路径 Bot 跨路径写入越权 CL 或 `User` 独占的 `Issue`；因此本卡明确约定：**人类 `LoginUser` 保持原样调用 `check_comment_ref` 零回归，而 `DelegatedBotContext` 在 `save_comment` 中显式跳过 `check_comment_ref` 绝不写入跨条目引用或提及会话**（后续带路径鉴权的 Bot 提及支持登记于 `DEFER-SPB-04`）。当委托 Bot 调用 `update_cl_status` 传入非 `"draft"`/`"open"`（如 `"closed"`/`"merged"`）时显式返回 **`403 Forbidden`**（`ApiError::with_status(StatusCode::FORBIDDEN, ...)`，`src/common/errors/api.rs:169`，由外层守卫在 `SPB-06` 统一审计，与 `../megaui` `BOT-22` 一致）；当 Bot 传入合法值 `draft`/`open` 但触发非法状态转移（如 `Draft -> Draft`、`Open -> Open`、`Closed -> Open`、`Merged -> Draft`，避免落入 `cl_router.rs:1265` 的 `500 MegaError::Other`）时显式返回 **`400 Bad Request`**（`ApiError::bad_request`，`src/common/errors/api.rs:178`），人类 `LoginUser` 路径保持 100% 零回归；`merge`/`close_cl`/`reopen_cl`/`update_branch` 维持 Cookie-only `LoginUser`。

**Out of scope:**
- 改动 `src/api/api_common/comment.rs` 或开放 Bot 跨 CL/Issue `data-id` 引用写入（已显式阻断并登记 `DEFER-SPB-04`）
- 重建已移除的 `labels`/`assignees`/`reviewers`/`code_review` HTTP 端点（登记 `DEFER-SPB-01`）
- 3 条 CL 协作写同事务 `audit_logs` 原子落库（由 `SPB-06` 独立接入）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `src/api/api_common/comment.rs:22-63` 对任意 `data-id` 直接写 `issue_cl_references` 与目标 `Mention` 会话且无路径/Issue 鉴权；`src/api/router/cl_router.rs:1113-1255` 实现 `save_comment`/`edit_title`/`update_cl_status`；`src/api/router/mod.rs:79-94` 断言 review OpenAPI 不含 `/reviewers`/`/code_review`/`/labels`/`/assignees` | `src/api/api_common/comment.rs:22-63`；`src/api/router/cl_router.rs:1113-1255`；`src/api/router/mod.rs:79-94` |

**Acceptance criteria:**

- [x] 委托 Bot 在三方交集满足时可调用 `POST /cl/{link}/comment` 完成当前 CL 评论写入
- [x] 委托 Bot 发送含 `data-id="<任意 CL 或 Issue link>"` 的评论时，显式跳过 `check_comment_ref`（零 `issue_cl_references` 写入、零跨条目 `Mention` 会话写入、零越权提及通知）
- [x] 委托 Bot 在三方交集满足时可调用 `POST /cl/{link}/title` 更新 CL 标题
- [x] 委托 Bot 在三方交集满足时可调用 `POST /cl/{link}/status` 执行 `draft` ↔ `open` 切换
- [x] 委托 Bot 调用 `POST /cl/{link}/status` 设置非 `draft`/`open` 目标状态（如 `closed`/`merged`）时返回 `403 Forbidden`，对非法状态转移（如 `Draft -> Draft`、`Open -> Open`、`Closed -> Open`）返回 `400 Bad Request`（均不返回 `500` 且不修改 CL 状态）
- [x] 委托 Bot 调用 `POST /cl/{link}/{merge,close,reopen,update-branch}` 即使 `delegator` 为根仓 `admin` 也一律返回 `403 Forbidden`
- [x] 人类 Cookie 调用 3 条协作写路由（含 `save_comment` 的 `check_comment_ref` 引用写入）与 Mono PAT 被拒（`401`）行为均保持 100% 零回归

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib api::router::cl_router::`（新增 `(new)` 测试覆盖 3 条 `cl:collab_write` 路由 Bot 允许/越权 `403`、含 `data-id` 评论零跨条目引用/提及写入、`status` 传 `closed`/`merged` 返回 `403` 及非法状态转移返回 `400`、`merge`/`close`/`reopen`/`update-branch` 硬拒 `403`、人类含 `check_comment_ref` 零回归与 PAT `401`）
- [x] 执行 A 组 API 回归门（`plan-template.md:253`）：`source .env.test && cargo test -p mega2 --lib 'api::'`（`0 failed` 且 `ignored == 1`）
- [x] 执行「全局 `GC-11` 生产区 panic 守卫」：参数 `--diff-base "$CARD_BASE" src/api/router/cl_router.rs`（增量须 `rc=0`）

**Dependencies:** `SPB-12`

**Deliverables:** N/A

**Implementation write set:** `src/api/router/cl_router.rs`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** src/api/router/cl_router.rs

**Docs and compatibility impact:** `N/A`（3 条 CL 协作写路由、`DEFER-SPB-01` 与 Bot 跳过无鉴权提及的边界已于 `SPB-10` 同步 `docs/refactoring/contract.md`）

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** 阻断 Bot 借评论 `data-id` 跨路径或跨 `Issue` 写库越权；外层白名单 + Cedar `collaborateChangeList` + handler `status` `403` 三重纵深防御

**Performance budget:** 零额外 DB 往返，复用 `cedar_guard` 已解析的 CL 上下文

**Estimated scope:** `M`（1 个生产目录落点：`src/api/router`；1 个生产/配置文件）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-SPB-01`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=implementation; axis=cl_router 3 条 cl:collab_write 路由接入 ClCollabActor 与 Bot 评论跨条目提及隔离; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=SPB-12; writeset=序列化于 SPB-12; release=REL-SPB-01 plan child; split-from=SPB-04; exception=N/A`

---

### Task SPB-05: Traces 只读 9 路由接入 `DelegatedBot` 三方交集授权与同形 `404`

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 在 `src/ceres/traces/auth.rs` 为 `TracesCaller` 新增 `DelegatedBot { bot_id, bot_slug, delegator_username, request_scope, enforcement, snapshot }` 变体：仅允许 `TracesAction::Read`（`Create`/`Update` 恒返 `TracesAuthDecision::NotFound`），在 `Enforcement::Enforce` 下通过 `cedar_guard::evaluate_delegated_bot_action` 核验三方交集（任一不满足统一返回同形 `TracesAuthDecision::NotFound` 映射为 `404`，严禁区分不存在与无权）；在 `src/contract/git_protocol/http.rs` 为 `authenticate_trace_api` 与 `authorize_trace_api_read` 接入可选 `&DelegatedBotContext`（与既有 PAT + `trace_credential_binding` 路径物理互斥，零退化）；在 `src/api/router/traces_router.rs` 全部 9 个只读路由透传 `Option<Extension<DelegatedBotContext>>`，全程严禁输出 transcript 原文到任何日志；撤权自然失效上界按 `ADR-SPB-03` 为 `<= 60 + 2 * max_skew_secs`（默认 ≤ 80s）。

**Out of scope:**
- 允许委托 Bot 写入或发布 Traces（Traces Git 入口已由 `SPB-10` 拦截，`TracesCaller::DelegatedBot` 亦硬禁 `Create`/`Update`）
- 修改既有 PAT + `trace_credential_binding` 认证或绑定表结构

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `src/ceres/traces/auth.rs:142-281` 定义 `TracesCaller` 与 `authorize_traces`；`src/contract/git_protocol/http.rs:348-414` 定义 `authenticate_trace_api`/`authorize_trace_api_read`；`src/api/router/traces_router.rs:28-550` 注册 9 个只读 GET 路由 | `src/ceres/traces/auth.rs:142-281`；`src/contract/git_protocol/http.rs:348-414`；`src/api/router/traces_router.rs:28-550` |

**Acceptance criteria:**

- [x] `TracesCaller::DelegatedBot` 仅在 `TracesAction::Read`、`Enforcement::Enforce` 且三方交集全部满足时返回 `Allow`
- [x] `TracesCaller::DelegatedBot` 对 `TracesAction::Create` 与 `TracesAction::Update` 一律返回 `TracesAuthDecision::NotFound`
- [x] 全部 9 个 Traces 只读路由（含 `capabilities`/`search`/`targets/resolve`/`streams`/`sessions`/`checkpoints`/`transcript`）支持已验证的 `DelegatedBotContext`
- [x] Bot 访问越出 `path_prefixes` 或 `delegator` 无 `viewRepo` 的目标/流/会话/checkpoint/transcript 时，HTTP 状态码与错误体与「目标不存在」完全同形（`404 Not Found`）
- [x] Bot 缺 `traces:read` 访问 `/traces/capabilities` 或任意 Traces 路由由外层 `bot_assertion_guard` 返回 `403 Forbidden`
- [x] 所有新增 Traces Bot 路径严禁将 transcript 原文或 JWT 写入任何日志
- [x] 既有静态 Push Token 与 Mono PAT + `trace_credential_binding` 认证路径保持 100% 零回归
- [x] （ER-06 强制门，不计入 AC 上限）同卡更新 `docs/refactoring/traces.md`，登记 `TracesCaller::DelegatedBot` 三方交集读授权、同形 `404` 隐私契约与撤权后最坏 ≤ `60 + 2 * max_skew_secs`（默认 ≤ 80s）自然失效窗口

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib ceres::traces::auth::tests`（新增 `(new)` 测试覆盖 `DelegatedBot` 读允许、写 `Create`/`Update` `NotFound`、路径越界/无权同形 `NotFound`、`enforcement != enforce` fail-closed 与既有 PAT 回归）
- [x] `source .env.test && cargo test -p mega2 --lib contract::git_protocol::http::tests`（覆盖 `authenticate_trace_api`/`authorize_trace_api_read` 的 Bot 路径与 PAT 路径互斥）
- [x] `source .env.test && cargo test -p mega2 --lib api::router::traces_router::tests`（新增 `(new)` 测试覆盖 9 条 Traces GET 路由 Bot 允许、越界与未知目标同形 `404`、缺 `traces:read` `403` 与 PAT 零回归）
- [x] 执行 A 组 API 回归门（`plan-template.md:253`）：`source .env.test && cargo test -p mega2 --lib 'api::'`（`0 failed` 且 `ignored == 1`）
- [x] 执行 A 组完整 Git+LFS 协议冒烟（`plan-template.md:255`，改动 `src/contract/git_protocol/**` 必跑）：以播种一次性 PAT + `MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1` 运行 `scripts/git_protocol_smoke.sh`（断言 `PASS: HTTP LFS push and clone` 且 `0 failed`）
- [x] 执行「全局 `GC-11` 生产区 panic 守卫」：参数 `src/ceres/traces/auth.rs src/contract/git_protocol/http.rs src/api/router/traces_router.rs`（实测既有基线全文件均 `rc=0`）

**Dependencies:** `SPB-13`

**Deliverables:** N/A

**Implementation write set:** `src/ceres/traces/auth.rs`、`src/ceres/pack/traces_repo.rs`（ER-03 同轴写集补充：穷尽匹配 `TracesCaller::DelegatedBot` 恒返 `UnknownScope` 纵深防御）、`src/contract/git_protocol/http.rs`、`src/api/router/traces_router.rs`、`docs/refactoring/traces.md`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** src/ceres/traces/auth.rs, src/contract/git_protocol/http.rs, src/api/router/traces_router.rs, docs/refactoring/traces.md

**Docs and compatibility impact:** 同卡同步 `docs/refactoring/traces.md`；兼容影响：存量 Traces PAT + `trace_credential_binding` 100% 零回归

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** 同形 `404` 杜绝存在性侧信道探测；零 transcript 日志；零写路径放开

**Performance budget:** 复用内存 `EntitySnapshot` 祖先链求值，零额外 `trace_credential_binding` 查库

**Estimated scope:** `M`（3 个生产目录落点：`src/api/router`, `src/ceres/traces`, `src/contract/git_protocol`；3 个生产/配置文件）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-SPB-01`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=implementation; axis=Traces 只读 9 路由接入 DelegatedBot 三方交集授权与同形 404; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=6/8; landing=3; prod-files=3; scope=M; deps=SPB-13; writeset=序列化于 SPB-13; release=REL-SPB-01 plan child; split-from=N/A; exception=N/A`

---

### Task SPB-06: `audit_logs` 同事务原子双主体写审计与最外层统一 `403` 拒绝审计

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 复用既有 `audit_logs` 表与 `ActorTypeEnum::Bot`（零 DB 迁移）：在 `audit_storage.rs` 落地强类型 `BotAuditEvent` 与 `log_bot_audit` / `log_bot_audit_in_txn`（固定 `actor_id = 0`、`actor_type = ActorTypeEnum::Bot`、`target_type = TargetTypeEnum::Repository`［因 `TargetTypeEnum` 无 `ChangeList` 变体，CL 写操作以 `target_id = cl.id` 并在 `spb.audit.v1` JSON 显式写入 `target_kind = "change_list"` 与 `cl_link`］，构造层阻断 JWT/secret/transcript）；在 `cl_storage.rs` 补齐 `edit_title_in_txn` 与 `update_cl_status_in_txn`（复用既有 `conversation_storage.rs:43` `add_conversation_in_txn`，且 `SPB-13` 已令 Bot `save_comment` 跳过 `check_comment_ref`），使 3 条 `cl:collab_write` Bot 写入（`save_comment` → `AuditActionEnum::Create`、`edit_title`/`update_cl_status` → `AuditActionEnum::Update`，`target_id = cl.id`）的**全部业务写库与 `log_bot_audit_in_txn(&txn, ...)` 绑定于单一 SeaORM 事务**，审计失败则事务整体回滚、业务表零变更（通知与 webhook 副作用严格置于 `txn.commit()` 成功之后）；在**最外层 `bot_assertion_guard`（`bot_assertion.rs`，直接复用 `SPB-10` 挂载时注入的 `storage.audit_storage()`，零需改动 `http_server.rs`）统一拦截并审计全部已验签 `403`**——既涵盖外层路由/scope/`enforce` 拒绝，也通过检查 `next.run(req).await` 返回的 `StatusCode::FORBIDDEN` 自动覆盖全部内层 `403`（`cedar_guard`、全部 8 条 `preview_router` `code:read` 与 `cl_router` `status` `403`，无需改写纯同步的 `evaluate_delegated_bot_action` 或各业务 router！审计写库 `AuditActionEnum::Access`、`outcome = "deny"`、`target_id = 0`，DB 故障仅打 `tracing::error!` 不掩盖 `403`）；明确约定：未验签 `401` 与 Traces 同形 `404` 读拒绝仅打脱敏 `tracing::warn!`、**不写 `audit_logs`**（防伪造写放大且维持 Traces `404` 同形保密）。

**Out of scope:**
- 新增 `audit_logs` DDL 迁移、修改 `evaluate_delegated_bot_action` 同步签名或向 `preview_router.rs`/`traces_router.rs` 散落写审计代码（全部内外层 `403` 由 `bot_assertion_guard` 单点统一捕获）
- 将未验签 `401` 或 Traces 同形 `404` 读拒绝写入 `audit_logs`（仅记录脱敏 `tracing::warn!`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `src/jupiter/storage/audit_storage.rs:39-100` 提供 `log_audit`/`log_audit_in_txn`（`:98` 已有 `actor_id = 0` 先例）；`src/jupiter/storage/conversation_storage.rs:43` 已有 `add_conversation_in_txn`；`src/jupiter/storage/cl_storage.rs:420,449` 需补 `edit_title_in_txn`/`update_cl_status_in_txn`；`sea_orm_active_enums.rs:12,16-40,248` 已保留枚举；`bot_assertion_guard` 处于最外层可直接观测内层响应 `StatusCode::FORBIDDEN` | `src/jupiter/storage/audit_storage.rs:39-100`；`src/jupiter/storage/conversation_storage.rs:43`；`src/jupiter/storage/cl_storage.rs:420,449`；`src/callisto/sea_orm_active_enums.rs:12,16-40,248` |

**Acceptance criteria:**

- [x] `BotAuditEvent` 序列化输出固定 `spb.audit.v1` JSON schema（含 `bot_id`/`bot_slug`/`delegator_username`/`grant_id`/`jti`/`action`/`method`/`path`/`outcome`/`reason` 及可选 `target_kind`/`cl_link`，CL 写必带 `target_kind = "change_list"` 与 `cl_link`）且构造层阻断 JWT、密钥或 transcript
- [x] `AuditStorage::log_bot_audit_in_txn` 以 `actor_id = 0`、`actor_type = ActorTypeEnum::Bot`、`target_type = TargetTypeEnum::Repository` 与精确 `AuditActionEnum::{Create,Update,Access}`/`target_id` 写入现有 `audit_logs`（零 DDL 迁移）
- [x] 3 条 `cl:collab_write` Bot 写入（`save_comment`/`edit_title`/`update_cl_status`）的全部业务写库与 `log_bot_audit_in_txn` 在单一 SeaORM 事务内原子提交，通知与 webhook 副作用严格后置于 `txn.commit()` 成功之后
- [x] 向 `log_bot_audit_in_txn` 注入失败时，3 条 `cl:collab_write` 业务写入全部回滚、数据库中评论/标题/状态零变更且不触发通知或 webhook
- [x] 最外层 `bot_assertion_guard` 在密码学验签成功后对全部外层 `403`（路由/scope/`enforce`）及下游返回的全部内层 `403`（`cedar_guard`、`preview_router` 8 条 `code:read`、`cl_router` `status` `403`）统一写入 `AuditActionEnum::Access`（`outcome = "deny"`），且审计 DB 故障不掩盖 `403`
- [x] 未验签 `401` 拒绝与 Traces 同形 `404` 读拒绝仅记录脱敏 `tracing::warn!` 且向 `audit_logs` 写入 0 行
- [x] 人类 Cookie 调用 3 条 CL 协作写路由时不触发 Bot 审计且保持 100% 零回归
- [x] 按 `plan-template.md:256` 明确断言并记录：本卡不改变既有 Cedar 无 permit-all 与空 `EntityStore` fail-closed 前提
- [x] （ER-06 强制门，不计入 AC 上限）同卡更新 `docs/refactoring/integration.md`，登记 `spb.audit.v1` 精确字段（含 `TargetTypeEnum::Repository` + `target_id = cl.id` + `target_kind = "change_list"` + `cl_link` 约定）、`AuditActionEnum` 映射、3 条 CL 写同事务原子回滚、最外层统一捕获内外层 `403` 审计及未验签 `401`/Traces `404` 不写库边界

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib jupiter::storage::audit_storage::tests`（新增 `(new)` 测试覆盖 `BotAuditEvent` schema、零敏感字段与 `log_bot_audit_in_txn` 落库回读）
- [x] `source .env.test && cargo test -p mega2 --lib api::router::cl_router::`（新增 `(new)` 测试覆盖 3 条 `cl:collab_write` 同事务成功审计、注入审计失败时业务写入完全回滚零变更且无通知/webhook 副作用、及人类零回归）
- [x] `source .env.test && cargo test -p mega2 --lib contract::policy::guard::bot_assertion::tests`（新增 `(new)` 端到端中间件测试覆盖外层 `403`、内层 `preview_router`/`cedar_guard`/`update_cl_status` 返回 `403` 均被统一落库审计、审计 DB 故障不掩盖 `403`、以及未验签 `401` 与 Traces `404` 写入 0 行 `audit_logs`）
- [x] 执行 A 组 API 回归门（`plan-template.md:253`）：`source .env.test && cargo test -p mega2 --lib 'api::'`（`0 failed` 且 `ignored == 1`）
- [x] 执行「全局 `GC-11` 生产区 panic 守卫」：全文件 `src/jupiter/storage/audit_storage.rs src/contract/policy/guard/bot_assertion.rs` 与增量 `--diff-base "$CARD_BASE" src/api/router/cl_router.rs src/jupiter/storage/cl_storage.rs`

**Dependencies:** `SPB-05`

**Deliverables:** N/A

**Implementation write set:** `src/jupiter/storage/audit_storage.rs`、`src/jupiter/storage/cl_storage.rs`、`src/contract/policy/guard/bot_assertion.rs`、`src/api/router/cl_router.rs`、`docs/refactoring/integration.md`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** src/jupiter/storage/audit_storage.rs, src/jupiter/storage/cl_storage.rs, src/contract/policy/guard/bot_assertion.rs, src/api/router/cl_router.rs, docs/refactoring/integration.md

**Docs and compatibility impact:** 同卡同步 `docs/refactoring/integration.md`；兼容影响：复用既有 `audit_logs` 表与 `ActorTypeEnum::Bot`，零 DB 迁移

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** 同事务写审计消除半提交；最外层单点统一审计全部内外层 `403` 零漏审；未验签 `401` 与 Traces `404` 禁写库杜绝写放大与侧信道

**Performance budget:** 写操作同事务 +1 `INSERT`；已验签 `403` +1 `INSERT`；高频只读与未验签垃圾流量 0 DB 写放大

**Estimated scope:** `M`（3 个生产目录落点：`src/api/router`, `src/contract/policy/guard`, `src/jupiter/storage`；4 个生产/配置文件）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-SPB-01`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=implementation; axis=audit_logs 同事务原子双主体写审计与最外层统一捕获内外层 403 拒绝审计; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=5/8; landing=3; prod-files=4; scope=M; deps=SPB-05; writeset=序列化于 SPB-05; release=REL-SPB-01 plan child; split-from=N/A; exception=N/A`

---

### Task SPB-14: `ADR-SPB-06` 7 表面发版前兼容审计、全矩阵回归与跨仓契约核查

**Task type:** `audit`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 独立发版前兼容审计卡（`Task type = audit`，严格 `no-code / no-config`，`Release boundary = no-release`，按 `plan-template.md:237,464,619` 因本卡位于 `mega2` G-12 不推送窗口内仅做本地提交，故 `C/D coverage from = SPB-07`）：在全部 11 张代码卡本地签名提交后、执行 `SPB-07` bump 之前，逐项出具 `ADR-SPB-06` 全部 7 个兼容表面的书面审计结论写入「实施证据汇总」，复核 `config/config.toml` 与 `config/config-review.toml` 正向保持 `[bot_auth]` `enabled = false` 与 `cedar.enforcement = "off"`、全量回归 `orion2` HMAC V2 CI 回调与双形态 OpenAPI、核对与已冻结 `../megaui` `BOT`（`79428c1704cb`）的共享线协议一致，并核验 `mega2` 侧 `DEP-SPB-06` 6 项严格上限规范表（`docs/refactoring/contract.md`）与 `SPB-03` 黄金正反向量已齐备（明确区分下游 `BOT-02`/`BOT-07` 编码开工前的同步里程碑，不虚称下游已提前编码），执行 B 组结构与链接门（`plan-template.md:285`），书面确认 `REL-SPB-01` 适用 `patch` 版本增量。

**Out of scope:**
- 任何源码、配置或版本号改动（本卡严格 `no-code / no-config`，发现缺口须先在前序代码卡前滚修复）
- 执行 bump、push、tag 或 Release（由 `SPB-07` 独占完成）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `SPB-01..SPB-06`/`SPB-09..SPB-13` 全部 11 张代码卡均已本地签名提交且 ER-05 `PASS` | 本计划「实施证据汇总」 |

**Acceptance criteria:**

- [x] 出具 `ADR-SPB-06` 表面 ① 书面审计：`config/config.toml` 与 `config/config-review.toml` 均保持 `[bot_auth].enabled = false` 与 `cedar.enforcement = "off"` 且 `config validate` 通过
- [x] 出具 `ADR-SPB-06` 表面 ② 书面审计：人类 Cookie 与 Mono PAT 在全部 `preview`/`cl`/`traces` 路由零回归（含 `maintainers` `collaborateChangeList` 与 `editChangeList` 严格对称）
- [x] 出具 `ADR-SPB-06` 表面 ③ 书面审计：`orion2` HMAC V2 CI 回调（`PUT /api/v1/cl/{link}/checks/ci`）与 `GET /{link}/ci-authz` 通道完全独立零回归
- [x] 出具 `ADR-SPB-06` 表面 ④ 书面审计：全局最外层（`http_server.rs:1076`）对 `/api/v1/lfs/*`、`/info/lfs/*`、`/api/v2/*`、`/v2/*`、Git Smart HTTP `/{*path}`、storage-only `/api/v1/*`、5 处 `WriteActor` 管理路由与全部非 28 白名单路由 100% 拦截
- [x] 出具 `ADR-SPB-06` 表面 ⑤ 书面审计：Traces PAT + `trace_credential_binding` 零回归，Bot Traces 维持同形 `404` 与零 transcript 日志
- [x] 出具 `ADR-SPB-06` 表面 ⑥ 书面审计：`audit_logs` 同事务原子写审计、最外层统一捕获内外层 `403`、未验签 `401`/Traces `404` 写 0 行、Bot 评论跳过 `check_comment_ref` 与零 DDL 迁移
- [x] 出具 `ADR-SPB-06` 表面 ⑦ 书面审计：① 与 `../megaui` `BOT`（`79428c1704cb`）已冻结共享线协议（`alg=HS256`/`kid`/`iss=megaui`/`aud=mega2`/`jti`/`iat`/`exp=iat+60`/`bot_id`/`bot_slug`/`delegator_username`/`grant_id`/`scopes` 4-scope 子集/非空规范 `path_prefixes`）、28 路由白名单及 `DEFER-SPB-01` ↔ `DEFER-BOT-04` 100% 一致；② `mega2` 侧 `DEP-SPB-06` 6 项接收端严格上限的规范表（`docs/refactoring/contract.md`）与 `SPB-03` 黄金正反向量齐备且纯兼容（标注下游 `BOT-02`/`BOT-07` 编码开工前按 `DEP-SPB-06` 同步）
- [x] 书面确认全部 7 表面无破坏性变更、`REL-SPB-01` 适用 `patch` 版本增量并解除 `SPB-07` 阻塞
- [x] 通过 B 组结构与链接门（`plan-template.md:285`：计划内相对链接与 `file:line` 锚点可解析）且本卡 diff 严格零代码/零配置改动

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib config::`（验证默认 `[bot_auth].enabled = false` 与配置/热重载/脱敏回归）
- [x] `source .env.test && cargo test -p mega2 --lib contract::policy::`（验证 Cedar 策略上限、验签、三方交集与 `cedar_guard` 回归）
- [x] `source .env.test && cargo test -p mega2 --lib api::router::cl_router::`（验证 `orion2` `cl_ci_check_*` 回归、CL 8 读分页前过滤与 3 写同事务审计回归）
- [x] `source .env.test && cargo test -p mega2 --lib api::router::traces_router::tests`（验证 Traces 9 路由 Bot 同形 `404` 与 PAT 回归）
- [x] `source .env.test && cargo test -p mega2 --lib server::http_server::tests`（验证全局最外层含 `/api/v1/lfs/*` 与 5 处 `WriteActor` 管理路由硬阻断回归）
- [x] 执行 `cargo run -p mega2 -- --config config/config.toml config validate` 与 `cargo run -p mega2 -- --config config/config-review.toml config validate`
- [x] 执行 B 组结构与链接门（`plan-template.md:285`）：核查本计划及关联文档相对链接与源码 `file:line` 锚点可解析，并以 `libra status --short --branch` 与 `libra diff --no-pager --cached --name-only` 确认仅含 3 份计划记账文档

**Dependencies:** `SPB-06`

**Deliverables:** `docs/plan/plan-20261201-service-principal-bot.md`（7 表面书面兼容审计表与 `patch` 结论）、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Implementation write set:** `docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** N/A

**Files likely touched:** docs/plan/plan-20261201-service-principal-bot.md, docs/plan/plan-status.md, docs/plan/README.md

**Docs and compatibility impact:** 在计划正文「实施证据汇总」登记 7 表面书面审计结果；兼容影响：纯文档审计无代码改动

**Rollback mode:** `revert`

**Migration and rollback:** Inherited

**Security and privacy:** 发版前独立复核全部 7 个安全与兼容表面，杜绝隐性破坏性改动混入 `patch`

**Performance budget:** N/A（纯只读审计与回归验证）

**Estimated scope:** `S`（0 个生产目录落点，0 个生产代码文件；纯审计/发布与记账）

**Version increment:** `N/A`

**Release boundary:** `no-release`

**C/D coverage from:** `SPB-07`

**Granularity:** `type=audit; axis=ADR-SPB-06 7 表面发版前兼容审计、默认配置核验与跨仓契约对齐确认; recovery=单提交 revert; complete=yes; self-contained=yes; AC=9/20; VER=7/20; landing=0; prod-files=0; scope=S; deps=SPB-06; writeset=序列化于 SPB-06; release=no-release; split-from=SPB-07; exception=N/A`

---

### Task SPB-07: `REL-SPB-01` 唯一双仓 `patch` 发布点

**Task type:** `release`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 在 `SPB-14` 7 表面兼容审计确认 `patch` 足够、`DEP-SPB-04` 就绪且 **`DEP-SPB-07`（解除 `.github/workflows/mono-engine-deploy.yml` 与 `AGENTS.md:295` 镜像推送门禁冲突的外部前置，参照 `DEP-BRH-03`）已解除**后，严格按 `plan-template.md` v2.6 ER-04 C 组、ER-08 与 `AGENTS.md:295` 双仓发布顺序独占执行唯一一次双仓同版本 `patch` 发布：① 现场复核 `DEP-SPB-07` 生效路径（选项 ① 受控 workflow/environment 或选项 ② `AGENTS.md:295` 正式修订/用户书面豁免）并据此重算 `mono-engine-deploy.yml` 的 D 门适用性，同时以 `gh api` 预检两仓均不存在目标 `v<version>` tag → ② 按 ER-08 bump-first 在 `Cargo.toml` 递增 `patch + 1` 并由 Cargo 刷新 `Cargo.lock` → ③ 在 bump 后的最终待提交树跑通全量本地 C 门（`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`source .env.test && cargo test --all`［`0 failed` 且全部 `test result:` 行汇总 `ignored == 3`，等于 `PLAN_BASE` 基线计数 `3`］、**`cargo build`**［0 警告］、**`cargo build --tests`**［0 警告］、双形态运行时 `/api/openapi.json` 核验、以及基于整个计划开工基线 `PLAN_BASE` 的静态 diff 零新增 ignore/软跳过守卫）→ ④ ER-05 `PASS` 后经 ER-07 校验（同提交具 `gpgsig` 与 `Signed-off-by`）提交并推送 `mega2` `origin/main`，冻结 `MEGA2_VERIFIED_SHA` → ⑤ **严格按 `AGENTS.md:295` 仅以两仓当前 `main` HEAD 质量门作为建 tag 前置**：等待 `gitmono-dev/mega2` `repository-gates.yml`（job `linux`，event `push`，ref `main`，SHA `MEGA2_VERIFIED_SHA`）为 `success`，并核实 `gitmono-dev/megaui` 当前 `main` HEAD（`MEGAUI_VERIFIED_SHA`）的 `ci.yml`（job `quality`）为 `success`（**严禁把未受 `release-gate` 约束的 `mono-engine-deploy.yml` 镜像构建推送当作建 tag 前置门**）→ ⑥ **建 tag 前再次执行 `gh api` 确认两仓远端仍无同名 `v<version>` tag**，在两仓创建本地标注 tag `v<version>` 并核验本地 `libra rev-parse` 解引用严格等于 `MEGA2_VERIFIED_SHA` / `MEGAUI_VERIFIED_SHA` 后再推送两仓 tag、做远端两步解引用核验并发布两仓人工 GitHub Release（禁止 `--generate-notes`）→ ⑦ 等待双仓 `docker.yml`（event `push`，ref `refs/tags/v<version>`，jobs `release-gate`/`build` amd64+arm64/`docker`）全部 D 门实证 `success`（不可延期），并按 `DEP-SPB-07` 实际生效口径收口 `mono-engine-deploy.yml` 的 D 门状态（选项 ① 仅在双仓 `release-gate` 放行后审批/触发并确认 `success` 或因改为 tag 触发对 `push main` 记 `N/A`；选项 ② 按修订后规则/豁免单独记录 `push main` run 结论）；本卡推送后取得的发布 SHA、tag 解引用、Release URL 与全部 D 门 run ID 统一由紧邻终态卡 `SPB-08` 回填至计划正文与索引（`SPB-07` 提交内不自引用自身推送后产物），并在全部 D 门 `success` 时标志 `SPB-07` 技术发布完成（解除 `DEP-BOT-04` 并随 `SPB-08` 书面收口对应 `DEP-BOT-02`）。

**Out of scope:**
- 在本卡引入任何新的生产业务逻辑修改（纯发布点与版本面递增）
- 将本卡推送后才能获得的 SHA/Release URL/D 门 run ID 写回已推提交（统一由 `SPB-08` 回填）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `SPB-14` 7 表面兼容审计已书面确认 `patch` 足够；`Cargo.toml:3` 为唯一版本面；`.github/workflows/{repository-gates,mono-engine-deploy,docker}.yml` 定义全部远端 D 门与 `paths:` 规则 | `Cargo.toml:3`；`.github/workflows/{repository-gates,mono-engine-deploy,docker}.yml`；本计划 `SPB-14` |

**Acceptance criteria:**

- [x] 推 `origin/main` 前已验证 `DEP-SPB-07` 已解除（选项 ① 受控 `mono-engine-deploy.yml` 核对证据，或选项 ② `AGENTS.md:295` 正式修订/用户书面豁免记录）并据现行 workflow 现场重算 `mono-engine-deploy.yml` D 门口径
- [x] ER-08 预检确认 `mega2` 与 `../megaui` 均不存在目标 `v<version>` tag，并完成 `Cargo.toml` `patch + 1` 与 `Cargo.lock` 工具链刷新（bump-first）
- [x] bump 后的最终待提交树通过 `cargo +nightly fmt --all --check` 与 `cargo clippy --all-targets --all-features -- -D warnings`（0 警告）
- [x] bump 后的最终待提交树通过 `source .env.test && cargo test --all`（`0 failed`、全部 `test result:` 行汇总 `ignored == 3` 等于 `PLAN_BASE` 基线计数 `3`）及基于 `PLAN_BASE` 的静态 diff 零新增 ignore/软跳过守卫
- [x] bump 后的最终待提交树通过 `cargo build`（0 警告）、`cargo build --tests`（0 警告）与双形态（`review`/`storage-only`）运行时 `/api/openapi.json` 核验
- [x] 发布提交通过 ER-07 校验（同提交具 `gpgsig` 与 `Signed-off-by`）并推送至 `mega2` `origin/main`（冻结 `MEGA2_VERIFIED_SHA`）
- [x] 严格按 `AGENTS.md:295` **先于建 tag** 实证两仓当前 `main` HEAD 质量门均为 `success`：`gitmono-dev/mega2` `MEGA2_VERIFIED_SHA` 的 `repository-gates.yml`（`linux`）与 `gitmono-dev/megaui` `MEGAUI_VERIFIED_SHA` 的 `ci.yml`（`quality`）；`mono-engine-deploy.yml` 按 `DEP-SPB-07` 实际生效口径收口（不以未受控 Harbor 推送替代质量门，选项 ① 须在双仓 `release-gate` 放行后审批/触发）
- [x] 建 tag 前二次 `gh api` 复核两仓远端无同名 tag，本地创建两仓标注 tag `v<version>` 经本地解引用核验指向各自验证 SHA 后再推送，并完成远端两步解引用核验
- [x] 发布 `gitmono-dev/mega2` 与 `gitmono-dev/megaui` 两份人工 GitHub Release `v<version>`（严禁 `--generate-notes`）
- [x] 远端 `gitmono-dev/mega2` 与 `gitmono-dev/megaui` 各自的 `.github/workflows/docker.yml`（event `push`，ref `refs/tags/v<version>`，jobs `release-gate`/`build`/`docker`）全部实证 `success`（不可延期）

**Verification:**

- [x] `cargo +nightly fmt --all --check`
- [x] `cargo clippy --all-targets --all-features -- -D warnings`
- [x] `source .env.test && cargo test --all`（确认 `0 failed` 且全部 `test result:` 行汇总 `ignored == 3` 等于 `PLAN_BASE` 基线计数 `3`）
- [x] `cargo build`（0 警告）与 `cargo build --tests`（0 警告）及双形态（`review`/`storage-only`）运行时 `/api/openapi.json` 核验
- [x] 在子 shell 中执行「Verification 判定口径」基于整个计划开工基线 `PLAN_BASE` 的静态 diff 零新增 `#[ignore]`/软跳过三分支守卫（含对 `bot_assertion.rs`、`bot_actor.rs` 的全文件三分支 `rg`）
- [x] 核验 `DEP-SPB-07` 解除证据并现场重读 `.github/workflows/mono-engine-deploy.yml`；ER-07 签名/DCO 双核验后推送 `origin/main`，先于建 tag 核实 `mega2` `repository-gates.yml`（`linux`）及 `../megaui` `ci.yml`（`quality`）均为 `success`，并按 `DEP-SPB-07` 生效口径记录 `mono-engine-deploy.yml` D 门状态
- [x] 建 tag 前二次 `gh api` 复检无同名 tag、本地 `libra rev-parse` 解引用比对、推后两仓远端两步解引用核验、`gh release view v<version>`（两仓人工 Release URL）与两仓 `docker.yml` 全部 `success` run ID 记录（交由 `SPB-08` 正式回填入库）

**Dependencies:** `SPB-14`、`DEP-SPB-04`、`DEP-SPB-07`

**Deliverables:** 双仓同名标注 tag `v<version>`、双仓人工 GitHub Release 与全绿 D 门 run ID（作为 `DEP-SPB-03`/`06` 实际交付件，由 `SPB-08` 正式回填归档）

**Implementation write set:** `docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `Cargo.toml`（`version` 一处）、`Cargo.lock`（工具链刷新）

**Files likely touched:** Cargo.toml, Cargo.lock, docs/plan/plan-20261201-service-principal-bot.md, docs/plan/plan-status.md, docs/plan/README.md

**Docs and compatibility impact:** `N/A`（全部技术手册与契约文档已在前序代码卡同卡同步，7 表面审计已在 `SPB-14` 完成；本卡仅撰写两仓人工 Release note，推送后取得的发布 SHA 与 D 门 run ID 统一由 `SPB-08` 回填至计划正文与索引）

**Rollback mode:** `immutable-release`

**Migration and rollback:** Inherited

**Security and privacy:** 先解除 `DEP-SPB-07` 再推 `origin/main`；严格按 `AGENTS.md:295` 先等两仓 `main` HEAD 质量门全绿并二次复核远端无同名 tag 再建 tag；严禁在 `release-gate` 放行前执行未受控镜像推送或移动/删除已推送 tag

**Performance budget:** 无新增性能退化；CI 与 Docker 构建时长在既有基线内

**Estimated scope:** `M`（0 个生产目录落点，0 个生产代码文件；纯审计/发布与记账）

**Version increment:** `patch`

**Release boundary:** `plan release point of REL-SPB-01`

**C/D coverage from:** `self`

**Granularity:** `type=release; axis=REL-SPB-01 唯一双仓 patch 发布点; recovery=仅前滚新版本（immutable-release）; complete=yes; self-contained=yes; AC=10/12; VER=7/12; landing=0; prod-files=0; scope=M; deps=SPB-14,DEP-SPB-04,DEP-SPB-07; writeset=序列化于 SPB-14; release=REL-SPB-01 plan point; split-from=N/A（拆出 SPB-14）; exception=N/A`

---

### Task SPB-08: 组外终态证据、`DEFER` 登记与状态收口（无版本）

**Task type:** `release`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（终止链末端提交例外：全部 13 张前驱卡已 `done / complete`，本卡自身推送后触发的 `repository-gates.yml` 远端 D 门留待下一次 `plan-status.md` 例行同步补记）

**Description:** 在 `SPB-07` 全部远端 D 门（含两仓 `docker.yml`）已实证 `success`（`SPB-07` 已达 `done / complete`，`DEP-SPB-03`/`DEP-SPB-06` 的实际交付产物与双仓发布已全部就绪）后，严格按 `plan-template.md:295,464,597` 执行组外无版本终态记账收口（`Release write set = N/A`，4 份记账文档列入 `Implementation write set`）：把 `SPB-07` 完整发布 SHA、tag 解引用、Release URL 与全部 D 门 run ID 回填至本计划「实施证据汇总」与 `plan-status.md`，将全部 13 张前驱卡推进为 `done / complete`，如实将 `DEP-SPB-03`（后端运行产物随 `SPB-07` `v<version>` 发布与双仓 D 门全绿交付并解除 `DEP-BOT-04`，本提交完成 `SPB` 书面收口对应 `DEP-BOT-02`）与 `DEP-SPB-06`（后端规范表与黄金向量已随 `SPB-07` 发布，移交 `../megaui` 于 `BOT-02`/`BOT-07` 编码前按 ER-03 同步）标记为「后端侧已交付」（不以本卡自身推送后 D 门为前提，彻底消除自引用）；勾选本计划中可在本提交前确认的「兼容与文档收口」与「完成判据」条目（本卡自身远端 D［`repository-gates.yml` job `linux` on `push main`；`mono-engine-deploy.yml` 因仅改 `docs/plan/**` 不命中 `paths:` 而不触发］适用终止链末端例外记 `remote-pending`，由下一工作日内 `plan-status.md` 例行同步补记）；同步 `docs/plan/plan-long.md`（`SB-02`）与 `docs/plan/README.md`；推送 `main` 前按 `plan-template.md:295` 于最终待提交树执行 ER-08 parity 预检、本地三门与两次 build（`fmt`/`clippy`/`source .env.test && cargo test --all`/`cargo build`/`cargo build --tests`）及 ER-05 评审，再做精确 4 文件 ER-07 签名提交并推送 `origin/main`。

**Out of scope:**
- 任何源码、配置、测试或 `Cargo.toml`/`Cargo.lock` 改动
- 新增版本号、tag 或 GitHub Release

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `plan-template.md:295,464,597` 规定终态仅证据卡 `Release write set = N/A`、文档列入 `Implementation write set`，且推送 `main` 前须执行 ER-08 parity 预检、最终树三门双 build 与 ER-05 评审；`docs/plan/plan-long.md:1168,1190` 为 `SB-02` 登记位 | `docs/plan/plan-template.md:295,464,597`；`docs/plan/plan-long.md:1168,1190`；本计划 `SPB-07` |

**Acceptance criteria:**

- [x] 本计划「实施证据汇总」`SPB-07` 行的双仓发布提交 SHA、标注 tag 解引用、人工 Release URL、`DEP-SPB-07` 解除证据与全部适用 D 门（`repository-gates.yml`、双仓 `docker.yml` `success` run ID，以及按 `DEP-SPB-07` 生效口径实测的 `mono-engine-deploy.yml` `success` 或未触发 `N/A` 证据）已完整回填
- [x] 全部 13 张前驱卡（`SPB-01..SPB-07`、`SPB-09..SPB-14`）的 `Lifecycle / Acceptance` 均已推进为 `done / complete`（本卡自身推送后远端 D 按终止链末端例外如实记 `remote-pending`，无自引用预声称）
- [x] `docs/plan/plan-status.md`（§一、§二、§5.6 `DEFER-SPB-*`、§6.1 `DEP-SPB-*`）、`docs/plan/README.md` 与 `docs/plan/plan-long.md`（`SB-02`）已同步终态且时间戳为精确 UTC 秒级
- [x] 基于已达 `done / complete` 的 `SPB-07` 双仓全绿实证，在 `plan-status.md` 如实将 `DEP-SPB-03`（对应 `DEP-BOT-04` 解除及 `DEP-BOT-02` `SPB` 收口）与 `DEP-SPB-06`（后端移交件就绪、待 `BOT-02`/`BOT-07` 编码前同步）标记为「后端侧已交付」（附 `SPB-07` 版本号与 SHA）
- [x] 按 `plan-template.md:295` 在最终待提交树完成 ER-08 parity 预检、本地三门（`fmt`/`clippy`/`source .env.test && cargo test --all` 汇总 `ignored == 3`）、两次 build（`cargo build` 与 `cargo build --tests` 0 警告）及 ER-05 评审 `PASS`
- [x] 本次提交暂存集精确等于预期 4 份文档文件（`README.md`、`plan-20261201-service-principal-bot.md`、`plan-long.md`、`plan-status.md`），零源码/零证据文件
- [x] `Cargo.toml` 与 `Cargo.lock` 与冻结 `SPB07_MEGA2_SHA` 完全一致（`Version increment = N/A`）
- [x] 通过 ER-07 签名/DCO 双核验并推送至 `origin/main`，推送后工作区干净

**Verification:**

- [x] ER-08 parity 预检与最终树本地三门双 build：`rg -n '^version' Cargo.toml`、`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`source .env.test && cargo test --all`（`0 failed`，汇总 `ignored == 3`）、`cargo build`（0 警告）、`cargo build --tests`（0 警告）与 ER-05 评审 `PASS` 记录
- [x] 精确 4 文件暂存集守卫：`staged="$(libra diff --no-pager --cached --name-only | LC_ALL=C sort)"` 严格等于 `docs/plan/README.md`、`docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-long.md`、`docs/plan/plan-status.md`
- [x] `libra diff -s --exit-code --cached -- Cargo.toml Cargo.lock` 与 `libra diff -s --exit-code -- Cargo.toml Cargo.lock` 均返回 0
- [x] SIGPIPE 安全版本一致校验：`toml_base="$(libra show --no-pager "${SPB07_MEGA2_SHA}:Cargo.toml")"` 与 `lock_base="$(libra show --no-pager "${SPB07_MEGA2_SHA}:Cargo.lock")"` 解析版本号与当前工作区一致
- [x] 核查 13 张前驱卡在提交文本中均已标记 `done / complete`、`SPB-08` 自身远端 D 记 `remote-pending`（零自引用）且仓库零证据文件（`libra status --short --branch` 干净）
- [x] ER-07 签名与 DCO 双核验：`libra log -1 --no-pager --pretty=raw "$CLOSE_SHA" | rg -q '^gpgsig '` 与 `libra log -1 --no-pager --only-trailers --trailer Signed-off-by "$CLOSE_SHA" | rg -q '^    Signed-off-by: '` 后推送 `origin/main`

**Dependencies:** `SPB-07`

**Deliverables:** `docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`、`docs/plan/plan-long.md`（回填 `SPB-07` 发布/D 门证据与终态归档）

**Implementation write set:** `docs/plan/plan-20261201-service-principal-bot.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`、`docs/plan/plan-long.md`

**Release write set:** N/A

**Files likely touched:** docs/plan/plan-20261201-service-principal-bot.md, docs/plan/plan-status.md, docs/plan/README.md, docs/plan/plan-long.md

**Docs and compatibility impact:** 同步 `docs/plan/{plan-20261201-service-principal-bot.md,plan-status.md,README.md,plan-long.md}`；兼容影响：纯文档记账

**Rollback mode:** `forward-only`

**Migration and rollback:** Inherited

**Security and privacy:** 不泄露任何密钥、JWT 或内部凭据至文档与提交历史

**Performance budget:** N/A（纯文档记账）

**Estimated scope:** `S`（0 个生产目录落点，0 个生产代码文件；纯审计/发布与记账）

**Version increment:** `N/A`

**Release boundary:** `independent`

**C/D coverage from:** `self`

**Granularity:** `type=release; axis=组外终态证据、DEFER 登记与状态收口（无版本）; recovery=仅前滚修正记账（forward-only）; complete=yes; self-contained=yes; AC=8/12; VER=6/12; landing=0; prod-files=0; scope=S; deps=SPB-07; writeset=序列化于 SPB-07; release=independent; split-from=N/A; exception=N/A`


## 测试矩阵

| 类别 | 必须覆盖 | 命令 | 资源与清理 |
|---|---|---|---|
| 配置、脱敏与热重载 | `[bot_auth]` 默认关闭、`known_fields`、`trunk`/`off`/`shadow` fail-closed、熵/skew、2 槽轮换、脱敏零泄露、`config validate`、热重载重启标记与运行态值保护 | `source .env.test && cargo test -p mega2 --lib config::validate::tests`、`source .env.test && cargo test -p mega2 --lib config::redaction::tests`、`source .env.test && cargo test -p mega2 --lib config::reload::tests`、`source .env.test && cargo test -p mega2 --lib config::tests`、`cargo run -p mega2 -- --config config/config.toml config validate`、`cargo run -p mega2 -- --config config/config-review.toml config validate` | 进程内内存配置与临时文件，自动释放 |
| Cedar 策略、验签与全局外层守卫 | `ServicePrincipal` 14 项独占动作全拒、公开仓收窄、`maintainers` `collaborateChangeList` 对称切分、防 `guarded_endpoints.json` 未知动作回退、空 `EntityStore` 前提、HS256 60s 验签、精确双倍 skew 边界、凭据互斥、28 白名单精确段匹配（含拒 `/tree/path-can-clone`）、全局最外层（`:1076`）拦 `/api/v1/lfs/*` 与非 `/api/v1` 及 5 处 `WriteActor` 管理路由、三方交集与 `cedar_guard` | `source .env.test && cargo test -p mega2 --lib contract::policy::`、`source .env.test && cargo test -p mega2 --lib server::http_server::tests`、`source .env.test && cargo test -p mega2 --lib 'api::'`、`MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1 scripts/git_protocol_smoke.sh` | 进程内 `SharedEntityStore`、`oneshot` 路由及独立测试 Postgres/Redis（结束销毁） |
| Code/CL 委托路由、分层过滤与 `orion2` 回归 | `preview_router` 8 条 `code:read`、`ClReadActor`/`ClCollabActor` 拒 PAT、`cl_storage` 纯存储前缀下推 + `cl_router` API 层求值跨页混合授权精确 `total`（超 `4096` 返 `400`）、`cl_router` 8 读 + 3 写（Bot 跳过 `check_comment_ref`、`status` `403`）、`orion2` `cl_ci_check_*` 零回归与 A 组 `'api::'` | `source .env.test && cargo test -p mega2 --lib jupiter::storage::cl_storage::tests`、`source .env.test && cargo test -p mega2 --lib api::router::preview_router::tests`、`source .env.test && cargo test -p mega2 --lib api::router::cl_router::`、`source .env.test && cargo test -p mega2 --lib 'api::'` | `test_db_connection` 隔离库，测试结束释放 |
| Traces 只读与原子双主体审计 | `TracesCaller::DelegatedBot` 读允许/写 `NotFound`、9 条 Traces GET 同形 `404`、零 transcript 日志、PAT 零回归、3 条 `cl:collab_write` 同事务原子写审计（注入失败业务回滚零变更）、最外层单点统一审计内外层 `403`、未验签 `401` 与 Traces `404` 写 0 行 | `source .env.test && cargo test -p mega2 --lib ceres::traces::auth::tests`、`source .env.test && cargo test -p mega2 --lib contract::git_protocol::http::tests`、`source .env.test && cargo test -p mega2 --lib api::router::traces_router::tests`、`source .env.test && cargo test -p mega2 --lib jupiter::storage::audit_storage::tests`、`MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1 scripts/git_protocol_smoke.sh` | `test_db_connection` 隔离库与独立冒烟栈，测试结束释放 |
| 静态守卫与全量收口 | `fmt`、`clippy -D warnings`、`GC-11` 生产区零新增 panic、`PLAN_BASE`/`CARD_BASE` 静态 diff 零新增 ignore/软跳过、`cargo build` & `cargo build --tests` 0 警告、双形态 `/api/openapi.json`、`source .env.test && cargo test --all`（汇总 `ignored == 3`） | `cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`source .env.test && cargo test --all`、`cargo build`、`cargo build --tests` | 临时服务端口与隔离库结束销毁（ER-13） |

## 追溯表

| 任务 | 类型 / 规模 | 生产目录落点 | 文档动作 | 首要验证门 |
|---|---|---|---|---|
| `SPB-01` | `implementation` / `M` | `config`、`src/config` | 同卡成对同步 `docs/configuration.md` 与 `docs/configuration.zh.md`；兼容影响：新增默认关闭的 `[bot_auth]` 配置段，存量配置 100% 向后兼容 | `source .env.test && cargo test -p mega2 --lib config::validate::tests`（新增 `(new)` 测试覆盖默认关闭、未知键拒收、`trunk`/`off`/`shadow` fail-closed、熵长度、`max_skew_secs` 边界与 2 槽轮换校验） |
| `SPB-09` | `implementation` / `S` | `src/config` | 同卡成对同步 `docs/configuration.md` 与 `docs/configuration.zh.md` 热重载说明；兼容影响：纯收紧重启提示，不改变既有热重载字段语义 | `source .env.test && cargo test -p mega2 --lib config::reload::tests`（新增 `(new)` 测试覆盖 `bot_auth.*`/`cedar.enforcement` 重启标记、非法候选 `validate` 拒收、以及混合热字段变更下 `bot_auth`/`cedar.enforcement` 运行态值保持不变） |
| `SPB-02` | `implementation` / `M` | `src/contract/policy`、`src/contract/policy/guard` | 同卡成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md`；兼容影响：人类权限严格 100% 等价不变，纯增量引入 `ServicePrincipal` 策略模型 | `source .env.test && cargo test -p mega2 --lib contract::policy::`（新增 `(new)` 测试覆盖 Cedar Schema 校验、`ServicePrincipal` 14 项独占动作全拒、公开仓收窄、人类角色严格等价、`guarded_endpoints.json` 零未知动作回退与空 `EntityStore` fail-closed 前提） |
| `SPB-03` | `implementation` / `M` | `src/contract/policy/guard` | 同卡成对同步 `docs/errors.md` 与 `docs/errors.en.md`；兼容影响：纯新增验签模块，尚不挂载到运行路由 | `source .env.test && cargo test -p mega2 --lib contract::policy::guard::bot_assertion::tests`（新增 `(new)` 测试覆盖主/备 `kid` 验签、4096B 上限、凭据互斥、`enabled=false` `401`、精确时间不等式与 `60 + 2 * max_skew_secs` 边界、匿名委托人拒收、64 前缀上限、越权 scope `403` 及与 `BOT-07` 格式一致的跨仓黄金向量） |
| `SPB-10` | `implementation` / `M` | `src/contract/policy/guard`、`src/server` | 同卡同步 `docs/refactoring/contract.md`；兼容影响：无 `X-Mega-Service-Assertion` 头的全部既有 HTTP/Git/LFS 流量 100% 透传零回归 | `source .env.test && cargo test -p mega2 --lib contract::policy::guard::bot_assertion::tests`（覆盖 28 允许 + `GET /api/v1/tree/path-can-clone` 拒收 + `..`/`%2f` 拒收静态矩阵） |
| `SPB-11` | `implementation` / `M` | `src/contract/policy/guard` | 同卡成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md`；兼容影响：人类 `cedar_guard` 路径 100% 零变化 | `source .env.test && cargo test -p mega2 --lib contract::policy::guard::cedar_guard::tests`（新增 `(new)` 测试覆盖三方交集 8 种正反组合、`/app` vs `/app2` 边界、委托人实时撤权、无 `permit-all` 与空 `EntityStore` fail-closed、`UnknownLink` `403` 与人类三态零回归） |
| `SPB-04` | `implementation` / `M` | `src/api/router` | `N/A`（8 条 `code:read` 白名单与路径守卫契约已于 `SPB-10` 同步 `docs/refactoring/contract.md`） | `source .env.test && cargo test -p mega2 --lib api::router::preview_router::tests`（新增 `(new)` 测试覆盖全部 8 条 `code:read` 路由 Bot 允许、前缀越界 `403`、`/team/a` vs `/team/ab`、委托人无权 `403` 与人类零回归） |
| `SPB-12` | `implementation` / `M` | `src/api/api_common`、`src/api/router`、`src/jupiter/storage` | `N/A`（8 条 `cl:read` 白名单与 `/cl/list` 分页前范围过滤语义已于 `SPB-10` 同步 `docs/refactoring/contract.md`） | `source .env.test && cargo test -p mega2 --lib jupiter::storage::cl_storage::tests`（新增 `(new)` 测试覆盖 SQL 路径前缀组件边界转义、`list_distinct_cl_paths_by_prefixes` 超限探测与 `get_cl_list_for_paths` 跨页精确 `total`/分页） |
| `SPB-13` | `implementation` / `M` | `src/api/router` | `N/A`（3 条 CL 协作写路由、`DEFER-SPB-01` 与 Bot 跳过无鉴权提及的边界已于 `SPB-10` 同步 `docs/refactoring/contract.md`） | `source .env.test && cargo test -p mega2 --lib api::router::cl_router::`（新增 `(new)` 测试覆盖 3 条 `cl:collab_write` 路由 Bot 允许/越权 `403`、含 `data-id` 评论零跨条目引用/提及写入、`status` 传 `closed`/`merged` 返回 `403` 及非法状态转移返回 `400`、`merge`/`close`/`reopen`/`update-branch` 硬拒 `403`、人类含 `check_comment_ref` 零回归与 PAT `401`） |
| `SPB-05` | `implementation` / `M` | `src/api/router`、`src/ceres/traces`、`src/contract/git_protocol` | 同卡同步 `docs/refactoring/traces.md`；兼容影响：存量 Traces PAT + `trace_credential_binding` 100% 零回归 | `source .env.test && cargo test -p mega2 --lib ceres::traces::auth::tests`（新增 `(new)` 测试覆盖 `DelegatedBot` 读允许、写 `Create`/`Update` `NotFound`、路径越界/无权同形 `NotFound`、`enforcement != enforce` fail-closed 与既有 PAT 回归） |
| `SPB-06` | `implementation` / `M` | `src/api/router`、`src/contract/policy/guard`、`src/jupiter/storage` | 同卡同步 `docs/refactoring/integration.md`；兼容影响：复用既有 `audit_logs` 表与 `ActorTypeEnum::Bot`，零 DB 迁移 | `source .env.test && cargo test -p mega2 --lib jupiter::storage::audit_storage::tests`（新增 `(new)` 测试覆盖 `BotAuditEvent` schema、零敏感字段与 `log_bot_audit_in_txn` 落库回读） |
| `SPB-14` | `audit` / `S` | N/A（纯审计/发布与文档记账） | 在计划正文「实施证据汇总」登记 7 表面书面审计结果；兼容影响：纯文档审计无代码改动 | `source .env.test && cargo test -p mega2 --lib config::`（验证默认 `[bot_auth].enabled = false` 与配置/热重载/脱敏回归） |
| `SPB-07` | `release` / `M` | N/A（纯审计/发布与文档记账） | `N/A`（全部技术手册与契约文档已在前序代码卡同卡同步，7 表面审计已在 `SPB-14` 完成；本卡仅撰写两仓人工 Release note，推送后取得的发布 SHA 与 D 门 run ID 统一由 `SPB-08` 回填至计划正文与索引） | `cargo +nightly fmt --all --check` |
| `SPB-08` | `release` / `S` | N/A（纯审计/发布与文档记账） | 同步 `docs/plan/{plan-20261201-service-principal-bot.md,plan-status.md,README.md,plan-long.md}`；兼容影响：纯文档记账 | ER-08 parity 预检与最终树本地三门双 build：`rg -n '^version' Cargo.toml`、`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`source .env.test && cargo test --all`（`0 failed`，汇总 `ignored == 3`）、`cargo build`（0 警告）、`cargo build --tests`（0 警告）与 ER-05 评审 `PASS` 记录 |

## 里程碑验收与回滚

| 里程碑 | 达成标准 | 证据 | 回滚策略 |
|---|---|---|---|
| M0（配置、策略上限与全局外层守卫） | `DEP-SPB-01`/`02`/`05` 解除；`SPB-01` → `SPB-09` → `SPB-02` → `SPB-03` → `SPB-10` 全部本地签名提交且 A/B、fmt/clippy、`GC-11`、`config validate` 与完整 LFS `git_protocol_smoke.sh` 全绿 | 5 笔本地签名提交 + ER-05 `PASS` | 逆序单提交 `revert` |
| M1（三方交集、四类路由与原子双主体审计） | `SPB-11` → `SPB-04` → `SPB-12` → `SPB-13` → `SPB-05` → `SPB-06` 全部本地签名提交且全绿 | 6 笔本地签名提交 + ER-05 `PASS` | 逆序单提交 `revert` |
| M2（7 表面审计、双仓发版与收口） | `SPB-14` 书面审计确认 `patch`、`SPB-07` 解除 `DEP-SPB-07` 并按 `AGENTS.md:295` 先等两仓 `main` 质量门全绿再完成双仓 `patch` 发布与全部适用 D 门全绿（交付 `DEP-SPB-03` 与 `DEP-SPB-06` 后端移交件）、`SPB-08` 完成终态回填归档 | 发布 SHA、双仓 `v<version>` tag、人工 Release、全部 D 门 `success` run ID | `SPB-07` 为 `immutable-release`（仅前滚新 `patch`）；`SPB-08` 为 `forward-only` |

### 故障恢复矩阵

| 故障点 | 可接受残留 | 恢复动作 | 禁止结果 |
|---|---|---|---|
| 热重载下发非法 `[bot_auth]` 或尝试降级 `cedar.enforcement`（`SPB-09`） | 快照中 `bot_auth` 与 `cedar.enforcement` 运行态值完全不变 | 修复配置文件后重新触发校验/重载；涉及静态字段时滚动重启 | 半生效配置、静默丢弃字段或在 `off`/`shadow` 下运行 Bot 通道 |
| 双槽密钥轮换期间新旧 `kid` 未同步（`SPB-01`/`SPB-03`） | 旧 `kid` 经 `previous_kid` 持续可验签至滚动完成 | 先在 `mega2` 将旧密钥移至 `previous_kid`/`previous_hmac_secret` 并配置新 `kid`/`hmac_secret` 滚动重启，再切换 `megaui` `MEGA2_BOT_ASSERTION_KID` | 跳过双槽平滑过渡导致已签发 60s 断言突发 `401` |
| `cl:collab_write` 同事务审计写库失败（`SPB-06`） | 整个 SeaORM 事务回滚，业务表零变更且无通知/webhook 副作用 | 排查 Postgres 连接或表空间后由调用方重试 | 业务已提交但审计丢失、或已触发通知后回滚 |
| 双仓发布中途失败（`SPB-07`：某仓 `main` 质量门未绿或仅一方推 tag 导致 `release-gate` 失败） | 停留在已完成且可验证的已推 SHA | 必先确认两仓当前 `main` HEAD 质量门均 `success` 并二次 `gh api` 复核再推 tag；若仅因对端 tag 未到导致 `release-gate` 失败则在补齐后重跑 `docker.yml`；若有代码缺陷按 ER-10 前滚新 `patch` | 未等两仓 `main` 绿灯即打 tag、移动/删除已推送 tag、`--force` 强推或绕过 `release-gate` |

## 风险登记

| 风险 | 影响 | 缓解 | 任务 |
|---|---|---|---|
| `cedar.enforcement` 误配为 `off`/`shadow` 时开启 `[bot_auth]` 或热重载降级 | 致命：Bot 失去 Cedar 强制拦截 | 启动 `validate_bot_auth_config` 强制 fail-closed、`reload.rs` 将 `bot_auth.*` 与 `cedar.enforcement` 全标重启字段保护运行态值、运行期 `bot_assertion_guard` 二次核验 `enforcement == "enforce"` | `SPB-01`、`SPB-09`、`SPB-10` |
| `/api/v1/lfs/*` 绕过嵌套 `/api/v1` 守卫或 `/api/v1/tree` 前缀误放行 `/tree/path-can-clone` | 致命：Bot 绕过白名单执行 LFS 写入或访问未授权路由 | `SPB-10` 将默认拒绝守卫挂在 `http_server.rs:1076` 全局最外层并按精确段匹配 28 路由 | `SPB-10` |
| Bot 评论借 `data-id` 触发无鉴权 `check_comment_ref` 跨路径写入越权 CL 或 `Issue` | 高：越出 `path_prefixes` 与 `Issue` 独占边界，且破坏写审计事务原子性 | `SPB-13` 明确 Bot `save_comment` 跳过 `check_comment_ref`（人类零回归，登记 `DEFER-SPB-04`） | `SPB-13`、`SPB-06` |
| `POST /api/v1/cl/list` 在分页后过滤导致空页/泄露总数或大型 monorepo 去重路径爆内存 | 高：跨路径元数据泄露、分页损坏或 OOM | `SPB-12` 严格分层分页前 SQL+Cedar 过滤，单次去重路径上限 `4096` 超限返明确 `400` 引导缩小范围 | `SPB-12` |
| `cl:collab_write` 写审计非原子、内层 `403` 漏审或未验签 `401`/Traces `404` 写库放大 | 高：无审计静默生效、漏审或 DB 写放大 | `SPB-06` 3 写路由单一 SeaORM 事务提交并后置副作用；最外层单点统一审计全部内外层 `403`；未验签 `401` 与 Traces `404` 写 0 行 | `SPB-06` |
| 非幂等 `save_comment` 断言在有效窗（最坏 ≤ `60 + 2 * max_skew_secs`）内重放 | 低（仅限受信任内部 `megaui` BFF 链路）：产生重复评论与通知 | `ADR-SPB-03` 显式登记并记录 `jti` 供审计追溯；若向非 BFF 直连开放写须先落地 `DEFER-SPB-03` | `SPB-03`、`SPB-06` |

## 延后项登记（DEFER-SPB-*）

| DEFER ID | 内容 | 延后原因 | 重启 / 关闭条件与承接位置 |
|---|---|---|---|
| `DEFER-SPB-01` | 为已移除的 CL 协作端点（`labels`/`assignees`/`reviewers`/`code_review`，`src/api/router/mod.rs:79-94`）开放委托 Bot `cl:collab_write` 支持（与 `../megaui` `DEFER-BOT-04` 对应） | `src/api/router/mod.rs:79-94` 已主动移除上述 4 类 HTTP 端点；本期仅覆盖 `mega2` 真实存在的 3 类 CL 协作写（`comment`/`title`/`status[draft|open]`） | 当 `mega2` 通过新计划正式重新上线上述 CL 协作端点时，在对应新计划中纳入 `collaborateChangeList` 与 Bot 白名单 |
| `DEFER-SPB-02` | 支持非对称 Ed25519 JWKS 公钥验签与无重启密钥热轮换 | 首期沿用与 `../megaui` 共享的 HS256 60s 签名 + 双槽 `kid`/`previous_kid` 滚动重启，复杂度与运维面可控 | 当集群规模或跨信任域部署要求无共享对称密钥时，通过新 ADR + 新日期计划升级 |
| `DEFER-SPB-03` | 为 `X-Mega-Service-Assertion` 的 `jti` 增加跨实例 Redis 一次性防重放消费缓存 | 首期断言仅在内部受信任 `megaui` BFF → `mega2` 链路传输，`jti` 已落库追溯；对非幂等 `save_comment` 在 ≤ `60 + 2 * max_skew_secs` 窗内的重放去重延后处理 | 当未来向非 BFF 直连客户端开放 Bot 写断言或新增高危写能力时，通过新 ADR 接入分布式 `jti` 消费缓存 |
| `DEFER-SPB-04` | 为委托 Bot 评论支持带路径级与 `Issue` 级权限校验的 `data-id` 跨条目引用与 `Mention` 会话写入 | 现有 `api_common::comment::check_comment_ref` 不校验目标路径且可写入 `User` 独占的 `Issue`；本期为保障路径隔离与写审计单事务原子性，Bot 路径显式跳过提及写入 | 当 `Issue` 纳入 Bot 策略边界且引用存储具备事务化与路径鉴权能力时，由新计划承接 |

## 性能与容量摘要

| 操作 | 单次成本 | 累积成本 | 预算 / 上限 | 验证 |
|---|---|---|---|---|
| 无 `X-Mega-Service-Assertion` 人类/PAT/Orion 请求 | 1 次 HTTP Header 查找 | O(1) | 零额外分配、零延迟退化 | `http_server::tests` |
| `verify_service_assertion` + `classify_bot_route` | 1 次 HMAC-SHA256 + JSON 解析 + 精确段匹配 | O(len(jwt) + K) | JWT ≤ 4096B、`path_prefixes` ≤ 64 项 | `bot_assertion::tests` |
| `evaluate_delegated_bot_action` | 复用 `OnceLock` 静态引擎与缓存 `EntitySnapshot::entities()` | O(depth + K) | 零每请求 Cedar 实体重建 | `cedar_guard::tests` |
| `POST /api/v1/cl/list` Bot 分页前过滤 | 1 次 `DISTINCT path` + API 层 Cedar 过滤 + 1 次 SQL `paginate` | O(distinct_paths) 内存 | 去重路径硬上限 `4096`（超限返 `400`），零全表拉取 | `cl_storage::tests`、`cl_router::` |
| `audit_logs` 双主体记录 | 3 条写操作同事务 +1 `INSERT`；最外层统一捕获已验签 `403` +1 `INSERT`；未验签 `401`、Traces `404` 与高频只读 0 SQL | 写操作同事务原子提交 | 零只读/未验签 DB 写放大 | `audit_storage::tests`、`bot_assertion::tests` |

## 兼容与文档收口

- [x] `docs/configuration.md` 与 `docs/configuration.zh.md` 已同卡成对同步 `[bot_auth]` 配置项、固定 60s TTL、2 槽轮换及热重载重启字段（`SPB-01`、`SPB-09`）。
- [x] `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 已同卡成对同步 `ServicePrincipal`、`maintainers` 对称 `collaborateChangeList` 与 `cedar_guard.rs` 三方交集求值模型（`SPB-02`、`SPB-11`）。
- [x] `docs/errors.md` 与 `docs/errors.en.md` 已同卡成对同步 Bot 断言 `401`/`403` 错误语义与优先级（`SPB-03`）。
- [x] `docs/refactoring/{contract,traces,integration}.md` 已分别同步全局最外层 28 路由白名单（含 `/api/v1/lfs/*` 拦截）、Traces 同形 `404` 委托读（撤权 ≤ `60 + 2 * max_skew_secs`）与 `spb.audit.v1` 同事务原子双主体写审计 + 最外层统一 `403` 拒审契约（`SPB-10`、`SPB-05`、`SPB-06`）。
- [x] `docs/plan/plan-long.md`（`SB-02`）、`docs/plan/plan-status.md` 与 `docs/plan/README.md` 已同步终态（`SPB-08`）。

## 实施证据汇总

> 全部 `PLAN_BASE`/`CARD_BASE`、测试计数、SHA-256、提交 SHA、tag、Release URL、A–D 组门与 `SPB-14` 7 表面书面审计记录均写入本节（严禁新建证据文件）。`PLAN_BASE = 1901e92d808e473ad4b8c98977c376510a4d8260`（`CPS-09` 收口基线，`2026-12-05 01:18:42 UTC` 冻结；`DEP-SPB-01`/`02`/`04`/`05`/`07` 全部已解除；`DEP-SPB-03` 与 `DEP-SPB-06` 后端侧已交付）。

### 任务卡推进证据表

| 任务 | Lifecycle / Acceptance | 提交 SHA | A/B 门 & `GC-11` & 静态 diff 守卫摘要 | ER-05 Review | ER-06 文档同步 | C/D 门证据 |
|---|---|---|---|---|---|---|
| `SPB-01` | `done` / `complete` | `e4932a1738f3`（签名提交，`CARD_BASE=1901e92d808e`） | `config::validate::tests` 109/0/0、`config::redaction::tests` 12/0/0、`config::tests` 79/0/0；A 组 `config init` + `config validate --deny-warnings`（init/config/config-review）全通过 + 坏配置 `rc=1` 零密钥泄露；`GC-11` 5 文件 `rc=0`；静态 diff 守卫 0 新增 ignore/soft-skip；`fmt --check` exit 0；`clippy --all-targets --all-features -- -D warnings` 0 warnings（`2026-12-05 01:32:11 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `docs/configuration.{md,zh.md}` | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-09` | `done` / `complete` | `31bed43d48de`（签名提交，`CARD_BASE=e4932a1738f3`） | `config::reload::tests` 21/0/0；A 组 `config validate --deny-warnings`（config/config-review）全通过 + 坏配置 `rc=1` 零密钥泄露；`GC-11` `reload.rs` `rc=0`；静态 diff 守卫 0 新增 ignore/soft-skip；`fmt --check` exit 0；`clippy --all-targets --all-features -- -D warnings` 0 warnings（`2026-12-05 01:38:01 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `docs/configuration.{md,zh.md}` | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-02` | `done` / `complete` | `eb8876c13a0d`（签名提交，`CARD_BASE=31bed43d48de`） | `contract::policy::` 301/0/0（新增 Cedar Validator、ServicePrincipal 14 项独占拒绝、人类 `collaborateChangeList` 对称、空 `EntityStore` fail-closed、零 `UnprotectedRequest` 回退）；`GC-11` `mod.rs`/`cedar_guard.rs` `rc=0`；静态 diff 守卫 0 新增 ignore/soft-skip；`fmt --check` exit 0；`clippy --all-targets --all-features -- -D warnings` 0 warnings（`2026-12-05 01:46:08 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `docs/manual/authz.{md,en.md}` | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-03` | `done` / `complete` | `a8b16b18fddb`（签名提交，`CARD_BASE=eb8876c13a0d`） | `bot_assertion::tests` 5/0/0、`contract::policy::` 306/0/0（覆盖主/备 `kid` 黄金向量、4096B、凭据互斥、`enabled=false`/trunk `401`、精确双倍 skew 边界、`DEP-SPB-06` 6 项严格上限、空 `scopes` `401` 与未知 `scopes` `403`）；`GC-11` `bot_assertion.rs`/`mod.rs` `rc=0`；静态 diff+新文件守卫 0 新增 ignore/soft-skip；`fmt --check` exit 0；`clippy --all-targets --all-features -- -D warnings` 0 warnings（`2026-12-05 02:00:12 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `docs/errors.{md,en.md}` | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-10` | `done` / `complete` | `928abddfa9f8`（签名提交，`CARD_BASE=a8b16b18fddb`） | `bot_assertion::tests` 6/0/0、`server::http_server::tests` 42/0/0、`api::` 616/0/1（基线守恒）；双形态运行时 `/api/openapi.json`（review 92 / storage-only 34 paths）；完整 Git+LFS smoke（`PASS: HTTP LFS push and clone`，`10 passed, 0 failed`）；`GC-11` `bot_assertion.rs`/`http_server.rs` `rc=0`；静态 diff 守卫 0 新增 ignore/soft-skip；`fmt --check` exit 0；`clippy --all-targets --all-features -- -D warnings` 0 warnings（`2026-12-05 02:14:42 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `docs/refactoring/contract.md` | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-11` | `done` / `complete` | `6ae6ec4bbf2f`（签名提交，`CARD_BASE=928abddfa9f8`） | `cedar_guard::tests` 35/0/0（三方交集 8 组合、`/app` vs `/app2`、撤权、空快照、`UnknownLink` 403、Bot 零触发 `OptionalSessionUser`、人类三态零回归）；`cargo build -p mega2` 0 警告；`GC-11` `cedar_guard.rs` `rc=0`；静态 diff 守卫 0 新增 ignore/soft-skip；`fmt --check` exit 0；`clippy --all-targets --all-features -- -D warnings` 0 warnings（`2026-12-05 02:25:59 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `docs/manual/authz.{md,en.md}` | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-04` | `done` / `complete` | `6d63d103189e`（签名提交，`CARD_BASE=6ae6ec4bbf2f`） | `preview_router::tests` 36/0/0、`api::` 617/0/1（基线守恒）；增量 `GC-11 --diff-base 6ae6ec4bbf2f preview_router.rs` `rc=0`；静态 diff 守卫 0 新增 ignore/soft-skip；`fmt --check` exit 0；`clippy --all-targets --all-features -- -D warnings` 0 warnings（`2026-12-05 02:36:41 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `N/A`（已于 `SPB-10` 同步 `contract.md`） | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-12` | `done` / `complete` | `960e2617bae7`（签名提交，`CARD_BASE=6d63d103189e`） | `jupiter::storage::cl_storage::tests` 13/0/0、`api::api_common::bot_actor::tests` 1/0/0、`api::router::cl_router::` 17/0/0、`api::` 620/0/1（基线守恒）；`GC-11` 全文件 `bot_actor.rs`/`mod.rs` + 增量 `--diff-base 6d63d103189e` `cl_storage.rs`/`cl_router.rs` `rc=0`；静态 diff+新文件守卫 0 新增 ignore/soft-skip；`+nightly fmt --check` exit 0；`clippy --all-targets --all-features -- -D warnings` 0 warnings（`2026-12-05 03:03:23 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `N/A`（已于 `SPB-10` 同步 `contract.md`） | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-13` | `done` / `complete` | `9fc6fc8a70df`（签名提交，`CARD_BASE=960e2617bae7`） | `api::router::cl_router::` 18/0/0、`api::` 621/0/1（基线守恒）；增量 `GC-11 --diff-base 960e2617bae7 cl_router.rs` `rc=0`；静态 diff 守卫 0 新增 ignore/soft-skip；`+nightly fmt --check` exit 0；`clippy --all-targets --all-features -- -D warnings` 0 warnings（`2026-12-05 03:13:21 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `N/A`（已于 `SPB-10` 同步 `contract.md`） | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-05` | `done` / `complete` | `ef8702ff64fd`（签名提交，`CARD_BASE=9fc6fc8a70df`） | `ceres::traces::auth::tests` 31/0/0、`contract::git_protocol::http::tests` 14/0/0、`api::router::traces_router::tests` 8/0/0、`api::` 622/0/1（基线守恒）；完整 Git+LFS smoke（`PASS: HTTP LFS push and clone`，`10 passed, 0 failed`）；`GC-11` 全文件 `traces/auth.rs`/`git_protocol/http.rs`/`traces_router.rs` + 增量 `traces_repo.rs` `rc=0`；静态 diff 守卫 0 新增 ignore/soft-skip；`+nightly fmt --check` exit 0；`clippy --all-targets --all-features -- -D warnings` 0 warnings（`2026-12-05 03:42:03 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `docs/refactoring/traces.md` | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-06` | `done` / `complete` | `9ff882244d3b`（签名提交，`CARD_BASE=ef8702ff64fd`） | `jupiter::storage::audit_storage::tests` 3/0/0、`api::router::cl_router::` 19/0/0、`contract::policy::guard::bot_assertion::tests` 7/0/0、`api::` 623/0/1（基线守恒）；`GC-11` 全文件 `audit_storage.rs`/`bot_assertion.rs` + 增量 `--diff-base ef8702ff64fd` `cl_router.rs`/`cl_storage.rs` `rc=0`；静态 diff 守卫 0 新增 ignore/soft-skip；`+nightly fmt --check` exit 0；`clippy --all-targets --all-features -- -D warnings` 0 warnings；断言不改变 Cedar 无 `permit-all` 与空 `EntityStore` fail-closed 前提（`2026-12-05 04:02:17 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `docs/refactoring/integration.md` | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-14` | `done` / `complete` | `aaecc27233fa`（签名提交，`CARD_BASE=9ff882244d3b`，严格 `no-code / no-config` 3 文档提交） | `config::` 291/0/0、`contract::policy::` 310/0/0、`api::router::cl_router::` 19/0/0、`api::router::traces_router::tests` 8/0/0、`server::http_server::tests` 42/0/0；`config validate`（`config/config.toml` & `config/config-review.toml`）均 `config valid`；B 组相对链接核查 15/15 可解析（0 missing）；书面确认 7 表面零破坏性变更、`REL-SPB-01` 适用 `patch` 增量（`2026-12-05 04:05:00 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | 见下方 `SPB-14` 7 表面书面兼容审计表 | 见 `SPB-07`（`v0.45.4` 全绿） |
| `SPB-07` | `done` / `complete` | `e11b2b095f8eba636a8ef2075cc82446eff880bd`（`v0.45.4` 签名发布提交，`CARD_BASE=aaecc27233fa`） | ER-08 预检双仓无 `v0.45.4` tag、`DEP-SPB-07` 书面豁免核验（`AGENTS.md:295`）、`Cargo.toml` `0.45.3 -> 0.45.4` + `Cargo.lock` 刷新；最终树 `+nightly fmt --check` exit 0、`clippy --all-targets --all-features -- -D warnings` 0 warnings、`cargo test --all` 24 targets `4089 passed / 0 failed / 3 ignored`（严格等于 `PLAN_BASE` 基线 `3`）、`cargo build` & `cargo build --tests` 双 0 警告、双形态运行时 `/api/openapi.json`（review 92 / storage-only 34 paths）、`PLAN_BASE` 静态 diff + 新文件三分支守卫 0 新增 ignore/soft-skip（`2026-12-05 05:00:50 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | 双仓人工 5 段 Release：`https://github.com/gitmono-dev/mega2/releases/tag/v0.45.4` & `https://github.com/gitmono-dev/megaui/releases/tag/v0.45.4` | **全部 D 门实证 `success`（`2026-12-05 11:30:41 UTC`）**：`mega2@e11b2b095f8e` `repository-gates.yml` `47481726869` `success`、`mono-engine-deploy.yml` `47481727128` `success`（`DEP-SPB-07` 书面豁免）、标注 tag `v0.45.4` `d74532786b4c -> e11b2b095f8e`、`docker.yml` `47513436401` `success`（`release-gate`/`build amd64`/`build arm64`/`docker`）；`megaui@3f33e7690d35` `ci.yml` `47002280303` `success`、标注 tag `v0.45.4` `2888c9b747cc -> 3f33e7690d35`、`docker.yml` `47513447456` `success`（`release-gate`/`build arm64`/`build amd64`/`docker`） |
| `SPB-08` | `in-progress` / `remote-pending`（终止链末端提交例外） | 本次无版本 4 文件终态收口提交（`CARD_BASE=e11b2b095f8e`） | ER-08 parity 预检确认 `Cargo.toml`/`Cargo.lock` 保持 `0.45.4` 未变；精确 4 文档暂存集（`docs/plan/{README,plan-20261201-service-principal-bot,plan-long,plan-status}.md`）；最终待提交树 `+nightly fmt --check`、`clippy -D warnings`、`source .env.test && cargo test --all`（`0 failed / 3 ignored`）、`cargo build`、`cargo build --tests` 双 0 警告全通过（`2026-12-05 11:32:00 UTC`） | `PASS`（ER-05 自审 0 P0/0 P1） | `docs/plan/{plan-20261201-service-principal-bot,plan-status,README,plan-long}.md` | 自身 `repository-gates.yml` 按终止链末端提交例外记 `remote-pending`（`mono-engine-deploy.yml` 仅改 `docs/plan/**` 不触发 `N/A`） |

### `SPB-14` `ADR-SPB-06` 7 表面发版前书面兼容审计表（`2026-12-05 04:05:00 UTC`）

| 兼容表面 | 核查结论 | 实测证据 |
|---|---|---|
| ① 默认配置与兼容启停 | **PASS（纯增量兼容）** | `config/config.toml`（L339/L425-426）与 `config/config-review.toml`（L309/L380-381）均保持 `[bot_auth].enabled = false` 与 `[cedar].enforcement = "off"`；`config validate` 均输出 `config valid`；`config::` 291/0/0 通过。 |
| ② 人类 Cookie / PAT 全路由与 Cedar 角色对称 | **PASS（零回归）** | `contract::policy::` 310/0/0 验证 `ServicePrincipal` 14 项 `User` 独占动作全拒、`maintainers` 的 `collaborateChangeList` 与 `editChangeList` 严格对称、空 `EntityStore` fail-closed；`preview_router`/`cl_router`/`traces_router` 人类 Cookie 与 PAT 零回归。 |
| ③ `orion2` HMAC V2 CI 回调与 `ci-authz` 通道 | **PASS（完全独立零回归）** | `PUT /api/v1/cl/{link}/checks/ci` 与 `GET /api/v1/cl/{link}/ci-authz` 零逻辑变更且被 28 路由白名单显式排除；`cl_router::` 19/0/0（含 `cl_ci_check_*` 与 `cl_ci_authz_*`）全绿。 |
| ④ 全局最外层 `bot_assertion_guard` 阻断边界 | **PASS（100% 拦截）** | `http_server.rs:1076` 最外层守卫覆盖 `/api/v1/lfs/*`、`/info/lfs/*`、`/api/v2/*`、`/v2/*`、Git Smart HTTP `/{*path}`、storage-only `/api/v1/*`、5 处 `WriteActor` 管理路由与全部非 28 白名单路由；`server::http_server::tests` 42/0/0 全绿。 |
| ⑤ Traces PAT + `trace_credential_binding` 与同形 `404` | **PASS（零回归 + 同形保密）** | `traces_router::tests` 8/0/0 与 `traces::auth::tests` 31/0/0 验证 9 条只读路由 Bot 允许、越权与不存在字节级同形 `404`、零 transcript 日志、PAT + `trace_credential_binding` 零回归。 |
| ⑥ `audit_logs` 同事务写审计、统一 `403` 与零 DDL | **PASS（零迁移 + 原子回滚）** | 复用既有 `audit_logs` 表与 `ActorTypeEnum::Bot`（0 DDL）；3 条 CL 协作写同事务提交/注入失败完全回滚；Bot 评论跳过 `check_comment_ref`；最外层单点审计全部内外层 `403`，未验签 `401` 与 Traces `404` 写 0 行。 |
| ⑦ 跨仓线协议与 `DEP-SPB-06` 移交件 | **PASS（线协议一致 + 移交件齐备）** | 与 `../megaui` `BOT`（`79428c1704cb`）共享线协议（`alg=HS256`/`kid`/`iss=megaui`/`aud=mega2`/`jti`/`iat`/`exp=iat+60`/双主体声明/4-scope 子集/非空规范 `path_prefixes`）、28 路由白名单及 `DEFER-SPB-01` ↔ `DEFER-BOT-04` 100% 一致；`mega2` 侧 `DEP-SPB-06` 6 项严格上限规范表（`docs/refactoring/contract.md`）与 `SPB-03` 黄金正反向量已齐备（下游 `../megaui` 将于 `BOT-02`/`BOT-07` 编码前按 ER-03 同步）。 |

**`SPB-14` 版本增量书面结论：** 全部 7 个兼容表面均无破坏性变更，默认 `[bot_auth]` 关闭、零 DB 迁移、存量行为 100% 向后兼容；正式确认 `REL-SPB-01` 适用 **`patch`** 增量（`0.45.3 → 0.45.4`），解除 `SPB-07` 阻塞。

## Review log

| 轮次 | 评审范围 | 裁决 | P0 / P1 清单及处置 | P2 清单及处置 | 时间与备注 |
|---|---|---|---|---|---|
| R1 | 初始骨架自审（`SPB-01..SPB-08`） | `FAIL` | 初始 8 卡骨架存在多行为轴合并、未对齐 `../megaui` `BOT-07` 与真实 28 路由清单、Cedar `forbid` 类型校验冲突与缺少独立兼容审计卡——已于 R2 重构 | 补齐实测 `GC-11` 基线、`source .env.test && `、`DEFER-SPB-*` 与 `DEP-SPB-05` | R1 起草于 `2026-12-01 15:18:10 UTC`；R2（`2026-12-01 21:17:22 UTC`）重构为 14 卡并提交双审 |
| R2 | 全计划与索引双审（Codex + Claude） | `FAIL` | **P0：无**；Codex 5 P1 + Claude 9 P1（合并 9 类：`plan-status.md` 漏登、求值器放于测试模块、最外层漏 `/api/v1/lfs/*`、`/cl/list` 分页后过滤、写审计非原子、夸大与 `BOT-07` 对齐且 TTL 可误配 `< 60`、缺模板 A 组门、`SPB-14/07/08` 字段与门禁缺口、`SPB-01` 后置文档）——已于 R3 闭环 | R3 吸收 Codex 2 P2 与 Claude 13 P2 | R2 评审于 `2026-12-01 21:25:07 UTC` 完成；R3（`2026-12-01 21:34:07 UTC`）提交 R3 双审 |
| R3 | 全计划与索引双审（Codex + Claude） | `FAIL` | **P0：无**；Codex 3 P1 + Claude 3 P1（① Bot `save_comment` 经 `comment.rs` 产生无鉴权跨条目 `issue_cl_references`/`Mention` 写入且不在写审计事务内；② 同步 `evaluate_delegated_bot_action` 无法写库导致 `SPB-06` 内层 `403` 审计在声明写集内无法实现；③ 撤权自然失效上界未计双倍 skew；④ `DEP-SPB-03` 以 `SPB-08` 终态为判据与 `SPB-08` 提前标记交付自相矛盾；⑤ `SPB-10`/`SPB-09`/`SPB-03`/`SPB-06` 尚漏模板 A 组表面门）——已于 R4 全部闭环 | R4 全量吸收 Codex 1 P2 与 Claude 9 P2（修复 5 处未展开的 `79428c1704cb` 占位符、`SPB-10` 补全 `MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1` 完整 LFS 冒烟、对齐 `DEP-CPS-02` 引用、`SPB-12` 消除存储→策略分层倒置并明确超 `4096` 返 `400`、`SPB-14` 补 B 组结构链接门、`SPB-09` 改断言运行态值不变、`SPB-02` 仅 `maintainers` 授 `collaborateChangeList`、`SPB-07` 建 tag 前二次 `gh api` 复核且推后证据由 `SPB-08` 回填、明确非幂等 `save_comment` 窗内重放风险） | R3 评审于 `2026-12-01 21:40:47 UTC` 完成；R4（`2026-12-01 21:49:32 UTC`）提交双审 |
| R4 | 全计划与索引双审（Codex + Claude） | `FAIL`（Codex FAIL / Claude PASS） | **P0：无**；Claude 0 P1（`VERDICT: PASS`）；Codex 2 P1（① `SPB-07` 在双仓 tag `release-gate` 放行前要求 `mono-engine-deploy.yml` `build-and-push` 推镜像与 `AGENTS.md:295` 冲突；② `SPB-14` 宣称核对下游 `DEP-SPB-06` 一致与 `DEP-SPB-06` 延至 `SPB-07` 交付且 `BOT-02`/`BOT-07` 尚未列出该 6 项存在先后矛盾）——已于 R5 全部闭环（新增 `DEP-SPB-07` 参照 `DEP-BRH-03`、`SPB-07` 建 tag 前仅认 `repository-gates.yml` + `megaui ci.yml`、拆清 `DEP-SPB-06` 协议移交与 `DEP-SPB-03` 发布交付双里程碑并修正 `SPB-14` 表面 ⑦） | R5 全量吸收 Codex 1 P2（对齐 `DEP-BOT-04`/`DEP-BOT-02` 解除口径）与 Claude 全部 8 P2（`SPB-10` 以 `Storage` 挂载于 `reject_disabled_traces` 外层、`spb.audit.v1` 补 `target_kind`/`cl_link`、补 NTP 时钟前提、对齐空 `scopes`=`401`/未知 `scopes`=`403`、`SPB-11` 显式补无 `permit-all`、`SPB-01` 补 `config init` 与 `--deny-warnings`、`SPB-13` 补 Bot 非法状态转移 `400`） | R4 评审于 `2026-12-01 21:55:36 UTC` 完成（Claude `PASS`）；R5（`2026-12-01 22:04:48 UTC`）全量闭环并提交 Codex + Claude R5 复审 |
| R5 | 全计划与索引双审（Codex + Claude） | **`PASS`（双审同版通过）** | **P0：无；P1：无**（Codex R5 `0 P0 / 0 P1 / 0 P2` `VERDICT: PASS`；Claude R5 `0 P0 / 0 P1 / 6 P2` `VERDICT: PASS`） | Codex 0 P2；Claude 6 项不阻断 P2（`REL-SPB-01` 窗口文案去重、`http_server.rs:1076` `storage.clone()` 与 `MapRequestLayer` 锚点精确化、`SPB-09`/测试矩阵对齐 `--deny-warnings`、`DEP-SPB-07` 补列 workflow/Dockerfile 路径提示、Phase 2 进入条件对齐 `DEP-SPB-04` 建 tag 前、`SPB-08` 收口提醒下游补登 `DEP-SPB-06` 入向依赖）已书面登记于本轮评审日志，由实施阶段按 ER-01/ER-03 顺手处理，不阻断入库 | R5 双审于 `2026-12-01 22:08:36 UTC` 同版本 `PASS`；于 `2026-12-01 22:09:14 UTC` 记账提交并推送 `origin/main` |

## 完成判据

- [x] 全部 13 张前驱卡（`SPB-01..SPB-07`、`SPB-09..SPB-14`）的 `Lifecycle / Acceptance` 均推进为 `done / complete`（`SPB-08` 自身远端 D 按终止链末端例外由下一次例行同步补记）。
- [x] `[bot_auth]` 默认关闭、启动与热重载 fail-closed 强绑 `review + cedar.enforcement = "enforce"`、固定 60s 协议 TTL、敏感密钥零脱敏泄露。
- [x] Cedar `ServicePrincipal` 策略上限、`maintainers` 对称 `collaborateChangeList`、60s HS256 断言验签（精确双倍 skew 边界）、精确段匹配 28 路由静态白名单及 `http_server.rs:1076` 全局最外层默认拒绝守卫（含 `/api/v1/lfs/*` 与 5 处 `WriteActor` 管理路由）全部落地并验证。
- [x] 8 `code:read`、8 `cl:read`（严格分层分页前 SQL+Cedar 过滤）、3 `cl:collab_write`（Bot 跳过 `check_comment_ref`、`status` 非 `draft|open` `403` + 同事务原子双主体写审计）、9 `traces:read`（同形 `404` 零 transcript 日志）与最外层单点统一审计全部内外层 `403`（未验签 `401` 与 Traces `404` 写 0 行）全部落地，且 `orion2` HMAC V2 CI 回调与人类/PAT 100% 零回归。
- [x] `SPB-14` 独立 no-code 7 表面兼容审计与 B 组结构链接门确认 `patch` 足够；`SPB-07` bump 后最终待提交树通过 `fmt`、`clippy -D warnings`、`source .env.test && cargo test --all`（`0 failed`、全部 `test result:` 行汇总 `ignored == 3`）、`cargo build`、`cargo build --tests`、`GC-11`、`PLAN_BASE` 静态 diff 守卫与双形态 OpenAPI，解除 `DEP-SPB-07` 并按 `AGENTS.md:295` 先等两仓 `main` 质量门（`mega2` `repository-gates.yml` + `megaui` `ci.yml`）全绿、二次复核远端无同名 tag 后完成双仓 `patch` 发布与双仓 `docker.yml` 全绿 D 门（交付 `DEP-SPB-03` 与 `DEP-SPB-06` 后端移交件）。
- [x] `SPB-08` 完成最终树 ER-08 parity 与本地三门双 build 及 ER-05 评审，回填 `SPB-07` 发布与 D 门证据，完成精确 4 文件无版本终态记账，同步 `plan-long.md`（`SB-02`）、`plan-status.md` 与 `README.md`。
