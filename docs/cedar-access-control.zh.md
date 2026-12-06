[English](cedar-access-control.md) · 中文

# Cedar 访问控制使用与配置指南

本文面向部署与使用 Mega2 的团队，说明在 **`review` 模式**下如何初始化管理员、编写与更新 `/.mega_cedar.json`、配置路径级权限，以及如何按顺序开启 `[cedar].enforcement`。

如需生产上线门禁、Kill Switch 紧急降级与内部开发契约，见 [认证与授权手册](manual/authz.md)。

---

## 1. 适用范围：什么时候用 Cedar，什么时候用 Push Token

Mega2 提供两套互不混用的访问控制机制，按 `monorepo.push_policy` 划分：

| 运行模式 | `monorepo.push_policy` | 权限控制方式 | `[cedar].enforcement` |
| --- | --- | --- | --- |
| 独立存储 / 主干模式（`storage-only`） | `trunk`（默认） | `[git].push_auth = "token"` + `[[git.push_tokens]]`（按 `paths` 前缀授权） | **必须为 `off`**（设为其他值会阻止启动） |
| 评审工作区模式（`review` / 搭配 MegaUI） | `review` | Cedar 访问控制（`/.mega_cedar.json` + 内置策略） | 支持 `off` / `shadow` / `enforce` |

- `trunk` 模式下的静态 Token 配置见 [部署指南](deployment.zh.md) 与 [trunk 部署手册](deploy-trunk.md)。
- 启用 Cedar 强制校验（`shadow` 或 `enforce`）前，必须先确认配置处于 **`push_policy = "review"`**（参考 [`../config/config-review.toml`](../config/config-review.toml)）。

---

## 2. Cedar 授权的三层分工

理解 Mega2 的 Cedar 权限，只需分清三个位置：

1. **执行开关（配置文件 / 环境变量）**：`[cedar].enforcement`（或 `MEGA_CEDAR__ENFORCEMENT`），控制是否开启鉴权，共三态：
   - `off`（默认）：不加载 `/.mega_cedar.json` 构建快照，不拦截业务请求（管理接口仍按传统方式读取 `/.mega_cedar.json` 中的 `UserGroup::"admin"`）。
   - `shadow`：启动前加载快照并真实评估，只记录 `event=authz_would_deny` 日志，**不拒绝请求**。
   - `enforce`：启动前必须成功构建快照，运行时严格拦截（返回 HTTP `403` 或协议错误），快照缺失或损坏时 **fail-closed（全部拒绝）**。
2. **权限数据（仓库内 `/.mega_cedar.json`）**：权限的唯一真相源，保存在主分支根目录，定义用户（`User`）、用户组（`UserGroup` 及组继承）和仓库路径实体（`Repository::"/"` 及子路径 `Repository::"/project/app"`）。
3. **内置规则与审阅人文件**：
   - 核心权限规则与 Schema 由 [`../src/contract/policy/mega_policies.cedar`](../src/contract/policy/mega_policies.cedar) 和 [`../src/contract/policy/mega.cedarschema`](../src/contract/policy/mega.cedarschema) 在编译期内嵌，决定每个角色拥有哪些动作。
   - 仓库内的 `.cedar/policies.cedar`（如 `/.cedar/policies.cedar` 或 `/project/app/.cedar/policies.cedar`）仅用于 **Change List 默认审阅人（`code:review`）匹配**，不控制仓库读写鉴权。

---

## 3. 内置角色与动作对照表

核心策略定义了四类常见主体权限（组继承链默认 `admin → matainer → reader`）：

| 角色 / 条件 | 允许的 Cedar 动作 | 典型对应操作 |
| --- | --- | --- |
| 公开仓库（`is_private: false`）上的任意已认证 `User` | `viewRepo`、`pullRepo`、`forkRepo`、`openIssue`、`createChangeList` | 浏览与拉取代码、提 Issue、创建 CL（**不含** `pushRepo`） |
| `readers` 组（默认 `UserGroup::"reader"`） | `viewRepo`、`pullRepo`、`forkRepo`、`openIssue`、`createChangeList` | 私有仓库的只读与提议变更权限 |
| `maintainers` 组（默认 `UserGroup::"matainer"`，继承 `reader`） | `pushRepo`、`editIssue`、`editChangeList`、`collaborateChangeList`、`assignIssue`、`approveChangeList` | 推送代码、产品文件写 API、Tag 写、Artifacts 写、Buck 上传会话、编辑/评审/合并 CL |
| `admins` 组（默认 `UserGroup::"admin"`，继承 `matainer`） | `pushRepo`、`addMaintainer`、`addAdmin`、`deleteRepo`、`deleteIssue`、`deleteChangeList` | 根仓 `/` 的 `addAdmin` 还负责合并修改 `/.mega_cedar.json` 的 CL、调用 `/api/v1/admin/*`、管理 Webhook 与第三方仓库导入 |
| `ServicePrincipal`（委托 Bot） | 静态上限仅 `viewRepo`、`collaborateChangeList` | 需启用 `[bot_auth]` 且 `cedar.enforcement = "enforce"`，并受请求范围与委托人实时权限的三方交集限制 |

> **说明**：默认播种的维护者组名为历史拼写 `UserGroup::"matainer"`；策略按 `Repository` 实体上的 `maintainers` 字段引用组，你可以在 `/.mega_cedar.json` 中沿用该名称，也可以自定义新的组名（如 `UserGroup::"app-maintainers"`）并在 `repos` 中指向它。

---

## 4. 首次初始化：配置初始管理员

当数据库尚无 `/` 主分支引用时（执行 `mega2 --config <file> service init --yes` 或空库首次启动服务），Mega2 会读取 `[monorepo].admin` 自动播种 `/.mega_cedar.json` 和 `/.cedar/policies.cedar`（细节见 [初始化手册](manual/monorepo-init.zh.md)）。

### 方式一：通过配置文件

```toml
[monorepo]
admin = ["alice", "bob"] # 默认为 ["mega2"]
push_policy = "review"

[cedar]
enforcement = "off" # 初次启动建议先用 off 或 shadow 验证登录，再切换 enforce
```

### 方式二：通过环境变量

`monorepo.admin` 支持逗号分隔的环境变量覆盖：

```bash
export MEGA_MONOREPO__ADMIN="alice,bob"
export MEGA_MONOREPO__PUSH_POLICY="review"
export MEGA_CEDAR__ENFORCEMENT="off"
```

校验要求与注意事项：
- 列表项不能为空，且禁止写入保留匿名主体 `User::"__anonymous__"`。
- **用户名匹配规则**：配合 MegaUI 使用时，Mega2 取认证会话的 `name` 作为 `LoginUser.username`（即 Cedar 的 `User::"<username>"`），请确保这里填写的用户名与登录账户一致。
- **双系统边界**：MegaUI 的 `MEGAUI_SYSTEM_ADMIN_EMAILS` 只控制网页端管理权限，与 Mega2 的 `/.mega_cedar.json` 互相独立，不会自动同步。
- **仅首次空库生效**：仓库一旦完成首次初始化，事后修改 `monorepo.admin` **不会**改写已存在的 `/.mega_cedar.json`；后续变更必须直接编辑仓库内的 `/.mega_cedar.json`。

---

## 5. 配置与修改 `/.mega_cedar.json`

### 5.1 默认生成的根权限文件

初始化时，`generate_entity` 会把根仓库 `Repository::"/"` 默认设为私有（`is_private: true`），并将初始管理员加入 `UserGroup::"admin"`：

```json
{
  "users": {
    "User::\"alice\"": {
      "euid": "User::\"alice\"",
      "parents": ["UserGroup::\"admin\""]
    }
  },
  "repos": {
    "Repository::\"/\"": {
      "euid": "Repository::\"/\"",
      "is_private": true,
      "admins": "UserGroup::\"admin\"",
      "maintainers": "UserGroup::\"matainer\"",
      "readers": "UserGroup::\"reader\"",
      "parents": []
    }
  },
  "user_groups": {
    "UserGroup::\"admin\"": {
      "euid": "UserGroup::\"admin\"",
      "parents": ["UserGroup::\"matainer\""]
    },
    "UserGroup::\"matainer\"": {
      "euid": "UserGroup::\"matainer\"",
      "parents": ["UserGroup::\"reader\""]
    },
    "UserGroup::\"reader\"": {
      "euid": "UserGroup::\"reader\"",
      "parents": []
    }
  },
  "changelists": {},
  "issues": {}
}
```

### 5.2 常见配置场景

#### 场景 A：增删全局成员与角色
在 `users` 中添加用户并将其 `parents` 指向对应组即可：
- 只读成员：`["UserGroup::\"reader\""]`
- 全局维护者：`["UserGroup::\"matainer\""]`
- 全局管理员：`["UserGroup::\"admin\""]`

#### 场景 B：开放全库公开只读
将 `Repository::"/"` 的 `"is_private"` 改为 `false`。所有已认证用户都将获得公开读与提议权（`viewRepo`、`pullRepo`、`forkRepo`、`openIssue`、`createChangeList`），但**仍不能直接推送**（`pushRepo` 仍仅限 `maintainers` / `admins`）。

#### 场景 C：按子目录配置独立访问控制（Path-Scoped ACL）
在 `user_groups` 中定义子团队分组，并在 `repos` 中增加规范子路径实体（如 `Repository::"/project/payments"`）：

```json
{
  "users": {
    "User::\"alice\"": { "euid": "User::\"alice\"", "parents": ["UserGroup::\"admin\""] },
    "User::\"bob\"":   { "euid": "User::\"bob\"",   "parents": ["UserGroup::\"payments-maintainers\""] },
    "User::\"carol\"": { "euid": "User::\"carol\"", "parents": ["UserGroup::\"payments-readers\""] }
  },
  "user_groups": {
    "UserGroup::\"admin\"":                { "euid": "UserGroup::\"admin\"",                "parents": ["UserGroup::\"matainer\""] },
    "UserGroup::\"matainer\"":             { "euid": "UserGroup::\"matainer\"",             "parents": ["UserGroup::\"reader\""] },
    "UserGroup::\"reader\"":               { "euid": "UserGroup::\"reader\"",               "parents": [] },
    "UserGroup::\"payments-maintainers\"": { "euid": "UserGroup::\"payments-maintainers\"", "parents": ["UserGroup::\"payments-readers\""] },
    "UserGroup::\"payments-readers\"":     { "euid": "UserGroup::\"payments-readers\"",     "parents": [] }
  },
  "repos": {
    "Repository::\"/\"": {
      "euid": "Repository::\"/\"",
      "is_private": true,
      "admins": "UserGroup::\"admin\"",
      "maintainers": "UserGroup::\"matainer\"",
      "readers": "UserGroup::\"reader\"",
      "parents": []
    },
    "Repository::\"/project/payments\"": {
      "euid": "Repository::\"/project/payments\"",
      "is_private": true,
      "admins": "UserGroup::\"admin\"",
      "maintainers": "UserGroup::\"payments-maintainers\"",
      "readers": "UserGroup::\"payments-readers\"",
      "parents": []
    }
  },
  "changelists": {},
  "issues": {}
}
```

### 5.3 路径规范与祖先链求值规则

编写 `/.mega_cedar.json` 时必须遵守以下规则，否则构建快照时会被拒收：

1. **保留根仓库**：`Repository::"/"` 不可删除，缺失时系统会 fail-closed 拒绝授权。
2. **规范路径格式**：子路径实体 ID 必须以 `/` 开头且不带尾斜杠（例如 `Repository::"/project/payments"`），禁止 `//`、`.`、`..` 及控制字符，且外层 JSON 键必须与内部 `"euid"` 字符串完全一致。
3. **祖先链加性并集（Additive Union）**：访问 `/project/payments/api` 时，系统会依次检查 `Repository::"/project/payments/api"`（若存在）→ `Repository::"/project/payments"` → `Repository::"/"`，**任一祖先允许即放行**。
   - 全局管理员 `alice` 对所有子路径都有效；
   - 子路径维护者 `bob` 可以推送 `/project/payments` 及其子目录，但对兄弟目录 `/project/web` 或根 `/` 的管理接口会被拒绝；
   - 如果根 `Repository::"/"` 设为 `is_private: false`，其公开读权限会延续到所有后代路径。
4. **合法引用**：`parents`、`admins`、`maintainers`、`readers` 引用的每个 `UserGroup` 必须在 `user_groups` 中定义；禁止出现保留主体 `User::"__anonymous__"`。

### 5.4 提交并立即生效

`/.mega_cedar.json` 通过常规 Git / CL 流程维护，**无需重启服务**：

```bash
# 1) 克隆根仓库并修改权限文件
git clone http://127.0.0.1:9000/ mega-root
cd mega-root
# 编辑 .mega_cedar.json
git add .mega_cedar.json
git commit -m "chore(authz): add bob as /project/payments maintainer"
git push origin HEAD:refs/heads/main
```

- 在 `review` 模式下，推送会生成一条 Change List；**涉及 `/.mega_cedar.json` 的 CL 只能由具备根 `/` `addAdmin` 权限的管理员合并**（普通 maintainer 无法合并，避免自我提权）。
- 合并完成后，Mega2 会自动构建新的 `EntitySnapshot` 并原子切换内存快照，同时清理 Redis 管理员列表缓存，撤权与授权立即生效。
- 若合并了语法或语义错误的 `/.mega_cedar.json`，重建会失败、保留上一份快照并将状态标记为 `dirty`（日志记录 `event=authz_rebuild_failed`）；在 `enforce` 模式下 `dirty` 会拒绝所有受保护操作，提交一份修复后的 `/.mega_cedar.json` 即可自动清除 `dirty`。

---

## 6. 分阶段开启 `[cedar].enforcement`

`[cedar].enforcement` 属于**需重启生效**的配置，不支持热重载。建议按 `off → shadow → enforce` 顺序切换：

### 步骤 1：确认模式与初始管理员
1. 确认配置中 `[monorepo].push_policy = "review"`。
2. 用初始管理员身份调用 `GET /api/v1/admin/me`（返回 `is_admin: true`）和 `GET /api/v1/admin/list`，确认登录用户名与 `/.mega_cedar.json` 中的 `User::"<name>"` 一致。
3. 确认部署形态为 `service http` 或 `service multi`（独立 `service ssh` 进程不支持 `enforcement != off`）。

### 步骤 2：切换到 `shadow` 观察日志
修改配置（或设置环境变量 `MEGA_CEDAR__ENFORCEMENT=shadow`）：

```toml
[monorepo]
push_policy = "review"

[cedar]
enforcement = "shadow"
```

先校验配置，再重启服务：

```bash
mega2 --config /etc/mega2/config-review.toml config validate
# 重启 mega2 容器或服务进程
```

观察服务日志中的 `event=authz_would_deny`、`event=authz_rebuild_failed` 与 `event=merge_authz_unavailable`。每条 `authz_would_deny` 都会标出被拒原因（如 `cedar_denied`、`request_scope_denied`、`store_dirty`），据此补齐 `/.mega_cedar.json` 中遗漏的成员或子路径权限。

### 步骤 3：切换到 `enforce` 强制执行
确认不再有预期外的 `authz_would_deny` 后，将 `enforcement` 改为 `"enforce"`（或 `MEGA_CEDAR__ENFORCEMENT=enforce`），再次运行 `config validate` 并重启服务：

```toml
[cedar]
enforcement = "enforce"
```

验证方法：
- 以非管理员身份请求 `GET /api/v1/admin/list`，应返回 `403 Forbidden`；
- 以仅具 `reader` 权限的用户向受保护路径推送或调用写 API，应被拒绝；
- 以目标路径的 `maintainer` 或根 `admin` 执行同一操作，应正常通过。

### 步骤 4：紧急回退
如上线后出现权限误拦，可将 `enforcement` 改回 `"off"` 并重启 `mega2` 立即恢复。生产环境可使用内置降级脚本 `scripts/authz_kill_switch.sh`，详见 [认证与授权手册](manual/authz.md#kill-switch紧急改回-off)。

---

## 7. 目录级 Code Review 审阅人配置（`.cedar/policies.cedar`）

除 `/.mega_cedar.json` 外，你可以在仓库根目录或任意子目录维护 `.cedar/policies.cedar`，为 Change List 指定默认审阅人：

```cedar
permit(action == "code:review", principal, resource)
    when { resource.path.startsWith("") }
    to ["alice", "bob"];
```

- 首次初始化时，Mega2 会自动在根目录生成 `/.cedar/policies.cedar` 并把 `monorepo.admin` 设为默认审阅人。
- 在子目录（如 `/project/payments/.cedar/policies.cedar`）新增同名文件时，Mega2 会按目录层级从根向下收集并继承匹配审阅人。

---

## 8. 常见问题排查

| 现象 / 报错 | 原因 | 解决办法 |
| --- | --- | --- |
| 启动报错 `push_policy=trunk requires cedar.enforcement="off"` | `trunk` 模式不支持 Cedar 授权门 | 保持 `cedar.enforcement = "off"` 并改用 `git.push_auth = "token"`；或按流程切换至 `push_policy = "review"` |
| 修改 `monorepo.admin` 并重启后管理员未变化 | 数据库已完成首次初始化，不再重新播种 | 通过 Git / CL 修改仓库根目录的 `/.mega_cedar.json` |
| 合并修改 `/.mega_cedar.json` 的 CL 被拒绝 | 合并 ACL 变更需要根仓 `/` 的 `addAdmin` 权限 | 使用已在 `UserGroup::"admin"`（或根 `admins` 组）中的管理员账号合并 |
| 开启 `enforce` 后所有受保护接口都返回 `403` | `/.mega_cedar.json` 解析失败导致快照 `dirty`，或缺失 `Repository::"/"` | 查看日志中的 `event=authz_rebuild_failed`，修复 `/.mega_cedar.json`；紧急情况先切回 `off` 重启 |
| 单独启动 `mega2 service ssh` 失败 | 非 `off` 模式下命令层禁止独立 SSH 进程 | 改用 `mega2 service multi` 统一托管 HTTP 与 SSH |
| 开启 `[bot_auth]` 时 `config validate` 失败 | 委托 Bot 强制要求 `review` + `cedar.enforcement = "enforce"` | 先完成 `review` 与 `enforce` 配置并满足 HMAC 密钥要求（见 [配置参考](configuration.zh.md)） |

---

## 相关文档

- [认证与授权手册](manual/authz.md) — 生产发布门禁、`authz-audit`、Kill Switch 与双系统边界
- [Monorepo 初始化手册](manual/monorepo-init.zh.md) — 首次初始化产物与 `monorepo.admin` 播种规则
- [配置参考](configuration.zh.md) — `[cedar]`、`[monorepo]`、`[bot_auth]` 与配置来源优先级
- [部署指南](deployment.zh.md) — `trunk / storage-only` 与 `review + MegaUI` 两种部署形态
