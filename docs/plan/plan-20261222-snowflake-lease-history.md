# Snowflake 租约历史与看门狗控制连接修复

## 标题

2026-12-22 修复 Linux 质量门失败与测试资源误分类。

## 文档职责

按 G-13 登记三项独立缺陷及一次修复聚合发布并明确与既有 Kubernetes 计划的依赖。本计划维护方为本会话发布者 Codex。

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

`DEP-FIX-01 -> FIX-KRD-01`，`DEP-FIX-02 -> FIX-KRD-01`，`FIX-KRD-01 -> FIX-KRD-02 -> FIX-KRD-04 -> FIX-KRD-03 -> DEP-FIX-03`，`FIX-KRD-01 -> FIX-KRD-03`。

`DEP-FIX-04 -> FIX-KRD-04`，`DEP-FIX-04 -> FIX-KRD-03`，`FIX-KRD-02 -> FIX-KRD-03`。

### 依赖登记表

| ID | direction | 类型 | 对象 | Owner | 产物与准入 | 超时与失败策略 |
|---|---|---|---|---|---|---|
| DEP-FIX-01 | incoming | 上游 | mega2 main | Codex | 承载 KRD-17 发布基线，bbfb9b85 直接承接上述三笔提交，0.45.13 已发布 | 此次分叉已由 DEP-FIX-04 承接，再变即停 |
| DEP-FIX-02 | incoming | 配对 | gitmono-dev/megaui main | Codex | 签名提交 `10fcde2bd82e54f432dd018dd5f3c056cdaf91ea`，ci.yml 50929303197/1 成功 | 标签前重查，变化即停 |
| DEP-FIX-03 | outgoing | 解除阻塞 | KRD-18 | Codex | 0.45.14 双仓发布、D 及摘要通过，05 前滚覆盖、03 恢复核销后移交 | 未齐不移交 |
| DEP-FIX-04 | incoming | 发布交接 | da3724a9 | Codex | 下表十一笔上游，唯一移交与整合复验 | 再变即停 |
| DEP-FIX-05 | incoming | 失败后基线 | e5253999 | Codex | 主干已推未标，完整保留 | 再变即停 |

### 发布分组与并发窗口

| ID | 成员 | 唯一发布点 | 窗口规则 | 失败回滚顺序 | 理由 |
|---|---|---|---|---|---|
| REL-01 | FIX-KRD-01、FIX-KRD-02、FIX-KRD-04，无 no-release 承载卡 | FIX-KRD-03 | Codex 单一发布者，成员只做精确签名本地提交，发布点前禁止 bump、任何分支或标签推送、创建标签、Release、版本镜像或插入其它切片 | 推送前按 03、04、02、01 逆序恢复，保留用户改动，推送后仅按 ER-10 前滚 | 以下三项真实阻断，同一未发布修复树，G-13 专用 |

2026-12-22 07:44:46 UTC 收到用户指令“目前 mega2 的两个 ci 失败需要修复，修复后才能继续发布”。本组在 v0.45.13 之外，独立于其 G-12，不以本指令代替 G-13 准入。共同来源是上述已推 main bbfb9b85，初次登记时两项修复均未提交、未推送、未发布。切换时未发布索引树 `baf8fb0651f938334696dd0ca1bf7fe86665a7eb` 仅含 01 的两份 Rust 和三份计划文档，未改版本。严格失败记录来自相同原始提交，绝不把修复树称为原失败树。

- FIX-KRD-01。上引 job 在 2026-12-21 19:20:57 UTC 记录 `FAIL [176.776s] k8s_readiness_snowflake_confirm_empty`，`snowflake_worker.rs:1776:9`。迁移多出 mst2_lease_authorization，未发布副本仅加历史用例时错误返回成功。补齐生产清单。
- FIX-KRD-02。同一 job 在 2026-12-21 19:19:59 UTC 记录 `FAIL [118.469s] k8s_readiness_lease_watchdog_exit`，`snowflake_worker.rs:2426:22` 的 `called Result::unwrap() on an Err value: timed out`，外层 2491:13。未发布隔离对照用相同 redis 1.7.0、Redis 8.10.1 和 SET XX KEEPTTL，CLIENT PAUSE 780 WRITE 后默认连接在 501、503 ms 超时但写入均生效，现有项目配置分别 865、800 ms 成功。只修测试控制连接响应配置。须在继承 01 的未发布树另行验证原连接失败、新连接通过。

- FIX-KRD-04。共同祖先 bbfb9b85，本地 02 和上游 da3724a9 同一 Nextest 误分类。jupiter::redis 早已实际经 migrated_trace_test_db、test_db_config 克隆库，却仍豁免于 pg 限额，跨库同时申请未占两席。原配置也未为依赖持久化、重启和完整读时限的用例预留独占预算。[上游 Linux 作业 51039244466/1](https://github.com/gitmono-dev/mega2/actions/runs/51039244466/job/157582891831) 4425 中 4421 通过，另跳过 3。watchdog 2426:22 timed out（独立控制连接缺陷见 02），reserved_window_sequence_overflow 2934 续租关闭释放超过 1 s，invalid_hwm_refused 2776 重启后槽缺失，scheduling_off_preserves_protocol_output_on_fixed_storage 71 响应体 LeaseExpired，609.645 s。另在 da3724a9 加 01/02 测试和隔离四项且仅限流九项 Cutover 的诊断树（Nextest SHA-256 `0511723601de5b336486de73224eb3057aaf7c033a3c8fef61e45cbeff537359`），严格全量 Nextest 4322 通过，1 失败，cross_db_single_worker 65.027 s，2684:57 `No available Snowflake worker slot within admission deadline`。资源分配与代码使用不符是可直接验证的单一配置缺陷。四项隔离仅消除本轮内部争用，不能推断物理延迟来源，更不将未知故障归为已修复。原断言、TTL、协议、重试及用例内部竞争均保留，真实 Linux 门仍决定放行。

#### 上游交接及重核

2026-12-22 22:37:20 UTC 仓外诊断树以 da3724a9 加 VER10 指定的两文件，Nextest 全量 4323 通过、3 既有跳过，库清单 3724 项。一次 orbit 资源泄漏提示在独立 20 轮未复现，原因未定。此结果仅供诊断。

2026-12-22 23:27:49 UTC 用户书面确认“确认由本会话唯一接手 0.45.14，保留上游并继续双门发布”。分叉已停推报告，旧窗口失效。废止未签 03 暂存树 `ec6f0f54faee6060cc99252741774e23786e0ef5` 的审查和门结论，保留历史及备份。上游 .14 独立发布点终止，未打标签。新窗口从交接起由 Codex 排他承接，之前外部推送不追认为本组操作。共同未发布修复链 01 `7f1eb3b88d3f46e6f8f1bc3b29b2e44fa22356f9`、02 `eca1d41b782a3b553d0816c0e3440019355e7a48` 原实签保留，逐项重核树、写集、签署、独立 A/B 和 ER-05 证据。诊断在隔离副本完成，不代替正式复验。04 在 02 上只改测试调度与记账，第四项只在上游存在，另在准确整合投影重验。03 先核实合并预演与兼容性，ER-05 后按 C①②用 Libra 合并，首父 04 上从 .13 实际升至 .14，复用次父中 5bbc5de5 已选版本及依赖，经工具链刷新锁文件后必须逐字等于次父。不重复加号。唯一冲突 redis/mod.rs 保留上游 148 项严格超集（已含 01 生产修复），保留本地回归。相对次父仅允许三份记账文件、04 调度及 01/02 测试，任何其它差异即停。签名双亲和已测树逐一验证，仅快进推送。

每行均为已入 main 的外部基线，功能与迁移不作为 G-13 成员或本组新增行为。旧 A/B、评审、签署不作推定。逐行按主题审计差异和测试覆盖，以整合树完整严格门和远端实际结果复验。03 的整合双审须覆盖以下各行及此前 DEP-FIX-01 三笔差异，不替上游追签。全部 C/D 由 03 一次承接。若存在超出 patch 的不兼容或需新增产品修复则按 ER-03 停止重审。

| 上游 SHA | A/B 复核主题 | 整合评审与 C/D |
|---|---|---|
| `a81befa9c93dd9d53cdee1e9a5d3e4d154423fec` | 编解码依赖 / 构建与协议 | 03 |
| `3ccac7000329b409a37ce8f634ca5f01d95d0844` | 投影和复合命名空间 / 迁移与固定读 | 03 |
| `17505d62f22982abb5ec313d11eb68de59e892d0` | 业务表及宿主验证 / 清单回归 | 03 |
| `3ed86329e77d0483a89a07b8d9d1b656ba06846e` | 分区缓存 / 鉴权与命中 | 03 |
| `48b7c1a4ee3fcf0e3036762c5cb392e9ea084a60` | 发布写入 / epoch 隔离 | 03 |
| `28014d08ee43ba59369a40ec757175e795d24664` | 调度和水合 / 关闭调度的协议对照 | 03 |
| `069d957f5d9f407f57b1a117fac9898dee1d8991` | 保留与回收 / 审计和 Git 边界 | 03 |
| `9b0b242ee02e6f10a2abae242ac100280268c55b` | 发布修正 / 写入与重放 | 03 |
| `73253a5b70b28e4ec6603dcbbf563175b56e3d59` | 租约与配置修正 / 缓存及指标 | 03 |
| `5bbc5de5338650c79ba2bb44c1c84db34f9105b6` | 版本 / 版本面与锁文件 | 03 |
| `da3724a936afbb4bf11c51531f0e9a4029b7ad3f` | 空挂接 / 分离重放 | 03 |

切换后先由相互隔离的 Claude 和 Codex 显式裁决 G-13，双 PASS 后重验已有编辑，不追认旧门。G-10 采用方式一，四卡各自维护记账文件，串行执行。每项各自通过 A/B、fmt、clippy、ER-05 后按 ER-07 核对签名、DCO、父链和写集。唯一发布点取得 ER-05 PASS 后才执行完整 C/D，含所有成员，唯一标签 Docker D 必须实际成功，禁延期。此前不标完成。若代码根因未证实、仅环境负载、成员或来源失格、超过三项、需新功能、协议或迁移、兼容性或依赖超界、最终 C/D 失败，阻断整组，按 ER-03 重审或退回 G-07，保留 ER-09/10 预算。KRD-17 已结束，先完成 REL-01，再恢复 KRD-18。沿用 DEP-KRD-04 的排他窗口，其他计划不得穿插。版本只在 mega2 根包增加一次，MegaUI 无独立版本面，无需修改私有 package.json。签名前复核上游快照、配对签名及 CI。以新修复提交替代失败基线进入发布门。两仓当前 main 最新 push 质量门均成功且两仓均无相同 tag 后，分别本地创建标注标签、校验指向，串行推送并复验解引用。标签触发的两仓 docker.yml 在 Release 前只做安全预检，核实 release-gate 及构建、镜像无失败，不以预检关闭 D。按评审过的手写说明发布两仓 GitHub Release（C⑧）。其后重新查询两个仓库的精确运行，正式验收并登记实际 D，核实 release-gate 及全部应跑 job 成功、四份镜像摘要与双架构，完成后才移交。分支部署工作流按实际触发结果核验。任一门未闭合禁止宣告完成。远端推进即停下重评，禁止强推、移动标签、盲目重试发布。

#### 2026-12-23 前滚窗口（本段优先）

2026-12-23 11:22:07 UTC 核实用户书面批准“保留 0.45.14，特批本次纯测试修复以新签名提交接续未打标签的发布，不再升版”。仅限本次 FIX-KRD-05。

03 的实签双亲合并 `e5253999c73d07397aa066df6c0c816fcc178085`，树 `fd2b107cab27b264f2c8c93daf90d4a6371af217`，首父 5b6d8888，次父 da3724a9。Libra 0.30.810 读取 commit.gpgSign 未配置、vault.signing=true，合并时显式 -S 与 --signoff，签名、DCO、全树和父链均已核验。全量 4323 通过、0 失败、3 既有忽略。fmt、Clippy、build、build --tests 零警告，双形态 OpenAPI 200，专用栈已销毁。2026-12-23 04:02:44 UTC 复核推送，分支部署 51243081897/1 成功，主干门 51243081833/1 失败，见 05。未推标签或创建 Release。

旧 REL-01 在 C⑥ 后阻断，按 G-13 退出，保留三成员与原发布点全部历史。禁止把第四项塞入原组。ER-10 分离测试租约修复，DEP-FIX-05 是已推基线事实，不依赖 03 完成。有效顺序为 `DEP-FIX-05 -> FIX-KRD-05 -> FIX-KRD-03 恢复验收 -> DEP-FIX-03 -> KRD-18`。03 原登记行仅为历史，恢复依赖以本段为准。此处 03 恢复只指对原工作核销，不再签发第二个发布点。G-10 方式一，05 与原组及后续收口串行，现阶段唯一发布者仍为本会话 Codex。用户明示的 ER-08、G-07 单次版本例外仅适用于 05。纯测试修复不再修改已经升到 0.45.14 的两文件，以 05 精确签名提交接续未打标签的同一发布。不更改其它规则。先独立计划双审，A/B 及 ER-05 双审通过后执行完整 C，核准版本面，在最终树运行原三门及双构建，核准签名和 DCO 后推送主干，只有两仓精确 main 最新 push 质量门、适用部署均成功才继续。发布说明明确纳入测试前置条件与失败边界。

MegaUI 私有 workspace 无独立产品版本面，打标前再核实，若需变动则停止重审。记录被测用例实际耗时，只有新 SHA 的真实 Linux 主干门成功才可核销，失败不得再延长租约。05 后只在仓外核验，KRD-18 登记实际结果，随后例行同步修复计划，不插入其它提交。唯一版本特批仅见本段，不涉及 G-03 或 G-04 豁免。目标为双仓 `v0.45.14`，采用原 REL-01 的 ER-08 双门、标注对象、无同名标签及前后解引用检查，额外在两次推送之间复查。先核实 release-gate、全部镜像和构建，再发布人工说明，并在 Release 后重新核对实际 Docker D 与四份双架构镜像。05 的最终整合树负责前滚 C/D，覆盖三成员及 03 已推部分，不把旧失败改写为通过。原组在前滚验收前保持阻断，全部实际成功后才按恢复记录核销。无延期或降级。上游再进、签名、版本、根因、兼容或门禁再失效即停止重审，禁止改签或强推。

## 任务卡

### 任务卡粒度审计表

| 任务 | type | axis | recovery | complete | self-contained | AC | VER | landing / prod-files | scope | deps | writeset | release | split-from | exception |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| FIX-KRD-01 | implementation | 租约授权历史阻止空库确认 | forward-only | yes | yes | 6/8 | 6/8 | 1/1 | S | DEP-FIX-01,DEP-FIX-02 | 序列化于 DEP-FIX-01、02 后 | repair aggregate child of REL-01 | N/A | N/A |
| FIX-KRD-02 | implementation | 看门狗注入写入的响应预算 | forward-only | yes | yes | 5/8 | 3/8 | 0/0 | S | FIX-KRD-01 | 序列化于 FIX-KRD-01 | repair aggregate child of REL-01 | N/A | N/A |
| FIX-KRD-04 | implementation | Nextest 共享服务并发预算 | forward-only | yes | yes | 8/8 | 8/8 | 1/1 | S | FIX-KRD-02,DEP-FIX-04 | 序列化于 FIX-KRD-02 | repair aggregate child of REL-01 | N/A | N/A |
| FIX-KRD-03 | release | 双仓聚合版本发布 | immutable-release | yes | yes | 12/12 | 12/12 | 0/0 | S | FIX-KRD-01,FIX-KRD-02,FIX-KRD-04,DEP-FIX-04 | 序列化于 FIX-KRD-04 | repair aggregate release point of REL-01 | N/A | N/A |
| FIX-KRD-05 | implementation | 固定存储协议对照租约 | forward-only | yes | yes | 4/8 | 4/8 | 0/0 | S | DEP-FIX-05,DEP-FIX-02 | 序列化于 DEP-FIX-05 之后 | independent | N/A | N/A |

### Task FIX-KRD-01: 识别只有 MST/2 租约授权记录的业务库

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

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

**Lifecycle / Acceptance:** `done` / `complete`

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

### Task FIX-KRD-04: 按实际数据库使用及真实时限分配测试资源

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 在已有 Nextest 默认配置内纠正共享资源预算。

**Out of scope:** 不改工作流、产品、夹具、测试代码和断言。

**Current evidence:** REL-01 的 Linux 与诊断树失败。02 的 `.config/nextest.toml:64` 免限流列表与 `src/jupiter/redis/snowflake_worker.rs:1699,2671–2672` 的 Redis 夹具冲突。

**Acceptance criteria:**

- [x] 本地非独占 Redis 库测试均归 pg。
- [x] 整合非独占 Redis 库测试均归 pg。
- [x] 独占预算为全部线程。
- [x] 跨库测试占两个 pg 名额。
- [x] 本地指定三项时限测试独占。
- [x] 整合副本指定四项时限测试独占。
- [x] 本地成员树针对性回归通过。
- [x] 整合投影针对性回归通过。

**Verification:**

- [x] local 非独占 Redis 分组正确。
- [x] projection 非独占 Redis 分组正确。
- [x] 精确独占规则要求 num-cpus。
- [x] 跨库精确规则占两个名额。
- [x] local 三项 @global 独占。
- [x] projection 四项 @global 独占。
- [x] local 七项全过。
- [x] projection 八项全过。

Bash，Python 3.11+，Nextest 0.9.143。根目录为 02 加本卡四文件。PROJECTION 指向 Libra 导出的 da3724a9 副本，替换 .config/nextest.toml、src/jupiter/redis/snowflake_worker.rs 两文件为本地版，分别在这两个根目录核对。每次在隔离 PostgreSQL 及私有 Redis 可用时运行，载入本地 .env.test 后注入临时库地址，退出立即删除。不得使用共享开发库。下面的 V1–6 与 V7–8 分别执行，须核实 Summary 确为七项及八项全过，逐项比对精确名称，部分匹配失败，原始分组输出同时供 03 的整合清单守卫使用。先把比较目录 OUT 指向同一空临时目录，OUT 和 PROJECTION 均为绝对路径。

```bash
set -eo pipefail
libra show HEAD:.config/nextest.toml >"$OUT/original.toml"
libra show origin/main:.config/nextest.toml | cmp - "$OUT/original.toml"
for mode in local projection; do (
  if [ "$mode" = projection ]; then cd "$PROJECTION"; fi
  cargo nextest show-config test-groups --config-file "$OUT/original.toml" --lib --show-default -v >"$OUT/$mode.before"
  cargo nextest show-config test-groups --lib --show-default -v >"$OUT/$mode.after"
); done
python3 - "$OUT" <<'PY'
import sys
import tomllib,re
from pathlib import Path
c=Path(sys.argv[1])
def parse(p):
 result={}
 for line in p.read_text().splitlines():
  if line.startswith('group: '):g=line.split()[1]
  if re.match(r'^          \w',line):
   name=line.strip()
   assert name not in result
   result[name]=g
 return result
cfg=tomllib.loads(Path('.config/nextest.toml').read_text())
first,second=cfg['profile']['default']['overrides'][:2]
names=['jupiter::redis::snowflake_worker::tests::k8s_readiness_reserved_window_sequence_overflow', 'jupiter::redis::snowflake_worker::tests::k8s_readiness_invalid_hwm_refused', 'jupiter::redis::snowflake_worker::tests::k8s_readiness_lease_watchdog_exit', 'api::router::snapshot_router::content::tests::schedule_http::scheduling_off_preserves_protocol_output_on_fixed_storage', 'jupiter::redis::snowflake_worker::tests::k8s_readiness_watchdog_control_write', 'jupiter::redis::snowflake_worker::tests::k8s_readiness_snowflake_confirm_empty', 'jupiter::redis::snowflake_worker::tests::k8s_readiness_snowflake_confirm_lease_authorization_history', 'jupiter::redis::snowflake_worker::tests::k8s_readiness_cross_db_single_worker']
assert first['threads-required']=='num-cpus' and first['test-group']=='@global'
assert re.findall(r'test\(=([^)]+)\)',first['filter'])==names[:4]
assert second=={'test-group':'pg','threads-required':2,'filter':'kind(lib) & test(='+names[-1]+')'}
for m in ['local','projection']:
 a,b=[parse(c/(m+'.'+t)) for t in ('before','after')]
 assert {k for k in b if k in names[:4]}==set(names[:3 if m=='local' else 4])
 assert all(b[k]=='@global' for k in names[:4] if k in b)
 pg={k for k in b if k.startswith('jupiter::redis::') and k not in names[:3]}
 assert names[-1] in pg and all(a[k]=='@global' and b[k]=='pg' for k in pg)
 print(m,len(b),'kept',len(pg),'pg',sum(k in b for k in names[:4]),'exclusive',names[-1],b[names[-1]],2)

PY
```

```bash
set -eo pipefail
filter='test(=jupiter::redis::snowflake_worker::tests::k8s_readiness_reserved_window_sequence_overflow) | test(=jupiter::redis::snowflake_worker::tests::k8s_readiness_invalid_hwm_refused) | test(=jupiter::redis::snowflake_worker::tests::k8s_readiness_lease_watchdog_exit) | test(=jupiter::redis::snowflake_worker::tests::k8s_readiness_watchdog_control_write) | test(=jupiter::redis::snowflake_worker::tests::k8s_readiness_snowflake_confirm_empty) | test(=jupiter::redis::snowflake_worker::tests::k8s_readiness_snowflake_confirm_lease_authorization_history) | test(=jupiter::redis::snowflake_worker::tests::k8s_readiness_cross_db_single_worker)'
cargo nextest run --lib --no-fail-fast --status-level pass -E "$filter"
(cd "$PROJECTION" && cargo nextest run --lib --no-fail-fast --status-level pass -E "$filter | test(=api::router::snapshot_router::content::tests::schedule_http::scheduling_off_preserves_protocol_output_on_fixed_storage)")
```

**Dependencies:** `FIX-KRD-02,DEP-FIX-04`

**Deliverables:** 受限的共享资源调度及分组核验证据。

**Implementation write set:** `.config/nextest.toml`、`docs/plan/plan-20261222-snowflake-lease-history.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`。

**Release write set:** `N/A`

**Files likely touched:** 上述四文件。

**Docs and compatibility impact:** `N/A`。仅影响测试调度，无产品变更。

**Rollback mode:** `forward-only`

**Migration and rollback:** 无迁移，按 REL-01 恢复。

**Security and privacy:** 使用隔离实例，退出立即删除。

**Performance budget:** 维持 pg 上限 4，接受串行增加的测试时间，须在现有 CI 限制内通过。

**Estimated scope:** `S`

**Version increment:** `N/A`

**Release boundary:** `repair aggregate child of REL-01`

**C/D coverage from:** `FIX-KRD-03`

**Granularity:** `type=implementation; axis=Nextest 共享服务并发预算; recovery=forward-only; complete=yes; self-contained=yes; AC=8/8; VER=8/8; landing=1; prod-files=1; scope=S; deps=FIX-KRD-02,DEP-FIX-04; writeset=序列化于 FIX-KRD-02; release=repair aggregate child of REL-01; split-from=N/A; exception=N/A`

### Task FIX-KRD-03: 核验三个受审成员并发布 0.45.14

**Task type:** `release`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 在 ER-05 前核对未发布链、兼容性、双仓门禁及说明，审查后独占版本与发布操作。

**Out of scope:** 不修改 CI、产品协议、生产时限、退出条件或忽略规则。

**Current evidence:** 版本面位于 Cargo.toml:3，双仓 .github/workflows/docker.yml:19 的 release-gate 是前置门。上游及配对基线见 DEP-FIX-01、02，前序版本为 v0.45.13。

**Acceptance criteria:**

- [x] pg 容量仍为四。
- [x] 默认重试仍为零。
- [x] 本地可执行库用例集合未变。
- [x] 整合可执行库用例集合未变。
- [x] 两端非目标用例分组零漂移。
- [x] 成员链不改变版本文件。
- [x] 次父精确匹配交接链。
- [x] 预演仅有清单冲突。
- [x] 上游清单严格覆盖本地。
- [x] 预演的两份测试文件与诊断通过树相同。
- [x] mega2 整合差异符合 patch 范围。
- [x] MegaUI 差异符合 patch 范围。

**Verification:**

- [x] 下列守卫核实 pg 容量。
- [x] 守卫核实 retries。
- [x] 守卫核实 local 清单。
- [x] 守卫核实 projection 清单。
- [x] 守卫核实非目标分组差异为空。
- [x] `libra diff --exit-code bbfb9b859d837a17be7de6cca6683e7de9873d20 HEAD -- Cargo.toml Cargo.lock` 核实成员链不改变版本文件。
- [x] `libra log -11 --format="%H %P" origin/main` 核实次父精确匹配交接链。
- [x] `libra merge-tree --messages HEAD origin/main` 核实预演仅有清单冲突。
- [x] `python3 -c 'import re,subprocess as sp; tables=lambda r:set(re.search(rb"const BUSINESS_TABLES: &str = \"([^\"]+)\";",sp.check_output(["libra","show",r+":src/jupiter/redis/mod.rs"])).group(1).split()); assert tables("HEAD") < tables("origin/main")'` 核实上游清单严格覆盖本地。
- [x] 运行下列投影校验，须精确等于已验收副本。
- [x] `libra diff v0.45.13 origin/main` 核实mega2 整合差异符合 patch 范围。
- [x] 在 MegaUI 根运行 `libra diff v0.45.13 HEAD` 核实MegaUI 差异符合 patch 范围。

03 从 mega2 根目录单独执行。ER-07 的三笔精确父提交分别以 `libra log -1 --format=%P HEAD^^`、`libra log -1 --format=%P HEAD^`、`libra log -1 --format=%P HEAD` 核验为 bbfb9b85、7f1eb3b8、eca1d41b，不从产品验收删除或省略。VER1–5 属于整合后不得影响其它测试及全局限制的独立范围守卫。OUT 为基于 04 实签配置和 origin/main 原配置取得的 Nextest 四份详细分组输出所在绝对目录。PROJECTION 为 da3724a9 加受审配置及测试文件的绝对目录。使用两端根目录分别运行 `cargo nextest show-config test-groups --lib --show-default -v` 输出到 $OUT/{local,projection}.after，另加 `--config-file "$OUT/original.toml"` 生成对应 .before。原文件通过 `libra show origin/main:.config/nextest.toml >"$OUT/original.toml"` 取得。

```bash
python3 - "$OUT" <<'PY'
import re,sys,tomllib
from pathlib import Path
c=Path(sys.argv[1])
def parse(p):
 result={}
 for line in p.read_text().splitlines():
  if line.startswith('group: '):g=line.split()[1]
  if re.match(r'^          \w',line):
   name=line.strip()
   assert name not in result
   result[name]=g
 return result
cfg=tomllib.loads(Path('.config/nextest.toml').read_text())
assert cfg['test-groups']['pg']['max-threads']==4
assert cfg['profile']['default']['retries']==0
changed=[]
for m in ('local','projection'):
 a,b=[parse(c/(m+'.'+t)) for t in ('before','after')]
 assert a.keys()==b.keys() and bool(b), m
 changed.extend((m,k) for k in b if a[k]!=b[k] and not k.startswith('jupiter::redis::') and k!='api::router::snapshot_router::content::tests::schedule_http::scheduling_off_preserves_protocol_output_on_fixed_storage')
assert not changed, changed
PY
```

从 mega2 根目录，VER8 用 `rc=0; libra merge-tree --messages HEAD origin/main >"$OUT/preview" || rc=$?; test "$rc" = 1`，仅接受 src/jupiter/redis/mod.rs 一个冲突，VER9 对比本地与远端清单。VER10 读取预演首行的树对象而非工作区。PROJECTION 为通过的 da3724a9 加两文件副本。两个 SHA-256 属于通过树，与早期失败的 05117236 不同。C② 暂存后再以 `libra write-tree` 输出替换首行重跑，内容变化即停下重审。ER-07 独立强制核对各成员及发布点签名、DCO、父链、受测树及精确写集。成员不改版本，合并版本两文件等于次父。相对次父的写集只含三份计划文档和下列两文件。

```bash
set -eo pipefail
preview=$(head -1 "$OUT/preview")
for ref in "$preview" HEAD; do
  for p in .config/nextest.toml src/jupiter/redis/snowflake_worker.rs; do
    oid=$(libra ls-tree -r "$ref" | awk -v name="$p" '$4==name{print $3}')
    libra cat-file -p "$oid" | cmp - "$PROJECTION/$p"
  done
done
(cd "$PROJECTION" && shasum -a 256 -c - <<'HASH'
ea0c05df6b3e4528c943d1be5407d709f6b785bfca7a043111097ce053f20db0  .config/nextest.toml
fc18865615d85c05d30f0cdc832a702034de3335bad373bd0a7b4baceb0336a3  src/jupiter/redis/snowflake_worker.rs
HASH
)
```

**Dependencies:** `FIX-KRD-01,FIX-KRD-02,FIX-KRD-04,DEP-FIX-04`

**Deliverables:** 双仓同名标注标签、人工 Release 与实际门禁证明。

**Implementation write set:** `docs/plan/plan-20261222-snowflake-lease-history.md`、`docs/plan/plan-status.md`、`docs/plan/README.md`。

**Release write set:** `Cargo.toml`、`Cargo.lock`

**Files likely touched:** 上述 5 文件。合并时 src/jupiter/redis/mod.rs 只作冲突解析，逐字取次父，其他上游文件均原样保留。

**Docs and compatibility impact:** `N/A`。本卡本身不改变接口或用户操作，三份计划文档同步。对照“兼容与文档收口”逐仓编写发布说明，覆盖上游变更。

**Rollback mode:** `immutable-release`

**Migration and rollback:** 本卡无新增迁移。按 REL-01 窗口执行。两仓仅支持同版配对，迁移前可取消升级并保持旧版配对。迁移后不直接降级或清空历史，停写并保全数据，按既有恢复程序核验授权、安全水位与备份，以新版本前滚。

**Security and privacy:** 仅操作隔离实例，证据脱敏，测试后立即清理。

**Performance budget:** 不增加产品热路径开销。沿用原有看门狗时限。

**Estimated scope:** `S`

**Version increment:** `patch`

**Release boundary:** `repair aggregate release point of REL-01`

**C/D coverage from:** `self`

**Granularity:** `type=release; axis=双仓聚合版本发布; recovery=immutable-release; complete=yes; self-contained=yes; AC=12/12; VER=12/12; landing=0; prod-files=0; scope=S; deps=FIX-KRD-01,FIX-KRD-02,FIX-KRD-04,DEP-FIX-04; writeset=序列化于 FIX-KRD-04; release=repair aggregate release point of REL-01; split-from=N/A; exception=N/A`

### Task FIX-KRD-05: 为固定存储协议对照请求足够的同一份租约

**Task type:** `implementation`

**Lifecycle / Acceptance:** `done` / `complete`

**Description:** 为调度开关对照的单次 resolve 显式申请既有 3600 秒时长。使用 new_rooted_with_options 保持根式存储、相同数据和发布模式。八组请求各自的四次配置组合必须共用最初的快照及租约。

**Out of scope:** 不改变产品默认租约、最大租约、断言、重试、调度分组、工作流或其它用例。

**Current evidence:** [Linux 51243081833/1](https://github.com/gitmono-dev/mega2/actions/runs/51243081833/job/158283994236)，e5253999，4426 通过、1 失败、3 既有跳过。唯一失败发生于 `src/api/router/snapshot_schedule_http_tests.rs:20` 以默认租约复用 32 次请求的测试。独占运行仍用时 958.707 s，在 `src/api/router/snapshot_content_tests.rs:1300` 报 `request kept reporting its documented transient state for 150 s`。这里是 600 次、每次睡眠 250 ms 的累计等待，不含请求耗时，最后一次的具体响应码未输出。此前同一用例在 51039244466/1 的 609.645 s 时明确收到 LeaseExpired。`src/api/router/snapshot_router.rs:572` 默认值 600，过期后复用旧租约不能恢复。`snapshot_content_tests.rs:1055` 可设置时长，同模块长流程已有 `snapshot_schedule_http_tests.rs:170` 先例。纠正测试前置条件，不推定全部瞬态失败均为过期。

**Acceptance criteria:**

- [x] 只有协议对照的初始夹具显式改为根式同数据的 3600 秒租约。
- [x] 同一租约下的全部协议对照通过。
- [x] 既有租约过期与保护回归通过。
- [x] 成员与合并基线的版本面符合指定发布边界。

**Verification:**

- [x] `libra diff --cached e5253999c73d07397aa066df6c0c816fcc178085 -- src/api/router/snapshot_schedule_http_tests.rs` 逐行核对唯一替换与 AC1 一致。
- [x] 运行下方单一 lib 目标，精确核验 schedule_http 项 PASS。
- [x] 同一输出精确核验 durable_sessions 项 PASS。
- [x] `libra diff --exit-code e5253999c73d07397aa066df6c0c816fcc178085 -- Cargo.toml Cargo.lock`，进入 C 前必须退出 0。

```bash
source .env.test && cargo nextest run -p mega2 --lib --no-fail-fast --status-level pass -E 'test(=api::router::snapshot_router::content::tests::schedule_http::scheduling_off_preserves_protocol_output_on_fixed_storage) | test(=api::router::snapshot_router::content::tests::durable_sessions::mst2_durable_http_renew_release_expiry_and_last_lease_retire_protection)'
```

**Dependencies:** `DEP-FIX-05,DEP-FIX-02`

**Deliverables:** 单用例测试夹具修正，双仓整合发布与 D 记录。

**Implementation write set:** `src/api/router/snapshot_schedule_http_tests.rs`、`docs/plan/plan-20261222-snowflake-lease-history.md`、`docs/plan/README.md`、`docs/plan/plan-status.md`。

**Release write set:** `N/A`

**Files likely touched:** 上述写集，无其它文件。

**Docs and compatibility impact:** `N/A`。纯测试，产品接口、配置、部署策略无变化，三文档同步，发布说明披露测试条件修正。

**Rollback mode:** `forward-only`

**Migration and rollback:** 无新增迁移。未推前撤销本卡编辑，保留已签基线，已推只前滚。

**Security and privacy:** 隔离专用 PostgreSQL、Redis、对象存储。测试后立即释放全部专用资源。

**Performance budget:** 保持 600 次有界重试及原 CI 总时限，独占调度不变，生产路径无开销。

**Estimated scope:** `S`

**Version increment:** `N/A`

**Release boundary:** `independent`

**C/D coverage from:** `self`

**Granularity:** `type=implementation; axis=固定存储协议对照租约; recovery=forward-only; complete=yes; self-contained=yes; AC=4/8; VER=4/8; landing=0; prod-files=0; scope=S; deps=DEP-FIX-05,DEP-FIX-02; writeset=序列化于 DEP-FIX-05 之后; release=independent; split-from=N/A; exception=N/A`


## 测试矩阵

05 的 4 项判据按编号逐项对应，运行同一 lib 目标分别核对两条 PASS。

01 的 AC1–4 由 VER1 覆盖，AC5–6 由 VER2 覆盖。VER3–5 核对既有业务、拒绝无变化与查询错误。VER6 核对独立看门狗。02 的 VER1 仅在预期故障处失败才通过，VER2 核验 AC2–4，VER3 核验 AC5。VER3 原有六分支均实际跑且整项必须成功，其他五分支属于保留的既有回归，与本卡注入写入无关。04 与 03 各项一一对应。03 的 VER8 仅接受退出 1 且唯一冲突为指定文件，VER9 解析两端 BUSINESS_TABLES 集合，VER11 叠加首父三项修复审计，大文件逐对象读取。03 在第三笔成员提交后执行自身 VER1–12。ER-05 通过后执行版本递增，在冻结树跑 nightly 格式、全目标全特性 Clippy、带 .env.test 的全量测试及两项零警告构建。主分支及标签门必须实际成功，禁止以隔离实验替代。

## 原计划终止链衔接

KRD-18 仅三文档。此次经用户批准的独立前滚使原发布 SHA 的 Cargo 两文件零差异判据只能用于原收口树。ER-08、实施顺序、卡片说明、AC7 与 VER1 的同一判据按本段一次性补充，不改原文、历史或冻结投影。保留原树退出 0，在新树实跑登记原命令非零及差异，排除工具错误。严格核对旧发布点到冻结父提交的差异仅来自上述十四笔上游和03 合并发布点（05 对版本零改动）。父提交必须为双仓 v0.45.14 中已验收的 mega2 SHA。其 Cargo 两文件与收口工作树、索引、实签提交须逐字相同，包及锁定版本均为 0.45.14，原发布点到收口提交的版本差异须与到冻结父完全一致。原 77 张前序卡、验证脚本和历史报告仍绑定 v0.45.13。新树其余五项与补充检查分别记账，原 VER1 不冒记成功。重跑 ER-05、五门、两种 OpenAPI、链接和 ER-11，签名前复核 M58-02 及两次发布。上游再变、签后竞态或门禁失败即停下重评，不覆盖已签提交。收口提交保持自身待远端状态，至迟下一工作日观察其精确 SHA 的实际 D，成功后才在例行维护补记，闭合剩余勾选项及窗口。

## KRD-18 规范性补充（本次执行优先）

本节与总表是[原计划](plan-20261212-kubernetes-readiness.md) KRD-18 的现行修订。保留 R77 冻结任务头、复审历史、审计行与勾选项作为当时快照。旧 AC7 和 VER1 的勾选仅指原树。其余字段与逐项编号不变。KRD-18 登记时为 `blocked`，DEP-KRD-FIX 关闭后回到 `in-progress`，现已观察到远端成功并转为 `done` / `complete`。原发布点不能重写。

| ID | direction | 类型 | 对象 | Owner | 产物与准入 | 超时与失败策略 |
|---|---|---|---|---|---|---|
| DEP-KRD-FIX | incoming | 前滚修复 | 本计划 FIX-KRD-05 前滚覆盖后 03 的 DEP-FIX-03 | Codex | 两仓 0.45.14 精确主干门、签名、标注标签、人工 Release、Docker 和镜像全部实证 | 未齐保持 blocked |

有效顺序 `KRD-17 -> FIX-KRD-01 -> FIX-KRD-02 -> FIX-KRD-04 -> DEP-FIX-05 -> FIX-KRD-05 -> FIX-KRD-03 恢复 -> DEP-KRD-FIX -> KRD-18`。KRD-18 的 Dependencies 为 `KRD-17,DEP-KRD-FIX`，只写原计划、README 和 plan-status 三份文档。与修复的索引、总表及发布窗口均串行，版本写集 N/A。收口表 PASS 仅列真实通过项。原 VER1 在新树的返回码单列。下方现行审计行和摘要替代冻结行的执行口径，优先于历史计数。

| 任务 | type | axis | recovery | complete | self-contained | AC | VER | landing / prod-files | scope | deps | writeset | release | split-from | exception |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| KRD-18 | release | 组外终态仅证据与索引收口提交 | 文档前滚（forward-only） | yes | yes | 12/12 | 12/12 | 0/0 | S | KRD-17,DEP-KRD-FIX | 序列化于 FIX-KRD-03 | independent | N/A | N/A |

**现行 Granularity:** `type=release; axis=组外终态仅证据与索引收口提交; recovery=文档前滚（forward-only）; complete=yes; self-contained=yes; AC=12/12; VER=12/12; landing=0; prod-files=0; scope=S; deps=KRD-17,DEP-KRD-FIX; writeset=序列化于 FIX-KRD-03; release=independent; split-from=N/A; exception=N/A`

原 AC1–6、8–9 共八项保留。AC7 以四项替代，共十二项。

- [x] A7a 原收口树的两个版本文件与 0.45.13 相同。
- [x] A7b 以 03 的成员写集和版本核验为证，版本差异只来自冻结链的十四笔上游和03 合并发布点（05 对版本零改动）。
- [x] A7c 冻结父提交等于已验收的 mega2 v0.45.14 标签目标。
- [x] A7d 新收口对父提交两文件零修改。

原 VER2–6 五项保留。原 VER1 以七项替代，共十二项。命令在 mega2 根目录执行，Python 3.11 以上，不带优化参数。暂存后一次，签名后推送前再以 `KRD_SIGNED=1` 执行。各 V 门须输出 PASS 且进程退出 0，任一项失败均停止。V1f 专查索引或实签树，V1g 专查工作区。整仓精确暂存、签名前后同树及无未暂存差异另按全仓强制提交规则逐次核实，任何变化即停。V1b 专门判定预期差异，原命令返回 1 绝不登记为退出 0。

- [x] V1a 旧版本文件的树对象相等。
- [x] V1b 新树重放旧命令，必须以 1 报告已知差异。
- [x] V1c 直接父链精确匹配，拒绝额外父提交。
- [x] V1d 冻结父 SHA 等于已验证标签目标。
- [x] V1e 唯一产品包与锁文件均为 0.45.14。
- [x] V1f 暂存树（签后为实签树）相对冻结父的版本文件对象与模式一致。
- [x] V1g 旧发布点到工作区的版本文件差异逐字等同到冻结父的差异。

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
res=sp.run(['libra','--no-pager','diff','--exit-code',old,'--',*files],capture_output=True)
print('original VER1 on new tree exit',res.returncode)
passed('V1b',res.returncode==1 and all(b'auto-upgrade recovery could not complete this time' in line and b'.libra-upgrade.lock' in line and b'Operation not permitted' in line for line in res.stderr.splitlines()) and all(f.encode() in res.stdout for f in files))
chain=[old,'81311ef7f48ba2c44f224bfd05b808f86f4cb670','754f3cdcd6b5c7372925c2f149329a58d9819564','bbfb9b859d837a17be7de6cca6683e7de9873d20']
incoming=['a81befa9c93dd9d53cdee1e9a5d3e4d154423fec', '3ccac7000329b409a37ce8f634ca5f01d95d0844', '17505d62f22982abb5ec313d11eb68de59e892d0', '3ed86329e77d0483a89a07b8d9d1b656ba06846e', '48b7c1a4ee3fcf0e3036762c5cb392e9ea084a60', '28014d08ee43ba59369a40ec757175e795d24664', '069d957f5d9f407f57b1a117fac9898dee1d8991', '9b0b242ee02e6f10a2abae242ac100280268c55b', '73253a5b70b28e4ec6603dcbbf563175b56e3d59', '5bbc5de5338650c79ba2bb44c1c84db34f9105b6', 'da3724a936afbb4bf11c51531f0e9a4029b7ad3f']
members=['7f1eb3b88d3f46e6f8f1bc3b29b2e44fa22356f9','eca1d41b782a3b553d0816c0e3440019355e7a48','5b6d888834ee8d353a76c2a6acaa287d7165beac']
merge='e5253999c73d07397aa066df6c0c816fcc178085'
def parents(ref):
    return lib('log','-1','--format=%P',ref).decode().split()
def linear(seq):
    return all(parents(b)==[a] for a,b in zip(seq,seq[1:]))
passed('V1c',linear(chain+members) and linear(chain+incoming) and parents(merge)==[members[-1],incoming[-1]] and parents(parent)==[merge] and (not signed or parents('HEAD')==[parent]))
passed('V1d',parent==rev('refs/tags/v0.45.14^{commit}'))
def data(ref):
    return [lib('show',ref+':'+f) for f in files]
base=data(parent)
package,locked=[tomllib.loads(s.decode())['package'] for s in base]
passed('V1e',package['name']=='mega2' and package['version']=='0.45.14' and [p['version'] for p in locked if p['name']=='mega2']==['0.45.14'])
current=[Path(f).read_bytes() for f in files]
passed('V1f',tree(parent)==tree('HEAD' if signed else lib('write-tree').decode().strip()))
def delta(to):
    return [list(difflib.diff_bytes(difflib.unified_diff,a.splitlines(True),b.splitlines(True))) for a,b in zip(data(old),to)]
passed('V1g',delta(current)==delta(base))
PY
```

## 追溯表

| 行为 | 判据 | 验证 |
|---|---|---|
| 业务历史拒绝与 Redis 零副作用 | AC1–4 | VER1、VER3–5 |
| 迁移清单完整且空库可登记 | AC5–6 | VER2 |
| 未变更的租约退出合同 | ER-04 | VER6 及 Linux 原生测试 |
| 02 控制连接超时、成功写入、保留期限及退出合同 | AC1–5 | VER1、VER2、VER3 |
| 04 资源预算 | AC1–8 | VER1–8 |
| 03 调度守卫、合并与兼容审计 | AC1–12 | VER1–12 |
| 05 单用例租约和过期保护 | AC1–4 | VER1–4 |

## 里程碑验收与回滚

承载卡完成 A/B 和 ER-05 后方可进入 C。实签、两仓最新质量门、标注标签和 D 是依次生效的检查点。推送前可撤销本卡本地修改。任何已发布内容只前滚。发布证明先随 KRD-18 在原计划和总表登记，修复卡自身 D 全绿后由总表先记 done / complete。KRD-18 自身 D 成功后，例行维护统一补录 SHA 和终态，中间不得另插提交。

## 风险登记

02 的 VER1、VER2 分别记录未发布树 ID，退出 101（SET 响应超时）与退出 0，不能混用。若 01 VER6 命中同一 SET 超时，阻断 01 并按 ER-03 重审顺序，不跳过或冒记。G-13 任何失效依 REL-01 退出。看门狗注入写入在上游 Linux 出现一次超时。保持原构建、断言与时间限制，按真实门裁决。ER-10 确定性错误不重试，暂态有界指数退避最多五次且累计不超三十分钟。远端推进按 ER-09 停下重核。确认期间不得并行签发或写库。

## 性能与容量摘要

仅离线确认查询新增一项短路判断，查询次数不变。容量及热路径预算不变。

## 兼容与文档收口

原候选预判，须经交接后 03 VER11、VER12 重新确认。对照 v0.45.13 到本次候选。现有 snapshot 租约头继续使用，授权重查修正越权读取风险，轮换凭据须同步调整授权 epoch。新增配置具有默认值，现有路由租约按初始 epoch 回填，无删除表列或公开路由。先停写、备份和迁移，再核准访问设置并重启各副本。认证收紧可能拒绝以前被误允许的访问，应预审 ACL。MegaUI 的会话读取沿用既有响应结构，服务端查询依赖 Mega2 可用。两仓均无本次必须提高至 minor 或 major 的破坏性协议或 schema 变更，采用 patch。上游配置、依赖、迁移、会话与访问行为写入双仓发布说明。

## 非目标与延后项

不变更上游已经合入的迁移、测试平台或其他产品功能。没有 D 豁免。

交接新增差异的兼容审计以 03 重核为准，旧版结论只用于原范围。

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

2026-12-22 23:43:36 UTC，交接后 G-13 适用性双审。输入及报告 SHA-256，输入 `a01943ee2be4409fce02ef2d9163297c146a1bdbc607bec26967d6c5b066c557`。claude PASS (P0=0, P1=0, P2=4)，报告 `6aca292b81f326ac25f089ad0f862dfe55d1987a06992aa288181bf00905608c`。codex PASS (P0=0, P1=0, P2=2)，报告 `ce3ecfe3d2487dd9551d5e5f8d211cf1c02782d8829daf0e2d4753d3a091596c`。

交接 R1–R3 的 Claude 均 PASS，Codex 分别 FAIL（P1=3、1、2）。Codex 已落实精确命令与树对象读取，独立拆出 03 的五项整合守卫，保留所有验证。KRD-18 的 V1f 与 V1g 以索引及工作区分别判定，提交全仓一致性独立强制核验。R4 双 PASS。P2 由 Codex 接受，按实际库清单、精确命中数、合并唯一冲突及双 SHA 复核。ER-07 已重新逐一核实 01、02 的署名头、DCO、树、父提交和写集所有内容摘要。此前各自 A/B、fmt、Clippy 与独立实现双审的实际记录保留，新候选另验。

2026-12-23 00:02:44 UTC，交接计划历轮及 KRD-18 专项补充隔离评审。Codex 接受专项 P2，A7b 引用 03 精确写集，V1f、V1g 分别验证树及工作区，保留全仓提交守卫。

- r1 claude PASS (P0=0, P1=0, P2=4)，codex FAIL (P0=0, P1=3, P2=1)。SHA-256 request `576a13cc75d9e776c796892c3424706af542b139823499533d2cc63a6173abf6`，claude-review.md `1ef3f8623ad076fafbb173d8c453e0e3157cdea7c0611742860ed0c472e5b049`，codex-review.md `f6dec0501baf3d7993e77284f60ede24231a1e7c2e0622b22b4b912bd9f557ff`。
- r2 claude PASS (P0=0, P1=0, P2=4)，codex FAIL (P0=0, P1=1, P2=1)。SHA-256 request `1d3cc7cf6fb56eea9e082267b3ff0ebb24b5ec80e863af83bc803dd44cd5d128`，claude-review.md `a86c3deb78a29091620b003e999021e08299db1779a11fe301c438e594ab092a`，codex-review.md `6e039eca411b3cc9f0b4120095cdf1aff7da882f9ff081b80a6870a72b02e07e`。
- r3 claude PASS (P0=0, P1=0, P2=4)，codex FAIL (P0=0, P1=2, P2=1)。SHA-256 request `b770957d5beebdb993ea0f1439d109896e2c7066e11e77e30476c6237c6db025`，claude-review.md `6b0544b07ee2610bfb2cb72f8f910a862c6aedc6a295e4327ad6aa5ab042c805`，codex-review.md `506154218b25c5f4bf677f87df32af9c0e82c404d3a264b2c40b24e51b8bc0b2`。
- supp claude PASS (P0=0, P1=0, P2=2)，codex PASS (P0=0, P1=0, P2=0)。SHA-256 request `9a712ada4bdfec607fe5fad4508bd2c6e2b9a69738495da4d82800a96f363e12`，claude-review.md `a63617f8b89a7469eee698debefc733f8e334a6a15d0c7b263dfb1297b876969`，codex-review.md `4322c486e5cceb523d7828935ef760d361f5865a33d5f359d93b4ed7133bf1ec`。

2026-12-23 11:26:43 UTC，前滚隔离双审（摘要为 SHA-256）。

- 05 技术边界。输入 `ad5faa46b3e9ecb00c7aef621135d6d38325ec7e7f3aab5e1345f407683959c8`，claude PASS (P0=0, P1=0, P2=3) `30c9ee34399e9a551e3bb6b8a95e88051fa565dd2026616483f1d1be8c2a807c`，codex PASS (P0=0, P1=0, P2=2) `695d070f9053fc27b4281bed544374ca133cc110a153086e937446732371bd67`。

- 条件预审首轮。输入 `ae4736de5156e0893b2ed9fb17a4a8cbe2ed87269d6420d1c6cacf8e4991338c`，claude PASS (P0=0, P1=0, P2=5) `c3ee9047c9fe5a73e45d893920947f9434ec75daf6a412e191fb4d7b59895eda`，codex FAIL (P0=0, P1=1, P2=1) `83cec35f7fd0426181d95884adf17d152023a35c0d4484c68ee2beb817ecf043`。

- 条件预审第二轮。输入 `12ab82918a35854127d03cbbc42cb9eaa4db3f3ad859cdae70ad41c48e3a03da`，claude PASS (P0=0, P1=0, P2=4) `11876a3d1123b020f0cbea861e6792ca18ccede969223bff4e8c5aacfe5e22bf`，codex PASS (P0=0, P1=0, P2=1) `c98734d142f4dfff3cf1558f88e8ce897eff8d4c45a88ee00ea37506509dcabf`。

- 共同代码 A/B 与实现。输入 `cade24bcad84df58ba9c7a48c16ac80ceb41ab1a81f81724af7572f97a797d30`，claude PASS (P0=0, P1=0, P2=0) `ad7852e6b979905355b4c511776a881e7e59e09d4e9afb47c2802bd3015fd5de`，codex PASS (P0=0, P1=0, P2=0) `c9538a4ae6a5ae09d23ce03e67ff075569f97623012f0df1edd346725e2a35c2`。

- 配对标签间隔保护及说明。输入 `6e07f9d3f86ad7a057e9be058e8f411c5c59a17b14a68da63331aa590d24230d`，claude PASS (P0=0, P1=0, P2=2) `3ca8da48c2efa9a5b32d0e013b3c618d4ae0a7bf11f4f79d98b3ff20b0f4a3c4`，codex PASS (P0=0, P1=0, P2=1) `3b621c409747c3840c340eb1ae2a747b3c207abed98c498018210cb630a3f736`。

- 超时表述澄清。输入 `dce42a1d6a80d5286fb3b33a10a8766f4299b611b242979621ccce95c08b4221`，claude PASS (P0=0, P1=0, P2=2) `3e88eba3c8bc3edd8ab5db40cef0d4893a2c0872e4794c66fad7f9130f8e66bf`，codex PASS (P0=0, P1=0, P2=0) `f093980b23c4b45be3d2f5276d450241993d9f6f3703396865f1cbc5b0eee304`。

Codex 接受各轮 P2。首轮另一版本移交条件有误，次轮纠正，用户已选择仅保留 0.45.14。明确包名、版本特批、顺序及用例耗时，V1b 单独保留差异。原始失败未核销，精确 Linux 结果是关闭前提。

## 实施证据汇总

2026-12-24 03:52:20 UTC 例行状态同步。FIX-KRD-03 实签 `e5253999c73d07397aa066df6c0c816fcc178085` 的 51243081833/1 保留失败记录。经授权，FIX-KRD-05 实签 `94791da1fc15f93b03dd8d2b1e86e5a4d062db01` 以同一未打标签版本前滚，通过后覆盖 03 及其成员 01、02、04，五卡均完成。DEP-FIX-01 至 05 与 DEP-KRD-FIX 闭合。下文的阻塞及待交接记录均为各阶段快照。KRD-18 实签 `702a42fd00c04bc2fa744e259d1dc2b2170080a8`，`repository-gates.yml` [main push 51465583054/1](https://github.com/gitmono-dev/mega2/actions/runs/51465583054/attempts/1) 的 Linux repository gates（159041567220）在 2026-12-24 03:52:16 UTC 已观察到成功。

2026-12-23 23:38:02 UTC，继原计划 19:52:22 UTC 首次复查后，签名前再次独立复查 0.45.14 发布与 D。FIX-KRD-01、02、04 及原定合并发布点 03 由 05 前滚覆盖，实际发布标签指向 05。三笔实签成员的父链、DCO、签名头和受审内容已逐一复核。03 合并的首父为 `5b6d888834ee8d353a76c2a6acaa287d7165beac`，次父为 `da3724a936afbb4bf11c51531f0e9a4029b7ad3f`，树 `fd2b107cab27b264f2c8c93daf90d4a6371af217`，首父 0.45.13 至 0.45.14 一次升版，锁文件刷新后与次父完全相同。整合相对次父只改变三份记账文档、Nextest 配置与测试。nightly fmt、全目标全特性 Clippy、两项构建零警告，加载 .env.test 的全量测试 4323 通过、零失败、3 项既有忽略，OpenAPI 两形态 200，临时栈均删除。

05 经用户批准仅改测试夹具和三份计划文档。不再升版，父提交 e5253999 的主干门 51243081833/1 保留为失败。05 树 6d5726051b895f2ab69dbbcd15a05c66b9f73d25，签名头、DCO、四文件写集、版本文件零差异已核实。全量 Nextest 4323 通过、3 既有跳过，独立 traces 16 项通过。正式 C 全量 cargo test 4323 通过、零失败、3 既有忽略。nightly fmt、Clippy、双构建零警告，两份 OpenAPI 均 200。各隔离栈均已删除。两仓本地先核标注对象，再串行推送并逐仓复核。

- [mega2](https://github.com/gitmono-dev/mega2/commit/94791da1fc15f93b03dd8d2b1e86e5a4d062db01) `94791da1fc15f93b03dd8d2b1e86e5a4d062db01`，[main 51363600840/1](https://github.com/gitmono-dev/mega2/actions/runs/51363600840/attempts/1) 的 Linux repository gates（158689979773）成功。标注对象 `bba6094287254c0157ff78abbb2219b50fffb9fa` 解引用匹配。[人工 Release](https://github.com/gitmono-dev/mega2/releases/tag/v0.45.14) 已发布，正文 SHA-256 `b32750dc30ebd84565319f470c8741ee9a489a04bf53b21fd096c1c0477d57b5`。[Docker 51420539670/1](https://github.com/gitmono-dev/mega2/actions/runs/51420539670/attempts/1) 含 release-gate，4 项全部成功（158887688136、158888007405、158888007493、158897897776）。

- [分支部署 51363600866/1](https://github.com/gitmono-dev/mega2/actions/runs/51363600866/attempts/1) 成功。

- `genedna/mega2@sha256:8c28af231e63cf8854d7b2498d7fcae416d404e6ce00125938e5c6580de7f44b`（linux/amd64、linux/arm64）

- [megaui](https://github.com/gitmono-dev/megaui/commit/10fcde2bd82e54f432dd018dd5f3c056cdaf91ea) `10fcde2bd82e54f432dd018dd5f3c056cdaf91ea`，[main 50929303197/1](https://github.com/gitmono-dev/megaui/actions/runs/50929303197/attempts/1) 的 quality（157217303143）成功。标注对象 `1b032e8ebc4910f575214236c74f9823c3e9a8fc` 解引用匹配。[人工 Release](https://github.com/gitmono-dev/megaui/releases/tag/v0.45.14) 已发布，正文 SHA-256 `e57be6b629025c8700a85f26ad10794e93bab384846e9bffc489e5d4d610ea41`。[Docker 51420599474/1](https://github.com/gitmono-dev/megaui/actions/runs/51420599474/attempts/1) 含 release-gate，8 项全部成功（158887892506、158888058572、158888058601、158888058663、158888058672、158888058675、158888058865、158890345159）。

- `genedna/megaui@sha256:6ed6b857ec76c8575be5249451f5d854a4d76f76745ec4110039e3acab501c0c`（linux/amd64、linux/arm64）

- `genedna/megaui-db-init@sha256:5d8be159d7bc589f6515c0f7a997449d3786656731ad86fc0fcb117d1d90b629`（linux/amd64、linux/arm64）

- `genedna/megaui-collab@sha256:6f58eb8d807474378b8579c84067681baa381ea02417f996a7d7e9666cb02c9f`（linux/amd64、linux/arm64）

2026-12-22 08:07:51 UTC，FIX-KRD-01 在索引树 ac92419a2be4ef1664de98a6b4e926ff92da75e6 复核仅有租约授权历史时拒绝确认、拒绝无副作用、完整清单与空库正常路径，含看门狗的六项 VER 逐一执行，均为一项通过、零失败、零忽略。仅加回归的隔离副本退出 101。fmt 与全目标全特性 Clippy 通过。清理 5 个容器、3 个卷及 1 个网络。原单卡六项结果未替代本次重验。

2026-12-22 08:09:36 UTC，FIX-KRD-01 ER-05 实现双审。输入及报告 SHA-256，输入 `1c3903d76ef244a25cf301ddf868fe5ed3ec692660b9962dde218e9f74a97dfc`。claude PASS (P0=0, P1=0, P2=3)，报告 `7b9de2e121beff0e796cfd97a8e5c3d5778c5f90c5905a5d546e1502bbd66499`。codex PASS (P0=0, P1=0, P2=1)，报告 `b8896de5069ca47768aa2248049e8f7ae6c9d4287250ecd0a5f9509ac4cbdde0`。

Codex 接受并落实两份报告全部四项 P2。修正授权历史与空库的表述。失败副本为 bbfb9b85 加唯一测试补丁，补丁 SHA-256 为 `7584186cb58de2866a05c460ac0e852b3ac2c60e677349d59b6c0919b2541688`，1734:46 的 unwrap_err 收到 Ok，0 通过、1 失败。上述索引树为重验快照，之后仅更新三份文档，签名前按 SHA-256 核实两份 Rust 字节不变。历史评审对独立审查隔离，正式文件保留原记录。

2026-12-22 08:10:05 UTC，FIX-KRD-01 签名本地提交 `7f1eb3b88d3f46e6f8f1bc3b29b2e44fa22356f9`，父提交、树、写集、gpgsig 和签署行已核，未推送。

2026-12-22 08:24:20 UTC，FIX-KRD-02 在仅提取原默认连接并增加对照的未发布索引树 4e2689400e15cf69b5da483746710ba3a586f322，VER1 含 SET 的管道响应在 780 ms 暂停时触发 control SET: timed out（退出 101）。仅将测试辅助连接响应预算设为 IO_TIMEOUT 后，未发布索引树 4f0e13ef6fc13aeac2bed754ca104303581e5305 上 VER2 和 VER3 均退出 0，各 1 通过、0 失败、0 忽略。对照核实写入响应、值及 PEXPIRETIME 不变，原六种退出路径和 29 s 外层时限保留。三次均复核无残留容器，未操作其他并发测试实例。fmt、全目标全特性 Clippy 通过。

2026-12-22 08:25:49 UTC，FIX-KRD-02 ER-05 实现双审。输入及报告 SHA-256，输入 `316b670f16a7556c4671df81f8fcfb148c50643c9cd3b4a4363d02a1179d794f`。claude PASS (P0=0, P1=0, P2=1)，报告 `b9f368f8f54d9b17208806f4ec50243496d74a69954248b41f18ea53b8fa0204`。codex PASS (P0=0, P1=0, P2=1)，报告 `615cc9589415391696ebd63fdc602b6cf93c422b5f35d52864c728dc8ffe6c31`。

Codex 接受两项 P2。此次 VER1 的错误来自含 SET 的整条管道，独立 SET 的归因依据是 REL-01 记录的对照，不能从管道错误判定单条指令。保留 Redis 端显式 PAUSE、两条响应断言、值和绝对过期时间核实，不引入依赖宿主调度和驱动默认值的额外本机计时下限。后续调整 Redis 驱动版本须复核延迟对照的区分能力。lost 的 29 s 父进程限制、23 s 取消等待和 30 s 槽期限保持原值，控制写和取消等待的预算合计 27 s，父进程限制持续约束整个用例，原生 Linux 门仍须成功。

2026-12-22 08:26:16 UTC，FIX-KRD-02 签名本地提交 `eca1d41b782a3b553d0816c0e3440019355e7a48`，父提交、树、写集、gpgsig 和签署行已核，未推送。

2026-12-22 08:26:52 UTC，FIX-KRD-03 VER1–8 按原始对象核对两笔实签提交的签名头、DCO 与唯一父链，逐次比较 Cargo.toml 及 Cargo.lock 差异为零，并与基线按字节核对。VER9、10 在两仓比对 v0.45.13 至各自 HEAD。包含大文件的逐对象差异摘要 SHA-256 为 mega2 39 文件 `e92cb175c6d8d41b71b14c5e086fc1cef463180890068bd3d460329abaaa3e63`、MegaUI 11 文件 `214bb9d1837d932c7e9be991ac5c76e11df8eb7656f774539ddd5bff0c8075d9`。现有部署升级要求见兼容章节。上游迁移新增表及回填，不删旧数据。认证收紧、配置与依赖升级、会话服务切换和发布脚本兼容调整已纳入审计，两仓 patch 可用。在两仓根目录各执行 `node --test .github/scripts/release-gate.test.mjs`，mega2 62 项、MegaUI 78 项通过，均退出 0、零失败、零跳过。VER1–8 的 HEAD^ 和 HEAD 分别冻结为 `7f1eb3b88d3f46e6f8f1bc3b29b2e44fa22356f9` 与 `eca1d41b782a3b553d0816c0e3440019355e7a48`。实际版本 C/D 须在实现审查通过后执行。

2026-12-22 08:31:19 UTC，FIX-KRD-03 ER-05 实现双审。输入及报告 SHA-256，输入 `04734ff50b15a139674d324802ec8195debe89255033a0f86caf981367c5c7dd`。claude PASS (P0=0, P1=0, P2=2)，报告 `d0e4e1ec369e06e02f3659f068de3b401e627040ba30031f106eca9991e6c94f`。codex PASS (P0=0, P1=0, P2=1)，报告 `c81108269c049299e6a58d0cf147cf6f1a9801fd555d89d4161a355b21527be2`。

首轮 Claude PASS（P2=3）、Codex FAIL（P1=1）。次轮 Claude PASS（P2=2）、Codex PASS（P2=1）。Codex 接受并处理各项意见，补齐脚本实测、升级前 ACL 检查、默认 epoch 和上游会话映射限制。首次文字替换未覆盖完整原句，次轮仍检出。现已检查实际说明与评审输入均明确先停写、排空，再备份和迁移，迁移后只前滚。VER9、10 的对照终点分别为 02 的实签提交及 MegaUI `10fcde2bd82e54f432dd018dd5f3c056cdaf91ea`。差异摘要按两仓各自 libra diff --name-only v0.45.13 HEAD 输出顺序，逐一读取两端完整文件对象，缺失按空字节，以 Python difflib.diff_bytes(unified_diff) 保留原换行、上下文两行、前缀 a/ 和 b/ 拼接补丁再计算 SHA-256，含大文件。全量文件名按两端 ls-tree -r 交叉比对。

第三轮 Claude 两项及 Codex 一项 P2 由 Codex 接受。VER9、10 的起点分别是 mega2 `4ca858978e395f8a7481cb5bf76f0b6c5dfc14cd`、MegaUI `983d89a16f82d9cf5ac217f6e5869e9922718c1c`。A 为版本与发布脚本核查，B 为成员链及聚合守卫审计。发布点在审查时仅三文档，Rust 与 02 相同，未新增独立代码表面，版本变更后重跑完整 C。发布说明按源码将错误名称精确写成 `snowflake_history_bound_required`，最终说明发布前再审。

2026-12-23 00:02:44 UTC，FIX-KRD-04 VER1–8 在 02 加本卡四文件的候选树 a9c6326b1c09a720218ef71be5981d1e1e282e93 及 da3724a9 加两测试文件副本执行。
local 3592 kept 69 pg 3 exclusive jupiter::redis::snowflake_worker::tests::k8s_readiness_cross_db_single_worker pg 2
projection 3724 kept 69 pg 4 exclusive jupiter::redis::snowflake_worker::tests::k8s_readiness_cross_db_single_worker pg 2
Nextest 0.9.143 两侧分别七项、八项全过，逐一核实 PASS 名称和总数。跨库分配占 pg 两席，四个独占规则覆盖本地三项与整合四项。原规则未计入实际 PostgreSQL 使用。生产时限与断言不变，不能据此推定宿主延迟来源。01 的六项聚焦检查再验通过，包含 02 原看门狗退出路径。nightly fmt、全目标全特性 Clippy 通过，无警告。整合首次仅备 PostgreSQL，调度夹具在 jupiter/tests.rs:1101 连接 Redis 被拒（7 过 1 失败），未进入协议断言。改用完整服务栈重跑八项。两次临时 PostgreSQL 和各回归栈均已删除。

2026-12-23 00:04:11 UTC，FIX-KRD-04 ER-05 实现双审。输入及报告 SHA-256，输入 `ed6ad429b12287ab8e2ec7f84e1b651337a5fd543da620f14fec5656cb8060cf`。claude PASS (P0=0, P1=0, P2=4)，报告 `6b8919509400d7c88853aae8f5a434754bcaf297c115f15b0d4753bc4593fb82`。codex PASS (P0=0, P1=0, P2=1)，报告 `f73617221669f72c277c6d651633903ffd78abffaf3af7ad0b36de1f5be8312f`。

Codex 接受双方 P2。前后库测试集合及非目标分组由 03 VER3–5 独立核验，已保留两端逐项输出。配置注释中的统计为历史测量，本轮实测见上述记录。独占协议回归耗时 431.692 s，Linux 实际结果仍为必需。聚焦六项与首次缺服务失败记录的 SHA-256 依次为 c5985a3de4d2eb868b1fb4342312bef51362a0b4be2b106ca9d3c46a3574fbde、0075d89d3afccdaabad363d06f3f0554b9f2c11551e7d65285288c6317862ebe。补入记账输出时遗漏的候选树 ID。

2026-12-23 00:04:49 UTC，FIX-KRD-04 签名本地提交 `5b6d888834ee8d353a76c2a6acaa287d7165beac`，父提交、树、写集、gpgsig 和签署行已核，未推送。

2026-12-23 00:04:49 UTC，FIX-KRD-03 交接后重做 VER1–12。pg=4、重试=0，3592 与 3724 库用例清单各自不变，非目标组零漂移。成员实签、DCO、父链、写集、对象摘要分别重验，首父链相对 bbfb9b85 两版本文件未变。次父十一笔线性链一致。Libra 预演 `79a2818d3ee412f1a06cb3ff22130a03dfcccdc5` 唯一冲突为 redis/mod.rs，远端清单严格包含本地。两份测试文件直接读取预演对象，比对受审投影成功。原失败树不作为放行依据。

版本审计起点均为各仓 v0.45.13。逐路径按上述双端完整对象差异算法，mega2 至 da3724a9 共 124 文件 `d2ba965d2f9476e63c75f0617acaf94c6c08dec6e6f4c8e4603190b4c9766f4a`，另审计首父的测试与清单。MegaUI 至 10fcde2b 共 11 文件 `214bb9d1837d932c7e9be991ac5c76e11df8eb7656f774539ddd5bff0c8075d9`。产品及运维差异分五组双审，MegaUI 计划索引和历史记录独立核对。以下均为 SHA-256。

- 配对界面、配置、文档、版本与门禁。输入 `68c0bc28ae28e4863feee1a2f86eab403ce31605f1f4dd96f18f73ed4bbc833b`，Claude PASS (P0=0, P1=0, P2=4) `81423c498741a0146698071c57f76b6c247a23a5f1c2bf3bb59a3796d0fa4108`，Codex PASS (P0=0, P1=0, P2=1) `514fd774566a02492b6cad2fa8dce3ec6d874efe0d60d0f9b2460aaf7317b9b7`。
- HTTP、鉴权、后端能力。输入 `65494fc2a10890a71069c2c6482d81a1874d29ec442fe5d0d62727f8f091e242`，Claude PASS (P0=0, P1=0, P2=4) `e2b20ff751e6b90b38ae427e75fb55c10dbe9b901b6c630e7725890b1559688a`，Codex PASS (P0=0, P1=0, P2=1) `c9413320e368d617533c13b9c123daaa6ed5ebde07398b04d3a241069ce1e188`。
- 快照、标签与传输。输入 `d28e39fa040b5893df7b1c363980b65476619ec4cb4daaf4b79cb9e8ac27f071`，Claude PASS (P0=0, P1=0, P2=3) `37399d3f3e1e382e5708e3960d87b1e73dce1c4ec19b0540de967ca3f6d1d0d7`，Codex PASS (P0=0, P1=0, P2=2) `abc7d02c21310aaa793a29d085ab2fe0be218d11dc8217f6f631bf027fdd3f73`。
- 迁移、租约、持久化与回收。输入 `7049168f3b8ef991f07e462c902661eaa4d5dc4adac55ad1cfe7dff57088fbf3`，Claude PASS (P0=0, P1=0, P2=3) `b033ce7693b13aff199e7a373781472532d396dc8a3e6d12f6ce5ecfefd483ed`，Codex PASS (P0=0, P1=0, P2=2) `c5eb0d31d8dbf6734e883731ac16e3edba4bfffa8c875921d777b2c2ca7b7f03`。
- 存储、发布队列与兼容。输入 `4cea5cf4ed4ee351223fbe966ab6cd5f5869f94d4571bfd2fdc6815930fb4880`，Claude PASS (P0=0, P1=0, P2=4) `f4294fefd005c06906b34288ff18f1d1b4e36960ed99fd785ea96c5dc2818e1e`，Codex PASS (P0=0, P1=0, P2=2) `7249ef76f8184f1416d384ec32a3d6385ceed3aeff5920531a1b0a41b39d42ca`。

Codex 接受各组 P2。patch 仅适用于服务成对停机升级，无跨版本滚动、源码结构体构造或降级兼容承诺。新增五项迁移，先排空停写并备份、在备份副本检查指纹与回填正值，核对旧合并回执，再由单一迁移者执行。000400 和 000500 不可逆。审计 ACL、令牌和授权代次，重取租约，核实精确 Range。写入 fencing、组合租约、标签保护和共享 Git 回收必须另按 交接树的 MST/2 手册 docs/operations/mst2-rollout.md 审核启用。仅安装不表示已完成这些运维审批。默认派生数据回收范围不扩大。现有会话显示和重放限制由人工说明披露。接口及配置的部署限制、回退边界和配对策略按说明复核，两仓承接既定 patch。发布说明 SHA-256 mega2 `1c3866dd562eaa6359744175d2fd3fe082a26b9b20cffbb73b86d56fbdee179a`、megaui `e57be6b629025c8700a85f26ad10794e93bab384846e9bffc489e5d4d610ea41`。

2026-12-23 00:06:53 UTC，FIX-KRD-03 ER-05 实现双审。输入及报告 SHA-256，输入 `23a5c3c5a3ea79ee30e5c55aeee35417a1b0b53f578a5167b52edc2be87c91f3`。claude PASS (P0=0, P1=0, P2=4)，报告 `8e27899274fb4d261e31daa466ef58108ac5df5877743fc8b60bebb3b7229ec6`。codex PASS (P0=0, P1=0, P2=1)，报告 `de8820afe014e52a9cbb482da4db37a64baa17c9298884a6580fcb791de75f23`。

Codex 接受 P2。预演已机械核对唯一冲突路径，正式合并按次父保持业务清单，冻结后核对全树。发布脚本均从绝对路径启动，第二个标签推送前补查首仓标签、两仓 HEAD、质量门与配对标签缺失。已推部分不得移动。说明小修须另审，未改前保留当前已审版本。两仓本地 release-gate 脚本分别 62/62、78/78，均无跳过。C/D 尚未完成。

2026-12-23 11:26:43 UTC，05 VER1–4。e5253999 之上，受测单文件差异树 `8838ff1b401ee81e1d9198945a40e3ab0fb462a4`，唯一 Rust 文件 SHA-256 `5e31719b5a5b183c7341999ac2a8a1cf8682a3038e5b5a2dc15e2e995d42bd2c`。只改一个测试的初始租约申请，32 个请求与全部断言均保留，版本文件无差异。加载 .env.test，Nextest 0.9.143，协议对照 405.255 s，过期保护 5.020 s，两项通过，临时 5 容器、3 卷、1 网络已清理。fmt、Clippy 与测试构建无警告。全量 Nextest 4323/4323，44 项慢，既有跳过 3，一次非目标 attach_replay_preserves_v1_payload_and_checks_wire_intent 的 LEAK 提示。当前仓库未设置 Nextest 单测终止阈值，Linux job 总限 600 分钟。本机通过不证明 Linux 结果或延迟来源。

2026-12-23 11:29:17 UTC，05 ER-05 发布前复核与人工说明。输入 `6ebaddbc7461c9ff3c70aa99fc05ea61e4e03c75c7d99c4e91a8a1e01f9d0738`，claude PASS (P0=0, P1=0, P2=3) `1a9131c80bf087d5066b875ace2347242cdbb819168502c7ec3d989a2b7884b8`，codex PASS (P0=0, P1=0, P2=1) `466422e203d112fec806b38c3bf6e72ea2f2644e5e8fd01f6759dcb84f6ad09b`。

Codex 接受 P2 并分开披露失败。Linux 较早一轮为 LeaseExpired，e5253999 仅证实瞬态重试耗尽，既有诊断不记录末次状态码。重试确为 600 次，每次 250 ms 延迟，不能据此断言总耗时仅 150 秒。未修改重试实现。此前时间为登记时间，定向回归结束清理于 08:38:27 UTC。全量 Nextest 11:19:24 UTC 结束，无关队列用例额外 20/20 通过，LEAK 原因未定。seam 16 项全过，11:25:43 UTC 后核实 5 容器、3 卷、1 网络删除。最终说明小修 Claude PASS（P2=2）、Codex PASS（P2=0），P0/P1 均为零。下列 SHA-256 依次对应输入、两份报告、mega2 和 megaui 说明。
- `3950c74e23043bc8154966f4f86cf33dd8faf48394a18d37ee5fe7db92ff334e`
- `d50d7c5d560138455a44556269f27bcb74ac11484ae8e31eeadb2b231d07bc5b`
- `f02d9ce188c47e3df6167bbfdd6c024b9048bf3e918a1f9f21408b66fc27e58d`
- `b32750dc30ebd84565319f470c8741ee9a489a04bf53b21fd096c1c0477d57b5`
- `e57be6b629025c8700a85f26ad10794e93bab384846e9bffc489e5d4d610ea41`

## 完成判据

- [x] 前滚发布实签提交的 main push 质量门及分支部署成功。
- [x] 两仓 v0.45.14 标注标签、人工 Release、镜像和全部 D 通过核验。
- [x] 移交 KRD-18。先在原计划的三份文档登记结果，再由例行状态同步回填本卡 SHA 和终态。

## 修订历史

2026-12-22 07:33:04 UTC，第二轮后更新有效判据及 KRD-18 一次性补充，按 8+4 个验收判据及 5+7 个验证门登记。

2026-12-22 07:37:30 UTC，登记 ER-10 独立修复及终止链一次性补充。

2026-12-22 07:49:27 UTC，切换为 REL-01，取代单卡发布结论。01 和 02 各自重验且仅本地提交。03 统一承担实际版本 C/D。此前对 01 的评审只适用于原范围，不代替本轮双审。KRD-18 V1c 纳入两笔无版本变更成员提交。

2026-12-22 08:09:36 UTC，FIX-KRD-01 完成本地重验与 ER-05，结果见实施证据汇总。

2026-12-22 08:25:49 UTC，FIX-KRD-02 完成本地重验与 ER-05，结果见实施证据汇总。

2026-12-22 08:31:19 UTC，FIX-KRD-03 完成本地重验与 ER-05，结果见实施证据汇总。

2026-12-22 23:43:36 UTC，按用户交接更新 04、03 和 KRD-18 双亲校验。此前 03 结果仅保留历史。

2026-12-23 00:04:11 UTC，FIX-KRD-04 完成本地重验与 ER-05，结果见实施证据汇总。

2026-12-23 00:06:53 UTC，FIX-KRD-03 完成本地重验与 ER-05，结果见实施证据汇总。

2026-12-23 11:26:43 UTC，登记 05、ER-10 前滚及用户授权，KRD-18 以 05 为唯一收口父提交，保留 e5253999 的双亲核验。

2026-12-24 03:52:20 UTC，完成前滚实签结果与 KRD-18 终态同步。版本保持 0.45.14。
