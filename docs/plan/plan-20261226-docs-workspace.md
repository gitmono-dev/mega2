# Doc 工作区与双仓 v0.45.16

## 发布分组与并发窗口

REL-01 · G-12 · 2026-12-26 UTC 用户指令

> 改为 #mega2/templates 标签，把 desk 的样式对齐 Roamresearch 的 desk 样式，Link Graph 样式对齐 Roamresearch graph 样式，包括 Graph 默认是工作区的 100%， 然后把延期开发的计划都进行完成，最后和 mega2 一起双门发布 0.45.16

> 还要包括 Imagine 和 Shared with Me，全部完成后再发布

2026-12-27 UTC 补充指令「请继续排查并修复 mega2 的 k8s_readiness_snowflake_join_leases 测试失败问题，全量测试通过后，和 megaui 一起双门发布 0.45.16。」REL-01 同步追加 FIX-DW-01，由 DW-10 一并覆盖。

唯一发布点 DW-10，Task type=release，Version increment=patch +1，Release write set 为 Mega2 的 Cargo.toml 和 Cargo.lock，MegaUI 仅与同名标注标签同步。两个既有 main 基线为 MegaUI 2574307、Mega2 18de7cd。授权范围为本轮 Doc、关联的设置与界面修复和双仓发布。排除无关改动。所有成员均在不推送窗口内，版本号与发布写集均为 N/A，Release boundary=plan release child of REL-01，C/D coverage from=DW-10。按表逐项校验、审查、精确签署。全部成员完成前不得推送、打标签或发布。全程单一发布者串行执行，禁止强推。

## 修订与审查

2026-12-26 16:16:20 UTC · v0.1 · 在既有本地工作后登记，原始修改均未提交或发布。逐项重核已有代码和验证结果，不追认未执行的验收。计划审查检查成员依赖、明确的数据保留策略与同版本单次发布边界。代码和最终验收单独记录。

## 成员及验收

| ID | 类型 | 工作范围及验收 | 依赖 |
|---|---|---|---|
| DW-01 | implementation | 搜索输入框、快捷键样式、普通设置隐藏 Bot Grants，保留底层 API。核对导航测试及样式 | 无 |
| DW-02 | migration | 文档生命周期、90 天保留、块评论、分享及来源块回填，PG 验证恢复冲突、权限与过期 | 无 |
| DW-03 | implementation | 账号偏好、每日模板及日期解析。既有文档不可被模板覆盖 | DW-02 |
| DW-04 | implementation | 月历、日记流、任务与日期跳转。验证闰日和协作保存 | DW-03 |
| DW-05 | implementation | Desk、Graph 与 Doc 入口。核对工作集恢复、图谱尺寸及导航 | DW-03、08 |
| DW-06 | implementation | Imagine、账号内置扩展和间隔重复，验证子树白板保存与复习状态 | DW-02, DW-03 |
| DW-07 | implementation | 大纲移动、协作收敛、序号、格式、代码块、分割线及撤销，验证 Yjs、Lexical 及浏览器操作 | 无 |
| DW-08 | implementation | 归档格式、附件、反向链接原地编辑与快照边界，验证迁移及权限 | DW-02, DW-07 |
| DW-09 | docs | 复核 32 条 DEFER-RN、跨模块验收、文档和索引。无独立发布 | DW-01..08 |
| FIX-DW-01 | implementation | 共享 Snowflake 恢复夹具历史数据与失败分类 | DW-09 |
| DW-10 | release | 双仓唯一发布及远端结果 | DW-09、FIX-DW-01 |

## 执行与恢复

每个实现成员 A 运行相关单元、契约或隔离浏览器用例，B 核对受影响包的类型、构建、lint 和依赖边界。文档同步在 MegaUI docs/implementation/document-page-features.md、bot-delegated-api.md、E2E 目录和计划索引。Mega2 无运行接口、环境变量或配置变更。C 先完成 MegaUI 最终树全门，再核对 Mega2 补丁升版并按 AGENTS 执行 nightly 格式、全特性 Clippy、加载环境的全量测试及两项构建。逐提交核对签名、DCO、远端引用。D 复核最新 main 的 ci.yml 和 repository-gates.yml；双仓本地验证标签，再顺序推送并验证两个远端标签，发布手写说明，检查双方 docker.yml、release-gate 及部署结果。发布前问题停止并在源头修正。已公开变更只前滚，不重写已发布引用。远端门未闭合不能报完成。

## 评审结论与修订记录

2026-12-26 16:33:46 UTC · v0.2 · Codex 计划复核 PASS。G-12 使用本地成员窗口。基础数据库先于读写入口，生命周期清理由迁移和服务共同负责。已有删除记录在 0045 执行时起算，手工永久删除需要作者确认。Imagine 大纲与块图分开存储，扩展仅限已审内置类型。范围复核依据 MegaUI 的 plan-20261126-docs-editor-input-backlinks.md，保留原台账的历史判定。没有独立推出其他功能版本。

## 实施写集与兼容性

路径以 MegaUI 为根。W 为 apps/web，D 为 W/app/[lang]/workspace/docs，C 为 D/components，U 为 packages/ui/src/content/editor，E 为 packages/engine/src/services/docs。各成员在同一次提交同步本仓本计划、plan-status.md 与 README.md。跨模块测试与用户手册由 DW-09 汇总。未新增环境变量或需用户配置的部署参数，各卡的配置指南、env.example、.env.test.example 及双语根 README 均无变化。

| 成员 | 实施写集 | 文档与兼容影响 |
|---|---|---|
| DW-01 | settings-nav、command-palette、mega.css、navigation-readiness | docs/implementation/bot-delegated-api.md，保留直达和 API 的原鉴权 |
| DW-02 | packages/database 中 0045、journal 与 mega-docs，E 中 docs、workspace、comments、links 及 docs.test，packages/core/src/types、doc-copy，W/instrumentation | 新迁移先行，旧数据保留整期。回收站、块评论和共享在 DW-09 说明 |
| DW-03 | W/lib/adapter/handlers/docs、C/doc-query、doc-finder、doc-desk、desk.module、doc-extensions、D/calendar/days、U/plugins/templates、packages/i18n 对应词条、W/tests/unit/doc-discovery | 服务端处理账号偏好，接受旧标签，DW-09 说明日期解析与模板 |
| DW-04 | D/calendar 的页面和样式、C/doc-panels | DW-09 日历与日记，保持已有日期页面 |
| DW-05 | D/graph、D/page、C/docs-filter、docs-sidebar、doc-share-dialog、doc-library-list、D/trash、W/package.json、pnpm-lock.yaml | DW-09 工作台、全屏图谱、与我共享和恢复。保留显式协作者角色 |
| DW-06 | D/imagine、D/extensions、C/doc-activity、doc-views、doc-board、doc-utilities.module | DW-09 内置扩展、复习和白板，原块图不覆盖 |
| DW-07 | U 下除 templates 外的本次更改、reader-core、mega-outliner.css、packages/core/src/embed-subtree | DW-09 大纲键位、粘贴、裁剪序号。公开入口移除旧嵌套列表插入函数，仓内旧夹具仍走内部路径 |
| DW-08 | D/[docId]/page、C/doc-references、doc-transfer、doc-portable、doc-formats、W/tests/unit/doc-formats | DW-09 迁移格式、反链和历史正文边界 |
| DW-09 | docs/implementation/document-page-features.md、W/tests/e2e 的 workspace-docs-discovery.spec.ts、catalog/workspace-docs-discovery.md、TEST-CATALOG.md | 登记使用限制、部署顺序和跨账号协作验证 |
| DW-10 | Mega2 Cargo.toml、Cargo.lock，双仓本计划与索引 | 无额外接口变更，发布说明提示迁移顺序、公开接口和清除策略 |

## DEFER-RN 覆盖核对

| 原编号 | 功能及判据 | 验收归属 |
|---|---|---|
| 01、02、03、04 | 动态查询、属性表、模板子树复制、别名与命名空间。保留已有查询和标题语义 | DW-03、06 |
| 05、06、07、08 | 可编辑嵌入与多侧栏、反链筛选和就地编辑、未链接提及转链、历史来源块回填 | DW-02、04、08 |
| 09、23 | 多日流、月历、自然日期、日记和日期引用。翻月不建页 | DW-03、04 |
| 10、29、30、31、32 | 代码块转换、围栏和高亮、选区工具栏与复合格式、分隔线和代码旁图片 | DW-07 |
| 11、15、21 | 删除与协作失效、同名冲突恢复、永久删除和 90 天到期 | DW-02、05 |
| 12、22 | Markdown、Roam JSON 和页面树 EDN、批量与附件、浏览器打印 PDF | DW-08 |
| 13、14 | 交互图谱、看板、公式、图表、媒体、内置扩展和间隔重复。键盘折叠聚焦与待办、块评论、回应与版本 | DW-02、05、06、07 |
| 16、20、28 | 移除公开旧入口，缺正文快照停读，裁剪保留原序号 | DW-07、08 |
| 17、25 | 入向未链接提及复用已有限界索引和权限检查，逐条与选择性转链 | DW-08、09 |
| 18、19、24、26、27 | 批量缩进、移动、拖拽、选区删除复制、并发移动收敛、镜像撤销隔离 | DW-07、09 |

## Review log

2026-12-26 16:33:46 UTC · 初审发现路由兼容类型、Desk 操作名歧义、开关异步反馈、白板删除后读取、全篇与首块存储冲突及拖拽读上下文问题。分别补丁并复测。实际验收与最终审查分开登记。

## 实施证据

2026-12-26 16:41:43 UTC · v0.3 · 复核 PASS。按 DW-01、02、03、04、07、08、05、06、09 排序，优先提供日期助手、Desk 样式及列表使用的导出组件。此修订不扩展功能范围。

初始状态为 Lifecycle=in-progress，Acceptance=pending。当前状态见文末 DW-10 记录。

2026-12-26 17:10:29 UTC · 本仓承担 DW-10 与发布核验，DW-01..09 的实现、验收和签名记录在 MegaUI 同名计划。本仓产品写集只有包版本与锁文件。版本前预检 nightly 格式与严格 Clippy 通过。全量预检时 10 并发与多个本地隔离库启动重叠，PG 容器约 785% CPU。两项快照测试失败后中止该轮并清理其 10 个无连接临时库。限制 TOKIO_WORKER_THREADS=1、RAYON_NUM_THREADS=2、RUST_TEST_THREADS=3 后复跑 actual_warm_body_owner_cancels_never_returning_open_and_next_without_backend_release 和 mst2_fixed_warm_map_still_checks_map_indices_batches_and_http_lease 均通过（119.34 秒）。首次失败未取得完整断言输出，不据此确定根因。全量验收只认升版后同一组限制下的无筛选全套结果。计划签署不触发远端提交或发布。

2026-12-26 17:12:29 UTC · 双仓发布点 DW-10 · Lifecycle=in-progress · Acceptance=locally-accepted（A/B），C/D 未闭合。发布前审查 PASS。用户指定 v0.45.16，最近发布均为 v0.45.15，复核两个远端 main 仍与基线一致，两仓 v0.45.16 API 404。MegaUI 产品版本只以标注标签同步。Mega2 仅允许 Cargo.toml 中 mega2 包与自动更新的 Cargo.lock 同步升一个补丁版本。

MegaUI 本地签名和 DCO 核对通过。DW-01 14a26bb319eb、DW-02 c057b4e29310、DW-03 20e67274c15b、DW-04 33b808cc4249、DW-07 68ede417569f、DW-08 fbf51247ad40、DW-05 fa29e784b21d、DW-06 4104111751dd、DW-09 ef9685f7d719。DW-01..09 继承 DW-10 的 C/D。补丁前 A/B 验收为独立 PG、CI=true、单 worker 的 pnpm vitest run 4203 通过、5 项既有跳过、0 失败。隔离浏览器 discovery 40/40 及非协作 edit 4/4。单独复跑 85/85。类型与构建各 12/12，lint 13/13 含依赖边界，8 项原有警告在本次产品写集外。文档链接 264 条通过。占位、品牌、公开资源、凭据和许可证检查通过。MegaUI 的 0045 先迁移后启用新版 Web。双仓远端 CI、标注 tag 解引用、发布说明与镜像结果均待核实。

## DW-10 本地发布检查阻塞

2026-12-26 22:49:31 UTC · REL-01 · DW-10 · Lifecycle=blocked · Acceptance=locally-accepted（仅 A/B）。DW-01..09 仍依赖 DW-10 的 C/D，全部成员保持未发布。

Mega2 只修改包版本、锁文件和计划记录。0.45.16 候选树的 `cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`cargo build`、`cargo build --tests` 通过，未报告警告。两项构建使用 CARGO_PROFILE_DEV_OPT_LEVEL=1。全量门 `source .env.test && cargo test --all` 未通过。未修改测试、忽略项或超时阈值。

| UTC 结束时间 | 全量测试与诊断 |
|---|---|
| 18:07 | 缺少 MEGA2_IT_DB_ADMIN_URL，8 项失败。按 CI 补充进程环境并使用隔离 git-cli，PG 预检通过，下一轮库测试通过。 |
| 18:51 | 3 线程，integration_api_write_trunk 的 import_repo_remove_invalid_paths 报迁移锁失效。该项与 CLI 回环单测复跑通过。 |
| 19:46 | 2 线程，Snowflake 的 k8s_readiness_cross_db_single_worker 和 k8s_readiness_reserved_window_sequence_overflow 失败，串行复查 2/2 通过。 |
| 22:45:36 | 1 线程，TOKIO_WORKER_THREADS=1，RAYON_NUM_THREADS=2。至中止共 4140 通过、1 失败、3 既有忽略。integration_k8s_readiness 为 47 通过、1 失败。其后 12 个集成目标未运行。 |

失败用例 `k8s_readiness_snowflake_join_leases` 在 SharedRecovery::new 的 owner.recover 阶段触发 Mega2 tests/integration_k8s_readiness.rs:1713 的 `cutover failed`。断言只说明子进程未成功退出，无法确定服务或代码根因。22:46:24 UTC 单独执行 `cargo test --test integration_k8s_readiness -- --exact k8s_readiness_snowflake_join_leases` 通过（26.60 秒）。不得合并不同轮次结果代替全量门。

ER-10 默认上限 5 次、总计 30 分钟。Snowflake 相关失败复核及后续串行验证已超过时间预算，停止自动重试。升级对象为 Mega2 Kubernetes readiness / Snowflake 维护者。恢复需获取脱敏的 cutover 失败原因，确认服务状态，独立代码缺陷须另立 FIX 卡。在新验证窗口对最终树重新执行完整 C 检查，全绿后方可继续双仓发布。独立 git-cli 容器、网络及测试目录已清理，保留本地联调服务。

22:48 UTC 复核远端 main 仍为 Mega2 18de7cdc、MegaUI 25743070，最新发布均为 v0.45.15，两仓 v0.45.16 标签查询均为 404。未推送分支或标签，未创建 GitHub Release 或发布镜像，远端质量门和 D 均未执行。

2026-12-27 00:25:41 UTC · v0.4 · 用户要求继续排查修复后双仓同发。新窗口先处理 FIX-DW-01 → DW-10，唯一发布者 Codex。ER-03 G-01..13 复核 PASS，REL-01 按 G-12 增补同一测试夹具的一张修复卡，不新增发布点，无并行写集。保留尚未提交的 0.45.16 候选版本，修复不含版本改动。

FIX-DW-01 · Task type=implementation · Lifecycle=in-progress · Acceptance=pending · Release boundary=plan release child of REL-01 · Version increment=N/A · Release write set=N/A · C/D coverage from=DW-10。Implementation write set 为 tests/integration_k8s_readiness.rs、本计划与两份计划索引。Docs and compatibility impact=N/A，限测试数据及脱敏诊断，不改变线上 CLI、时间校验、锁或租约策略。

验收为共享恢复的历史上界不依赖两个系统的相对时钟，既有租约拒绝与原值验证全部保留，失败只输出许可类别。A 运行 join 全组与时钟、脱敏验证，B 运行格式和严格 Clippy，C 由 DW-10 对同一最终树执行无筛选全套与两项构建。新窗口暂时错误按 ER-10 指数退避，至多 5 次且总计不超过 30 分钟。

2026-12-27 00:29:15 UTC · FIX-DW-01 · ER-03 修订复核 PASS。保留 G-12 的单行为轴与原写集。首组 9/10，join_leases 在共享恢复准备阶段复现 exit 1，脱敏分类为 Snowflake worker lease unavailable。改为固定历史时间仍失败且未返回任一 clock 类别，撤销时间改动。验收改为仅对不跨重启的共享恢复场景复用 IssuerRedis::ephemeral，实际跨重启的 join_malformed 保留持久 AOF。验证仍含原租约拒绝、重启前后哈希相等、恢复时钟与脱敏断言，追加同参数的磁盘和 tmpfs 对照。无需修改生产阈值。

2026-12-27 00:33:43 UTC · FIX-DW-01 · Lifecycle=in-progress · Acceptance=locally-accepted · ER-05 PASS。复核 Redis 8.10.1 相同 AOF always、noeviction、独占容器，原来共享恢复对全部场景使用磁盘 AOF。并发编译时的独立实测为磁盘 1701 次写入中 10 次超过 500 ms、最慢 3526.2 ms，tmpfs 4000 次均小于 500 ms、最慢 209.02 ms。恢复的连接、INFO 和脚本共享 4 秒，磁盘延迟有明显干扰风险，本次旧错误未报告具体子步骤，不能断定唯一原因。修复复用 tests/common/snowflake.rs 的进程期 Redis，只有需重启的 join_malformed 明确传入磁盘实例。保留生产时间预算、时间上界、两种令牌拒绝及原值校验，未重试写入。错误仅报告进程状态及静态许可类别，未知信息不回显。

带 --test-threads=1 的 integration_k8s_readiness 定向组 10/10（含真实重启），恢复时钟库测试 2/2。另两次 --exact k8s_readiness_snowflake_join_leases 均通过，26.18 和 26.20 秒。nightly 格式、严格全特性 Clippy、diff 检查通过。DW-10 · Lifecycle=in-progress，A/B 已接受，C/D 仍待验。

2026-12-27 04:18:38 UTC · DW-10 · Lifecycle=in-progress · Acceptance=locally-accepted。用户要求修复 k8s_readiness_snowflake_join_leases、全量通过后双仓发布。REL-01 新增 Mega2 的 FIX-DW-01 → DW-10，签署提交 2fa9b4f42c343cd32f57cc34c7748a31943a87f4。MegaUI 本地实现和验收提交截至 09bb1999dce8ef632651f593be55cdd1201582e3，其后只补充计划证据。复核通过，未增加生产 API 或更改超时。

2026-12-27 00:35:34 至 04:18:08 UTC · Mega2 的 Cargo.toml 和 Cargo.lock 逐字节复核仅 mega2 0.45.15 → 0.45.16。nightly 格式、全目标全特性严格 Clippy、cargo build、cargo build --tests 均通过且无警告。source .env.test && cargo test --all 无筛选 25 个目标，4353 通过、0 失败、3 原有忽略、0 过滤。integration_k8s_readiness 48/48（含 join_leases 和持久重启）、integration_traces 125/125。RUST_TEST_THREADS=1、TOKIO_WORKER_THREADS=1、RAYON_NUM_THREADS=2、开发构建优化 1，隔离 git-cli、pg_trgm 1.6 预检通过，FastCDC 辅助二进制从同一候选树构建。两仓远端 main 仍为原基线，最近发布均为 v0.45.15，v0.45.16 不存在。ER-05 最终树复核 PASS。需在 main push 检查 MegaUI ci.yml、Mega2 repository-gates.yml 与版本文件触发的 mono-engine-deploy.yml，标注 tag 验证及双方 docker.yml 实际成功前不记完成。
