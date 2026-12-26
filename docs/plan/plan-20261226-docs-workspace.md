# Doc 工作区与双仓 v0.45.16

## 发布分组与并发窗口

REL-01 · G-12 · 2026-12-26 UTC 用户指令

> 改为 #mega2/templates 标签，把 desk 的样式对齐 Roamresearch 的 desk 样式，Link Graph 样式对齐 Roamresearch graph 样式，包括 Graph 默认是工作区的 100%， 然后把延期开发的计划都进行完成，最后和 mega2 一起双门发布 0.45.16

> 还要包括 Imagine 和 Shared with Me，全部完成后再发布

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
| DW-10 | release | 双仓唯一发布及远端结果 | DW-09 |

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

Lifecycle=in-progress，Acceptance=pending。未完成的门不得计为通过。

2026-12-26 17:10:29 UTC · 本仓承担 DW-10 与发布核验，DW-01..09 的实现、验收和签名记录在 MegaUI 同名计划。本仓产品写集只有包版本与锁文件。版本前预检 nightly 格式与严格 Clippy 通过。全量预检时 10 并发与多个本地隔离库启动重叠，PG 容器约 785% CPU。两项快照测试失败后中止该轮并清理其 10 个无连接临时库。限制 TOKIO_WORKER_THREADS=1、RAYON_NUM_THREADS=2、RUST_TEST_THREADS=3 后复跑 actual_warm_body_owner_cancels_never_returning_open_and_next_without_backend_release 和 mst2_fixed_warm_map_still_checks_map_indices_batches_and_http_lease 均通过（119.34 秒）。首次失败未取得完整断言输出，不据此确定根因。全量验收只认升版后同一组限制下的无筛选全套结果。计划签署不触发远端提交或发布。
