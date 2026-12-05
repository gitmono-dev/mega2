# Cedar 路径级 ACL、Scope 原语与 Review 写入口授权计划（2026-12-01）

> **模板版本:** 遵循 [`plan-template.md`](plan-template.md) `v2.6`（2026-11-26 起生效）。
> **维护与证据规则（强制）：**
> - 本计划成稿即在 [`README.md`](README.md)「文件列表」与 [`plan-status.md`](plan-status.md)「一、计划一览」各登记一行；推进或完成每张任务卡时，在同一变更中同步更新本计划状态字段与 [`plan-status.md`](plan-status.md)（UTC 秒级时间 `YYYY-MM-DD HH:MM:SS UTC`）。
> - 所有测试摘要、计数、SHA-256、run ID、A–D 组门与发布证据均写入本文件「实施证据汇总」或各卡 `Current evidence`，**严禁**在仓库内新建证据文件或证据文件夹。
> - **终止链末端提交例外：** 组外终态仅证据收口卡 `CPS-09` 为纯文档记账提交，其自身推送触发的远端 D 组结果允许不在该提交内自引用，按 `plan-template.md`「使用规则」由推送后下一工作日内的下一次 `plan-status.md` 例行同步补记实际观察状态（未结束保持 `remote-pending`）。

## 文档职责

本文解决 `mega2` 授权底座的两项关键延后债务与一项前置原语：
1. 承接 [`plan-20260812.md`](plan-20260812.md) 遗留的 `DEFER-UN-01`（单一根文件增量式路径级 ACL）：在 `/.mega_cedar.json` 的 `repos` 中支持规范化 `Repository::"/<seg>[/<seg>...]"` 实体，求值时沿**祖先链做逻辑或（并集）求值**（`/a/b → /a → /` 任一祖先仓库允许即放行），严格落实「最小授权根仓 + 子路径增量授权」单调语义，同步收口全部 5 处 `resolve_resource` 生产调用方与 `authz_audit` 多仓角色投影（更严格子路径收窄与 `preview_router` 读路由 `viewRepo` 分别登记于 `DEFER-CPS-03` 与 `DEFER-CPS-04`）；
2. 承接 [`plan-20261128-bot-removal-hardening.md`](plan-20261128-bot-removal-hardening.md) 遗留的 `DEFER-BRH-02`（代码接入部分，默认配置仍保持 `"off"`，切换 `"enforce"` 移交 `DEFER-CPS-01`）：将 review 模式全部活动写路由——`preview_router`（4 条 `write_requester` 路由）、`tag_router`（2 条路由）、`artifacts_router`（3 条路由 + 单次解码校验）、`merge_queue_router`（`/add`、`/retry/{cl_link}` + `decide_queue_execution` 路径化）、`buck_router`（4 条 Draft CL/文件上传路由）以及 `ensure_admin` 覆盖的全部 6 个管理路由域 23 处调用（其中 18 处 `LoginUser`、5 处 `WriteActor`）——在 `off`/`shadow`/`enforce` 三态下统一收口至共享同步 Cedar 求值入口；
3. 引入统一请求授权约束原语 `RequestScope + CanonicalPathPrefix` 及复用 `EntitySnapshot::entities()` 的 `OnceLock` 缓存同步引擎（清除 `context.rs:49` 生产 `.unwrap()`，为 Plan B `ServicePrincipal` 三方交集求值提供唯一授权抽象，不触碰 `DEFER-BRH-04` 人类 PAT 改造）。

本文只规划任务，不宣称实现完成。落地时每个任务都必须先刷新源码锚点，再按任务卡验收。

### 适用范围

- 策略与守卫模块：`src/contract/policy/{builder.rs,entitystore.rs,authz_audit.rs,resource.rs,scope.rs,context.rs,mod.rs}`、`src/contract/policy/guard/{cedar_guard.rs,http_enforcement.rs,mod.rs}`、`src/contract/git_protocol/mod.rs`、`src/ceres/traces/auth.rs`
- HTTP 写路由与管理鉴权：`src/api/api_common/group_permission.rs`、`src/api/api_router.rs`（表面 ⑧ review `POST /api/v1/path/provision` 真实 HTTP `404` 回归测试）、`src/ceres/api_service/mono_api_service/authz.rs`、`src/jupiter/service/push_queue_service.rs`、`src/api/router/{preview_router.rs,tag_router.rs,artifacts_router.rs,merge_queue_router.rs,buck_router.rs}`（以及 `ensure_admin` 影响的 `admin_router`/`group_router`/`push_queue_router`/`repo_router`/`commit_router`/`webhook_router` 测试回归）
- 文档、测试与发布：`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/contract.md`、`docs/refactoring/integration.md`、`docs/plan/plan-long.md`（`SB-02`），以及按 `REL-CPS-01` 执行的一次双仓同版本 `patch` 发布

### 非目标

- 不将 `config/config-review.toml` 默认 `cedar.enforcement` 改为 `"enforce"`（保持 `"off"`；切换 `"enforce"` 移交 `DEFER-CPS-01`）
- 不宣称支持「子路径比祖先路径更严格」的跨目录写入包含校验（`DEFER-CPS-03`）
- 不将 `preview_router` HTTP 读路由（`GET /blob`/`GET /tree` 等）纳入 Cedar `viewRepo`（`DEFER-CPS-04`）
- 不改造全局 UUID 寻址的 `artifact_objects` 表为按仓隔离存储（`DEFER-CPS-05`；本期确保 `batch`/`upload_object_fallback`/`commit` 均按 URL 仓路径 `PushRepo` 鉴权，且 `artifact_sets.repo` 持久化格式保持无前导 `/` 零回归）
- 不复活已退役的 `POST /api/v1/merge-queue/cancel-all` 与 `DELETE /api/v1/merge-queue/remove/{cl_link}`（均维持 `410 Gone` 且零副作用，见 `merge_queue_router.rs:111-116,281-294`）
- 不在 review 下挂载或开放 storage-only 的 `POST /api/v1/path/provision`（`storage_only_write_routers` 仅挂载于 `storage_only_routers_with`，见 `api_router.rs:84,107`；既有路由表测试 `preview_router.rs:733-741` `path_provision_is_storage_only` 核验其未注册于 review 路由表，真实 HTTP `404` 回归由 `CPS-30` 新增 `api::api_router::tests::review_path_provision_returns_404` 守卫）
- 不改动 `cl_router` 的 Cookie-only `LoginUser` 提取器契约（`cl_router.rs` 全部写路由及部分读路由均使用 `LoginUser`，不含 `WriteActor`）
- 不实现 `ServicePrincipal`、60s HS256 JWT、Bot 路由白名单或 Traces Bot 读取（移交 Plan B `plan-20261201-service-principal-bot.md`）
- 不改造人类 PAT schema/scope/过期（`DEFER-BRH-04`）、不引入多文件 `.mega_cedar.json`、不改动 `push_policy = "trunk"` 的 `git.push_auth` 写鉴权语义

### 成功定义

- `/.mega_cedar.json` `repos` 在 `validate_semantics` 主动校验缺失/非字符串/非法 `euid`（统一返 `BuilderError::InvalidUid`），对 `id` 以 `/` 开头的实体实施构建期规范校验，对 `id` 不以 `/` 开头的遗留实体记告警跳过；`authz_audit` 按仓分别投影角色（根集合限定于 `Repository::"/"`，历史 `BaselineArtifact` 反序列化兼容且 `compare` 语义透明）
- `resolve_ancestor_resources` + `evaluate_additive_path_action` 落实真正的「最小授权根仓 + 子路径增量授权」祖先链并集求值（祖先仓库任一许可对所有后代持续生效），全部 5 处生产调用方（`cedar_guard`、`git_protocol::decide_push`、`traces::auth::cedar_allows`、`mono_api_service::authz::decide_queue_execution` 含 `push_queue_service.rs:3824`；`decide_acl_change` 显式保持根 `"/"`）闭合
- `RequestScope + CanonicalPathPrefix`、`ActionEnum` `Hash` derive、`OnceLock` 缓存同步引擎（复用 `EntitySnapshot::entities()`、消除 `context.rs:49` `.unwrap()`）与同步 `authorize_http_action` 落地
- Review 全部活动写路由（`preview_router` 4 条、`tag_router` 2 条、`artifacts_router` 3 条、`merge_queue_router` 2 条 + `decide_queue_execution`、`buck_router` 4 条均以 `EditChangeList` 封堵只读用户预建死会话缺口）与 `ensure_admin` 覆盖的全部 6 个管理路由域 23 处调用均在 `off`/`shadow`/`enforce` 下完成验证
- 完成 `CPS-14`（`ADR-CPS-04` 8 表面书面兼容审计 + `config/config-review.toml` 正向 `"off"` 断言与 `config validate`）后按 `REL-CPS-01` 在 `CPS-08` 完成唯一双仓 `patch` 发布与 D 门，关闭 `DEFER-UN-01`（增量路径级 ACL）并部分收口 `DEFER-BRH-02`（切换 `enforce` 转移 `DEFER-CPS-01`）

## 事实基线

> 所有行号和源码锚点核对于 `2026-12-01`（`mega2` HEAD `c4a43193447d2c0258a9394a1589be8d91f517bf`）。开工当天必须重新核对。

| 类别 | 当前事实 | 证据 |
|---|---|---|
| 策略与调用方 | `/.mega_cedar.json` `repos` 键为完整 Cedar EUID（如 `Repository::"/"`、`Repository::"repo"`），`builder.rs:86-98` 对 `key` 校验 `SaturnEUid` 而 `:92-94` 对 `euid` 仅做可选检查（缺失时落到 `:57` 反序列化返 `BuilderError::Json`）；`mega.cedarschema:4` 中 `Repository` 无父类型，`mega_policies.cedar:6-46` 仅判单一 `resource` 属性且 `readers`/公开仓均具备 `createChangeList`（仅 `maintainers`/`admins` 具备 `editChangeList` 与 `pushRepo`）；`resolve_resource` 共有 5 处生产调用：`cedar_guard.rs:206`、`git_protocol/mod.rs:310`、`ceres/traces/auth.rs:747`、`mono_api_service/authz.rs:48`（`decide_acl_change` 保持根 `"/"`）、`mono_api_service/authz.rs:156`（`decide_queue_execution` 当前无 path 参数，由 `push_queue_service.rs:3824` 调用）；`authz_audit.rs:280-311` 合并全部 `repos` 管理员到全局集合，`:422-456` 的 `compare` 依 `digest` 判等并依 `admins` 集合计算 `closure_count` 与 `role_differences` | `src/contract/policy/mega.cedarschema:4`；`src/contract/policy/mega_policies.cedar:6-46`；`src/contract/policy/entitystore.rs:494`；`src/contract/policy/builder.rs:54-98`；`src/jupiter/service/push_queue_service.rs:3824`；`src/contract/policy/authz_audit.rs:280-311,422-456` |
| 引擎与缓存 | `EntitySnapshot`（`builder.rs:38-50`）已缓存 `entities: Entities`，但 `decide_guard`（`cedar_guard.rs:209`）每请求调用 `CedarContext::new`（`context.rs:49` 含生产 `.unwrap()`）与 `as_entities`（`context.rs:81`）；`ActionEnum`（`policy/mod.rs:31`）缺 `Hash` derive；`cedar_guard` 中间件仅覆盖 `/cl/*`（`cedar_guard.rs:56-60`）且 UN-22 已使用请求级 `OptionalSessionUser` 单次解析（`:322-345`），`cl_router.rs` 全部写路由及 `cl_detail`/`cl_commits`（`:616,:825`）均为 Cookie-only `LoginUser` | `src/contract/policy/builder.rs:38-50`；`src/contract/policy/context.rs:46-81`；`src/contract/policy/mod.rs:31`；`src/contract/policy/guard/cedar_guard.rs:56-60,209,322-345`；`src/api/router/cl_router.rs:503-1199` |
| HTTP 写路由与管理路由 | ① `preview_router` 4 条 `write_requester` 路由（`create-entry`/`delete-entry`/`move-entry`/`edit/save`；`storage_only_write_routers` 的 `/path/provision` 未挂载于 review `routers()`，review 下返 `404`，见 `api_router.rs:84,107`、`preview_router.rs:733-741`）；② `tag_router` 2 条 `write_requester` 路由（`POST /tags` 用 `req.path_context` `:172`、`DELETE /tags/{name}` 用 `normalize_tag_selector_path(query.path)` `:346-347`）；③ `artifacts_router` 3 条写路由（`batch`/`commit`/`upload_object_fallback`；`:55` 二次有损解码，`commit_artifacts` 写无前导 `/` 仓键 `artifact_service.rs:814`，读路由 `:140/172/207/245/379` 按同一格式查，`upload_object_fallback` 在 `:505` 读 body）；④ `merge_queue_router` 2 条活动写路由（`/add`、`/retry/{cl_link}`，写 `push_queue` 表；`DELETE /remove/{cl_link}` `:111-116` 与 `POST /cancel-all` `:281-294` 均已退役恒返 `410`）；⑤ `buck_router` 4 条 `LoginUser` POST 路由（`/session/start`、`/session/{cl_link}/{manifest,file,complete}`，预建 Draft CL 与上传/提交，上传 permit 在 `:157`、`to_bytes` 在 `:208`，当前无 Cedar）；⑥ `ensure_admin`（`group_permission.rs:9` → `check_is_admin` → `AdminResolver::from_entity_store` → `extract_admin_usernames`）在全仓共 23 处调用：**18 处使用 Cookie-only `LoginUser`**（`admin_router` 3、`group_router` 9、`push_queue_router` 6），**5 处使用可接受 PAT 的 `WriteActor`**（`commit_router.rs:58` `PUT /commits/{sha}/binding`、`repo_router.rs:38` `POST /clone`、`webhook_router.rs:104,157,185` `POST`/`DELETE`/`GET /webhooks`） | `src/api/api_router.rs:84,107`；`src/api/router/{preview,tag,artifacts,merge_queue,buck,admin,group,push_queue,repo,commit,webhook}_router.rs`；`src/api/api_common/group_permission.rs:9`；`src/jupiter/service/artifact_service.rs:274,814` |
| 测试与审计基线 | 既有模块：`contract::policy::{tests,acl_audit_scenarios(mod.rs:713-718),entitystore::tests,builder::tests,resource::tests}`、`contract::git_protocol::tests`、`ceres::traces::auth::tests`、`ceres::api_service::mono_api_service::authz::{merge_acl_change,merge_acl_unavailable,merge_authz_freeze,merge_queue_execution}`、`contract::policy::guard::{cedar_guard::tests,http_enforcement}`、`api::router::{artifacts,merge_queue,admin,push_queue,repo,commit,webhook}_router::tests`；顶层测试：`api::router::tag_router::tag_writes_call_write_requester`、`api::router::preview_router::delete_entry_calls_write_requester`；`authz_audit.rs`（`RoleProjection` 经 `BaselineArtifact` 落盘并由 `commands/authz_audit.rs:277-278` 反序列化读回）、`group_permission.rs`、`buck_router.rs`、`group_router.rs` 当前无 `mod tests` | `src/contract/policy/authz_audit.rs:79-104`；`src/commands/authz_audit.rs:277-278`；`src/contract/policy/mod.rs:713-718`；`src/ceres/api_service/mono_api_service/authz.rs:550,747,1133,1429` |
| CI 与发布面 | `push main` 触发 `repository-gates.yml`（`linux`）与命中 `.github/workflows/mono-engine-deploy.yml`、`src/**`、`config/**`、`Cargo.toml`、`Cargo.lock`、`Dockerfile`、`.dockerignore` 时的 `mono-engine-deploy.yml`（`build-and-push`）；`v*` tag 触发 `docker.yml`（`release-gate` + `build` + `docker`）；版本面唯一为根 `Cargo.toml`（`0.45.0`） | `.github/workflows/{repository-gates,mono-engine-deploy,docker}.yml`；`Cargo.toml` |

### 当前缺口

| ID | 缺口 | 影响 | 证据 | 计划动作 |
|---|---|---|---|---|
| GAP-CPS-01 | `builder.rs:92-94` 未主动校验缺失/非字符串 `euid` 与 `/` 开头 `Repository` EUID 规范路径，`authz_audit.rs` 混入子仓管理员到全局集合，且 `resource.rs` 硬编码所有请求为 `Repository::"/"` | 无法按子路径增量授权（`DEFER-UN-01`），且加入多仓后 `authz_audit` 误报根仓传递提权 | `src/contract/policy/builder.rs:54-98`；`src/contract/policy/authz_audit.rs:280-311`；`src/contract/policy/resource.rs:22-68` | `CPS-01`、`CPS-15`、`CPS-02`、`CPS-16`、`CPS-13` |
| GAP-CPS-02 | 缺少 `RequestScope + CanonicalPathPrefix` 原语与 `ActionEnum` `Hash` derive；`decide_guard`/`git_protocol`/`traces/auth` 每请求重调 `CedarContext::new`（含 `context.rs:49` `.unwrap()`）与 `as_entities`；路由层缺乏统一同步 `authorize_http_action` | 后续 Bot 委托无法复用统一交集求值；每请求重复建实体；各写路由无共享同步授权入口 | `src/contract/policy/context.rs:46-81`；`src/contract/policy/mod.rs:31`；`src/contract/policy/guard/cedar_guard.rs:209` | `CPS-16`、`CPS-13`、`CPS-03`、`CPS-10` |
| GAP-CPS-03 | Review 下 `preview_router`（4 写路由）与 `tag_router`（2 写路由）仅验登录态未走 Cedar `PushRepo` | 只读用户在 `enforce` 下仍可修改代码树或增删 Tag（`DEFER-BRH-02`） | `src/api/router/preview_router.rs:641`；`src/api/router/tag_router.rs:172,346` | `CPS-04`、`CPS-20`、`CPS-17`、`CPS-21`、`CPS-11`、`CPS-22` |
| GAP-CPS-04 | Review 下 `artifacts_router`（3 写路由）未走 Cedar `PushRepo`，且 `decode_path_segment` 在 Axum `Path` 解码后二次有损解码 | 只读用户在 `enforce` 下可触发制品写入/签发动作，且双重编码与非法 UTF-8 存在路径歧义（`DEFER-BRH-02`） | `src/api/router/artifacts_router.rs:55-89,416-525` | `CPS-05`、`CPS-18`、`CPS-23`、`CPS-24` |
| GAP-CPS-05 | `merge_queue_router`（`/add`、`/retry/{cl_link}`）未查 Cedar `ApproveChangeList`，且 `decide_queue_execution`（由 `push_queue_service.rs:3824` 调用）写死 `"/"` | 无权用户可在入队阶段塞入任务，且子路径维护者入队后在执行期会被 `decide_queue_execution` 误拒 | `src/api/router/merge_queue_router.rs:55-278`；`src/ceres/api_service/mono_api_service/authz.rs:156`；`src/jupiter/service/push_queue_service.rs:3824` | `CPS-06`、`CPS-25`、`CPS-19` |
| GAP-CPS-06 | `buck_router` 4 条 `LoginUser` POST 路由（预建 Draft CL、上传文件并提交）未走 Cedar 授权 | 任意已登录只读用户在 `enforce` 下可通过 Buck API 预建 Draft CL 并创建/修改提交（`DEFER-BRH-02`） | `src/api/router/buck_router.rs:47-272`；`src/contract/policy/mega_policies.cedar:6-46` | `CPS-12`、`CPS-26`、`CPS-27`、`CPS-28` |
| GAP-CPS-07 | `ensure_admin`（全仓 6 个管理路由域 23 处调用，含 5 处 `WriteActor` 与 18 处 `LoginUser`）直查 Redis 缓存的直属 `UserGroup::"admin"`，脱离 `SharedEntityStore`、传递组、`enforcement` 与 `RequestScope` | 多仓与自定义根管理员组启用后，全部 23 处管理路由与 Cedar 根仓 `AddAdmin` 语义分裂 | `src/api/api_common/group_permission.rs:9`；`src/ceres/api_service/admin_ops.rs:31-60` | `CPS-07` |

## 与其它计划的关系

| 计划/文档 | 关系 | 本计划处理 |
|---|---|---|
| [`plan-long.md`](plan-long.md) | 关联 `SB-02`（安全基线与授权收口） | `CPS-09` 收口时同步 `SB-02` 与日期计划索引 |
| [`plan-20261128-bot-removal-hardening.md`](plan-20261128-bot-removal-hardening.md) | 前置来源（`DEFER-BRH-02` 及 Stage 0 `v0.45.0` 积压） | `DEP-CPS-01` 要求 Stage 0 收口后开工；`CPS-09` 将 `DEFER-BRH-02` 记为「写入口已收口，切换 `enforce` 转移 `DEFER-CPS-01`」 |
| [`plan-20260812.md`](plan-20260812.md) | 前置来源（`DEFER-UN-01` 路径级 ACL） | `CPS-01`/`CPS-15`/`CPS-02`/`CPS-16` 交付单一根文件增量路径级 ACL，在 `CPS-09` 关闭 `DEFER-UN-01` 路径查找部分（收窄/读路径另立 `DEFER-CPS-03`/`DEFER-CPS-04`） |
| `plan-20261201-service-principal-bot.md` | 下游计划（Plan B） | 通过 `DEP-CPS-02` 移交增量路径级 ACL、`RequestScope + CanonicalPathPrefix`、同步缓存 `evaluate_additive_path_action` / `authorize_http_action` 与 review 全部活动写路由（`cl`/`preview`/`tag`/`artifacts`/`merge-queue`/`buck` + 23 处 `ensure_admin` 含 5 处 `WriteActor`）Cedar 覆盖 |
| `../megaui/docs/plan/plan-20261201-human-session-guard.md` | 对偶 Plan A（`megaui` 侧，已于 `e323c46b9008` 入库） | 通过 `DEP-CPS-03` 约定双仓发版前确认 `../megaui` `HSG` 主干绿灯 |
| `docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/contract.md` | 授权事实源文档（双语成对维护） | 按 ER-06 在各代码卡同卡成对同步 |
| [`AGENTS.md`](../../AGENTS.md) / [`README.md`](../../README.md) | 工程约束基线 | 严格遵守 |

## 评审结论与修订记录

| 维度 | 结论 | 修订动作 |
|---|---|---|
| 合理性 | 关闭 `DEFER-UN-01`（增量路径级 ACL）与 `DEFER-BRH-02`（含 `buck_router` 全 4 路由 `EditChangeList` 与 23 处 `ensure_admin` 在内的全部 review 活动写入口），并提供 Plan B 必需的 `RequestScope` 与同步缓存评估引擎 | 明确区分本期增量授权模型与延后项 `DEFER-CPS-03..05` |
| 可行性 | 全部建立在 `SharedEntityStore`、`EntitySnapshot::entities()` 与既有路由架构之上，零 DB 迁移、零新 crate | 拆为 27 张严格单端点/单行为轴原子代码卡（含表面 ⑧ 真实 HTTP `404` 回归卡 `CPS-30`）+ 1 张独立 8 表面兼容审计卡 `CPS-14`（`audit`）+ 1 张 `REL-CPS-01` 发布点 `CPS-08` + 1 张组外终态证据卡 `CPS-09`（共 30 卡） |
| 任务卡粒度 | 30 张卡严格执行 G-09 编号不重排与 G-03 严格单谓词/单门计数：所有 HTTP 写路由按单端点逐卡拆分（已退役 `410` 与未挂载 `404` 真实 HTTP 回归统一归口 `CPS-30`/`CPS-14` 表面 ⑧，零多端点合并），代码卡 AC ≤ 8、VER ≤ 8，审计卡 `CPS-14` AC ≤ 20、VER ≤ 20，发布/收口卡 AC ≤ 12、VER ≤ 12，零 `EX-*` 例外 | R6 双审修复增拆 `CPS-29`、补齐 ER-06 同卡文档门与函数体限定守卫；R7 双审修复对齐 `tp06_gone_handlers_return_410`、`ADR-CPS-03`、`CPS-09` 范围与 `GC-11` 嵌套泛型 `>>`/`a < b`；R8 双审修复新增 `CPS-30` 为表面 ⑧ 补齐真实 HTTP `POST /api/v1/path/provision` `404` `oneshot` 回归测试并接入 `CPS-14` VER4 |
| 依赖与顺序 | 线性无环 DAG（`CPS-01 -> CPS-15 -> CPS-02 -> CPS-16 -> CPS-13 -> CPS-03 -> CPS-10 -> CPS-29 -> CPS-04 -> CPS-20 -> CPS-17 -> CPS-21 -> CPS-11 -> CPS-22 -> CPS-05 -> CPS-18 -> CPS-23 -> CPS-24 -> CPS-06 -> CPS-25 -> CPS-19 -> CPS-12 -> CPS-26 -> CPS-27 -> CPS-28 -> CPS-07 -> CPS-30 -> CPS-14 -> CPS-08 -> CPS-09`） | 登记 `DEP-CPS-01..04` |
| 完整性 | 单一共享祖先链并集求值（`CPS-16` 定义，`CPS-13`/`CPS-10`/`CPS-19` 统一复用）、`builder.rs:92-94` 主动校验缺失/非字符串/非法 `euid`、`authz_audit` 历史 `BaselineArtifact` 反序列化与 `compare` `Match`+`role_differences`/`closure_count` 语义、`buck_router` 4 路由 `EditChangeList`、`ensure_admin` 6 域 23 处（区分 18 处 `LoginUser` 与 5 处 `WriteActor`、`commit_router` `PUT`）、`CPS-30` 真实 HTTP `404` 回归与 `CPS-14` 8 表面兼容审计 | 补齐全部 27 张代码卡 `GC-11` 覆盖、每卡 ER-06 同卡文档门、ER-08 parity 预检与 `CPS-09` 最终树门说明 |
| 安全性 | 祖先链单调增量杜绝隐性收窄、非规范 `/` EUID 与缺失 `euid` 构建期拒收、`artifacts` 单次解码且不破坏持久化仓键、`upload_object_fallback` 与 `buck::upload_file` 拒绝先于读体、`buck::session/start` 按 `EditChangeList` 阻断只读用户预建死会话、`ensure_admin` 在 `enforce` 下统一委托根仓 `AddAdmin` | 显式登记 `DEFER-CPS-05` 及 `DEP-CPS-02` 中 Plan B 白名单须同时拦截 5 处 `WriteActor` `ensure_admin` 路由 |
| 功能正确性 | 全部锚点、方法与 CLI 参数 100% 核实；`CPS-09` VER4/VER5 先变量捕获 `libra show` 再 `awk` 解析，彻底杜绝 `pipefail` 下 SIGPIPE 误失败 | 全部断言与源码、CLI、模板 100% 对齐 |
| 接口兼容 | `config-review.toml` 正向断言 `enforcement = "off"`；`artifact_sets.repo` 维持无前导 `/` 持久化键；遗留非 `/` EUID 告警跳过；`RoleProjection` 新字段标注 `#[serde(default)]` 且 `CPS-14` 表面 ③ 显式说明历史多仓基线出现 `Match` 但 `role_differences` 非空的组合 | 涵盖全部 8 个兼容表面 |
| 数据流与控制流 | `OnceLock` 静态 Cedar 引擎直接复用 `EntitySnapshot::entities()`，Git/Traces/HTTP/队列四条链路零局部 `CedarContext::new` 重建；`cedar_guard` 保留 UN-22 `OptionalSessionUser` 单次解析 | 消除 `context.rs:49` `.unwrap()` |
| 性能与容量 | O(depth) 祖先链查找与缓存实体评估，无虚设微秒指标 | 以结构复杂度与调用次数断言验收 |
| 可靠性与容错 | UN-16 原子快照失败保留上一有效快照；全局 `GC-11` 字符偏移词法扫描器在 `pd==bd==0` 跟踪 `<>` 深度（不跳过 `<<`/`>>`、遇 `;`/`{`/`}` 复位 `ad=0`、遇 `,` 要求 `ad==0`，兼容 `push_queue_service.rs:595` 字段属性与 `Result<Vec<u8>, Vec<u8>>`/`16 >> 2`/`1 < 2`）、在完整遮罩文本上跨行匹配 `x.unwrap\n()`、用 `--diff-base "$CARD_BASE"` 消除 staged/worktree 坐标偏移与退出码歧义 | 彻底消除 R5/R7 守卫漏检与嵌套泛型 `>>` 误遮，8 组边界用例实测通过 |
| 可维护性 | 单一 `validate_repo_config_id`、`resolve_ancestor_resources`、`evaluate_additive_path_action`、`authorize_http_action` 与 `ensure_admin_with_scope` 事实源（GC-02） | 禁止各 router 复制求值逻辑 |

### 修订历史

| 时间 | 触发 | 变更内容 | 原卡 → 新卡 | 受影响的引用 |
|---|---|---|---|---|
| `2026-12-01 15:16:55 UTC` | 首次起草与自审 | 按 `plan-template.md` `v2.6` 起草 `CPS-01..CPS-09` 完整计划并纳入 `REL-CPS-01` | — | 全文首次建档 |
| `2026-12-01 16:21:01 UTC` | R1 双审（Codex FAIL + Claude FAIL）修复 | 关闭 R1 P0/P1/P2：补充调用方与 `authz_audit`、遗留键兼容、移出 `/cancel-all` 与 `/path/provision`、拆出 `CPS-10`/`CPS-11`、缓存同步引擎、立 `DEP-CPS-04` | `CPS-03 -> CPS-03, CPS-10`；`CPS-04 -> CPS-04, CPS-11` | 全文与索引 |
| `2026-12-01 16:41:17 UTC` | R2 双审（Codex FAIL + Claude FAIL）修复 | 关闭全部 R2 P0/P1/P2：升级祖先链并集求值、EUID `id` 校验、移除虚假 `cl_router` PAT 断言、新增 `CPS-12` 覆盖 `buck_router`、明确 `ensure_admin` 全仓 6 域 23 处、修正 `artifacts` 无前导 `/` 键与 `DEFER-CPS-05`、补入 `push_queue_service.rs:3824`、升级 7 表面兼容审计 | 新增 `CPS-12`；重定 `CPS-03`/`CPS-10` 边界 | 全文与索引 |
| `2026-12-01 18:04:00 UTC` | R3 双审（Codex FAIL + Claude FAIL）修复 | 关闭 R3 P1-1/2/4/5/6 与全部 P2：归口求值器并拆出 `CPS-13`、拆出 `CPS-14`、补全 `CPS-07` 测试写集、修正 `/path/provision` `404` 与顶层 `--config`、修正 `CPS-08` ER-04 顺序、提升词法 `GC-11` | 自 `CPS-02` 拆出 `CPS-13`；自 `CPS-08` 拆出 `CPS-14`（`audit`） | 全文与索引 |
| `2026-12-01 18:33:20 UTC` | R4 双审（Codex FAIL + Claude FAIL）修复 | 关闭 R4 P1-2 与全部 10 项 P2：增拆 `CPS-15..CPS-19`、`CPS-09` VER 拆 7 门、字符偏移 `GC-11`、`builder.rs:92-94` 主动校验、`ensure_admin` 5 处 `WriteActor` + `PUT /commits/{sha}/binding`、`buck` 统一 `EditChangeList`、`CPS-08` ER-08 parity 预检、`CPS-09` 最终树门 | 自 `CPS-01/02/04/05/06` 拆出 `CPS-15..CPS-19`（共 19 卡） | 全文与索引 |
| `2026-12-01 18:52:16 UTC` | R5 双审（Codex FAIL + Claude FAIL）修复 | 彻底关闭 R5 唯一剩余 P1（G-03 单谓词/单端点原子计数）与全部 8 项 P2（Codex 2 P2 + Claude 6 P2）：① 按 G-09 将多端点写路由卡逐端点拆分为 `CPS-20`（`delete-entry`）、`CPS-21`（`move-entry`）、`CPS-22`（`DELETE /tags/{name}`）、`CPS-23`（`artifacts::upload_object_fallback`）、`CPS-24`（`artifacts::commit`）、`CPS-25`（`merge-queue::retry` + `DELETE /remove` `410`）、`CPS-26`（`buck::file`）、`CPS-27`（`buck::manifest`）、`CPS-28`（`buck::complete`），同时将 `CedarContext::new`/`as_entities` 清零断言移为 `CPS-10`/`13`/`16`/`19` 的 VER 单门、将 `artifacts` 读回兼容移至 `CPS-05` AC8、拆清 `CPS-03` AC2 并去掉 `CPS-07` AC2 冗余子句、将 `CPS-08` Docker D 改为单工作流结论谓词、`CPS-09` AC1/AC2 改为单行完整性谓词并补齐 ER-08 parity 预检（共 28 卡，零复合谓词）；② 升级全局 `GC-11` 扫描器：在深度 0 遇 `,`/外层 `}` 停止（修复 `push_queue_service.rs:595` 字段属性多遮罩）、在完整遮罩文本上跨行匹配 `x.unwrap\n()`、用 `--diff-base "$CARD_BASE"` 替代 `--diff-added` 消除暂存/工作区行号偏移与退出码 1 歧义、修正 GC-11 口径中 `context.rs:49` 描述；③ `CPS-09` VER4/VER5 改用变量先完整捕获 `libra show` 输出再 `awk` 解析，避免 `pipefail` 下 SIGPIPE；④ 在 `CPS-15` AC6 与 `CPS-14` 表面 ③ 显式断言并说明历史含子仓基线出现 `DiffVerdict::Match` 但 `role_differences` 非空的组合 | 拆出 `CPS-20..CPS-28`（共 28 卡） | 全文（GAP、评审结论、ADR-CPS-01/03/04、GC-11、ER-04、实施顺序、依赖表、发布分组、审计表、28 张卡、测试矩阵、追溯表、`Review log`、`plan-status.md`、`README.md`） |
| `2026-12-01 19:21:28 UTC` | R6 双审（Codex FAIL：0 P0 / 2 P1；Claude FAIL：0 P0 / 2 P1 / 7 P2）全量闭环 | ① 按 Codex P1-1 与 Claude P2-3 自 `CPS-10` 拆出 `CPS-29`（`cedar_guard` 中间件接入），使 `CPS-10` 将 `shadow` 放行与 `authz_would_deny` 日志分列为两条独立单谓词 AC；并将全部 HTTP 写路由卡的 `enforce` `403` 与零副作用拆成独立单谓词 AC、去掉全部 `shadow` 复合 `并` 句、合并 `CPS-05` 非法仓路径单一输入类并拆分 `CPS-18`/`CPS-27`/`CPS-28` 复合测试名、移除 `CPS-21` 无 AC 对应的 `move_entry_trunk_regression`；② 按 Codex P1-2 与 Claude P2-4 将退役 `410` 回归（`/cancel-all`、`/remove/{cl_link}`）从 `CPS-06`/`CPS-25` 彻底移出、统一归口 `CPS-14` 表面 ⑧，实现严格 100% 单端点一卡一轴；③ 按 Claude P1-1 与 P2-1 将 `CPS-19` VER3 与 `CPS-16` VER2 改为精确提取函数体的可执行 `awk` + 三分支 `rg` 命令（不再误命中 `decide_acl_change` `authz.rs:50` 或 `context.rs:81`）；④ 按 Claude P1-2 与 P2-7 为 `CPS-02`/`CPS-05`/`CPS-18`/`CPS-23`/`CPS-12`/`CPS-26`/`CPS-27` 全部 7 张卡补齐 ER-06 同卡文档同步门（`CPS-05` 含 `docs/errors{,.en}.md`）；⑤ 按 Claude P2-2 统一全篇与审计表的直接 G-09 `split-from` 谱系；⑥ 按 Claude P2-6 为 `GC-11` 词法遮罩增加泛型尖括号 `<...>` 深度跟踪并实测验证（共 29 卡） | 自 `CPS-10` 拆出 `CPS-29`（共 29 卡） | 全文、DAG、审计表、29 张卡、测试矩阵、追溯表、`Review log`、`plan-status.md`、`README.md` |
| `2026-12-01 19:49:43 UTC` | R7 双审（Codex FAIL：0 P0 / 2 P1 / 2 P2；Claude FAIL：0 P0 / 3 P1 / 10 P2）全量闭环 | ① 按 Codex P1-1 与 Claude P1-1 将 `CPS-14` VER3 改为精准运行真实 410 测试 `api::router::push_queue_router::tests::tp06_gone_handlers_return_410`（`push_queue_router.rs:376-409`，断言 `1 passed`），并新增 VER4 `api::router::preview_router::tests::path_provision_is_storage_only`（`preview_router.rs:733-741`，断言 `1 passed`）覆盖表面 ⑧ 的 `404`（`CPS-14` VER 升为 `5/20`）；② 按 Claude P1-2 与 Codex P2-1 修正 `ADR-CPS-03` 去掉 `CPS-06`/`CPS-25` 残留的退役 `410` 归属描述，统一归口 `CPS-14` 表面 ⑧；③ 按 Claude P1-3 修正终态卡 `CPS-09` AC3 范围补入 `CPS-29`（`CPS-01..CPS-08`、`CPS-10..CPS-29`）；④ 按 Codex P1-2 与 Claude P2-1 修复 `GC-11` 扫描器嵌套泛型 `>>` 与 `a < b` 漏遮/过遮问题（不再跳过 `<<`/`>>`、仅在 `pd==bd==0` 跟踪角括号深度、`;`/`{`/`}` 仅要求 `pd==bd==0` 并复位 `ad=0`、`,` 仍要求 `ad==0`），并实测覆盖 `Result<Vec<u8>, Vec<u8>>`、`Option<Arc<dyn Fn() + Send + Sync>>` 与位运算/比较 8 组边界用例；⑤ 全量吸收全部 P2：修正实施顺序直接父卡谱系、`REL-CPS-01` 代码卡计数 `26`、修订历史按 UTC 升序排列、`CPS-13` 同卡 ER-06 文档门、`CPS-19` AC5 明确 `QueueExecutionDecision::Freeze` 并新增 AC7 将 `decide_queue_execution` shadow 日志 `resource` 改为目标 CL 路径（`AC=7/8`）、修正 `artifacts_router.rs` 精确锚点（`batch:416-432`、`commit:451-467`、`upload_object_fallback:487-529`）、拆分全部跨 AC 复合测试名（单一等价输入类按类保留）并在各路由卡 `shadow` 用例以 `reader` 主体验证 `authorize_http_action` 接线与 `CPS-23` 零对象写入测试 | 无新拆卡（维持 29 卡） | `ADR-CPS-03`、实施顺序、`REL-CPS-01`、审计表、`GC-11`、`CPS-13/10/04/20/17/21/11/22/05/18/23/24/06/25/19/12/26/27/28/14/09`、测试矩阵、追溯表、`Review log`、`plan-status.md`、`README.md` |
| `2026-12-01 19:58:57 UTC` | R8 双审（Claude PASS：0 P0 / 0 P1 / 6 P2；Codex FAIL：0 P0 / 1 P1 / 0 P2）全量闭环 | ① 按 Codex R8 唯一 P1-1 自 `CPS-14` 前置拆出测试卡 `CPS-30`（`src/api/api_router.rs` `#[cfg(test)] mod tests`，参照 `:219-238` `Storage::mock()`），新增真实 HTTP `oneshot` 回归测试 `review_path_provision_returns_404` 发送 `POST /api/v1/path/provision` 至 review `routers_for(PushPolicy::Review)` 并断言 `StatusCode::NOT_FOUND`（`404`），在 `CPS-14` VER4 直接引用该测试、保留 `path_provision_is_storage_only` 为 VER5（`CPS-14` VER `6/20`），并同步更新 30 卡 DAG/审计表/`REL-CPS-01`（27 张代码卡）/`CPS-09`（29 张前驱卡 `CPS-01..08, CPS-10..30`）；② 吸收 Claude R8 全部 6 项 P2：拆清 `CPS-01` `repos_legacy_non_slash_warns` 与 `repos_legacy_non_slash_skips_index`、为 `CPS-14` VER3 补齐 `source .env.test && ` 前缀、统一全部 `preview_router.rs:733-741` 行号锚点、更新 `GC-11` 口径说明（含角括号深度规则与 `api_router.rs:156,180` 增量模式）、统一评审结论轮次表述并在 `Review log` R8 行完整登记 8 组 `GC-11` 实测用例与结果 | 自 `CPS-14` 前置拆出 `CPS-30`（共 30 卡） | 适用范围、评审结论、`GC-11`、ER-04、实施顺序、依赖表、`REL-CPS-01`、审计表、`CPS-01/30/14/09`、测试矩阵、追溯表、里程碑、`Review log`、完成判据、`plan-status.md`、`README.md` |
| `2026-12-01 20:10:29 UTC` | R9 双审（Claude PASS：0 P0 / 0 P1 / 7 P2；Codex FAIL：0 P0 / 1 P1 / 3 P2）全量闭环 | ① 按 Codex R9 唯一 P1 与 Claude P2-6 依 `plan-template.md:431` G-04 将纯测试卡 `CPS-30` 的 `landing/prod-files` 修正为 `0/0`（审计表与卡内 `Granularity` 同步），并补充 G-02/GC-01 独立成卡合规说明（所保护的 `404` 属既有 `plan-20260923` ADR-FU-05 行为，本计划无对应生产实现卡可并回）；② 吸收全部 Codex/Claude P2：`CPS-30` 拆清 AC2/AC3（`AC=3/8`）并将 VER1 扩至 `api::api_router::tests`（覆盖新增 `review_path_provision_returns_404` 及既有 `/api/v1/bots/1/tokens` `404`）且修正源码锚点为 `api_router.rs:202-238`（状态构造 `:204-217`，`oneshot` `:219-238`）、修正 `CPS-14` 描述 `26 -> 27` 张代码成员卡、修正 `plan-status.md:1998` `DEP-CPS-03` 覆盖 `CPS-01..07/10..30`（含 `CPS-14`）、还原修订历史 R5 行原卡数 `28`、明确 `:31` 既有路由表测试 vs `CPS-30` HTTP `404` 测试区分、明确 `CPS-01` `repos_legacy_non_slash_skips_index` 落位 `contract::policy::builder::tests` 过滤器 | 无新拆卡（维持 30 卡） | `:31`、修订历史、审计表、`CPS-01`、`CPS-30`、`CPS-14`、追溯表、`Review log`、`plan-status.md`、`README.md` |
| `2026-12-01 20:14:48 UTC` | R10 双审（Claude PASS：0 P0 / 0 P1 / 5 P2；Codex FAIL：0 P0 / 1 P1 / 0 P2）全量闭环 | ① 按 Codex R10 唯一 P1 修订「完成判据」明确区分 `cargo test` 测试命令（非零通过且零跳过）与静态守卫/配置校验/人工核对项（按各自声明判据通过）；② 吸收 Claude R10 全部 5 项 P2：修正 `GC-11` 措辞区分 3 个 `--diff-base` 文件与全文件目标、在 ER-02/完成判据写明 `G-01..G-13`（G-13 不适用）、在 `CPS-30` 补齐 `plan-template.md:416` G-02 独立 API 切面依据、统一追溯表 `CPS-14` 锚点为 `api_router.rs:202-238`、修正 `plan-status.md:1998` `DEP-CPS-03` 空格与 UTC 时间戳 | 无新拆卡（维持 30 卡） | `GC-11`、ER-02、`CPS-30`、追溯表、完成判据、`Review log`、`plan-status.md`、`README.md` |
| `2026-12-01 20:19:00 UTC` | R11 双审（Codex FAIL：0 P0 / 1 P1 / 0 P2；Claude FAIL：0 P0 / 1 P1 / 5 P2）全量闭环 | ① 按双审共指的唯一 P1，在「Verification 判定口径」建立单一权威测试通过/跳过/`#[ignore]` 规则并由 `GC-06` 与「完成判据」统一引用：将「跳过」明确限定为测试内软跳过，实测盘点仓库既有 5 条 `#[ignore]` 用例（`snapshot_reader_retention_tests.rs:450`、`smart.rs:2714`、`native_projection_tests.rs:440`、`integration_fastcdc_libra.rs:340,442`），要求严禁新增 `#[ignore]` 且 `ignored` 计数严格等于 `CARD_BASE` 基线；② 吸收 Claude R11 全部 5 项 P2：「任务卡粒度规则（强制）」导语同步为 `G-01..G-13`（G-13 不适用）、完成判据补齐 `0 errors / 0 warnings` 无新增 crate 级 `#[allow(...)]` 与每卡 `Rollback mode` 验证条目、`plan-status.md:1998` `DEP-CPS-03` 时间戳移入括号内，并在 `Review log` R11 行登记全部 18 个目标文件实测 `GC-11` 基线退出码 | 无新拆卡（维持 30 卡） | `GC-06`、「任务卡粒度规则（强制）」、「Verification 判定口径」、完成判据、`Review log`、`plan-status.md`、`README.md` |
| `2026-12-01 20:25:42 UTC` | R12 双审（Codex PASS：0 P0 / 0 P1 / 2 P2；Claude FAIL：0 P0 / 1 P1 / 4 P2）全量闭环 | ① 按 Claude R12 唯一 P1 完善「Verification 判定口径」与「完成判据」：将「零测试内软跳过」严格限定于本计划新增 `(new)` 测试与全部卡内 focused `cargo test` 过滤器（且 `MEGA2_IT_SKIP_GIT_CLI` 未设置或为 `0`），同时实测盘点仓库既有与本计划无关的 `--all` 环境软跳过清单（`lock.rs:406`、`snowflake_worker.rs:126`、`server_signing.rs:908`、`test_support.rs:27,33,47,53,62,67`、`integration_vault.rs:886,936`、`integration_oci.rs:547`），规定 `CPS-08`/`CPS-09` 执行 `--all -- --nocapture` 并以 `rg -i '(skipping|SKIP:)'` 核对软跳过仅落于上述清单且不超出 `CARD_BASE` 基线、本计划新增与授权用例零软跳过；② 吸收全部 6 项 P2（Codex 2 + Claude 4）：明确默认特性（`Cargo.toml:27` `default = []`）下 `--all` 编译并报告 **3 条**既有 `#[ignore]`（`snapshot_reader_retention_tests.rs:450`、`smart.rs:2714`［裸 `#[ignore]` 无 reason 字符串］、`native_projection_tests.rs:440`），`integration_fastcdc_libra.rs:340,442` 2 条位于 `#![cfg(feature = "fastcdc")]` 下仅 `--features fastcdc` 出现；在 `GC-11` 与 `Review log` 注明新建文件 `src/contract/policy/scope.rs` 基线为 `N/A`；补齐 3 个 `--diff-base` 文件的实测全文件/增量模式双退出码（`full_rc=1` / `--diff-base HEAD rc=0`）并修正行号锚点引用 | 无新拆卡（维持 30 卡） | `GC-11`、「Verification 判定口径」、「测试矩阵」、「Review log」、「完成判据」、`plan-status.md`、`README.md` |
| `2026-12-01 20:41:02 UTC` | R13 双审（Codex FAIL：0 P0 / 2 P1 / 0 P2；Claude FAIL：0 P0 / 1 P1 / 4 P2）全量闭环 | ① 彻底消除 Codex R13 P1-1/P1-2 与 Claude R13 P1-1/P2-2/P2-3：移除脆弱且受 `tracing` 订阅器竞态与生产日志误命中影响的 `--all -- --nocapture` + `rg` 文本匹配及封闭黑名单判据，统一全篇 `source .env.test && cargo test --all` 命令文本，改为**静态 diff 零新增软跳过 + 本计划全部 focused 过滤器与 `(new)` 用例非零通过且零软跳过 + `--all` 全目标 `exit 0` / `0 failed` / `MEGA2_IT_SKIP_GIT_CLI` 未设或为 `0` / 默认特性 `ignored == 3 == CARD_BASE`** 的确定性闭环（并如实列举仓库既有与本计划无关的环境条件软跳过典型示例，补齐 `tests/integration_website_auth.rs:131-136` [`.env.test:35` 默认注释 `WEBSITE_IT`] 及全仓普查发现的其它无关集成用例）；② 修正 Claude R13 P2-1 与 P2-4：同步 `plan-status.md:1661,1681` 与 `README.md:1052` 均推进至 R14 双审阶段；将「任务卡粒度审计表」导语准确修正为「任务卡粒度规则（强制）」导语（不再硬编码易漂移行号） | 无新拆卡（维持 30 卡） | 「Verification 判定口径」、「测试矩阵」、「Review log」、「完成判据」、`plan-status.md`、`README.md` |
| `2026-12-01 20:46:46 UTC` | R14 双审（Claude PASS：0 P0 / 0 P1 / 5 P2；Codex FAIL：0 P0 / 1 P1 / 1 P2）全量闭环 | ① 按 Codex R14 唯一 P1 与 Claude R14 P2-2 遵循 `plan-template.md:247,260`，为全篇全部 `cargo test -p mega2 --lib ...` 及 `CPS-08` `cargo test --all` 统一补齐 `source .env.test && ` 前缀（零遗漏裸 `cargo test` 命令）；② 吸收 Codex 1 P2 与 Claude 其余 4 项 P2：移除易漂移 `:319` 行号统一引用章节名「任务卡粒度规则（强制）」导语、补齐可重复执行的 `CARD_BASE` 静态 diff 零新增 `#[ignore]`/软跳过三分支守卫、明确 `ignored == 3` 为全部 `test result:` 行求和且依赖 `Cargo.toml:24` `doctest = false`、并注明 `api::` 子串实际命中的全部模块及零软跳过核实结果 | 无新拆卡（维持 30 卡） | 全篇 `cargo test` 命令、「Verification 判定口径」、「测试矩阵」、「Review log」、`plan-status.md`、`README.md` |
| `2026-12-01 20:55:10 UTC` | R15 双审（Claude PASS：0 P0 / 0 P1 / 3 P2；Codex FAIL：0 P0 / 1 P1 / 0 P2）全量闭环 | 关闭 Codex R15 唯一 P1 与 Claude R15 全部 3 项 P2（均集中于「Verification 判定口径」`CARD_BASE` 静态 diff 守卫）：① 拆分为 `raw="$(libra diff ...)" || { rc=$?; ... exit "$rc"; }` 与 `added="$(printf '%s\n' "$raw" | awk ...)" || ...` 两步，杜绝未开 `pipefail` 时管道吞掉 `libra diff` 退出码；② 给出字面化三分支 `if printf '%s\n' "$added" | rg -n ...` 命令（兼容 `set -e` 与默认 shell）；③ 补齐本卡新建 `src/`/`tests/` 文件（如 `CPS-03` `src/contract/policy/scope.rs`）的全文件三分支 `rg` 扫描指令，杜绝未跟踪新文件逃逸 `libra diff` | 无新拆卡（维持 30 卡） | 「Verification 判定口径」、「Review log」、`plan-status.md`、`README.md` |

## 已决议设计决策

实现时若需偏离本节，必须先修改计划并说明原因，不得在代码中静默改语义。

### ADR-CPS-01: 单一根文件 EUID 路径校验、祖先链并集增量授权与多仓审计投影

- **Status:** Accepted
- **Context:** `mega.cedarschema:4` 中 `entity Repository` 无父类型，`mega_policies.cedar:6-46` 只对单一 `resource` 的角色属性与 `is_private` 求值。若仅按最长前缀解析出单个子仓实体 `Repository::"/project/a"` 并单次求值，会丢失根仓与中间祖先的管理员/维护者/只读/公开授权，事实上造成可被根路径绕过的隐性收窄。同时，`/.mega_cedar.json` `repos` 映射的键是完整 Cedar EUID（如 `Repository::"/"`、`Repository::"repo"`），且当前 `builder.rs:92-94` 对 `euid` 仅做可选检查（缺失或非字符串时跳过语义校验、留待 `:57` 反序列化返 `BuilderError::Json`）。
- **Decision:**
  1. **构建期 `repos` EUID 主动校验与实体 ID 校验（`builder.rs:86-98`）：** 在 `validate_semantics` 处理 `"repos"` 分区时，主动要求每一项必须包含字符串类型 `euid` 字段并将其解析为 `SaturnEUid`（缺失、非字符串或无法解析均统一返回 `BuilderError::InvalidUid`），随后按实体 ID 部分 `id = euid.id().as_ref()` 分支：
     - `id.starts_with('/')`：强制校验 JSON 外层键与 `euid` 相等并执行 `validate_repo_config_id(id)`——仅允许 `"/"` 或 `"/<seg>[/<seg>...]"`，拒绝非根尾斜杠、`//`、`.`、`..`、NUL/控制字符或外层键与 `euid` 不等（违反均返 `BuilderError::InvalidUid`，UN-16 保留上一有效快照）；
     - `!id.starts_with('/')`（如历史夹具 `Repository::"repo"`、`Repository::"other"`、`Repository::"v10"`）：维持既有解析不因路径规范拒收，记录 `tracing::warn!(event = "authz_legacy_non_canonical_repo_key_ignored", euid = %euid)` 并在路径解析索引中跳过，确保零破坏存量测试与历史快照；
  2. **配置 ID 校验 vs 请求路径规范化对照表：**

     | 输入示例 | 配置实体 ID（`validate_repo_config_id`，已剥离 `Repository::"..."`） | 运行时请求路径（`canonicalize_request_path`） |
     |---|---|---|
     | `"/"` / `""` | `"/"` 合法；`""` 属遗留非 `/` 跳过 | `Ok("/")` |
     | `"/project/a"` | `Ok("/project/a")` | `Ok("/project/a")` |
     | `"/project/a/"` | `Err(InvalidUid)`（配置禁止非根尾斜杠） | `Ok("/project/a")`（剥离尾斜杠） |
     | `"project/a"` | 遗留非 `/`：告警并跳过路径解析 | `Ok("/project/a")`（补齐前导 `/`） |
     | `"/a//b"`、`"/a/./b"`、`"/a/../b"`、NUL/控制字符 | `Err(InvalidUid)` | `Err(PathNormalizeError)` → `Missing`（fail-closed） |

  3. **祖先链并集增量求值（`resource.rs` + `context.rs`）：**
     - `resolve_ancestor_resources(path, store)` 先经 `canonicalize_request_path` 规范化，若非法或缺失根 `Repository::"/"` 恒返 `Missing`（fail-closed）；否则按组件边界沿 `/a/b/c → /a/b → /a → /` 收集 `store` 中存在的全部规范 `Repository` 实体链（严禁 `starts_with`，保证 `/app2` 不匹配 `/app`）；
     - `evaluate_additive_path_action(snapshot, principal, action, path)` 对实体链中**每一个**匹配 `Repository` 执行 Cedar 求值，**任一祖先仓库允许即放行**（逻辑或并集）。由此数学保证：根/中间祖先的 `admins`/`maintainers`/`readers` 与公开读（`is_private = false`）在所有后代路径持续生效（严格单调增量），而仅被授予 `/project/a` 的角色仅在 `/project/a/**` 生效、对兄弟路径 `/project/b/**` 与根 `/` 拒绝；
     - 全部 5 处生产调用方闭环：`cedar_guard`、`git_protocol::decide_push`、`ceres::traces::auth::cedar_allows` 与 `mono_api_service::authz::decide_queue_execution`（经 `push_queue_service.rs:3824` 传入 `cl.path`）均走祖先链增量求值；`decide_acl_change` 显式锁定根 `"/"`（UN-19）；
     - 收窄型子路径多文件包含校验与 `preview_router` HTTP 读路由 `viewRepo` 明确延后登记于 `DEFER-CPS-03` 与 `DEFER-CPS-04`；
  4. **多仓角色审计投影与 `compare` 语义稳定性（`authz_audit.rs`）：**
     - `RoleProjection` 根集合（`admins`/`maintainers`/`readers`）严格限定于 `Repository::"/"`，新增按仓路径分键的子仓角色投影字段并标注 `#[serde(default)]`，确保 `commands/authz_audit.rs:277-278` 对已落盘历史 `BaselineArtifact` JSON 反序列化兼容（同步更新 `src/contract/policy/mod.rs:713-718` `acl_audit_scenarios` 结构体字面量）；
     - 语义稳定性边界：对存量仅含根仓 `Repository::"/"` 的快照，`compare`（`authz_audit.rs:422-456`）产出的 `diff_verdict`、`closure_count` 与 `role_differences` 完全不变；若历史基线曾把子仓或遗留非 `/` 仓管理员混入全局 `admins` 且快照未改，升级后 `compare` 将因 `digest` 未变返回 `DiffVerdict::Match`，但**同时**因根集合收窄产出非空 `role_differences`（`lost the role`）与更小的 `closure_count`（在 `CPS-15` 显式断言该组合，并在 `CPS-14` 表面 ③ 审计及 `docs/manual/authz{,.en}.md` 升级指引中明示，避免运维误读）。
- **Alternatives considered:** 单取最长前缀单次求值（拒绝：破坏增量不变式导致根维护者在子路径被拒）；保留缺失 `euid` 落入 `BuilderError::Json`（拒绝：与 `repos` 路径语义校验错误契约分裂）。
- **Consequences:** 存量仅含根仓与遗留非 `/` 键的 ACL 平稳升级；HTTP、Git push、Traces 与队列执行四条链路共享同一单调增量数学语义。
- **Revisit when:** 需要收窄型子路径隔离时启动 `DEFER-CPS-03`。

### ADR-CPS-02: `RequestScope + CanonicalPathPrefix` 与 `OnceLock` 缓存同步引擎

- **Status:** Accepted
- **Context:** Plan B `ServicePrincipal` 需要对单次请求施加「动作白名单 ∩ 允许路径前缀」运行时收缩；源码中 `EntitySnapshot`（`builder.rs:38-50`）已缓存 `entities`，但 `decide_guard`（`cedar_guard.rs:209`）每请求重调 `CedarContext::new`（`context.rs:49` 含生产 `.unwrap()`）与 `as_entities`（`context.rs:81`）。
- **Decision:**
  1. 为 `ActionEnum`（`policy/mod.rs:31`）补 `#[derive(Hash)]`；在 `src/contract/policy/scope.rs` 定义 `CanonicalPathPrefix` 与 `RequestScope::{Unconstrained, Restricted { allowed_actions, allowed_path_prefixes }}`（空集或组件边界不命中均为 fail-closed）；
  2. 在 `context.rs` 移除 `:49` 生产 `.unwrap()`，建立 `OnceLock` 缓存的静态 `(Schema, PolicySet, Authorizer)`，提供同步函数 `evaluate_additive_path_action(snapshot, principal, action, path)` 直接借用 `snapshot.entities()`（零每请求 `Schema`/`PolicySet`/`Entities` 重建）；
  3. 在 `cedar_guard.rs` 提供唯一权威同步函数 `pub fn authorize_http_action(state, principal_type, principal_id, action, resource, scope) -> Result<(), ApiError>`，请求级 `scope` 经 `Option<Extension<RequestScope>>` 注入（缺省 `Unconstrained`），先判 `RequestScope` 再调 `evaluate_additive_path_action`，保持 `off`/`shadow`/`enforce` 三态与既定 `permit-all`/空快照前提不变。
- **Alternatives considered:** 保留每请求 `CedarContext::new`（拒绝：重复解析 schema/policies 并保留生产 `.unwrap()`）。
- **Consequences:** 所有写路由可直接同步调用单一授权函数，且零额外异步传染或每请求实体重建。
- **Revisit when:** 引入非路径维度全局 scope 变体时扩展 `RequestScope`。

### ADR-CPS-03: Review 活动写路由与 23 处 `ensure_admin` 统一动作映射及认证边界

- **Status:** Accepted
- **Context:** 核实源码确认：`cedar_guard` 中间件仅拦截 `/cl/*`（UN-22 已用请求级 `OptionalSessionUser` 单次解析），且 `cl_router` 全部写路由及 `cl_detail`/`cl_commits` 均用 Cookie-only `LoginUser`；`ensure_admin` 全仓 23 处调用中 18 处使用 `LoginUser`、5 处使用可接受 PAT 的 `WriteActor`（`commit_router.rs:58`、`repo_router.rs:38`、`webhook_router.rs:104,157,185`）；`mega_policies.cedar:6-46` 授予 `readers` 与公开仓所有人 `createChangeList`，仅授予 `maintainers`/`admins` `editChangeList` 与 `pushRepo`。
- **Decision:**
  1. **认证先于授权边界：**
     - `WriteActor` / `MaybeWriteActor` 路由（`preview`/`tag`/`artifacts`/`merge-queue` 以及 5 处 `WriteActor` `ensure_admin`：`commit_router.rs:58` `PUT /commits/{sha}/binding`、`repo_router.rs:38` `POST /clone`、`webhook_router.rs:104,157,185`）与 Cookie-only `LoginUser` 路由（`buck` 与其余 18 处 `ensure_admin`：`admin_router` 3、`group_router` 9、`push_queue_router` 6）：无有效凭据或无效 PAT 在进入 `authorize_http_action` 前即返回 `401 Unauthorized`；认证通过后权限不足在 `enforce` 下返回 `403 Forbidden`；
     - `/cl/*` 经 `cedar_guard` 保护：保持 UN-22 `OptionalSessionUser` 单次解析（公开只读路由支持匿名 `viewRepo`，需 `LoginUser` 的写/私有读路由保持 Cookie-only，不虚构 `cl_router` PAT 支持）；
  2. **逐域动作与路径映射（各 handler 直接调 `authorize_http_action`，不修改共享 `write_requester` 避免跨卡提前接线）：**
     - `preview_router` 4 路由（`CPS-04`/`20`/`17`/`21`）：`create-entry`（`CPS-04`）与 `delete-entry`（`CPS-20`）授权规范化目标路径 `join(json.path, json.name)`（`name` 为空回退 `json.path`）、`edit/save`（`CPS-17`）授权 `json.path`、`move-entry`（`CPS-21`）对 `from_path` 与 `to_path` 双路径分别授权 → `ActionEnum::PushRepo`（`/path/provision` 保持 storage-only `Out of scope`）；
     - `tag_router` 2 路由（`CPS-11`/`22`）：`POST /tags`（`CPS-11`）取规范化 `req.path_context`、`DELETE /tags/{name}`（`CPS-22`）取 `normalize_tag_selector_path(query.path)`（`:346-347`）→ `ActionEnum::PushRepo`；
     - `artifacts_router` 3 路由（`CPS-05`/`18`/`23`/`24`）：`CPS-05` 移除 Axum `Path` 后的二次有损解码，单次校验 `repo`（拒绝 `%2e%2e`/`%252e%252e`/`..`/`.`/空段/非法 UTF-8 返回 `400`），保持持久化 `artifact_sets.repo` 与既有读路由无前导 `/` 键格式不变；`CPS-18`（`batch`）、`CPS-23`（`upload_object_fallback` 于读体 `into_data_stream` 前中止）、`CPS-24`（`commit`）逐路由按 `format!("/{repo}")` 接入 `ActionEnum::PushRepo`（全局 UUID `artifact_objects` 跨仓绑定另记 `DEFER-CPS-05`）；
     - `merge_queue_router` 2 活动写路由与执行期路径化（`CPS-06`/`25`/`19`）：`CPS-06`（仅 `POST /add`）与 `CPS-25`（仅 `POST /retry/{cl_link}`）按目标 CL `cl.path` 接入 `ActionEnum::ApproveChangeList`（未知 CL 按 `GuardResource::UnknownLink` fail-closed）；已退役的 `POST /cancel-all` 与 `DELETE /remove/{cl_link}` `410` 统一归口 `CPS-14` 表面 ⑧ 回归验证（`api::router::push_queue_router::tests::tp06_gone_handlers_return_410`）；`CPS-19` 将 `decide_queue_execution` 与唯一生产调用方 `push_queue_service.rs:3824` 改为传入 `cl.path` 走共享 `evaluate_additive_path_action`，并将 `decide_queue_execution` 的 `shadow` 日志 `resource` 字段改为目标 CL 规范化路径（`decide_acl_change` 显式保持根 `"/"`）；
     - `buck_router` 4 路由（`CPS-12`/`26`/`27`/`28`）：**全部 4 条路由均按 `ActionEnum::EditChangeList` 授权**——`POST /buck/session/start`（`CPS-12`）按 `payload.path`、`POST /buck/session/{cl_link}/file`（`CPS-26`，在获取上传 permit `:157` 与 `to_bytes` `:208` 前中止）、`/manifest`（`CPS-27`）与 `/complete`（`CPS-28`）按目标 CL `cl.path`。不将 `/session/start` 映射到 `CreateChangeList`，原因在于现行 `mega_policies.cedar:6-33` 向 `readers` 与公开仓所有人开放 `createChangeList`，改为 `EditChangeList` 可彻底封堵只读用户在 `enforce` 下预建死 Draft CL / Buck 会话的缺口；
     - `ensure_admin` 23 处调用（`CPS-07`）：在 `group_permission.rs` 拆出 `ensure_admin_with_scope(state, user, scope)` 并令 `ensure_admin` 默认传 `RequestScope::Unconstrained`，覆盖 `admin_router`（3，`LoginUser`）、`group_router`（9，`LoginUser`）、`push_queue_router`（6，`LoginUser`）、`repo_router`（1，`WriteActor`）、`commit_router`（1，`WriteActor`，`PUT /commits/{sha}/binding`）、`webhook_router`（3，`WriteActor`，含只读 `GET /webhooks`）全部 23 处：`enforce` 下走 `authorize_http_action(..., ActionEnum::AddAdmin, &GuardResource::Path("/"), scope)`，`off` 维持既有 `check_is_admin`（→ `AdminResolver::from_entity_store` → `extract_admin_usernames`），`shadow` 维持既有判定并同步调用 `authorize_http_action` 记录分歧 `authz_would_deny`。
- **Alternatives considered:** 将 `buck::session/start` 映射到 `CreateChangeList`（拒绝：在现行策略下留存只读用户预建死 Draft CL 与上传会话的半开口）；仅修改 `repo`/`commit`/`webhook` 而遗漏其余 18 处 `ensure_admin`（拒绝：造成同模块管理语义分裂）。
- **Consequences:** Review 全部活动写路由与管理路由收敛到唯一同步 `authorize_http_action` 事实源，且彻底封堵只读用户经 Buck API 预建会话。
- **Revisit when:** 引入细粒度管理动作或 `cl_router` 开放 PAT 时修订。

### ADR-CPS-04: `CPS-14` 发版前 8 表面书面兼容性审计清单

- **Status:** Accepted
- **Context:** G-12 与 ER-08 要求在执行单次 `patch` 发布前逐项证明全部变更对既有部署、持久化基线与客户端向后兼容，不得仅以「默认 `off`」替代逐表面审计。
- **Decision:** 独立审计卡 `CPS-14`（`Task type = audit`，位于 `CPS-08` 发版之前）必须逐项完成以下 8 个表面的旧/新行为对比与受影响配置评估，任一项不满足 `patch` 必须立即阻断 `REL-CPS-01`（先修设计或取得用户 `minor` 决策）：
  1. 已有 `off`/`shadow`/`enforce` 部署行为变化（默认 `config-review.toml` 正向保持 `"off"`；`shadow` 仅增日志不拒请求；`enforce` 获收口保护）；
  2. `/.mega_cedar.json` `repos` 校验（主动校验缺失/非字符串/非法 `euid` 返 `BuilderError::InvalidUid`、`/` 开头规范 EUID 校验与遗留非 `/` EUID 告警跳过）；
  3. `authz_audit` `RoleProjection` 兼容性与语义稳定性：新增子仓投影字段加 `#[serde(default)]` 保障历史已批准 `BaselineArtifact` JSON 反序列化零失败；核验存量仅根仓快照 `compare` 的 `closure_count`/`role_differences` 零变化，并明确评估历史含非根/遗留仓管理员基线在快照未变时出现「`DiffVerdict::Match` 但 `role_differences` 非空与 `closure_count` 降低」的组合及运维升级说明；
  4. `ensure_admin` 全仓 6 域 23 处路由（18 处 `LoginUser` + 5 处 `WriteActor`）在 `enforce` 下切换至根仓 Cedar `AddAdmin`（`off`/`shadow` 维持旧判定）；
  5. `artifacts_router` 移除二次解码在 review 与 `trunk` 双形态下对非法/双重编码（`%252e%252e` 等）改返 `400`（合法单次编码 `org%2Fproject` 及 `artifact_sets.repo` 无前导 `/` 数据库键格式完全不变）；
  6. 认证与授权边界：`/cl/*` 维持 `OptionalSessionUser`/`LoginUser`，各写门与 23 处 `ensure_admin`（逐项列明 5 处 `WriteActor`：`commit_router.rs:58` `PUT /commits/{sha}/binding`、`repo_router.rs:38` `POST /clone`、`webhook_router.rs:104,157,185` 与 18 处 `LoginUser`）均保持先 `401` 后 `403`；
  7. `buck_router` 4 条写路由（均映射 `EditChangeList`，含 `/session/start` 阻止只读用户预建死 Draft CL）在 `enforce` 下新增 `403`（`off`/`shadow` 零变化）；
  8. 已退役 `merge-queue` `/cancel-all`、`/remove/{cl_link}` 维持 `410` 与 review 未挂载 `storage_only_write_routers` `/path/provision` 维持 `404` 不变（`preview_router.rs:733-741`）。
- **Alternatives considered:** 泛泛概括兼容（拒绝：无法发现 `trunk` 双重编码、`Match` 但有 `role_differences` 或 `ensure_admin` 5 处 `WriteActor` 边界影响）。
- **Consequences:** `patch` 放行建立在可复查的逐表面证据之上。
- **Revisit when:** 审计判定需升 `minor` 时触发计划修订。

## 全局工程约束

本计划全量继承 [`plan-template.md`](plan-template.md) `v2.6` 与根 [`AGENTS.md`](../../AGENTS.md) 的 `GC-01..GC-12`：

- **GC-01 现状核实前置：** 开工前重新核对源码、配置、测试与文档锚点。
- **GC-02 单一事实源：** EUID 路径校验落 `builder.rs`、祖先链查找落 `resource.rs`、`RequestScope` 落 `scope.rs`、缓存同步引擎落 `context.rs`、HTTP 授权入口落 `cedar_guard.rs::authorize_http_action`、管理门落 `group_permission.rs::ensure_admin_with_scope`。
- **GC-03 Mega 目标项目与 mega2 扩展边界：** 增量路径级 ACL、`RequestScope` 与 review 全写入口接入同步记录在 `docs/manual/authz{,.en}.md` 与 `docs/refactoring/contract.md`。
- **GC-04 输出与错误契约：** 非法路径 `400`、认证缺失 `401`、Cedar 拒绝 `403`、已退役路由 `410`；错误映射变化成对同步 `docs/errors{,.en}.md`。
- **GC-05 文档同步：** 用户手册成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md`；架构契约同步 `docs/refactoring/contract.md`；运行时 OpenAPI 核验取自 `/api/openapi.json` 并运行 `source .env.test && cargo test -p mega2 --lib 'api::'`。
- **GC-06 测试覆盖：** 覆盖 `off`/`shadow`/`enforce` 三态、`trunk` 兼容与 A 表面 `permit-all`/空快照前提断言；测试通过、跳过与既有 `#[ignore]` 判定统一以「Verification 判定口径」为准。
- **GC-07 安全默认值：** 非法 `/` EUID、缺失 `euid`、非法请求路径、缺根仓、空/dirty 快照、空 `RequestScope` 全部 fail-closed。
- **GC-08 原子性与恢复：** 复用 `SharedEntityStore` UN-16 原子构建替换；本计划无 DB 迁移。
- **GC-09 并发与资源生命周期：** 测试使用 `test_db_connection` 独立 schema 与 `env_lock`。
- **GC-10 性能预算：** 祖先链查找 O(depth) 哈希探查，同步评估复用 `OnceLock` 静态引擎与 `EntitySnapshot::entities()`（零每请求实体重建）。
- **GC-11 生产 panic 禁止：** 本计划全部 27 张代码卡新增及改造的生产代码区零裸 `.unwrap()`/`.expect()`/`panic!()`，并清除 `context.rs:49` 既有 `.unwrap()`（`entitystore.rs` 既有 `RwLock` 锁读 `.unwrap()`、`preview_router.rs:443-445` 无关 `can_clone` 既有 `.unwrap()` 与 `api_router.rs:156,180` 无关 `get_blob_file`/`get_tree_file` 既有 `.unwrap()` 按 GC-13 不夹带重构，在本地提交前采用全局守卫 `--diff-base "$CARD_BASE"` 模式严格校验相对卡开工基线 `CARD_BASE` 的全部新增生产行；除 `context.rs:49`（由 `CPS-16` 清除）、上述 3 个采用 `--diff-base "$CARD_BASE"` 的文件（其中 `api_router.rs` 在 `CPS-30` 仅增 `#[cfg(test)]` 计 `0/0` 生产）以及由 `CPS-03` 新建的 `src/contract/policy/scope.rs`（新建文件基线 `N/A`，建成后直接运行全文件模式要求 `rc=0`）外，其余 14 个既有目标生产文件实测现存 0 处生产 unwrap，全部运行全文件模式）。
- **GC-12 精确提交：** 严格使用 Libra（`.libra`，禁止 `git`、`commit -a`、`--force`）。

## 执行检查必备需求（强制）

本计划全量遵守 [`plan-template.md`](plan-template.md) `v2.6` 的 `ER-01..ER-13`：

- **ER-01 开工前安全检查：** 执行 `libra status --short --branch` 确认 `main` 与工作区状态，记录本卡开工前基线 `CARD_BASE="$(libra rev-parse HEAD)"`（供含 GC-13 遗留 unwrap 文件的 `GC-11` `--diff-base "$CARD_BASE"` 守卫在提交前使用），确认 `.env.test` 存在并启动 `docker compose -f docker/docker-compose.test.yml up -d --wait`。
- **ER-02 / ER-03：** 刷新锚点并逐字段复核 `G-01..G-13`（本计划非回归/修复场景，G-13 不适用）与 `Granularity` 行；开工代码前须确认 `DEP-CPS-01` 与 `DEP-CPS-04` 已解除。
- **ER-04 每卡验收门（A/B/C/D 四组累加）：**
  - 27 张代码成员卡（`CPS-01..07`、`CPS-10..13`、`CPS-15..30`）在 `DEP-CPS-04` 确认后执行 `REL-CPS-01` **G-12 标准不推送窗口**：逐卡跑通 A 组 focused 门（含 A 表面要求：`src/contract/policy/**` 断言 `permit-all`/空快照前提、`src/api/**` 核验运行时 `/api/openapi.json`）、`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`，取得 ER-05 `PASS` 后做精确签名**本地**提交，保持 `in-progress / locally-accepted`，继承 `CPS-08` 最终树完整 C 与 D 覆盖。
  - 独立发版前审计卡 `CPS-14`（`Task type = audit`，`Release boundary = no-release`）在全部 27 张代码成员卡齐备后，逐项完成 `ADR-CPS-04` 8 表面书面兼容审计与 `config/config-review.toml` 正向 `"off"` / `config validate` 验证，确认 `patch` 增量足够并做精确本地文档提交（不递增版本、不推送）。
  - 唯一发布点卡（`CPS-08`）在 `CPS-14` 确认 `patch` 足够且满足 `DEP-CPS-03` 后，按 `plan-template.md:289` ER-04 C 严格顺序执行：① 先执行 ER-08 parity 预检（`rg -n '^version' Cargo.toml` 与 `rg -l '^\[package\]' --glob '**/Cargo.toml'` 复核唯一版本面），再递增根 `Cargo.toml` 一处 `version` 并用 Cargo 工具链刷新 `Cargo.lock`；② 在 **bump 后最终待提交树**上跑通完整 C 门（`fmt`/`clippy`/`source .env.test && cargo test --all`/`cargo build`/`cargo build --tests` + 双形态 `/api/openapi.json`）；③ 取得自身 ER-05 `PASS`、ER-07 签名提交并推送 `origin/main`；④ 等待 `mega2`/`megaui` `main` CI 绿灯并冻结 `MEGA2_VERIFIED_SHA`/`MEGAUI_VERIFIED_SHA`；⑤ 分两段循环预检两仓读权限+远端 `main` HEAD 与远端无同名 `HTTP 404`；⑥ 在两仓本地创建标注 tag `v<version>` 并以 Libra 解引用断言等于各自冻结绿灯 SHA；⑦ 推送两仓 tag、执行远端两步解引用核验、创建两仓人工 GitHub Release 并等待两仓 `docker.yml` 全部 D 门绿灯。
  - **2026-12-01 实测 D 组远端工作流映射（执行时重读）：**
    - `push main` → `.github/workflows/repository-gates.yml` / `linux`（无路径过滤）；命中 `.github/workflows/mono-engine-deploy.yml`、`src/**`、`config/**`、`Cargo.toml`、`Cargo.lock`、`Dockerfile`、`.dockerignore` 时触发 `.github/workflows/mono-engine-deploy.yml` / `build-and-push`；
    - `push v*` tag → `.github/workflows/docker.yml` / `release-gate`、`build`、`docker`（唯一版本 tag 的 Docker D 不可延期）。
  - 组外终态仅证据收口卡（`CPS-09`）在 `CPS-08` 全部 D 门 `success` 后，按 `AGENTS.md` 与 `plan-template.md:295` 在推送 `main` 前执行版本面 parity 预检（`rg -n '^version' Cargo.toml` 与 `rg -l '^\[package\]' --glob '**/Cargo.toml'`）及最终树本地三门与两次 build（`fmt`/`clippy`/`source .env.test && cargo test --all`/`cargo build`/`cargo build --tests`），完成无版本终态证据提交并推送 `main`（自身推送的 D 结果按终止链末端提交例外补记）。
- **ER-05..ER-13：** 严守 review `PASS`、双语文档同步、ER-07 `gpgsig` + `Signed-off-by` 双校验、ER-11 脱敏与 ER-13 测试库清理。

## 实施顺序

本计划全量 30 张卡因共享记账文件按 G-10 ① 随各卡精确提交同步，严格串行（遵循 G-09 编号不重排与直接父卡谱系：`CPS-15` 自 `CPS-01` 拆出、`CPS-16` 与 `CPS-13` 自 `CPS-02` 拆出、`CPS-10` 自 `CPS-03` 拆出、`CPS-29` 自 `CPS-10` 拆出、`CPS-20`/`CPS-17`/`CPS-11` 自 `CPS-04` 拆出、`CPS-21` 自 `CPS-17` 拆出、`CPS-22` 自 `CPS-11` 拆出、`CPS-18` 自 `CPS-05` 拆出、`CPS-23`/`CPS-24` 自 `CPS-18` 拆出、`CPS-25`/`CPS-19` 自 `CPS-06` 拆出、`CPS-26`/`CPS-27`/`CPS-28` 自 `CPS-12` 拆出、`CPS-14` 自 `CPS-08` 拆出、`CPS-30` 自 `CPS-14` 前置拆出）：

- `CPS-01 -> CPS-15`
- `CPS-15 -> CPS-02`
- `CPS-02 -> CPS-16`
- `CPS-16 -> CPS-13`
- `CPS-13 -> CPS-03`
- `CPS-03 -> CPS-10`
- `CPS-10 -> CPS-29`
- `CPS-29 -> CPS-04`
- `CPS-04 -> CPS-20`
- `CPS-20 -> CPS-17`
- `CPS-17 -> CPS-21`
- `CPS-21 -> CPS-11`
- `CPS-11 -> CPS-22`
- `CPS-22 -> CPS-05`
- `CPS-05 -> CPS-18`
- `CPS-18 -> CPS-23`
- `CPS-23 -> CPS-24`
- `CPS-24 -> CPS-06`
- `CPS-06 -> CPS-25`
- `CPS-25 -> CPS-19`
- `CPS-19 -> CPS-12`
- `CPS-12 -> CPS-26`
- `CPS-26 -> CPS-27`
- `CPS-27 -> CPS-28`
- `CPS-28 -> CPS-07`
- `CPS-07 -> CPS-30`
- `CPS-30 -> CPS-14`
- `CPS-14 -> CPS-08`
- `CPS-08 -> CPS-09`

### 依赖登记表

| ID | direction | 类型 | 对象 | Owner | 产物与可用性判据 | 证据 | 超时与失败策略 |
|---|---|---|---|---|---|---|---|
| DEP-CPS-01 | incoming | 跨计划 / 跨仓 | Stage 0 双仓发版与迁移槽位收口（`mega2` `v0.45.1` 与 `../megaui` `RN-23/24` / `ADM-30` 配对发版） | 仓库维护者 / 发布者 | 两仓处于同一已发布稳定版本且无 `remote-pending` 积压，两仓 `main` 最新质量门为 `success` | **已解除（`2026-12-02 09:42:00 UTC`）**：双仓配对发布 `v0.45.1` 完成（`mega2@a9091f0` `repository-gates.yml` `46776248406` & `docker.yml` `46850325190` `success`；`megaui@79428c1` `ci.yml` `46747875907` & `docker.yml` `46850346556` `success`） | 已解除 |
| DEP-CPS-02 | outgoing | 跨计划 | `plan-20261201-service-principal-bot.md`（Plan B：`SPB-02..SPB-05`） | Plan B 负责人 | 交付祖先链增量路径级 ACL、`RequestScope + CanonicalPathPrefix`、同步缓存 `evaluate_additive_path_action` / `authorize_http_action` 与 review 全部活动写路由（`cl`/`preview`/`tag`/`artifacts`/`merge-queue`/`buck` + 23 处 `ensure_admin`）Cedar 覆盖（`CPS-09` 达 `done / complete`）；**移交边界说明：** 23 处既有 `ensure_admin` 路由默认传入 `RequestScope::Unconstrained` 且不读取请求 `Extension<RequestScope>`（其中 18 处使用 `LoginUser`，5 处使用可接受 PAT 的 `WriteActor`：`commit_router.rs:58`、`repo_router.rs:38`、`webhook_router.rs:104,157,185`），Plan B 必须由 Bot 路由白名单硬禁所有管理路由，同时禁止 Bot 凭据经 `WriteActor` 到达上述 5 处管理路由 | **已交付（`2026-12-05 00:35:00 UTC`）**：`v0.45.3` 双仓配对发布（`mega2@cf609cccb213` / `megaui@3f33e7690d35`）与 `CPS-09` 收口完成，可供 Plan B 消费 | 已交付 |
| DEP-CPS-03 | incoming | 跨仓 | `../megaui/docs/plan/plan-20261201-human-session-guard.md`（`megaui` Plan A，已于提交 `e323c46b9008` 双审 `PASS` 入库）与双仓同版本发布配合 | 发布者 | `CPS-08` 推 tag 前确认 `../megaui` Plan A（`HSG-04`/`HSG-05`）已在 `origin/main` 绿灯收口且无未发布半成品，`../megaui` `ci.yml` / `quality` 为 `success`，两仓同步创建并两步解引用校验同名标注 tag `v<version>` | **已解除（`2026-12-05 00:17:06 UTC`）**：`../megaui` `HSG-04`（`v0.45.2`）与 `HSG-05` 终态收口主干 `3f33e7690d35bac78955e4f816a0d3dd619fe02c` `ci.yml` `47002280303` `success`；两仓 `v0.45.3` 标注 tag 两步解引用、`docker.yml`（`mega2` `47453208033` / `megaui` `47453225616`）与人工 Release 全部完成 | 已解除 |
| DEP-CPS-04 | incoming | 审批 | 具名用户对 `mega2` 侧采用 `v2.6` G-12 标准不推送窗口的书面确认 | 具名用户 | **已解除（`2026-12-02 09:19:36 UTC`）**：具名用户书面确认「确认 `mega2` 侧（`REL-CPS-01` / `REL-SPB-01`）采用 `v2.6` G-12 标准不推送窗口（本地逐卡提交、末尾统一推送与双仓发版），`megaui` 侧沿用逐卡推送变体」 | 用户 `2026-12-02 09:19:36 UTC` 书面确认；`REL-CPS-01` | 已解除，允许 `CPS-01` 开工 |

### 发布分组与并发窗口

| ID | 成员 | 唯一发布点 | 窗口规则 | 失败回滚顺序 | 理由 |
|---|---|---|---|---|---|
| REL-CPS-01 | `CPS-01`、`CPS-15`、`CPS-02`、`CPS-16`、`CPS-13`、`CPS-03`、`CPS-10`、`CPS-29`、`CPS-04`、`CPS-20`、`CPS-17`、`CPS-21`、`CPS-11`、`CPS-22`、`CPS-05`、`CPS-18`、`CPS-23`、`CPS-24`、`CPS-06`、`CPS-25`、`CPS-19`、`CPS-12`、`CPS-26`、`CPS-27`、`CPS-28`、`CPS-07`、`CPS-30`（前置发版审计卡：`CPS-14` `no-release`） | `CPS-08`（组外终态仅证据收口卡：`CPS-09`） | **G-12 标准不推送窗口（须先满足 `DEP-CPS-04` 书面确认）：** 27 张代码成员卡逐卡完成 A/B、fmt/clippy、ER-05 `PASS` 并做精确签名**本地**提交，不修改版本面、不推送 branch/tag、不创建 Release、窗口内禁止插入其它发布切片；随后由独立审计卡 `CPS-14`（`no-release`）完成 `ADR-CPS-04` 8 表面兼容审计与 `config-review.toml` 正向 `"off"` / `config validate` 验证并确认 `patch` 足够；唯一发布点 `CPS-08` 独占执行 ER-04 C 完整顺序（先 ER-08 parity 预检并 `patch` bump → bump 后最终树三门/双 build/双 OpenAPI → 提交并推送 `origin/main` → 冻结两仓绿灯 SHA → 两段循环预检 + 创建两仓本地标注 tag + Libra peel → 推 tag + 远端两步解引用 + 人工 Release + 全部 D 门绿灯，唯一 tag Docker D 不可延期）；组外 `CPS-09` 在全部 D 绿灯后执行 ER-08 parity 预检、最终树本地三门/双 build 与无版本终态证据提交 | `CPS-08` 推送前按依赖逆序 `CPS-14 -> CPS-30 -> CPS-07 -> CPS-28 -> CPS-27 -> CPS-26 -> CPS-12 -> CPS-19 -> CPS-25 -> CPS-06 -> CPS-24 -> CPS-23 -> CPS-18 -> CPS-05 -> CPS-22 -> CPS-11 -> CPS-21 -> CPS-17 -> CPS-20 -> CPS-04 -> CPS-29 -> CPS-10 -> CPS-03 -> CPS-13 -> CPS-16 -> CPS-02 -> CPS-15 -> CPS-01` 本地撤回；推送后一律按 ER-10 前滚新版本，不得回退已推提交或移动/删除已推 tag | 具名用户于 `2026-12-01 15:02:34 UTC` 明确指示（原文保留不篡改）：「先定文档/再清 Stage 0/后按 Plan A → Plan B 开工，两份计划均采用 G-12 末尾单次双仓发布：现在先起草并双审 Plan A（mega2 授权底座 + megaui DEFER-BRH-01）与 Plan B（Bot + 委托 + megaui 管理面/API）；但在 Plan A 动第一行代码前，先完成 Stage 0 双仓发版与迁移槽位收口；两份计划实施阶段均按 G-12 逐卡推送 main、末尾统一双仓发版一次」。因 `mega2` 模板 `v2.6` 将成员逐卡推送变体限定于 `megaui` 仓库，本计划拟在 `mega2` 采用 `v2.6` 标准不推送窗口并通过 `DEP-CPS-04` 强制开工前取得用户书面确认原话，绝不单方面改写用户指令 |

**并发声明:** 全串行（G-10 ①：30 张卡均同提交更新共享记账文件且存在代码依赖链）。

**发布者:** 单一执行 Agent / 维护者负责 `CPS-08` 独占版本 bump、构建、双仓提交/推送/tag/Release 与 D 组远端门跟踪（ER-12）。

**发布窗口顺序:** `CPS-01 → CPS-15 → CPS-02 → CPS-16 → CPS-13 → CPS-03 → CPS-10 → CPS-29 → CPS-04 → CPS-20 → CPS-17 → CPS-21 → CPS-11 → CPS-22 → CPS-05 → CPS-18 → CPS-23 → CPS-24 → CPS-06 → CPS-25 → CPS-19 → CPS-12 → CPS-26 → CPS-27 → CPS-28 → CPS-07 → CPS-30`（仅本地签名提交，窗口内零推送）→ `CPS-14`（8 表面兼容审计 + `config validate`，本地签名提交）→ `CPS-08`（唯一 `patch` 发布点 + 推送 `main` + 双仓同名标注 tag + 人工 Release + D 门全绿）→ `CPS-09`（组外无版本终态证据收口提交与 `main` 推送）。

### Phase 0: 路径级 ACL、多仓审计投影、单一共享同步求值器、Scope 原语与 `cedar_guard`

**目标:** 交付单一根文件 EUID 路径校验、`authz_audit` 多仓投影、`resolve_ancestor_resources`、唯一权威祖先链并集同步求值器（`OnceLock` 静态引擎、移除 `context.rs:49` `.unwrap()`）、Git/Traces 调用方统一迁移至共享求值器、`RequestScope + CanonicalPathPrefix` 以及 `authorize_http_action` 与 `cedar_guard` 接入。

**进入条件:**
- `DEP-CPS-01` 与 `DEP-CPS-04` 均已解除，本计划已完成双审 `PASS` 并入库 `origin/main`

**退出条件:**
- `CPS-01`、`CPS-15`、`CPS-02`、`CPS-16`、`CPS-13`、`CPS-03`、`CPS-10`、`CPS-29` 均完成 A/B 门、fmt/clippy、ER-05 `PASS` 与精确本地签名提交

### Phase 1: Review 全部活动写路由与 23 处 `ensure_admin` 逐端点接线

**目标:** 逐端点完成 `preview`（4 路由）、`tag`（2 路由）、`artifacts`（单次解码 + 3 路由）、`merge-queue`（2 路由 + `decide_queue_execution` 路径化）、`buck`（4 路由 `EditChangeList`）及 `ensure_admin`（全仓 6 域 23 处）接入 `authorize_http_action` 与三态验证。

**进入条件:**
- `CPS-29` 已本地提交且 `authorize_http_action` 与 `cedar_guard` 均已就绪

**退出条件:**
- `CPS-04`、`CPS-20`、`CPS-17`、`CPS-21`、`CPS-11`、`CPS-22`、`CPS-05`、`CPS-18`、`CPS-23`、`CPS-24`、`CPS-06`、`CPS-25`、`CPS-19`、`CPS-12`、`CPS-26`、`CPS-27`、`CPS-28`、`CPS-07` 均完成 A/B 门、fmt/clippy、ER-05 `PASS` 与精确本地签名提交

### Phase 2: 8 表面兼容审计、唯一 `patch` 发布与终态证据收口

**目标:** 完成 `CPS-14`（`ADR-CPS-04` 8 表面兼容审计 + `config-review.toml` 正向 `"off"` / `config validate`）、`CPS-08`（ER-08 parity 预检、ER-04 bump-first 全量 C 门、双仓同版本 `patch` 发布与全部 D 门验证）以及 `CPS-09`（ER-08 parity 预检、最终树三门/双 build 与组外无版本终态记账收口）。

**进入条件:**
- Phase 1 退出；进入 `CPS-08` 前另须满足 `DEP-CPS-03`（`../megaui` Plan A 主干绿灯）

**退出条件:**
- `CPS-14`、`CPS-08` 与 `CPS-09` 完成，全计划 30 张卡达 `done / complete`（`CPS-09` 自身 D 按终止链末端提交例外补记）

## 任务卡

### 任务卡粒度规则（强制）

本计划严格执行 [`plan-template.md`](plan-template.md) `v2.6` 的 `G-01..G-13`（本计划非回归/修复场景，G-13 不适用）：所有代码卡按单端点/单行为轴拆分，AC ≤ 8、VER ≤ 8、规模如实定级 `M`；审计卡 `CPS-14`（`Task type = audit`）AC ≤ 20、VER ≤ 20；发布点与收口卡 AC ≤ 12、VER ≤ 12；**全部 AC 为单一原子可独立判定谓词（无多路由合并、无多断言拼接、无双仓合并项），全部 VER 为单一独立门**，不申请任何 `EX-*` 豁免。ER-04 全局门（`fmt`/`clippy -D warnings`/最终树全量测试/双 build/双形态 `/api/openapi.json`）与 ER-06 由公开行为触发的必需文档同步门按模板规定不计入各卡 G-03 计数，但均逐文件列写集并验收。

#### 字段全局默认与例外

- **Release boundary 默认:** `plan release child of REL-CPS-01`
- **Task type 默认:** `implementation`
- **Rollback mode 默认:** `revert`
- **Migration and rollback 默认:** `N/A：无数据库迁移`
- **Security and privacy 默认:** `继承 GC-07、GC-11；所有拒绝日志与错误体严禁打印凭据或内部 ACL 原文`
- **Performance budget 默认:** `继承 GC-10（祖先链查找 O(depth) 哈希探查，复用 OnceLock 静态引擎与 EntitySnapshot::entities()，零每请求实体重建）`

**默认覆盖**（非例外，无需审批）：

| 任务 | 偏离的字段 | 取值与理由 |
|---|---|---|
| `CPS-14` | `Task type` / `Release boundary` / `Version increment` | `audit` / `no-release` / `N/A`：发版前独立 `ADR-CPS-04` 8 表面书面兼容审计与配置验证卡（不发版，产出审计证据供 `CPS-08` 消费） |
| `CPS-08` | `Task type` / `Release boundary` / `Rollback mode` / `Version increment` | `release` / `plan release point of REL-CPS-01` / `immutable-release` / `patch`：唯一双仓版本发布点，已推 tag 与镜像不可撤回，只能前滚新版本 |
| `CPS-09` | `Task type` / `Release boundary` / `Rollback mode` / `Version increment` | `release` / `independent`（组外终态仅证据收口）/ `forward-only` / `N/A`：仅追加发布与 D 门证据并同步状态索引，不新增版本 |

**规则 waiver（`EX-*`）：** 无（本计划 0 项豁免）。

#### 任务卡粒度审计表

| 任务 | type | axis | recovery | complete | self-contained | AC | VER | landing / prod-files | scope | deps | writeset | release | split-from | exception |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `CPS-01` | `implementation` | `/.mega_cedar.json` `repos` EUID 主动路径校验与遗留非 `/` 键兼容 | 单提交 `revert` | `yes` | `yes` | `7/8` | `4/8` | `1/2` | `M` | `DEP-CPS-01,DEP-CPS-04` | `no-overlap` | `REL-CPS-01 plan child` | `N/A（拆出 CPS-15）` | `N/A` |
| `CPS-15` | `implementation` | `authz_audit` 多仓分键 `RoleProjection`、`#[serde(default)]` 与 `compare` 稳定性 | 单提交 `revert` | `yes` | `yes` | `6/8` | `3/8` | `1/1` | `M` | `CPS-01` | `序列化于 CPS-01` | `REL-CPS-01 plan child` | `CPS-01` | `N/A` |
| `CPS-02` | `implementation` | `resource.rs` 请求路径规范化与 `resolve_ancestor_resources` 祖先链查找 | 单提交 `revert` | `yes` | `yes` | `7/8` | `2/8` | `1/1` | `M` | `CPS-15` | `序列化于 CPS-15` | `REL-CPS-01 plan child` | `N/A（拆出 CPS-16、CPS-13）` | `N/A` |
| `CPS-16` | `implementation` | `context.rs` 去 `.unwrap()`、`OnceLock` 静态引擎与 `evaluate_additive_path_action` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-02` | `序列化于 CPS-02` | `REL-CPS-01 plan child` | `CPS-02` | `N/A` |
| `CPS-13` | `implementation` | Git `decide_push` 与 Traces `cedar_allows` 迁移至共享求值器 | 单提交 `revert` | `yes` | `yes` | `8/8` | `4/8` | `2/2` | `M` | `CPS-16` | `序列化于 CPS-16` | `REL-CPS-01 plan child` | `CPS-02` | `N/A` |
| `CPS-03` | `implementation` | `ActionEnum` `Hash` 与 `RequestScope + CanonicalPathPrefix` 原语 | 单提交 `revert` | `yes` | `yes` | `8/8` | `2/8` | `1/2` | `M` | `CPS-13` | `序列化于 CPS-13` | `REL-CPS-01 plan child` | `N/A（拆出 CPS-10）` | `N/A` |
| `CPS-10` | `implementation` | 同步 `authorize_http_action` 共享授权入口与 `shadow` 日志分列 | 单提交 `revert` | `yes` | `yes` | `6/8` | `3/8` | `1/1` | `M` | `CPS-03` | `序列化于 CPS-03` | `REL-CPS-01 plan child` | `CPS-03（拆出 CPS-29）` | `N/A` |
| `CPS-29` | `implementation` | `cedar_guard` 中间件接入 `Extension<RequestScope>` 与 `/cl/*` 回归 | 单提交 `revert` | `yes` | `yes` | `5/8` | `3/8` | `1/1` | `M` | `CPS-10` | `序列化于 CPS-10` | `REL-CPS-01 plan child` | `CPS-10` | `N/A` |
| `CPS-04` | `implementation` | `preview_router` `create-entry` 接入 Cedar `PushRepo` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-29` | `序列化于 CPS-29` | `REL-CPS-01 plan child` | `N/A（拆出 CPS-20、CPS-17、CPS-11）` | `N/A` |
| `CPS-20` | `implementation` | `preview_router` `delete-entry` 接入 Cedar `PushRepo` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-04` | `序列化于 CPS-04` | `REL-CPS-01 plan child` | `CPS-04` | `N/A` |
| `CPS-17` | `implementation` | `preview_router` `edit/save` 接入 Cedar `PushRepo` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-20` | `序列化于 CPS-20` | `REL-CPS-01 plan child` | `CPS-04（拆出 CPS-21）` | `N/A` |
| `CPS-21` | `implementation` | `preview_router` `move-entry` 双路径接入 Cedar `PushRepo` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-17` | `序列化于 CPS-17` | `REL-CPS-01 plan child` | `CPS-17` | `N/A` |
| `CPS-11` | `implementation` | `tag_router` `POST /api/v1/tags` 接入 Cedar `PushRepo` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-21` | `序列化于 CPS-21` | `REL-CPS-01 plan child` | `CPS-04（拆出 CPS-22）` | `N/A` |
| `CPS-22` | `implementation` | `tag_router` `DELETE /api/v1/tags/{name}` 接入 Cedar `PushRepo` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-11` | `序列化于 CPS-11` | `REL-CPS-01 plan child` | `CPS-11` | `N/A` |
| `CPS-05` | `implementation` | `artifacts_router` 单次解码路径规范化与持久化/读回键兼容 | 单提交 `revert` | `yes` | `yes` | `7/8` | `3/8` | `1/1` | `M` | `CPS-22` | `序列化于 CPS-22` | `REL-CPS-01 plan child` | `N/A（拆出 CPS-18）` | `N/A` |
| `CPS-18` | `implementation` | `artifacts_router` `batch` 写路由接入 Cedar `PushRepo` | 单提交 `revert` | `yes` | `yes` | `7/8` | `3/8` | `1/1` | `M` | `CPS-05` | `序列化于 CPS-05` | `REL-CPS-01 plan child` | `CPS-05（拆出 CPS-23、CPS-24）` | `N/A` |
| `CPS-23` | `implementation` | `artifacts_router` `upload_object_fallback` 写路由接入 Cedar `PushRepo` | 单提交 `revert` | `yes` | `yes` | `7/8` | `3/8` | `1/1` | `M` | `CPS-18` | `序列化于 CPS-18` | `REL-CPS-01 plan child` | `CPS-18` | `N/A` |
| `CPS-24` | `implementation` | `artifacts_router` `commit` 写路由接入 Cedar `PushRepo` | 单提交 `revert` | `yes` | `yes` | `7/8` | `3/8` | `1/1` | `M` | `CPS-23` | `序列化于 CPS-23` | `REL-CPS-01 plan child` | `CPS-18` | `N/A` |
| `CPS-06` | `implementation` | `merge_queue_router` `POST /add` 接入 Cedar `ApproveChangeList` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-24` | `序列化于 CPS-24` | `REL-CPS-01 plan child` | `N/A（拆出 CPS-25、CPS-19）` | `N/A` |
| `CPS-25` | `implementation` | `merge_queue_router` `POST /retry/{cl_link}` 接入 Cedar `ApproveChangeList` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-06` | `序列化于 CPS-06` | `REL-CPS-01 plan child` | `CPS-06` | `N/A` |
| `CPS-19` | `implementation` | `decide_queue_execution` 与 `push_queue_service.rs:3824` 路径化求值 | 单提交 `revert` | `yes` | `yes` | `7/8` | `4/8` | `2/2` | `M` | `CPS-25` | `序列化于 CPS-25` | `REL-CPS-01 plan child` | `CPS-06` | `N/A` |
| `CPS-12` | `implementation` | `buck_router` `POST /session/start` 接入 Cedar `EditChangeList` | 单提交 `revert` | `yes` | `yes` | `7/8` | `3/8` | `1/1` | `M` | `CPS-19` | `序列化于 CPS-19` | `REL-CPS-01 plan child` | `N/A（拆出 CPS-26、CPS-27、CPS-28）` | `N/A` |
| `CPS-26` | `implementation` | `buck_router` `POST /session/{cl_link}/file` 接入 Cedar `EditChangeList` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-12` | `序列化于 CPS-12` | `REL-CPS-01 plan child` | `CPS-12` | `N/A` |
| `CPS-27` | `implementation` | `buck_router` `POST /session/{cl_link}/manifest` 接入 Cedar `EditChangeList` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-26` | `序列化于 CPS-26` | `REL-CPS-01 plan child` | `CPS-12` | `N/A` |
| `CPS-28` | `implementation` | `buck_router` `POST /session/{cl_link}/complete` 接入 Cedar `EditChangeList` | 单提交 `revert` | `yes` | `yes` | `8/8` | `3/8` | `1/1` | `M` | `CPS-27` | `序列化于 CPS-27` | `REL-CPS-01 plan child` | `CPS-12` | `N/A` |
| `CPS-07` | `implementation` | `ensure_admin` 全仓 6 域 23 处路由统一收口至根仓 Cedar `AddAdmin` | 单提交 `revert` | `yes` | `yes` | `8/8` | `8/8` | `1/1` | `M` | `CPS-28` | `序列化于 CPS-28` | `REL-CPS-01 plan child` | `N/A` | `N/A` |
| `CPS-30` | `implementation` | 表面 ⑧ review 形态 `POST /api/v1/path/provision` 真实 HTTP `404` 回归测试 | 单提交 `revert` | `yes` | `yes` | `3/8` | `3/8` | `0/0` | `S` | `CPS-07` | `序列化于 CPS-07` | `REL-CPS-01 plan child` | `CPS-14` | `N/A` |
| `CPS-14` | `audit` | `ADR-CPS-04` 8 表面兼容审计、退役 `410`/未挂载 `404` 回归与 `config-review.toml` 正向配置校验 | 单提交 `revert` | `yes` | `yes` | `11/20` | `6/20` | `0/0` | `S` | `CPS-30` | `序列化于 CPS-30` | `no-release` | `CPS-08（拆出 CPS-30）` | `N/A` |
| `CPS-08` | `release` | `REL-CPS-01` 唯一双仓 `patch` 发布点 | 仅前滚新版本（`immutable-release`） | `yes` | `yes` | `9/12` | `9/12` | `0/0` | `M` | `CPS-14,DEP-CPS-03` | `序列化于 CPS-14` | `REL-CPS-01 plan point` | `N/A（拆出 CPS-14）` | `N/A` |
| `CPS-09` | `release` | 组外终态证据、`DEFER` 闭环与状态收口（无版本） | 仅前滚修正记账（`forward-only`） | `yes` | `yes` | `12/12` | `7/12` | `0/0` | `S` | `CPS-08` | `序列化于 CPS-08` | `independent` | `N/A` | `N/A` |

#### Verification 判定口径

- **权威通过/跳过/既有 `#[ignore]` 判定口径（`GC-06` 与「完成判据」均引用本条）：**
  - **本计划新增 `(new)` 测试与全部卡内 focused `cargo test` 过滤器：** 全篇所有 `cargo test` 命令均统一前置 `source .env.test && `（遵守 `plan-template.md:247,260`）；必须产生**非零通过用例数**与 `0 failed`；本计划所触及模块及过滤器子串命中范围（`contract::policy::`、`contract::git_protocol::`、`ceres::traces::auth::`、`ceres::api_service::mono_api_service::authz::`，以及子串 `api::` 实际命中的 `api::`/`orbit_api::`/`orbit_bin_api::`/`contract::api::`/`common::errors::api::`）经核实均现存零测试内软跳过分支（且 `api::` 仅命中 `snapshot_reader_retention_tests.rs:450` 1 条 `#[ignore]`）；严禁本计划任意改动新增软跳过（early-return skip）或 `#[ignore]`；新增测试函数或模块全部标注 `(new)`；运行前须确认 `MEGA2_IT_SKIP_GIT_CLI` 未设置或为 `0`；
  - **可重复执行的 `CARD_BASE` 静态 diff 零新增 `#[ignore]`/软跳过守卫（ER-05 随每卡 diff 核验并登记于「实施证据汇总」）：** 先分别捕获并显式校验退出码（杜绝未启用 `pipefail` 时管道吞掉 `libra diff` 错误）：`raw="$(libra diff --no-color --no-pager --old "$CARD_BASE" -- src tests)" || { rc=$?; echo "ERROR: libra diff failed ($rc)"; exit "$rc"; }`；`added="$(printf '%s\n' "$raw" | awk '/^\+[^+]/ {print}')" || { rc=$?; echo "ERROR: awk failed ($rc)"; exit "$rc"; }`；再执行字面化三分支 `rg` 守卫：`if printf '%s\n' "$added" | rg -n '#\[ignore|SKIP:|(?i)skipping|MEGA2_IT_SKIP_GIT_CLI'; then echo "FAIL: forbidden ignore/soft-skip added"; exit 1; else rc=$?; if [ "$rc" -ne 1 ]; then echo "ERROR: rg failed ($rc)"; exit "$rc"; fi; echo "OK: zero new ignore/soft-skip"; fi`（退出码 `0` 判失败、仅 `1` 为零命中通过、`>1` 为工具报错）。对本卡新建的 `src/`/`tests/` 文件（如 `CPS-03` 的 `src/contract/policy/scope.rs`，`libra diff --old "$CARD_BASE"` 不扫描未跟踪新文件），须在同卡额外直接执行全文件三分支 `rg` 扫描：`if rg -n '#\[ignore|SKIP:|(?i)skipping|MEGA2_IT_SKIP_GIT_CLI' <new_files...>; then echo "FAIL: forbidden ignore/soft-skip in new files"; exit 1; else rc=$?; if [ "$rc" -ne 1 ]; then echo "ERROR: rg failed ($rc)"; exit "$rc"; fi; echo "OK: new files clean"; fi`（同时在 ER-05 人工复核无其它静默早退跳过）；
  - **既有 `#[ignore]` 基线守恒：** 严禁本计划任意任务卡新增 `#[ignore]`。仓库默认特性（`Cargo.toml:27` `default = []`，且 `Cargo.toml:24` `doctest = false` 故文档代码块 `ignore` 不计入）下实测共 **3 条**既有 `#[ignore]` 用例：`src/api/router/snapshot_reader_retention_tests.rs:450`（含 reason，命中 `api::` 与 `--all`）、`src/ceres/protocol/smart.rs:2714`（裸 `#[ignore]`，无 reason 字符串，命中 `--all`）、`src/ceres/snapshot/native_projection_tests.rs:440`（含 reason，命中 `--all`）；另有 2 条位于 `#![cfg(feature = "fastcdc")]` 下（`tests/integration_fastcdc_libra.rs:340`、`tests/integration_fastcdc_libra.rs:442`，含 reason，仅 `--features fastcdc` 编译出现）。统计口径为**汇总全部 `test result:` 行的 `ignored` 计数之和**：`api::` 汇总 `ignored == 1`，默认特性 `--all` 汇总 `ignored == 3`（均严格等于 `CARD_BASE` 基线），并在「实施证据汇总」如实记录；
  - **`source .env.test && cargo test --all` 全量回归（`CPS-08`、`CPS-09`）：** 判据为 `exit 0`、`0 failed`、`MEGA2_IT_SKIP_GIT_CLI` 未设置或为 `0`、默认特性全部 `test result:` 行汇总 `ignored == 3 == CARD_BASE` 基线，且通过上述 `CARD_BASE` 静态 diff 守卫确认零新增软跳过/ignore。仓库其他与本计划无关的既有模块中存在环境门控提前返回用例（如 `tests/integration_website_auth.rs:131-136`［`.env.test:35` 默认注释 `WEBSITE_IT=1`］、`src/jupiter/redis/{lock.rs:406,snowflake_worker.rs:126}`、`src/contract/vault/server_signing.rs:908`、`src/ceres/api_service/mono_api_service/test_support.rs:27,33,47,53,62,67`［`tracing::warn!`］、`tests/integration_vault.rs:886,936`、`tests/integration_oci.rs:547`、`src/jupiter/tests.rs` 等）；因部分用例使用依赖全局订阅器状态的 `tracing::warn!` 且会与生产日志混淆，本计划**不采用**脆弱的 `--nocapture` 文本正则筛查，而是通过「`--all` 全目标无失败 + 汇总 `ignored == 3` + 静态 diff 守卫零新增软跳过 + 本计划全部 focused 授权/路由过滤器确定性非零通过」联合闭环；
  - **静态守卫、配置校验与人工核对项：** `GC-11`、三分支 `rg`、`config validate` 与人工核对项按各自声明的退出码或核对判据通过，不要求产生测试用例数。
- 零命中 `rg` 守卫统一采用三分支模板区分 `0`（命中报错）/`1`（零命中通过）/`>1`（工具错误报错）。
- ER-04 全局强制门（`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、改动 `src/api/**` 时的双形态运行时 `/api/openapi.json`）按模板规则每卡执行且不重复计入各卡 G-03 `VER`。
- **全局 Rust 字符偏移词法感知生产区 panic 守卫（`GC-11`）：** 凡卡内 VER 指定运行 `GC-11` panic 守卫的，均直接执行下方自包含 `python3` 命令并将末尾 `<ARGS...>` 替换为目标 Rust 文件（或 `--diff-base "$CARD_BASE" <FILES...>`，专用于含 GC-13 遗留 unwrap 的 `entitystore.rs`、`preview_router.rs` 与 `api_router.rs:156,180`，必须在本地提交前以开工冻结的 `CARD_BASE` 执行，直接对比 `CARD_BASE` 与最终工作区文件，避免暂存/工作区坐标偏移）。脚本先剥离 `//` 注释、嵌套 `/* ... */` 块注释、普通/字节/C 字符串、原始字符串 `r#"..."#` 与字符字面量并保留精确行号；再按字符偏移解析平衡 `[...]`/`(...)`/`{...}` 并在 `pd==bd==0` 跟踪泛型 `<...>` 深度（仅跳过 `->`/`=>`/`<=`/`>=`，不跳过 `<<`/`>>`）遮罩受 `#[cfg(test)]` 或 `#[cfg(all(..., test, ...))]`（含跨行、嵌套 `not(...)`、堆叠外属性）约束的唯一紧随项——遇 `;`/`{`/`}` 在 `pd==bd==0` 即停止并复位 `ad=0`，遇 `,` 在 `pd==bd==ad==0` 停止（兼容结构体泛型字段如 `push_queue_service.rs:595`、`Option<Arc<dyn Fn() + Send + Sync>>`、`Result<Vec<u8>, Vec<u8>>` 与 `16 >> 2`/`1 < 2`；已知低风险残余边界：以 `,` 结尾的 `#[cfg(test)]` 结构体字面量字段若含未配对 `<` 不在本仓库目标文件中出现）；最后在**完整遮罩文本**上跨行匹配 `.unwrap(` / `.expect(` / `panic!(`（覆盖 `x.unwrap\n()`）并映射回精确行号。读文件、UTF-8 或 `libra diff` 返回非 0 均返退出码 `2`，命中返 `1`，零命中返 `0`：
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

### Task CPS-01: `/.mega_cedar.json` `repos` EUID 主动路径校验与遗留非 `/` 键兼容

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `builder.rs::validate_semantics` 对 `repos` 各项主动校验 `euid` 字段存在且为合法 `SaturnEUid` 字符串（缺失/非字符串/非法均返 `BuilderError::InvalidUid`），对 `/` 开头实体 `id` 执行规范路径与外层键一致性校验，对遗留非 `/` 实体 `id` 记录告警并在 `entitystore.rs` 路径解析索引中跳过（多仓 `authz_audit` 投影已按 G-09 拆出至 `CPS-15`）。

**Out of scope:**
- `authz_audit.rs` 多仓角色投影与 `BaselineArtifact` 兼容：已拆出至 `CPS-15`
- 运行时请求路径规范化与祖先链查找：由 `CPS-02` 承接
- 清理 `entitystore.rs` 既有 `RwLock::read/write().unwrap()`（GC-13）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `repos` 键为完整 Cedar EUID（`Repository::"/"`、`Repository::"repo"`）；`builder.rs:86-98` 对 `key` 校验 `SaturnEUid`，但 `:92-94` 对 `euid` 仅做可选检查（缺失时落到 `:57` 反序列化返 `BuilderError::Json`），且未校验 `/` 开头实体 `id` 规范 | `src/contract/policy/entitystore.rs:494`；`src/contract/policy/builder.rs:54-98` |

**Acceptance criteria:**

- [x] `builder.rs::validate_semantics` 对 `repos` 各项主动校验存在可解析为 `SaturnEUid` 的字符串 `euid` 字段（缺失、非字符串或无法解析均返回 `BuilderError::InvalidUid`）
- [x] `builder.rs::build_from_json` 接受 `id` 以 `/` 开头的规范 EUID（`Repository::"/"` 或 `Repository::"/<seg>[/<seg>...]"`，外层键等于 `euid`）
- [x] `builder.rs::build_from_json` 对非法 `/` 开头 `id`（非根尾斜杠、`//`、`.`、`..`、NUL/控制字符）或外层键与 `euid` 不等返回 `BuilderError::InvalidUid`
- [x] 构建失败时 `SharedEntityStore` 保留上一有效快照不覆盖（沿用 UN-16 原子替换语义）
- [x] `builder.rs` 对 `id` 不以 `/` 开头的遗留实体（如 `Repository::"repo"`、`Repository::"other"`）记录 `authz_legacy_non_canonical_repo_key_ignored` 告警
- [x] `entitystore.rs` 在路径解析索引中跳过遗留非 `/` 实体（既有 `generate_entity` 夹具零破坏）
- [x] A 表面 Cedar 守卫前提回归断言通过（空 `EntityStore` 与既有 `permit-all` 语义不变）
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `/.mega_cedar.json` 多路径 `Repository::"/..."` EUID 规范与遗留非 `/` 键告警兼容规则

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::builder::tests'`（新增具名用例 `(new)`：`repos_canonical_slash_euid_accepted`、`repos_missing_or_non_string_euid_returns_invalid_uid`、`repos_illegal_slash_euid_returns_invalid_uid`、`repos_key_euid_mismatch_returns_invalid_uid`、`repos_invalid_update_preserves_previous_snapshot`、`repos_legacy_non_slash_warns`、`repos_legacy_non_slash_skips_index`［明确置于 `contract::policy::builder::tests` 内经 `build_from_json` → `EntityStore` 端到端验证索引跳过，确保被本过滤器精准执行］，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::tests'`（复核既有 `generate_entity` 夹具与 A 表面前提零回归，断言非零通过）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/contract/policy/builder.rs`（断言退出码 `0`）
- [x] 本地提交前按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫增量模式，传入 `--diff-base "$CARD_BASE" src/contract/policy/entitystore.rs`（断言退出码 `0`）

**Dependencies:** `DEP-CPS-01`、`DEP-CPS-04`

**Deliverables:** `N/A`

**Implementation write set:** `src/contract/policy/builder.rs`、`src/contract/policy/entitystore.rs`、`src/contract/policy/tests.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/contract/policy/builder.rs`, `src/contract/policy/entitystore.rs`, `src/contract/policy/tests.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md`；兼容影响：对缺失/非法 `euid` 与非法 `/` EUID 新增 `BuilderError::InvalidUid` 构建期拒收，存量根仓与遗留非 `/` EUID 保持向后兼容。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/contract/policy/`；2 个生产文件 `builder.rs`/`entitystore.rs`；变更公开 `/.mega_cedar.json` 构建校验契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=/.mega_cedar.json repos EUID 主动路径校验与遗留非 / 键兼容; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=4/8; landing=1; prod-files=2; scope=M; deps=DEP-CPS-01,DEP-CPS-04; writeset=no-overlap; release=REL-CPS-01 plan child; split-from=N/A（拆出 CPS-15）; exception=N/A`

---

### Task CPS-15: `authz_audit` 多仓分键 `RoleProjection`、`#[serde(default)]` 与 `compare` 稳定性（自 `CPS-01` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `authz_audit.rs` 将 `RoleProjection` 根集合严格限定于 `Repository::"/"`，新增标注 `#[serde(default)]` 的按仓路径分键子仓角色投影字段以保持历史 `BaselineArtifact` JSON 反序列化兼容，并同步验证 `compare`（`:422-456`）在根仓与历史含子仓基线（`DiffVerdict::Match` 伴随非空 `role_differences`）两类场景下的行为及 `src/contract/policy/mod.rs:713-718` 夹具。

**Out of scope:**
- `builder.rs` EUID 校验（已由 `CPS-01` 完成）
- 修改 `authz-audit` CLI 子命令参数契约

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `authz_audit.rs:280-311` 合并全部 `repos` 管理员到全局集合且无 `#[cfg(test)]` 模块；`RoleProjection` 经 `BaselineArtifact` 落盘并由 `commands/authz_audit.rs:277-278` 反序列化读回；`compare`（`:422-456`）用 `digest` 判等并用 `admins` 集合计算 `closure_count` 与 `role_differences`；`mod.rs:713-718` 用结构体字面量构造 | `src/contract/policy/authz_audit.rs:79-104,280-311,422-456`；`src/commands/authz_audit.rs:277-278`；`src/contract/policy/mod.rs:713-718` |

**Acceptance criteria:**

- [x] `authz_audit.rs` 将 `RoleProjection` 全局根角色集合（`admins`/`maintainers`/`readers`）严格限定于 `Repository::"/"`
- [x] `authz_audit.rs` 不将仅具子仓管理员权限的用户误报为根仓 `closure_only_admins`
- [x] `authz_audit.rs` 在 `RoleProjection` 新增按仓路径分键的子仓角色投影字段并标注 `#[serde(default)]`
- [x] 历史已批准 `BaselineArtifact` JSON（不含新增子仓字段）经 `commands/authz_audit.rs:277-278` 反序列化成功
- [x] 对存量仅含根仓 `Repository::"/"` 的快照，`compare` 输出与改动前完全一致（零差异）
- [x] 对快照未变但历史基线含非根管理员的场景，`compare` 产出 `DiffVerdict::Match` 伴随非空 `role_differences`（升级说明交 `CPS-14` 表面 ③ 审计）
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 说明多仓角色投影及历史含子仓基线出现 `Match` 伴随 `role_differences` 的运维解读指引

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::authz_audit::tests'` `(new)`（新建单测模块，覆盖具名用例 `root_projection_excludes_subrepo_admins`、`subrepo_admins_not_flagged_as_root_closure_only`、`legacy_baseline_artifact_deserializes_with_default`、`compare_root_only_baseline_unchanged`、`compare_legacy_subrepo_baseline_match_with_role_differences`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::acl_audit_scenarios'`（复核 `mod.rs:713-718` 审计基线场景零回归，断言非零通过）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/contract/policy/authz_audit.rs`（断言退出码 `0`）

**Dependencies:** `CPS-01`

**Deliverables:** `N/A`

**Implementation write set:** `src/contract/policy/authz_audit.rs`、`src/contract/policy/mod.rs`（仅更新 `#[cfg(test)] mod acl_audit_scenarios` `:713-718` 结构体字面量，无生产改动）、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/contract/policy/authz_audit.rs`, `src/contract/policy/mod.rs` (`#[cfg(test)]` only), `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md`；兼容影响：历史 `BaselineArtifact` JSON 反序列化向后兼容，存量根仓 `compare` 零变化，历史含子仓基线 `Match` 伴随 `role_differences` 纳入 `CPS-14` 表面 ③ 审计。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/contract/policy/`；1 个生产文件 `authz_audit.rs`，`mod.rs` 仅 `#[cfg(test)]`；变更公开 `RoleProjection` 审计结构体与投影行为，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=authz_audit 多仓分键 RoleProjection、#[serde(default)] 与 compare 稳定性; recovery=单提交 revert; complete=yes; self-contained=yes; AC=6/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-01; writeset=序列化于 CPS-01; release=REL-CPS-01 plan child; split-from=CPS-01; exception=N/A`

---

### Task CPS-02: `resource.rs` 请求路径规范化与 `resolve_ancestor_resources` 祖先链查找

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `src/contract/policy/resource.rs` 实现唯一权威请求路径规范化函数 `canonicalize_request_path` 与按组件边界沿最长前缀到根 `Repository::"/"` 收集规范仓库实体链的 `resolve_ancestor_resources`（`context.rs` `OnceLock` 缓存并集求值器与 Git/Traces 调用方迁移已按 G-09 分别拆出至 `CPS-16` 与 `CPS-13`）。

**Out of scope:**
- `context.rs` `OnceLock` 静态引擎与 `evaluate_additive_path_action`：已拆出至 `CPS-16`
- `git_protocol::decide_push` 与 `ceres::traces::auth::cedar_allows` 迁移：已拆出至 `CPS-13`
- 收窄型子路径多文件包含校验（`DEFER-CPS-03`）与 `preview_router` 读路由 `viewRepo`（`DEFER-CPS-04`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `resource.rs::resolve_resource` 当前将任意路径硬映射为 `Repository::"/"` | `src/contract/policy/resource.rs:22-68` |

**Acceptance criteria:**

- [x] `resource.rs` 公开提供 `canonicalize_request_path(input: &str) -> Result<String, PathNormalizeError>`，按 `ADR-CPS-01` 将合法路径规范化为 `"/"` 或无尾斜杠 `"/<seg>[/<seg>...]"`
- [x] `canonicalize_request_path` 拒绝含 `//`、`.`、`..`、NUL 或控制字符的非法路径并返回 `PathNormalizeError`
- [x] `resource.rs` 公开提供 `resolve_ancestor_resources(path, store)`，按从最长前缀到根 `Repository::"/"` 顺序返回 `store` 中全部匹配的规范仓库实体链
- [x] `resolve_ancestor_resources` 严格按路径组件边界匹配（`/app2/foo` 不命中 `Repository::"/app"`）
- [x] `resolve_ancestor_resources` 对 64 层深路径仅执行不超过 `depth + 1` 次哈希探查（O(depth)）
- [x] `resolve_ancestor_resources` 在输入非法路径时返回 `Missing`（fail-closed）
- [x] `resolve_ancestor_resources` 在 `store` 缺失根 `Repository::"/"` 时返回 `Missing`（fail-closed）
- [x] （ER-06 强制门，不计入 AC 上限）同步 `docs/refactoring/contract.md` 登记 `canonicalize_request_path` 与 `resolve_ancestor_resources` 路径规范化及祖先链查找契约

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::resource::tests'`（新增具名用例 `(new)`：`canonicalize_valid_paths`、`canonicalize_rejects_traversal_and_control_chars`、`resolve_ancestor_chain_order`、`resolve_ancestor_respects_component_boundary_app2`、`resolve_ancestor_64_depth_bounded_probes`、`resolve_ancestor_invalid_path_missing`、`resolve_ancestor_missing_root_fail_closed`，断言非零通过）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/contract/policy/resource.rs`（断言退出码 `0`）

**Dependencies:** `CPS-15`

**Deliverables:** `N/A`

**Implementation write set:** `src/contract/policy/resource.rs`、`docs/refactoring/contract.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/contract/policy/resource.rs`, `docs/refactoring/contract.md`

**Docs and compatibility impact:** 同卡同步 `docs/refactoring/contract.md`（登记 `canonicalize_request_path` 与 `resolve_ancestor_resources` 公开 Rust 路径契约）；兼容影响：纯新增公开路径辅助 API，不改变存量调用方行为。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/contract/policy/`；1 个生产文件 `resource.rs`；新增公开 Rust 路径规范化与祖先链查找 API，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=resource.rs 请求路径规范化与 resolve_ancestor_resources 祖先链查找; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=2/8; landing=1; prod-files=1; scope=M; deps=CPS-15; writeset=序列化于 CPS-15; release=REL-CPS-01 plan child; split-from=N/A（拆出 CPS-16、CPS-13）; exception=N/A`

---

### Task CPS-16: `context.rs` 去 `.unwrap()`、`OnceLock` 静态引擎与 `evaluate_additive_path_action`（自 `CPS-02` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `src/contract/policy/context.rs` 移除 `:49` 生产 `.unwrap()`、建立 `OnceLock` 缓存的静态 `(Schema, PolicySet, Authorizer)` 引擎，并公开提供唯一权威同步求值函数 `evaluate_additive_path_action(snapshot, principal, action, path)`，直接借用 `EntitySnapshot::entities()` 对 `resolve_ancestor_resources` 祖先链执行逻辑或（并集）增量求值。

**Out of scope:**
- `git_protocol::decide_push` 与 `ceres::traces::auth::cedar_allows` 调用方迁移：由 `CPS-13` 完成
- `RequestScope` 原语（`CPS-03`）与 `cedar_guard` 中间件接线（`CPS-10`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `EntitySnapshot`（`builder.rs:38-50`）已缓存 `entities: Entities`，但 `context.rs:46-81` 中 `:49` 含生产 `.unwrap()` 且 `:81` 每请求调 `as_entities` | `src/contract/policy/context.rs:46-81`；`src/contract/policy/builder.rs:38-50` |

**Acceptance criteria:**

- [x] `context.rs` 移除 `:49` 生产 `.unwrap()`，构造错误沿既定 `Result` 返回类型传播
- [x] `context.rs` 以 `OnceLock` 缓存静态 `(Schema, PolicySet, Authorizer)`
- [x] `context.rs` 公开提供同步函数 `evaluate_additive_path_action(snapshot, principal, action, path)`，直接借用 `EntitySnapshot::entities()` 求值
- [x] `evaluate_additive_path_action` 对根仓角色（`admins`/`maintainers`/`readers`）在后代子路径持续放行
- [x] `evaluate_additive_path_action` 对中间祖先仓库角色在更深后代路径持续放行
- [x] `evaluate_additive_path_action` 对根公开仓库（`is_private = false`）的公开动作在后代路径持续放行
- [x] `evaluate_additive_path_action` 对仅具 `/project/a` 角色的主体在兄弟路径 `/project/b/**` 返回拒绝
- [x] `evaluate_additive_path_action` 对仅具 `/project/a` 角色的主体在根路径 `/` 返回拒绝
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md`、`docs/manual/authz.en.md` 与 `docs/refactoring/contract.md`，写明祖先链并集增量语义、缓存同步求值器契约与 `DEFER-CPS-03`/`DEFER-CPS-04` 边界

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::context::tests'` `(new)`（新建单测模块，覆盖具名用例 `static_engine_reuses_snapshot_entities`、`additive_allows_root_role_on_descendant`、`additive_allows_intermediate_ancestor_on_descendant`、`additive_allows_root_public_on_descendant`、`additive_denies_sibling_path`、`additive_denies_root_for_subpath_only_role`，断言非零通过）
- [x] 函数体限定三分支 `rg` 零命中守卫确认 `evaluate_additive_path_action` 内部零 `as_entities` 调用（不误命中 `:81` 既有 `is_authorized`）：
  ```bash
  body="$(awk '/^pub fn evaluate_additive_path_action\(/{f=1} f{print} f&&/^}/{exit}' src/contract/policy/context.rs)"
  [ -n "$body" ] || { echo "ERROR: evaluate_additive_path_action not found"; exit 2; }
  if rg -n 'as_entities' <<< "$body"; then echo "FAIL: as_entities called"; exit 1; else rc=$?; [ "$rc" -eq 1 ] || exit "$rc"; echo "OK: zero hits"; fi
  ```
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/contract/policy/context.rs`（断言退出码 `0`，确认 `:49` `.unwrap()` 已清零）

**Dependencies:** `CPS-02`

**Deliverables:** `N/A`

**Implementation write set:** `src/contract/policy/context.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/contract.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/contract/policy/context.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`, `docs/refactoring/contract.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md` 与 `docs/refactoring/contract.md`；兼容影响：新增公开同步缓存求值 API 并移除 `context.rs:49` `.unwrap()`，存量调用方零破坏。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/contract/policy/`；1 个生产文件 `context.rs`；新增公开同步缓存求值器并消除生产 panic 点，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=context.rs 去 .unwrap()、OnceLock 静态引擎与 evaluate_additive_path_action; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-02; writeset=序列化于 CPS-02; release=REL-CPS-01 plan child; split-from=CPS-02; exception=N/A`

---

### Task CPS-13: Git `decide_push` 与 Traces `cedar_allows` 迁移至共享求值器（自 `CPS-02` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 将非 HTTP 的两条授权调用链路 `git_protocol::decide_push`（`src/contract/git_protocol/mod.rs:310-312`）与 `ceres::traces::auth::cedar_allows`（`src/ceres/traces/auth.rs:747-751`）统一迁移至调用 `CPS-16` 交付的唯一权威函数 `evaluate_additive_path_action`，消除两处局部每请求 `CedarContext::new` 重建并补齐多路径增量回归。

**Out of scope:**
- `mono_api_service/authz.rs::decide_queue_execution` 路径化（已拆出至 `CPS-19`）；`decide_acl_change` 显式保持根 `"/"`
- HTTP 写路由与 `cedar_guard`（由后续卡完成）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `git_protocol/mod.rs:310-312` 与 `ceres/traces/auth.rs:747-751` 当前调用 `resolve_resource` 并每请求重建 `CedarContext::new`，且两处均已持有 `&EntitySnapshot` | `src/contract/git_protocol/mod.rs:300-312,462`；`src/ceres/traces/auth.rs:740-751` |

**Acceptance criteria:**

- [x] `git_protocol::decide_push` 改为调用共享 `evaluate_additive_path_action`
- [x] `git_protocol::decide_push` 对目标路径或其任一祖先具备 `pushRepo` 权限的主体放行
- [x] `git_protocol::decide_push` 对仅具兄弟路径权限的主体返回拒绝
- [x] `git_protocol::decide_push` 在缺失根仓或非法路径时返回拒绝（保持 `git_protocol/mod.rs:462` 语义）
- [x] `ceres::traces::auth::cedar_allows` 改为调用共享 `evaluate_additive_path_action`
- [x] `ceres::traces::auth::cedar_allows` 对目标路径或其任一祖先允许 `viewRepo` 的主体放行
- [x] `ceres::traces::auth::cedar_allows` 对跨兄弟路径无 `viewRepo` 权限的主体返回拒绝
- [x] A 表面前提回归断言通过（存量仅含根仓 ACL、空 `EntityStore` 与 `permit-all` 语义不变）
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 Git `decide_push` 与 Traces `cedar_allows` 已正式接入祖先链增量求值（消除文档先于代码窗口）

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'contract::git_protocol::tests'`（新增具名用例 `(new)`：`decide_push_allows_root_maintainer_on_subpath`、`decide_push_allows_subpath_maintainer`、`decide_push_denies_sibling_path`，并复核既有 `git_protocol/mod.rs:462` 缺根回归，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'ceres::traces::auth::tests'`（新增具名用例 `(new)`：`cedar_allows_root_public_on_subpath`、`cedar_allows_root_role_on_subpath`、`cedar_allows_subpath_reader`、`cedar_allows_denies_sibling_path` 与 A 表面前提回归，断言非零通过）
- [x] 三分支 `rg` 零命中守卫确认 `src/contract/git_protocol/mod.rs` 与 `src/ceres/traces/auth.rs` 生产区零 `CedarContext::new` 调用（`if rg -n 'CedarContext::new' src/contract/git_protocol/mod.rs src/ceres/traces/auth.rs; then exit 1; else rc=$?; [ "$rc" -eq 1 ] || exit "$rc"; fi`）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/contract/git_protocol/mod.rs src/ceres/traces/auth.rs`（断言退出码 `0`）

**Dependencies:** `CPS-16`

**Deliverables:** `N/A`

**Implementation write set:** `src/contract/git_protocol/mod.rs`、`src/ceres/traces/auth.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/contract/git_protocol/mod.rs`, `src/ceres/traces/auth.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 同卡成对同步 `docs/manual/authz{,.en}.md` 登记 Git `decide_push` 与 Traces `cedar_allows` 正式接入状态；兼容影响：存量仅含根仓 ACL 行为不变，多仓配置启用子路径增量放行。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（2 个行为落点 `src/contract/git_protocol/`、`src/ceres/traces/`；2 个生产文件；变更 Git push 与 Traces `viewRepo` 公开授权求值路径，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=Git decide_push 与 Traces cedar_allows 迁移至共享求值器; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=4/8; landing=2; prod-files=2; scope=M; deps=CPS-16; writeset=序列化于 CPS-16; release=REL-CPS-01 plan child; split-from=CPS-02; exception=N/A`

---

### Task CPS-03: `ActionEnum` `Hash` 与 `RequestScope + CanonicalPathPrefix` 原语

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 为 `ActionEnum` 补 `Hash` derive，并在 `src/contract/policy/scope.rs` 定义 `CanonicalPathPrefix` 与 `RequestScope::{Unconstrained, Restricted}` 原语供 HTTP 写路由与 Plan B 委托交集求值复用（`OnceLock` 缓存求值器已归口 `CPS-16`，`cedar_guard` 入口接线已拆出至 `CPS-10`）。

**Out of scope:**
- `cedar_guard.rs` 同步 `authorize_http_action` 与中间件接线：已拆出至 `CPS-10`
- Bot JWT 或 `ServicePrincipal` 实体定义：移交 Plan B

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `ActionEnum` 缺 `Hash` derive，无法放入 `HashSet<ActionEnum>`；策略模块尚无 `scope.rs` 原语 | `src/contract/policy/mod.rs:31` |

**Acceptance criteria:**

- [x] `ActionEnum`（`src/contract/policy/mod.rs:31`）补充 `#[derive(Hash)]`
- [x] `src/contract/policy/scope.rs` (new) 公开提供 `CanonicalPathPrefix`（复用 `CPS-02` `canonicalize_request_path` 构造）
- [x] `src/contract/policy/scope.rs` (new) 公开提供 `RequestScope::{Unconstrained, Restricted}`
- [x] `RequestScope::Unconstrained::allows` 对合法动作与规范路径返回允许
- [x] `RequestScope::Restricted::allows` 在动作命中且规范路径按组件边界命中任一前缀时返回允许
- [x] `RequestScope::Restricted::allows` 在动作未命中允许集合时返回拒绝（fail-closed）
- [x] `RequestScope::Restricted::allows` 在允许前缀集合为空时返回拒绝（fail-closed）
- [x] `RequestScope::Restricted::allows` 在仅字符前缀重叠（`/app` 对 `/app2`）时返回拒绝（fail-closed）
- [x] （ER-06 强制门，不计入 AC 上限）更新 `docs/refactoring/contract.md` 登记 `RequestScope` 与 `CanonicalPathPrefix` 契约

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::scope::tests'` `(new)`（覆盖 `CanonicalPathPrefix`、`Unconstrained`、`Restricted` 动作命中、组件边界防 `/app`→`/app2`、动作未命中与空前缀集 fail-closed，断言非零通过）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/contract/policy/scope.rs src/contract/policy/mod.rs`（断言退出码 `0`）

**Dependencies:** `CPS-13`

**Deliverables:** `N/A`

**Implementation write set:** `src/contract/policy/mod.rs`、`src/contract/policy/scope.rs`、`docs/refactoring/contract.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/contract/policy/mod.rs`, `src/contract/policy/scope.rs`, `docs/refactoring/contract.md`

**Docs and compatibility impact:** 同步 `docs/refactoring/contract.md`；兼容影响：新增公开 Rust 原语，完全向后兼容。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/contract/policy/`；2 个生产文件 `mod.rs`/`scope.rs`；新增公开 Rust 授权原语类型，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=ActionEnum Hash 与 RequestScope + CanonicalPathPrefix 原语; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=2/8; landing=1; prod-files=2; scope=M; deps=CPS-13; writeset=序列化于 CPS-13; release=REL-CPS-01 plan child; split-from=N/A（拆出 CPS-10）; exception=N/A`

---

### Task CPS-10: 同步 `authorize_http_action` 共享授权入口与 `shadow` 日志分列（自 `CPS-03` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `cedar_guard.rs` 提供唯一权威的同步授权函数 `authorize_http_action`（复用 `CPS-03` 的 `RequestScope` 与 `CPS-16` 的 `evaluate_additive_path_action`），将 `shadow` 放行与 `authz_would_deny` 日志输出作为两条独立单谓词 AC 验收，供后续全部 HTTP 写路由与 `ensure_admin` 复用（`cedar_guard` 中间件接入 `Option<Extension<RequestScope>>` 与 `/cl/*` 回归已拆出至 `CPS-29`）。

**Out of scope:**
- `cedar_guard` 中间件接入 `Option<Extension<RequestScope>>` 与 `/cl/*` 回归：已拆出至 `CPS-29`
- 修改 `cl_router.rs` 的 `LoginUser`（Cookie-only）提取器

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `cedar_guard.rs:193-253` 当前仅通过中间件内 `:209` 局部 `CedarContext::new` 授权，尚无可供显式 handler 复用的共享 `authorize_http_action` 入口 | `src/contract/policy/guard/cedar_guard.rs:56-60,193-253` |

**Acceptance criteria:**

- [x] `cedar_guard.rs` 公开提供同步函数 `pub fn authorize_http_action(state, principal_type, principal_id, action, resource, scope) -> Result<(), ApiError>`，经 `RequestScope` 与 `evaluate_additive_path_action` 求值
- [x] `authorize_http_action` 在 `enforce` 下当 `scope` 或 Cedar 拒绝时返回 `403`
- [x] `authorize_http_action` 在 `enforce` 下当目标路径或其祖先具权且 `scope` 允许时放行
- [x] `authorize_http_action` 在 `shadow` 下当 `scope` 或 Cedar 拒绝时维持放行
- [x] `authorize_http_action` 在 `shadow` 下当 `scope` 或 Cedar 拒绝时输出 `authz_would_deny` 观测日志
- [x] `authorize_http_action` 在 `off` 下维持放行
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md`、`docs/manual/authz.en.md` 与 `docs/refactoring/contract.md` 登记 `authorize_http_action` 契约与 `shadow` 日志语义

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::guard::cedar_guard::tests'`（新增具名用例 `(new)`：`authorize_http_action_enforce_scope_403`、`authorize_http_action_enforce_cedar_403`、`authorize_http_action_additive_ancestor_allows`、`authorize_http_action_shadow_scope_allows`、`authorize_http_action_shadow_cedar_allows`、`authorize_http_action_shadow_scope_emits_would_deny_log`、`authorize_http_action_shadow_cedar_emits_would_deny_log`、`authorize_http_action_off_allows`，断言非零通过）
- [x] 函数体限定三分支 `rg` 零命中守卫确认 `authorize_http_action` 内部零 `CedarContext::new` 调用：
  ```bash
  body="$(awk '/^pub fn authorize_http_action\(/{f=1} f{print} f&&/^}/{exit}' src/contract/policy/guard/cedar_guard.rs)"
  [ -n "$body" ] || { echo "ERROR: authorize_http_action not found"; exit 2; }
  if rg -n 'CedarContext::new' <<< "$body"; then echo "FAIL: CedarContext::new called"; exit 1; else rc=$?; [ "$rc" -eq 1 ] || exit "$rc"; echo "OK: zero hits"; fi
  ```
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/contract/policy/guard/cedar_guard.rs`（断言退出码 `0`）

**Dependencies:** `CPS-03`

**Deliverables:** `N/A`

**Implementation write set:** `src/contract/policy/guard/cedar_guard.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/contract.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/contract/policy/guard/cedar_guard.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`, `docs/refactoring/contract.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md` 与 `docs/refactoring/contract.md`；兼容影响：纯新增公开同步授权入口，存量调用方零变化。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/contract/policy/guard/`；1 个生产文件 `cedar_guard.rs`；新增公开同步授权入口，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=同步 authorize_http_action 共享授权入口与 shadow 日志分列; recovery=单提交 revert; complete=yes; self-contained=yes; AC=6/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-03; writeset=序列化于 CPS-03; release=REL-CPS-01 plan child; split-from=CPS-03（拆出 CPS-29）; exception=N/A`

---

### Task CPS-29: `cedar_guard` 中间件接入 `Extension<RequestScope>` 与 `/cl/*` 回归（自 `CPS-10` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 将 `cedar_guard` 中间件切换为委托 `CPS-10` 的共享 `authorize_http_action`（消除 `:209` 局部 `CedarContext::new`）并从请求读取 `Option<Extension<RequestScope>>`（缺省 `Unconstrained`，保留 UN-22 `OptionalSessionUser` 单次解析），完成 `/cl/*` 子路径增量授权、兄弟路径拒绝及 A 表面四态回归验证。

**Out of scope:**
- 修改 `cl_router.rs` 的 `LoginUser`（Cookie-only）提取器
- 改造 PAT 表结构（`DEFER-BRH-04`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `cedar_guard.rs:209` 每请求调用 `CedarContext::new`；`:322-345` 已实现 UN-22 请求级 `OptionalSessionUser` 单次解析 | `src/contract/policy/guard/cedar_guard.rs:193-253,322-345` |

**Acceptance criteria:**

- [x] `cedar_guard` 中间件从请求 `Option<Extension<RequestScope>>` 读取作用域（缺省 `Unconstrained`，保留 UN-22 `OptionalSessionUser` 单次解析）并委托 `authorize_http_action`
- [x] `/cl/*` 在 `enforce` 下对目标路径或其祖先具备对应权限的主体放行
- [x] `/cl/*` 在 `enforce` 下对跨兄弟路径无权者（如仅具 `/project/a` 维护者请求 `/project/b` CL）返回 `403`
- [x] `/cl/*` 在 `enforce` 下当请求附带不覆盖目标动作或路径的 `Extension<RequestScope>` 时返回 `403`
- [x] A 表面 Cedar 守卫既有四态回归断言全部通过（`off`/`shadow`/`enforce`、空 `EntityStore`、dirty 快照、`UnknownLink` 与 `permit-all` 语义不变）
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md`、`docs/manual/authz.en.md` 与 `docs/refactoring/contract.md` 登记 `cedar_guard` 中间件 `Extension<RequestScope>` 接入契约

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::guard::http_enforcement'`（新增具名用例 `(new)`：`cl_subpath_root_maintainer_allows`、`cl_subpath_maintainer_allows`、`cl_sibling_path_denies_403`、`cl_extension_request_scope_enforced` 与四态前提回归，断言非零通过）
- [x] 三分支 `rg` 零命中守卫确认 `src/contract/policy/guard/cedar_guard.rs` 全文件零 `CedarContext::new` 调用（`if rg -n 'CedarContext::new' src/contract/policy/guard/cedar_guard.rs; then exit 1; else rc=$?; [ "$rc" -eq 1 ] || exit "$rc"; fi`）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/contract/policy/guard/cedar_guard.rs`（断言退出码 `0`）

**Dependencies:** `CPS-10`

**Deliverables:** `N/A`

**Implementation write set:** `src/contract/policy/guard/cedar_guard.rs`、`src/contract/policy/guard/http_enforcement.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/contract.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/contract/policy/guard/cedar_guard.rs`, `src/contract/policy/guard/http_enforcement.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`, `docs/refactoring/contract.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md` 与 `docs/refactoring/contract.md`；兼容影响：将 `cedar_guard` 中间件切至共享同步引擎，既有 `/cl/*` 行为向后兼容。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/contract/policy/guard/`；1 个生产文件 `cedar_guard.rs`；变更公开 `/cl/*` 守卫中间件求值引擎，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=cedar_guard 中间件接入 Extension<RequestScope> 与 /cl/* 回归; recovery=单提交 revert; complete=yes; self-contained=yes; AC=5/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-10; writeset=序列化于 CPS-10; release=REL-CPS-01 plan child; split-from=CPS-10; exception=N/A`

---

### Task CPS-04: `preview_router` `create-entry` 接入 Cedar `PushRepo`

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `preview_router.rs` 的 `POST /api/v1/create-entry` handler 内（不修改与 `tag_router` 共用的 `write_requester`）按 `join(json.path, json.name)` 接入同步 `authorize_http_action(..., ActionEnum::PushRepo)`（其余 3 条写路由已逐端点拆出至 `CPS-20`/`CPS-17`/`CPS-21`）。

**Out of scope:**
- 修改与 `tag_router` 共用的 `write_requester` 函数
- `delete-entry`（`CPS-20`）、`edit/save`（`CPS-17`）、`move-entry`（`CPS-21`）
- `POST /api/v1/path/provision`（storage-only 路由，review 下未挂载恒返 `404`，归 `CPS-14` 表面 ⑧ 审计）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `create-entry` handler 调用共享 `write_requester` 且尚未走 Cedar `PushRepo` | `src/api/router/preview_router.rs:130-180,641-662` |

**Acceptance criteria:**

- [x] `create-entry` 在 handler 内（不改共享 `write_requester`）按 `join(json.path, json.name)`（`name` 为空回退 `json.path`）结合 `Option<Extension<RequestScope>>` 调用 `authorize_http_action(..., ActionEnum::PushRepo)`
- [x] `enforce` 下仅具 `reader` 权限者请求 `create-entry` 返回 `403`
- [x] `enforce` 下 `create-entry` 被 `403` 拒绝时仓库树零新增条目
- [x] `enforce` 下对目标路径（含祖先增量）具 `maintainer` 权限者请求 `create-entry` 放行
- [x] `off` 下已登录用户请求 `create-entry` 维持放行
- [x] `shadow` 下已登录用户请求 `create-entry` 维持放行（`authz_would_deny` 日志由 `CPS-10` 共享 `authorize_http_action` 统一输出）
- [x] 无登录态请求 `create-entry` 在进入 Cedar 前先返 `401`
- [x] `push_policy = "trunk"` 下 `create-entry` 保持零回归
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `create-entry` 的 `join(path, name)` 映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::preview_router::'`（新增具名用例 `(new)`：`create_entry_enforce_denies_reader_403`、`create_entry_enforce_403_zero_tree_mutation`、`create_entry_enforce_allows_maintainer`、`create_entry_off_allows`、`create_entry_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`create_entry_join_path_name_target`、`create_entry_unauth_401`、`create_entry_trunk_regression`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 本地提交前按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫增量模式，传入 `--diff-base "$CARD_BASE" src/api/router/preview_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-29`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/preview_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/preview_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `create-entry` 新增 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `preview_router.rs`；新增 `create-entry` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=preview_router create-entry 接入 Cedar PushRepo; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-29; writeset=序列化于 CPS-29; release=REL-CPS-01 plan child; split-from=N/A（拆出 CPS-20、CPS-17、CPS-11）; exception=N/A`

---

### Task CPS-20: `preview_router` `delete-entry` 接入 Cedar `PushRepo`（自 `CPS-04` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `preview_router.rs` 的 `POST /api/v1/delete-entry` handler 内（不改共享 `write_requester`）按 `join(json.path, json.name)` 接入同步 `authorize_http_action(..., ActionEnum::PushRepo)`，并回归验证顶层 `delete_entry_calls_write_requester`。

**Out of scope:**
- `create-entry`（`CPS-04`）、`edit/save`（`CPS-17`）、`move-entry`（`CPS-21`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `delete-entry` handler 调用共享 `write_requester`，`:776` 有顶层测试 `delete_entry_calls_write_requester` | `src/api/router/preview_router.rs:180-237,641-662,776` |

**Acceptance criteria:**

- [x] `delete-entry` 在 handler 内（不改共享 `write_requester`）按 `join(json.path, json.name)`（`name` 为空回退 `json.path`）结合 `Option<Extension<RequestScope>>` 调用 `authorize_http_action(..., ActionEnum::PushRepo)`
- [x] `enforce` 下仅具 `reader` 权限者请求 `delete-entry` 返回 `403`
- [x] `enforce` 下 `delete-entry` 被 `403` 拒绝时仓库树零删除副作用
- [x] `enforce` 下对目标路径（含祖先增量）具 `maintainer` 权限者请求 `delete-entry` 放行
- [x] `off` 下已登录用户请求 `delete-entry` 维持放行
- [x] `shadow` 下已登录用户请求 `delete-entry` 维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无登录态请求 `delete-entry` 在进入 Cedar 前先返 `401`
- [x] `push_policy = "trunk"` 下 `delete-entry` 保持零回归
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `delete-entry` 映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::preview_router::'`（保留顶层 `delete_entry_calls_write_requester`，新增具名用例 `(new)`：`delete_entry_enforce_denies_reader_403`、`delete_entry_enforce_403_zero_tree_mutation`、`delete_entry_enforce_allows_maintainer`、`delete_entry_off_allows`、`delete_entry_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`delete_entry_join_path_name_target`、`delete_entry_unauth_401`、`delete_entry_trunk_regression`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 本地提交前按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫增量模式，传入 `--diff-base "$CARD_BASE" src/api/router/preview_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-04`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/preview_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/preview_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `delete-entry` 新增 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `preview_router.rs`；新增 `delete-entry` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=preview_router delete-entry 接入 Cedar PushRepo; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-04; writeset=序列化于 CPS-04; release=REL-CPS-01 plan child; split-from=CPS-04; exception=N/A`

---

### Task CPS-17: `preview_router` `edit/save` 接入 Cedar `PushRepo`（自 `CPS-04` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `preview_router.rs` 的 `POST /api/v1/edit/save` handler 内按 `json.path` 接入同步 `authorize_http_action(..., ActionEnum::PushRepo)`（`move-entry` 已拆出至 `CPS-21`）。

**Out of scope:**
- `move-entry`（已拆出至 `CPS-21`）、`create-entry`（`CPS-04`）、`delete-entry`（`CPS-20`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `save_edit` handler（`:514-525`）仅通过 `write_requester` 校验登录态，未在 `enforce` 下检查 `json.path` `PushRepo` | `src/api/router/preview_router.rs:514-540,641-662` |

**Acceptance criteria:**

- [x] `edit/save` 在 handler 内按 `json.path` 结合 `Option<Extension<RequestScope>>` 调用 `authorize_http_action(..., ActionEnum::PushRepo)`
- [x] `enforce` 下仅具 `reader` 权限者请求 `edit/save` 返回 `403`
- [x] `enforce` 下 `edit/save` 被 `403` 拒绝时仓库树零写入副作用
- [x] `enforce` 下对目标路径（含祖先增量）具 `maintainer` 权限者请求 `edit/save` 放行
- [x] `off` 下已登录用户请求 `edit/save` 维持放行
- [x] `shadow` 下已登录用户请求 `edit/save` 维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无登录态请求 `edit/save` 在进入 Cedar 前先返 `401`
- [x] `push_policy = "trunk"` 下 `edit/save` 保持零回归
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `edit/save` 映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::preview_router::'`（新增具名用例 `(new)`：`edit_save_enforce_denies_reader_403`、`edit_save_enforce_403_zero_tree_mutation`、`edit_save_enforce_allows_maintainer`、`edit_save_off_allows`、`edit_save_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`edit_save_unauth_401`、`edit_save_trunk_regression`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 本地提交前按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫增量模式，传入 `--diff-base "$CARD_BASE" src/api/router/preview_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-20`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/preview_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/preview_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `edit/save` 新增 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `preview_router.rs`；新增 `edit/save` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=preview_router edit/save 接入 Cedar PushRepo; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-20; writeset=序列化于 CPS-20; release=REL-CPS-01 plan child; split-from=CPS-04（拆出 CPS-21）; exception=N/A`

---

### Task CPS-21: `preview_router` `move-entry` 双路径接入 Cedar `PushRepo`（自 `CPS-17` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `preview_router.rs` 的 `POST /api/v1/move-entry` handler 内对 `from_path` 与 `to_path` 双路径分别调用同步 `authorize_http_action(..., ActionEnum::PushRepo)`，任一路径拒绝均返 `403` 且零仓库树副作用。

**Out of scope:**
- `create-entry`/`delete-entry`/`edit/save`（已由前置卡完成）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `move-entry` handler 当前未在 `enforce` 下分别校验 `from_path` 与 `to_path` `PushRepo` | `src/api/router/preview_router.rs:200-237,641-662` |

**Acceptance criteria:**

- [x] `move-entry` 在 handler 内对 `from_path` 与 `to_path` 结合 `Option<Extension<RequestScope>>` 调用 `authorize_http_action(..., ActionEnum::PushRepo)`
- [x] `enforce` 下仅 `from_path` 权限不足时返回 `403`
- [x] `enforce` 下仅 `to_path` 权限不足时返回 `403`
- [x] `enforce` 下 `move-entry` 被 `403` 拒绝时仓库树零移动副作用
- [x] `enforce` 下 `from_path` 与 `to_path` 均具 `maintainer`（含祖先增量）权限时放行
- [x] `off` 下已登录用户请求 `move-entry` 维持放行
- [x] `shadow` 下已登录用户请求 `move-entry` 维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无登录态请求 `move-entry` 在进入 Cedar 前先返 `401`
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `move-entry`（`from_path` + `to_path`）双路径映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::preview_router::'`（新增具名用例 `(new)`：`move_entry_denies_when_from_path_forbidden`、`move_entry_denies_when_to_path_forbidden`、`move_entry_403_zero_tree_mutation`、`move_entry_allows_both_paths_maintainer`、`move_entry_off_allows`、`move_entry_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`move_entry_unauth_401`，断言非零通过；`trunk` 分支仍经未改动 `write_requester` 与既有 `preview_router` 用例覆盖）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 本地提交前按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫增量模式，传入 `--diff-base "$CARD_BASE" src/api/router/preview_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-17`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/preview_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/preview_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `move-entry` 新增双路径 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `preview_router.rs`；新增 `move-entry` 双路径 `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=preview_router move-entry 双路径接入 Cedar PushRepo; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-17; writeset=序列化于 CPS-17; release=REL-CPS-01 plan child; split-from=CPS-17; exception=N/A`

---

### Task CPS-11: `tag_router` `POST /api/v1/tags` 接入 Cedar `PushRepo`（自 `CPS-04` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `tag_router.rs` 的 `POST /api/v1/tags` handler 内按规范化 `req.path_context`（空回退 `"/"`）接入同步 `authorize_http_action(..., ActionEnum::PushRepo)`（`DELETE /api/v1/tags/{name}` 已拆出至 `CPS-22`）。

**Out of scope:**
- `DELETE /api/v1/tags/{name}`（已拆出至 `CPS-22`）
- `GET /api/v1/tags/list` 与 `GET /api/v1/tags/{name}` 只读查询路由

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `POST /tags` 路径来源为 `req.path_context`（`:172`），既有测试为顶层 `tag_writes_call_write_requester` | `src/api/router/tag_router.rs:172,415` |

**Acceptance criteria:**

- [x] `POST /api/v1/tags` 在 handler 内以规范化 `req.path_context`（空/缺省回退 `"/"`）结合 `Option<Extension<RequestScope>>` 调用 `authorize_http_action(..., ActionEnum::PushRepo)`
- [x] `enforce` 下仅具 `reader` 权限者请求 `POST /api/v1/tags` 返回 `403`
- [x] `enforce` 下 `POST /api/v1/tags` 被 `403` 拒绝时 `mega_tag` 表零新增
- [x] `enforce` 下对目标路径（含祖先增量）具 `maintainer` 权限者请求 `POST /api/v1/tags` 放行
- [x] `off` 下已登录用户请求 `POST /api/v1/tags` 维持放行
- [x] `shadow` 下已登录用户请求 `POST /api/v1/tags` 维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无登录态请求 `POST /api/v1/tags` 仍先返 `401`
- [x] `push_policy = "trunk"` 下 `POST /api/v1/tags` 写鉴权保持零回归
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `POST /api/v1/tags` 映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::tag_router::tag_writes_call_write_requester'`（既有顶层测试零回归，断言 `1 passed`）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::tag_router::cedar_tests'` `(new)`（新建单测模块，覆盖具名用例 `post_tag_enforce_denies_reader_403`、`post_tag_enforce_403_zero_db_insert`、`post_tag_enforce_allows_maintainer`、`post_tag_off_allows`、`post_tag_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`post_tag_empty_path_falls_back_to_root`、`post_tag_unauth_401`、`post_tag_trunk_regression`，断言非零通过）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/tag_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-21`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/tag_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/tag_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `POST /tags` 新增 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `tag_router.rs`；新增 `POST /tags` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=tag_router POST /api/v1/tags 接入 Cedar PushRepo; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-21; writeset=序列化于 CPS-21; release=REL-CPS-01 plan child; split-from=CPS-04（拆出 CPS-22）; exception=N/A`

---

### Task CPS-22: `tag_router` `DELETE /api/v1/tags/{name}` 接入 Cedar `PushRepo`（自 `CPS-11` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `tag_router.rs` 的 `DELETE /api/v1/tags/{name}` handler 内以 `normalize_tag_selector_path(query.path)`（`:346-347`，空回退 `"/"`）接入同步 `authorize_http_action(..., ActionEnum::PushRepo)`。

**Out of scope:**
- `POST /api/v1/tags`（已由 `CPS-11` 完成）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `DELETE /tags/{name}` 在 `:346-347` 使用 `normalize_tag_selector_path(query.path)` | `src/api/router/tag_router.rs:346-347,415` |

**Acceptance criteria:**

- [x] `DELETE /api/v1/tags/{name}` 在 handler 内以 `normalize_tag_selector_path(query.path)`（`:346-347`，空/缺省回退 `"/"`）结合 `Option<Extension<RequestScope>>` 调用 `authorize_http_action(..., ActionEnum::PushRepo)`
- [x] `enforce` 下仅具 `reader` 权限者请求 `DELETE /api/v1/tags/{name}` 返回 `403`
- [x] `enforce` 下 `DELETE /api/v1/tags/{name}` 被 `403` 拒绝时 `mega_tag` 表零删除
- [x] `enforce` 下对目标路径（含祖先增量）具 `maintainer` 权限者请求 `DELETE /api/v1/tags/{name}` 放行
- [x] `off` 下已登录用户请求 `DELETE /api/v1/tags/{name}` 维持放行
- [x] `shadow` 下已登录用户请求 `DELETE /api/v1/tags/{name}` 维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无登录态请求 `DELETE /api/v1/tags/{name}` 仍先返 `401`
- [x] `push_policy = "trunk"` 下 `DELETE /api/v1/tags/{name}` 写鉴权保持零回归
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `DELETE /api/v1/tags/{name}` 映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::tag_router::tag_writes_call_write_requester'`（既有顶层测试零回归，断言 `1 passed`）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::tag_router::cedar_tests'`（在 `CPS-11` 新建模块中新增具名用例 `(new)`：`delete_tag_enforce_denies_reader_403`、`delete_tag_enforce_403_zero_db_delete`、`delete_tag_enforce_allows_maintainer`、`delete_tag_off_allows`、`delete_tag_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`delete_tag_query_path_selector`、`delete_tag_unauth_401`、`delete_tag_trunk_regression`，断言非零通过）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/tag_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-11`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/tag_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/tag_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `DELETE /tags/{name}` 新增 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `tag_router.rs`；新增 `DELETE /tags/{name}` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=tag_router DELETE /api/v1/tags/{name} 接入 Cedar PushRepo; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-11; writeset=序列化于 CPS-11; release=REL-CPS-01 plan child; split-from=CPS-11; exception=N/A`

---

### Task CPS-05: `artifacts_router` 单次解码路径规范化与持久化/读回键兼容

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `artifacts_router.rs` 消除 Axum `Path` 后的二次有损百分号解码，对 URL `repo` 参数执行严格单次校验与非法路径 `400` 拒收，保持 `artifact_sets.repo` 无前导 `/` 数据库键格式与既有读路由读回完全兼容，并提供规范 Cedar 路径 `/<repo>` 辅助映射（3 条 review 写路由 Cedar 接线已按 G-09 逐端点拆出至 `CPS-18`/`CPS-23`/`CPS-24`）。

**Out of scope:**
- `batch`（`CPS-18`）、`upload_object_fallback`（`CPS-23`）、`commit`（`CPS-24`）接入 Cedar `PushRepo`
- 全局 UUID 寻址表 `artifact_objects` 的跨仓绑定重构（`DEFER-CPS-05`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `decode_path_segment`（`:55-57`）在 Axum `Path` 后二次有损解码；`commit_artifacts` 持久化无前导 `/` 仓键 `artifact_sets.repo`（`artifact_service.rs:814`），读路由（`:140/172/207/245/379`）按同一键查询，`upload_object_fallback` 在 `:505` 读请求体 | `src/api/router/artifacts_router.rs:55-89,140-525`；`src/jupiter/service/artifact_service.rs:274,572,814` |

**Acceptance criteria:**

- [x] `artifacts_router` 移除 Axum `Path` 后的二次百分号解码与 `decode_utf8_lossy`
- [x] 合法单次编码 `org%2Fproject` 解析为无前导 `/` 持久化仓键 `org/project`
- [x] 合法单次编码 `org%2Fproject` 映射为规范 Cedar 路径 `/org/project`
- [x] 不合法仓路径输入类（双重编码、遍历段、空段或非法 UTF-8）统一返回 `400 Bad Request`
- [x] `upload_object_fallback` 在 `400` 非法路径拒绝时于读 body（`into_data_stream`）前中止
- [x] `trunk` 下合法单次编码维持既有 `push_auth=none`/`token` 语义（双重编码返 `400` 移交 `CPS-14` 表面 ⑤ 审计）
- [x] `off` 下真实 HTTP 经 `org%2Fproject` 写入后的制品可由既有读路由按无前导 `/` 键 `org/project` 查回
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md`、`docs/manual/authz.en.md` 与 `docs/errors.md`、`docs/errors.en.md` 登记 Artifacts 单次解码与非法仓路径 `400` 契约

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::artifacts_router::tests'`（新增具名用例 `(new)`：`repo_single_decode_preserves_db_key`、`repo_single_decode_maps_cedar_path`、`repo_rejects_double_encoded_and_traversal_400`、`repo_rejects_empty_segment_and_invalid_utf8_400`、`upload_fallback_400_aborts_before_body_read`、`artifacts_trunk_valid_single_decode_regression`、`artifacts_off_roundtrip_readback_without_leading_slash`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/artifacts_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-22`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/artifacts_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/errors.md`、`docs/errors.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/artifacts_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`, `docs/errors.md`, `docs/errors.en.md`

**Docs and compatibility impact:** 同卡成对同步 `docs/manual/authz{,.en}.md` 与 `docs/errors{,.en}.md`；兼容影响：在 review 与 `trunk` 对非法与双重编码改返 `400`，合法单次编码与 `artifact_sets.repo` 数据库键格式零变化（纳入 `CPS-14` 表面 ⑤ 审计）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `artifacts_router.rs`；变更公开 Artifacts 路由 URL 解码校验契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=artifacts_router 单次解码路径规范化与持久化/读回键兼容; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-22; writeset=序列化于 CPS-22; release=REL-CPS-01 plan child; split-from=N/A（拆出 CPS-18）; exception=N/A`

---

### Task CPS-18: `artifacts_router` `batch` 写路由接入 Cedar `PushRepo`（自 `CPS-05` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 复用 `CPS-05` 产出的规范 Cedar 路径 `/<repo>`，将 `artifacts_router.rs` 的 `batch` review 写路由接入同步 `authorize_http_action(..., ActionEnum::PushRepo)`（`upload_object_fallback` 与 `commit` 已分别拆出至 `CPS-23` 与 `CPS-24`）。

**Out of scope:**
- `upload_object_fallback`（`CPS-23`）与 `commit`（`CPS-24`）
- `DEFER-CPS-05` 对象级跨仓隔离

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `artifacts_router` 的 `batch` review 写路由当前在调用 `batch_artifacts` 前无 Cedar `PushRepo` 门禁 | `src/api/router/artifacts_router.rs:416-432` |

**Acceptance criteria:**

- [x] `batch` review 写路由在调用 `batch_artifacts` 前按 `/<repo>` 结合 `Option<Extension<RequestScope>>` 执行 `authorize_http_action(..., ActionEnum::PushRepo)`
- [x] `enforce` 下无目标仓写权限的调用方（如 `reader` 或跨兄弟仓主体）请求 `batch` 返回 `403`
- [x] `enforce` 下 `batch` 被 `403` 拒绝时数据库零写副作用
- [x] `enforce` 下目标仓 `maintainer`（含祖先增量）请求 `batch` 放行
- [x] `off` 下合法单次编码请求 `batch` 维持放行
- [x] `shadow` 下合法单次编码请求 `batch` 维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无登录态请求 `batch` 仍先返 `401`
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 Artifacts `batch` 写路由 Cedar `PushRepo` 映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::artifacts_router::tests'`（新增具名用例 `(new)`：`batch_cedar_enforce_denies_unauthorized_403`、`batch_cedar_enforce_403_zero_db_effect`、`batch_cedar_enforce_allows_maintainer`、`batch_cedar_off_allows`、`batch_cedar_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`batch_unauth_401`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/artifacts_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-05`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/artifacts_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/artifacts_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 同卡成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `batch` 新增 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `artifacts_router.rs`；新增 Artifacts `batch` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=artifacts_router batch 写路由接入 Cedar PushRepo; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-05; writeset=序列化于 CPS-05; release=REL-CPS-01 plan child; split-from=CPS-05（拆出 CPS-23、CPS-24）; exception=N/A`

---

### Task CPS-23: `artifacts_router` `upload_object_fallback` 写路由接入 Cedar `PushRepo`（自 `CPS-18` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 将 `artifacts_router.rs` 的 `upload_object_fallback` review 写路由在读 body（`into_data_stream` `:505`）前接入同步 `authorize_http_action(..., ActionEnum::PushRepo)`，确保 `401`/`403` 均在读体前中止。

**Out of scope:**
- `batch`（`CPS-18`）与 `commit`（`CPS-24`）
- `DEFER-CPS-05` 对象级跨仓隔离

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `upload_object_fallback` 在 `:505` 读请求体，当前无 Cedar `PushRepo` 门禁 | `src/api/router/artifacts_router.rs:487-529` |

**Acceptance criteria:**

- [x] `upload_object_fallback` review 写路由在读 body（`into_data_stream`）前按 `/<repo>` 结合 `Option<Extension<RequestScope>>` 执行 `authorize_http_action(..., ActionEnum::PushRepo)`
- [x] `enforce` 下无目标仓写权限的调用方请求 `upload_object_fallback` 于读 body 前返回 `403`
- [x] `enforce` 下 `upload_object_fallback` 被 `403` 拒绝时对象存储零写入
- [x] `enforce` 下目标仓 `maintainer`（含祖先增量）请求 `upload_object_fallback` 放行
- [x] `off` 下合法单次编码请求 `upload_object_fallback` 维持放行
- [x] `shadow` 下合法单次编码请求 `upload_object_fallback` 维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无登录态请求 `upload_object_fallback` 于读 body 前先返 `401`
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 Artifacts `upload_object_fallback` 读体前 `PushRepo` 映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::artifacts_router::tests'`（新增具名用例 `(new)`：`upload_fallback_cedar_403_aborts_before_body_read`、`upload_fallback_cedar_403_zero_object_store_write`、`upload_fallback_cedar_allows_maintainer`、`upload_fallback_off_allows`、`upload_fallback_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`upload_fallback_unauth_401_before_body`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/artifacts_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-18`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/artifacts_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/artifacts_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 同卡成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `upload_object_fallback` 新增读体前 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `artifacts_router.rs`；新增 `upload_object_fallback` 读体前 `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=artifacts_router upload_object_fallback 写路由接入 Cedar PushRepo; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-18; writeset=序列化于 CPS-18; release=REL-CPS-01 plan child; split-from=CPS-18; exception=N/A`

---

### Task CPS-24: `artifacts_router` `commit` 写路由接入 Cedar `PushRepo`（自 `CPS-18` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 将 `artifacts_router.rs` 的 `commit` review 写路由在调用 `commit_artifacts` 前接入同步 `authorize_http_action(..., ActionEnum::PushRepo)`，并成对同步 `docs/manual/authz{,.en}.md` 登记 Artifacts 全部 3 条写路由、单次解码规则与 `DEFER-CPS-05` 边界。

**Out of scope:**
- `batch`（`CPS-18`）与 `upload_object_fallback`（`CPS-23`）
- `DEFER-CPS-05` 对象级跨仓隔离

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `artifacts_router` 的 `commit` review 写路由当前在调用 `commit_artifacts`（`artifact_service.rs:814`）前无 Cedar `PushRepo` 门禁 | `src/api/router/artifacts_router.rs:451-467`；`src/jupiter/service/artifact_service.rs:814` |

**Acceptance criteria:**

- [x] `commit` review 写路由在调用 `commit_artifacts` 前按 `/<repo>` 结合 `Option<Extension<RequestScope>>` 执行 `authorize_http_action(..., ActionEnum::PushRepo)`
- [x] `enforce` 下无目标仓写权限的调用方请求 `commit` 返回 `403`
- [x] `enforce` 下 `commit` 被 `403` 拒绝时 `artifact_sets` 表零写入
- [x] `enforce` 下目标仓 `maintainer`（含祖先增量）完成真实 HTTP `batch → upload_object_fallback → commit` 流程成功
- [x] `off` 下合法单次编码请求 `commit` 维持放行
- [x] `shadow` 下合法单次编码请求 `commit` 维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无登录态请求 `commit` 仍先返 `401`
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 Artifacts 全部 3 条写路由映射、单次解码规则与 `DEFER-CPS-05` 边界

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::artifacts_router::tests'`（新增具名用例 `(new)`：`commit_cedar_enforce_denies_unauthorized_403`、`commit_cedar_enforce_403_zero_db_effect`、`artifacts_enforce_maintainer_e2e_commit_succeeds`、`commit_cedar_off_allows`、`commit_cedar_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`commit_unauth_401`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/artifacts_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-23`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/artifacts_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/artifacts_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `commit` 新增 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `artifacts_router.rs`；新增 `commit` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=artifacts_router commit 写路由接入 Cedar PushRepo; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-23; writeset=序列化于 CPS-23; release=REL-CPS-01 plan child; split-from=CPS-18; exception=N/A`

---

### Task CPS-06: `merge_queue_router` `POST /add` 接入 Cedar `ApproveChangeList`

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 将 `merge_queue_router.rs` 的单一活动写端点 `POST /api/v1/merge-queue/add` 接入按目标 CL `cl.path` 求值的同步 `authorize_http_action(..., ActionEnum::ApproveChangeList)`（`POST /retry/{cl_link}` 与 `decide_queue_execution` 已分别拆出至 `CPS-25` 与 `CPS-19`，已退役 `410` 回归统一归口 `CPS-14` 表面 ⑧）。

**Out of scope:**
- `POST /api/v1/merge-queue/retry/{cl_link}`（`CPS-25`）与 `decide_queue_execution`（`CPS-19`）
- 已退役的 `POST /cancel-all` 与 `DELETE /remove/{cl_link}` `410` 兼容回归（统一归口 `CPS-14` 表面 ⑧）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `merge_queue_router` 的 `POST /add` 写入 `push_queue` 表且仅验 `WriteActor` | `src/api/router/merge_queue_router.rs:47-110` |

**Acceptance criteria:**

- [x] `POST /api/v1/merge-queue/add` 按目标 CL 真实 `cl.path` 结合 `Option<Extension<RequestScope>>` 调用 `authorize_http_action(..., ActionEnum::ApproveChangeList)`
- [x] `POST /api/v1/merge-queue/add` 对未知 `cl_link` 按 `GuardResource::UnknownLink` fail-closed（`enforce` 下返回 `403`）
- [x] `enforce` 下无目标路径写权限的调用方请求 `POST /add` 返回 `403`
- [x] `enforce` 下 `POST /add` 被 `403` 拒绝时 `push_queue` 表零新增记录
- [x] `enforce` 下对目标路径（含祖先增量）具 `maintainer` 权限者请求 `POST /add` 放行
- [x] `off` 下请求 `POST /add` 维持放行
- [x] `shadow` 下请求 `POST /add` 维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无登录态请求 `POST /add` 仍先返 `401`
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `POST /merge-queue/add` 授权映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::merge_queue_router::tests'`（新增具名用例 `(new)`：`add_unknown_cl_fail_closed`、`add_enforce_unauthorized_403`、`add_enforce_403_zero_queue_effect`、`add_enforce_maintainer_allow`、`add_off_allows`、`add_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`add_unauth_401`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/merge_queue_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-24`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/merge_queue_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/merge_queue_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 同卡成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `POST /merge-queue/add` 新增 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `merge_queue_router.rs`；新增 `POST /merge-queue/add` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=merge_queue_router POST /add 接入 Cedar ApproveChangeList; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-24; writeset=序列化于 CPS-24; release=REL-CPS-01 plan child; split-from=N/A（拆出 CPS-25、CPS-19）; exception=N/A`

---

### Task CPS-25: `merge_queue_router` `POST /retry/{cl_link}` 接入 Cedar `ApproveChangeList`（自 `CPS-06` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 将 `merge_queue_router.rs` 的单一活动写端点 `POST /api/v1/merge-queue/retry/{cl_link}` 接入按目标 CL `cl.path` 求值的同步 `authorize_http_action(..., ActionEnum::ApproveChangeList)`（已退役 `410` 回归统一归口 `CPS-14` 表面 ⑧）。

**Out of scope:**
- `POST /api/v1/merge-queue/add`（`CPS-06`）与 `decide_queue_execution`（`CPS-19`）
- 已退役的 `DELETE /remove/{cl_link}` `410` 兼容回归（统一归口 `CPS-14` 表面 ⑧）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `POST /retry/{cl_link}` 当前仅验 `WriteActor` | `src/api/router/merge_queue_router.rs:117-280` |

**Acceptance criteria:**

- [x] `POST /api/v1/merge-queue/retry/{cl_link}` 按目标 CL 真实 `cl.path` 结合 `Option<Extension<RequestScope>>` 调用 `authorize_http_action(..., ActionEnum::ApproveChangeList)`
- [x] `POST /api/v1/merge-queue/retry/{cl_link}` 对未知 `cl_link` 按 `GuardResource::UnknownLink` fail-closed（`enforce` 下返回 `403`）
- [x] `enforce` 下无目标路径写权限的调用方请求 `POST /retry/{cl_link}` 返回 `403`
- [x] `enforce` 下 `POST /retry/{cl_link}` 被 `403` 拒绝时 `push_queue` 表零变更
- [x] `enforce` 下对目标路径（含祖先增量）具 `maintainer` 权限者请求 `POST /retry/{cl_link}` 放行
- [x] `off` 下请求 `POST /retry/{cl_link}` 维持放行
- [x] `shadow` 下请求 `POST /retry/{cl_link}` 维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无登录态请求 `POST /retry/{cl_link}` 仍先返 `401`
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `POST /merge-queue/retry/{cl_link}` 授权映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::merge_queue_router::tests'`（新增具名用例 `(new)`：`retry_unknown_cl_fail_closed`、`retry_enforce_unauthorized_403`、`retry_enforce_403_zero_queue_effect`、`retry_enforce_maintainer_allow`、`retry_off_allows`、`retry_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`retry_unauth_401`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/merge_queue_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-06`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/merge_queue_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/merge_queue_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 同卡成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `POST /merge-queue/retry/{cl_link}` 新增 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `merge_queue_router.rs`；新增 `POST /retry/{cl_link}` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=merge_queue_router POST /retry/{cl_link} 接入 Cedar ApproveChangeList; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-06; writeset=序列化于 CPS-06; release=REL-CPS-01 plan child; split-from=CPS-06; exception=N/A`

---

### Task CPS-19: `decide_queue_execution` 与 `push_queue_service.rs:3824` 路径化求值（自 `CPS-06` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 将 `mono_api_service/authz.rs::decide_queue_execution` 改为接受目标 CL 路径参数并调用 `CPS-16` 的唯一共享同步函数 `evaluate_additive_path_action`，同步更新其唯一生产调用方 `src/jupiter/service/push_queue_service.rs:3824` 传入 `cl.path`，并回归验证 `decide_acl_change`（`:48`）显式保持根路径 `"/"`（UN-19）。

**Out of scope:**
- `merge_queue_router.rs` HTTP 入队/重试路由（已由 `CPS-06`/`CPS-25` 完成）
- 改变 `decide_acl_change` 根路径 `"/"` 语义（UN-19）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `decide_queue_execution`（`authz.rs:129-195`）当前无路径参数写死 `"/"`（含 `:185` `shadow` 日志 `resource = "/"`），唯一生产调用方为 `push_queue_service.rs:3824`；既有测试模块为 `merge_queue_execution` 与 `merge_acl_change` | `src/ceres/api_service/mono_api_service/authz.rs:48,129-195,550,1429`；`src/jupiter/service/push_queue_service.rs:3824` |

**Acceptance criteria:**

- [x] `mono_api_service/authz.rs::decide_queue_execution` 增加目标路径参数并调用共享 `evaluate_additive_path_action`
- [x] 唯一生产调用方 `src/jupiter/service/push_queue_service.rs:3824` 向 `decide_queue_execution` 传入目标 CL 真实 `cl.path`
- [x] `enforce` 下根维护者对子路径 CL 的队列执行判定放行
- [x] `enforce` 下子路径维护者对所属子路径 CL 的队列执行判定放行
- [x] `enforce` 下跨兄弟路径无权者或 `reader` 的队列执行判定返回 `QueueExecutionDecision::Freeze`
- [x] `mono_api_service/authz.rs::decide_acl_change`（`:48`）显式保持根路径 `"/"` 零回归（UN-19）
- [x] `shadow` 下 `decide_queue_execution` 输出的 `authz_would_deny` 日志（原 `authz.rs:185`）将 `resource` 字段记录为目标 CL 规范化路径（不再硬编码 `"/"`）
- [x] （ER-06 强制门，不计入 AC 上限）更新 `docs/refactoring/contract.md` 登记 `decide_queue_execution` 路径化契约与 `decide_acl_change` 根路径保留

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'ceres::api_service::mono_api_service::authz::merge_queue_execution'`（新增具名用例 `(new)`：`queue_execution_allows_root_maintainer_on_subpath`、`queue_execution_allows_subpath_maintainer`、`queue_execution_freezes_sibling_or_reader`、`queue_execution_shadow_logs_cl_path_resource`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'ceres::api_service::mono_api_service::authz::merge_acl_change'`（复核 `decide_acl_change` 维持根 `"/"` 零回归，断言非零通过）
- [x] 函数体限定三分支 `rg` 零命中守卫确认 `decide_queue_execution` 内部零 `CedarContext::new` 调用（不误命中 `authz.rs:50` 保留的 `decide_acl_change`）：
  ```bash
  body="$(awk '/^pub fn decide_queue_execution\(/{f=1} f{print} f&&/^}/{exit}' src/ceres/api_service/mono_api_service/authz.rs)"
  [ -n "$body" ] || { echo "ERROR: decide_queue_execution not found"; exit 2; }
  if rg -n 'CedarContext::new' <<< "$body"; then echo "FAIL: CedarContext::new called"; exit 1; else rc=$?; [ "$rc" -eq 1 ] || exit "$rc"; echo "OK: zero hits"; fi
  ```
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/ceres/api_service/mono_api_service/authz.rs src/jupiter/service/push_queue_service.rs`（断言退出码 `0`；验证 `push_queue_service.rs:595` 字段属性后 `:608-625` 生产代码完整受检）

**Dependencies:** `CPS-25`

**Deliverables:** `N/A`

**Implementation write set:** `src/ceres/api_service/mono_api_service/authz.rs`、`src/jupiter/service/push_queue_service.rs`、`docs/refactoring/contract.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/ceres/api_service/mono_api_service/authz.rs`, `src/jupiter/service/push_queue_service.rs`, `docs/refactoring/contract.md`

**Docs and compatibility impact:** 同步 `docs/refactoring/contract.md`；兼容影响：队列执行期与入队期一致支持子路径增量维护者授权，存量根仓行为与 `decide_acl_change` 零变化。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（2 个行为落点 `src/ceres/api_service/mono_api_service/`、`src/jupiter/service/`；2 个生产文件；变更公开队列执行授权签名与路径求值行为，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=decide_queue_execution 与 push_queue_service.rs:3824 路径化求值; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=4/8; landing=2; prod-files=2; scope=M; deps=CPS-25; writeset=序列化于 CPS-25; release=REL-CPS-01 plan child; split-from=CPS-06; exception=N/A`

---

### Task CPS-12: `buck_router` `POST /session/start` 接入 Cedar `EditChangeList`

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 将 `buck_router.rs` 的 `POST /api/v1/buck/session/start` 接入按 `payload.path` 求值的同步 `authorize_http_action(..., ActionEnum::EditChangeList)`，彻底封堵只读用户在 `enforce` 下预建死 Draft CL 与上传会话的缺口（`/file`、`/manifest`、`/complete` 已按 G-09 逐端点拆出至 `CPS-26`/`CPS-27`/`CPS-28`）。

**Out of scope:**
- `/session/{cl_link}/{file,manifest,complete}`：已拆出至 `CPS-26`/`CPS-27`/`CPS-28`
- 修改 `LoginUser` 提取器

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `buck_router.rs:47` 仅验 `LoginUser` 即可预建 Draft CL 与 Buck 会话；`mega_policies.cedar:6-46` 中 `createChangeList` 对 `readers`/公开仓开放，仅 `editChangeList` 限定 `maintainers`/`admins` | `src/api/router/buck_router.rs:20-94`；`src/contract/policy/mega_policies.cedar:6-46` |

**Acceptance criteria:**

- [x] `POST /api/v1/buck/session/start` 按 `payload.path` 结合 `Option<Extension<RequestScope>>` 同步调用 `authorize_http_action(..., ActionEnum::EditChangeList)`
- [x] `enforce` 下无目标路径写权限的调用方请求 `/session/start` 返回 `403`
- [x] `enforce` 下 `/session/start` 被 `403` 拒绝时零 Draft CL 与零上传会话落库
- [x] `enforce` 下对目标路径（含祖先增量）具 `maintainer` 权限者请求 `/session/start` 放行
- [x] `off` 下已登录用户请求 `/session/start` 维持放行
- [x] `shadow` 下已登录用户请求 `/session/start` 维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无 Cookie 登录态请求 `/session/start` 仍先由 `LoginUser` 返回 `401`
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `POST /buck/session/start` `EditChangeList` 映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::buck_router::tests'` `(new)`（新建单测模块，覆盖具名用例 `buck_start_enforce_denies_reader_403`、`buck_start_enforce_403_no_dead_session`、`buck_start_enforce_allows_maintainer`、`buck_start_enforce_allows_ancestor_maintainer`、`buck_start_off_allows`、`buck_start_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`buck_start_unauth_401`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/buck_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-19`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/buck_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/buck_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 同卡成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `/session/start` 新增 `EditChangeList` `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `buck_router.rs`；新增 `/buck/session/start` `EditChangeList` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=buck_router POST /session/start 接入 Cedar EditChangeList; recovery=单提交 revert; complete=yes; self-contained=yes; AC=7/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-19; writeset=序列化于 CPS-19; release=REL-CPS-01 plan child; split-from=N/A（拆出 CPS-26、CPS-27、CPS-28）; exception=N/A`

---

### Task CPS-26: `buck_router` `POST /session/{cl_link}/file` 接入 Cedar `EditChangeList`（自 `CPS-12` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 将 `buck_router.rs` 的 `POST /api/v1/buck/session/{cl_link}/file` 接入按目标 CL `cl.path` 求值的同步 `authorize_http_action(..., ActionEnum::EditChangeList)`，确保 `403` 在获取上传 permit（`:157`）与 `to_bytes`（`:208`）读体前中止。

**Out of scope:**
- `/session/start`（`CPS-12`）、`/manifest`（`CPS-27`）、`/complete`（`CPS-28`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `upload_file` handler（`:128-256`）在 `:157` 获取上传 permit、在 `:208` 调 `to_bytes` 读体，当前无 Cedar 授权 | `src/api/router/buck_router.rs:128-256` |

**Acceptance criteria:**

- [x] `POST /api/v1/buck/session/{cl_link}/file` 按目标 CL 真实 `cl.path` 结合 `Option<Extension<RequestScope>>` 同步调用 `authorize_http_action(..., ActionEnum::EditChangeList)`
- [x] `POST /api/v1/buck/session/{cl_link}/file` 对未知 `cl_link` 按 `GuardResource::UnknownLink` fail-closed（`enforce` 下返 `403`）
- [x] `enforce` 下无权用户在获取上传 permit（`:157`）之前中止并返回 `403`
- [x] `enforce` 下无权用户在调用 `to_bytes`（`:208`）读体之前中止（零对象写入副作用）
- [x] `enforce` 下对目标路径（含祖先增量）具 `maintainer` 权限者上传文件放行
- [x] `off` 下既有文件上传流程维持放行
- [x] `shadow` 下既有文件上传流程维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无 Cookie 登录态请求仍先由 `LoginUser` 返回 `401`
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `POST /buck/session/{cl_link}/file` `EditChangeList` 映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::buck_router::tests'`（新增具名用例 `(new)`：`buck_file_enforce_403_aborts_before_permit`、`buck_file_enforce_403_aborts_before_body_read`、`buck_file_unknown_cl_fail_closed`、`buck_file_enforce_allows_maintainer`、`buck_file_off_allows`、`buck_file_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`buck_file_unauth_401`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/buck_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-12`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/buck_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/buck_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 同卡成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `/file` 新增 permit/读体前 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `buck_router.rs`；新增 `/buck/session/{cl_link}/file` permit/读体前 `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=buck_router POST /session/{cl_link}/file 接入 Cedar EditChangeList; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-12; writeset=序列化于 CPS-12; release=REL-CPS-01 plan child; split-from=CPS-12; exception=N/A`

---

### Task CPS-27: `buck_router` `POST /session/{cl_link}/manifest` 接入 Cedar `EditChangeList`（自 `CPS-12` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 将 `buck_router.rs` 的 `POST /api/v1/buck/session/{cl_link}/manifest` 接入按目标 CL `cl.path` 求值的同步 `authorize_http_action(..., ActionEnum::EditChangeList)`。

**Out of scope:**
- `/session/start`（`CPS-12`）、`/file`（`CPS-26`）、`/complete`（`CPS-28`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `upload_manifest` handler（`:95-127`）仅验 `LoginUser`，当前无 Cedar 授权 | `src/api/router/buck_router.rs:95-127` |

**Acceptance criteria:**

- [x] `POST /api/v1/buck/session/{cl_link}/manifest` 按目标 CL 真实 `cl.path` 结合 `Option<Extension<RequestScope>>` 同步调用 `authorize_http_action(..., ActionEnum::EditChangeList)`
- [x] `POST /api/v1/buck/session/{cl_link}/manifest` 对未知 `cl_link` 按 `GuardResource::UnknownLink` fail-closed（`enforce` 下返 `403`）
- [x] `enforce` 下无目标路径写权限的调用方请求 `/manifest` 返回 `403`
- [x] `enforce` 下 `/manifest` 被 `403` 拒绝时零 manifest 状态落库
- [x] `enforce` 下对目标路径（含祖先增量）具 `maintainer` 权限者请求 `/manifest` 放行
- [x] `off` 下既有 `/manifest` 流程维持放行
- [x] `shadow` 下既有 `/manifest` 流程维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无 Cookie 登录态请求 `/manifest` 仍先由 `LoginUser` 返回 `401`
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `POST /buck/session/{cl_link}/manifest` `EditChangeList` 映射

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::buck_router::tests'`（新增具名用例 `(new)`：`buck_manifest_enforce_denies_unauthorized_403`、`buck_manifest_enforce_403_zero_state_write`、`buck_manifest_unknown_cl_fail_closed`、`buck_manifest_enforce_allows_maintainer`、`buck_manifest_off_allows`、`buck_manifest_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`buck_manifest_unauth_401`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/buck_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-26`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/buck_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/buck_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 同卡成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 `/manifest` 新增 `403`（默认 `off` 零变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `buck_router.rs`；新增 `/manifest` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=buck_router POST /session/{cl_link}/manifest 接入 Cedar EditChangeList; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-26; writeset=序列化于 CPS-26; release=REL-CPS-01 plan child; split-from=CPS-12; exception=N/A`

---

### Task CPS-28: `buck_router` `POST /session/{cl_link}/complete` 接入 Cedar `EditChangeList`（自 `CPS-12` 拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 将 `buck_router.rs` 的 `POST /api/v1/buck/session/{cl_link}/complete` 接入按目标 CL `cl.path` 求值的同步 `authorize_http_action(..., ActionEnum::EditChangeList)`，并成对同步 `docs/manual/authz{,.en}.md` 登记 Buck 全部 4 条写路由映射。

**Out of scope:**
- `/session/start`（`CPS-12`）、`/file`（`CPS-26`）、`/manifest`（`CPS-27`）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `complete_session` handler（`:258-272`）仅验 `LoginUser` 即可完成 Git 提交，当前无 Cedar 授权 | `src/api/router/buck_router.rs:258-272` |

**Acceptance criteria:**

- [x] `POST /api/v1/buck/session/{cl_link}/complete` 按目标 CL 真实 `cl.path` 结合 `Option<Extension<RequestScope>>` 同步调用 `authorize_http_action(..., ActionEnum::EditChangeList)`
- [x] `POST /api/v1/buck/session/{cl_link}/complete` 对未知 `cl_link` 按 `GuardResource::UnknownLink` fail-closed（`enforce` 下返 `403`）
- [x] `enforce` 下无目标路径写权限的调用方请求 `/complete` 返回 `403`
- [x] `enforce` 下 `/complete` 被 `403` 拒绝时零 Git 提交副作用
- [x] `enforce` 下对目标路径（含祖先增量）具 `maintainer` 权限者完成全流程 `/start → /manifest → /file → /complete` 成功
- [x] `off` 下既有 `/complete` 流程维持放行
- [x] `shadow` 下既有 `/complete` 流程维持放行（`authz_would_deny` 日志由 `CPS-10` 统一输出）
- [x] 无 Cookie 登录态请求 `/complete` 仍先由 `LoginUser` 返回 `401`
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 登记 `buck_router` 全部 4 条写路由均按 `EditChangeList` 授权及防死会话设计说明

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::buck_router::tests'`（新增具名用例 `(new)`：`buck_complete_enforce_denies_unauthorized_403`、`buck_complete_enforce_403_zero_commit`、`buck_complete_unknown_cl_fail_closed`、`buck_complete_enforce_e2e_maintainer_succeeds`、`buck_complete_off_allows`、`buck_complete_shadow_reader_allows`［以 `reader` 主体调用并捕获 `authz_would_deny` 确认路由接线］、`buck_complete_unauth_401`，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::'`（含 OpenAPI 回归，配合运行时 `/api/openapi.json` 核验）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/router/buck_router.rs`（断言退出码 `0`）

**Dependencies:** `CPS-27`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/router/buck_router.rs`、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/router/buck_router.rs`, `docs/manual/authz.md`, `docs/manual/authz.en.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md`；兼容影响：review `enforce` 下 Buck 全部 4 条写路由均要求 `EditChangeList`（默认 `off` 零变化，纳入 `CPS-14` 表面 ⑦ 审计）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/router/`；1 个生产文件 `buck_router.rs`；新增 `/complete` `403` 契约，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=buck_router POST /session/{cl_link}/complete 接入 Cedar EditChangeList; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=3/8; landing=1; prod-files=1; scope=M; deps=CPS-27; writeset=序列化于 CPS-27; release=REL-CPS-01 plan child; split-from=CPS-12; exception=N/A`

---

### Task CPS-07: `ensure_admin` 全仓 6 域 23 处路由统一收口至根仓 Cedar `AddAdmin`

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 在 `src/api/api_common/group_permission.rs` 拆出 `ensure_admin_with_scope(state, user, scope)` 并令现有 `ensure_admin(state, user)` 默认委托 `RequestScope::Unconstrained`，在不破坏 23 处调用签名的前提下将全仓 6 个管理路由域——18 处 `LoginUser`（`admin_router` 3、`group_router` 9、`push_queue_router` 6）与 5 处 `WriteActor`（`repo_router` 1、`commit_router` 1 `PUT /commits/{sha}/binding`、`webhook_router` 3 含只读 `GET /webhooks`）——在 `enforce` 下统一收口至根仓 Cedar `AddAdmin`，并在 6 个路由文件各自的 `#[cfg(test)]` 模块补齐三态回归。

**Out of scope:**
- 修改 `config/config-review.toml` 默认 `cedar.enforcement = "off"`
- 逐一改写 23 处既有 `ensure_admin` 路由函数签名（Bot 路由及 5 处 `WriteActor` 管理路由由 Plan B 白名单硬禁，已在 `DEP-CPS-02` 明确移交）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `ensure_admin`（`group_permission.rs:9`）经 `check_is_admin`（`admin_ops.rs:31-60`）→ `AdminResolver::from_entity_store` → `extract_admin_usernames`（`entitystore.rs:277`）仅查直属 `UserGroup::"admin"`，全仓共 23 处调用分布在 6 个路由模块（其中 5 处为 `WriteActor`：`commit_router.rs:40-41,58` `PUT /commits/{sha}/binding`、`repo_router.rs:38`、`webhook_router.rs:104,157,185`）；`group_router.rs` 无 `mod tests`，其余 5 个路由 `mod tests` 当前均无 `off`/`shadow`/`enforce` 用例 | `src/api/api_common/group_permission.rs:9`；`src/api/router/{admin,group,push_queue,repo,commit,webhook}_router.rs` |

**Acceptance criteria:**

- [x] `group_permission.rs` 公开提供 `pub async fn ensure_admin_with_scope(state, user, scope: &RequestScope)`
- [x] 既有 `ensure_admin(state, user)` 委托 `ensure_admin_with_scope(..., &RequestScope::Unconstrained)`
- [x] `enforce` 下 `ensure_admin_with_scope` 对根仓直接/传递/自定义 `admins` 组成员经 `authorize_http_action(..., ActionEnum::AddAdmin, &GuardResource::Path("/"), scope)` 放行
- [x] `enforce` 下 `ensure_admin_with_scope` 对非根仓 `admins` 成员输入类（含子仓管理员与普通用户）返回 `403`
- [x] `enforce` 下 `ensure_admin_with_scope` 在 `SharedEntityStore` 根快照不可用时 fail-closed 返回 `403`
- [x] `enforce` 下 `ensure_admin_with_scope` 对不覆盖 `(AddAdmin, "/")` 的 `RequestScope::Restricted` 返回 `403`
- [x] `off` 下维持既有 `check_is_admin` 判定零回归
- [x] `shadow` 下维持既有 `check_is_admin` 放行/拒绝判定不变（经 `CPS-10` 共享 `authorize_http_action` 触发分歧观测）
- [x] （ER-06 强制门，不计入 AC 上限）成对同步 `docs/manual/authz.md`、`docs/manual/authz.en.md` 与 `docs/refactoring/contract.md` 登记全部 6 域 23 处管理路由（注明 18 处 `LoginUser` 与 5 处 `WriteActor`）在 `enforce` 下统一收口至根仓 `AddAdmin` 的语义

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::api_common::group_permission::tests'` `(new)`（覆盖 `ensure_admin_with_scope` 三态、自定义根管理员组、子仓管理员拒绝、缺快照/缺根 `403` 与 `Restricted` scope 拒绝，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::admin_router::tests'`（在 `admin_router::tests` 新增 `(new)` 3 处调用 `off`/`shadow`/`enforce` 三态回归用例，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::group_router::tests'` `(new)`（新建 `group_router` 单测模块覆盖 9 处 `ensure_admin` 调用三态回归，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::push_queue_router::tests'`（在 `push_queue_router::tests` 新增 `(new)` 6 处调用三态回归用例，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::repo_router::tests'`（在 `repo_router::tests` 新增 `(new)` `POST /clone`（`WriteActor`）三态回归用例，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::commit_router::tests'`（在 `commit_router::tests` 新增 `(new)` `PUT /commits/{sha}/binding`（`WriteActor`，`commit_router.rs:40-41,58`）三态回归用例，断言非零通过）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::webhook_router::tests'`（在 `webhook_router::tests` 新增 `(new)` `POST /webhooks`、`DELETE /webhooks/{id}` 与只读 `GET /webhooks`（`WriteActor`）三态回归用例，断言非零通过）
- [x] 按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫全文件模式，传入 `src/api/api_common/group_permission.rs`（断言退出码 `0`）

**Dependencies:** `CPS-28`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/api_common/group_permission.rs`、`src/api/router/admin_router.rs`（仅扩展 `#[cfg(test)] mod tests`，无生产改动）、`src/api/router/group_router.rs`（仅新增 `#[cfg(test)] mod tests`，无生产改动）、`src/api/router/push_queue_router.rs`（仅扩展 `#[cfg(test)] mod tests`，无生产改动）、`src/api/router/repo_router.rs`（仅扩展 `#[cfg(test)] mod tests`，无生产改动）、`src/api/router/commit_router.rs`（仅扩展 `#[cfg(test)] mod tests`，无生产改动）、`src/api/router/webhook_router.rs`（仅扩展 `#[cfg(test)] mod tests`，无生产改动）、`docs/manual/authz.md`、`docs/manual/authz.en.md`、`docs/refactoring/contract.md`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/api_common/group_permission.rs`, `src/api/router/{admin,group,push_queue,repo,commit,webhook}_router.rs` (`#[cfg(test)]` only), `docs/manual/authz.md`, `docs/manual/authz.en.md`, `docs/refactoring/contract.md`

**Docs and compatibility impact:** 成对同步 `docs/manual/authz{,.en}.md` 与 `docs/refactoring/contract.md`；兼容影响：仅在 `cedar.enforcement = "enforce"` 下将全部 6 域 23 处 `ensure_admin` 路由统一至根仓 Cedar `AddAdmin`（`off`/`shadow` 维持旧判定，纳入 `CPS-14` 表面 ④/⑥ 审计）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `Inherited`

**Estimated scope:** `M`（1 个行为落点 `src/api/api_common/`；1 个生产文件 `group_permission.rs`，6 个路由文件仅改/新增 `#[cfg(test)]` 按 G-04 不计生产文件；变更全仓 23 处管理路由在 `enforce` 下的公开授权行为，按 G-04 定级 `M`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=ensure_admin 全仓 6 域 23 处路由统一收口至根仓 Cedar AddAdmin; recovery=单提交 revert; complete=yes; self-contained=yes; AC=8/8; VER=8/8; landing=1; prod-files=1; scope=M; deps=CPS-28; writeset=序列化于 CPS-28; release=REL-CPS-01 plan child; split-from=N/A; exception=N/A`

---

### Task CPS-30: 表面 ⑧ review 形态 `POST /api/v1/path/provision` 真实 HTTP `404` 回归测试（自 `CPS-14` 前置拆出）

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`（G-12 成员卡，已由 `CPS-08` `v0.45.3` 双仓配对发布与全部 D 门全绿覆盖，经 `CPS-09` 终态收口）

**Description:** 为 `ADR-CPS-04` 表面 ⑧ 补齐真实 HTTP 级 `404` 回归门禁：在 `src/api/api_router.rs` 的 `#[cfg(test)] mod tests` 中参照既有 `/api/v1/bots/1/tokens` 404 测试模式（测试函数 `api_router.rs:202-238`，状态构造 `:204-217`，`oneshot` `:219-238`：`Storage::mock()` + `OpenApiRouter::new().nest("/api/v1", routers_for(PushPolicy::Review))`）新增 `review_path_provision_returns_404`，向真实 review 路由树发送 HTTP `POST /api/v1/path/provision` 请求并断言响应状态码等于 `StatusCode::NOT_FOUND`（`404`），供独立审计卡 `CPS-14` VER4 直接引用。（G-02 / GC-01 独立成卡合规说明：被保护的 review 未挂载 `/path/provision` 属既有 `plan-20260923` ADR-FU-05 独立 API 切面［对应 `plan-template.md:416` G-02 例外］，本计划无对应生产实现卡可并回且 `CPS-14` 为只读 `audit` 卡不可写 Rust 代码，按 G-04 仅触及 `#[cfg(test)]` 记为 `landing=0; prod-files=0`。）

**Out of scope:**
- 不修改任何生产路由注册或 handler 逻辑（仅 `#[cfg(test)] mod tests`）
- 不修改 `storage_only_routers` 对 `/path/provision` 的挂载（已由 `preview_router::tests::path_provision_is_storage_only` 守卫）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `preview_router.rs:733-741` `path_provision_is_storage_only` 仅核验 OpenAPI 路由列表不含 `/path/provision`，未发送真实 HTTP 请求断言 `404`；`api_router.rs:202-238`（状态构造 `:204-217`，`oneshot` `:219-238`）已具备零 DB 依赖的 `routers_for(PushPolicy::Review)` `oneshot` `404` 断言模式 | `src/api/router/preview_router.rs:733-741`；`src/api/api_router.rs:202-238` |

**Acceptance criteria:**

- [x] `src/api/api_router.rs` `#[cfg(test)] mod tests` 新增 `review_path_provision_returns_404`，向 `OpenApiRouter::new().nest("/api/v1", routers_for(PushPolicy::Review))` 发送真实 HTTP `POST /api/v1/path/provision` 请求并断言响应状态码为 `StatusCode::NOT_FOUND`（`404`）
- [x] 既有 `api::api_router::tests`（含 `/api/v1/bots/1/tokens` `404` 回归用例）全部通过零回归
- [x] 既有 `preview_router::tests::path_provision_is_storage_only` OpenAPI 路由表隔离用例保持零回归

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'api::api_router::tests'`（同时运行新增 `(new)` `review_path_provision_returns_404` 真实 HTTP `oneshot` `404` 与既有 `/api/v1/bots/1/tokens` `404` 回归用例，断言 ≥ 2 passed）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::preview_router::tests::path_provision_is_storage_only'`（复核 OpenAPI 路由表隔离零回归，断言 `1 passed`）
- [x] 本地提交前按「Verification 判定口径」执行全局 `GC-11` 词法 panic 守卫增量模式，传入 `--diff-base "$CARD_BASE" src/api/api_router.rs`（断言退出码 `0`；既有 `:156,:180` 无关生产 `.unwrap()` 按 GC-13 不夹带重构）

**Dependencies:** `CPS-07`

**Deliverables:** `N/A`

**Implementation write set:** `src/api/api_router.rs`、`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `src/api/api_router.rs`

**Docs and compatibility impact:** `N/A`（仅新增测试守卫，无生产代码或公开行为变化）。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `N/A`

**Estimated scope:** `S`（按 G-04 `plan-template.md:431-433` 本卡仅在 `src/api/api_router.rs` `#[cfg(test)] mod tests` 新增回归测试、零生产路由/handler 改动，计 `landing=0; prod-files=0`）

**Version increment:** `N/A`

**Release boundary:** `plan release child of REL-CPS-01`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=implementation; axis=表面 ⑧ review 形态 POST /api/v1/path/provision 真实 HTTP 404 回归测试; recovery=单提交 revert; complete=yes; self-contained=yes; AC=3/8; VER=3/8; landing=0; prod-files=0; scope=S; deps=CPS-07; writeset=序列化于 CPS-07; release=REL-CPS-01 plan child; split-from=CPS-14; exception=N/A`

---

### Task CPS-14: `ADR-CPS-04` 8 表面兼容审计与 `config-review.toml` 正向配置校验（自 `CPS-08` 拆出）

**Task type:** `audit`

**Lifecycle / Acceptance:** `done` / `complete`（发版前独立 8 表面兼容审计卡 `no-release`，已由 `CPS-08` `v0.45.3` 消费并经 `CPS-09` 终态收口）

**Description:** 在 27 张代码成员卡全部完成本地验收后、`CPS-08` 版本递增前，逐项执行 `ADR-CPS-04` 8 个表面的旧/新行为书面兼容性审计，正向验证 `config/config-review.toml` 保持 `enforcement = "off"` 并通过 `config validate`，汇总书面确认 `REL-CPS-01` 适用 `patch` 版本增量（任一表面不满足则立即阻断 `CPS-08`）。

**Out of scope:**
- 不修改任何 Rust 源码、`Cargo.toml`、`Cargo.lock` 或配置值
- 不推送分支/tag 或创建 GitHub Release（由 `CPS-08` 承接）

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `cli.rs:357-363` 与 `commands/config.rs:139-160` 将 `--config` 定义在顶层命令上，`config validate` 须按 `cargo run -p mega2 -- --config config/config-review.toml config validate` 调用 | `src/cli.rs:357-363`；`src/commands/config.rs:139-160`；`config/config-review.toml:309` |
| `ADR-CPS-04` 定义 8 个必须逐项出具书面旧/新对比与影响评估的兼容表面（含 `BaselineArtifact`/`RoleProjection` 反序列化与历史含子仓基线 `Match` 伴随非空 `role_differences`、`ensure_admin` 5 处 `WriteActor` + 18 处 `LoginUser`、`artifacts` 双重编码、`buck_router` `EditChangeList` 与 `/path/provision` `404`） | 本计划 `ADR-CPS-04`；`src/contract/policy/authz_audit.rs:79-104,422-456`；`src/commands/authz_audit.rs:277-278`；`src/api/router/preview_router.rs:733-741` |

**Acceptance criteria:**

- [x] 出具 `ADR-CPS-04` 表面 ① 书面兼容审计（已有 `off`/`shadow`/`enforce` 部署行为变化）
- [x] 出具 `ADR-CPS-04` 表面 ② 书面兼容审计（`/.mega_cedar.json` `repos` 主动校验缺失/非法 `euid`、`/` 开头 EUID 校验与遗留非 `/` EUID 告警跳过）
- [x] 出具 `ADR-CPS-04` 表面 ③ 书面兼容审计（`RoleProjection` `#[serde(default)]` 历史反序列化兼容与历史含非根基线出现 `DiffVerdict::Match` 伴随 `role_differences`/`closure_count` 变化的运维说明评估）
- [x] 出具 `ADR-CPS-04` 表面 ④ 书面兼容审计（`ensure_admin` 全仓 6 域 23 处路由在 `enforce` 切至根仓 `AddAdmin`，`off`/`shadow` 保持旧判定）
- [x] 出具 `ADR-CPS-04` 表面 ⑤ 书面兼容审计（`artifacts_router` 移除二次解码在 review 与 `trunk` 对非法与双重编码改返 `400`，合法单次编码与 `artifact_sets.repo` 无前导 `/` 键零变化）
- [x] 出具 `ADR-CPS-04` 表面 ⑥ 书面兼容审计（`/cl/*` 维持 `OptionalSessionUser`/`LoginUser`，各写门与 23 处 `ensure_admin`——逐一列明 5 处 `WriteActor` 与 18 处 `LoginUser`——均维持先 `401` 后 `403`）
- [x] 出具 `ADR-CPS-04` 表面 ⑦ 书面兼容审计（`buck_router` 4 条写路由均按 `EditChangeList` 在 `enforce` 新增 `403`，`off`/`shadow` 零变化）
- [x] 出具 `ADR-CPS-04` 表面 ⑧ 书面兼容审计（退役 `merge-queue` `/cancel-all` 与 `/remove/{cl_link}` 维持 `410`，review 未挂载 `/path/provision` 维持 `404`）
- [x] 汇总 8 表面审计结论，书面确认 `REL-CPS-01` 适用 `patch` 版本增量（任一表面不满足则阻断 `CPS-08`，先修设计或取得用户 `minor` 决策）
- [x] `config/config-review.toml` 正向断言保持 `enforcement = "off"`
- [x] `config/config-review.toml` 通过 `cargo run -p mega2 -- --config config/config-review.toml config validate` 校验

**Verification:**

- [x] `rg -q '^\s*enforcement\s*=\s*"off"\s*$' config/config-review.toml`（正向配置断言）
- [x] `cargo run -p mega2 -- --config config/config-review.toml config validate`（配置校验单门，注意 `--config` 位于顶层）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::push_queue_router::tests::tp06_gone_handlers_return_410'`（复核表面 ⑧ 已退役的 `POST /merge-queue/cancel-all` 与 `DELETE /merge-queue/remove/{cl_link}` 真实 HTTP `oneshot` 维持 `410 Gone` 零回归，源码见 `push_queue_router.rs:376-409`，断言 `1 passed`）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::api_router::tests::review_path_provision_returns_404'`（复核表面 ⑧ review 形态真实 HTTP `oneshot` 发送 `POST /api/v1/path/provision` 维持 `404 NOT_FOUND` 零回归，由 `CPS-30` 新增，断言 `1 passed`）
- [x] `source .env.test && cargo test -p mega2 --lib 'api::router::preview_router::tests::path_provision_is_storage_only'`（复核表面 ⑧ OpenAPI 路由表隔离：`storage_only_routers()` 注册 `/path/provision` 而 review `routers()` 未注册，源码见 `preview_router.rs:733-741`，断言 `1 passed`）
- [x] 核对 `ADR-CPS-04` 全部 8 表面旧/新行为对比与 `patch` 结论已写入本计划「实施证据汇总」`CPS-14` 行

**Dependencies:** `CPS-30`

**Deliverables:** `docs/plan/plan-20261201-cedar-path-scope-authz.md`（`ADR-CPS-04` 8 表面书面兼容审计记录）

**Implementation write set:** `docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `N/A`

**Files likely touched:** `docs/plan/plan-20261201-cedar-path-scope-authz.md`, `docs/plan/plan-status.md`, `docs/plan/README.md`

**Docs and compatibility impact:** 产出 `ADR-CPS-04` 8 表面书面兼容性审计结论供 `CPS-08` 消费；无产品代码改动。

**Rollback mode:** `revert`

**Migration and rollback:** `Inherited`

**Security and privacy:** `Inherited`

**Performance budget:** `N/A`

**Estimated scope:** `S`（0 生产代码文件；纯发版前 8 表面兼容审计与配置校验）

**Version increment:** `N/A`

**Release boundary:** `no-release`

**C/D coverage from:** `CPS-08`

**Granularity:** `type=audit; axis=ADR-CPS-04 8 表面兼容审计、退役 410/未挂载 404 回归与 config-review.toml 正向配置校验; recovery=单提交 revert; complete=yes; self-contained=yes; AC=11/20; VER=6/20; landing=0; prod-files=0; scope=S; deps=CPS-30; writeset=序列化于 CPS-30; release=no-release; split-from=CPS-08（拆出 CPS-30）; exception=N/A`

---

### Task CPS-08: `REL-CPS-01` 唯一双仓 `patch` 发布与 D 门验收

**Task type:** `release`

**Lifecycle / Acceptance:** `done` / `complete`（`v0.45.3` 双仓配对发布：`mega2@cf609cccb213` `repository-gates.yml` `47410794937` / `mono-engine-deploy.yml` `47410794939` / `docker.yml` `47453208033` 全绿；`megaui@3f33e7690d35` `ci.yml` `47002280303` / `docker.yml` `47453225616` 全绿；双仓标注 tag 两步解引用与人工 Release 已核）

**Description:** 在 `CPS-14` 8 表面兼容审计确认 `patch` 足够且满足 `DEP-CPS-03` 后，严格按 ER-04 C 与 ER-08 顺序独占执行一次双仓同版本 `patch` 发布（先做 ER-08 parity 预检并 bump 版本面 → 在 bump 后最终待提交树上跑通三门/双 build/双 OpenAPI → ER-05/ER-07 提交推送 `origin/main` → 冻结两仓绿灯 SHA → 两段循环预检 + 创建两仓本地标注 tag + Libra peel → 推 tag + 远端两步解引用 + 两仓人工 GitHub Release + 全部远端 D 门绿灯；8 表面兼容审计已拆出至 `CPS-14`）。

**Out of scope:**
- 不引入任何新产品代码逻辑（仅版本面与发布记账）
- 8 表面兼容审计与 `config validate`：已由 `CPS-14` 完成
- 登记全部 D 门绿灯后的终态收口：由组外终态卡 `CPS-09` 承接

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 版本面唯一为根 `Cargo.toml`（`0.45.0`）；`docker.yml` `release-gate` 校验 `gitmono-dev/megaui` 同名 tag 与 `ci.yml` 绿灯；标注 tag 须两步 `gh api` 解引用核对目标提交 SHA | `Cargo.toml`；`.github/workflows/docker.yml:17-37`；`../megaui/AGENTS.md:43` |

**Acceptance criteria:**

（按 `plan-template.md` `v2.6` G-03 与 ER-04 C `:289`、ER-08 `:326`，以下通用双仓发布流程为全局强制门、不重复计入本卡 G-03 AC 上限，但必须按严格先后顺序执行并登记「实施证据汇总」：
- **① ER-08 parity 预检并先递增版本面：** 开工先执行 `rg -n '^version' Cargo.toml` 与 `rg -l '^\[package\]' --glob '**/Cargo.toml'` 重新核对全仓版本面数量与一致性，核验 `CPS-14` `patch` 结论后仅递增根 `Cargo.toml` `version`（`patch + 1`），由 Cargo 工具链自动刷新 `Cargo.lock`（禁止手改 `Cargo.lock`）；
- **② 在 bump 后最终待提交树跑通完整 C 门：** `cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`source .env.test && cargo test --all`、`cargo build`、`cargo build --tests` 与 review/storage-only 双形态运行时 `/api/openapi.json` 核验；
- **③ 提交与推送 `origin/main`：** 取得本卡 ER-05 `PASS`，经 ER-07 `gpgsig` + `Signed-off-by` 双校验签名提交并推送 `mega2` `origin/main`；等待 `mega2` `origin/main` 远端门绿灯且确认 `DEP-CPS-03` `megaui` `main` 绿灯，冻结 `MEGA2_VERIFIED_SHA` 与 `MEGAUI_VERIFIED_SHA`；
- **④ 两段循环预检与本地标注 tag 创建 + Libra 解引用：** 按下方 ER-04 脚本先全量验两仓读权限与远端 `commits/main == *_VERIFIED_SHA`，再全量验两仓远端无同名 tag（精确 `HTTP 404`），随后在两仓本地创建标注 tag `v${VERSION}` 并用 Libra `rev-parse` 解引用断言 `head_sha == expected_sha`、`tag_obj != peeled`、`peeled == expected_sha`，最后再推送两仓 tag。

以下 9 条为本卡特有的单仓单谓词 AC：）

- [x] 根 `Cargo.toml` 版本面完成唯一一次 `patch + 1` 递增（`Cargo.lock` 仅由 Cargo 工具链刷新）
- [x] `mega2` 最终发布提交在 `origin/main` 触发的 `.github/workflows/repository-gates.yml` 工作流运行取得 `conclusion = "success"`
- [x] `mega2` 最终发布提交在 `origin/main` 触发的 `.github/workflows/mono-engine-deploy.yml` 工作流运行取得 `conclusion = "success"`
- [x] `gitmono-dev/mega2` 推送 `v<version>` 后两步 `gh api` 解引用目标提交 SHA 严格等于 `MEGA2_VERIFIED_SHA`（不一致立即取消两仓 `docker.yml`、禁建 Release 并前滚）
- [x] `gitmono-dev/megaui` 推送 `v<version>`（已满足 `DEP-CPS-03`）后两步 `gh api` 解引用目标提交 SHA 严格等于 `MEGAUI_VERIFIED_SHA`（不一致立即取消两仓 `docker.yml`、禁建 Release 并前滚）
- [x] `gitmono-dev/mega2` 已创建人工撰写的标准 GitHub Release `v<version>`（禁用 `--generate-notes`；人工核对归 ER-05）
- [x] `gitmono-dev/megaui` 已创建人工撰写的标准 GitHub Release `v<version>`（禁用 `--generate-notes`；人工核对归 ER-05）
- [x] `gitmono-dev/mega2` 在 `v<version>` 触发的 `.github/workflows/docker.yml` 工作流运行取得 `conclusion = "success"`（不可延期）
- [x] `gitmono-dev/megaui` 在 `v<version>` 触发的 `.github/workflows/docker.yml` 工作流运行取得 `conclusion = "success"`（先推一方 `release-gate` 仅因对端 tag 未到失败时于对端推完后重跑；不可延期）

**Verification:**

（ER-04 / ER-08 全局门按序执行并写入「实施证据汇总」，不重复计入本卡 G-03 VER：bump 前执行 `rg -n '^version' Cargo.toml` 与 `rg -l '^\[package\]' --glob '**/Cargo.toml'` 核对版本面；bump 后最终待提交树执行 `fmt`/`clippy`/`source .env.test && cargo test --all`/`cargo build`/`cargo build --tests` + 双形态 `/api/openapi.json`；推 tag 前执行下方 ER-04 ④ 两段预检 + 创建两仓本地标注 tag + Libra peel 命令：
```bash
set -euo pipefail
VERSION="<待发布版本号，例如 0.45.1>"
MEGA2_VERIFIED_SHA="<mega2 已通过 main 质量门的提交 SHA>"
MEGAUI_VERIFIED_SHA="<megaui 已通过 main 质量门的提交 SHA>"
# ④-1a 先全量确认两仓读权限且远端 main 仍指向各自冻结绿灯 SHA
for pair in "gitmono-dev/mega2:${MEGA2_VERIFIED_SHA}" "gitmono-dev/megaui:${MEGAUI_VERIFIED_SHA}"; do
  repo="${pair%%:*}"; expected_sha="${pair#*:}"
  [ "$(gh api "repos/${repo}" --jq '.full_name')" = "${repo}" ] || { echo "ERROR: cannot access ${repo}"; exit 1; }
  remote_main="$(gh api "repos/${repo}/commits/main" --jq '.sha')"
  [ "$remote_main" = "$expected_sha" ] || { echo "FAIL (${repo}): remote main ${remote_main} != verified ${expected_sha}"; exit 1; }
done
# ④-1b 再全量确认两仓远端尚无同名 tag（严格区分 HTTP 404 与网络/鉴权失败）
for repo in gitmono-dev/mega2 gitmono-dev/megaui; do
  out="$(gh api -i "repos/${repo}/git/ref/tags/v${VERSION}" 2>&1 || true)"
  code="$(printf '%s\n' "$out" | awk '/^HTTP\//{print $2; exit}')"
  [ "$code" = "404" ] || { echo "FAIL/ERROR (${repo}): expected HTTP 404, got '${code:-network/auth error}'"; exit 1; }
done
# ④-2 两仓创建本地标注 tag 并经 Libra 解引用核对目标提交严格等于各自冻结绿灯 SHA
for pair in ".:${MEGA2_VERIFIED_SHA}" "../megaui:${MEGAUI_VERIFIED_SHA}"; do
  dir="${pair%%:*}"; expected_sha="${pair#*:}"
  head_sha="$(cd "$dir" && libra rev-parse --verify HEAD)"
  [ "$head_sha" = "$expected_sha" ] || { echo "FAIL ($dir): HEAD ${head_sha} != verified ${expected_sha}"; exit 1; }
  (cd "$dir" && libra tag -a "v${VERSION}" -m "Release v${VERSION}")
  tag_obj="$(cd "$dir" && libra rev-parse --verify "refs/tags/v${VERSION}")"
  peeled="$(cd "$dir" && libra rev-parse --verify "refs/tags/v${VERSION}^{commit}")"
  [ "$tag_obj" != "$peeled" ] && [ "$peeled" = "$expected_sha" ] || { echo "FAIL ($dir): annotated tag peel mismatch"; exit 1; }
done
```
以下登记本卡特有的 9 项单仓单门 VER：）

- [x] 核对根 `Cargo.toml` 版本面递增与 Cargo 工具链刷新 `Cargo.lock` 的 diff 记录
- [x] `gitmono-dev/mega2` `origin/main` 远端门 `.github/workflows/repository-gates.yml` 工作流 `conclusion = "success"` run ID 核对记录
- [x] `gitmono-dev/mega2` `origin/main` 远端门 `.github/workflows/mono-engine-deploy.yml` 工作流 `conclusion = "success"` run ID 核对记录
- [x] `gitmono-dev/mega2` 推后远端标注 tag 两步解引用核对命令与结果（`tag_sha=$(gh api repos/gitmono-dev/mega2/git/ref/tags/v<version> --jq '.object.sha') && gh api repos/gitmono-dev/mega2/git/tags/$tag_sha --jq '.object.sha'` 严格等于 `MEGA2_VERIFIED_SHA`）
- [x] `gitmono-dev/megaui` 推后远端标注 tag 两步解引用核对命令与结果（`tag_sha=$(gh api repos/gitmono-dev/megaui/git/ref/tags/v<version> --jq '.object.sha') && gh api repos/gitmono-dev/megaui/git/tags/$tag_sha --jq '.object.sha'` 严格等于 `MEGAUI_VERIFIED_SHA`）
- [x] `gitmono-dev/mega2` 人工 GitHub Release `v<version>` URL 核对记录（非 `--generate-notes`）
- [x] `gitmono-dev/megaui` 人工 GitHub Release `v<version>` URL 核对记录（非 `--generate-notes`）
- [x] `gitmono-dev/mega2` `.github/workflows/docker.yml` 工作流 `conclusion = "success"` run ID 核对记录（不可延期）
- [x] `gitmono-dev/megaui` `.github/workflows/docker.yml` 工作流 `conclusion = "success"` run ID 核对记录（含必要重跑记录；不可延期）

**Dependencies:** `CPS-14`、`DEP-CPS-03`

**Deliverables:** `N/A`（唯一双仓 `patch` 版本发布与两仓人工 GitHub Release）

**Implementation write set:** `docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`

**Release write set:** `Cargo.toml`（`version` 一处）、`Cargo.lock`（工具链刷新）

**Files likely touched:** `Cargo.toml`, `Cargo.lock`, `docs/plan/plan-20261201-cedar-path-scope-authz.md`, `docs/plan/plan-status.md`, `docs/plan/README.md`

**Docs and compatibility impact:** `N/A`（全部双语手册与契约文档已在代码卡同步，8 表面兼容审计已在 `CPS-14` 完成；本卡仅撰写两仓人工 Release note）。

**Rollback mode:** `immutable-release`

**Migration and rollback:** 已推送提交、标注 tag、GitHub Release 与镜像不可撤回；发现缺陷按 ER-10 前滚新版本修复；降级指引为保持/回切 `cedar.enforcement = "off"` 或回切上一已发布 `v<prev>` 镜像标签（无 DB 迁移）。

**Security and privacy:** `Inherited`

**Performance budget:** `N/A`

**Estimated scope:** `M`（0 生产代码变更；跨双仓协调版本发布、bump 后最终树全量 C 门、本地/远端两步解引用与全部 D 门核验）

**Version increment:** `patch`

**Release boundary:** `plan release point of REL-CPS-01`

**C/D coverage from:** `self`

**Granularity:** `type=release; axis=REL-CPS-01 唯一双仓 patch 发布与 D 门验收; recovery=仅前滚新版本（immutable-release）; complete=yes; self-contained=yes; AC=9/12; VER=9/12; landing=0; prod-files=0; scope=M; deps=CPS-14,DEP-CPS-03; writeset=序列化于 CPS-14; release=REL-CPS-01 plan point; split-from=N/A（拆出 CPS-14）; exception=N/A`

---

### Task CPS-09: 组外终态证据、`DEFER` 闭环与状态收口（无版本）

**Task type:** `release`

**Lifecycle / Acceptance:** `done` / `complete`（组外无版本终态证据收口；自身 `main` 推送 D 门按终止链末端提交例外留待下一次例行同步补记）

**Description:** 在 `CPS-08` 全部远端 D 门绿灯后，登记完整发布与 D 门证据，将全部 29 张前驱卡推进为 `done / complete`，在 `plan-status.md` 关闭 `DEFER-UN-01`（增量路径级 ACL）、部分收口 `DEFER-BRH-02`（切换 `enforce` 转移 `DEFER-CPS-01`）并同步 `README.md` 与 `plan-long.md`（`SB-02`），在最终树执行 ER-08 parity 预检与本地三门双 build 后推送 `main`（不新增版本）。

**Out of scope:**
- 不修改任何 Rust 源码、配置或版本面文件
- 不触发第二次发布或创建 tag

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `plan-template.md` `v2.6` G-12 要求唯一 Docker D 后由组外终态仅证据收口 `release` 卡登记 D 证据与终态；按 `AGENTS.md` 与 `plan-template.md:295` 推送 `main` 前仍须执行版本面 parity 预检及最终树本地三门与双 build | `docs/plan/plan-template.md:295,464`；`docs/plan/plan-status.md:1955-1977` |

**Acceptance criteria:**

（按 ER-04 / ER-06 / ER-08 全局强制门，本卡推送 `main` 前须于最终树执行版本面 parity 预检（`rg -n '^version' Cargo.toml` 与 `rg -l '^\[package\]' --glob '**/Cargo.toml'`）及本地三门与两次 build（`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`source .env.test && cargo test --all`、`cargo build`、`cargo build --tests`），并同步勾选本计划「兼容与文档收口」与「完成判据」中可在本提交前确认的条目；上述全局门不重复计入下方 12 条卡特有单谓词 AC：）

- [x] 本计划「实施证据汇总」`CPS-08` 行的 `gitmono-dev/mega2` 发布证据列按表头要求完整登记
- [x] 本计划「实施证据汇总」`CPS-08` 行的 `gitmono-dev/megaui` 发布证据列按表头要求完整登记
- [x] 全部 29 张前驱卡（`CPS-01..CPS-08`、`CPS-10..CPS-30`）的 `Lifecycle / Acceptance` 均推进为 `done / complete`
- [x] `docs/plan/plan-status.md` 已同步本计划终态（注明 `CPS-09` 自身 D 门按终止链例外留待下一次例行同步补记）
- [x] `docs/plan/plan-status.md` 已标记 `DEP-CPS-02` 可供 Plan B 消费
- [x] `docs/plan/plan-status.md` 已关闭 `DEFER-UN-01`（增量路径级 ACL）
- [x] `docs/plan/plan-status.md` 已将 `DEFER-BRH-02` 标为写入口收口（切换 `enforce` 转移 `DEFER-CPS-01`）
- [x] `docs/plan/README.md` 已同步本计划终态
- [x] `docs/plan/plan-long.md`（`SB-02`）已同步本计划终态
- [x] 本次提交暂存文件集合精确等于预期 4 个文档文件（`README.md`、`plan-20261201-cedar-path-scope-authz.md`、`plan-long.md`、`plan-status.md`）
- [x] `Cargo.toml` `[package].version` 与冻结 `CPS08_MEGA2_SHA` 一致（`Version increment = N/A`）
- [x] `Cargo.lock` `mega2` 包版本与冻结 `CPS08_MEGA2_SHA` 一致（`Version increment = N/A`）

**Verification:**

（ER-04 / ER-08 全局版本面 parity 预检与最终树三门双 build 在推送 `main` 前执行并写入「实施证据汇总」，不重复计入下方 7 条单门 VER：）

- [x] 精确 4 文件暂存集守卫（校验 `libra diff` 退出码、防空集误过并校验零越界）：
  ```bash
  set -euo pipefail
  staged="$(libra diff --cached --name-only)" || { echo "ERROR: libra diff failed"; exit 1; }
  expected="$(printf '%s\n' \
    docs/plan/README.md \
    docs/plan/plan-20261201-cedar-path-scope-authz.md \
    docs/plan/plan-long.md \
    docs/plan/plan-status.md)"
  actual="$(printf '%s\n' "$staged" | LC_ALL=C sort)"
  if [ "$actual" != "$expected" ]; then
    echo "FAIL: staged set mismatch"; printf 'ACTUAL:\n%s\n' "$actual"; exit 1
  fi
  echo "OK: exact 4 expected doc files staged"
  ```
- [x] 暂存区对 `Cargo.toml`/`Cargo.lock` 零变更单门：`libra diff -s --exit-code --cached -- Cargo.toml Cargo.lock`
- [x] 工作区对 `Cargo.toml`/`Cargo.lock` 零变更单门：`libra diff -s --exit-code -- Cargo.toml Cargo.lock`
- [x] `Cargo.toml` 版本一致单门（先完整捕获 `libra show` 校验退出码，避免管道提前关闭触发 SIGPIPE）：
  ```bash
  set -euo pipefail
  # CPS08_MEGA2_SHA="<取自实施证据汇总 CPS-08 mega2 发布提交 SHA>"
  toml_base="$(libra show "${CPS08_MEGA2_SHA}:Cargo.toml")"
  ver_base="$(awk -F'"' '/^version = "/{print $2; exit}' <<< "$toml_base")"
  ver_head="$(awk -F'"' '/^version = "/{print $2; exit}' Cargo.toml)"
  [ -n "$ver_base" ] && [ "$ver_base" = "$ver_head" ] || { echo "FAIL: Cargo.toml version changed (${ver_base} -> ${ver_head})"; exit 1; }
  echo "OK: Cargo.toml version unchanged (${ver_head})"
  ```
- [x] `Cargo.lock` `mega2` 包版本一致单门（先完整捕获 `libra show` 校验退出码，避免管道提前关闭触发 SIGPIPE）：
  ```bash
  set -euo pipefail
  # CPS08_MEGA2_SHA="<取自实施证据汇总 CPS-08 mega2 发布提交 SHA>"
  lock_content="$(libra show "${CPS08_MEGA2_SHA}:Cargo.lock")"
  lock_base="$(awk '$0=="name = \"mega2\""{f=1;next} f&&/^version = "/{gsub(/"/,"",$3);print $3;exit}' <<< "$lock_content")"
  lock_head="$(awk '$0=="name = \"mega2\""{f=1;next} f&&/^version = "/{gsub(/"/,"",$3);print $3;exit}' Cargo.lock)"
  [ -n "$lock_base" ] && [ "$lock_base" = "$lock_head" ] || { echo "FAIL: Cargo.lock mega2 version changed (${lock_base} -> ${lock_head})"; exit 1; }
  echo "OK: Cargo.lock mega2 version unchanged (${lock_head})"
  ```
- [x] 人工核对 4 份文档中版本/tag/Release/D run ID 相互一致
- [x] 人工核对 4 份文档新增记录无未脱敏凭据

**Dependencies:** `CPS-08`

**Deliverables:** `docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`、`docs/plan/plan-long.md`

**Implementation write set:** `docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`、`docs/plan/plan-long.md`

**Release write set:** `N/A`

**Files likely touched:** `docs/plan/plan-20261201-cedar-path-scope-authz.md`, `docs/plan/plan-status.md`, `docs/plan/README.md`, `docs/plan/plan-long.md`

**Docs and compatibility impact:** 同步 `plan-status.md`、`README.md` 与 `plan-long.md`（`SB-02`）；兼容影响：`N/A`。

**Rollback mode:** `forward-only`

**Migration and rollback:** 终态证据记账前滚修正，不回退已推送历史。

**Security and privacy:** `Inherited`

**Performance budget:** `N/A`

**Estimated scope:** `S`（0 生产文件；仅更新 4 个计划索引文档）

**Version increment:** `N/A`

**Release boundary:** `independent`（组外终态仅证据收口 `release` 卡）

**C/D coverage from:** `self`（自身 `main` 推送的 `repository-gates.yml` D 按终止链末端提交例外补记）

**Granularity:** `type=release; axis=组外终态证据、DEFER 闭环与状态收口（无版本）; recovery=仅前滚修正记账（forward-only）; complete=yes; self-contained=yes; AC=12/12; VER=7/12; landing=0; prod-files=0; scope=S; deps=CPS-08; writeset=序列化于 CPS-08; release=independent; split-from=N/A; exception=N/A`

## 测试矩阵

| 类别 | 必须覆盖 | Target / command | 资源与清理 |
|---|---|---|---|
| 单元 | EUID 主动校验、遗留非 `/` 键告警兼容、`authz_audit` 多仓分键投影与历史 `BaselineArtifact` 反序列化/`compare`（含 `Match` 伴随 `role_differences`）、`canonicalize_request_path`、祖先链并集求值、`OnceLock` 缓存同步引擎、`RequestScope`、同步 `authorize_http_action`、`ensure_admin_with_scope` | `source .env.test && cargo test -p mega2 --lib 'contract::policy::'`、`source .env.test && cargo test -p mega2 --lib 'ceres::traces::auth::tests'`、`source .env.test && cargo test -p mega2 --lib 'ceres::api_service::mono_api_service::authz::merge_queue_execution'`、`source .env.test && cargo test -p mega2 --lib 'ceres::api_service::mono_api_service::authz::merge_acl_change'`、`source .env.test && cargo test -p mega2 --lib 'api::api_common::group_permission::tests'` | 无外部资源 |
| Git 协议 | **适用（共享 `evaluate_additive_path_action` 生产调用方）：** `git_protocol::decide_push` 祖先链增量授权与缺根 fail-closed 回归 | `source .env.test && cargo test -p mega2 --lib 'contract::git_protocol::tests'` | 无外部资源 |
| HTTP 写路由与管理路由 | `preview_router`（4 写路由逐端点覆盖 + `/path/provision` `404` 隔离）、`tag_router`（`POST`/`DELETE` 逐端点覆盖）、`artifacts_router`（单次解码 + 3 写路由逐端点覆盖）、`merge_queue_router`（`/add`、`/retry`）与 `push_queue_router::tests::tp06_gone_handlers_return_410`（双退役 `410`）、`buck_router`（4 写路由 `EditChangeList` 逐端点覆盖）、6 域 `ensure_admin` 回归（含 `PUT /commits/{sha}/binding`） | 逐模块运行 `api::api_router::tests::review_path_provision_returns_404` 与 `api::router::{preview_router::,tag_router::tag_writes_call_write_requester,tag_router::cedar_tests,artifacts_router::tests,merge_queue_router::tests,push_queue_router::tests::tp06_gone_handlers_return_410,buck_router::tests,admin_router::tests,group_router::tests,push_queue_router::tests,repo_router::tests,commit_router::tests,webhook_router::tests}` | `test_db_connection` 独立 schema + `TempDir` 自动清理 |
| OpenAPI 与配置 | review/storage-only 双形态运行时 `/api/openapi.json`、`config/config-review.toml` 正向 `"off"` 断言 + `config validate` | `source .env.test && cargo test -p mega2 --lib 'api::'`、`rg -q '^\s*enforcement\s*=\s*"off"\s*$' config/config-review.toml`、`cargo run -p mega2 -- --config config/config-review.toml config validate` | 结束停进程 |
| 全量回归 | `CPS-08` bump 后最终待提交树与 `CPS-09` 推送 `main` 前完整 C 门（遵循「Verification 判定口径」：`MEGA2_IT_SKIP_GIT_CLI` 未设置/为 `0`，核对 `exit 0`、`0 failed`、默认特性 `ignored == 3` 与本计划改动 diff 零新增软跳过） | `source .env.test && cargo test --all` | `docker-compose.test.yml`，结束清理测试 schema |
| 安全守卫 | 全局 `GC-11` Rust 字符偏移跨行词法感知生产区 panic 守卫（覆盖全部 27 张代码卡全部修改生产文件）、三分支 `CedarContext::new` 零命中守卫、A 表面 `permit-all`/空快照前提断言 | 「Verification 判定口径」`GC-11` `python3` 守卫、三分支 `rg` 守卫与 `http_enforcement` 断言 | 无外部资源 |

## 追溯表

| 任务 | 来源/证据 | mega2 落点 | 文档/兼容动作 | 指定测试 |
|---|---|---|---|---|
| `CPS-01` | `GAP-CPS-01` / `DEFER-UN-01` / `builder.rs:54-98`、`entitystore.rs:494` | `src/contract/policy/` | `docs/manual/authz{,.en}.md` | `builder::tests`、`policy::tests`、`GC-11` 守卫（`builder.rs` 全文件 + `entitystore.rs` `--diff-base`） |
| `CPS-15` | `GAP-CPS-01` / `authz_audit.rs:79-104,280-311,422-456`、`mod.rs:713-718` | `src/contract/policy/` | `docs/manual/authz{,.en}.md` | `authz_audit::tests` (new)、`acl_audit_scenarios`、`GC-11` 守卫 |
| `CPS-02` | `GAP-CPS-01` / `resource.rs:22-68` | `src/contract/policy/` | `docs/refactoring/contract.md` | `resource::tests`、`GC-11` 守卫 |
| `CPS-16` | `GAP-CPS-01`、`GAP-CPS-02` / `context.rs:46-81`、`builder.rs:38-50` | `src/contract/policy/` | `docs/manual/authz{,.en}.md`、`docs/refactoring/contract.md` | `context::tests` (new)、`as_entities` 零调用守卫、`GC-11` 守卫 |
| `CPS-13` | `GAP-CPS-01`、`GAP-CPS-02` / `git_protocol/mod.rs:300-312`、`traces/auth.rs:740-751` | `src/contract/git_protocol/`、`src/ceres/traces/` | `docs/manual/authz{,.en}.md` | `git_protocol::tests`、`traces::auth::tests`、`CedarContext::new` 零命中、`GC-11` 守卫 |
| `CPS-03` | `GAP-CPS-02` / `policy/mod.rs:31` | `src/contract/policy/` | `docs/refactoring/contract.md` | `scope::tests` (new)、`GC-11` 守卫 |
| `CPS-10` | `GAP-CPS-02` / `cedar_guard.rs:56-60,193-253` | `src/contract/policy/guard/` | `docs/manual/authz{,.en}.md`、`docs/refactoring/contract.md` | `cedar_guard::tests`、函数体 `CedarContext::new` 零命中、`GC-11` 守卫 |
| `CPS-29` | `GAP-CPS-02` / `cedar_guard.rs:193-253,322-345`（自 `CPS-10` 拆出） | `src/contract/policy/guard/` | `docs/manual/authz{,.en}.md`、`docs/refactoring/contract.md` | `http_enforcement`、`CedarContext::new` 零命中、`GC-11` 守卫 |
| `CPS-04` | `GAP-CPS-03` / `preview_router.rs:130-180` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `api::router::preview_router::`、`api::`、`GC-11` `--diff-base` 守卫 |
| `CPS-20` | `GAP-CPS-03` / `preview_router.rs:180-237,776` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `api::router::preview_router::`、`api::`、`GC-11` `--diff-base` 守卫 |
| `CPS-17` | `GAP-CPS-03` / `preview_router.rs:514-540` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `api::router::preview_router::`、`api::`、`GC-11` `--diff-base` 守卫 |
| `CPS-21` | `GAP-CPS-03` / `preview_router.rs:200-237` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `api::router::preview_router::`、`api::`、`GC-11` `--diff-base` 守卫 |
| `CPS-11` | `GAP-CPS-03` / `tag_router.rs:172,415` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `tag_writes_call_write_requester`、`tag_router::cedar_tests` (new)、`GC-11` 守卫 |
| `CPS-22` | `GAP-CPS-03` / `tag_router.rs:346-347,415` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `tag_writes_call_write_requester`、`tag_router::cedar_tests`、`GC-11` 守卫 |
| `CPS-05` | `GAP-CPS-04` / `artifacts_router.rs:55-89,140-525` | `src/api/router/` | `docs/manual/authz{,.en}.md`、`docs/errors{,.en}.md` | `artifacts_router::tests`、`api::`、`GC-11` 守卫 |
| `CPS-18` | `GAP-CPS-04` / `artifacts_router.rs:416-432` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `artifacts_router::tests`、`api::`、`GC-11` 守卫 |
| `CPS-23` | `GAP-CPS-04` / `artifacts_router.rs:487-529` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `artifacts_router::tests`、`api::`、`GC-11` 守卫 |
| `CPS-24` | `GAP-CPS-04` / `artifacts_router.rs:451-467`、`artifact_service.rs:814` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `artifacts_router::tests`、`api::`、`GC-11` 守卫 |
| `CPS-06` | `GAP-CPS-05` / `merge_queue_router.rs:47-110` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `merge_queue_router::tests`、`api::`、`GC-11` 守卫 |
| `CPS-25` | `GAP-CPS-05` / `merge_queue_router.rs:117-280` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `merge_queue_router::tests`、`api::`、`GC-11` 守卫 |
| `CPS-19` | `GAP-CPS-05` / `authz.rs:48,129-158`、`push_queue_service.rs:3824` | `src/ceres/api_service/mono_api_service/`、`src/jupiter/service/` | `docs/refactoring/contract.md` | `merge_queue_execution`、`merge_acl_change`、`CedarContext::new` 零命中、`GC-11` 守卫 |
| `CPS-12` | `GAP-CPS-06` / `buck_router.rs:20-94`、`mega_policies.cedar:6-46` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `buck_router::tests` (new)、`api::`、`GC-11` 守卫 |
| `CPS-26` | `GAP-CPS-06` / `buck_router.rs:128-256` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `buck_router::tests`、`api::`、`GC-11` 守卫 |
| `CPS-27` | `GAP-CPS-06` / `buck_router.rs:95-127` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `buck_router::tests`、`api::`、`GC-11` 守卫 |
| `CPS-28` | `GAP-CPS-06` / `buck_router.rs:258-272` | `src/api/router/` | `docs/manual/authz{,.en}.md` | `buck_router::tests`、`api::`、`GC-11` 守卫 |
| `CPS-07` | `GAP-CPS-07` / `group_permission.rs:9`（6 域 23 处调用，含 5 处 `WriteActor`） | `src/api/api_common/` | `docs/manual/authz{,.en}.md`、`docs/refactoring/contract.md` | `group_permission::tests` (new)、`{admin,group,push_queue,repo,commit,webhook}_router::tests` (new)、`GC-11` 守卫 |
| `CPS-30` | `ADR-CPS-04` 表面 ⑧ / `api_router.rs:202-238` / `preview_router.rs:733-741` | `src/api/`（仅 `#[cfg(test)]`，`0/0` 生产） | `N/A`（测试守卫） | `api::api_router::tests`（含 `review_path_provision_returns_404` `(new)`）、`preview_router::tests::path_provision_is_storage_only`、`GC-11` `--diff-base` 守卫 |
| `CPS-14` | `ADR-CPS-04` / `config/config-review.toml:309` / `cli.rs:357-363` / `push_queue_router.rs:376-409` / `api_router.rs:202-238` / `preview_router.rs:733-741` | `docs/plan/` | 8 表面书面兼容审计 + `patch` 结论 | `rg` `"off"` 断言 + `config validate` + `source .env.test && tp06_gone_handlers_return_410`（`1 passed`）+ `review_path_provision_returns_404`（`1 passed`）+ `path_provision_is_storage_only`（`1 passed`） |
| `CPS-08` | `REL-CPS-01` / `DEP-CPS-03` / `DEP-CPS-04` | `Cargo.toml`、`Cargo.lock` | 双仓人工 Release note | ER-08 parity 预检 + bump 后最终树完整 C 门 + 双仓本地/远端两步解引用 tag + 全部 D 门 |
| `CPS-09` | `plan-template.md` `v2.6` G-12 终态收口 | `docs/plan/` | `plan-status.md`、`README.md`、`plan-long.md` | ER-08 parity 预检 + ER-04 最终树三门/双 build + 精确 4 文件暂存守卫 + 4 条独立单门核对（无 SIGPIPE） |

## 里程碑验收与回滚

| 里程碑 | 完成条件 | 发布/证据 | 回滚或前滚 |
|---|---|---|---|
| M0 | `DEP-CPS-01` 与 `DEP-CPS-04` 解除，本计划双审 `PASS` 入库 `origin/main` | 计划提交 SHA 与 Review log | `N/A`（计划文档） |
| M1 | `CPS-01`、`CPS-15`、`CPS-02`、`CPS-16`、`CPS-13`、`CPS-03`、`CPS-10`、`CPS-29` 全部本地验收、ER-05 `PASS` 与精确本地签名提交 | 本地提交 SHA 与测试摘要 | `CPS-08` 推送前按依赖逆序本地撤回 |
| M2 | `CPS-04`、`CPS-20`、`CPS-17`、`CPS-21`、`CPS-11`、`CPS-22`、`CPS-05`、`CPS-18`、`CPS-23`、`CPS-24`、`CPS-06`、`CPS-25`、`CPS-19`、`CPS-12`、`CPS-26`、`CPS-27`、`CPS-28`、`CPS-07`、`CPS-30` 全部本地验收、ER-05 `PASS` 与精确本地签名提交 | 本地提交 SHA 与测试摘要 | `CPS-08` 推送前按依赖逆序本地撤回 |
| M3 | `CPS-14` 8 表面兼容审计确认 `patch`、`CPS-08` 完成唯一双仓 `patch` 发布且全部 D 门绿灯、`CPS-09` 完成终态记账与 `DEFER` 收口 | 8 表面审计记录、双仓 `v<version>` tag、人工 Release、全部 D 门 run ID | `CPS-08` 推送前可本地撤回；推送后仅前滚新 `patch` 版本（`immutable-release`） |

### 故障恢复矩阵

| 故障点 | 可接受残留 | 恢复动作 | 禁止结果 |
|---|---|---|---|
| `/.mega_cedar.json` 更新包含非法 `/` EUID 或缺失 `euid` | `SharedEntityStore` 保留上一有效快照并标记 `dirty` | 根管理员修复 `/.mega_cedar.json` 并重新触发原子重建（UN-16） | 接受非法前缀或进入 fail-open |
| `ADR-CPS-04` 8 表面审计在 `CPS-14` 发现任一表面不满足 `patch` | 27 张代码卡仍停在本地未推送 | 立即阻断 `REL-CPS-01`，先修设计或取得用户 `minor` 决策 | 强行按 `patch` 推送发版 |
| `CPS-08` 推送 tag 后远端两步解引用与已核验 HEAD 不一致 | 立即中止发布 | 取消两仓 `docker.yml`、禁建 GitHub Release，按 ER-10 以新版本号前滚 | 移动/删除已推 tag 或强行建 Release |
| 先推一方 tag 触发的 `release-gate` 仅因对端 tag 未到失败 | 正常竞态现象 | 待对端同版本 tag 推送并确认解引用一致后重跑先推一方 `docker.yml` / `release-gate` | 跳过 `release-gate` 或对唯一 tag 申请 D 延期 |

## 风险登记

| 风险 | 影响 | 缓解 | 任务 |
|---|---|---|---|
| 历史部署 `/.mega_cedar.json` 含非 `/` EUID 仓键 | 高：若硬拒绝会导致升级后快照变 dirty | `ADR-CPS-01` 对非 `/` EUID 告警跳过而非硬拒绝，纳入 `CPS-14` 表面 ② 审计 | `CPS-01`、`CPS-14` |
| `RoleProjection` 新增子仓字段或限定根投影影响历史 `BaselineArtifact` | 高：反序列化失败或 `compare` 出现 `Match` 伴随 `role_differences` 导致运维误读 | 新增字段强制 `#[serde(default)]`，在 `CPS-15` 显式断言该组合，并纳入 `CPS-14` 表面 ③ 审计与文档升级说明 | `CPS-15`、`CPS-14` |
| `artifacts_router` 去掉二次解码影响在 `trunk` 下发送双重编码的异常客户端 | 中：双重编码输入改返 `400` | 纳入 `CPS-14` 表面 ⑤ 书面兼容审计（合法单次编码与持久化键格式零变化） | `CPS-05`、`CPS-14` |
| `ensure_admin` 切换至根仓 `AddAdmin` 波及 6 域 23 处管理路由（含 5 处 `WriteActor`） | 中：在 `enforce` 下依赖直属 `UserGroup::"admin"` 而非根仓 `admins` 的配置会变化 | 仅在 `enforce` 生效（`off`/`shadow` 维持旧判定且 `shadow` 记分歧日志），纳入 `CPS-14` 表面 ④/⑥ 审计并明示 `DEP-CPS-02` | `CPS-07`、`CPS-14` |
| 未取得 `DEP-CPS-04` 书面确认即按不推送窗口开工 | 中：偏离用户原话流程 | `DEP-CPS-04` 硬阻塞 `CPS-01` 编码开工 | `CPS-01` |

## 性能与容量摘要

| 操作 | 结构复杂度 / 硬边界 | 容量假设与验证方式 |
|---|---|---|
| `canonicalize_request_path` + `resolve_ancestor_resources` | O(depth) 哈希表探查，严禁全量扫描 `repos` | `CPS-02` 单测断言 64 层路径探查 ≤ `depth + 1`（容量假设：前缀键数 ≤ 1,000、常规深度 ≤ 16，不设无基准支撑的微秒数字） |
| `RequestScope::allows` | O(1) `HashSet<ActionEnum>` + O(K) 组件边界前缀匹配 | `CPS-03` 单测覆盖 `Unconstrained` 零分配短路与 `Restricted` 边界匹配（容量假设：单次委托 K ≤ 16） |
| 同步 `evaluate_additive_path_action` / `authorize_http_action` | O(depth) 复用 `OnceLock` 静态 `(Schema, PolicySet, Authorizer)` 与 `EntitySnapshot::entities()`，零每请求 schema/entities 重建 | `CPS-16`/`CPS-13`/`CPS-10`/`CPS-19` 验证 Git/Traces/HTTP/队列全链路零 `CedarContext::new` 重解析、直接复用缓存 `Entities` |

## 兼容与文档收口

- [x] `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 已成对同步：祖先链并集增量语义、EUID 校验与遗留非 `/` 键规则、`authz_audit` 多仓投影与历史多仓基线 `Match` 伴随 `role_differences` 解读指引、全部 review 活动写路由（`preview`/`tag`/`artifacts`/`merge-queue`/`buck` `EditChangeList`）与 6 域 23 处 `ensure_admin`（18 `LoginUser` + 5 `WriteActor`）映射及 `DEFER-CPS-03..05` 边界。
- [x] `docs/refactoring/contract.md` 已同步 `RequestScope`、缓存同步引擎、`authorize_http_action`、`decide_queue_execution` 路径化与 `ensure_admin_with_scope`。
- [x] `docs/errors.md` 与 `docs/errors.en.md` 已核对（复用既有 `400`/`401`/`403`/`410` 错误映射；若执行期新增文案则成对同步）。
- [x] review 与 storage-only 双形态运行时 `/api/openapi.json` 已核对。
- [x] `config/config-review.toml` 正向断言 `enforcement = "off"` 并通过 `cargo run -p mega2 -- --config config/config-review.toml config validate`。
- [x] [`plan-status.md`](plan-status.md)、[`README.md`](README.md) 与 [`plan-long.md`](plan-long.md)（`SB-02`）已同步本计划终态。

## 实施证据汇总

按本模板「使用规则」，本计划不新建证据文件；各卡执行后在下表逐行登记，时间用 `YYYY-MM-DD HH:MM:SS UTC`。

| 任务 | 时间（UTC） | review 结论 | Verification 摘要（命中 / 通过 / 跳过） | 文档门逐文件核对 | 提交 SHA | 推送门与发布证据（版本、tag、Release、D 门 run ID） |
|---|---|---|---|---|---|---|
| `CPS-01` | `2026-12-02 10:29:11 UTC` | `PASS`（0 P0 / 0 P1） | `contract::policy::builder::tests` 14/14（0 ignored）、`contract::policy::tests` 12/12（0 ignored）；`GC-11` `builder.rs` full rc=0、`entitystore.rs` `--diff-base 15ba530` rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 已成对同步 | `2785bd13d1c603376938c037c0c32b143661d651` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-15` | `2026-12-02 10:37:20 UTC` | `PASS`（0 P0 / 0 P1） | `contract::policy::authz_audit::tests` 5/5（0 ignored）、`contract::policy::acl_audit_scenarios` 13/13（0 ignored）；`GC-11` `authz_audit.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz.md` 与 `docs/manual/authz.en.md` 已成对同步 | `befb8c4ca5dc20dbb92229555fad06ecf5a37bb5` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-02` | `2026-12-02 10:45:30 UTC` | `PASS`（0 P0 / 0 P1） | `contract::policy::resource::tests` 12/12（0 ignored）；`GC-11` `resource.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/refactoring/contract.md` 已同步 | `44529458ad3671c16412692edaf67ac5d7613774` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-16` | `2026-12-02 10:52:00 UTC` | `PASS`（0 P0 / 0 P1） | `contract::policy::context::tests` 6/6（0 ignored）；`evaluate_additive_path_action` 零 `as_entities` 命中 OK；`GC-11` `context.rs` full rc=0（`:49` `.unwrap()` 清零）；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 与 `docs/refactoring/contract.md` 已同步 | `60aba2f4bb08f11400e66b2773cfa8beedc6b82e` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-13` | `2026-12-02 10:58:10 UTC` | `PASS`（0 P0 / 0 P1） | `contract::git_protocol::tests` 26/26（0 ignored）、`ceres::traces::auth::tests` 30/30（0 ignored）；`CedarContext::new` 零命中 OK；`GC-11` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `c9ff425e188f98c966542b15eb1ffe8899ebb609` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-03` | `2026-12-02 11:05:10 UTC` | `PASS`（0 P0 / 0 P1） | `contract::policy::scope::tests` 7/7（0 ignored）；`GC-11` `scope.rs`/`mod.rs` full rc=0；新文件与 diff 零 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/refactoring/contract.md` 已同步 | `1e17bd4aa2025b0e0131018b7eb05a0c5d023c74` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-10` | `2026-12-02 11:19:21 UTC` | `PASS`（0 P0 / 0 P1） | `contract::policy::guard::cedar_guard::tests` 33/33（0 ignored，含 8 个 `authorize_http_action_*` 新用例）；函数体 `CedarContext::new` 零命中 OK；`GC-11` `cedar_guard.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 与 `docs/refactoring/contract.md` 已同步 | `b8e844dd673a07ffe6db87c6953971577043f784` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-29` | `2026-12-02 11:27:10 UTC` | `PASS`（0 P0 / 0 P1） | `contract::policy::guard::http_enforcement` 19/19（0 ignored，含 5 个新 `/cl/*` 子路径/兄弟/scope/四态用例）、`cedar_guard::tests` 33/33（0 ignored）；全文件 `CedarContext::new` 零命中 OK；`GC-11` `cedar_guard.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 与 `docs/refactoring/contract.md` 已同步 | `36f2edd07679ea4addf81053d8a8a1cb461902d4` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-04` | `2026-12-02 11:52:21 UTC` | `PASS`（0 P0 / 0 P1） | `api::router::preview_router::` 16/16（0 ignored，含 8 个新 `create_entry_*` 用例）、`api::` 498 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `preview_router.rs` `--diff-base 36f2edd` rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `0f571175cdf3b5b279b0cd3d19f39b04afef9007` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-20` | `2026-12-02 12:07:33 UTC` | `PASS`（0 P0 / 0 P1） | `api::router::preview_router::` 24/24（0 ignored，含 `delete_entry_calls_write_requester` 与 8 个新 `delete_entry_*` 用例）、`api::` 506 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `preview_router.rs` `--diff-base 0f57117` rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `fd276e3cd3011d012031f19eebfac052a22d538f` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-17` | `2026-12-02 12:18:03 UTC` | `PASS`（0 P0 / 0 P1） | `api::router::preview_router::` 31/31（0 ignored，含 7 个新 `edit_save_*` 用例）、`api::` 513 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `preview_router.rs` `--diff-base fd276e3` rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `bea1b8d3b885a5020e74a287cbbfc6cfb1831061` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-21` | `2026-12-02 12:27:21 UTC` | `PASS`（0 P0 / 0 P1） | `api::router::preview_router::` 38/38（0 ignored，含 7 个新 `move_entry_*` 用例）、`api::` 520 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `preview_router.rs` `--diff-base bea1b8d` rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `d6e2a68258df6caee568a3f082b7cc15eff9b135` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-11` | `2026-12-02 12:39:10 UTC` | `PASS`（0 P0 / 0 P1） | `tag_writes_call_write_requester` 1/1（0 ignored）、`tag_router::cedar_tests` 8/8（0 ignored）；`GC-11` `tag_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `5b7411c6d63be706da1a9d06d242eddf5d86ab21` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-22` | `2026-12-02 12:44:14 UTC` | `PASS`（0 P0 / 0 P1） | `tag_writes_call_write_requester` 1/1（0 ignored）、`tag_router::cedar_tests` 16/16（0 ignored）；`GC-11` `tag_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `2f9180ba2df9a383609fe2a58c1ec1ee5b72d5d6` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-05` | `2026-12-02 12:57:30 UTC` | `PASS`（0 P0 / 0 P1） | `artifacts_router::tests` 15/15（0 ignored，含 7 个新单次解码/400/读体前/trunk/off-readback 用例）、`api::` 543 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `artifacts_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 与 `docs/errors{,.en}.md` 已成对同步 | `cde95c1e8464551dcf4575fe8ed4d0040eee3942` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-18` | `2026-12-02 13:11:13 UTC` | `PASS`（0 P0 / 0 P1） | `artifacts_router::tests` 21/21（0 ignored，含 6 个新 `batch_*` 用例）、`api::` 549 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `artifacts_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `0bb2f6c5a99059d3b8f7285ad5d7d9e35a806d4a` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-23` | `2026-12-02 13:21:05 UTC` | `PASS`（0 P0 / 0 P1） | `artifacts_router::tests` 27/27（0 ignored，含 6 个新 `upload_fallback_*` 用例）、`api::` 555 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `artifacts_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `05ac16713f784cf516be43eed7523189a1cfb552` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-24` | `2026-12-02 13:30:18 UTC` | `PASS`（0 P0 / 0 P1） | `artifacts_router::tests` 33/33（0 ignored，含 6 个新 `commit_*` / e2e 用例）、`api::` 561 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `artifacts_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步（含 `DEFER-CPS-05` 边界） | `03a93a8548533527dce121c1bb60b459b0540f0c` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-06` | `2026-12-02 13:43:04 UTC` | `PASS`（0 P0 / 0 P1） | `merge_queue_router::tests` 13/13（0 ignored，含 7 个新 `add_*` 用例）、`api::` 568 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `merge_queue_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `522a9a803b787b421d143cb6fed708b922c84382` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-25` | `2026-12-02 13:52:25 UTC` | `PASS`（0 P0 / 0 P1） | `merge_queue_router::tests` 20/20（0 ignored，含 7 个新 `retry_*` 用例）、`api::` 575 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `merge_queue_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `2a8e9c95cdebd06dcd1beecf9b279cc2de4780d4` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-19` | `2026-12-02 15:04:04 UTC` | `PASS`（0 P0 / 0 P1） | `merge_queue_execution` 11/11（0 ignored，含 4 个新路径化/shadow 用例）、`merge_acl_change` 7/7（0 ignored）；`decide_queue_execution` 函数体零 `CedarContext::new` 命中 OK；`GC-11` `authz.rs` + `push_queue_service.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/refactoring/contract.md` 已同步 | `09cd03950fc56dca71c060defaa883505804518e` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-12` | `2026-12-02 15:18:32 UTC` | `PASS`（0 P0 / 0 P1） | `buck_router::tests` 7/7（0 ignored，新建模块含 7 个 `buck_start_*` 用例）、`api::` 582 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `buck_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `2b6139d3fee961d6fd3f8bdb024993d00e03a605` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-26` | `2026-12-02 15:28:38 UTC` | `PASS`（0 P0 / 0 P1） | `buck_router::tests` 14/14（0 ignored，含 7 个新 `buck_file_*` 用例）、`api::` 589 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `buck_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `53a3650c4b5541a83938e4720dfdcfffdcbe2791` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-27` | `2026-12-02 15:37:53 UTC` | `PASS`（0 P0 / 0 P1） | `buck_router::tests` 21/21（0 ignored，含 7 个新 `buck_manifest_*` 用例）、`api::` 596 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `buck_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步 | `fbf2ac1ad22bbbb0997b34e235ff1116f8da6a7b` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-28` | `2026-12-02 15:49:19 UTC` | `PASS`（0 P0 / 0 P1） | `buck_router::tests` 28/28（0 ignored，含 7 个新 `buck_complete_*` / e2e 签名提交用例）、`api::` 603 passed / 0 failed / 1 既有 ignored（`CARD_BASE` 基线 = 1，含 OpenAPI 回归）；`GC-11` `buck_router.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 已成对同步（含 Buck 4 路由映射与防死会话说明） | `4086b6d7309d83d2f51df4d3c9075b5993145fdd` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-07` | `2026-12-02 16:03:13 UTC` | `PASS`（0 P0 / 0 P1） | `group_permission::tests` 6/6、`admin_router::tests` 4/4（3 站三态）、`group_router::tests` 1/1（9 站三态）、`push_queue_router::tests` 8/8（6 站三态）、`repo_router::tests` 5/5（`WriteActor` 三态）、`commit_router::tests` 5/5（`WriteActor` 三态）、`webhook_router::tests` 5/5（3 站 `WriteActor` 三态），全零 ignored；`GC-11` `group_permission.rs` full rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `docs/manual/authz{,.en}.md` 与 `docs/refactoring/contract.md` 已同步 | `3377234fa624ab3dadd7ba9a611a2196cc4e1cbe` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-30` | `2026-12-02 16:07:59 UTC` | `PASS`（0 P0 / 0 P1） | `api::api_router::tests` 2/2（0 ignored，含新 `review_path_provision_returns_404` 与既有 `bots_routes_are_404`）、`path_provision_is_storage_only` 1/1（0 ignored）；`GC-11` `--diff-base 3377234 src/api/api_router.rs` rc=0；`CARD_BASE` diff 零新增 ignore/soft-skip；`fmt --check` 与 `clippy --all-targets --all-features -D warnings` 0 warnings | `N/A`（纯测试守卫，无生产/公开行为改动） | `2f071c49c0f06221afc7c6980ba82b09fb5d43cb` | `REL-CPS-01` G-12 不推送窗口成员卡（`N/A`，待 `CPS-08` 统一推送发版） |
| `CPS-14` | `2026-12-02 16:11:06 UTC` | `PASS`（0 P0 / 0 P1） | `rg -q '^\s*enforcement\s*=\s*"off"\s*$' config/config-review.toml` OK；`cargo run -p mega2 -- --config config/config-review.toml config validate` 输出 `config valid`（exit 0）；`tp06_gone_handlers_return_410` 1/1、`review_path_provision_returns_404` 1/1、`path_provision_is_storage_only` 1/1（均 0 ignored）。**`ADR-CPS-04` 8 表面书面兼容审计结论：** ① `off`/`shadow`/`enforce`：默认 `config-review.toml` 实测维持 `"off"`（既有部署零回归），`shadow` 仅增 `authz_would_deny` 观测不拒请求，`enforce` 获收口保护；② `/.mega_cedar.json` `repos` 校验：缺失/非字符串/非法 `euid` 返 `BuilderError::InvalidUid` 并保留上一有效快照，`/` 开头校验合法规范路径，遗留非 `/` 键向后兼容解析并打 `authz_legacy_non_canonical_repo_key_ignored` 跳过索引；③ `authz_audit` `RoleProjection`：`subrepo_roles` 带 `#[serde(default)]` 兼容历史已批准 `BaselineArtifact` 反序列化，存量根仓快照 `compare` 零变化，历史含非根管理员基线在快照未变时产生 `DiffVerdict::Match` 伴随非空 `role_differences` 与 `closure_count` 降低已在 `docs/manual/authz{,.en}.md` 书面说明属预期根投影收窄；④ `ensure_admin` 6 域 23 处：`off`/`shadow` 保持旧 `check_is_admin` 判定不变，`enforce` 统一收口至根仓 `AddAdmin`（已 34 用例验证）；⑤ `artifacts_router`：移除二次解码在 review/`trunk` 双形态对非法与双重编码（如 `%252e%252e`）改返 `400` 属安全缺陷收口，合法单次编码（`org%2Fproject`）与 `artifact_sets.repo` 无前导 `/` 数据库键零变化；⑥ 认证与授权边界：`/cl/*` 维持 `OptionalSessionUser`/`LoginUser`，各写门与 23 处 `ensure_admin`（5 处 `WriteActor`：`commit_router.rs` `PUT /commits/{sha}/binding`、`repo_router.rs` `POST /clone`、`webhook_router.rs` `POST`/`GET /webhooks` 与 `DELETE /webhooks/{id}`；18 处 `LoginUser`：`admin_router` 3、`group_router` 9、`push_queue_router` 6）全部维持先 `401` 后 `403`；⑦ `buck_router` 4 写路由（`/start`、`/manifest`、`/file`、`/complete`）：均按 `EditChangeList` 在 `enforce` 新增 `403`（`/start` 防死 Draft CL），`off`/`shadow` 零变化；⑧ 退役与隔离：`merge-queue` `/cancel-all` 与 `/remove/{cl_link}` 维持 `410 Gone`，review 未挂载 `POST /api/v1/path/provision` 维持真实 HTTP `404` 与 OpenAPI 隔离。**汇总裁决：全部 8 表面均满足向后兼容与安全收口要求，书面确认 `REL-CPS-01` 适用 `patch` 版本增量，放行 `CPS-08`。** | 审计证据写入本计划「实施证据汇总」（无代码与配置改动） | `1c4a209e7e86c6046296644f57dde3fd301ff551`（经 `4c92072648e16bc6dfd15e25b1d68df6910ecd99` 合入 `main`） | `no-release`（发版前独立审计卡，供 `CPS-08` 消费） |
| `CPS-08` | `2026-12-05 00:32:50 UTC` | `PASS`（0 P0 / 0 P1，本地 C 门与双仓远端 D 门全绿） | ER-08 parity 核验唯一版本面 `Cargo.toml`（`0.45.2 -> 0.45.3`）且 `Cargo.lock` 仅 `mega2` 刷新（`0d0542de9194`，bump 后本地完整 C 门 24 targets / 3,990 passed / 0 failed / 3 ignored，双形态 `/api/openapi.json` review=92 / storage-only=34）；其后同步上游 typed traces（`4430990cca1d`）并修复 CI 稳定性与测试边界（`7219499e2785`、`a6ed8bf2b0d6`、`fb851012a2b9`、`cc41d8f500d0`、`8e022a7ec918`、`6f6936273df1`、`8dc872acfd73`、`cf609cccb213` 含删除遗留目录 `plan-20260920.md（本文件）§已删除工件`），版本保持 `0.45.3`；远端门禁在冻结 `MEGA2_VERIFIED_SHA = cf609cccb213df24618c37cec550c983053ed645` 全部变绿 | 发布记账 3 文档 + 版本面 2 文件（`0d0542de9194`），两仓人工 5 段式 GitHub Release（禁用 `--generate-notes`）已核对 | `mega2`: `cf609cccb213df24618c37cec550c983053ed645`（bump 提交 `0d0542de9194157f05aa1b8160555e3fbdcf7ca9`）；`megaui`: `3f33e7690d35bac78955e4f816a0d3dd619fe02c` | **版本 `v0.45.3`** — **`gitmono-dev/mega2`**：`repository-gates.yml` run `47410794937` (`success`)、`mono-engine-deploy.yml` run `47410794939` (`success`)、本地+远端两步解引用标注 tag `v0.45.3`（`tag_sha=e5c1b6825b08f01e7867ba03c4259aa1282f4b2e` -> `peeled=cf609cccb213df24618c37cec550c983053ed645`）、人工 Release `https://github.com/gitmono-dev/mega2/releases/tag/v0.45.3`、`docker.yml` run `47453208033` (`success`：`release-gate` / `arm64` / `amd64` / `docker` 全绿)；**`gitmono-dev/megaui`**：`ci.yml` run `47002280303` (`success`)、本地+远端两步解引用标注 tag `v0.45.3`（`tag_sha=897648eeac8255508f0fa89ee3ab825d3c93c323` -> `peeled=3f33e7690d35bac78955e4f816a0d3dd619fe02c`）、人工 Release `https://github.com/gitmono-dev/megaui/releases/tag/v0.45.3`、`docker.yml` run `47453225616` (`success`：`release-gate` / `amd64` / `arm64` / `docker` 全绿) |
| `CPS-09` | `2026-12-05 01:15:45 UTC` | `PASS`（0 P0 / 0 P1） | ER-08 parity 核验唯一版本面 `Cargo.toml`（`0.45.3`）；最终树 5 门 C 全绿：`cargo +nightly fmt --all --check` exit 0、`cargo clippy --all-targets --all-features -- -D warnings` 0 warnings、`source .env.test && cargo test --all`（`MEGA2_IT_SKIP_GIT_CLI` 未设置）**exit 0：24 targets / 4,061 passed / 0 failed / 3 ignored（严格等于 `CARD_BASE` 基线 3）**、`cargo build` 与 `cargo build --tests` 均 0 warnings；精确 4 文件暂存守卫、`Cargo.toml`/`Cargo.lock` 暂存区与工作区零变更及相对 `CPS08_MEGA2_SHA = cf609cccb213df24618c37cec550c983053ed645` 版本一致（`0.45.3`）四项单门全过；4 份文档版本/tag/Release/D run ID 交叉核对一致且零未脱敏凭据 | 精确 4 文档同步：`docs/plan/plan-20261201-cedar-path-scope-authz.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`、`docs/plan/plan-long.md`（`SB-02`）；全部 30 卡均达 `done / complete`，关闭 `DEFER-UN-01`/`DEFER-BRH-01`，收口 `DEFER-BRH-02` 写入口并移交 `DEFER-CPS-01`，交付 `DEP-CPS-02` 解除 `DEP-SPB-01`/`02` | 本提交（组外终态仅证据收口，不修改版本面） | `N/A`（无版本收口；自身 `main` 推送 D 门按终止链末端提交例外留待下一次 `plan-status.md` 例行同步补记） |

## Review log

Result 只允许 `PASS` 或 `FAIL`。`FAIL` 必须列出 P0/P1 条目并在下一轮复审关闭；P2 可由具名责任人书面接受为 residual risk，但不改变本轮 `FAIL` 记录（ER-05）。

| Round | Scope | Result | P0/P1 | P2 处置 | Evidence |
|---|---|---|---|---|---|
| R1 | 计划全量 + `plan-status.md` + `README.md`（Codex + Claude 隔离双审） | `FAIL` | P0-1 与 P1-1..P1-12 | R1 全部 P2 已采纳修复 | R1 于 `2026-12-01 15:56:00 UTC` 完成；R2 于 `2026-12-01 16:21:01 UTC` 完成 |
| R2 | 计划全量 + `plan-status.md` + `README.md`（Codex + Claude 隔离双审） | `FAIL` | P0-1 / P1-1..P1-9 | R2 全部 P2 已采纳修复 | R2 于 `2026-12-01 16:34:42 UTC` 完成；R3 于 `2026-12-01 16:41:17 UTC` 完成 |
| R3 | 计划全量 + `plan-status.md` + `README.md`（Codex FAIL + Claude FAIL） | `FAIL` | P0：无；P1-1..P1-6（P1-1/2/4/5/6 于 R4 闭合） | R3 全部 P2 已采纳修复 | R3 于 `2026-12-01 17:44:50 UTC` 完成；R4 于 `2026-12-01 18:04:00 UTC` 完成 |
| R4 | 计划全量 + `plan-status.md` + `README.md`（Codex FAIL + Claude FAIL） | `FAIL` | P0：无；P1-1（G-03 严格计数）与 P1-2（`CPS-09` VER2 合并门；P1-2 于 R5 闭合） | R4 全部 10 项 P2 已采纳修复 | R4 于 `2026-12-01 18:28:36 UTC` 完成；R5 于 `2026-12-01 18:33:20 UTC` 完成 |
| R5 | 计划全量 + `plan-status.md` + `README.md`（Codex FAIL + Claude FAIL） | `FAIL` | **P0：无**；**P1-1**（双审：部分多端点路由卡与若干含复合子句 AC 按严格单谓词计数仍超上限）——已于 R6 逐端点拆出 `CPS-20..CPS-28`、将 `CedarContext::new`/`as_entities` 零命中移入 VER 单门、单谓词化 `CPS-03`/`05`/`07`/`08`/`09`/`10`/`13`/`16`/`19` 彻底闭合，待 R6 复审 | R5 全部 8 项 P2（Codex 2 项 + Claude 6 项：升级 `GC-11` 在深度 0 遇 `,`/外层 `}` 停止兼容 `push_queue_service.rs:595`、完整遮罩文本跨行匹配 `x.unwrap\n()`、改用 `--diff-base "$CARD_BASE"` 消除坐标偏移与退出码 1 歧义、修正 GC-11 口径 `context.rs:49` 描述、`CPS-09` 变量捕获防 SIGPIPE 与 ER-08 parity 预检、`CPS-15`/`CPS-14` 显式说明 `Match` 伴随 `role_differences` 组合）已全部采纳修复 | R5 评审于 `2026-12-01 18:50:47 UTC` 完成；R6 修订于 `2026-12-01 18:52:16 UTC` 完成，提交 Codex + Claude R6 复审 |
| R6 | 计划全量 + `plan-status.md` + `README.md`（Codex FAIL + Claude FAIL） | `FAIL` | **P0：无**；Codex：2 P1（`CPS-06`/`CPS-25` `shadow` 放行并记日志与 `403` 零副作用复合谓词、捆绑退役 `/cancel-all` & `/remove` `410`）；Claude：2 P1（`CPS-19` VER3 全文件 `rg` 误命中 `decide_acl_change:50`、6 张代码卡把 ER-06 文档推给后续卡）——已于 R7 全部闭合 | R7 已全量吸收 Claude 全部 7 项 P2（`CPS-16` VER2 函数体可执行命令、G-09 直接拆分谱系一致、单谓词与拆分测试名、退役 `410` 统一归 `CPS-14`、删 `CPS-21` 无 AC 对应的 `move_entry_trunk_regression`、`GC-11` 泛型 `<...>` 深度跟踪、`CPS-02` 同卡 `contract.md`） | R6 评审于 `2026-12-01 19:08:08 UTC` 完成；R7（`2026-12-01 19:21:28 UTC`）增拆 `CPS-29` 至 29 卡并全量闭环，提交 Codex + Claude R7 复审 |
| R7 | 计划全量 + `plan-status.md` + `README.md`（Codex FAIL + Claude FAIL） | `FAIL` | **P0：无**；Codex：2 P1（`CPS-14` VER3 跑错模块未测 `410`、`GC-11` 跳过 `>>` 导致嵌套泛型后生产代码被漏检）；Claude：3 P1（`CPS-14` VER3 应改跑 `push_queue_router::tests::tp06_gone_handlers_return_410` + 补 `preview_router::tests::path_provision_is_storage_only`、`ADR-CPS-03` 仍把退役 `410` 绑在 `CPS-06`/`CPS-25`、`CPS-09` AC3 漏掉 `CPS-29`）——已于 R8 全部闭合 | R8 已全量吸收 Codex 2 P2 与 Claude 10 P2（修复 `GC-11` 嵌套泛型 `>>` 与 `a < b`、统一实施顺序直接父卡谱系、修正 `REL-CPS-01` 代码卡数 `26`、修订历史按 UTC 升序、`CPS-13` 同卡 ER-06 文档门、`CPS-19` `QueueExecutionDecision::Freeze` 与 `shadow` 日志 `resource` 路径化、`artifacts_router.rs` 精确锚点、拆分跨 AC 复合测试名并验证各路由 `shadow` 接线与 `CPS-23` 零对象写入） | R7 评审于 `2026-12-01 19:34:32 UTC` 完成；R8（`2026-12-01 19:49:43 UTC`）全量闭环并提交 Codex + Claude R8 复审 |
| R8 | 计划全量 + `plan-status.md` + `README.md`（Claude PASS + Codex FAIL） | `FAIL` | **P0：无**；**Claude：`VERDICT: PASS`（0 P0 / 0 P1）**；Codex：唯一 1 项 P1（`CPS-14` VER4 `path_provision_is_storage_only` 仅核对 OpenAPI 路由列表未发真实 HTTP 请求断言 `404`）——已于 R9 新增 `CPS-30`（`api_router.rs` `review_path_provision_returns_404` 真实 `oneshot` 断言 `404`）并在 `CPS-14` VER4 直接引用彻底闭合 | R9 全量吸收 Claude R8 全部 6 项 P2（拆分 `CPS-01` `repos_legacy_non_slash_warns`/`_skips_index`、为 `CPS-14` VER3 补 `source .env.test && `、统一 `preview_router.rs:733-741` 锚点、更新 `GC-11` 口径说明含 `api_router.rs:156,180`、统一轮次表述）；并在此登记 R8 实测通过的 8 组 `GC-11` 边界用例：① `push_queue_service.rs` 全文件 exit 0；② `context.rs` exit 1 精准命中 `:49`；③ `--diff-base HEAD preview_router.rs` exit 0；④ 缺失文件 exit 2；⑤ `#[cfg(test)] fn t() -> Result<Vec<u8>, Vec<u8>>` 后接生产 `.unwrap()` exit 1 精准命中生产行；⑥ `#[cfg(test)] pub hook: Option<Arc<dyn Fn() + Send + Sync>>,` 后接生产 `.unwrap()` exit 1 精准命中生产行；⑦ `#[cfg(test)] const` 含 `16 >> 2`/`1 < 2`/`1 << 4` 后接生产 `.expect()` exit 1 精准命中生产行；⑧ 含嵌套泛型测试且无生产 panic exit 0；实测 `api_router.rs` 全文件精准命中既有 `:156,:180` 故 `CPS-30` 使用 `--diff-base "$CARD_BASE"` | R8 评审于 `2026-12-01 19:54:46 UTC` 完成；R9（`2026-12-01 19:58:57 UTC`）增拆 `CPS-30` 至 30 卡并提交 Codex + Claude R9 复审 |
| R9 | 计划全量 + `plan-status.md` + `README.md`（Claude PASS + Codex FAIL） | `FAIL` | **P0：无**；**Claude：`VERDICT: PASS`（0 P0 / 0 P1）**；Codex：唯一 1 项 P1（`CPS-30` 仅改 `#[cfg(test)]` 却在 G-04 计为 `landing=1; prod-files=1`，应依 `plan-template.md:431` 记为 `0/0`）——已于 R10 同步修正卡内与审计表彻底闭合 | R10 全量吸收 Codex 3 P2 与 Claude 7 P2（`CPS-30` 拆清 AC2/AC3 为 `3/8`、VER1 改跑 `api::api_router::tests`、锚点修正为 `202-238` 并补充 G-02/GC-01 合规说明、`CPS-14` 描述 `26 -> 27`、`plan-status.md:1998` `DEP-CPS-03` 覆盖 `CPS-01..07/10..30` 与 `CPS-14`、还原修订历史 R5 行原卡数 `28`、明确 `:31` 既有路由表测试 vs `CPS-30` HTTP `404` 区分、`CPS-01` 明确 `repos_legacy_non_slash_skips_index` 落位 `builder::tests`） | R9 评审于 `2026-12-01 20:02:45 UTC` 完成；R10（`2026-12-01 20:10:29 UTC`）全量闭环并提交 Codex + Claude R10 复审 |
| R10 | 计划全量 + `plan-status.md` + `README.md`（Claude PASS + Codex FAIL） | `FAIL` | **P0：无**；**Claude：`VERDICT: PASS`（0 P0 / 0 P1）**；Codex：唯一 1 项 P1（「完成判据」将非零通过用例数笼统套用到 `GC-11`/静态守卫等非测试 VER 命令）——已于 R11 明确区分测试命令与静态守卫/配置/人工门彻底闭合 | R11 全量吸收 Claude R10 全部 5 项 P2（`GC-11` 区分 `--diff-base` 与全文件目标、`G-01..G-13` 引用、`CPS-30` 补 `plan-template.md:416` 独立 API 切面依据、追溯表 `CPS-14` 统一 `api_router.rs:202-238`、`plan-status.md:1998` 格式与 UTC 时间戳） | R10 评审于 `2026-12-01 20:12:54 UTC` 完成；R11（`2026-12-01 20:14:48 UTC`）全量闭环并提交 Codex + Claude R11 复审 |
| R11 | 计划全量 + `plan-status.md` + `README.md`（Codex FAIL + Claude FAIL） | `FAIL` | **P0：无**；双审共指唯一 1 项 P1（完成判据新增的「全部 `cargo test` 零跳过」与仓库既有 `#[ignore]` 用例冲突——如 `api::` 命中 `snapshot_reader_retention_tests.rs:450`、`--all` 命中全部 5 条既有 `#[ignore]`）——已于 R12 在「Verification 判定口径」明确定义软跳过 vs 既有 5 条 `#[ignore]` 基线守恒并由 `GC-06`/完成判据统一引用彻底闭合 | R12 全量吸收 Claude R11 全部 5 项 P2（「任务卡粒度规则（强制）」导语补 `G-01..G-13`、统一口径单一事实源、完成判据补 `0 warnings`/无 crate `#[allow]` 与 `Rollback mode` 核验、`plan-status.md:1998` 时间戳置入括号内）；并实测登记全部 18 个目标文件 `GC-11` 基线退出码：**14 个全文件目标全部 `rc=0`**（`builder.rs`、`authz_audit.rs`、`resource.rs`、`policy/mod.rs`、`cedar_guard.rs`、`git_protocol/mod.rs`、`traces/auth.rs`、`tag_router.rs`、`artifacts_router.rs`、`merge_queue_router.rs`、`mono_api_service/authz.rs`、`push_queue_service.rs`、`buck_router.rs`、`group_permission.rs`）；`context.rs` `rc=1` 仅命中 `:49`（由 `CPS-16` 清除）；3 个 `--diff-base` 文件命中既有 GC-13 遗留（`entitystore.rs:217-440`、`preview_router.rs:443,445`、`api_router.rs:156,180`） | R11 评审于 `2026-12-01 20:17:13 UTC` 完成；R12（`2026-12-01 20:19:00 UTC`）全量闭环并提交 Codex + Claude R12 复审 |
| R12 | 计划全量 + `plan-status.md` + `README.md`（Codex PASS + Claude FAIL） | `FAIL` | **P0：无**；**Codex：`VERDICT: PASS`（0 P0 / 0 P1 / 2 P2）**；Claude：唯一 1 项 P1（`source .env.test && cargo test --all` 仓库既有环境相关软跳过——`lock.rs:406`、`snowflake_worker.rs:126`、`server_signing.rs:908`、`test_support.rs:27,33,47,53,62,67` 另复核发现 `integration_vault.rs:886,936` 与 `integration_oci.rs:547`——与笼统的「全部 `cargo test` 零软跳过」冲突）——已于 R13 在「Verification 判定口径」「测试矩阵」「完成判据」精准区分 focused/`(new)` 零软跳过 vs `--all` 既有无关环境软跳过 `CARD_BASE` 基线守恒并规定 `--nocapture` 检测口径彻底闭合 | R13 全量吸收 Codex 2 P2 与 Claude 4 P2：① 修正默认特性（`Cargo.toml:27` `default = []`）下 `--all` 既有 `#[ignore]` 计数为 **3 条**（`snapshot_reader_retention_tests.rs:450`、`smart.rs:2714`［裸 `#[ignore]`，无 reason 字符串］、`native_projection_tests.rs:440`），`integration_fastcdc_libra.rs:340,442` 2 条位于 `#![cfg(feature = "fastcdc")]` 下仅 `--features fastcdc` 出现；② 在 `GC-11` 注明 `CPS-03` 新建文件 `src/contract/policy/scope.rs` 基线 `N/A`（建成后全文件模式 `rc=0`）；③ 实测补全 3 个 `--diff-base` 文件双模式退出码：`src/contract/policy/entitystore.rs`（`full_rc=1` 命中 16 处 `:217-440` / `--diff-base HEAD rc=0`）、`src/api/router/preview_router.rs`（`full_rc=1` 命中 2 处 `:443,445` / `--diff-base HEAD rc=0`）、`src/api/api_router.rs`（`full_rc=1` 命中 2 处 `:156,180` / `--diff-base HEAD rc=0`），与前 14 个全文件 `rc=0` 及 `context.rs` `full_rc=1`（`:49`）共同闭环全部 18 个既有目标文件 + 1 个新建文件；④ 修正 `:317` → 「任务卡粒度规则（强制）」导语（`:319`）锚点 | R12 评审于 `2026-12-01 20:22:16 UTC` 完成；R13（`2026-12-01 20:25:42 UTC`）全量闭环并提交 Codex + Claude R13 复审 |
| R13 | 计划全量 + `plan-status.md` + `README.md`（Codex FAIL + Claude FAIL） | `FAIL` | **P0：无**；Codex 2 P1 + Claude 1 P1 共指 R13 `--all -- --nocapture` + `rg` 封闭清单判据的两处缺陷：① 漏列默认编译的 `tests/integration_website_auth.rs:131-136`（`.env.test:35` 默认注释 `WEBSITE_IT=1`）；② `test_support.rs` 使用 `tracing::warn!` 受全局订阅器竞态影响且 `rg` 会误命中生产日志——已于 R14 移除不可靠的 `--nocapture` 文本筛查，改为统一 `source .env.test && cargo test --all` 结合「`exit 0` / `0 failed` / `MEGA2_IT_SKIP_GIT_CLI` 未设或为 `0` / `ignored == 3 == CARD_BASE` + 静态 diff 零新增软跳过 + 全部本计划 focused 过滤器非零通过」联合闭环 | R14 全量吸收 Claude R13 全部 4 项 P2：① 同步 `plan-status.md:1661,1681` 与 `README.md:1052` 均推进至 R14 双审阶段；② 统一 ER-04/`CPS-08`/`CPS-09`/测试矩阵/完成判据全篇命令为 `source .env.test && cargo test --all`；③ 将运行时 `--nocapture` 计数改为静态 diff 零新增软跳过基线；④ 修正行号与章节名引用为「任务卡粒度规则（强制）」导语 | R13 评审于 `2026-12-01 20:29:16 UTC` 完成；R14（`2026-12-01 20:41:02 UTC`）全量闭环并提交 Codex + Claude R14 复审 |
| R14 | 计划全量 + `plan-status.md` + `README.md`（Claude PASS + Codex FAIL） | `FAIL` | **P0：无**；**Claude：`VERDICT: PASS`（0 P0 / 0 P1 / 5 P2）**；Codex：唯一 1 项 P1（各卡及测试矩阵中的 focused `cargo test -p mega2 --lib ...` 缺少 `plan-template.md:247,260` 要求的 `source .env.test && ` 前缀）——已于 R15 全篇统一补齐并经脚本断言零残留裸 `cargo test` 命令彻底闭合 | R15 全量吸收 Codex 1 P2 与 Claude 全部 5 项 P2（`CPS-08` `cargo test --all` 补齐 `source .env.test && `、移除易漂移行号统一引用「任务卡粒度规则（强制）」导语、补齐 `CARD_BASE` 静态 diff 零新增 `#[ignore]`/软跳过可执行三分支守卫、明确 `ignored == 3` 为全部 `test result:` 行求和并注明 `Cargo.toml:24` `doctest = false`、明确 `api::` 子串命中范围 `api::`/`orbit_api::`/`orbit_bin_api::`/`contract::api::`/`common::errors::api::` 均零软跳过） | R14 评审于 `2026-12-01 20:45:33 UTC` 完成；R15（`2026-12-01 20:46:46 UTC`）全量闭环并提交 Codex + Claude R15 复审 |
| R15 | 计划全量 + `plan-status.md` + `README.md`（Claude PASS + Codex FAIL） | `FAIL` | **P0：无**；**Claude：`VERDICT: PASS`（0 P0 / 0 P1 / 3 P2）**；Codex：唯一 1 项 P1（`Verification 判定口径` 静态 diff 守卫将 `libra diff` 直接管道给 `awk` 且未开 `pipefail`，会掩盖 `libra diff` 非零退出码，0 P2）——已于 R16 拆分为先捕获 `raw="$(libra diff ...)" || exit` 再 `awk` 彻底闭合 | R16 全量吸收 Claude R15 全部 3 项 P2（与 Codex P1 同源的 `libra diff` 退出码捕获、字面化 `printf '%s\n' "$added" | rg -n ...` 三分支命令、以及新建 `src/`/`tests/` 文件如 `src/contract/policy/scope.rs` 的全文件三分支 `rg` 扫描防未跟踪文件漏检） | R15 评审于 `2026-12-01 20:49:10 UTC` 完成；R16（`2026-12-01 20:55:10 UTC`）全量闭环并提交 Codex + Claude R16 复审 |
| R16 | 计划全量 + `plan-status.md` + `README.md`（Codex PASS + Claude PASS） | `PASS` | **P0：无；P1：无**（Codex R16：`VERDICT: PASS`［0 P0 / 0 P1 / 0 P2］；Claude R16：`VERDICT: PASS`［0 P0 / 0 P1 / 3 P2］，R15 唯一 P1 与全部 P2 在同一冻结修订上全部闭环） | Claude R16 保留 3 项非阻断 P2 提示供实施期 ER-05 留意（`(?i)skipping` 命中生产日志时由 ER-05 人工裁决是否属测试提前返回跳过、自动从 `libra status --short` 汇总新建 `??` 文件、在子 shell 中运行含 `exit` 的守卫片段） | 双评审于 `2026-12-01 20:58:11 UTC` 在同一冻结修订上双双给出 `VERDICT: PASS`；执行精确三文件签名提交并推送 `origin/main` |

## 非目标与延后项

| ID | 延后内容 | 原因 | 重启条件 | 承接位置 |
|---|---|---|---|---|
| DEFER-CPS-01 | 将 `config/config-review.toml` 默认 `cedar.enforcement` 从 `"off"` 切换为 `"enforce"` | 需满足 `docs/manual/authz.md` 的 7 天 `shadow` 灰度观察窗口；同时 Plan B 开启 `[bot_auth]` 时会在启动校验强制要求 `enforcement = "enforce"` | 生产 review 集群完成 7 天 `shadow` 零误报审计，或随 Plan B 启用 `[bot_auth]` | 运维配置变更 / Plan B `SPB-01` 启动强门禁 |
| DEFER-CPS-02 | 人类 PAT 细粒度 scope 与独立过期策略 | 保持本计划聚焦路径级 ACL 与统一原语，不扩大数据库迁移与 `megaui` PAT UI 范围 | 需为人类 PAT 提供可配置路径/动作 scope 时 | 既有 `DEFER-BRH-04` 后续专项计划 |
| DEFER-CPS-03 | 收窄型子路径包含不变量（允许子路径比祖先路径更严格并在多文件 Git `receive-pack` / CL merge 时校验全部受影响子前缀） | 本期 `ADR-CPS-01` 采用祖先链并集增量授权避免跨 Git/CL 树遍历多行为轴 | 业务需要「祖先路径广泛授权但个别子目录收紧更严权限」时 | 后续专项 ADR + 新日期计划 |
| DEFER-CPS-04 | `preview_router` HTTP 读路由（`GET /blob`、`GET /tree` 等）Cedar `viewRepo` 强制求值 | 当前仅 `cl_router` GET 与 `ceres/traces/auth.rs` 求值 `viewRepo`，补齐全部代码浏览读路由属独立读路径保护轴 | 业务要求在 HTTP 代码浏览层按路径隔离只读可见性时 | 后续专项 ADR + 新日期计划 |
| DEFER-CPS-05 | `artifact_objects` 全局 UUID 对象存储的按仓所有权绑定与跨仓 OID 防复用隔离 | 当前 `artifact_objects` 为全局 UUID 寻址无 `repo` 外键，本期已确保 `batch`/`upload_object_fallback`/`commit` 均按 URL 仓路径 `PushRepo` 授权，对象级跨仓归属需独立 DB 迁移与存储键演化 | 业务要求单仓内强制禁止引用其它仓已上传 OID 或按仓隔离对象存储命名空间时 | 后续专项迁移计划 |

## 完成判据

计划只有在以下条件全部满足后才能标记完成：

- [x] 全部 30 张任务卡满足粒度规则 `G-01..G-13`（G-13 不适用）：无未登记 `L` 例外、无 `XL` 卡、无碎片卡、写集冲突均已消解，「任务卡粒度审计表」与各卡 `Granularity` 行逐字段一致。
- [x] 全部非延后任务的 acceptance criteria 已满足，且 `Lifecycle=done` **且** `Acceptance=complete`（ER-04）。
- [x] 全部任务的 Verification 命令均已运行并严格满足「Verification 判定口径」（本计划新增 `(new)` 用例与全部卡内 focused `cargo test` 非零通过、`0 failed` 且静态核验零新增软跳过、`MEGA2_IT_SKIP_GIT_CLI` 未设置或为 `0`、零新增 `#[ignore]`、默认特性 `--all` `ignored == 3 == CARD_BASE` 基线并在「实施证据汇总」如实记录；静态守卫、配置校验与人工核对项按各自声明判据通过）。
- [x] **计划完成门 / 全量收口门：** 在 `CPS-08` bump 后最终待提交树（及 `CPS-09` 推送 `main` 前）`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`source .env.test && cargo test --all`（遵循「Verification 判定口径」核对 `exit 0`、`0 failed`、`MEGA2_IT_SKIP_GIT_CLI` 未设/为 `0`、默认特性 `ignored == 3` 及 diff 零新增软跳过）、`cargo build`、`cargo build --tests`（均须 `0 errors / 0 warnings` 且不新增 crate 级 `#[allow(...)]`）与双形态运行时 `/api/openapi.json` 全绿。
- [x] 每张卡的 `Rollback mode` 已验证或已登记不可验证原因（如 `immutable-release` / `forward-only`）。
- [x] 成对双语用户手册（`docs/manual/authz.md`、`docs/manual/authz.en.md`）与 `docs/refactoring/contract.md` 已同步。
- [x] 代码 review 最终结论为 `PASS`，P0/P1 全部关闭。
- [x] `CPS-14` 经 `ADR-CPS-04` 8 表面兼容审计确认 `patch` 足够，且 `CPS-08` 完成唯一双仓同版本 `patch` 发布、两仓本地与远端两步解引用标注 tag `v<version>` 一致、两仓人工 GitHub Release 与全部远端 D 门全绿（唯一 tag Docker D 不可延期）。
- [x] 本计划未新建证据文件或证据文件夹；全部验收摘要、提交 SHA、run ID 与发布证据均写在「实施证据汇总」内（`CPS-09` 自身 D 按终止链末端提交例外补记）。
- [x] 「修订历史」已记录全部规范性变更（G-09），带 UTC 秒级时间。
- [x] [`plan-status.md`](plan-status.md)、[`README.md`](README.md) 与 [`plan-long.md`](plan-long.md)（`SB-02`）已同步本计划最终状态与 `DEFER-UN-01`/`DEFER-BRH-02` 收口记录。
