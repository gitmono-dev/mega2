[English](authz.en.md) · 中文

# 认证与权限管理

本文面向运维与平台所有者，说明 **website 负责认证、mega2 负责授权** 的边界与运维口径。开发契约细节见 [`../refactoring/website-auth.md`](../refactoring/website-auth.md) 与 [`../refactoring/contract.md`](../refactoring/contract.md)；Kill Switch 脚本实现细节见 [`../refactoring/integration.md`](../refactoring/integration.md)。

术语约定：**认证** = website Better Auth 会话与 Mono access token / SSH 公钥身份；**授权** = mega2 Cedar 三态（`off` / `shadow` / `enforce`）对 HTTP guard 与 Git push 的判定。

本文中 **website** 是认证服务的角色名；Compose 服务名 `website-next`、隔离账户库名 `website` 与 `MEGA_OAUTH__WEBSITE_*` 配置键均按现有实现保留。

---

## 认证路径

浏览器身份**只**信任 website Better Auth。mega2 **不签发** session cookie，也**不**直连读取 website 的 user/session 表。与 [`../refactoring/website-auth.md`](../refactoring/website-auth.md) §1 一致：

```text
Browser
  │ Cookie: better-auth.session_token
  │     或  __Secure-better-auth.session_token
  ▼
mega2 HTTP (/api/v1/*)
  │ SessionUser extractor → WebsiteSessionStore::load_user
  │ GET {oauth.website_api_base_url}/api/auth/get-session
  ▼
映射 LoginUser → 注入请求
```

失败一律 HTTP 401（`Login first`），禁止回退到硬编码 admin stub。生产路径禁止旁路 get-session、恢复双后端、或在 mega2 签发 JWT 冒充会话。

Cookie / CORS 要点（与 website-auth.md §1 一致）：默认按优先级尝试 `better-auth.session_token` 与 `__Secure-better-auth.session_token`；须转发完整 `name=value`；`oauth.allowed_cors_origins` 须含前端 origin 且带 credentials；日志不得打印完整 cookie / token。

双轨认证（与 website-auth.md §3 一致）：

| 通道 | 机制 | 状态 |
|---|---|---|
| `/api/v1` 浏览器 | Cookie → get-session → `SessionUser` | 已落地 |
| API Bearer | Mono `access_token` → `AccessTokenUser` | 保留 |
| Git HTTP / LFS | Bearer 或 Basic password = token | 保留 |
| SSH | 公钥 → `ssh_keys.username` | 保留 |

字段映射（website-auth.md §2）：website `name` → mega2 `LoginUser.username`（Cedar principal / Git actor）；`id` → `website_user_id`；`role` **不**进入结构体——管理权以 mega2 ACL / Cedar 为准。

---

## 权限模型

授权事实源是库内 `/.mega_cedar.json` 实体 + `mega_policies.cedar` 策略，经 `[cedar].enforcement` 三态消费（详见 [`../refactoring/contract.md`](../refactoring/contract.md)）。

- **资源归一与多路径仓库 EUID 规范（ADR-UN-05 / CPS-01 / CPS-16 / CPS-13）：** `/.mega_cedar.json` 的 `repos` 分区要求每一项均提供可解析为合法 `SaturnEUid` 的字符串 `euid` 字段（缺失、非字符串或无法解析均以 `BuilderError::InvalidUid` 拒收并保留上一有效快照）；以 `/` 开头的规范仓库实体 ID 仅接受 `"/"` 或无尾斜杠 `"/<seg>[/<seg>...]"`（禁止非根尾斜杠、`//`、`.`、`..`、NUL/控制字符，且外层 JSON 键必须与 `euid` 完全一致）；遗留非 `/` 键（如 `Repository::"repo"`）保留向后兼容解析但记录 `event=authz_legacy_non_canonical_repo_key_ignored` 告警并在路径解析索引中跳过。共享同步求值器 `evaluate_additive_path_action`（`OnceLock` 缓存 `(Schema, PolicySet, Authorizer)` 并直接复用 `EntitySnapshot::entities()`）按组件边界沿最长前缀到根 `Repository::"/"` 执行**祖先链并集增量求值**（任一祖先仓库允许即放行：根/中间祖先角色与根公开读在后代路径持续生效，仅具某子路径角色的主体对兄弟路径与根路径拒绝）；Git `decide_push` 与 Traces `cedar_allows` 已正式接入该共享求值器（零每请求 `CedarContext::new` 重建）；收窄型子路径多文件包含校验（`DEFER-CPS-03`）与 `preview_router` HTTP 读路由 `viewRepo`（`DEFER-CPS-04`）延后。
- **组层级：** admin → `matainer` → reader。`matainer` 为历史拼写现状（治理延后 DEFER-UN-06）；策略与 fixture 均按该字面量求值。
- **多仓角色审计投影（CPS-15）：** `authz-audit` 的 `RoleProjection` 全局根角色集合（`admins` / `maintainers` / `readers`）与 `closure_only_admins` 严格限定于根仓 `Repository::"/"`，非根子仓角色成员按仓 EUID 分键落入带 `#[serde(default)]` 的 `subrepo_roles`（向后兼容历史已批准 `BaselineArtifact` JSON 反序列化）。对存量仅含根仓的快照，`compare` 输出零变化；若历史基线曾将子仓或遗留非 `/` 仓管理员混入全局 `admins` 且快照未变，升级后 `compare` 会返回 `DiffVerdict::Match`（摘要一致）并**同时**伴随非空 `role_differences`（根角色集合收窄导致原非根管理员显示 `lost the role`、`closure_count` 同步降低），属预期投影收窄而非快照被篡改，确认后可重新生成并审批新基线。
- **admin 单源与全仓 6 域 23 处管理路由统一收口（UN-04 / CPS-07）：** `ensure_admin`（委托 `ensure_admin_with_scope(..., &RequestScope::Unconstrained)`）覆盖全仓 6 个管理路由域共 23 处调用——含 18 处 `LoginUser` 路由（`admin_router` 3、`group_router` 9、`push_queue_router` 6）与 5 处 `WriteActor` 路由（`repo_router` `POST /api/v1/repo/clone` 1、`commit_router` `PUT /api/v1/commits/{sha}/binding` 1、`webhook_router` `POST`/`GET /api/v1/webhooks` 与 `DELETE /api/v1/webhooks/{id}` 3）。在 `off` 下维持既有 `check_is_admin`（Redis 缓存直属 `UserGroup::"admin"`）零回归；在 `shadow` 下经 `authorize_http_action(..., ActionEnum::AddAdmin, "/")` 记录 `authz_would_deny` 分歧并保持旧放行/拒绝判定不变；在 `enforce` 下全部 23 处统一收口至根仓 `Repository::"/"` Cedar `AddAdmin`（支持直属、传递与自定义根 `admins` 组，拒绝仅具子仓管理员权限或普通用户，受 `RequestScope` 约束，并在 `SharedEntityStore` 根快照缺失/脏态时 fail-closed 返回 `403`）。策略文件中不得再硬编码个人 admin 特例。
- **Webhook 管理（BRH-05）：** `/api/v1/webhooks`（`POST` / `GET`）与 `/api/v1/webhooks/{id}`（`DELETE`）仅在 review 形态挂载，全部要求经认证身份（`WriteActor`：cookie 会话或 Mono PAT，匿名返回 `401`）且具备管理员权限（`ensure_admin`，非管理员返回 `403`），鉴权先于任何存储访问。
- **Review 产品写（BRH-06 / BRH-07 / BRH-24 / BRH-26 / CPS-04 / CPS-20 / CPS-17 / CPS-21）：** `POST /api/v1/create-entry`、`POST /api/v1/delete-entry`、`POST /api/v1/move-entry` 与 `POST /api/v1/edit/save` 在 review 形态均要求经认证身份（`MaybeWriteActor` + `write_requester`：cookie 会话或 Mono PAT，匿名返回 `401`；`libra` 指向 review 时须携带 PAT）；全部 4 条写路由均已结合可选 `Extension<RequestScope>` 经 `authorize_http_action(..., ActionEnum::PushRepo)` 执行三态 Cedar 授权——其中 `create-entry` 与 `delete-entry` 按 `join(json.path, json.name)`（`name` 为空回退 `json.path`）、`edit/save` 按 `payload.path`、`move-entry` 对 `from_path`（`join(from_path, from_name)`）与 `to_path`（`join(to_path, to_name)`）双路径分别鉴权（`enforce` 下任一路径权限不足返回 `403` 且零树变更，目标路径或其祖先具 `maintainer` 放行；`shadow` 放行并记录 `authz_would_deny`；`off` 维持放行）；处理器在调用服务前将载荷 `author_username` 强制覆盖为认证用户名（CL 创建/复用、`trigger_check` 与 commit binding 均绑定认证主体，请求体中伪造的作者被忽略）；携带显式复用 `mode=TryReuse(Some(link))` 时，路由层先预检目标 CL 存在性（不存在返回 `404`）、属主（`username == actor.username`）、`Open` 状态以及 `edit/save` 的 `build_repo_path` 一致性（任一不满足返回 `403`，零 DB 与对象存储写入），随后服务层在调用 `put_objects` 与写入对象行之前开启单 DB 事务（带 `SET LOCAL lock_timeout = '5s'`）以 `SELECT … FOR UPDATE` 锁定 CL 行并复核属主、`Open` 状态与服务端权威 `build_repo_path`（并发关闭或路径复核冲突回滚并返回 `409 Conflict`、锁等待触发 `SQLSTATE 55P03` 超时回滚并返回 `503 Service Unavailable`，均零对象与 DB 行写入）；`storage-only`（`push_policy=trunk`）跳过显式复用预检、行锁复核与 Cedar `PushRepo` 检查，继续按 `git.push_auth` 鉴权并保留载荷 `author_username` 语义不变。
- **Review Tag 写（BRH-14 / CPS-11 / CPS-22）：** `POST /api/v1/tags` 与 `DELETE /api/v1/tags/{name}` 在 review 形态均要求经认证身份（`MaybeWriteActor` + `write_requester`：cookie 会话或 Mono PAT，匿名返回 `401`；`libra` 指向 review 时须携带 PAT）；两者均已结合可选 `Extension<RequestScope>` 经 `authorize_http_action(..., ActionEnum::PushRepo)` 执行三态 Cedar 授权——其中 `POST /api/v1/tags` 按规范化 `req.path_context`、`DELETE /api/v1/tags/{name}` 按 `normalize_tag_selector_path(query.path)`（空/缺省均回退 `"/"`），在 `enforce` 下仅具 `reader` 权限返回 `403` 且 `mega_tag` 零新增/零删除，目标路径或其祖先具 `maintainer` 放行，`shadow` 放行并记录 `authz_would_deny`，`off` 维持放行；`storage-only`（`push_policy=trunk`）继续按 `git.push_auth` 鉴权不变。
- **Commit Binding 管理（BRH-15）：** `PUT /api/v1/commits/{sha}/binding` 仅在 review 形态挂载，要求经认证身份（`WriteActor`：cookie 会话或 Mono PAT，匿名返回 `401`）且具备管理员权限（`ensure_admin`，非管理员返回 `403`），鉴权先于任何存储读写。
- **第三方仓库导入（BRH-12）：** `POST /api/v1/repo/clone` 仅在 review 形态挂载，要求经认证身份（`WriteActor`：cookie 会话或 Mono PAT，匿名返回 `401`）且具备管理员权限（`ensure_admin`，非管理员返回 `403`），鉴权先于 `sync_third_party_repo` 与任何导入存储访问。
- **Review Artifacts 写（BRH-13 / CPS-05 / CPS-18 / CPS-23 / CPS-24）：** 全部 3 条写路由 `POST /api/v1/repos/{repo}/artifacts/batch`、`PUT /api/v1/repos/{repo}/artifacts/objects/{oid}` 与 `POST /api/v1/repos/{repo}/artifacts/commit` 在 review 形态要求经认证身份（`MaybeWriteActor`：cookie 会话或 Mono PAT，匿名返回 `401`），鉴权先于存储读写与请求体读取；全部 Artifacts 路由均已移除 Axum `Path` 之后的二次百分号解码与有损 UTF-8 解码，合法单次编码（如 `org%2Fproject`）同时保持无前导 `/` 的持久化与读回仓键 `org/project` 并映射规范 Cedar 路径 `/org/project`，双重编码、遍历段（`.`/`..`）、空段、前导/尾斜杠或非法 UTF-8 均在读 body 前返回 `400 Bad Request`；上述全部 3 条 review 写路由（含 `upload_object_fallback` 在读体 `into_data_stream` 之前）均已结合可选 `Extension<RequestScope>` 经 `authorize_http_action(..., ActionEnum::PushRepo)` 按 `/<repo>` 执行三态 Cedar 授权（`enforce` 下仅具 `reader` 或兄弟仓权限者返回 `403` 且零 DB/对象存储写入，目标仓或其祖先 `maintainer` 放行；`shadow` 放行并记录 `authz_would_deny`；`off` 维持放行）；`storage-only`（`push_policy=trunk`）在合法单次编码下继续按 `git.push_auth`（`token` 路径令牌校验、`none` 允许匿名写入）保持不变。**对象级跨仓边界（`DEFER-CPS-05`）：** 底层 `artifact_objects` 表当前仍按全局 UUID 寻址且不含 `repo` 外键，单仓按 URL 仓路径 `PushRepo` 授权已完整闭合，对象级跨仓归属与 OID 防复用隔离留待后续专项迁移计划承接。
- **Review Buck 上传会话（CPS-12 / CPS-26 / CPS-27 / CPS-28）：** 全部 4 条写路由 `POST /api/v1/buck/session/start`、`POST /api/v1/buck/session/{cl_link}/manifest`、`POST /api/v1/buck/session/{cl_link}/file` 与 `POST /api/v1/buck/session/{cl_link}/complete` 在 review 形态要求 Cookie 登录态（`LoginUser`，匿名先返 `401`），分别按 `payload.path`（`/start`）与目标 CL 真实 `cl.path`（`/manifest`、`/file`、`/complete`；未知 `cl_link` 按 `GuardResource::UnknownLink` fail-closed）结合可选 `Extension<RequestScope>` 经 `authorize_http_action(..., ActionEnum::EditChangeList)` 执行三态 Cedar 授权。**防死会话设计：** `/start` 在预建 Draft CL 与 `buck_session` 之前即执行 `EditChangeList` 授权，避免无权调用方遗留孤儿 Draft CL/死会话；`/file` 在获取上传 permit（`try_acquire_upload_permits`）与读请求体（`to_bytes`）之前即完成授权；`/manifest` 与 `/complete` 被 `enforce` 拒绝时分别保持零 `buck_session_file` 落库与零 Git 提交/CL ref 副作用（目标路径或其祖先 `maintainer` 可完成 `/start → /manifest → /file → /complete` 全流程；`shadow` 放行并记录 `authz_would_deny`；`off` 维持放行）。
- **Review LFS 身份认证与上传授权（BRH-20 / BRH-23 / BRH-25）：** review 形态下全部认证 LFS 操作（upload batch、关闭 `anonymous_access` 时的 download batch 与 lock 读取/校验、以及 `POST /locks` / `POST /locks/{id}/unlock`）的 PAT 校验复用唯一非空 owner 的安全查询（`authenticate_traces_access_token`：`limit 2`、屏蔽 SQL 调试输出），保留 Basic（密码位 PAT）与 Bearer 两种凭据格式；重复 owner 的异常 PAT 统一返回 `401`，且 PAT 明文不写入 debug 级日志。review 回落到 mega2 自身的 upload batch 为每个对象签发 32 字节随机上传授权（`X-Mega-LFS-Upload-Grant`，Redis 仅以 SHA-256 哈希为键保存 `{oid, size, username}`、TTL 3600 秒并同步 `expires_at`）；review 下两个 mega2 传输别名 `PUT /info/lfs/objects/{oid}` 与 `PUT /api/v1/lfs/objects/{oid}` 一律在读体与写入对象存储之前校验该授权（与存储后端能否签名无关），授权缺失、过期、无效或 OID 不匹配均返回 `401`；`storage-only` 的静态 `git.push_auth` 与免授权 PUT 路径保持不变。
- **`pushRepo`：** 仅 maintainer / admin；公开仓库的 reader / 匿名不可 push。
- **merge 面：** `/api/v1/cl/{link}/merge` 与 merge queue 在 enforce 下受 guard 与主体判定约束（旧匿名入口 `POST /api/v1/cl/{link}/merge-no-auth` 已在 BRH-08 删除并返回 `404`）；`POST /api/v1/merge-queue/add` 与 `POST /api/v1/merge-queue/retry/{cl_link}`（仅 review 挂载，BRH-09 / CPS-06 / CPS-25）均要求经认证身份（`WriteActor`：cookie 会话或 Mono PAT，匿名返回 `401`）并按目标 CL 真实 `cl.path`（未知 `cl_link` 按 `GuardResource::UnknownLink` fail-closed）结合可选 `Extension<RequestScope>` 经 `authorize_http_action(..., ActionEnum::ApproveChangeList)` 执行三态 Cedar 授权（`enforce` 下仅具 `reader` 或跨兄弟路径权限者以及未知 `cl_link` 返回 `403` 且 `push_queue` 零新增/零变更，目标路径或其祖先 `maintainer` 放行；`shadow` 放行并记录 `authz_would_deny`；`off` 维持放行），鉴权先于入队与重试；改动 `/.mega_cedar.json` 的 CL **仅 admin** 可合（UN-19）。
- **匿名主体：** 匿名 fallback 为保留字 `User::"__anonymous__"`，不得写入 ACL/config 占用。
- **`ServicePrincipal` 策略上限与 `collaborateChangeList` 对称切分（ADR-SPB-02 / SPB-02）：** `mega.cedarschema` 新增独立主体类型 `entity ServicePrincipal;` 与 `action "collaborateChangeList"`（`viewRepo` 与 `collaborateChangeList` 接受 `principal: [User, ServicePrincipal]`；其余全部 14 项 `User` 独占动作——含 `deleteRepo`/`forkRepo`/`pullRepo`/`pushRepo`、`createChangeList`/`editChangeList`/`deleteChangeList`/`approveChangeList`、`openIssue`/`assignIssue`/`deleteIssue`/`editIssue`、`addMaintainer`/`addAdmin`——均保持 `principal: [User]`）。`mega_policies.cedar` 将 `anyoneCanViewPublicRepo` 及全部角色规则（`readers`/`maintainers`/`admins`）收窄为 `principal is User`，防止 `ServicePrincipal` 借公开仓或组规则获取任何隐式权限；`collaborateChangeList` **仅**在 `maintainers` 规则中与 `editChangeList` 对称声明（人类 `maintainers` 及继承 `maintainers` 的 `admins` 权限 100% 等价不变；独立无继承 `admins`/`readers`/匿名均不额外放权）；`guarded_endpoints.json` 仅将 `POST /cl/{link}/{comment,title,status}` 映射至 `collaborateChangeList`（`update-branch`/`close`/`reopen` 仍维持 `editChangeList`）。`ServicePrincipal` 策略规则仅提供静态动作上限，不引入 permit-all 回退，也不改变空 `EntityStore` 在 `enforce` 下的 fail-closed 语义。
- **委托 Bot 统一三方交集求值（`cedar_guard.rs::evaluate_delegated_bot_action`，SPB-11）：** 生产模块 `src/contract/policy/guard/cedar_guard.rs` 提供全仓唯一纯同步求值器 `evaluate_delegated_bot_action(snapshot, ctx, action, target_path)`，仅当以下三项同时满足时放行：① `ServicePrincipal::<bot_slug>` 通过 Cedar 静态策略上限（复用 `OnceLock` 缓存引擎，仅 `viewRepo`/`collaborateChangeList`）；② `ctx.request_scope.allows(action, target_path)` 通过（动作子集 + `CanonicalPathPrefix` 组件边界前缀匹配，例如 `/app` 匹配 `/app` 与 `/app/src` 但绝不匹配 `/app2` 或 `/`）；③ `User::<delegator_username>` 在当前 `EntitySnapshot` 经 `evaluate_additive_path_action` 实时通过祖先链 Cedar 授权（委托人撤权后在快照刷新即刻失效）。空/缺失或脏态 `EntitySnapshot`、非 `enforce` 运行态、`UnknownLink` 或任何越界均 fail-closed 返回 `403 Forbidden`（绝不回落至人类 `OptionalSessionUser` 或匿名主体，零 `permit-all` 回退）。

与 contract.md 同步后的开发事实源以该文件各节为准；本手册只给运维可读摘要。

---

## enforcement 运维

### 三态与开启顺序

配置键：`[cedar].enforcement` = `off` | `shadow` | `enforce`，**默认 `off`**。

| 态 | 行为 |
|---|---|
| `off` | 不构建、不消费授权数据；除已公示的主干删除安全收口外，对外行为与升级前一致 |
| `shadow` | 首建 store、真实评估、记录 would-deny，**不改变放行** |
| `enforce` | 首建 store、真实拒绝（HTTP 403 / 协议错误） |

**强制顺序：** ACL 可信基线审计通过 → `shadow` 启动并完成量化发布门 → 方可 `enforce`。不得跳过 shadow。回退 = 改回 `off` 并重启进程（秒级降级）；主干删除拒绝收口**不**随降级撤销。

### 支持拓扑

- **支持：** `service multi`；纯 `service http` 单进程。
- **不支持：** 独立 `service ssh` 在 `enforcement != off` 时命令层拒启（须迁到 multi，或 ssh 侧保持 `off`）。
- Kill Switch 探测的多个 URL 只允许是**同一进程**的多个入口，且共享同一日志目录。

### enforce 前提清单

生产开启 `enforce` 前须同时满足：

1. 下列执行卡全部已发布：UN-11、UN-02、UN-03、UN-13、UN-16、UN-21、UN-10、UN-18、UN-22、UN-20、UN-23、UN-08、UN-24、UN-25、UN-17、UN-09、UN-04、UN-19、UN-26、UN-27、UN-31、UN-34、UN-30、UN-43、UN-32、UN-38、UN-49、UN-51、UN-54、UN-60、UN-58、UN-57、UN-59、UN-39、UN-35、UN-40、UN-29、UN-37、UN-52、UN-55、UN-56、UN-33、UN-48、UN-41、UN-46、UN-50、UN-36、UN-53、UN-47、UN-42、UN-44、UN-45。
2. ACL 可信基线审计通过（进入 shadow 前一次性；见计划「shadow→enforce 量化发布门」小节）。
3. shadow 量化发布门达标（见下）。

### 快照传播与 ACL 变更保护

- **快照传播（UN-16）：** 主干 `/.mega_cedar.json` 经 merge 漏斗、import 挂接、receive-pack 删除等出入口触发重建；撤权/授权即时生效。receive-pack **拒绝删除** `refs/heads/main`（安全收口，非 enforcement 门控）。
- **重建语义：** 写锁内 **build-then-swap**——先构建完整新快照再整体替换；构建失败则**保留旧快照**并置 **dirty** 标记。`enforce` + dirty = 受护判定**全拒**（fail-closed），直至重建成功清除 dirty。`shadow` 下 dirty 仍记录 would-deny / 告警事件，不改变放行。
- **ACL 变更保护（UN-19）：** 涉及 ACL 文件的合并仅 admin 可合；判定失败在 enforce 下 fail-closed（对外 503 / queue 冻结语义见 contract.md）。

### 量化发布门（go / no-go）

与计划「里程碑验收与回滚」/「shadow→enforce 量化发布门」一致：

| 项 | 口径 |
|---|---|
| 观察窗口 | `shadow` 在目标部署连续运行 **≥ 7 天**（覆盖至少一个完整工作周） |
| would-deny 分诊频率 | 窗口内全部 would-deny **逐条分诊归零**；未分诊即 no-go；确属误报登记进附录白名单台账后视为已分诊 |
| 告警项 | ①`event=authz_rebuild_failed` ②`event=merge_queue_authz_frozen` ③`event=merge_authz_unavailable`；查询：`rg -n 'event=…' "${MEGA_CACHE_DIR}/logs/"`；任一命中 ≥ 1 即触发 |
| 值班 owner | 通知渠道与具名值班 owner 登记于附录「部署登记表」；未登记不得进入 shadow |
| go 判据 | 窗口达标 + 分诊清零 + 上文 enforce 前提清单 |

shadow 日志取证：结构化字段含 `event=authz_would_deny`（HTTP 共享入口 `authorize_http_action` 同步区分 `reason=request_scope_denied` / `cedar_denied` / `unknown_link` / `store_dirty` / `store_not_built` 与上表告警事件名；`/cl/*` 的 `cedar_guard` 中间件已统一委托 `authorize_http_action` 并读取可选 `Extension<RequestScope>`，缺省 `Unconstrained`）；禁止把 token/cookie 原文写入证据。

### Kill Switch（紧急改回 off）

运维入口（生产与 fixture 同一文件，v0.2.65 起经 UN-45 原子发布）：

```bash
bash scripts/authz_kill_switch.sh --branch systemd|compose|file --restart -- <重启 argv...>
```

- **变更命令：** 上式；分支由部署登记表选择（`KILL_SWITCH_BRANCH`）。
- **重启范围：** `--restart --` 后的 argv **恰好一次**执行（禁环境变量二次分词）；通常为该进程/unit 的重启命令。
- **回退后验证：** 脚本对 HTTP / 日志 would-deny / Git ls-remote / SSH 做只读探测并落 evidence；**不自称恢复绿**——最终 go/no-go 由执行人依据 evidence 与服务健康独立确认。
- **恢复 go/no-go：** 修复名单或资源后，重开 `shadow` ≥ 3 天且无新增未分诊 would-deny，方可再次 `enforce`。
- **失败终态安全方向：** T1 重启失败 → 退出 4、配置保持 off；T3 rename 后 fsync 失败 → 退出 5、不回滚为 on；T2 探测失败 → 退出 6；跨通道绑定失败 → 退出 7、零写入。

附录「部署登记表」须在进入 shadow 前填齐（未填齐 no-go）。实现细节见 [`../refactoring/integration.md`](../refactoring/integration.md)。

---

## 双系统边界

| 系统 | 职责 |
|---|---|
| website | 登录/注册、session cookie、产品面 `role=admin` |
| mega2 | Cedar ACL、HTTP guard、Git push 授权、admin 组名单 |

website `role=admin` 与 mega2 `UserGroup::"admin"` 是**独立系统**。两边都要授予的用户必须**双写**；自动同步未实现（DEP-02 / DEFER-UN-03）。推荐运维流程：变更 admin 时先更新 config `monorepo.admin` / ACL，再同步 website 管理角色（或反之），并在变更窗口验证两侧；详见 DEP-02 指向与 contract.md「admin 事实源收敛」节。

---

## 身份键现状

现行身份键是 website **展示名** `name` → mega2 `username`（非稳定唯一 ID）。展示名碰撞可能导致 actor / Cedar principal 混同；唯一性由 website 侧运营约束承载（website-auth.md §2）。

身份键向 website 唯一 `username` 的迁移已按 handoff **移交** `plan-long.md` PT-12（DEP-04 outgoing，实际移交日期 **2026-08-17**；ADR-UN-04 Withdrawn；承接强制约束见 DEFER-UN-04）。本计划授权执行继续在现行 `name` 键上工作；GAP-05 关闭以 PT-12 承接计划为准。

---

## 附录：部署登记表

进入 shadow 前逐项填写（参数化环境变量；未填齐 no-go）。字段与计划 Kill Switch runbook 步骤 0 一致：

| 字段 | 说明 |
|---|---|
| `KILL_SWITCH_UNIT` 或 `KILL_SWITCH_COMPOSE` + `KILL_SWITCH_SERVICE` | systemd unit，或 compose 文件与服务名 |
| `KILL_SWITCH_ENV_FILE` | EnvironmentFile 路径（systemd 分支） |
| `KILL_SWITCH_CONFIG` | 实际加载的 config.toml 路径（file 分支） |
| `KILL_SWITCH_BIN` | 已发布 `mega2` 二进制（fsync / 来源证明） |
| `MEGA_PROFILE` | 有效 profile |
| `KILL_SWITCH_URLS` | 探测 URL 清单（空格分隔；须同进程） |
| `KILL_SWITCH_LOG_DIR` | 日志目录（通常 `MEGA_CACHE_DIR`） |
| `KILL_SWITCH_EXPECT_CODE` | off 下未认证探测端点基线状态码 |
| `KILL_SWITCH_RESTRICTED_DIR` | 受限台账 / evidence 根目录 |
| `KILL_SWITCH_GIT_REMOTE` / `KILL_SWITCH_GIT_ASKPASS` | Git HTTP 只读探测 |
| `KILL_SWITCH_SSH_HOST` / `PORT` / `USER` / `KEY` / `KNOWN_HOSTS` | SSH 只读探测与 pinned host key |
| `KILL_SWITCH_DEPLOY_HTTP` / `GIT` / `SSH` | 三通道 canonical endpoint 绑定 |
| 通知渠道 / 具名值班 owner | shadow 告警与 Kill Switch 升级联系人 |
| ACL baseline 期望 digest 等 | 基线审计独立可信介质字段 |

拓扑边界：多 URL 仅同进程多入口，共享同一 `KILL_SWITCH_LOG_DIR`。

---

## 附录：would-deny 白名单台账

确属误报、经安全负责人审批后登记；有效期 ≤ 90 天，到期复审或移除。

| 条目（principal / action / resource） | 理由 | 审批人 | 登记日期 | 有效期 |
|---|---|---|---|---|

---

## 相关文档

- [`../cedar-access-control.zh.md`](../cedar-access-control.zh.md) — Cedar 访问控制使用与 `/.mega_cedar.json` 配置指南
- [`../refactoring/website-auth.md`](../refactoring/website-auth.md) — 认证契约
- [`../refactoring/contract.md`](../refactoring/contract.md) — 授权 / policy / admin / Kill Switch 相关开发契约
- [`../refactoring/integration.md`](../refactoring/integration.md) — Kill Switch 脚本与集成覆盖
- [`../plan/plan-20260812.md`](../plan/plan-20260812.md) — 本能力日期计划（含量化发布门与 runbook 权威细则）
- [`monorepo-init.md`](./monorepo-init.zh.md) — monorepo 初始化（含 `admin` 播种）
