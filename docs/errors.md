[English](errors.en.md) · 中文

# 错误定义集中化方案

本文档定义 mega2 的错误类型归属、接口映射和后续扩展规则。目标是让项目自定义错误只在 `crate::common::errors` 下定义，避免 API、Vault、业务模块各自维护错误枚举。

## 目标

- 所有项目自定义错误类型统一定义在 `src/common/errors/`。
- 业务代码优先返回 `MegaError` 或领域错误类型，并通过 `From` 自动转换。
- HTTP 层统一使用 `ApiError` 做状态码和响应体映射。
- Vault 子系统继续使用 `RvError`，但它现在是 `libvault` crate 的类型（2026-08-21，`plan-20260820` VLT-02）：`common::errors` 只做 `pub use libvault::errors::RvError` 重导出，不再自带一份定义。
- 旧的 `crate::api::error`、`crate::vault::errors` 命名空间不再提供兼容 re-export。

## 当前结构

```text
src/common/errors/
├── mod.rs      # MegaError、MegaResult、BuckError、PathPolicyError、ProtocolError、GitLFSError、DiffParseError
├── api.rs      # ApiError、map_ceres_error
├── policy.rs   # ContextError、SaturnContextError
└── vault.rs    # VaultError、VaultResult（本仓定义）+ RvError（重导出 libvault::errors::RvError）
```

对外推荐导入路径：

```rust
use crate::common::errors::{
    ApiError, BuckError, ContextError, DiffParseError, GitLFSError, MegaError, MegaResult,
    PathPolicyError, ProtocolError, RvError, SaturnContextError, VaultError, VaultResult,
};
```

## 类型职责

| 类型 | 职责 | 使用位置 |
| --- | --- | --- |
| `MegaError` | 应用层主错误类型，承接配置、IO、DB、Redis、对象存储、Git、Buck 等错误。 | CLI、service、storage、业务模块 |
| `MegaResult` | CLI/命令执行类返回别名，当前为 `Result<(), MegaError>`。 | `commands/*`、`cli.rs` |
| `ApiError` | HTTP API 响应错误，负责把 `MegaError`、`anyhow::Error` 或 legacy `[code:xxx]` 文案映射为状态码和响应体。 | `src/api/**` |
| `ProtocolError` | Git HTTP/SSH 协议层错误，负责协议响应状态和 message。 | `src/contract/git_protocol/*`、server |
| `RvError` | `libvault` 库自身的错误枚举（重导出，非本仓定义）。response status 映射与 `PartialEq` 行为由上游提供。 | `src/contract/vault/**` |
| `VaultError` / `VaultResult` | Vault 集成启动、初始化、key 文件、运行时 token 和 API 操作错误。 | `src/contract/vault/integration/**` |
| `ContextError` | Cedar policy context 构建、schema、policy、validation 和 JSON 错误。 | `src/contract/policy/context.rs` |
| `SaturnContextError` | Cedar 授权请求构造和授权拒绝错误。 | `src/contract/policy/context.rs` |
| `BuckError` | Buck session/upload 业务错误，作为 `MegaError::Buck` 被 `ApiError` 映射为精确 HTTP status。 | Buck service/router |
| `TracesError` | traces 稳定错误码。作为 `MegaError::Traces` 由 `ApiError` 与 `ProtocolError::Traces` 读取同一张 HTTP 状态表。公开文本只有稳定码，不含对象 key 或正文。码与状态是：`unauthenticated` 401、`unknown_scope` 404、`invalid_parameter` 400、`invalid_cursor` 400、`unsupported_schema` 409、`invalid_capture` 409、`object_integrity` 409、`trace_history_in_code` 409、`storage_state_conflict` 409、`admission_rejected` 409、`response_budget` 413、`query_timeout` 503、`search_unavailable` 503。激活 fence 的专用 SQLSTATE `MX501` 映射为 `storage_state_conflict` 409。publisher storage 与 worker storage 都做这一映射，不把它折成 `query_timeout`。公开文本只有该稳定码。该映射不改隔离级守卫。503 仍向客户端显示该码。MTR-19 的检索服务把 PostgreSQL 语句超时（`57014`）与锁超时（`55P03`）映射为 `query_timeout` 503，索引未就绪映射为 `search_unavailable` 503，两者都不谎称“无命中”。MTR-43 的统一响应预算在超预算时整体拒绝并返回 `response_budget` 413，不截断 JSON bytes，因此错误响应本身仍是合法 JSON。 | traces 调用方；定义在 `common::errors` |
| `PathPolicyError` | Monorepo 路径创建 / 写入策略错误（稳定码 `MONO_PATH_*`），裸用或经 `MegaError::PathPolicy` 包装，由 `ApiError` 映射为 400/409 并原样输出文本。 | `ceres::pack::path_policy`；产品写、路径开通、receive-pack（plan-20260923 FU-06 / FU-07 / FU-10） |
| `GitLFSError` | Git LFS 处理错误。 | LFS router/handler |
| `DiffParseError` | Code review re-anchor 统一 diff 解析错误。 | `src/jupiter/utils/code_review_reanchor.rs` |

## 导入规则

新增和既有业务代码都必须直接从 `crate::common::errors` 导入错误类型：

```rust
use crate::common::errors::{ApiError, MegaError, RvError};
```

不要新增 `crate::api::error::*` 或其他模块级错误 facade。`src/api` 与 `src/contract` 只消费公共错误类型，不再承载错误定义。（顶层 `crate::vault` 已随 vendored 模块一并删除，库错误从 `libvault::errors` 来。）

## 边界说明

名称中包含 `Error` 但用于 API payload/schema 的结构体不属于本方案的错误定义，例如：

- `LogErrorResponse`
- `ObjectError`
- `QueueError`

这些类型是对外响应数据模型，应继续保留在 `api_model`、`ceres::model` 或协议 DTO 所在模块中。只有实际作为 `Result<T, E>` 错误、实现 `std::error::Error`/`thiserror::Error`，或承载内部失败语义的类型才应放入 `common::errors`。

## 扩展规则

新增错误时遵循以下规则：

1. 先判断是否能复用 `MegaError` 现有变体。
2. 需要领域语义时，在 `src/common/errors/mod.rs` 中增加领域错误枚举，并通过 `MegaError` 包装。
3. 需要 HTTP status 时，在 `ApiError` 的 `From` 映射中处理，不要在业务层手写 HTTP 状态。
4. 需要 Vault 语义时扩展本仓的 `VaultError`，**不要**扩展 `RvError`——它属于 `libvault` crate，本仓只重导出。只读引导的 `Readonly*` 变体就是这么加的（`plan-20260820` VLT-02/VLT-04）。
5. 不要在 API/router、Vault 工具、contract 或 storage 模块中新增局部 `thiserror::Error` 枚举；局部解析错误也应放入 `common::errors`。
6. 字符串型 fallback（如 `MegaError::Other` 和 `[code:xxx]`）只能用于兼容或过渡，新逻辑优先使用结构化变体。

## Vault 只读密钥挂载

- `VaultError::CoreKeyRead` 表示打不开真实目标或无法检查挂载状态。核对 `..data` 链接、进程 UID 和组权限。可写盘上属主无法读取文件时也会拒绝启动。核实文件归属后手动恢复 `0600`。
- `VaultError::InitializationState` 中的 `read-only vault key permissions are too broad` 表示组可写或其他用户有权限。使用仅本用户可读的 `0400` 或受控组可读的 `0440`。
- `read-only vault key requires a writable mount for updates` 表示首次初始化尚未完成、仍有根令牌、缺少运行令牌或操作需要更新密钥。按[部署指南](deployment.zh.md)在受控可写目录中处理，切勿输出密钥内容。

## 授权拒绝的状态码（UN-23）

受 guard 保护的 `/api/v1/cl` 操作在授权被拒绝时返回 **403**，并在 OpenAPI 中显式声明该响应。

- **403 = 已识别主体但无权限**（授权拒绝）。
- **401 = 认证失败**（必选 extractor 拿不到会话），不得用来冒充授权拒绝——两者含义不同，客户端的处理也不同（重新登录 vs 申请权限）。
- **Artifacts 路径单次解码与非法仓路径 400（CPS-05）：** `/api/v1/repos/{repo}/artifacts/**` 仅接受 Axum `Path<String>` 严格单次解码后的合法仓路径（如 `org%2Fproject` → 持久化键 `org/project` 与规范 Cedar 路径 `/org/project`）；凡含残余百分号（双重编码）、`.`/`..` 遍历段、空段、前导/尾斜杠、反斜杠、控制字符或非法 UTF-8 均于读请求体前返回 **400 Bad Request**。
- **review 显式复用 CL 预检与服务层行锁复核（BRH-24 / BRH-26）：** 产品写（`create-entry` / `edit/save`）在 review 形态携带 `mode=TryReuse(Some(link))` 时，路由层预检目标 CL 不存在返回 **404**（`ApiError::not_found`），非当前认证用户所有、非 `Open` 状态或 `edit/save` 的 `build_repo_path` 不一致返回 **403**（`ApiError::forbidden`，不进入服务层、零对象写入）；进入服务层后，在算出权威 `build_repo_path` 后、调用 `put_objects` 与写 DB 对象行之前开启单事务（`SET LOCAL lock_timeout = '5s'`）并 `SELECT … FOR UPDATE` 锁定 CL 行：若发生并发关闭/消失、属主不符或权威 `build_repo_path` 冲突（含 `create-entry` 自动补建父目录场景），有意区分于路由预检 403，返回 **409**（Conflict）；若行锁等待触发 PostgreSQL `SQLSTATE 55P03` 超时，返回 **503**（Service Unavailable，可重试）。因 `ApiHandler` trait 签名固定返回外部 crate 类型 `git_internal::errors::GitError`，服务层按本文件「扩展规则」第 6 条兼容边界例外沿用 `[code:409]` / `[code:503]` 内部前缀，由 `ApiError::from` 自动映射状态码并在输出响应前剥离 `[code:…]` 前缀；两种拒绝均回滚事务且零对象存储与 DB 行写入。`push_policy=trunk` 跳过预检与行锁复核。

映射键为 `{method, path}`（`src/contract/policy/guard/guarded_endpoints.json`）：同一路径的不同方法可以是不同 action，例如 `GET /cl/{link}/reviewers` 是读（`viewRepo`），而 `POST`/`DELETE` 同路径是写（`editChangeList`）。未登记 `{method,path}` 的操作视为 unprotected，**不会**继承同路径其它方法的 action。

## merge 面「授权不可判定」的 503（UN-25）

`[code:503]` 映射为 **503 Service Unavailable**。此前未登记的码一律落 500，与真正的 bug 无法区分，且按契约不可重试。

- **503 = 现在判不了，可重试**：授权数据不可用（快照未构建 / dirty / 存储读取失败）时，merge 面既不能放行也不该按「变更被拒绝」处理。
- **500 = 服务端缺陷**，客户端重试无意义。
- **403 = 已识别主体但无权限**（UN-23）。

`POST /cl/{link}/merge` 在 OpenAPI 中同时声明 403 与 503（原匿名入口已于 BRH-08 删除并返回 404）。

排队项在同样情形下被**冻结**而不是失败：冻结行写在 **`push_queue`**（`kind=merge`），沿用既有终态 `Failed` + `SystemError`（不新增 enum、不加迁移，既有 retry 入口继续可用），保留 `requester`（它是重试时据以再判定的授权主体），`error_message` 写明可重试的条件。冻结路径同步产生进程内 `error` 日志 `event=merge_queue_authz_frozen`（字段 `cl_link` / `requester` / `reason`）——告警不做外部调用，因此不存在告警失败影响冻结事务的路径。事件名保持不变（告警查询稳定性）。

## CL commits 读取端点的状态码（MC-05，plan-20260827）

`GET /api/v1/cl/{link}/commits`（plan-20260827 MC-05，DEP-01 冻结契约）不新增错误类型，复用既有映射：

- **404 = 未知 `link`**：`MegaError::NotFound` 经 `ApiError` 的 typed matching 映射（处理器先查 CL 行确立存在性，再读清单——裸透传 `get_cl_commits` 的空列表会把未知 link 与无数据 CL 混淆）。
- **200 + 空列表 = CL 存在但无清单数据**（存量 CL 无回填，`mega_cl_commits` 无行）。
- **403 = 授权拒绝**：OpenAPI 中声明；Cedar guard 映射（`guarded_endpoints.json` 登记 `GET /cl/{link}/commits`）随 MC-07 落地，经 REL-MC-01（MC-08）与该端点同时发布——在那之前该路径按 UN-23 口径处于「未登记即 unprotected」的中间态，这正是家族原子发布的原因。

## PathPolicyError：Monorepo 路径策略（plan-20260923）

`PathPolicyError`（`src/common/errors/mod.rs`）是路径「创建 / 写入」策略的领域错误，经 `MegaError::PathPolicy(#[from])` 包装；包装层用 `#[error("{0}")]`，文本原样透出，没有 `Other error:` 前缀。`NotAllowed` 与 `Invalid` 由 `ceres::pack::path_policy` 判定：创建分类走唯一的分类函数 `classify_creation_path`，产品写的 ImportRepo 命名空间守卫走 `check_write_operands`（ADR-FU-06）（规则见 [`plan/plan-20260923.md`](./plan/plan-20260923.md) ADR-FU-04；同模块的 `in_import_namespace`、`is_import_dir_ancestor`、`not_allowed` 供调用方复用，不得复制判断）；`Uninitialized` 与 `Conflict` 由调用方按树状态产生。客户端 JSON 路径入口先经 `strict_creation_path_input`（拒绝 NUL、`\`，要求原始输入已是规范路径）。

| 变体 | 码 | HTTP（`ApiError`） | 含义 |
|---|---|---|---|
| `NotAllowed { path, allowed_roots, import_dir }` | `MONO_PATH_NOT_ALLOWED` | 400 | 目标路径不在任何 `root_dirs` 之下，或位于 `import_dir` 之下（import 优先：ImportRepo 由推送创建） |
| `Uninitialized { path }` | `MONO_PATH_UNINITIALIZED` | 409 | 合法根下的路径尚未开通；消息点名 `mega2 path provision --server <url> <path>` 与 `POST /api/v1/path/provision` |
| `Invalid { path, reason }` | `MONO_PATH_INVALID` | 400 | 路径非规范（相对、`.` / `..` 段、重复或尾斜杠）、含 NUL / `\` / 其它控制字符（JSON 严格入口），或为根 `/`（分类原语的判定；产品写落点为 `/` 时按 `NotAllowed` 返回，见 ADR-FU-06），或首段为视图保留名 `.view` / `.filter`（路径开通与产品写） |
| `Conflict { path, component }` | `MONO_PATH_CONFLICT` | 409 | 路径上的某个组件已存在且不是目录 |

文本格式（Git 面与 API 面同一文本）：`Display` = `"<CODE>: <人读消息>"`，恒为单行——路径以带引号的转义形式出现（`Uninitialized` 开通命令里的路径只转义、不加引号），根名、原因等其余片段中的控制字符（换行、NUL 等）按 `\n` / `\0` 形式转义，保证能放进 Git `ng` 行且无法伪造多行输出。产品写经 `GitError` 返回时，`MegaError::PathPolicy` 转为 `[code:400|409] <文本>`（`PathPolicyError::http_status`），`ApiError` 据此设置状态并剥去标记；裸 `PathPolicyError` 与 `MegaError::PathPolicy` 则按类型映射且原样输出（不再从文本中解析 `[code:…]`，路径里出现该字样也不会截断消息）。三条通道的 `err_message` 都是原文。Git report-status 的 `ng` 行与 API `err_message` 都携带这段原文，客户端可按冒号前的码分支；码是公开契约，改名需 minor 版本并更新本节。`NotAllowed` 只列出允许的根（`/<name>`，排序）与 ImportRepo 目录，任何变体都不包含配置文件路径、`base_dir`、数据库 / Redis / 对象存储地址或凭据。

入口：产品写（create / edit-save / delete / move，FU-06）、路径开通 API 与 CLI（FU-07、FU-08）、trunk receive-pack 首推（FU-10）。

Git 面出现场景（trunk receive-pack，FU-10；判定见 [`refactoring/trunk-push.md`](./refactoring/trunk-push.md)「创建的路径策略」）：只在推送**创建**路径时出现，即 `old_id` 为零、目标路径无 `main` 行、无墓碑且在根树中不可解析为目录。首推与原样重试得到同一文本。

- 根外路径 → `MONO_PATH_NOT_ALLOWED`，不论推送的历史。
- 允许的根下、推送的链为孤儿（历史从零开始，或原样推送另一路径的已知历史）→ `MONO_PATH_UNINITIALIZED`。
- 非规范的原始 URL 路径（如 `/project//x`）→ `MONO_PATH_INVALID`：协议层只去掉末尾的 `.git`（`contract/git_protocol/path.rs` 的 `normalize_repo_path`），规范化只发生在 ImportRepo 分派，Monorepo 分派使用原始路径（`DEFER-FU-18`）。常见客户端自己会去掉尾斜杠，不受影响。
- `MONO_PATH_CONFLICT` 不在 Git 面出现（文件路径上的创建见 `DEFER-FU-19`）。

report-status 行为 `ng refs/heads/main <文本>`；`git push` 显示为 `! [remote rejected] <src> -> main (<文本>)`，Libra 显示为 `remote rejected ref update for 'refs/heads/main': <文本>`（Libra 会截断过长的文本）。用户侧的处理步骤见[使用指南 2.5 节](./user-guide.zh.md#25-monorepo-路径策略与首次使用)。

## MegaError::OrphanChain：孤儿链拒绝（plan-20260923）

`MegaError::OrphanChain`（FU-09，ADR-FU-07）：新分支推送（`old_id` 为零）的第一父链沿 pack 走到无父根时的孤儿拒绝，首推与原样重试返回同一错误。显示文本保持历史措辞 `Other error: Can not init directory under monorepo directory!`，Git `ng` 行不变；类型化只为让调用方（FU-10 的 trunk 首推分类）经 `push_chain::is_orphan_chain_error` 精确识别，不再匹配文本。它不证明历史未被引用（已知 tip 的链走到根时同样返回，见 [`refactoring/trunk-push.md`](./refactoring/trunk-push.md)）。trunk 形态下，推送到待创建路径（无 `main` 行、无墓碑、根树中不可解析）时它被映射为 `MONO_PATH_UNINITIALIZED`（FU-10），客户端看到的是路径策略码。

## ImportRepoError：ImportRepo ref 与生命周期（plan-20260923）

`ImportRepoError`（`src/common/errors/mod.rs`）是 ImportRepo 的领域错误，经 `MegaError::ImportRepo(#[from])` 包装；包装层用 `#[error("{0}")]`，文本原样透出。`Display` = `"<CODE>: <人读消息>"`，恒为单行（路径、ref 名与 id 中的控制字符按转义形式出现），同一文本进 Git `ng` 行与 API `err_message`；`ApiError` 按类型映射状态并原样输出，`GitError` 通道带 `[code:…]` 标记。完整错误域在 FU-12 一次定义，**各码在首次对用户暴露它的卡中登记于此**（[`plan/plan-20260923.md`](./plan/plan-20260923.md) ADR-FU-03 第 2 条）：

| 变体 | 码 | HTTP（`ApiError`） | 含义 |
|---|---|---|---|
| `StaleRef { ref_name, expected }` | `IMPORT_REPO_STALE_REF` | 409 | ImportRepo 推送的 ref 更新未通过服务端 CAS（ADR-FU-08 第 2 条）：`Create` 时该 ref 已存在，`Update` / `Delete` 时它已不再指向客户端声称的 `old_id`（广告之后有别的推送或 API 写入）。`fetch` 后重推即可 |
| `PathOccupied { path }` | `IMPORT_REPO_PATH_OCCUPIED` | 409 | ImportRepo 推送的挂载位置已被不属于该仓库的内容占用（ADR-FU-08 第 1 条）：该路径在 Monorepo 根树中是普通目录或文件，且没有该仓库的挂载来源记录（存量挂载按「只含 `.gitkeep` 且仓库已有分支」惰性回填，不在此列）。根树不变；换一个路径导入，或由运维清理占用的内容 |
| `Removed { path }` | `IMPORT_REPO_REMOVED` | 409 | 推送或产品 API 写（编辑保存、tag 创建 / 删除）进行期间，该 ImportRepo 已被清理（detach，ADR-FU-09 第 5 条）：被拒绝的那次写不落任何行（对象行、tag、分支 ref、`file_path` 都不写，叶子不会被重新挂载）；编辑保存分两个事务写对象行与默认分支 ref，二者之间遇 detach 时，已提交的对象行留给清扫删除。再推送一次即以新的 `repo_id` 重新导入。Git 面为 `ng` 行原文；API 面 `POST /api/v1/edit/save`、`POST /api/v1/tags` 与 `DELETE /api/v1/tags/{name}` 返回 409 |
| `PathInvalid { path, reason }` | `IMPORT_REPO_PATH_INVALID` | 400 | 路径不是合法的 ImportRepo 叶子（ADR-FU-08 第 7 条、ADR-FU-10 第 1 条）：协议分派在 TP-08 规范化之后、任何查找或注册之前，对进入 ImportRepo 分支的路径（以 `import_dir` 为组件前缀的绝对路径）拒绝 `import_dir` 本身、非规范形式与含 NUL 的路径（SSH 的相对写法如 `third-party` 照旧走 Monorepo 分支，计划 `DEFER-FU-37`）；清理 API 与运维 CLI 的严格入口（FU-20 / FU-21 起）另拒绝 `\`、`..`、重复斜杠与结尾斜杠（`reason` 说明原因；输入可规范化但不是规范形式时给出应使用的规范形式 `did you mean …`）。不写任何行、ref、对象，根树不变；HTTP 清理端点在鉴权之前返回它；运维 CLI `mega2 import-repo remove` 在连接数据库、Redis 与对象存储之前打印它（退出码 1） |
| `HasChildren { path }` | `IMPORT_REPO_HAS_CHILDREN` | 409 | 清理目标之下仍有其它已注册 ImportRepo（`repo_path LIKE escape_like(P) \|\| '/%'`，绑定参数；规范形式等于 P 的别名行不算，ADR-FU-10 第 3 条）：入口的无写预检（不入队、不写台账与审计）或 B3 锁内再检（写入队列行 `Failed`）拒绝，行、ref、对象与根树不变；文本不点名子仓；整页 64 行都是目标别名时保守视为有子仓（计划 `DEFER-FU-10`）；先清理子仓。FU-20 起经 `POST /api/v1/import-repo/remove` 暴露；也由 `mega2 import-repo remove` 打印（退出码 1） |
| `CleanupNotFound { path, cleanup_id }` | `IMPORT_REPO_CLEANUP_NOT_FOUND` | 404 | 续做请求的 `cleanup_id` 不存在或属于另一路径：两者同一文本，只回显请求自己的 path 与 id（`no cleanup "<id>" for "<path>"`），不泄漏其它路径的台账；无写、永不 detach。FU-20 起经同一端点暴露；也由 `mega2 import-repo remove --cleanup-id` 打印（退出码 1） |

出现场景（ImportRepo 推送，`import_dir` 之下；ADR-FU-08 第 1、4、5 条）：tag 命令逐 ref 独立，失败的 tag 得到以 `IMPORT_REPO_STALE_REF` 开头的 `ng` 行；同一推送内的分支命令作为一批在同一 B3 事务内应用，任一分支 CAS 失败则整批回滚、所有分支 `ng`、无一分支前进，各分支的 `ng` 行都是陈旧那条命令的 `IMPORT_REPO_STALE_REF` 原文（只含删除的分支批同样经写入队列、只写 ref，不经物化预检与挂载归属判定，FU-13 起）（`Create` 遇到已存在的 ref 时为 `IMPORT_REPO_STALE_REF: "<ref>" already exists; fetch and push again`）。挂载位置不属于该仓库时得到 `IMPORT_REPO_PATH_OCCUPIED` 原文——首推遇到普通目录或文件，以及后续推送遇到既无来源记录、又不符合存量规则的叶子（例如叶子下已有嵌套子仓的存量父挂载，见计划 `DEFER-FU-23`）。FU-13 起经写入队列的失败不再带 `attach B3 did not complete successfully: {Debug}` 包装：客户端文本按挂载路径与本次推送的分支命令还原为上述类型化错误；物化预检的拒绝保留其明细，为 `Other error: ImportRepo attach failed: <明细>`（I3 祖先 / 后代 / 目标已物化）；其余未归类的失败只返回 `Other error: ImportRepo attach failed (push_queue id <N>); retry the push`，原因只留在队列行（`push_queue.error_message`，可能含存储内部信息，不外露、不写日志）；未执行完的轮次为 `Other error: ImportRepo attach for push_queue id <N> did not complete; retry the push`，等待被放弃为 `Other error: attach wait abandoned for push_queue id <N>`，重放后 ref 仍未生效为 `Other error: ImportRepo attach replayed push_queue id <N> but the refs did not move; retry the push`（这些回落文本是 `MegaError::Other`，`ng` 行带 `Other error: ` 前缀）（v0.40.1 中经队列的分支批失败仍被 Debug 包装）。

出现场景（FU-18 起的写路径存活栅栏与叶子校验，ADR-FU-08 第 7 条、ADR-FU-09 第 2、5 条）：

- `IMPORT_REPO_REMOVED`：receive-pack 在 `unpack ok` 之后，每个 tag 各自得到 `ng refs/tags/<t> IMPORT_REPO_REMOVED: …`；分支批的每个分支得到同一原文的 `ng` 行，不论是哪一道栅栏拒绝（unpack 批、`file_path` 步骤、B3 attach，或已完成的仅删除轮次被重放）；git 客户端显示 `! [remote rejected] main -> main (IMPORT_REPO_REMOVED: …)`。产品 API：`POST /api/v1/edit/save` 在对象行写入时遇到栅栏返回 409（FU-18 起，零对象行）。FU-19 起，请求已分派给 ImportRepo 的处理器之后该仓库才被 detach 时，`POST /api/v1/edit/save` 的预读（因行已删除而失败时再检存活）与默认分支 ref 写、`POST /api/v1/tags`（annotated tag 的 `git_tag` 行与 ref 同一事务，lightweight tag 的 ref）与 `DELETE /api/v1/tags/{name}`（ref 与 `git_tag` 行同一事务）同样返回 409，body 为 `{"req_result":false,"data":null,"err_message":"IMPORT_REPO_REMOVED: …"}`，本次请求不写 `import_refs` / `git_tag` 行（编辑保存在对象批提交之后、ref 写之前遇 detach 时，已提交的对象行由清扫删除）；detach 在分派之前已提交的请求改由 Monorepo 处理器处理（`edit/save` 为 400 `MONO_PATH_NOT_ALLOWED`，见 [refactoring/directory-entry-api.md](refactoring/directory-entry-api.md) 的错误映射）。写入队列行为 `Failed`，`failure_type` 为 `AttachFailure`，`error_message` 为同一原文。
- `IMPORT_REPO_PATH_INVALID`：HTTP 的 v0/v1 `info/refs`（两种服务）、`git-receive-pack` 与 `git-upload-pack` POST、v2 的 `ls-refs` / `fetch` 返回 400，body 为 `{"req_result":false,"data":null,"err_message":"IMPORT_REPO_PATH_INVALID: …"}`，git 客户端显示 `The requested URL returned error: 400`；v2 的 `info/refs` GET 不分派，仍为 200；认证与推送权限的 401 / 403 先于它；HTTP 的 `/third-party.git` 仍为既有的 `Repository third-party.git is not supported`。`import_dir` 上的 upload-pack 由 404 `Repository not found.` 变为 400。SSH 在 exec 阶段遇到它时通道关闭、无类型化行；在接收数据阶段服务端写出未加 pkt-line 帧的 `error: Invalid Input: IMPORT_REPO_PATH_INVALID: …` 行，git 客户端只显示 `protocol error: bad line length character: erro`（既有的 SSH 错误写法）；SSH 的 `git-receive-pack '/third-party.git'` 同样被拒（此前会注册一行 `import_dir` 记录）。review 策略下的 `POST /api/v1/repo/clone` 自 BRH-12 起先执行管理员鉴权（匿名返回 401、非管理员返回 403，先于该路径逻辑返回）；鉴权通过后的同步调用丢弃 report-status，前者不达客户端、后者表现为 500（`DEFER-FU-29`）。

出现场景（FU-20 起的清理端点 `POST /api/v1/import-repo/remove`，ADR-FU-10）：

- 判定顺序：axum 提取器的纯文本拒绝（400 / 413 / 415 / 422，不是 `CommonResult`）→ 400 `IMPORT_REPO_PATH_INVALID`（先于鉴权，与 Git 面相反）→ 固定体 401 `authentication required` / 403 `forbidden`（不是本域的码、不回显路径；`push_auth=none` 或未配置一律 403）→ 404 `IMPORT_REPO_CLEANUP_NOT_FOUND` / 409 `IMPORT_REPO_HAS_CHILDREN`（只对已授权调用方出现；不写台账、审计、ref、对象与根树，409 由写入队列锁内再检得出时留下一行 `Failed` 队列行）。
- 例：`{"req_result":false,"data":null,"err_message":"IMPORT_REPO_HAS_CHILDREN: \"/third-party/p\" contains other ImportRepos; remove them first"}`、`{"req_result":false,"data":null,"err_message":"IMPORT_REPO_CLEANUP_NOT_FOUND: no cleanup \"12\" for \"/third-party/p\""}`。
- 500 `Internal server error` 可重试（写入队列暂停 / 硬停 / 满、detach 轮次未完成、存储错误；计划 `DEFER-FU-42`）；带 `cleanup_id` 的续做重试对重新导入安全，只带 `path`（不带 `cleanup_id`）的重试会 detach 当时存活的仓库。请求、结局语义与客户端协议见 [refactoring/directory-entry-api.md](refactoring/directory-entry-api.md) 的「ImportRepo 叶子清理」。
- 运维 CLI `mega2 import-repo remove`（FU-21 起）把本域的错误原文写到 stderr、不输出结局行，以退出码 1 结束；结局行、其它退出码与续做见[使用指南](./user-guide.zh.md#26-importrepo-生命周期)第 2.6 节。

<a id="megaerrorviewunavailable--viewpackrejected视图协议错误plan-20261002"></a>
## MegaError::ViewUnavailable / ViewPackRejected：视图协议错误（plan-20261002）

`MegaError::ViewUnavailable { filter_id: String, reason: ViewUnavailableReason }` 与
`MegaError::ViewPackRejected(String)` 是 Git upload-pack 的视图预检错误。前者的
`ViewUnavailableReason` 为 `WarmingUp`、`RootChainHalted` 或 `DefinitionCorrupt`，显示为
`warming up`、`root chain halted` 或 `definition corrupt`；后者的字符串是已验证的
protocol message。两个变体原样映射为相应的 `ProtocolError` 变体，不经过会压缩错误
类型的 `GitError` 通道。

`ViewUnavailable` 的 HTTP 应答为 503，并带固定 30 秒的 `Retry-After`；
`ViewPackRejected` 的 HTTP 应答为 200、`application/x-git-upload-pack-result`，正文只有一条
`ERR <message>\n` pkt-line。完整的四类视图错误应答表见
[history-projection 设计 §6.1「错误契约」](./refactoring/history-projection.md#61-url-与路由决策)；预检调用位置见
[协议重构说明](./refactoring/protocol.md#视图协议错误契约与预检钩子hp-17)。

## Review LFS 回落上传错误契约（BRH-25 / BRH-30 / BRH-32 / BRH-29）

在 `push_policy=review` 形态下，mega2 承载的回落 LFS 上传（`POST /info/lfs/objects/batch`、`PUT /info/lfs/objects/{oid}` 与 `PUT /api/v1/lfs/objects/{oid}`）按以下规则返回 `application/vnd.git-lfs+json` 错误响应（不写入对象存储）：

| 入口与状态码 | 触发条件 | 说明 |
|---|---|---|
| Batch 对象级 `ObjectError { code: 422 }` | review 回落模式下未存储的新对象 `size > 32 MiB`（`33554432` 字节） | 在写入 `lfs_objects` 元数据行与签发 Redis 授权之前拒绝（零孤儿元数据、零授权键）；错误消息提示超出 32 MiB 回落上限并引导配置 `s3compatible` 签名直传；已存在于对象存储的大对象仍按幂等成功返回（BRH-29） |
| PUT `401 Unauthorized` | 缺少、无效、过期或 OID 不匹配的 `X-Mega-LFS-Upload-Grant` | 严格保留给上传授权校验失败（BRH-25）；在读取请求体前拒绝，与对象存储后端无关 |
| PUT `415 Unsupported Media Type` | 携带任一非 `identity`（去空白、ASCII 大小写不敏感）或非 UTF-8 `Content-Encoding` | review 分支对 `PUT /api/v1/lfs/objects/{oid}` 绕过 `RequestDecompressionLayer`，双别名在授权通过后、读体前统一拒绝压缩编码上传（不携带 `WWW-Authenticate`，客户端须按 Git LFS `basic` 传输规范发送原始未压缩字节，BRH-30） |
| PUT `400 Bad Request` | `grant.size > 32 MiB`（滚动升级前签发或异常超限授权，引导改用 `s3compatible` 签名直传，BRH-29）、`grant.size < 0`、声明的 `Content-Length` 非法或 `!= grant.size`，或无 `Content-Length` 分块/`h2c` 上传在 EOF 时实际字节数 `< grant.size` | 不携带 `WWW-Authenticate`；超限授权与声明的 `Content-Length` 不符均在读体前直接拒绝（不返回 `411`，以兼容 `libra` 的 `Transfer-Encoding: chunked` 与无 `Content-Length` `h2c` 上传，BRH-32 / BRH-29） |
| PUT `413 Payload Too Large` | 无 `Content-Length`（`Transfer-Encoding: chunked` 或 `h2c`）上传累计字节数超过 `grant.size` | 读体循环在追加 chunk 前触发即刻中止并停止 poll 后续帧，不携带 `WWW-Authenticate`，零存储写入（BRH-32） |

`storage-only`（`push_policy=trunk`）形态不适用上述 review 限制。

## Review 形态 MST/2 配置校验错误（BRH-21）

在 `push_policy=review` 形态下启用 `[mst2]`（`mst2.enabled = true`）时，`Config::validate`（作用于 `config validate` CLI 与 `AppContext::new` 启动路径）要求必须配置非空 `mst2.auth_token`；缺失时返回既有 `MegaError::Other`（`"mst2.auth_token is required when mst2.enabled is true in review mode"`），错误输出仅含字段名、不含任何凭据明文。`storage-only`（`push_policy=trunk`）形态继续保留无 token 实验模式。

令牌应从受限文件（`${file:/run/secrets/mega2_mst2_token}`）或 `MEGA_MST2__AUTH_TOKEN` 注入。仅限隔离的 `storage-only` 实验环境可省略令牌并允许匿名读取。轮换时替换令牌、设置全新的非空 `mst2.authorization_epoch`、重启所有副本并更新客户端。默认 epoch 为 `"1"`，空白值会导致配置校验失败。

- `401 UNAUTHENTICATED` 表示凭据无效或缺少 `X-Mega-Snapshot-Lease`。检查 Bearer 令牌或网站会话。
- `403 SCOPE_FORBIDDEN` 表示作用域、路径或授权版本不再允许读取。检查 Cedar 权限，epoch 变更后须重新 resolve。
- `410 LEASE_EXPIRED` 表示租约已释放、已过期或不匹配。重新 resolve 获取租约。排查时可用响应的 `X-Request-Id` 与 `error.request_id` 对照。

## 响应安全

- `ApiError` 只向客户端暴露 4xx 细节。
- 5xx 统一返回 `Internal server error`，内部细节只写日志。
- secret、token、password、API key 等敏感值不得写入错误 message。
- 涉及配置、Vault、凭据解析的错误应使用脱敏后的路径或字段名。

## 验证要求

涉及错误定义、错误映射或错误路径迁移时，必须运行：

```bash
cargo +nightly fmt --all --check
cargo clippy --all-targets --all-features -- -D warnings
source .env.test && cargo test --all
```

并根据变更范围补充：

```bash
cargo build
cargo build --tests
```

## plan-20260905（Trunk 直推）

本计划未新增用户可见的 `MegaError` 枚举变体。`StaleMonorepoRootRef` 在计划前已存在。TP-15/17/19 的协议拒绝（trunk 链长、token 路径前缀、B0 非 `main` 分支）走既有 `MegaError::Other` 字符串，不在此登记新类型。TP-18 当时的 LFS review-only 404 字符串已由 [`plan-20260909.md`](./plan/plan-20260909.md) 移除（不新增错误类型）。

## plan-20260909（Storage-only LFS）

N/A：本计划未新增 `MegaError` 变体。Trunk LFS 拒绝沿用既有 HTTP 状态（401/403）与 `lfs_auth_challenge`，不登记新错误类型。

## plan-20260907（git-internal 0.9.0 / BLAKE3）

N/A：未新增用户可见的 `MegaError` 枚举变体。跨 kind / 错宽度 ID、非法 Buck `sha1:`+64 hex 与未实现的 LFS BLAKE3 业务路径走既有 fail-closed 文案，不在此登记新类型。

## plan-20260901（FastCDC Media + receive-pack / 导入可靠性）

N/A：未新增用户可见的 `MegaError` 枚举变体。Media HTTP 用领域错误映射 400/404/409/500（见 [`docs/refactoring/fastcdc-media.md`](./refactoring/fastcdc-media.md)）；`MegaError::is_retryable_db_serialization` 仅供 batch insert 内部重试分类，不改变对外错误面。

## plan-20260911（storage-only Agent Capture，已退场）

> 历史记录：`/api/v1/agent-capture` 已由 MTR-26/MTR-28 移除，路由不再挂载，旧 `[agent_capture]` 配置会被 loader 拒绝；Agent 会话历史改经 scoped traces Git 上传、经 `/api/v1/traces` 查询（见 [`refactoring/traces.md`](./refactoring/traces.md)）。以下内容仅描述该接口在役时的行为。

N/A：未新增用户可见的 `MegaError` 枚举变体。`/api/v1/agent-capture` 当时使用固定 HTTP envelope `{ "error": { "code", "message" } }`（`unauthorized` / `not_found` / `conflict` / `bad_request` / `payload_too_large` / `missing_raw`），不登记新的 `MegaError` 类型。

## plan-20260912（storage-only 提交后出站事件）

N/A：未新增用户可见的 `MegaError` 枚举变体。`[storage_events]` 配置/启动错误复用 `MegaError::Other`（review 形态启用、缺 `installation_id`、重复 target id、非法 id、非 HTTPS URL、timeout 越界、HMAC 编码非法、未知 event 字面量、过滤集合超限、非 canonical path、agent 过滤不成对）。投影超 16 KiB 或非法 metadata 记为丢弃，不得映射回已提交写入的 HTTP 状态。

WH-11 启动 secret 绑定沿用同一错误类：target `secret_ref` 的 SecretRef 形状/命名空间（`vault://secret/config/<profile>/storage_events/targets/<id>/hmac#<field>`）错误在 `config validate` 与服务启动两处均失败；启用时 vault 解析失败（secret/字段缺失、字段非字符串）或 `hex:<even-hex>` 编码非法同样使启动失败。脱敏保证：错误文本不含 SecretRef URI（resolver 错误固定为 `vault://secret/***#***`），绝不含解密值；诊断只命名字段路径（如 `storage_events.targets[0].secret_ref`）与要求的命名空间模板。

WH-14 补齐两条同类 `MegaError::Other` 配置错误，两者在 enabled 与 disabled 形态都执行（沿用「disabled 仍做结构校验、只跳过 vault 取值」契约）：

- `[storage_events] shutdown_grace_seconds must be 0..=10` —— ADR-WH-03 要求 drain 有界；`0` 合法（立即 abort 在途任务），上界是契约。此前该字段只在 unknown-field 白名单与 reload 重启登记里出现，没有范围门。
- `[[storage_events.targets]] oci_repositories contains an invalid OCI repository name` —— 过滤项必须是 canonical distribution `remoteName`，与入站 `/v2` 同一判定（`src/common/oci_name.rs` 单一实现，大小写敏感、不折叠）。router 永不会产生的名字也永不会匹配，属于静默失效的订阅，故 fail-closed。

两条诊断都只命名字段路径与规则，不回显 target `url`、`secret_ref` 或任何 secret。

## plan-20260920（GitHub 出站同步 operator HTTP 错误投影，`OX-76`）

`[github_sync]` operator HTTP 错误不暴露任意内部错误字符串或原始上下文类型，而是统一投影为闭合 DTO `GithubSyncOperatorErrorDto { code, message }`（已登记于 `ApiDoc` OpenAPI components）：

- `401 Unauthorized` — `code = "unauthenticated"`（缺失或未知 operator token）
- `403 Forbidden` — `code = "forbidden"`（已识别 token 越 binding 或 action scope）
- `404 Not Found` — `code = "unknown_binding"`（已授权但 binding ID 不存在）
- `409 Conflict` — `code = "precondition_mismatch" | "cursor_cas_conflict" | "state_not_allowed"`
- `500 Internal Server Error` — `code = "audit_unavailable" | "internal_error"`（审计写入失败 fail-closed）

operator 写命令审计 DTO（`OX-111` `OperatorAuditRecord`）严格限定五个白名单字段（`actor_name`、`binding_id`、`action`、`idempotency_key`、`outcome_code`），构造器仅接受已鉴权的 `AuthorizedOperator`、经 `OperatorAuditIdempotencyKey::parse` 校验的键与闭合 `OperatorAuditOutcomeCode` 枚举，拒绝通用内部对象或未校验诊断文本。其自定义 `Serialize` 与 `Debug` 输出（`OX-154`）对所有字段做纵深脱敏，绝不输出原始 operator token、GitHub PAT、SSH 私钥或原始 stderr。所有写命令均须先经 `execute_audited_operator_write`（`OX-46`）通过 `OperatorAuditSink` 记录具名审计事件，审计写入失败即 fail-closed 返回 `500 audit_unavailable`，绝不推进游标。`cursor-reset` 与 `force` 共享的两端 tip 预检（`OX-45` `preflight_operator_expected_tips` / `verify_preflight_generation_unchanged`）在缺少或非法 `expected_remote_tip`/`expected_local_oid`、binding 非 `parked`、或请求中途 `generation` 变更时一律 fail-closed 返回 `409` 且不写游标、不改派为 `force`。随后的实时两端复核（`OX-78` `revalidate_operator_expected_tips`）每次都会重新执行实时 SSH `advertise` 并重读本地原生 `main` OID，绝不复用 `status` 缓存观察值；任一端与请求不符即返回 `409 precondition_mismatch` 且零游标写入。`POST /api/v1/github-sync/bindings/{id}/cursor-reset`（`OX-17`）串联 `OX-37`（`cursor_reset` 范围）→ `OX-45` 预检 → `OX-78` 实时复核并要求两端非零 tip 相等 → `OX-46` 具名审计 → `OX-137` 游标 CAS（零 receive-pack），并发 CAS 竞争映射为 `409 cursor_cas_conflict`。`POST /api/v1/github-sync/bindings/{id}/force`（`OX-18`）严格要求 `force` 范围（`cursor_reset` 不授 `force`），经 `OX-45`/`OX-78` 实时复核并验证第三 OID 构造 `ValidatedForce`，先经 `OX-46` fail-closed 具名审计再调用 `OX-79` 发送原语；远端 `ng` 映射 `409 precondition_mismatch`、并发 CAS 映射 `409 cursor_cas_conflict`、审计或远端/传输失败映射 `500` 且均保持 `parked` 游标不变。

## plan-20261201-service-principal-bot（委托 Bot `X-Mega-Service-Assertion` `401` / `403` 语义与优先级，`SPB-03`）

当 HTTP 请求携带 `X-Mega-Service-Assertion` 请求头时，验证器按固定优先级执行**认证先于鉴权**（无该头则 O(1) 透传，不改变既有 Cookie / PAT / `orion2` 通道语义；任意错误输出与日志严禁回显原始 JWT 或 HMAC 密钥）：

- **`401 Unauthorized`（认证 / 格式 / 边界拒收，写 0 行 `audit_logs`）：**
  - `[bot_auth].enabled = false` 或运行形态非 `monorepo.push_policy = "review"`；
  - 凭据混用：请求同时携带 `X-Mega-Service-Assertion` 与 `Cookie` 或 `Authorization`（禁止回落至人类会话或 Mono PAT）；
  - 请求头重复、非 UTF-8、为空或超过 4096 字节（`DEP-SPB-06`）；
  - 非三段式紧凑 JWS、`alg != "HS256"`、`typ` 非缺省且非 `"JWT"`、`kid` 缺失或不在活跃 `kid` / 轮换 `previous_kid` 槽位、常量时间 HMAC-SHA256 验签失败；
  - `iss` / `aud` 不匹配；违反精确时间不等式（`exp <= iat`、`exp - iat > 60`、`now < iat - max_skew_secs` 或 `now > exp + max_skew_secs`；双端 NTP 同步前提下最坏自然失效上界 `<= 60 + 2 * max_skew_secs`）；
  - `jti` / `bot_id` / `grant_id` 为空或超 128 字符、`bot_slug` 不满足 `^[a-z0-9][a-z0-9._-]{1,62}$`、`delegator_username` 为空或等于 `"__anonymous__"`、`path_prefixes` 为空 / 超 64 项 / 含非规范路径、或 `scopes` 为空数组。
- **`403 Forbidden`（已验签授权拒绝，进入外层拒绝审计）：**
  - 密码学验签与基础结构全部合法，但 `scopes` 包含四类白名单（`code:read`、`cl:read`、`cl:collab_write`、`traces:read`）之外的任意未知项（如 `docs:write`、`channels:write`）；
  - 后续由最外层路由白名单与三方交集求值器（`SPB-10` / `SPB-11`）拦截的非 28 白名单路由、缺少所需 `BotScope`、运行态 `cedar.enforcement != "enforce"`、路径前缀越界或委托人 Cedar 权限不足。
