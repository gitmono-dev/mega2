# Mega2 改进计划文档索引

本目录包含 mega2 的改进计划文档体系。这些文档构成一个相互联系的系统，描述了 contract 边界、配置管理、敏感凭据存储、邮件通知和用户通知的完整改进方案。

> **通用治理规范**：所有改进计划文档必须遵循 **`general.md`** 中定义的共同结构、约束、版本管理和评审标准。在执行改进时，请首先查阅 `general.md` 了解共同需求。

## 📚 文档概览

### 0. **general.md** — 通用治理与组织规范

- **目标**：定义所有改进计划文档的统一组织方式、共同约束、治理规则和执行标准
- **核心内容**：
  - 文档组织体系与分层结构
  - 所有文档的必需部分与禁止内容
  - 跨文档协调的共同规则
  - 执行时的共同需求与验收标准
  - 团队协作与决策流程
  - 文档版本与变更管理
  - 关键术语与定义
- **作用**：基础框架，所有其他文档的执行基准

### 1. **refactoring/config.md** — 配置模块的模块化与 SecretRef 实现
- **目标**：将配置系统从 `src/common/config.rs` 提升为一级 `src/config/` 模块，实现敏感凭据的 vault 存储和运维命令
- **核心内容**：
  - 配置模块结构拆分（8 个阶段）
  - 敏感凭据分类（引导配置、早期运行时依赖、可迁移凭据）
  - SecretRef 设计与 resolver 实现
  - CLI 两阶段加载（LoadMode）框架
  - Profile、热加载、集中校验等高级特性
- **关键前置**：日志脱敏工具、CLI LoadMode 框架设计
- **阶段范围**：0a - 8（共 8 个阶段）

### 1a. **refactoring/contract.md** — Contract 边界归并
- **目标**：将 API 数据契约、Git 协议、Vault 与权限策略相关代码统一归入 `src/contract/`
- **核心内容**：
  - `api_model` → `contract::api`
  - `git_protocol` → `contract::git_protocol`
  - `vault` → `contract::vault`
  - `saturn` + `api::guard` → `contract::policy`
- **关键前置**：无；属于结构性路径迁移
- **阶段范围**：0 - 2（结构归并、文档同步、常规门禁）

### 2. **refactoring/vault.md** — Vault 安全加固与凭据迁移
- **目标**：加固 vault 安全（fail-closed、脱敏、权限等），为凭据迁移提供坚实基础
- **核心内容**：
  - Vault 现状分析与安全风险评估
  - 分阶段加固计划（A-J 共 10 个阶段）
  - 最小 DB/Vault bootstrap 设计
  - CLI 运维命令实现
  - Secret 轮换、审计、权限管理
  - 备份恢复方案
- **关键前置**：日志脱敏工具、与 config 的 CLI 协同设计
- **阶段范围**：A - J（共 10 个阶段）

### 3. **refactoring/mail.md** — 本仓 SMTP 邮件模块（已废止）
- **状态**：废止。mega2 不再实现、配置或运行 SMTP 邮件投递（ADR-WA-08）。
- **现行事实源**：[`website-mail.md`](./website-mail.md)（产品邮件经 website 内部 API）；本文件仅保留废止说明与历史索引。
- **不要**：把 `mail.md` 当作活的 SecretRef / SmtpMailer / Mailpit 设计文档。

### 4. **refactoring/notification.md** — 多渠道用户通知系统
- **目标**：通知编排（in-app / 可选 Slack/webhook）与用户偏好；产品邮件经 website-mail 客户端转发。
- **核心内容**：
  - primary = `in_app`；`delivery_mode=email` 映射为「写 in-app + POST website」
  - 无 `EmailChannel` / `email_jobs` / 本仓 SmtpMailer
  - website-mail 客户端配置（`notification.website_mail_*`）
  - 触发器与偏好 API 表面
- **关键前置 / 契约**：[`website-mail.md`](./website-mail.md)；Slack/webhook 凭据可继续用 SecretRef
- **长期收尾**：webhook/slack 完善、build 完成触发器、多实例矩阵（见 `plan-long.md` PT-09）

### 4a. **refactoring/orbit.md** — Orbit 对象存储（已内联；依赖治理历史存档）
- **当前拓扑（事实源，与 `orbit.md` 头部一致）**：orbit 契约与实现已迁入本 package —— `src/orbit_api/`（traits / config / errors）+ `src/orbit/`（`object_store` 后端）；对象存储由 `src/jupiter/storage/object_storage.rs::build_object_storage` 直接调用 `crate::orbit::factory::ObjectStorageFactory::build`
- **历史正文（保留供审计，不再是现行设计）**：
  - 把对 orbit **实现 crate** 的 `path` 项目引用重构为只依赖 `orbit-api`（纯 API/契约 crate），并把唯一构造点通过依赖注入下沉到组合根 / 瘦二进制边界
  - 唯一实现 crate 触点定位（`Storage::new` 中的 `ObjectStorageFactory::build`）与 18 处已是 `orbit_api` 的引用；注入 `MegaObjectStorageWrapper` 值的两段式策略（seam 隔离 + lib/bin 拆分）
  - 2026-08-22 的「orbit 两个 crate 并入 workspace（方案 B）」中间态
- **关键前置**：无（结构性依赖治理）；与 config（ObjectStorageConfig 来源）、vault（启动顺序）协同
- **阶段范围**：0 - 3（共 4 个阶段，均属历史正文）
- **状态（2026-08-27 核对）**：⛔️ **双 package 拆分已被 `plan-20260824` 的单体内联撤销**。当前是**单 package `mega2`**（lib target `mega2_core` + `mega2` / `migrate_local_to_s3` 两个 bin target）：**无** `bin/` crate、**无** `crates/orbit*` workspace 成员、**无** `orbit-api` path 依赖、**无** `ObjectStorageProvider` 进程级注册表。本条目旧文记录的「✅ 已拆为 `mega2-core`（lib，仅 `orbit-api`）+ `mega2`（bin）」及 `cargo tree -p mega2-core` 验收口径、「是否发布 `orbit-api`」开放项均已失效，只作历史阅读

### 5. **refactoring/integration.md** — 集成测试策略与执行方案

- **目标**：基于 Docker Compose 的集成测试框架，验证配置、Vault、会话、通知编排与 git-cli 等端到端路径
- **核心内容**：
  - Docker Compose 测试栈（PostgreSQL、Redis、mailpit、rustfs、git-cli、`website-next`；`-p mega2-it`）
  - 黑盒 target：`integration_vault` / `integration_website_auth` / `integration_git_cli`
  - **mailpit 消费方 = website IT**；本仓**无** SmtpMailer→Mailpit 成功门
  - 覆盖矩阵与 CI（`config-validation.yml` 等）
- **关键依赖**：Docker、Docker Compose、PostgreSQL、Redis；website 会话/邮件 IT 另需 `website-next`
- **验收标准**：见 `integration.md` / `test-infra.md` 现行矩阵；不以本仓 SMTP 为门

### 5a. **refactoring/trunk-push.md** — Trunk 直推形态与 Monorepo 写入序列化

- **目标**：为「只用存储、不接入用户系统、不使用 Issue 与 Change List」的部署形态提供推送直接落入 `main` 的方案；并先行修复其所依赖的 Monorepo 根树写入路径缺陷
- **核心内容**：
  - `MonoWriteQueue`：根树写入的全局 FIFO 队列（顺序）+ 事务级 advisory lock（互斥）+ 根 ref CAS（正确性自检）
  - `advance_descendant_refs`：后代 ref 由「删除后重新懒生成」改为「续接推进」，消除 `refusing to merge unrelated histories`
  - Roll-up commit 的真实归属与 provenance trailer（取代硬编码 `mega <admin@mega.org>`）
  - `push_policy = "review" | "trunk"` 形态开关；无用户系统的推送认证（基础认证已于 4.2a 随阶段 4 交付）
  - 决策记录 ADR-TP-01..20 含 15a（21 条：队列约束、多 commit 推送与签名语义、一致性模型）
  - 面向 Agent 的推送语义：N = 1 原样落地，N > 1 自动合并为一个进入 `main`，squash commit 的 message 完整列出全部被合并 commit
  - 基础静态 token 认证已于 **4.2a 随阶段 4** 交付（阶段 5 收窄为多 token 运维，DEFER-TP-05）
- **关键前置**：阶段 1–3 是现有写入路径的缺陷修复，**可独立验收**；生产部署以阶段 2 为前置（阶段 1 删除式后代处理违反 I1）。阶段 4 依赖 1–3 全部完成
- **阶段范围**：1 - 6（共 6 个阶段，其中阶段 6 为可选优化：group commit、NOTIFY 唤醒、**物化 TTL + 墓碑回收**）
- **产品规则同步**：用户可见的路径、分支、Tag 与推送规则见 [`../user-guide.zh.md`](../user-guide.zh.md)；trunk 运行手册见 [`../deploy-trunk.md`](../deploy-trunk.md)

### 5b. **refactoring/libra.md** — Libra 协作与 Agent 变更证据

- **状态**：重构需求，尚未实现；文档 review 不代表功能验收。
- **目标**：把 Libra 捕获的意图、执行记录及验证结果接入 mega2 的任务、CL 修订、授权与主干追溯。
- **范围**：版本化摄取、不可覆写证据、任务隔离、委托身份、精确版本检查、原子 landing、历史查询及保留／删除。
- **执行顺序与优先级**：P0 契约与可信摄取 → 任务／修订 → 依赖 `trunk-push` 阶段 1–3 的合并把关；随后 P1 团队历史与运维，P2 可选依赖图／外部 SCM。具体阶段 0–5 与 AC-LB-01…15 见 [libra.md](libra.md)。
- **边界**：共用 trunk-push 根写入路径；ADR-TP-10 只约束 push 行，CL merge 不新增路径唯一入队约束；不要求 storage-only 部署接入 website 或人类审批。

### 5c. **refactoring/traces.md** — Scoped Traces 轨迹归档与检索协议（现行核心契约）

- **目标**：面向 Agent 的专属历史轨迹与会话归档服务；全面替代已退场的旧版 Capture
- **核心内容**：
  - Scoped Git push：通过 `refs/libra/traces`（HTTP / SSH）上传 checkpoint 与归档 pack
  - 只读 API：`/api/v1/traces/*`（capabilities、targets/resolve、streams、sessions、checkpoints、search）
  - 全文检索：基于 PostgreSQL `pg_trgm` GIN 索引的 literal search 及其后台构建与恢复运维
  - 凭据与权限：静态 push token 与 Mono SSH key 绑定到稳定 principal，独立 Cedar 权限判定
  - 协议常数：22 个固定在 `TracesProtocolLimits` 的资源与预算限制，禁止 operator 随意覆写
- **计划与实现**：[`../plan/plan-20261015.md`](../plan/plan-20261015.md) MTR 系列卡片

### 5d. **refactoring/agent-capture.md** — retired storage-only Agent Capture（已退役）

- **状态**：**已完全退役**。HTTP 路由（MTR-26）、`[agent_capture]` 配置与环境变量（MTR-27）、运行服务（MTR-28）及数据库实体（MTR-31）均已清理完毕；由 `traces.md` 全面替代。保留此文档仅作为历史演进与归档记录。

### 5e. **refactoring/storage-events.md** — storage-only 提交后出站事件

- **目标**：运维静态配置的 committed-write emitter；默认关闭，仅 storage-only `token`/`none` 可启用
- **核心内容（WH-01..WH-13 已发布）**：`[storage_events]` 装载/未知字段/形态门/restart-required；HTTPS HMAC 运输 + DNS 地址钉住；事件投影与静态过滤；有界 emitter 运行时与 CLI/service 清理尾段；启动时经 vault 解析 target secret 并注入应用（WH-11）；四类来源 hook 全部挂上（`repo.push` / `oci.manifest.published` / `lfs.object.uploaded` / `lfs.media.finalized`）；两类旧 Capture 事件已随 MTR-57 退场
- **计划**：[`../plan/plan-20260912.md`](../plan/plan-20260912.md)
- **边界**：无 webhook CRUD、无 outbox/retry、不复用 review CL webhook 表

### 5f. **refactoring/history-projection.md** — trunk 历史只读投影

- **目标**：从根历史确定性生成 Prefix / Exclude / Compose 视图，并通过只读 Git URL 提供完整前史
- **核心内容**：过滤器代数、八张派生表、根链与追赶、ViewRepo、注册准入、HTTP / SSH v0 / v2 读路径及故障恢复
- **计划**：[`../plan/plan-20261002.md`](../plan/plan-20261002.md)
- **边界**：P0 仅 trunk、sha1 与线性根链；视图不是读 ACL，不接受 push；P1–P3 留给 PT-14

### 5g. **refactoring/oci.md** — OCI Distribution 容器镜像服务

- **目标**：在 storage-only 模式下提供轻量级 OCI 容器镜像 Registry（`/v2`）
- **核心内容**：Manifest 与 Layer 存储、分块上传、Catalog 与 Tags 列表、与对象存储共用后端
- **计划**：[`../plan/plan-20260902.md`](../plan/plan-20260902.md)

### 5h. **refactoring/github-sync.md** — GitHub 出站同步

- **目标**：将 Monorepo 指定子路径的变更自动单向同步到指定的 GitHub 远端仓库
- **核心内容**：SSH 密钥托管、路径绑定、异步队列与重试、冲突检测
- **计划**：[`../plan/plan-20260916.md`](../plan/plan-20260916.md)

### 5i. **refactoring/fastcdc-media.md** — FastCDC 媒体与大文件切片

- **目标**：为 Git LFS 和大型媒体对象引入 FastCDC 内容寻址分块存储，优化对象去重与传输效率

### 5j. **refactoring/directory-entry-api.md** — Monorepo 目录与文件写入 API

- **目标**：定义产品写接口（`create-entry` / `delete-entry` / `move-entry` / `edit/save`）的行为与原子性保证
- **核心内容**：直接修改 Monorepo 目录树而不依赖客户端 Git clone，经由 MonoWriteQueue 统一推进 trunk tip

### 6. **其他文档**
- **[`../user-guide.zh.md`](../user-guide.zh.md)**：Monorepo 路径、公开分支、Tag 和推送规则；初始化布局见 [`../manual/monorepo-init.zh.md`](../manual/monorepo-init.zh.md)，trunk 不变式见 [`trunk-push.md`](trunk-push.md)
- **[`../deploy-trunk.md`](../deploy-trunk.md)**：trunk / storage-only 部署（`push_auth`、LFS、SSH、形态切换）
- **website-auth.md** / **website-mail.md**：Website 会话与产品邮件契约（见 `plan-20260731.md`）
- **protocol.md**：协议定义相关；分支和 Tag 的用户可见规则见 `../user-guide.zh.md`
- 本仓 Campsite 风格 chat/Notes 产品面已退场；不再维护独立 chat 改进文档
- **[`trunk-push-writers-audit.md`](trunk-push-writers-audit.md)**：trunk 写入者审计清单（TP-23，2026-09-06 快照），`trunk-push.md` 阶段 1 的证据底稿
- **[`mega-git-fixtures-audit.md`](mega-git-fixtures-audit.md)**：上游 Mega `tests/` Git fixtures 审计（plan-20260803 / GM-09，2026-08-03 快照）
- **[`web-integration-history.md`](web-integration-history.md)**（[English](web-integration-history.en.md)）：website 集成栈变更记录（2026-09-04）
- **[`augmentcode.md`](augmentcode.md)**：Augment Code 功能对比快照（2026-06-21）；其中「当前实现」描述早于后续重构，以文首现状注记为准

---

## ⚙️ 文档使用指南

### 快速入门

1. **第一次接触本计划**？阅读 **general.md** 了解框架和规则
2. **想了解总体执行计划**？阅读 **README.md** 的"执行顺序"部分
3. **关心具体模块**？阅读对应的 **refactoring/contract.md / refactoring/config.md / refactoring/vault.md / refactoring/notification.md / refactoring/website-mail.md**（`mail.md` 已废止）
4. **想验证功能**？查看 **refactoring/integration.md** / **refactoring/test-infra.md** 的集成测试场景

### 角色指南

| 角色 | 首先阅读 | 然后关注 |
|------|---------|--------|
| **项目经理** | README.md、general.md | 优先级、依赖关系、风险清单 |
| **工程师（contract）** | refactoring/contract.md、general.md | 模块边界、路径迁移、旧路径清理 |
| **工程师（config）** | general.md、refactoring/config.md | 前置依赖、硬约束、验收标准 |
| **工程师（vault）** | general.md、refactoring/vault.md | 与 config 的协同点、bootstrap 拆分 |
| **QA/测试** | refactoring/integration.md、general.md | 集成测试场景、验收标准 |
| **架构评审** | general.md、各模块文档 | 硬约束、多维评估、跨模块风险 |

### 常见问题

**Q: 某个阶段需要多少时间？**  
A: 文档中不包含时间估计。请根据团队的实际速度进行评估。

**Q: 这个改进与其他模块有什么依赖关系？**  
A: 查看对应文档的"前置依赖矩阵"或 README.md 的"执行顺序"部分。

**Q: 代码现状与文档不符，应该相信谁？**  
A: 检查文档顶部的"事实校准"日期。如果距今超过 1 个月或代码有重大变化，请提出来更新文档。

**Q: 能否跳过某个前置工作？**  
A: 查看对应的"前置依赖矩阵"。标记为"硬约束"的不能跳过；标记为"可选"的可以评估跳过。

**Q: 如何添加新的改进计划？**  
A: 参照 general.md 的结构创建新文档，确保包含所有必需部分。

---

## 🔗 文档之间的依赖关系

```
独立前置（第 0 轮）
  ├─ 日志脱敏工具
  │   → 供 config 0b、vault A、notification 使用
  │
  └─ CLI LoadMode 框架协同设计（config + vault 团队）
      → config 阶段 2 与 vault 阶段 D 都依赖此

核心改进计划（第 1-2 轮）
  ├─ config 阶段 0a → 0b（使用脱敏工具）
  ├─ vault 阶段 A（使用脱敏工具）
  │   → 这两个可以并行进行
  │
  ├─ config 阶段 1 → 2（使用 CLI LoadMode）
  ├─ vault 阶段 B（最小 bootstrap）
  │   → vault B 应在 config 3 前或同期完成
  │
  ├─ config 阶段 3（依赖 vault B）
  ├─ vault 阶段 C → D（使用 CLI LoadMode）
  │   → 这些可以并行进行
  │
  └─ config 阶段 4 → 5（SecretRef + resolver）

SecretRef 消费者（第 3 轮，现行）
  └─ redis.url / object_storage / notification.website_mail_bearer_ref 等
     （本仓 SMTP/`mail.password_ref` 路线已废止，见 mail.md + website-mail.md）

通知编排（第 4 轮）
  └─ notification：in-app / Slack / webhook + website-mail 客户端
     （不依赖本仓 mail 模块）
```

---

## 📋 执行顺序（按优先级与依赖关系）

### 第 0 阶段：独立前置

#### 独立前置 #1：日志脱敏工具 **[优先级：P0 独立]**
- **交付物**：`src/common/redaction.rs` 或 `src/config/redaction.rs`
- **职责**：脱敏 URL、token、secret、vault 信息
- **消费方**：config、vault、notification（含 website-mail client）
- **验收**：可被多个模块导入使用，单元测试全覆盖

#### 独立前置 #2：CLI LoadMode 框架设计 **[优先级：P0 独立，config + vault 协同]**
- **交付物**：共同的 `LoadMode` enum 定义与文档
- **设计方**：config + vault 团队
- **应用方**：config 阶段 2、vault 阶段 D

---

### 第 1 阶段：基础设施加固

#### 1a. refactoring/config.md 阶段 0a：纯结构拆分 **[优先级：P1]**
- **前置**：无
- **并行条件**：可与其他工作并行
- **完成后**：repo 结构就位，路径可以逐步迁移

#### 1b. refactoring/config.md 阶段 0b：错误模型 + 脱敏工具 **[优先级：P0 with 脱敏工具]**
- **前置**：脱敏工具已完成
- **并行条件**：可与 vault A 并行
- **完成后**：redaction 工具就位，config 可向脱敏输出转变

#### 1c. refactoring/vault.md 阶段 A：安全止血 **[优先级：P0]**
- **前置**：脱敏工具已完成
- **并行条件**：可与 config 0b 并行
- **完成后**：root token 不再泄露，fail-closed 判定逻辑就位

---

### 第 2 阶段：消费端路径与 bootstrap 拆分

#### 2a. refactoring/config.md 阶段 1：路径迁移 **[优先级：P1]**
- **前置**：config 0a 完成
- **并行条件**：可独立进行
- **完成后**：所有调用方从 `common::config` 改为 `config::*`

#### 2b. refactoring/vault.md 阶段 B：最小 bootstrap **[优先级：P1，关键约束]**
- **前置**：vault A 完成
- **并行条件**：可与 config 1 并行，但应在 config 3 前完成
- **后置依赖**：config 阶段 3 直接依赖此
- **完成后**：可以不依赖完整 AppContext 进行 vault 操作

#### 2c. refactoring/config.md 阶段 2：CLI LoadMode + config 命令 **[优先级：P1，需要协同]**
- **前置**：CLI LoadMode 框架设计完成、config 1 完成
- **协同**：与 vault D 共用 LoadMode 框架
- **并行条件**：可与 vault C 并行
- **完成后**：`config init/validate/secret ref` 命令可用

#### 2d. refactoring/vault.md 阶段 C：收窄 interface **[优先级：P1]**
- **前置**：vault A 完成
- **并行条件**：可与 config 2 并行
- **完成后**：vault 的对外接口更安全

---

### 第 3 阶段：运维命令与 SecretRef 实现

#### 3a. refactoring/config.md 阶段 3：最小 bootstrap + core_key 加固 **[优先级：P1]**
- **前置**：vault B 完成，config 2 完成
- **并行条件**：可与 vault D 并行
- **完成后**：最小 bootstrap 能力在 config 层实现，fail-closed 一致化

#### 3b. refactoring/vault.md 阶段 D：CLI LoadMode 与运维命令 **[优先级：P1，需要协同]**
- **前置**：CLI LoadMode 框架设计完成、vault B/C 完成
- **协同**：与 config 2 共用 LoadMode 框架
- **并行条件**：可与 config 3 并行
- **完成后**：`config secret ref/set/check` 命令可用

#### 3c. refactoring/config.md 阶段 4：secret set/check 命令 **[优先级：P2]**
- **前置**：config 3、vault D 完成
- **并行条件**：可与 vault E 并行
- **完成后**：运维命令完整链路形成

---

### 第 4 阶段：SecretRef 与现行消费者

#### 4a. refactoring/config.md 阶段 5：SecretRef 基础设施 **[优先级：P2，关键]**
- **前置**：config 4 完成
- **消费者**：`redis.url`、对象存储凭据、`notification.website_mail_bearer_ref` 等（**不再**是本仓 `mail.password_ref`）
- **并行条件**：可与 vault E 并行
- **完成后**：resolver 就位，可迁移凭据的路径清晰

#### 4b. refactoring/vault.md 阶段 E：SecretRef 迁移 **[优先级：P2，与 config 5 协同]**
- **前置**：vault D 完成
- **协同**：与 config 5 一起完成；验证对象为现行 SecretRef 字段（非 SMTP mail）
- **完成后**：vault 侧的 resolver 就位

#### 4c. ~~refactoring/mail.md 阶段 2：password_ref~~ **[已废止]**
- 本仓 SMTP / `[mail]` / `mail.password_ref` 已按 ADR-WA-08 移除。
- 现行契约：[`website-mail.md`](./website-mail.md)；废止页：[`mail.md`](./mail.md)。

---

### 第 5 阶段：通知编排（无本仓 SMTP）

#### 5a. ~~refactoring/mail.md 阶段 3-5~~ **[已废止]**
- 不再扩展本仓 SmtpMailer / provider / outbox。

#### 5b. refactoring/notification.md：in-app / Slack / webhook + website-mail **[优先级：P2-P3]**
- **前置**：config/vault SecretRef（渠道凭据）；website-mail 契约（ADR-WA-08）
- **不依赖**：本仓 mail 模块
- **完成后**：产品邮件走 website；本仓保留非邮件渠道与编排
- **长期收尾**：见 `plan-long.md` PT-09

---

### 第 6 阶段：扩展与优化

#### refactoring/config.md 阶段 6-8：样例配置、Profile、热加载 **[优先级：P3-P4]**
- **前置**：阶段 5 完成

#### refactoring/vault.md 阶段 F-J：消费端加固、审计、权限等 **[优先级：P2-P4]**
- **前置**：阶段 E 完成

---

### 第 7 阶段：集成测试与验证

#### refactoring/integration.md 全景 **[优先级：P1-P2，贯穿全过程]**

集成测试应与各改进计划阶段并行执行。参见 **refactoring/integration.md** 与 **refactoring/test-infra.md**：

- **Phase 1**：Docker Compose 数据面（postgres/redis/…）
- **Phase 2**：配置与数据库 / Vault CLI（`integration_vault`）
- **Phase 3**：会话同栈（`website-next` + `integration_website_auth`）
- **Phase 4**：通知编排（in-app / website-mail client mock；**无**本仓 SmtpMailer→Mailpit 门）
- **Phase 5**：git-cli / 协议矩阵与高级覆盖
- **Phase 6**：CI（`config-validation.yml` 等）

关键验收标准：
- ✅ 现行黑盒 target 与矩阵路径通过（见 `integration.md`）
- ✅ 配置、Vault、会话、通知编排关键路径正常
- ✅ 错误诊断与脱敏功能生效；`MEGA_MAIL__*` / `[mail]` 硬拒
- ✅ CLI 工作流完整可用
- ✅ GitHub Actions CI 集成完成；mailpit 仅 website IT 可选消费

---

### 第 8 阶段：Monorepo 写入序列化与 trunk 直推形态

#### refactoring/trunk-push.md 阶段 1-3：写入路径缺陷修复 **[优先级：P1，独立于其他文档]**
- **前置**：无（不依赖 config / vault / notification 主线）
- **并行条件**：可与上述任何阶段并行
- **完成后**：根树写入具备全序与原子性；已物化路径的历史只增不改；合成 commit 带真实归属

#### refactoring/trunk-push.md 阶段 4-5：形态开关与推送认证 **[优先级：P2-P3]**
- **前置**：阶段 1-3 全部完成；基础认证已于 4.2a 随阶段 4 交付（SecretRef 仍依赖 config 阶段 5）
- **完成后**：`push_policy = "trunk"` 部署形态可用；阶段 5 多 token 运维为 DEFER-TP-05

#### refactoring/trunk-push.md 阶段 6：可选优化 **[优先级：P4]**
- **前置**：需实测压力证据，否则不启动

---

## 🔴 关键约束与必须完成的前置

### Libra 专项执行支线（阶段 0–5）

这是独立的产品重构支线，不要求前述八个阶段全部完成后才开始：

1. `libra.md` 阶段 0–2：契约、可信摄取、任务与修订；P0（本专项内）。
2. 阶段 3：原生主干把关；P0（本专项内），硬依赖 `trunk-push.md` 阶段 1–3。
3. 阶段 4：团队历史、保留／删除及恢复；P1；完整验收 AC-LB-01…13。
4. 阶段 5：可选依赖图／外部 SCM；P2；不阻塞原生闭环。

证据服务启用以前必须有实际执行的 fail-closed 授权（不能处于 Cedar off／shadow），
且隔离 v1 artifacts 旁路。具体相容迁移、阶段验收子集与依赖矩阵以 [libra.md](libra.md) 为准。

### 必须先做（不能推迟）

1. **脱敏工具** — 是 vault A 的**必要条件**，P0 阶段 A 无法开始
2. **CLI LoadMode 框架设计** — config 2 和 vault D 都需要，必须协同
3. **vault B 在 config 3 前完成** — config 3 直接依赖 vault B 的改造结果

### 不能并行的关键路径

```
脱敏工具 → vault A
           ↓
        vault B → config 3
           ↓        ↓
        (vault C/D 可并行)  config 4/5 → 现行 SecretRef 消费者
                                      → notification（website-mail，非本仓 SMTP）
```

### 不能跳过的步骤

- ❌ 不能在 vault A 前启动 vault 的其他工作（都需要脱敏工具）
- ❌ 不能在 config 5 前把生产凭据迁入 SecretRef（需要 resolver）
- ❌ 不能恢复本仓 SMTP/`[mail]` 作为 notification 依赖（ADR-WA-08）
- ❌ 不能分别实施 config 2 和 vault D 的 CLI 改造（必须协同）

---

## 🎯 按优先级排序（所有优先级的任务）

### P0 - 必须先做
1. 脱敏工具（独立前置）
2. CLI LoadMode 框架设计（协同前置）
3. config 阶段 0b + vault 阶段 A
4. libra 专项阶段 0–3（专项内 P0；阶段 3 等待 trunk-push 1–3，不改变其已有全局排序）

### P1 - 高优先级，紧随 P0
1. config 阶段 1/2/3
2. vault 阶段 B/C/D
3. trunk-push 阶段 1/2/3（写入路径缺陷修复，独立于上述主线）
4. libra 阶段 4（团队历史与运维；需完成该专项阶段 3）

### P2 - 中等优先级，第一批功能完整
1. config 阶段 4/5
2. vault 阶段 E
3. notification（website-mail 客户端 + in-app/Slack/webhook；**无本仓 mail 阶段**）
4. trunk-push 阶段 4（`push_policy` 形态开关）
5. libra 阶段 5（可选依赖图／外部 SCM；原生闭环不以其为前置）

### P3 - 后续优化与扩展
1. config 阶段 6
2. notification 长期收尾（PT-09：webhook/slack/多实例等）
3. vault 阶段 F-I
4. trunk-push 阶段 5（无用户系统的推送认证——**基础认证已随 4.2a 进阶段 4**；本行仅余 DEFER-TP-05 运维强化）

### P4 - 长期、可选或低优先级
1. config 阶段 7-8
2. vault 阶段 G/J
3. trunk-push 阶段 6（group commit、NOTIFY 唤醒、物化 TTL + 墓碑回收）

---

## 📖 如何使用这个文档

1. **快速导航**：查看"文档概览"了解每个文档的目标
2. **依赖关系**：查看"文档之间的依赖关系"理解全景
3. **执行计划**：按照"执行顺序"的阶段逐步推进
4. **约束检查**：在每个阶段开始前检查"关键约束"是否满足

---

## 📝 最后一次更新

- **2026-11-17 补登**：在「6. 其他文档」登记此前未入索引的 `trunk-push-writers-audit.md`、`mega-git-fixtures-audit.md`、`web-integration-history(.en).md`、`augmentcode.md`；只补索引，不改各文档内容。
- **日期**：2026-09-06（历史：2026-06-14 起稿；2026-06-19 orbit；2026-06-23 Scope 内交付 v0.1.49；2026-08-01 DOC-01 收口）
- **本次更新**：登记 libra.md（5b、专项执行支线及 P0–P2 排序）、trunk-push 协同与 AC-LB 验收；仅新增重构需求，不宣称实现完成。
- **更新内容**：新增 `trunk-push.md`（Trunk 直推形态与 Monorepo 写入序列化）并登记到文档概览（5a）、执行顺序（第 8 阶段）与优先级排序；该文档的阶段 1-3 属独立于 config/vault 主线的写入路径缺陷修复。历史：2026-08-01 DOC-01 收口——`mail.md` 标废止；执行顺序/依赖图去掉本仓 SMTP/`password_ref` 主线，改为 website-mail + 现行 SecretRef 消费者；integration 验收对齐 `test-infra.md`（mailpit = website IT）。
- **涵盖文档**：refactoring/config.md、refactoring/vault.md、refactoring/mail.md（废止）、refactoring/website-mail.md、refactoring/website-auth.md、refactoring/notification.md、refactoring/orbit.md、refactoring/integration.md、refactoring/test-infra.md、refactoring/contract.md、refactoring/trunk-push.md、refactoring/libra.md
