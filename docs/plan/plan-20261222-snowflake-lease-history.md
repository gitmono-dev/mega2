# Snowflake 租约历史与看门狗控制连接修复

## 标题

2026-12-22 修复两项 Linux 质量门失败。

## 文档职责

按 G-13 登记两项独立缺陷及一次修复聚合发布并明确与既有 Kubernetes 计划的依赖。本计划维护方为本会话发布者 Codex。

## 事实基线

2026-12-22 07:19:12 UTC 核验授权。用户对“是否批准独立修复并通过双门发布 `0.45.14`，随后完成 KRD-18？”答复“批准”。按[模板 v2.6](plan-template.md)执行，ER-01..13、GC-01..12、G-01..13 全部继承。当前执行状态在[总表](plan-status.md)。唯一发布者为本会话 Codex。

[原计划](plan-20261212-kubernetes-readiness.md)的 KRD-17 和配对 KUI-13 已完成 v0.45.13。原发布 SHA 为 mega2 `4ca858978e395f8a7481cb5bf76f0b6c5dfc14cd` 和 MegaUI `983d89a16f82d9cf5ac217f6e5869e9922718c1c`，标签、Release、R77 和两仓历史验收证据保持不变。KUI-14 已收口，KRD-18 暂停。本修复在原 G-12 发布组外独立发布。

## 与其它计划的关系

发布后上游 main 加入 `81311ef7f48ba2c44f224bfd05b808f86f4cb670`（pack 和依赖）、`754f3cdcd6b5c7372925c2f149329a58d9819564`（MST/2 租约授权迁移等）和 `bbfb9b859d837a17be7de6cca6683e7de9873d20`（部署路径与依赖）。三笔直接相继，未改三份原计划文档，包和锁定版本仍为 0.45.13。其间两次依赖变更穿插原窗口，保留上游内容，禁止重写。未将这些改动归为本计划或原发布。

[上游质量门 50870449700/1](https://github.com/gitmono-dev/mega2/actions/runs/50870449700/job/157015945137) 执行 4293 项，4291 通过、2 失败，另有 3 项忽略。清单与迁移只差租约授权表。看门狗的测试子进程用默认连接注入租约丢失，500 ms 的驱动响应上限与本仓 AOF always 私有实例的 4 s 响应配置不一致。两次控制实验均复现该代码路径的超时。Linux 当次延迟来源没有独立跟踪，不能据此归因 runner 或磁盘。须以原 Linux 严格门复验。

## 评审结论与修订记录

本次各轮次、处置及实际结果统一登记于 Review log、修订历史与实施证据汇总。

## 已决议设计决策

复用现有业务表判断及错误，表清单由代码持有，不复制为配置。不改变新表的迁移、种子集合或列定义。

## 全局工程约束

继承现行模板 GC-01..12。仅在真实隔离数据库验证，失败保守拒绝。禁止削弱断言、放宽产品及看门狗验收时限或记录敏感信息。

## 执行检查必备需求（强制）

继承现行模板 ER-01..13。先查签名配置、干净基线与并行窗口，脚本使用 Libra。修复与发布证据按实际先后登记，不得预填。受影响的业务实现只有 Redis 模块。其余 HTTP、迁移和配置无本卡变更。

## 实施顺序

`DEP-FIX-01 -> FIX-KRD-01`，`DEP-FIX-02 -> FIX-KRD-01`，`FIX-KRD-01 -> FIX-KRD-02 -> FIX-KRD-03 -> DEP-FIX-03`，`FIX-KRD-01 -> FIX-KRD-03`。

### 依赖登记表

| ID | direction | 类型 | 对象 | Owner | 产物与准入 | 超时与失败策略 |
|---|---|---|---|---|---|---|
| DEP-FIX-01 | incoming | 上游 | mega2 main | Codex | bbfb9b85 直接承接上述三笔提交，0.45.13 已发布 | 变更则重核，分叉即停 |
| DEP-FIX-02 | incoming | 配对 | gitmono-dev/megaui main | Codex | 签名提交 `10fcde2bd82e54f432dd018dd5f3c056cdaf91ea`，ci.yml 50929303197/1 成功 | 标签前重查，变化即停 |
| DEP-FIX-03 | outgoing | 解除阻塞 | KRD-18 | Codex | 0.45.14 双仓发布、D 及摘要通过 | 未齐不移交 |

### 发布分组与并发窗口

| ID | 成员 | 唯一发布点 | 窗口规则 | 失败回滚顺序 | 理由 |
|---|---|---|---|---|---|
| REL-01 | FIX-KRD-01、FIX-KRD-02，无 no-release 承载卡 | FIX-KRD-03 | Codex 单一发布者，成员只做精确签名本地提交，发布点前禁止 bump、任何分支或标签推送、创建标签、Release、版本镜像或插入其它切片 | 推送前按 03、02、01 逆序恢复，保留用户改动，推送后仅按 ER-10 前滚 | 以下两项真实阻断，同一未发布修复树，G-13 专用 |

2026-12-22 07:44:46 UTC 收到用户指令“目前 mega2 的两个 ci 失败需要修复，修复后才能继续发布”。本组在 v0.45.13 之外，独立于其 G-12，不以本指令代替 G-13 准入。共同来源是上述已推 main bbfb9b85，对应的两项修复均未提交、未推送、未发布。切换时未发布索引树 `baf8fb0651f938334696dd0ca1bf7fe86665a7eb` 仅含 01 的两份 Rust 和三份计划文档，未改版本。严格失败记录来自相同原始提交，绝不把修复树称为原失败树。

- FIX-KRD-01。上引 job 在 2026-12-21 19:20:57 UTC 记录 `FAIL [176.776s] k8s_readiness_snowflake_confirm_empty`，`snowflake_worker.rs:1776:9`。迁移多出 mst2_lease_authorization，未发布副本仅加历史用例时错误返回成功。补齐生产清单。
- FIX-KRD-02。同一 job 在 2026-12-21 19:19:59 UTC 记录 `FAIL [118.469s] k8s_readiness_lease_watchdog_exit`，`snowflake_worker.rs:2426:22` 的 `called Result::unwrap() on an Err value: timed out`，外层 2491:13。未发布隔离对照用相同 redis 1.7.0、Redis 8.10.1 和 SET XX KEEPTTL，CLIENT PAUSE 780 WRITE 后默认连接在 501、503 ms 超时但写入均生效，现有项目配置分别 865、800 ms 成功。只修测试控制连接响应配置。须在继承 01 的未发布树另行验证原连接失败、新连接通过。

切换后先由相互隔离的 Claude 和 Codex 显式裁决 G-13，双 PASS 后重验已有编辑，不追认旧门。G-10 采用方式一，三卡各自维护记账文件，串行执行。每项各自通过 A/B、fmt、clippy、ER-05 后按 ER-07 核对签名、DCO、父链和写集。唯一发布点取得 ER-05 PASS 后才执行完整 C/D，含所有成员，唯一标签 Docker D 必须实际成功，禁延期。此前不标完成。若代码根因未证实、仅环境负载、成员或来源失格、超过三项、需新功能、协议或迁移、兼容性或依赖超界、最终 C/D 失败，阻断整组，按 ER-03 重审或退回 G-07，保留 ER-09/10 预算。KRD-17 已结束，先完成 REL-01，再恢复 KRD-18。沿用 DEP-KRD-04 的排他窗口，其他计划不得穿插。版本只在 mega2 根包增加一次，MegaUI 无独立版本面，无需修改私有 package.json。签名前复核上游快照、配对签名及 CI。以新修复提交替代失败基线进入发布门。两仓当前 main 最新 push 质量门均成功且两仓均无相同 tag 后，分别本地创建标注标签、校验指向，串行推送并复验解引用。标签触发的两仓 docker.yml 在 Release 前只做安全预检，核实 release-gate 及构建、镜像无失败，不以预检关闭 D。按评审过的手写说明发布两仓 GitHub Release（C⑧）。其后重新查询两个仓库的精确运行，正式验收并登记实际 D，核实 release-gate 及全部应跑 job 成功、四份镜像摘要与双架构，完成后才移交。分支部署工作流按实际触发结果核验。任一门未闭合禁止宣告完成。远端推进即停下重评，禁止强推、移动标签、盲目重试发布。

## 任务卡

### 任务卡粒度审计表

| 任务 | type | axis | recovery | complete | self-contained | AC | VER | landing / prod-files | scope | deps | writeset | release | split-from | exception |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| FIX-KRD-01 | implementation | 租约授权历史阻止空库确认 | forward-only | yes | yes | 6/8 | 6/8 | 1/1 | S | DEP-FIX-01,DEP-FIX-02 | 序列化于 DEP-FIX-01、02 后 | repair aggregate child of REL-01 | N/A | N/A |
| FIX-KRD-02 | implementation | 看门狗注入写入的响应预算 | forward-only | yes | yes | 5/8 | 3/8 | 0/0 | S | FIX-KRD-01 | 序列化于 FIX-KRD-01 | repair aggregate child of REL-01 | N/A | N/A |
| FIX-KRD-03 | release | 双仓聚合版本发布 | immutable-release | yes | yes | 10/12 | 10/12 | 0/0 | S | FIX-KRD-01,FIX-KRD-02 | 序列化于 FIX-KRD-02 | repair aggregate release point of REL-01 | N/A | N/A |

### Task FIX-KRD-01: 识别只有 MST/2 租约授权记录的业务库

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `locally-accepted`

**Description:** 将 mst2_lease_authorization 计入 BUSINESS_TABLES，并用真实迁移库和私有 Redis 验证拒绝确认且无绑定副作用。

**Out of scope:** 不调整迁移、命令、租约判定、Redis 超时、保留例外或配对 UI。

**Current evidence:**

| 事实 | 位置 |
|---|---|
| 新表根据存储路由回填，无固定种子 | `src/jupiter/migration/m20261222_000100_mst2_lease_authorization.rs:13` |
| 清单漏表，逐表 EXISTS 影响注册决策 | `src/jupiter/redis/mod.rs:164`、`src/jupiter/redis/snowflake_worker.rs:353` |
| 隔离副本只加测试时确认错误返回成功 | `src/jupiter/redis/snowflake_worker.rs:1734`，退出 101 |

**Acceptance criteria:**

- [x] 仅有授权记录时返回既有 history-bound 错误。
- [x] 拒绝时不创建 HWM。
- [x] 拒绝时不创建该数据库的 Redis marker。
- [x] 拒绝时不创建该数据库的 Redis binding。
- [x] 业务表与既有例外合计覆盖实际迁移表集。
- [x] 全空迁移库仍可确认。

**Verification:**

在仓库根目录使用 .env.test 和匹配的隔离 PostgreSQL 18.7（含 pg_trgm）运行。Docker 须能启动私有 Redis 8.10.1，逐例检查清场。第一项为新增测试 (new)。

- [x] `source .env.test && cargo test -p mega2 --lib jupiter::redis::snowflake_worker::tests::k8s_readiness_snowflake_confirm_lease_authorization_history -- --exact`
- [x] `source .env.test && cargo test -p mega2 --lib jupiter::redis::snowflake_worker::tests::k8s_readiness_snowflake_confirm_empty -- --exact`
- [x] `source .env.test && cargo test -p mega2 --lib jupiter::redis::snowflake_worker::tests::k8s_readiness_snowflake_confirm_history -- --exact`
- [x] `source .env.test && cargo test -p mega2 --lib jupiter::redis::snowflake_worker::tests::k8s_readiness_snowflake_confirm_unchanged -- --exact`
- [x] `source .env.test && cargo test -p mega2 --lib jupiter::redis::snowflake_worker::tests::k8s_readiness_snowflake_confirm_query_error -- --exact`
- [x] `source .env.test && cargo test -p mega2 --lib jupiter::redis::snowflake_worker::tests::k8s_readiness_lease_watchdog_exit -- --exact`

**Dependencies:** `DEP-FIX-01,DEP-FIX-02`

**Deliverables:** 业务表清单和独立回归测试。

**Implementation write set:** `src/jupiter/redis/mod.rs`、`src/jupiter/redis/snowflake_worker.rs`（仅 tests）、`docs/plan/plan-20261222-snowflake-lease-history.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`。

**Release write set:** `N/A`

**Files likely touched:** 实现 5 文件。

**Docs and compatibility impact:** `N/A`。沿用已有的“有业务历史不得按空库确认”规则、错误和离线步骤，不改变 schema、配置、API 或命令。三个计划文件记录状态。

**Rollback mode:** `forward-only`

**Migration and rollback:** 沿用上游迁移，先迁移再确认。未提交可撤销本卡差异，已推送只能前滚。

**Security and privacy:** 确认期间停写，缺表或读取失败保守拒绝。私有测试资源逐轮清理，日志不含凭证。

**Performance budget:** 单次离线确认只在既有查询增加一项 EXISTS，原查询及总时限不变，签发热路径无额外请求。

**Estimated scope:** `S`

**Version increment:** `N/A`

**Release boundary:** `repair aggregate child of REL-01`

**C/D coverage from:** `FIX-KRD-03`

**Granularity:** `type=implementation; axis=租约授权历史阻止空库确认; recovery=forward-only; complete=yes; self-contained=yes; AC=6/8; VER=6/8; landing=1; prod-files=1; scope=S; deps=DEP-FIX-01,DEP-FIX-02; writeset=序列化于 DEP-FIX-01、02 后; release=repair aggregate child of REL-01; split-from=N/A; exception=N/A`

### Task FIX-KRD-02: 使测试控制写入使用私有 Redis 的响应预算

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `locally-accepted`

**Description:** 测试辅助方法显式配置既有 IO_TIMEOUT 响应预算，保持默认建连行为。原 lost 用例与新增独立对照共用此方法。

**Out of scope:** 不修改 CI、产品协议、生产时限、退出条件或忽略规则。

**Current evidence:** bbfb9b85 作业 157015945137 的 SET 超时，780 ms 写暂停对照中默认连接两次超时而项目配置两次成功。见 REL-01 的 `src/jupiter/redis/snowflake_worker.rs:2426` 失败，原 `src/jupiter/redis/snowflake_worker.rs:2399` 子进程建立的默认连接与同文件 Session::connect 和 PrivateRedis::connection 的响应配置不同。

**Acceptance criteria:**

- [x] 默认响应配置对照重现超时。
- [x] 780 ms 写暂停后控制连接取得成功响应。
- [x] 替换值实际可读。
- [x] 替换后原过期时间保留。
- [x] lost 注入后子进程按原约定退出码 1 退出。

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib jupiter::redis::snowflake_worker::tests::k8s_readiness_watchdog_control_write -- --exact`（新增，先只加测试保留默认连接，要求失败且原因是 SET 响应超时）
- [x] `source .env.test && cargo test -p mega2 --lib jupiter::redis::snowflake_worker::tests::k8s_readiness_watchdog_control_write -- --exact`（改用项目响应预算后成功）
- [x] `source .env.test && cargo test -p mega2 --lib jupiter::redis::snowflake_worker::tests::k8s_readiness_lease_watchdog_exit -- --exact`

**Dependencies:** `FIX-KRD-01`

**Deliverables:** 控制连接辅助方法及延迟回归。

**Implementation write set:** `src/jupiter/redis/snowflake_worker.rs`（仅 tests）、`docs/plan/plan-20261222-snowflake-lease-history.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`。

**Release write set:** `N/A`

**Files likely touched:** 上述 4 文件。

**Docs and compatibility impact:** `N/A`。本卡无公开接口或用户操作变化，三份计划文档同步。

**Rollback mode:** `forward-only`

**Migration and rollback:** 本卡无迁移。按 REL-01 窗口执行。

**Security and privacy:** 仅操作隔离实例，证据脱敏，测试后立即清理。

**Performance budget:** 不增加产品热路径开销。沿用原有看门狗时限。

**Estimated scope:** `S`

**Version increment:** `N/A`

**Release boundary:** `repair aggregate child of REL-01`

**C/D coverage from:** `FIX-KRD-03`

**Granularity:** `type=implementation; axis=看门狗注入写入的响应预算; recovery=forward-only; complete=yes; self-contained=yes; AC=5/8; VER=3/8; landing=0; prod-files=0; scope=S; deps=FIX-KRD-01; writeset=序列化于 FIX-KRD-01; release=repair aggregate child of REL-01; split-from=N/A; exception=N/A`

### Task FIX-KRD-03: 核验两个受审成员并发布 0.45.14

**Task type:** `release`

**Lifecycle / Acceptance:** `pending` / `空`

**Description:** 在 ER-05 前核对未发布链、兼容性、双仓门禁及说明，审查后独占版本与发布操作。

**Out of scope:** 不修改 CI、产品协议、生产时限、退出条件或忽略规则。

**Current evidence:** 版本面位于 Cargo.toml:3，双仓 .github/workflows/docker.yml:19 的 release-gate 是前置门。上游及配对基线见 DEP-FIX-01、02，前序版本为 v0.45.13。

**Acceptance criteria:**

- [ ] 成员 01 签名头存在。
- [ ] 成员 01 DCO 合格。
- [ ] 成员 01 父提交正确。
- [ ] 成员 02 签名头存在。
- [ ] 成员 02 DCO 合格。
- [ ] 成员 02 父提交正确。
- [ ] 成员 01 不改变版本文件。
- [ ] 成员 02 不改变版本文件。
- [ ] mega2 差异符合 patch 范围。
- [ ] MegaUI 差异符合 patch 范围。

**Verification:**

- [ ] `libra cat-file -p HEAD^` 核实 01 签名头。
- [ ] 同一原始对象核实 01 签署行。
- [ ] 同一原始对象核实 01 唯一父提交为 bbfb9b85。
- [ ] `libra cat-file -p HEAD` 核实 02 签名头。
- [ ] 同一原始对象核实 02 签署行。
- [ ] 同一原始对象核实 02 唯一父提交为成员 01。
- [ ] `libra diff --exit-code bbfb9b859d837a17be7de6cca6683e7de9873d20 HEAD^ -- Cargo.toml Cargo.lock`
- [ ] `libra diff --exit-code HEAD^ HEAD -- Cargo.toml Cargo.lock`
- [ ] mega2 根目录运行 `libra diff v0.45.13 HEAD` 逐文件审计实际接口、配置、依赖与迁移差异，过大文件按两端对象比对，须满足兼容与文档收口章节的 patch 条件。
- [ ] MegaUI 根目录运行 `libra diff v0.45.13 HEAD` 逐文件审计实际接口、配置、依赖与迁移差异，过大文件按两端对象比对，须满足兼容与文档收口章节的 patch 条件。

**Dependencies:** `FIX-KRD-01,FIX-KRD-02`

**Deliverables:** 双仓同名标注标签、人工 Release 与实际门禁证明。

**Implementation write set:** `docs/plan/plan-20261222-snowflake-lease-history.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`。

**Release write set:** `Cargo.toml`、`Cargo.lock`

**Files likely touched:** 上述 5 文件。

**Docs and compatibility impact:** `N/A`。本卡本身不改变接口或用户操作，三份计划文档同步。对照“兼容与文档收口”逐仓编写发布说明，覆盖上游变更。

**Rollback mode:** `immutable-release`

**Migration and rollback:** 本卡无新增迁移。按 REL-01 窗口执行。两仓仅支持同版配对，迁移前可取消升级并保持旧版配对。迁移后不直接降级或清空历史，停写并保全数据，按既有恢复程序核验授权、安全水位与备份，以新版本前滚。

**Security and privacy:** 仅操作隔离实例，证据脱敏，测试后立即清理。

**Performance budget:** 不增加产品热路径开销。沿用原有看门狗时限。

**Estimated scope:** `S`

**Version increment:** `patch`

**Release boundary:** `repair aggregate release point of REL-01`

**C/D coverage from:** `self`

**Granularity:** `type=release; axis=双仓聚合版本发布; recovery=immutable-release; complete=yes; self-contained=yes; AC=10/12; VER=10/12; landing=0; prod-files=0; scope=S; deps=FIX-KRD-01,FIX-KRD-02; writeset=序列化于 FIX-KRD-02; release=repair aggregate release point of REL-01; split-from=N/A; exception=N/A`

## 测试矩阵

01 的 AC1–4 由 VER1 覆盖，AC5–6 由 VER2 覆盖。VER3–5 核对既有业务、拒绝无变化与查询错误。VER6 核对独立看门狗。02 的 VER1 仅在预期故障处失败才通过，VER2 核验 AC2–4，VER3 核验 AC5。VER3 原有六分支均实际跑且整项必须成功，其他五分支属于保留的既有回归，与本卡注入写入无关。03 在第二笔提交后执行自身 VER1–10。ER-05 通过后执行版本递增，在冻结树跑 nightly 格式、全目标全特性 Clippy、带 .env.test 的全量测试及两项零警告构建。主分支及标签门必须实际成功，禁止以隔离实验替代。

## 原计划终止链衔接

KRD-18 仅三文档。此次经用户批准的独立前滚使原发布 SHA 的 Cargo 两文件零差异判据只能用于原收口树。ER-08、实施顺序、卡片说明、AC7 与 VER1 的同一判据按本段一次性补充，不改原文、历史或冻结投影。保留原树退出 0，在新树实跑登记原命令非零及差异，排除工具错误。严格核对旧发布点到冻结父提交的差异仅来自上述三笔上游与本次实签修复。父提交必须为双仓 v0.45.14 中已验收的 mega2 SHA。其 Cargo 两文件与收口工作树、索引、实签提交须逐字相同，包及锁定版本均为 0.45.14，原发布点到收口提交的版本差异须与到冻结父完全一致。原 77 张前序卡、验证脚本和历史报告仍绑定 v0.45.13。新树其余五项与补充检查分别记账，原 VER1 不冒记成功。重跑 ER-05、五门、两种 OpenAPI、链接和 ER-11，签名前复核 M58-02 及两次发布。上游再变、签后竞态或门禁失败即停下重评，不覆盖已签提交。收口提交保持自身待远端状态，至迟下一工作日观察其精确 SHA 的实际 D，成功后才在例行维护补记，闭合剩余勾选项及窗口。

## KRD-18 规范性补充（本次执行优先）

本节与总表是[原计划](plan-20261212-kubernetes-readiness.md) KRD-18 的现行修订。保留 R77 冻结任务头、复审历史、审计行与勾选项作为当时快照。旧 AC7 和 VER1 的勾选仅指原树。其余字段与逐项编号不变。KRD-18 当前 `blocked`，本次登记后仅在下方依赖关闭时回到 `in-progress`。原发布点不能重写。

| ID | direction | 类型 | 对象 | Owner | 产物与准入 | 超时与失败策略 |
|---|---|---|---|---|---|---|
| DEP-KRD-FIX | incoming | 前滚修复 | 本计划 FIX-KRD-03 的 DEP-FIX-03 | Codex | 两仓 0.45.14 精确主干门、签名、标注标签、人工 Release、Docker 和镜像全部实证 | 未齐保持 blocked |

有效顺序 `KRD-17 -> FIX-KRD-01 -> FIX-KRD-02 -> FIX-KRD-03 -> DEP-KRD-FIX -> KRD-18`。KRD-18 的 Dependencies 为 `KRD-17,DEP-KRD-FIX`，只写原计划、README 和 plan-status 三份文档。与修复的索引、总表及发布窗口均串行，版本写集 N/A。收口表 PASS 仅列真实通过项。原 VER1 在新树的返回码单列。下方现行审计行和摘要替代冻结行的执行口径，优先于历史计数。

| 任务 | type | axis | recovery | complete | self-contained | AC | VER | landing / prod-files | scope | deps | writeset | release | split-from | exception |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| KRD-18 | release | 组外终态仅证据与索引收口提交 | 文档前滚（forward-only） | yes | yes | 12/12 | 12/12 | 0/0 | S | KRD-17,DEP-KRD-FIX | 序列化于 FIX-KRD-03 | independent | N/A | N/A |

**现行 Granularity:** `type=release; axis=组外终态仅证据与索引收口提交; recovery=文档前滚（forward-only）; complete=yes; self-contained=yes; AC=12/12; VER=12/12; landing=0; prod-files=0; scope=S; deps=KRD-17,DEP-KRD-FIX; writeset=序列化于 FIX-KRD-03; release=independent; split-from=N/A; exception=N/A`

原 AC1–6、8–9 共八项保留。AC7 以四项替代，共十二项。

- [ ] A7a 原收口树的两个版本文件与 0.45.13 相同。
- [ ] A7b 版本差异只来自冻结链的三笔上游和唯一聚合发布点。
- [ ] A7c 冻结父提交等于已验收的 mega2 v0.45.14 标签目标。
- [ ] A7d 新收口对父提交两文件零修改。

原 VER2–6 五项保留。原 VER1 以七项替代，共十二项。命令在 mega2 根目录执行，Python 3.11 以上，不带优化参数。暂存后一次，签名后推送前再以 `KRD_SIGNED=1` 执行。各 V 门须输出 PASS 且进程退出 0，任一项失败均停止。V1b 专门判定预期差异，原命令返回 1 绝不登记为退出 0。

- [ ] V1a 旧版本文件的树对象相等。
- [ ] V1b 新树重放旧命令，必须以 1 报告已知差异。
- [ ] V1c 直接父链精确匹配，拒绝额外父提交。
- [ ] V1d 冻结父 SHA 等于已验证标签目标。
- [ ] V1e 唯一产品包与锁文件均为 0.45.14。
- [ ] V1f 相对冻结父的版本文件全字节、模式和未暂存差异检查为零。
- [ ] V1g 旧发布点到收口的版本文件差异逐字等同到冻结父的差异。

```bash
python3 - <<'PY'
import difflib, os, subprocess as sp, tomllib
from pathlib import Path
def lib(*args):
    return sp.check_output(['libra','--no-pager',*args])
def rev(ref):
    return lib('rev-parse','--verify',ref).decode().strip()
def passed(key, ok):
    if not ok:
        raise SystemExit(key+' failed')
    print(key,'PASS')
old='4ca858978e395f8a7481cb5bf76f0b6c5dfc14cd'
original='5fcfa749e770d1988a4d6ba922c5e5904882395f'
files=['Cargo.toml','Cargo.lock']
signed=os.getenv('KRD_SIGNED')=='1'
parent=rev('HEAD^' if signed else 'HEAD')
def tree(ref):
    return lib('ls-tree',ref,*files)
passed('V1a',len(tree(old).splitlines())==2 and tree(original)==tree(old))
res=sp.run(['libra','diff','--no-pager','--exit-code',old,'--',*files],capture_output=True)
print('original VER1 on new tree exit',res.returncode)
passed('V1b',res.returncode==1 and all(b'auto-upgrade recovery could not complete this time' in line and b'.libra-upgrade.lock' in line and b'Operation not permitted' in line for line in res.stderr.splitlines()) and all(f.encode() in res.stdout for f in files))
chain=[old,'81311ef7f48ba2c44f224bfd05b808f86f4cb670','754f3cdcd6b5c7372925c2f149329a58d9819564','bbfb9b859d837a17be7de6cca6683e7de9873d20']
members=[rev(parent+'^^'),rev(parent+'^')]
for member in members:
    raw=lib('cat-file','-p',member)
    if tree(member)!=tree(chain[-1]) or b'\ngpgsig ' not in raw or b'\nSigned-off-by: ' not in raw:
        raise SystemExit('V1c member failed')
chain.extend(members+[parent])
if signed:
    chain.append(rev('HEAD'))
passed('V1c',all(lib('log','-1','--format=%P',b).decode().strip()==a for a,b in zip(chain,chain[1:])))
passed('V1d',parent==rev('refs/tags/v0.45.14^{commit}'))
def data(ref):
    return [lib('show',ref+':'+f) for f in files]
base=data(parent)
package,locked=[tomllib.loads(s.decode())['package'] for s in base]
passed('V1e',package['name']=='mega2' and package['version']=='0.45.14' and [p['version'] for p in locked if p['name']=='mega2']==['0.45.14'])
current=[Path(f).read_bytes() for f in files]
passed('V1f',base==data('')==current==data('HEAD') and tree(parent)==tree('HEAD')==tree(lib('write-tree').decode().strip()) and lib('diff','--exit-code',parent,'--',*files)==b'')
def delta(to):
    return [list(difflib.diff_bytes(difflib.unified_diff,a.splitlines(True),b.splitlines(True))) for a,b in zip(data(old),to)]
passed('V1g',all(delta(base)) and delta(current)==delta(base))
PY
```

## 追溯表

| 行为 | 判据 | 验证 |
|---|---|---|
| 业务历史拒绝与 Redis 零副作用 | AC1–4 | VER1、VER3–5 |
| 迁移清单完整且空库可登记 | AC5–6 | VER2 |
| 未变更的租约退出合同 | ER-04 | VER6 及 Linux 原生测试 |
| 02 控制连接超时、成功写入、保留期限及退出合同 | AC1–5 | VER1、VER2、VER3 |
| 03 两笔签署、两次版本不变及兼容审计 | AC1–10 | VER1–10 |

## 里程碑验收与回滚

承载卡完成 A/B 和 ER-05 后方可进入 C。实签、两仓最新质量门、标注标签和 D 是依次生效的检查点。推送前可撤销本卡本地修改。任何已发布内容只前滚。发布证明先随 KRD-18 在原计划和总表登记，修复卡自身 D 全绿后由总表先记 done / complete。KRD-18 自身 D 成功后，例行维护统一补录 SHA 和终态，中间不得另插提交。

## 风险登记

02 的 VER1、VER2 分别记录未发布树 ID，退出 101（SET 响应超时）与退出 0，不能混用。若 01 VER6 命中同一 SET 超时，阻断 01 并按 ER-03 重审顺序，不跳过或冒记。G-13 任何失效依 REL-01 退出。看门狗注入写入在上游 Linux 出现一次超时。保持原构建、断言与时间限制，按真实门裁决。ER-10 确定性错误不重试，暂态有界指数退避最多五次且累计不超三十分钟。远端推进按 ER-09 停下重核。确认期间不得并行签发或写库。

## 性能与容量摘要

仅离线确认查询新增一项短路判断，查询次数不变。容量及热路径预算不变。

## 兼容与文档收口

对照 v0.45.13 到本次候选。现有 snapshot 租约头继续使用，授权重查修正越权读取风险，轮换凭据须同步调整授权 epoch。新增配置具有默认值，现有路由租约按初始 epoch 回填，无删除表列或公开路由。先停写、备份和迁移，再核准访问设置并重启各副本。认证收紧可能拒绝以前被误允许的访问，应预审 ACL。MegaUI 的会话读取沿用既有响应结构，服务端查询依赖 Mega2 可用。两仓均无本次必须提高至 minor 或 major 的破坏性协议或 schema 变更，采用 patch。上游配置、依赖、迁移、会话与访问行为写入双仓发布说明。

## 非目标与延后项

不变更上游已经合入的迁移、测试平台或其他产品功能。没有 D 豁免。

## Review log

首轮 Claude PASS（P2=6），Codex FAIL（P1=2，P2=1）。执行负责人据此补充原卡有效依赖与状态、粒度审计、实际命令及前置。

Codex 接受并落实 Claude 六项 P2。上游前两笔具备签名头和 DCO，bbfb9b85 有 DCO 但缺少 gpgsig，保留上游历史，不把该提交列入本卡实签。最初的评审命令在库根遗留的空文件已核明为本次运行所生，移至仓外，再验工作树干净。总表同步 KRD-18 blocked，回填时点见完成判据。原 AC7、VER1 勾选仅对应已封存树，收口表的 PASS 只列新树实过项，非零证据另记。两仓说明按各自旧标签到最终树完整差异评审，包含上游配置、迁移、鉴权和依赖。

D 门按实际触发登记。mega2 修复提交 push main 命中 repository-gates.yml 的 Linux repository gates 和 mono-engine-deploy.yml 的 build-and-push（src/** 与两份 Cargo 文件）。文档收口只命中前者。MegaUI push main 的 ci.yml / quality 在签名前与标签前复核。两仓 push refs/tags/v0.45.14 命中 docker.yml，release-gate 先通过，build 矩阵及 docker 清单合并全部通过。各门必须与当次准确 SHA、run、attempt、job 和 success 一致。


第二轮 Claude PASS（P2=5），Codex FAIL（P1=1，P2=2）。Codex 负责关闭。A7a 只保留旧版本文件一致性，A7c 仅判断冻结父等于已验收标签目标，包和锁文件版本另由 V1e 执行，全部旧门与七项补充验证均保留。修订依赖、交付时点、兼容分析与 Redis 键说明，补齐模板章节。V1b 仅识别只读评审环境实测的升级锁告警，其他诊断仍阻断，不能吞掉工具错误。

2026-12-22 07:37:30 UTC，计划双审输入 SHA-256 `1533c250a52b73a6205b0c20fd694a150ae20f278855083805609c20ff4dd373`。claude PASS (P0=0, P1=0, P2=3)，报告 SHA-256 `72bddf15ce22dc0c20ce8df5209ecc66ba275b02ee19b0235dee0c944e7683a3`。codex PASS (P0=0, P1=0, P2=2)，报告 SHA-256 `613e2bfba9698836e83dcb3a2233a4d679401da32e59ff79c61362094bc2d39f`。

Codex 负责落实第三轮 Claude 三项及 Codex 两项 P2。ER-08 另对照 bbfb9b85 核实冻结修复提交在两个 Cargo 文件中只递增 mega2 版本，签名前后逐字节复核。原单卡口径（由下方切换记录替代）下 FIX-KRD-01 在自身发布提交中保留提交前 locally-accepted 快照，推送后过渡 remote-pending，仅在自身 C/D 实际全绿后转 done / complete。KRD-18 以总表作为过渡期间的状态依据，在原计划修订历史反向链接本计划和 DEP-KRD-FIX，例行维护回填修复计划。KRD-18 的提交 SHA、已有 run ID、UTC 观察时间和实际状态至迟下一工作日登记，若仍在排队或运行继续 remote-pending。修复已通过与补记的时间分别记录。

2026-12-22 07:55:23 UTC，G-13 适用性双审。输入及报告 SHA-256，输入 `87047e185d195a5459ded37e28e7d01dccd7388507135a2ed20e0ce0668d1d70`。claude PASS (P0=0, P1=0, P2=5)，报告 `11b4b082fa0f9c6ca2aa3aa7282e97ae3173e49a01cf0aa73eb7922da5d73902`。codex PASS (P0=0, P1=0, P2=1)，报告 `4388535c895edb809cc70ead08f68f72e9caf51116578bb22e1bf3a42c91903f`。

第四轮 Claude PASS（P2=4），Codex FAIL（P1=1、P2=2），均认可 G-13 准入。Codex 已按独立谓词重算 03 的十项验收和十项验证，02 的新行为只涉及 lost 注入，另五条原有路径与 lost 一并完整运行，补齐追溯、切换、失败处置和对照记录规则。

第五轮 Claude 的四项 P2 由 Codex 接受并落实。03 使用 immutable-release，保留历史审查记录，评审输入对历史意见作隔离。补充 02 卡内证据，源 bbfb9b85，作业 157015945137 记录 SET 超时，780 ms 暂停写入的两组对照见 REL-01。03 对照“兼容与文档收口”逐仓编写发布说明，采用两仓同版兼容窗口，不混用两个版本。迁移前可取消升级，保持旧版本配对。迁移后不直接降级或清空历史，停写并保全数据，按既有恢复程序核验授权、安全水位与备份，发布修订版本前滚。

第五轮 Claude PASS（P2=4），Codex FAIL（P1=1，P2=1），均确认 G-13 适用。按 Codex 意见明确仅在 C⑧ 后登记 D，C⑧ 之前只进行安全预检。补全版本和部署工作流行号，双仓均审查实际内容。

第六轮 Claude 五项、Codex 一项 P2 由 Codex 接受并执行。01 的 VER6 若触发同一超时即阻断并按风险登记重审。03 将以 libra log -1 --pretty=raw、libra cat-file -p 和 Signed-off-by trailer 核对同一实签对象，签名前查配置。02 保留原外层总时限并核对余量，使用 PEXPIRETIME 比较替换前后绝对过期时间。03 的 N/A 仅适用于仓内用户指南，另交付 mega2 和 MegaUI 两份包含上游兼容影响的 v0.45.14 发布说明。Review log 与实施证据汇总均在本计划，评审输入隐去历史意见。

## 实施证据汇总

2026-12-22 08:07:51 UTC，FIX-KRD-01 在索引树 ac92419a2be4ef1664de98a6b4e926ff92da75e6 复核仅有租约授权历史时拒绝确认、拒绝无副作用、完整清单与空库正常路径，含看门狗的六项 VER 逐一执行，均为一项通过、零失败、零忽略。仅加回归的隔离副本退出 101。fmt 与全目标全特性 Clippy 通过。清理 5 个容器、3 个卷及 1 个网络。原单卡六项结果未替代本次重验。

2026-12-22 08:09:36 UTC，FIX-KRD-01 ER-05 实现双审。输入及报告 SHA-256，输入 `1c3903d76ef244a25cf301ddf868fe5ed3ec692660b9962dde218e9f74a97dfc`。claude PASS (P0=0, P1=0, P2=3)，报告 `7b9de2e121beff0e796cfd97a8e5c3d5778c5f90c5905a5d546e1502bbd66499`。codex PASS (P0=0, P1=0, P2=1)，报告 `b8896de5069ca47768aa2248049e8f7ae6c9d4287250ecd0a5f9509ac4cbdde0`。

Codex 接受并落实两份报告全部四项 P2。修正授权历史与空库的表述。失败副本为 bbfb9b85 加唯一测试补丁，补丁 SHA-256 为 `7584186cb58de2866a05c460ac0e852b3ac2c60e677349d59b6c0919b2541688`，1734:46 的 unwrap_err 收到 Ok，0 通过、1 失败。上述索引树为重验快照，之后仅更新三份文档，签名前按 SHA-256 核实两份 Rust 字节不变。历史评审对独立审查隔离，正式文件保留原记录。

2026-12-22 08:10:05 UTC，FIX-KRD-01 签名本地提交 `7f1eb3b88d3f46e6f8f1bc3b29b2e44fa22356f9`，父提交、树、写集、gpgsig 和签署行已核，未推送。

2026-12-22 08:24:20 UTC，FIX-KRD-02 在仅提取原默认连接并增加对照的未发布索引树 4e2689400e15cf69b5da483746710ba3a586f322，VER1 含 SET 的管道响应在 780 ms 暂停时触发 control SET: timed out（退出 101）。仅将测试辅助连接响应预算设为 IO_TIMEOUT 后，未发布索引树 4f0e13ef6fc13aeac2bed754ca104303581e5305 上 VER2 和 VER3 均退出 0，各 1 通过、0 失败、0 忽略。对照核实写入响应、值及 PEXPIRETIME 不变，原六种退出路径和 29 s 外层时限保留。三次均复核无残留容器，未操作其他并发测试实例。fmt、全目标全特性 Clippy 通过。

2026-12-22 08:25:49 UTC，FIX-KRD-02 ER-05 实现双审。输入及报告 SHA-256，输入 `316b670f16a7556c4671df81f8fcfb148c50643c9cd3b4a4363d02a1179d794f`。claude PASS (P0=0, P1=0, P2=1)，报告 `b9f368f8f54d9b17208806f4ec50243496d74a69954248b41f18ea53b8fa0204`。codex PASS (P0=0, P1=0, P2=1)，报告 `615cc9589415391696ebd63fdc602b6cf93c422b5f35d52864c728dc8ffe6c31`。

Codex 接受两项 P2。此次 VER1 的错误来自含 SET 的整条管道，独立 SET 的归因依据是 REL-01 记录的对照，不能从管道错误判定单条指令。保留 Redis 端显式 PAUSE、两条响应断言、值和绝对过期时间核实，不引入依赖宿主调度和驱动默认值的额外本机计时下限。后续调整 Redis 驱动版本须复核延迟对照的区分能力。lost 的 29 s 父进程限制、23 s 取消等待和 30 s 槽期限保持原值，控制写和取消等待的预算合计 27 s，父进程限制持续约束整个用例，原生 Linux 门仍须成功。

## 完成判据

- [ ] 聚合发布点实签提交的 main push 质量门及分支部署成功。
- [ ] 两仓 v0.45.14 标注标签、人工 Release、镜像和全部 D 通过核验。
- [ ] 移交 KRD-18。先在原计划的三份文档登记结果，再由例行状态同步回填本卡 SHA 和终态。

## 修订历史

2026-12-22 07:33:04 UTC，第二轮后更新有效判据及 KRD-18 一次性补充，按 8+4 个验收判据及 5+7 个验证门登记。

2026-12-22 07:37:30 UTC，登记 ER-10 独立修复及终止链一次性补充。

2026-12-22 07:49:27 UTC，切换为 REL-01，取代单卡发布结论。01 和 02 各自重验且仅本地提交。03 统一承担实际版本 C/D。此前对 01 的评审只适用于原范围，不代替本轮双审。KRD-18 V1c 纳入两笔无版本变更成员提交。

2026-12-22 08:09:36 UTC，FIX-KRD-01 完成本地重验与 ER-05，结果见实施证据汇总。

2026-12-22 08:25:49 UTC，FIX-KRD-02 完成本地重验与 ER-05，结果见实施证据汇总。
