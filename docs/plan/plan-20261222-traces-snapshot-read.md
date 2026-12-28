# Traces 会话归属与完整快照读取

> 2026-12-25 19:13:13 UTC · Traces v0.3.2 · MTS-13 in-progress / locally-accepted · FIX-MTS-01 in-progress / locally-accepted · v0.45.15 尚未打标 · 3c9ddb56f474b9765139f287a908e481d697652d

## 使用规则

本计划遵循仓库 AGENTS.md 与 [计划模板](plan-template.md) 的 ER、GC、G 全部适用条款。每次推进任务卡须同一精确变更同步 [plan-status.md](plan-status.md) 和 [README.md](README.md)，登记版本、SHA、UTC 秒级时间及依赖变化。执行证据只写回本计划。不得在计划中保存凭据、真实正文或租户标识。

## 文档职责

普通用户在权限范围内看到准确的会话、检查点与完整脱敏正文。历史和新布局均从已发布 Git 对象恢复，搜索与浏览可以分别降级。

## 事实基线

Libra crates/libra-ai/src/capture/live_checkpoint.rs:2708 提供 session_id。src/jupiter/storage/trace_projection_storage.rs:454 传入 checkpoint key 建会话，:524 区间初始化为零。src/jupiter/service/trace_query_service.rs:574 按 key 查详情，:690 列表仅按 stream，:846 起按单个搜索 fragment 读取。src/api/router/traces_router.rs:269 调用该路径。src/ceres/traces/fragments.rs:9 的片段上限为 16 KiB，有重叠。tests/integration_traces.rs 为现有回归入口。config/config.toml:331 默认关闭，验收使用独立启用的实例。

## 已决议设计决策

### ADR-MTS-01 会话与历史

按 stream 和已校验的 metadata.session_id 归组，使用稳定不透明的 API session_id。缺少可信键的旧记录按独立 checkpoint 分类并标明不完整，禁止将空值全部合并。保存 agent_kind、capture_time、代码关联和脱敏状态，供列表筛选与详情共用。按流、代际、checkpoint 建唯一归属，索引支持会话有序翻页。保留旧 key 到新 ID 的无歧义映射，歧义拒绝，旧游标要求重开。元数据不支持时仍可 Git fetch。旧表不破坏，迁移采用新表与新代水位，先追平已发布 journal，再锁定比较水位切换。并发新写继续追赶。未追平不得将旧的全流结果当成正确会话，提供 index_pending 或受控暂不可用。发布中旧进程须先排空再开放新读取。重建不得复制正文到新表。

### ADR-MTS-02 有序资源

记录 stream、checkpoint、资源、ordinal、OID、逻辑半开区间、总长和逻辑摘要。验证原 manifest、脱敏声明与内容完整性，保留重复块位置。分页定位相交 part，经 TraceObjectService 验证可见性后截取 UTF-8 完整字符。响应区间表示本页，摘要涵盖整个资源。游标绑定流、会话、检查点、资源、代际及偏移，失效或预算不足以输出一个字符时返回明确参数错误。空正文终止，禁止空页自循环。单页默认 16 KiB、上限 128 KiB，受 JSON 响应预算约束。各请求仅持当前对象引用与页缓冲，进程级缓存另见 ADR-MTS-05，记录实际读放大。搜索 fragment 不作正文来源。

### ADR-MTS-03 真人读取

复用现有服务端真人会话解析和目标读取授权。先验证可用的逐用户映射，扩展现有 credential binding 管理以登记稳定主体，禁止按显示名自动认领。找不到可信映射则停止开放并登记缺口。仅对只读路由生效。每次重新检查 active binding 和目标权限，未认证 401，不可读与不存在同形 404。既有 PAT、Bot、Git 行为分别回归。

### ADR-MTS-04 可恢复的切换

MTS-02 在同一增量迁移内登记每流投影代、first_seq、稳定 ID/别名映射和重建进度。代际与搜索 index_version 独立。MTS-04 双写旧读面所需行与新影子投影，重复 key/tree 只登记一次，不覆盖 first_seq。MTS-05 从原始 journal 而非旧关联表重放，按流固定上界，按 ref_sequence 提交、重启续跑，在锁内比较原始 tip、连续序号、按序归属及正文摘要。不一致继续追赶或隔离故障流。仅切换候选代指针，保留旧代直至在途读结束。增量写和重建必须使用同一投影器，重建不改变 accepted_tip；importing/ready 暂停，active 事务标记遵守 typed fence。重建后 resource_id、session_id、checkpoint_id 保持稳定，旧 session UUID 和旧详情 key 仅作同流唯一别名。

MTS-14 只在 MTS-05 后向运维人员开放按流重建命令，不改变 MTS-05 的投影规则。MTS-06 起在路由层保留旧实现和未对外启用的候选实现。06 至 08 仅通过隔离测试直接调用候选链，不返回新 ID 或能力，旧 CLI 对各本地切片验证同一流的 sessions → show → checkpoints → transcript 仍可寻址。禁止生产混跑新旧阶段。MTS-09 一次切换会话、检查点、正文、搜索及能力版本。对未完成补建的流显示 index_pending 并拒绝不完整详情，禁止退回旧读面。MTS-12 先交付绑定管理，MTS-10 再开启真人授权。MTS-11 验证多实例一致性。

部署及回滚使用独立入口规则。先在所有 HTTP 入口仅将 /api/v1/traces 及其子路径置为 503，暂停 MegaUI 页面和 Bot 代理访问，排空旧 reader/worker，保持 /.traces/、SSH 与 Git 授权开放。隔离入口探测候选版本与历史回放，所有副本版本、能力和水位一致后解除规则。直连部署须先提供等效路由隔离，无法隔离则禁止切换。演练中确认 REST 不可用而真实 push/fetch 可继续。失败时重新隔离，仅回到最近已验证的完整读版本或前滚修复，重建故障流、验证两用户与撤权后恢复。不能通过关闭 traces.enabled 实施此回滚。不得删除归档或回退到已知归属错误的实现。

### ADR-MTS-05 资源与索引预算

MTS-03 改造 src/ceres/traces/manifest.rs，预检有序声明并 checked_add 累计逻辑长度（重复 OID 每次计费），先核对总长与 999 片上限。拟定单快照正文 256 MiB 投影上限，超限独立记录不可展示状态，不改变 Git 接收和 fetch，不暴露部分结果。逐角色、逐块验证类型、实际长度、OID 和覆盖哈希。大块重复 999 次在取正文前拒绝，伪报长度在第一个不符处停止。MTS-04 替换 trace_projection_storage.rs:534 的 parts 收集和 reassemble，严格沿用 16 KiB UTF-8、至少 256 B 重叠规则，跨块只保留尾部和有界写批。未通过验证不发布正文或搜索成员。只处理新增 checkpoint，既有 tree 命中不重新展开。MTS-05 复用同一路径，取消、超时或失败不推进未提交水位。MTS-11 用计数 reader 验证每 worker 最多保留一个 64 MiB 原始对象及有界缓冲，正文相关额外工作集 ≤96 MiB，独立进程测峰值并扣除启动基线；上限不满足须修复或复审，不能仅报告。

MTS-08 服务端通过路由注入同流对象读取器。避免旧 50 MiB Blob 被 3200 次全量下载，使用进程内有限的已验证不可变 Blob 缓存（不落盘，键含存储实例、存储状态、流、hash_kind、OID）。每次命中前重新验证授权、代际、资源和可见成员；状态改变、校验失败或退役即失效。单进程缓存最多 128 MiB，最多 2 个并发加载，同键合并，按容量淘汰。单页至多读取 2 个未缓存对象，可提前在字符边界返回短页，受 2 秒查询、1 MiB JSON 限制，超时返回 503，不推移游标。MTS-11 验收单实例冷启动无竞争时 50 MiB 单片顺读 3200 页只取一次原始对象，缓存淘汰后重新验算；并发 8 请求测试加载上限和取消回收。每组记录 P95、最慢页与额外读取字节，正常串行验收不允许超时。

### ADR-MTS-06 来源与用户

MTS-03 在 journal 新旧 tip 之间按可见祖先增量遍历，批量首推追至根。检查引入快照的 commit 内 Libra-Checkpoint-ID 与 Libra-Parent-Commit 成对，核实该 key/tree 相对父树首次出现。禁止把 tip 的 trailer 批量赋给子树；缺失、冲突、歧义记 null。MTS-04 保存来源，MTS-05 重放保持，MTS-06 覆盖跨轮联合筛选样例。MTS-09 搜索命中按流和当前代连接 resource、checkpoint 与真实会话，剔除不可展示的旧成员，保持片段摘要语义。

MTS-12 提供绑定管理，MTS-10 接入唯一真人路径。使用既有服务端会话解析器确认账户身份，再由稳定本地账户主键映射独立的 web_account 绑定，扩展 trace_credential_storage.rs 和 traces credentials 的 bind/rotate/retire 校验，不借用 access-token 或 ssh-key 标识。仅当可验证账户唯一性、撤权和 Cedar 目标读权限时授权；身份服务失败或映射不唯一则拒绝。真人 cookie 与 PAT/Bot 凭据混合拒绝。测试直接调用上游，先于新 BFF 交付，使用现有 MegaUI 登录与会话回调。

### 跨仓读契约 R2（MTS-06 至 10 提供，TUI-02 至 08 消费）

保留 `libra-traces/v1` 和原字段。在 capabilities 增加可选 `snapshot_read_version=2`，仅完整启用后返回 2。真人 BFF 未看到 2 时不打开目录或展示正文。旧 CLI 继续按原路径调用；可选字段的兼容由 MTS-09 用基线 CLI 验证。上游返回 JSON 对象，真人 BFF 按现有 data 封装一次。只接受下表 GET（相对于 /api/v1/traces 和 /api/mega/traces），拒绝未知或重复查询键。

| 相对路径 | 查询 | 关键契约 |
|---|---|---|
| capabilities | 无 | server_id、protocol、limits、snapshot_read_version，search_ready 独立 |
| targets/resolve | path | canonical project_path 和 target_id |
| targets/{target_id}/streams | source、owner、epoch、limit、cursor | items、next_cursor；stream_id、accepted_tip、indexed_tip、status |
| streams/{s}/sessions | agent、session、code_commit、since、until、limit、cursor | items、next_cursor；session_id、session_key、checkpoint_count、capture_time、code_link |
| streams/{s}/sessions/{a} | 无 | 该会话摘要、completeness 和水位 |
| 上一路径/checkpoints | limit、cursor | items、next_cursor；checkpoint_id、checkpoint_key、session_id、resource_count、completeness、code_link |
| 上一路径/{c} | 无 | 归属一致的详情，byte_start/end 为完整正文区间或 null |
| 上一路径/transcript | max_bytes、cursor | checkpoint_id、resource_id、content_digest、byte_start/end、text、truncated、next_cursor |

s、a、c 消费响应的 stream_id、session_id、checkpoint_id；路径不使用 provider ID。session 查询按源 session_key 精确匹配。每个候选 checkpoint 必须同时命中所有条件，agent 精确，code_commit 是完整 40 或 64 位十六进制，时间为 RFC3339 的 [since,until)，缺失值不命中对应条件。至少一个匹配则返回该会话，计数覆盖水位内全部成员，时间和代码取最新成员（created_at，checkpoint_key 决胜），未知为 null。例：同会话 C1 在 t1 关联 A，C2 在 t2 关联 B。A 与 since=t2 组合无结果，单查 A 返回计数 2、最新 B。列表详情共享归属，错配同形 404。

元数据默认 50、上限 200。会话按 (session_key,session_id)、检查点按 (checkpoint_key,checkpoint_id) 升序。首页锁定投影代、已索引连续序号 W 和查询条件，后页仅见 first_seq≤W，计数与聚合也受 W 限制。新增小键、大键或新成员不能影响本次遍历。跨代、跨过滤、跨资源、旧格式或已回收快照返回 400 invalid_cursor，从首页重开。目录游标绑定 target、筛选及稳定排序，身份每页复核。

正文 content_digest 为完整逻辑正文 SHA-256 小写十六进制，区别于搜索片段摘要及覆盖多角色的 content_hash。每页 [start,end) 按 UTF-8 字节计，首次 0，end-start 等于本页字节数。truncated 当且仅当 next_cursor 非空，末页 end 等于详情总长。空正文 200、[0,0)、空串、无续页。缺失/不支持/未脱敏通过详情状态标识且正文不可读；已授权的损坏资源 409 object_integrity。默认 16384、最大 131072 字节，不能容纳首字符返回 400。拒绝无进展页，禁止拼接不同快照。401 未登录，404 未知或无权，400 重置，413 超预算，503 暂不可用；正文和游标不进日志。

## 与其它计划的关系

2026-12-22 核对以下本地 HEAD 和工作区源码。计划路径为本轮新增，SHA 指代码参照。执行前复核差异并登记实际受测版本。

| 仓库 | 初始代码基线（v0.2） | 关联计划 |
|---|---|---|
| libra | `9f6df82a16bc47feee21bc44a0da2802ac835795` | `docs/development/plan/plan-20261222-traces-snapshot-reuse.md` |
| mega2 | `4cf38086bcca92186245d8dcbfa30b21b43063c5` | `docs/plan/plan-20261222-traces-snapshot-read.md` |
| megaui | `db76577bf90e7bc13c420adc63e6d2ab8e80e214` | `docs/plan/plan-20261222-traces-workspace.md` |

承接 plan-20261129.md 的 typed 存储，保持 legacy 与 active 双读语义，不触发全局存储状态切换。

## 评审结论与修订记录

首轮独立交叉评审 FAIL，已修订，复审以冻结文件摘要对应的独立结论为准。已启动本地实施。以下参数为拟议门槛，实测前不得写成已达成。

### 修订历史

| UTC | 版本 | 内容 |
|---|---|---|
| 2026-12-22 08:14:17 UTC | v0.1 | 建立 MTS-01..MTS-11，登记跨仓接口和验收矩阵。 |
| 2026-12-22 08:22:03 UTC | v0.2 | 修复归属、分页、投影内存与发布切换约束。MTS-10 的绑定管理拆出 MTS-12，顺序 09→12→10→11。 |
| 2026-12-22 08:37:53 UTC | 执行 | MTS-01、MTS-02 实施中，验收空，其余 pending。 |
| 2026-12-22 08:50:08 UTC | 执行 | MTS-01、MTS-02、MTS-03、MTS-04、MTS-05、MTS-06、MTS-07、MTS-08、MTS-09、MTS-12、MTS-10、MTS-11 实施中，候选开发，验收空。 |
| 2026-12-22 18:48:01 UTC | 全量复验 | 4,351 项通过，未发布。 |
| 2026-12-22 14:45:09 UTC | 复验 | 四组联调与空库清单修正后跨版本复验通过，ER-05 PASS。全量与发布门未完成。 |
| 2026-12-22 12:52:27 UTC | 复验 | da3724a9 候选 7429a0d2，四组新旧归档比对 31,968 页通过。全量与发布门未完成。 |
| 2026-12-22 10:31:02 UTC | 本地专项 | MTS-01..12 已实现，879dcd04 四组真人联调及 31,968 页 API 比对通过。全量和发布门未完成。 |
| 2026-12-24 14:30:41 UTC | v0.3 | 用户指定 v0.45.15。由独立发布改为 G-12 不推送窗口，新增 MTS-13 和 DEP-MTS-02，同步顺序、审计表、矩阵、追溯、里程碑、风险及索引。MTS-01 在 tests/integration_traces.rs 添加验证程序，改列 implementation，遵守 ER-04 的 spike 禁写测试边界。MTS-06 复核未知 schema 别名，MTS-08 复核空资源的分片完整性。 12 月 22 日候选仅保留历史证据，切换时各卡尚未签名提交或发布。新基线每卡重核 A/B、静态门、ER-05、精确提交和未发布状态。 |
| 2026-12-24 14:33:40 UTC | v0.3.1 | MTS-05 新增命令验证后超过 G-03 上限，拆出 MTS-14 重建命令。改为 MTS-05 → MTS-14 → MTS-06，修订 REL-01、审计、追溯、矩阵、里程碑和风险。按 Mega2 ER-04 明确子卡与末尾点的门。 |
| 2026-12-24 22:04:37 UTC | MTS-01 | in-progress / locally-accepted，前项 plan b0dc363e13a8afbf102da86a4ab1fd168c3ee375，证据见实施证据汇总。 |
| 2026-12-24 22:05:07 UTC | MTS-02 | in-progress / locally-accepted，前项 MTS-01 badea026f98cf061ba167932d58b4c27c9b82e0f，证据见实施证据汇总。 |
| 2026-12-24 22:05:15 UTC | MTS-03 | in-progress / locally-accepted，前项 MTS-02 ee800b37f2ca02369e13bd436fc5d7807f126ac0，证据见实施证据汇总。 |
| 2026-12-24 22:05:23 UTC | MTS-04 | in-progress / locally-accepted，前项 MTS-03 bcd2168fa21f73a0aa159bfe6bf56aa0c5e271e9，证据见实施证据汇总。 |
| 2026-12-24 22:05:31 UTC | MTS-05 | in-progress / locally-accepted，前项 MTS-04 c493ae0145b2ade7de247daff5f1d1b71afc8268，证据见实施证据汇总。 |
| 2026-12-24 22:05:39 UTC | MTS-14 | in-progress / locally-accepted，前项 MTS-05 b75abd9f89dbd9012d0b6ca4bbedb6eb8e051c81，证据见实施证据汇总。 |
| 2026-12-24 22:05:47 UTC | MTS-06 | in-progress / locally-accepted，前项 MTS-14 91bac5cc30dbeb9506ce87187efd43fe73f47fd7，证据见实施证据汇总。 |
| 2026-12-24 22:05:54 UTC | MTS-07 | in-progress / locally-accepted，前项 MTS-06 d5bbe1977f6cdd367681462814ae9bb24bb4ce0d，证据见实施证据汇总。 |
| 2026-12-24 22:06:03 UTC | MTS-08 | in-progress / locally-accepted，前项 MTS-07 7eb7e17cf44f82f88e67f30818455e0185d86204，证据见实施证据汇总。 |
| 2026-12-24 22:06:11 UTC | MTS-09 | in-progress / locally-accepted，前项 MTS-08 83731a2508908865f57f695a89e650fc7963b6e1，证据见实施证据汇总。 |
| 2026-12-24 22:06:19 UTC | MTS-12 | in-progress / locally-accepted，前项 MTS-09 56574169770296bf914e16d894a77d62744697a2，证据见实施证据汇总。 |
| 2026-12-24 22:06:28 UTC | MTS-10 | in-progress / locally-accepted，前项 MTS-12 f372a2e201803a316de210f0c59abec65e3f92e3，证据见实施证据汇总。 |
| 2026-12-24 22:06:37 UTC | MTS-11 | in-progress / locally-accepted，前项 MTS-10 07791367f763b51bdae80d297b1e9e0395b65c50，证据见实施证据汇总。 |
| 2026-12-24 23:00:52 UTC | MTS-13 | in-progress / locally-accepted，前项 MTS-11 48c498dde7688df47d8f877e6599cdd87fd7f820，证据见实施证据汇总。 |
| 2026-12-25 01:17:31 UTC | v0.3.2 | 已签推的 MTS-13 在 tag 前受 Rust 1.101.0 Clippy 阻断。按 ER-03、ER-10 和 G-12 将 FIX-MTS-01 纳入 REL-01，新增 MTS-11 → FIX-MTS-01 → MTS-13，修订顺序、粒度、写集、矩阵、追溯、里程碑、风险和索引。保留唯一一次升版。 |
| 2026-12-25 01:45:57 UTC | FIX-MTS-01 | in-progress / locally-accepted，前项 59b85edde68ebbd774b92e4db6819468e8b16b73，详见实施证据汇总。 |
| 2026-12-25 01:46:44 UTC | MTS-13-R2 | in-progress / 空，前项 3c9ddb56f474b9765139f287a908e481d697652d，详见实施证据汇总。 |
| 2026-12-25 19:13:13 UTC | MTS-13-R2 | in-progress / locally-accepted，前项 3c9ddb56f474b9765139f287a908e481d697652d，详见实施证据汇总。 |

## 适用范围与成功定义

仅改变派生读取、授权和验证路径。以同一归档在重建前后准确归组、逐页还原和逐用户可读为准。

## 全局工程约束

原始归档为恢复依据。Git push 成功、索引追平、真人可读、浏览器呈现分别记录。不可用模拟测试替代真实联调。每层都用独立测试身份、隔离数据和合成正文。禁止改写既有历史、扩大读取权限或用公开日志保存正文。既有消费者继续支持单 oid 与有序 parts。

## 执行检查必备需求（强制）

开卡复核写集、依赖与 G-01 至 G-13，先复现再实现。验证命令从仓库根运行，新增测试名或文件名包含表中筛选词（TUI-01 的真人对照为手工联调，Bot 测试只作回归），零匹配、跳过或缺少环境均不得登记通过。每卡执行模板 A/B、ER-05、ER-06、ER-08、ER-13 及适用 C/D 门。每推送执行 cargo +nightly fmt --all --check 与 cargo clippy --all-targets --all-features -- -D warnings。全量命令为 source .env.test && cargo test --all。按仓库规则验证构建与远端流水线。 签名与 DCO、发布和远端检查按模板串行，未实测的远端门保持 remote-pending。终止链纯文档记账按模板下一次例行同步补记实际 SHA、运行与结论。

## 实施顺序

### 依赖登记表

| 编号 | 交付与解除条件 | 状态 |
|---|---|---|
| DEP-MTS-01 | LTS-05 的新旧布局输入与 Git 恢复记录，供 MTS-11 复验。MTS-01 可使用旧版 writer 独立启动。 | 2026-12-24 22:06:37 UTC 本轮本地复验通过 |
| DEP-MTS-02 | TUI-08 以 MTS-11 受审构建完成真实浏览器验收。仅使用本地验收结果，不等待对仓发版。 | 2026-12-24 23:00:52 UTC 本轮本地复验通过 |

### 发布分组与并发窗口

2026-12-24，用户在本次 Traces 三仓任务中先后指示：

> 继续完成 libra + mega2 + megaui 的 Trace 全链路剩余工作，按依赖关系并行执行，独立交叉 Review，发现问题直接修复，直到所有测试和验收全部 PASS，再按照各仓 AGENTS.md 的要求完成提交、推送和发布。

> 当前有两个 Agent 工作是 pi 计划的 review 和 deploy 脚本改进计划的实现，两个 Agent 都汇报没有修改过代码，请提交和发布的时候不要处理他们相关的文件，发布的时候版本为 0.45.15

| 编号 | 全部预发布成员 | 唯一末尾发布点 | 窗口 | 失败恢复 | 依据 |
|---|---|---|---|---|---|
| REL-01 | MTS-01 至 MTS-05、MTS-14、MTS-06 至 MTS-09、MTS-12、MTS-10、MTS-11、FIX-MTS-01（全为代码成员，无随组 no-release 卡） | MTS-13 | 标准不推送窗口，单一发布者为主协调 Codex | 推送前按依赖逆序撤回可回退的本地改动，推送后只前滚 | G-12，以上两条同日指令 |

MTS-13 与对仓 TUI-09 是同一次 v0.45.15 发布在各仓的记录，共用一次 Mega2 patch 递增。两端只依赖双方预发布成员的受审交付，不等待另一发布点完成。Libra 独立版本面不参与此递增。正式执行前先通过本次计划复审。以最新 main 的独立副本为基准，逐项核对变更，排除 Pi 计划、deploy 脚本及其相关文件和索引改动。共享索引仅登记 Traces 与快照时间。若有重叠，先隔离并复核，禁止混入。

1. LTS-01 与 MTS-01 可并行。LTS-05 使用 MTS-01 的旧读写栈，MTS-11 消费 LTS-05。MTS-10 之后 TUI-01 验证真人授权，TUI-08 消费 MTS-11。相交写集按表串行，验收失败修复后复测、复审。
2. 切换起到末尾发布点前，禁止改版本、推送分支或 tag、创建 Release、触发版本镜像或插入其他发布。两仓全部成员在本轮测试及联调通过后，按依赖依次核对 A/B、静态门和独立 ER-05 PASS。每仓计划先单独精确签名提交，仅含本计划与两份索引。随后逐卡在本地精确提交并同步三份文档，按 ER-07 核验每个 SHA 的 gpgsig 与 DCO。按各卡写集逐路径和逐段比对，任何变化须重测重审。
3. 初次执行时，双方所有卡就绪、兼容性确认仅需 patch 且两仓 main 未漂移后，按 ER-04 单人串行操作。先完成 MegaUI 最终树全门禁并精确签推 main，等待 ci.yml 的 quality 成功。再核对 Mega2 版本仍为 0.45.14，改 Cargo.toml 为 0.45.15，由 Cargo 刷新 Cargo.lock。对升版最终树重跑格式、严格 Clippy、全量测试、构建和测试构建，审查通过后精确签推 main，等待 repository-gates.yml 全绿。按实际事件核对 mono-engine-deploy.yml 等适用任务。
4. 重验两仓最新 main HEAD 与对应质量门。gh api 确认两仓同名远端 tag 均不存在。两仓先各建标注 tag v0.45.15，本地解引用均匹配才依次推送，再核对两仓远端解引用。两份手写发行说明审查通过后分别创建 GitHub Release。两仓 docker.yml 的 release-gate、amd64 与 arm64 构建和 docker 全部实际成功，留存运行号、镜像摘要和两个 SHA。D 不延期，每卡按 MTS-13 核实最终树覆盖后才可 done / complete。
5. 首次推送前按 FIX-MTS-01 → MTS-11 → MTS-10 → MTS-12 → MTS-09 → MTS-08 → MTS-07 → MTS-06 → MTS-14 → MTS-05 → MTS-04 → MTS-03 → MTS-02 → MTS-01 逆序处理本仓失败，只前滚的迁移保留数据。版本被占用、需要破坏性变更、要求提前发布或 C/D 失败时阻断，按 ER-03、ER-09、ER-10 修订复审，不擅改版本。已推送内容仅前滚，禁止移动 tag。远端指向异常立即取消两仓 Docker，禁止创建 Release。仅因对仓 tag 尚未到达的 gate 失败按 AGENTS.md 在核验后重跑。

#### v0.3.2 在 tag 前恢复同一发布点

第 3 步的唯一版本修改及首次 main 推送已经完成。远端门失败时，原提交和原始记录保留。重新进入本地不推送窗口，MTS-13 暂停。先独立评审本修订，核对 G-01 至 G-13。FIX-MTS-01 只做同一种测试模块移位，独立完成 A/B、静态门、ER-05 PASS 和包含三份计划文件的精确签名本地提交。不得自行推分支、修改版本面、创建 tag 或 Release。不得夹带 Pi、部署脚本、其他计划或任何无关变更。

FIX-MTS-01 通过后才恢复 MTS-13，在已升版的修复树重验所有子卡覆盖、兼容与发行说明，重跑本仓最终三门、两个构建和独立评审，核对计划同步、gpgsig 和 DCO。以 MTS-13 发布者身份精确签名记账，单次快进推送含修复的 main。遇分叉按 ER-09 暂停、核对和重新验收，禁止覆盖远端。确定性编译失败不盲重试。再次越界则按 ER-10 阻断并另行修订。远端版本号仍须为 0.45.15，不得执行第二次 bump。两仓最新 main 和对应质量门成功才恢复第 4 步，严禁对已失败的 59b85ed 打标。两个 tag 及人工 Release 均完成后才取得 C，D 全绿前不得记为 complete。后续仅前滚，遇版本占用或需要新版本时停止并重新确认版本决定。

### Phase 0 基线冻结

进入条件为计划通过评审且执行范围明确。退出条件为入口卡完成本地验证并记录版本、合成数据和复现结果。

### Phase 1 实施与联调

按下表逐卡推进，在独立环境完成 TUI-08 三仓联调后进入唯一发布点。

| 任务 | 交付 | 前置 | Lifecycle / Acceptance |
|---|---|---|---|
| MTS-01 | 冻结跨仓读取契约 | none | in-progress / locally-accepted |
| MTS-02 | 增加可重建投影表 | MTS-01 | in-progress / locally-accepted |
| MTS-03 | 提取可信的快照描述 | MTS-02 | in-progress / locally-accepted |
| MTS-04 | 增量维护快照投影 | MTS-03 | in-progress / locally-accepted |
| MTS-05 | 重放历史并切换代际 | MTS-04 | in-progress / locally-accepted |
| MTS-14 | 按流重建命令 | MTS-05 | in-progress / locally-accepted |
| MTS-06 | 修正会话目录与详情 | MTS-14 | in-progress / locally-accepted |
| MTS-07 | 按会话限定检查点 | MTS-06 | in-progress / locally-accepted |
| MTS-08 | 从归档分页读取正文 | MTS-07 | in-progress / locally-accepted |
| MTS-09 | 对齐搜索归属 | MTS-08 | in-progress / locally-accepted |
| MTS-12 | 登记真人账户绑定 | MTS-09 | in-progress / locally-accepted |
| MTS-10 | 打通真人只读身份 | MTS-12 | in-progress / locally-accepted |
| MTS-11 | 实测归档复用与读取成本 | MTS-10,DEP-MTS-01 | in-progress / locally-accepted |
| FIX-MTS-01 | 恢复测试模块顺序 | MTS-11 | in-progress / locally-accepted |
| MTS-13 | Traces 双仓配对发布 | MTS-11,FIX-MTS-01,DEP-MTS-02 | in-progress / locally-accepted |

## 任务卡

### 任务卡粒度审计表

| 任务 | type | axis | recovery | complete | self-contained | AC | VER | landing / prod-files | scope | deps | writeset | release | split-from | exception |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| MTS-01 | implementation | 冻结跨仓读取契约 | 撤回对照结论并重测 | yes | yes | 5/8 | 1/8 | 0 / 0 | S | none | no-overlap | plan release child of REL-01 | N/A | N/A |
| MTS-02 | migration | 增加可重建投影表 | 保留新表并前滚修复 | yes | yes | 6/8 | 2/8 | 2 / 4 | M | MTS-01 | 序列化于 MTS-01 | plan release child of REL-01 | N/A | N/A |
| MTS-03 | implementation | 提取可信的快照描述 | 隔离读面并恢复已验证的兼容版本 | yes | yes | 8/8 | 1/8 | 2 / 3 | M | MTS-02 | 序列化于 MTS-02 | plan release child of REL-01 | N/A | N/A |
| MTS-04 | implementation | 增量维护快照投影 | 隔离读面并恢复已验证的兼容版本 | yes | yes | 7/8 | 1/8 | 3 / 5 | M | MTS-03 | 序列化于 MTS-03 | plan release child of REL-01 | N/A | N/A |
| MTS-05 | implementation | 重放历史并切换代际 | 隔离读面并恢复已验证的兼容版本 | yes | yes | 8/8 | 2/8 | 2 / 4 | M | MTS-04 | 序列化于 MTS-04 | plan release child of REL-01 | N/A | N/A |
| MTS-14 | implementation | 按流重建命令 | 关闭命令入口 | yes | yes | 7/8 | 4/8 | 2 / 2 | M | MTS-05 | 序列化于 MTS-05 | plan release child of REL-01 | MTS-05 | N/A |
| MTS-06 | implementation | 修正会话目录与详情 | 隔离读面并恢复已验证的兼容版本 | yes | yes | 8/8 | 1/8 | 4 / 4 | M | MTS-14 | 序列化于 MTS-14 | plan release child of REL-01 | N/A | N/A |
| MTS-07 | implementation | 按会话限定检查点 | 隔离读面并恢复已验证的兼容版本 | yes | yes | 7/8 | 1/8 | 4 / 4 | M | MTS-06 | 序列化于 MTS-06 | plan release child of REL-01 | N/A | N/A |
| MTS-08 | implementation | 从归档分页读取正文 | 隔离读面并恢复已验证的兼容版本 | yes | yes | 8/8 | 1/8 | 4 / 5 | M | MTS-07 | 序列化于 MTS-07 | plan release child of REL-01 | N/A | N/A |
| MTS-09 | implementation | 对齐搜索归属 | 隔离读面并恢复已验证的兼容版本 | yes | yes | 8/8 | 1/8 | 4 / 5 | M | MTS-08 | 序列化于 MTS-08 | plan release child of REL-01 | N/A | N/A |
| MTS-12 | implementation | 登记真人账户绑定 | 隔离读面并恢复已验证的兼容版本 | yes | yes | 6/8 | 1/8 | 3 / 3 | M | MTS-09 | 序列化于 MTS-09 | plan release child of REL-01 | MTS-10 | N/A |
| MTS-10 | implementation | 打通真人只读身份 | 隔离读面并恢复已验证的兼容版本 | yes | yes | 7/8 | 1/8 | 3 / 3 | M | MTS-12 | 序列化于 MTS-12 | plan release child of REL-01 | N/A | N/A |
| MTS-11 | implementation | 实测归档复用与读取成本 | 隔离读面并恢复已验证的兼容版本 | yes | yes | 8/8 | 2/8 | 0 / 0 | M | MTS-10,DEP-MTS-01 | 序列化于 MTS-10 | plan release child of REL-01 | N/A | N/A |
| FIX-MTS-01 | implementation | 恢复测试模块顺序 | 前滚保留原始测试 | yes | yes | 4/8 | 4/8 | 2 / 3 | S | MTS-11 | 串行于 MTS-11 后 | plan release child of REL-01 | N/A | N/A |
| MTS-13 | release | Traces 双仓配对发布 | 已推送只前滚 | yes | yes | 4/12 | 4/12 | 0 / 0 | S | MTS-11,FIX-MTS-01,DEP-MTS-02 | 串行发布 | plan release point of REL-01 | N/A | N/A |

### Task MTS-01: 冻结跨仓读取契约

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 在现有集成目标内加入合成 PACK 和隔离栈契约对照，先用 Git 归档建立独立预期。

**Out of scope:** 下一行为由 MTS-02 承接，本卡不提前实施。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/api/router/traces_router.rs:31 注册九个 GET |

**Acceptance criteria:**

- [x] 隔离栈的准备与清理能从空环境重跑
- [x] 归档中两会话各自的 checkpoint 清单可验证
- [x] 长正文跨越三个以上搜索片段
- [x] 明确记录基线 API 与预期差异
- [x] 记录真人身份联调所需的绑定与撤销步骤

**Verification:**

- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_oracle`

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** 无

**Deliverables:** tests/integration_traces.rs、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Implementation write set:** tests/integration_traces.rs、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** tests/integration_traces.rs

**Docs and compatibility impact:** N/A，仅测试或内部对照，不调整公开接口。

**Rollback mode:** revert

**Migration and rollback:** 撤回对照结论并重测。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** S

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=冻结跨仓读取契约; recovery=撤回对照结论并重测; complete=yes; self-contained=yes; AC=5/8; VER=1/8; landing=0; prod-files=0; scope=S; deps=none; writeset=no-overlap; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task MTS-02: 增加可重建投影表

**Task type:** migration

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 仅增量建表，保存代际、会话归属、按序分片映射与重放水位。

**Out of scope:** 下一行为由 MTS-03 承接，本卡不提前实施。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/callisto/trace_checkpoint.rs 缺会话关联 |

**Acceptance criteria:**

- [x] 复合约束拒绝跨 stream 关联
- [x] 相同 OID 可出现在不同 ordinal
- [x] 同代同一 checkpoint 只有一个会话
- [x] 重复安装保留数据
- [x] 新表受现有 typed 写入状态约束
- [x] 旧读写进程可继续工作
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_schema`

- [x] `source .env.test && cargo test --lib k8s_readiness_snowflake_confirm_empty` 核对新建表与业务数据空库门禁。

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-01 交付的「冻结跨仓读取契约」验收结果。

**Deliverables:** N/A

**Implementation write set:** src/jupiter/redis/mod.rs、src/jupiter/migration/m20261222_000100_trace_snapshot.rs、src/jupiter/migration/mod.rs、src/callisto/trace_snapshot.rs、src/callisto/mod.rs、tests/integration_traces.rs、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/jupiter/redis/mod.rs、src/jupiter/migration/m20261222_000100_trace_snapshot.rs、src/jupiter/migration/mod.rs、src/callisto/trace_snapshot.rs、src/callisto/mod.rs、tests/integration_traces.rs

**Docs and compatibility impact:** docs/refactoring/traces.md。校对本卡行为、限制和兼容说明。

**Rollback mode:** forward-only

**Migration and rollback:** 保留新表并前滚修复。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=migration; axis=增加可重建投影表; recovery=保留新表并前滚修复; complete=yes; self-contained=yes; AC=6/8; VER=2/8; landing=2; prod-files=4; scope=M; deps=MTS-01; writeset=序列化于 MTS-01; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task MTS-03: 提取可信的快照描述

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 从校验过的 metadata 和 manifest 生成统一的会话键、脱敏状态及正文分片描述。

**Out of scope:** 下一行为由 MTS-04 承接，本卡不提前实施。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/ceres/traces/parser.rs:293 未提取 session_id |

**Acceptance criteria:**

- [x] 批量首推 C1→A、C2→B 的来源可证明，无法证明时为空
- [x] 重复大块逻辑超限在正文读取前停止
- [x] 仅采纳有效 Libra session_id
- [x] 缺失身份按单 checkpoint 降级
- [x] 单 oid 与有序 parts 产生一致逻辑摘要
- [x] 不合法路径不能被投影
- [x] 未标记脱敏的正文不可展示
- [x] 空资源与损坏区分
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_descriptor`

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-02 交付的「增加可重建投影表」验收结果。

**Deliverables:** N/A

**Implementation write set:** src/ceres/traces/parser.rs、src/ceres/traces/manifest.rs、src/jupiter/service/trace_projection_service.rs、tests/integration_traces.rs、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/ceres/traces/parser.rs、src/ceres/traces/manifest.rs、src/jupiter/service/trace_projection_service.rs、tests/integration_traces.rs

**Docs and compatibility impact:** docs/refactoring/traces.md。校对本卡行为、限制和兼容说明。

**Rollback mode:** revert

**Migration and rollback:** 隔离读面并恢复已验证的兼容版本。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=提取可信的快照描述; recovery=隔离读面并恢复已验证的兼容版本; complete=yes; self-contained=yes; AC=8/8; VER=1/8; landing=2; prod-files=3; scope=M; deps=MTS-02; writeset=序列化于 MTS-02; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task MTS-04: 增量维护快照投影

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 按 journal 顺序在单事务中维护新代投影与消费水位。

**Out of scope:** 下一行为由 MTS-05 承接，本卡不提前实施。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/jupiter/storage/trace_projection_storage.rs:454 将 key 用作 session 键 |

**Acceptance criteria:**

- [x] 片段索引跨 part 流式处理满足 ADR-MTS-05 工作集预算
- [x] 同 stream 同 session 的两个 checkpoint 归入同一会话
- [x] 不同 stream 独立
- [x] 重复消费保持行数稳定
- [x] 失败回滚水位
- [x] 旧 checkpoint 重现不重复建关联
- [x] 只投影已发布的可见对象
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_project`

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-03 交付的「提取可信的快照描述」验收结果。

**Deliverables:** N/A

**Implementation write set:** src/jupiter/storage/trace_stream_storage.rs、src/jupiter/service/trace_publish_service.rs、src/jupiter/storage/trace_fragment_storage.rs、src/jupiter/service/trace_projection_service.rs、src/jupiter/storage/trace_projection_storage.rs、src/jupiter/storage/trace_snapshot_storage.rs、src/jupiter/storage/mod.rs、src/jupiter/service/trace_index_worker.rs、src/ceres/traces/fragments.rs、tests/integration_traces.rs、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/jupiter/storage/trace_stream_storage.rs、src/jupiter/service/trace_publish_service.rs、src/jupiter/storage/trace_fragment_storage.rs、src/jupiter/service/trace_projection_service.rs、src/jupiter/storage/trace_projection_storage.rs、src/jupiter/storage/trace_snapshot_storage.rs、src/jupiter/storage/mod.rs、src/jupiter/service/trace_index_worker.rs、src/ceres/traces/fragments.rs、tests/integration_traces.rs

**Docs and compatibility impact:** docs/refactoring/traces.md。校对本卡行为、限制和兼容说明。

**Rollback mode:** revert

**Migration and rollback:** 隔离读面并恢复已验证的兼容版本。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=增量维护快照投影; recovery=隔离读面并恢复已验证的兼容版本; complete=yes; self-contained=yes; AC=7/8; VER=1/8; landing=3; prod-files=5; scope=M; deps=MTS-03; writeset=序列化于 MTS-03; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task MTS-05: 重放历史并切换代际

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 提供可恢复的后台补建流程，按 stream 核验后原子公布当前代。

**Out of scope:** 拆出 MTS-14 承接命令入口。按流修复函数在本卡仅用于测试。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/jupiter/service/trace_index_worker.rs:1 以日志为来源 |

**Acceptance criteria:**

- [x] 故障流不阻塞健康流追平
- [x] 取消重建后只保留已提交水位
- [x] 同一历史重放保留逐 checkpoint 代码关联
- [x] 重放中断从已提交水位恢复
- [x] 并发 push 无遗漏
- [x] 损坏流隔离
- [x] 候选与校验副本存在差异时禁止切换（按行数和摘要分别注入故障）
- [x] 迁移暂停期不推进
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --lib traces_snapshot_`
- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_rebuild`

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-04 交付的「增量维护快照投影」验收结果。

**Deliverables:** N/A

**Implementation write set:** src/jupiter/storage/trace_projection_storage.rs、src/jupiter/service/trace_index_worker.rs、src/jupiter/storage/trace_snapshot_storage.rs、tests/integration_traces.rs、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/jupiter/storage/trace_projection_storage.rs、src/jupiter/service/trace_index_worker.rs、src/jupiter/storage/trace_snapshot_storage.rs、tests/integration_traces.rs

**Docs and compatibility impact:** docs/refactoring/traces.md。校对本卡行为、限制和兼容说明。

**Rollback mode:** revert

**Migration and rollback:** 隔离读面并恢复已验证的兼容版本。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=重放历史并切换代际; recovery=隔离读面并恢复已验证的兼容版本; complete=yes; self-contained=yes; AC=8/8; VER=2/8; landing=2; prod-files=4; scope=M; deps=MTS-04; writeset=序列化于 MTS-04; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task MTS-14: 按流重建命令

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 自 MTS-05 拆出，为已应用迁移的实例提供 traces rebuild-snapshots 运维入口。使用显式配置和指定流，沿用后台重放与代际校验。

**Out of scope:** 不改变后台重放算法，不修改归档，不自动执行迁移。

**Current evidence:** src/commands/traces.rs 注册旧的 rebuild-index。新增命令通过 TraceIndexWorker::repair_snapshots 使用 MTS-05 的重放逻辑。

**Acceptance criteria:**

- [x] 无显式配置来源时拒绝调用。
- [x] 仅重建指定 UUID 的流。
- [x] 默认从未完成的代继续。
- [x] 显式 --restart 可从失败的候选重新开始。
- [x] 无未完成候选时拒绝 --restart。
- [x] 不可见结构树不能切代。
- [x] 重建前后旧归档字节不变。
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --lib traces_snapshot_rebuild_cli_requires_an_explicit_restart`
- [x] `source .env.test && cargo test --lib traces_snapshot_rebuild_`
- [x] 在隔离测试栈中清除 MEGA_CONFIG，省略 --config 调用命令，核对非零退出与显式配置提示。
- [x] 在两流隔离栈调用 `mega2 --config <path> traces rebuild-snapshots --stream <UUID>`，比较重放前后两流归档摘要及水位。

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-05 已验收后台重放。

**Deliverables:** N/A

**Implementation write set:** src/commands/traces.rs、src/jupiter/service/trace_index_worker.rs、docs/user-guide.md、docs/user-guide.zh.md、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/commands/traces.rs、src/jupiter/service/trace_index_worker.rs

**Docs and compatibility impact:** docs/user-guide.md、docs/user-guide.zh.md、docs/refactoring/traces.md。逐份核对命令参数、配置要求和恢复步骤，保留原 rebuild-index 语义。

**Rollback mode:** revert

**Migration and rollback:** 仅关闭命令入口，保留候选数据供后台续跑。重跑 MTS-05 的重放测试。

**Security and privacy:** 不输出凭据和正文。

**Performance budget:** 服从 ADR-MTS-05 预算。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=按流重建命令; recovery=关闭命令入口; complete=yes; self-contained=yes; AC=7/8; VER=4/8; landing=2; prod-files=2; scope=M; deps=MTS-05; writeset=序列化于 MTS-05; release=plan release child of REL-01; split-from=MTS-05; exception=N/A`

### Task MTS-06: 修正会话目录与详情

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 列表、计数与详情统一读取同一代归属，公开路径只消费返回的 session_id。覆盖未知 schema 的同流旧键、旧 UUID 和跨流歧义。

**Out of scope:** 下一行为由 MTS-07 承接，本卡不提前实施。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/jupiter/service/trace_query_service.rs:574 详情参数名为 session_key |

**Acceptance criteria:**

- [x] 联合筛选不能跨 checkpoint 拼凑命中
- [x] 并发追加后旧页计数保持首页水位
- [x] 列表 ID 可直接读取详情
- [x] 重复会话计数与实际归属相符
- [x] 筛选与分页结果等于固定快照
- [x] 跨代游标返回可重置错误
- [x] 未就绪状态明确
- [x] 旧标识无歧义时可解析
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_sessions`

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-14 交付的「按流重建命令」验收结果。

**Deliverables:** N/A

**Implementation write set:** src/common/errors/mod.rs、src/jupiter/service/trace_query_service.rs、src/jupiter/storage/trace_snapshot_storage.rs、src/api/router/traces_router.rs、src/api_model/traces.rs、tests/integration_traces.rs、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/common/errors/mod.rs、src/jupiter/service/trace_query_service.rs、src/jupiter/storage/trace_snapshot_storage.rs、src/api/router/traces_router.rs、src/api_model/traces.rs、tests/integration_traces.rs

**Docs and compatibility impact:** docs/refactoring/traces.md。校对本卡行为、限制和兼容说明。

**Rollback mode:** revert

**Migration and rollback:** 隔离读面并恢复已验证的兼容版本。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=修正会话目录与详情; recovery=隔离读面并恢复已验证的兼容版本; complete=yes; self-contained=yes; AC=8/8; VER=1/8; landing=4; prod-files=4; scope=M; deps=MTS-14; writeset=序列化于 MTS-14; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task MTS-07: 按会话限定检查点

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 让列表和详情共同验证 stream、session 和 checkpoint 三者的归属。

**Out of scope:** 下一行为由 MTS-08 承接，本卡不提前实施。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/jupiter/service/trace_query_service.rs:690 查询只按 stream 过滤 |

**Acceptance criteria:**

- [x] 同代追加不改变当前遍历结果
- [x] 切代后旧 cursor 返回 invalid_cursor
- [x] 两个会话的列表互不混入
- [x] 不匹配组合返回同形 404
- [x] 游标不能跨会话重用
- [x] 资源区间等于逻辑长度
- [x] 详情与列表代码关联一致
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_checkpoints`

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-06 交付的「修正会话目录与详情」验收结果。

**Deliverables:** N/A

**Implementation write set:** src/jupiter/service/trace_query_service.rs、src/jupiter/storage/trace_snapshot_storage.rs、src/api/router/traces_router.rs、src/api_model/traces.rs、tests/integration_traces.rs、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/jupiter/service/trace_query_service.rs、src/jupiter/storage/trace_snapshot_storage.rs、src/api/router/traces_router.rs、src/api_model/traces.rs、tests/integration_traces.rs

**Docs and compatibility impact:** docs/refactoring/traces.md。校对本卡行为、限制和兼容说明。

**Rollback mode:** revert

**Migration and rollback:** 隔离读面并恢复已验证的兼容版本。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=按会话限定检查点; recovery=隔离读面并恢复已验证的兼容版本; complete=yes; self-contained=yes; AC=7/8; VER=1/8; landing=4; prod-files=4; scope=M; deps=MTS-06; writeset=序列化于 MTS-06; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task MTS-08: 从归档分页读取正文

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 从可见 Blob 按逻辑区间取页，删除以单片搜索结果作原文的读取分支。空正文也须验证其唯一分片，缺失不得返回成功。

**Out of scope:** 下一行为由 MTS-09 承接，本卡不提前实施。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/jupiter/service/trace_query_service.rs:846 仅取首个 membership |

**Acceptance criteria:**

- [x] 在 ADR-MTS-05 读取预算内完整分页等于 Git 导出
- [x] 跨 UTF-8 边界保证前进
- [x] 重复片段不会丢失或多出重叠
- [x] 归属不符返回 404
- [x] 游标绑定版本及资源
- [x] 已损坏对象不返回成功页
- [x] 未脱敏正文不可读
- [x] 禁用搜索不影响可读正文
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_transcript`

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-07 交付的「按会话限定检查点」验收结果。

**Deliverables:** N/A

**Implementation write set:** src/jupiter/service/trace_transcript_service.rs、src/jupiter/service/mod.rs、src/jupiter/service/trace_query_service.rs、src/jupiter/service/trace_object_service.rs、src/jupiter/storage/trace_snapshot_storage.rs、src/api_model/traces.rs、src/api/router/traces_router.rs、tests/integration_traces.rs、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/jupiter/service/trace_transcript_service.rs、src/jupiter/service/mod.rs、src/jupiter/service/trace_query_service.rs、src/jupiter/service/trace_object_service.rs、src/jupiter/storage/trace_snapshot_storage.rs、src/api_model/traces.rs、src/api/router/traces_router.rs、tests/integration_traces.rs

**Docs and compatibility impact:** docs/refactoring/traces.md。校对本卡行为、限制和兼容说明。

**Rollback mode:** revert

**Migration and rollback:** 隔离读面并恢复已验证的兼容版本。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=从归档分页读取正文; recovery=隔离读面并恢复已验证的兼容版本; complete=yes; self-contained=yes; AC=8/8; VER=1/8; landing=4; prod-files=5; scope=M; deps=MTS-07; writeset=序列化于 MTS-07; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task MTS-09: 对齐搜索归属

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 让现有搜索命中引用新代会话与真实 checkpoint，保留搜索片段去重。

**Out of scope:** 下一行为由 MTS-12 承接，本卡不提前实施。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/jupiter/service/trace_query_service.rs:342 返回 hit.session_id |

**Acceptance criteria:**

- [x] 仅整条候选读取链就绪时公布版本 2
- [x] 旧版 Libra CLI 的 ID 链路可用
- [x] 入口隔离期间 Git push 与 fetch 仍能往返
- [x] 早期与末轮关键词能定位正确快照
- [x] 重复内容只保存一份同版本片段
- [x] 点击结果可读对应详情
- [x] 搜索未就绪返回显式状态
- [x] 未授权项目不可检索
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_search`

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-08 交付的「从归档分页读取正文」验收结果。

**Deliverables:** N/A

**Implementation write set:** src/server/trace_context.rs、src/jupiter/storage/trace_search_storage.rs、src/jupiter/service/trace_search_service.rs、src/jupiter/service/trace_query_service.rs、src/api/router/traces_router.rs、src/api_model/traces.rs、tests/integration_traces.rs、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/server/trace_context.rs、src/jupiter/storage/trace_search_storage.rs、src/jupiter/service/trace_search_service.rs、src/jupiter/service/trace_query_service.rs、src/api/router/traces_router.rs、src/api_model/traces.rs、tests/integration_traces.rs

**Docs and compatibility impact:** docs/refactoring/traces.md。校对本卡行为、限制和兼容说明。

**Rollback mode:** revert

**Migration and rollback:** 隔离读面并恢复已验证的兼容版本。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=对齐搜索归属; recovery=隔离读面并恢复已验证的兼容版本; complete=yes; self-contained=yes; AC=8/8; VER=1/8; landing=4; prod-files=5; scope=M; deps=MTS-08; writeset=序列化于 MTS-08; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task MTS-12: 登记真人账户绑定

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 按 ADR-MTS-06 增加 web_account 绑定的登记、轮换和撤销，供 MTS-10 使用。

**Out of scope:** 下一行为由 MTS-10 承接，本卡不提前实施。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/jupiter/storage/trace_credential_storage.rs:55 目前只解析 access-token 与 ssh-key 两种 mono_account 标识。 |

**Acceptance criteria:**

- [x] 稳定主键能登记独立 web_account 绑定
- [x] 重复有效映射被拒绝
- [x] 轮换后只接受新绑定
- [x] 退役立即生效
- [x] 未知账户或歧义映射不可登记
- [x] 既有 PAT 与 SSH 绑定测试通过
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_binding`

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-09 交付的「对齐搜索归属」验收结果。

**Deliverables:** N/A

**Implementation write set:** docs/user-guide.md、docs/user-guide.zh.md、src/jupiter/storage/trace_credential_storage.rs、src/commands/traces_credentials.rs、src/ceres/traces/auth.rs、tests/integration_traces.rs、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/jupiter/storage/trace_credential_storage.rs、src/commands/traces_credentials.rs、src/ceres/traces/auth.rs、tests/integration_traces.rs

**Docs and compatibility impact:** docs/user-guide.md、docs/user-guide.zh.md、docs/refactoring/traces.md。校对本卡行为、限制和兼容说明。

**Rollback mode:** revert

**Migration and rollback:** 隔离读面并恢复已验证的兼容版本。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=登记真人账户绑定; recovery=隔离读面并恢复已验证的兼容版本; complete=yes; self-contained=yes; AC=6/8; VER=1/8; landing=3; prod-files=3; scope=M; deps=MTS-09; writeset=序列化于 MTS-09; release=plan release child of REL-01; split-from=MTS-10; exception=N/A`

### Task MTS-10: 打通真人只读身份

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 仅在 Traces GET 接入已验证的人类会话，按 ADR-MTS-03 和 06 读取 MTS-12 的绑定。

**Out of scope:** 下一行为由 MTS-11 承接，本卡不提前实施。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/contract/git_protocol/http.rs:355 普通查询走 trace_http_auth，Bot 为独立分支 |

**Acceptance criteria:**

- [x] 授权账号读取自己的合成项目
- [x] 未绑定账号不可读
- [x] 同项目撤权下一次请求生效
- [x] 未登录为 401
- [x] 混合身份拒绝
- [x] 现有 Bot 权限不扩大
- [x] Git 发布认证保持原样
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_human`

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-12 交付的「登记真人账户绑定」验收结果。

**Deliverables:** N/A

**Implementation write set:** src/api/router/traces_router.rs、src/contract/git_protocol/http.rs、src/ceres/traces/auth.rs、tests/integration_traces.rs、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/api/router/traces_router.rs、src/contract/git_protocol/http.rs、src/ceres/traces/auth.rs、tests/integration_traces.rs

**Docs and compatibility impact:** docs/refactoring/traces.md。校对本卡行为、限制和兼容说明。

**Rollback mode:** revert

**Migration and rollback:** 隔离读面并恢复已验证的兼容版本。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=打通真人只读身份; recovery=隔离读面并恢复已验证的兼容版本; complete=yes; self-contained=yes; AC=7/8; VER=1/8; landing=3; prod-files=3; scope=M; deps=MTS-12; writeset=序列化于 MTS-12; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task MTS-11: 实测归档复用与读取成本

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 在隔离栈回放新旧 Libra 输入，记录存储账、接口一致性和逐用户授权结果。

**Out of scope:** 生产部署与真实租户数据迁移永久排除，本卡只使用隔离环境。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 基线 | src/jupiter/storage/trace_object_storage.rs:41 对同键执行幂等写 |

**Acceptance criteria:**

- [x] 旧大对象分页符合 ADR-MTS-05 读取上限
- [x] 新增唯一正文成本通过共享门槛
- [x] 同 tip 重试不新增可见对象
- [x] 回放后目录与重建前一致
- [x] 长正文分页逐字节通过
- [x] 两种存储状态均有实测
- [x] 逐用户撤权通过
- [x] 逻辑正文不另存整份数据库副本
- [x] ER-06 逐文件验收下列文档同步。

**Verification:**

- [x] `source .env.test && cargo test --test integration_traces traces_snapshot_storage`
- [x] 执行共享负载，按本卡验收项在实施证据汇总登记逐项结果及该阶段实际依赖 SHA（后续仓库未参与时明确记 N/A）

**Full-suite trigger:** 逐卡 A/B、fmt、严格 Clippy。MTS-13 升版后执行最终全量。

**Dependencies:** MTS-10 交付的「打通真人只读身份」验收结果。DEP-MTS-01，LTS-05 的新旧布局输入与 Git 恢复记录，供 MTS-11 复验。MTS-01 可使用旧版 writer 独立启动。

**Deliverables:** N/A

**Implementation write set:** tests/integration_traces.rs、docs/refactoring/traces.md、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** tests/integration_traces.rs

**Docs and compatibility impact:** docs/refactoring/traces.md。校对本卡行为、限制和兼容说明。

**Rollback mode:** revert

**Migration and rollback:** 隔离读面并恢复已验证的兼容版本。不删除原始对象；增量表 down 为空，按本卡 Verification 复核。

**Security and privacy:** 遵守 ADR-MTS-03，只读取已授权流的可见对象。

**Performance budget:** 受协议预算约束，性能矩阵见下。

**Estimated scope:** M

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=实测归档复用与读取成本; recovery=隔离读面并恢复已验证的兼容版本; complete=yes; self-contained=yes; AC=8/8; VER=2/8; landing=0; prod-files=0; scope=M; deps=MTS-10,DEP-MTS-01; writeset=序列化于 MTS-10; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task FIX-MTS-01: 恢复测试模块顺序

**Task type:** implementation

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 将 admission.rs、storage/mod.rs 内的 tests 和 object_storage.rs 的 exact_range_tests 连同 #[cfg(test)] 原样移到所在文件末尾，消除 Rust 1.101.0 的 items_after_test_module 诊断。

**Out of scope:** 生产行为、测试内容、断言、版本文件、工具链、工作流与 lint 配置。

**Current evidence:** [运行 51698657613](https://github.com/gitmono-dev/mega2/actions/runs/51698657613) 在 59b85ed 的 Linux repository gates 报错，位置分别为 src/ceres/traces/admission.rs:204、src/jupiter/storage/mod.rs:891 和 src/jupiter/storage/object_storage.rs:39。该修复超出 release 卡写集。

**Acceptance criteria:**

- [x] 三个测试模块移到文件末尾，模块本身逐字保持。
- [x] 除分隔空行及移位外，其余代码不变。
- [x] 原三个测试模块的用例均命中并通过。
- [x] 不减弱任何 lint 或测试门。

**Verification:**

- [x] 对照 59b85ed，移除三个完整测试模块后逐文件比对其余内容，另核模块原始字节及末尾位置。
- [x] `source .env.test && cargo test -p mega2 --lib ceres::traces::admission::tests::`
- [x] `source .env.test && cargo test -p mega2 --lib jupiter::storage::tests::`
- [x] `source .env.test && cargo test -p mega2 --lib jupiter::storage::object_storage::exact_range_tests::`

**Full-suite trigger:** 逐卡 A/B、cargo +nightly fmt --all --check 和 cargo clippy --all-targets --all-features -- -D warnings。记录实际工具链，核验 1.101.0 下原诊断消失，MTS-13 最终树重新执行三门及两个构建。

**Dependencies:** MTS-11 及其原始受审成员交付。来源为已发生的失败运行，不以 MTS-13 验收完成为前置。

**Deliverables:** N/A

**Implementation write set:** src/ceres/traces/admission.rs、src/jupiter/storage/mod.rs、src/jupiter/storage/object_storage.rs、docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** N/A

**Files likely touched:** src/ceres/traces/admission.rs、src/jupiter/storage/mod.rs、src/jupiter/storage/object_storage.rs

**Docs and compatibility impact:** N/A，仅改变单元测试模块位置，公开行为与数据格式不变。

**Rollback mode:** forward-only

**Migration and rollback:** 无迁移。保留已推送提交，失败则阻止打标并以新提交前滚。用本卡验证命令复核模块完整性，保持现行稳定版可用。

**Security and privacy:** 仅记录测试计数及运行号。

**Performance budget:** 无生产路径变化。

**Estimated scope:** S

**Version increment:** N/A

**Release boundary:** plan release child of REL-01

**C/D coverage from:** MTS-13

**Granularity:** `type=implementation; axis=恢复测试模块顺序; recovery=前滚保留原始测试; complete=yes; self-contained=yes; AC=4/8; VER=4/8; landing=2; prod-files=3; scope=S; deps=MTS-11; writeset=串行于 MTS-11 后; release=plan release child of REL-01; split-from=N/A; exception=N/A`

### Task MTS-13: Traces 双仓配对发布

**Task type:** release

**Lifecycle / Acceptance:** in-progress / locally-accepted

**Description:** 按 REL-01 完成本仓的聚合验收和唯一配对版本交付。patch 已在 59b85ed 递增，恢复时只核对原版本持平。

**Out of scope:** 新产品行为、其他计划的文件、生产数据变更。

**Current evidence:** 两仓稳定版本 v0.45.14，Mega2 59b85ed 已升至 0.45.15。运行 51698657613 的 Clippy 失败，原本地通过证据保留。本轮勾选仅在 FIX-MTS-01 后按最终树重新核对。

**Acceptance criteria:**

- [x] 最终候选完整覆盖全部成员的受审提交。
- [x] 新旧归档和真人读取兼容性满足 patch 发布条件。
- [x] 发布差异没有携带无关工作。
- [x] 本仓手写发行说明通过评审。

**Verification:**

- [x] 按成员 SHA 回查最终被测树中的全部新增守卫执行结果，逐项注明命中数。
- [x] 对照 LTS-05、MTS-11、TUI-08 的联调证据复核兼容矩阵。
- [x] 对照独立基线审核逐路径变更及共享文件的每段差异。
- [x] 逐项审查 Highlights、用户可见变化、兼容配置与迁移、验收结果、已知限制。

**Full-suite trigger:** 按 AGENTS.md 运行三门和两个构建。Mega2 在 bump 后执行 cargo +nightly fmt --all --check、cargo clippy --all-targets --all-features -- -D warnings、source .env.test && cargo test --all、cargo build 和 cargo build --tests，两项构建零告警。

**Dependencies:** MTS-11,FIX-MTS-01,DEP-MTS-02。通过传递依赖覆盖本计划全部成员，TUI-08 以 MTS-11 受审构建完成真实浏览器验收。

**Deliverables:** v0.45.15 发布记录和本仓 C/D 实证。

**Implementation write set:** docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Release write set:** Inherited（Cargo.toml 的 version 与 Cargo.lock，由 MTS-13 唯一写入）

**Files likely touched:** docs/plan/plan-20261222-traces-snapshot-read.md、docs/plan/plan-status.md、docs/plan/README.md

**Docs and compatibility impact:** 同步计划、状态总表和索引。保留旧归档、已支持的旧客户端与 v1 字段，能力不足不激活新页面。

**Rollback mode:** immutable-release

**Migration and rollback:** 在投影回放、旧客户端及撤权验证全部通过前保持新读面隔离，保留原始归档和现有表。异常时关闭新入口、排空读请求，保留 Git 访问，按 REL-01 前滚并重跑受影响的整栈验证。

**Security and privacy:** 仅留脱敏证据与公开发布标识。

**Performance budget:** 复核既有容量与延时门槛，不调整阈值。

**Estimated scope:** S

**Version increment:** patch

**Release boundary:** plan release point of REL-01

**C/D coverage from:** self

**Granularity:** `type=release; axis=Traces 双仓配对发布; recovery=已推送只前滚; complete=yes; self-contained=yes; AC=4/12; VER=4/12; landing=0; prod-files=0; scope=S; deps=MTS-11,FIX-MTS-01,DEP-MTS-02; writeset=串行发布; release=plan release point of REL-01; split-from=N/A; exception=N/A`

## 测试矩阵

| 场景 | 输入 | 验收 |
|---|---|---|
| 正常追加 | 同一流内 S1 的 100 次追加，S2 穿插两个检查点 | S1 和 S2 的真实归属独立，按清单逐个还原 |
| 边界 | 空、缺失、部分、无末尾换行、CRLF、多字节字符、长行、重复块 | 明确状态，不拼接不同快照，不截断字符 |
| 旧新混合 | 旧单片、旧 50 MiB 多片、新多片、相同内容不同布局 | 对应快照的逻辑字节相等，允许 OID 不同 |
| 阈值 | 软目标和 50 MiB 前后各一字节、999/1000 片 | 与源端硬限制和三位编号一致 |
| 恢复 | 失败重试、重启、索引滞后、追加后回退版本 | 无数据丢失，区分原始归档与可查询状态 |
| 真人读取 | A 获权、B 无权、A 撤权、同流不同会话 | 逐请求鉴权，错误不泄漏正文 |
| MTS-14 | 失败候选、不可见树和两流 | 指定流恢复时保留原归档 |
| FIX-MTS-01 | Rust 1.101.0 严格 Clippy 及三个测试模块 | 原诊断清零，原用例保持 |
| MTS-13 | 最终树与两仓 tag | 逐卡内容一致，两侧版本镜像均成功 |

## 追溯表

| 任务 | 目标 | 测试筛选词 | 关键判据 |
|---|---|---|---|
| MTS-01 | 冻结跨仓读取契约 | oracle | 记录真人身份联调所需的绑定与撤销步骤 |
| MTS-02 | 增加可重建投影表 | schema | 旧读写进程可继续工作 |
| MTS-03 | 提取可信的快照描述 | descriptor | 空资源与损坏区分 |
| MTS-04 | 增量维护快照投影 | project | 只投影已发布的可见对象 |
| MTS-05 | 重放历史并切换代际 | rebuild | 隔离故障流并保持已提交水位 |
| MTS-14 | 按流重建命令 | rebuild_cli | 仅显式重启未完成候选，旧归档字节不变 |
| MTS-06 | 修正会话目录与详情 | sessions | 旧标识无歧义时可解析 |
| MTS-07 | 按会话限定检查点 | checkpoints | 详情与列表代码关联一致 |
| MTS-08 | 从归档分页读取正文 | transcript | 禁用搜索不影响可读正文 |
| MTS-09 | 对齐搜索归属 | search | 未授权项目不可检索 |
| MTS-12 | 登记真人账户绑定 | binding | 既有 PAT 与 SSH 绑定测试通过 |
| MTS-10 | 打通真人只读身份 | human | Git 发布认证保持原样 |
| MTS-11 | 实测归档复用与读取成本 | storage | 逻辑正文不另存整份数据库副本 |
| FIX-MTS-01 | 恢复测试模块顺序 | admission、storage、exact_range_tests | 原样移位并通过严格 Clippy |
| MTS-13 | Traces 双仓配对发布 | REL-01 | 仅一次配对版本发布且双仓 D 成功 |

## 里程碑验收与回滚

MTS-14 在 MTS-05 后独立验收按流重建命令，再交 MTS-06 开启目录实现。FIX-MTS-01 解除工具链阻断，MTS-13 在三仓联调完成后按 REL-01 执行，签名、远端引用、CI 和版本镜像证据按两个 SHA 分开核验。

MTS-11 以 MTS-10 加本卡测试的服务端候选构建直接验证 Git、九条上游路由、恢复及身份。复用基线 MegaUI 的登录会话回调，禁止要求新工作区、TUI-01 或 TUI-08 先通过。按 ADR-MTS-04 执行入口隔离、重建、混合批推和旧 CLI 回归。对所有合成归档逐页检查 API text 的 UTF-8 串联字节、摘要、空页终止及资源归属。用真实会话 A/B 与撤权验证上游，未满足则不得向 TUI 移交。

### 故障恢复矩阵

按责任层执行。上传归 LTS-05，API 恢复归 MTS-11，真人浏览器归 TUI-08。其他层仅供故障分流，不反向阻塞本仓验收。

| 症状 | 处理 | 恢复验证 |
|---|---|---|
| 上传失败 | 保留本地历史，确认远端 tip 后重试 | 已发布 tip 与唯一对象数 |
| Git 正确而 API 缺页 | 停止开放有误的读面，重建投影 | Git 与分页字节摘要相等 |
| 用户切换后数据残留 | 关闭入口并清空本地状态 | 双用户真实浏览器复验 |

## 风险登记

| 风险 | 负责人 | 限制措施 |
|---|---|---|
| 小块导致对象数量上升 | Libra | 同时测对象数、清单大小和 Push 预算 |
| 历史投影与新写并发 | Mega2 | 固定水位重放，切换前比较与重试 |
| 上游未启用或身份不可用 | MegaUI | 保持入口关闭，记录依赖，禁止使用共享令牌 |
| 重建误用 --restart | MTS-14 | 验证指定流和未完成代，拒绝隐式重启 |
| 严格 Clippy 阻塞 | FIX-MTS-01 | 原样移位，复验本地及远端质量门 |
| 版本占用或未通过发布门 | MTS-13 发布者 | 暂停发布，核对 SHA 后依 REL-01 恢复 |

## 性能与容量摘要

### 共享样本与判定口径 R2

LTS-01 定义样本，MTS-01 可独立按下列算法构造。S1 每轮追加 100 行，共 100 轮。第 i 行（0..9999）的 ASCII 前缀为 `{"seq":i,"text":"`，i 替换为无前导零十进制。追加小写 x，最后追加双引号、右花括号、LF，使整行恰为 1024 字节。计量点为脱敏后交给 writer 的确定性输入，断言末轮 SHA-256 为 `e36d54cf82011f698f6cc2a60a6980208159e1d049a7dd0f2a58d224523768ae`。真机 hook 另用受支持 provider 的合成会话证明采集，不能假设任意 JSONL 会触发 100 个 Turn。

| 软目标 | 不同正文 OID | 清单中引用次数 | 唯一正文 B | 放大 |
|---|---:|---:|---:|---:|
| 旧 50 MiB | 100 | 100 | 517120000 | 50.5000 |
| 64 KiB | 250 | 7938 | 13279232 | 1.2968 |
| 256 KiB | 138 | 2022 | 23240704 | 2.2696 |
| 1024 KiB | 109 | 544 | 60989440 | 5.9560 |

上表为按行边界枚举前缀的理论对照。按每个独立空栈、单 stream、单 hash_kind 的 S1 最终可达正文 OID 集合去重。实测分母 10,240,000 B，门槛 ≤3 倍且相对旧版减少 ≥90%，不能用总传输量代替。选达标且唯一对象最少的候选，预计 256 KiB。逐轮 push，扫描最终键与 manifest 交叉核对，另计遗留未引用对象、全部 Git 字节、PACK、投影及关联行、每轮 P95 和峰值 RSS。新旧策略同硬件同配置，记录预热、样本数、版本。相同 tip 重试增量须为零。中间插入、截尾和布局切换另测，不承诺其稳定前缀。

将 S2 的两个 checkpoint 插在 S1 第 20、80 轮之后，排除在 S1 容量统计之外。另建小样本 F，含同一流两个会话、重复 part、多字节跨页、末尾唯一标记、空与缺失正文。旧单片与新多片用相同逻辑输入分开归档。真实文件采集遵守 observed_agents/transcript_source.rs:49 的 16 MiB 上限，越界只验原拒绝或降级语义。50 MiB ±1、999/1000 片及超限逻辑长度使用独立 writer、构造归档或计数 reader，不通过放宽采集限制制造样本。

### 交付证据与停止条件

MTS-01 在 tests/integration_traces.rs 建立可重跑的隔离栈准备入口，登记命令、固定版本、临时项目、server_id、测试身份及绑定方式、探活与销毁步骤，不记录密钥。LTS-05 和 MTS-11 必须各自在 SHA-1/256 × legacy/active 四组独立空栈执行新旧对照，记录每组 stream、tip、计数和摘要。每次核查数据库实际状态，禁用、跳过或无测试命中均不算通过。TUI-08 复用这四组已验证归档和相同服务构建，重新 push 小样本 F，补齐浏览器验证。服务或输入变化则重跑受影响的上游矩阵。各仓仅对下列本层门负责，后继测试不作为上游完成的前置。

## 兼容与文档收口

保留现有 API 字段并记录区间语义、旧 ID、游标失效及降级行为。校对 OpenAPI 与 docs/refactoring/traces.md。禁止Git 原始归档写入强制依赖历史补建完成。 若受测契约发生变化，先更新受影响卡、依赖与写集并复审。

## 实施证据汇总

### 2026-12-25 19:13:13 UTC · MTS-13-R2 · in-progress / locally-accepted

前项 `3c9ddb56f474b9765139f287a908e481d697652d`。

- 升版修复树复验。构建和测试构建均无告警。远端验收仍待执行。
- 受测内容 SHA-256 fd439cdd0848b62e8a1bad9f963b0b091c7d715672fa3042b182ec47f589ea17，工具链 Rust 1.101.0 (4fe83d837)，独立复审 PASS。
- all 通过 4353，失败 0，忽略 3，必需项跳过 0。
- coverage · 四组正式 Libra 0.30.811 实测、八组新旧归档主副本逐页回放及浏览器内容一致。
- fmt · cargo +nightly fmt --all --check 通过。
- clippy · Rust 1.101.0 全目标全特性 Clippy 严格模式通过。
- all_tests · OrbStack 共享挂载删除可见性异常、原生卷属主与宿主 Git 不兼容以及并发推送夹具启动失败后，原生卷上 14 个 SSH 用例读取 known_hosts 失败，改为仅两项 HTTP 往返用例使用原生卷，另外 123 项 Traces 及其它套件保留宿主挂载，native_push_hash 串行。原生卷并行时 SHA-256 曾报 Stale NFS file handle，最终两项串行均首次通过，125 项逐名命中一次。保留 Git 参数和全部断言，定向通过后从头执行 cargo test --all，4353 通过，3 默认忽略。
- build · cargo build 无错误和告警。
- build_tests · cargo build --tests 无错误和告警，17 项二进制依赖路径均属本次发布目录。
- independent_review · 独立复核最终树、守卫命中、发行说明和版本保持，结论通过。
- AC1 · 原有成员逐一验证签名、DCO 及写集，MTS-13 59b85ed 与 FIX-MTS-01 3c9ddb56f474b9765139f287a908e481d697652d 顺序核验，受测清单按相对路径排序，含 36 份功能测试及文档文件和 2 个 Cargo 文件。
- AC2 · 旧读端 408/408，候选回读旧归档 408/408，正式 0.30.811 的 SessionEnd 在四组主副本和真人浏览器中均逐字一致。无需改变归档格式或强制同步升级客户端。
- AC3 · 对照 1120388b，36 份功能、测试和文档、两份版本文件和三份 Traces 计划，未混入 Pi 或 deploy。
- AC4 · 英文发行说明经独立审阅通过，SHA-256 7d219d982a4d0c5d2191cbec1e373610e7696af476b56f3a70207eee6ba7cc5c。
- VER1 · 最终树 46 项各命中 1 次，按卡 01、02、03、04、05、14、06、07、08、09、12、10、11 计 2、3、5、7、6、1、1、1、5、14、1、2、1，跨卡同项去重。中间守卫 06 两项、07 和 08 各一项分别命中 1 次。 PLAN b0dc363e13a8、MTS-01 badea026f98c、MTS-02 ee800b37f2ca、MTS-03 bcd2168fa21f、MTS-04 c493ae0145b2、MTS-05 b75abd9f89db、MTS-14 91bac5cc30db、MTS-06 d5bbe1977f6c、MTS-07 7eb7e17cf44f、MTS-08 83731a250890、MTS-09 565741697702、MTS-12 f372a2e20180、MTS-10 07791367f763、MTS-11 48c498dde768。 FIX-MTS-01 3c9ddb56f474 原有三组测试 15、5、2 项各命中一次。
- VER2 · 交叉核验八栈 816 份快照、31968 页、4136960160 字节，主副本、旧布局、授权撤销及恢复通过。四组正式版各 833177 字节、7 页。
- VER3 · 对照基线及逐卡收据，检查 1073 个跟踪文件，三个测试模块内容与其余代码逐字相同，签推的版本文件保持不变。
- VER4 · 核对手写说明五节，覆盖检查点阅读、分片、搜索、重建、配置与迁移、验收数据和访问限制。

### 2026-12-25 01:46:44 UTC · MTS-13-R2 · in-progress / 空

前项 `3c9ddb56f474b9765139f287a908e481d697652d`。

- FIX-MTS-01 已签名提交 `3c9ddb56f474b9765139f287a908e481d697652d`，gpgsig 与 DCO 已核对。
- MTS-13 恢复待验，保持 0.45.15 版本面，最终 C 门尚未记为通过。
- signed_commit · 签名验证成功，父提交为 59b85ed，签署人和 DCO 一致。
- unchanged_version · Cargo.toml 和 Cargo.lock 与 59b85ed 逐字相同，仍为 0.45.15。

### 2026-12-25 01:45:57 UTC · FIX-MTS-01 · in-progress / locally-accepted

前项 `59b85edde68ebbd774b92e4db6819468e8b16b73`。

- 修订复审 PASS，计划与两份索引 SHA-256 5d36ca2afc27836254b33fa88578e47b75989b91efb0c2a467f63377556f322c。
- 受测内容 SHA-256 bf4f71af75ed1cb55947ca40bdcd1198c8ba44e3cf398342b667317ff90910a3，工具链 Rust 1.101.0 (4fe83d837)，独立复审 PASS。
- admission 通过 15，失败 0，忽略 0，必需项跳过 0。
- storage 通过 5，失败 0，忽略 0，必需项跳过 0。
- exact_range 通过 2，失败 0，忽略 0，必需项跳过 0。
- plan_review · 独立复核 v0.3.2 的修复依赖、版本归属和前滚窗口通过。
- module_diff · 去除测试块和分隔空行后，三个文件与 59b85ed 逐字节相同。
- fmt · cargo +nightly fmt --all --check 通过。
- clippy · 在 Rust 1.101.0 本地复现原三处诊断，移位后全目标全特性严格 Clippy 通过。
- independent_review · 独立核对模块移位、生产文件内容、测试结果和写集通过。
- AC1 · 三个测试块含条件属性逐字相同，均移至文件末尾。
- AC2 · 去除测试块和分隔空行后，三个文件与 59b85ed 逐字节相同。
- AC3 · 逐模块运行 15、5、2 项，22 项全部通过。
- AC4 · 严格 Clippy、格式和测试命令没有豁免，工作流未变。
- VER1 · 逐文件核对原始提交和补丁重放，分别验证模块及其余内容的 SHA-256。
- VER2 · admission 的 15 项测试全部通过。
- VER3 · storage 模块 5 项测试全部通过。
- VER4 · exact_range_tests 两项全部通过。

### 2026-12-25 01:17:31 UTC · MTS-13 受阻，FIX-MTS-01 待评审

Mega2 main `59b85edde68ebbd774b92e4db6819468e8b16b73` 已核对签名头和 DCO。Cargo.toml 与 Cargo.lock 的 mega2 版本均为 0.45.15。MegaUI main `25743070994b4ecde8b1e07eb47a37c3340c5e74`。读取两个远端 refs/tags/v0.45.15 均返回 404。2026-12-25 01:11:56–01:11:58 UTC，运行 51698657613 的 Check all targets and features 在三处测试模块上拒绝 items_after_test_module。归类为确定性编译门失败，未对原提交重试。C 尚未完成，配对版本尚未发布。原验收记录仅适用于原树。

### 2026-12-24 23:00:52 UTC · MTS-13 · in-progress / locally-accepted

MTS-11 前项48c498dde7688df47d8f877e6599cdd87fd7f820，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 8415533494eea070c1a0f8e673e98204018ad4ddd258973fe6be806283813485。通过 4353，失败 0，跳过 3，必需项跳过 0。独立复审 PASS。
- A · 逐卡 124 项验收及验证条目通过，集成测试 integration_traces 125 项、跨层接口 16 项通过。
- B · 对比八栈原文与分页，核验旧版导出、重建一致性、真人授权和浏览器读取。全量测试 4353 项通过，3 项默认忽略，必测未跳过。
- static · 验收候选格式、严格 Clippy、构建与测试构建通过。升版树另行重新验证。
- review · 独立复审通过，已复核各成员提交、功能和测试文件、逐卡验收与发行说明。远端验收另计。

按验收项与验证项原顺序逐条记录：

1. 逐提交检查父链、签名、DCO 和分卡写集。末树与受审文件逐字一致，末项 48c498dde7688df47d8f877e6599cdd87fd7f820。
2. 旧读端 408/408，候选回读旧归档 408/408，正式 0.30.811 的 SessionEnd 在四组主副本和真人浏览器中均逐字一致。无需改变归档格式或强制同步升级客户端。
3. 相对 1120388b 逐文件检查 34 个功能、测试和文档文件及三份计划文件，无 Pi 或 deploy 改动。
4. 英文发行说明经独立审阅通过，SHA-256 7d219d982a4d0c5d2191cbec1e373610e7696af476b56f3a70207eee6ba7cc5c。
5. 最终树 46 项各命中 1 次，按卡 01、02、03、04、05、14、06、07、08、09、12、10、11 计 2、3、5、7、6、1、1、1、5、14、1、2、1，跨卡同项去重。中间守卫 06 两项、07 和 08 各一项分别命中 1 次。 PLAN b0dc363e13a8、MTS-01 badea026f98c、MTS-02 ee800b37f2ca、MTS-03 bcd2168fa21f、MTS-04 c493ae0145b2、MTS-05 b75abd9f89db、MTS-14 91bac5cc30db、MTS-06 d5bbe1977f6c、MTS-07 7eb7e17cf44f、MTS-08 83731a250890、MTS-09 565741697702、MTS-12 f372a2e20180、MTS-10 07791367f763、MTS-11 48c498dde768。
6. 交叉核验八栈 816 份快照、31968 页、4136960160 字节，主副本、旧布局、授权撤销及恢复通过。四组正式版各 833177 字节、7 页。
7. 从独立 main 基线逐卡复核变更与签名链。功能文件与终态验收树逐字相同，共享索引只追加 Traces 和修改快照时间。
8. 核对手写说明五节，覆盖检查点阅读、分片、搜索、重建、配置与迁移、验收数据和访问限制。

### 2026-12-24 22:06:37 UTC · MTS-11 · in-progress / locally-accepted

MTS-10 前项07791367f763b51bdae80d297b1e9e0395b65c50，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 8415533494eea070c1a0f8e673e98204018ad4ddd258973fe6be806283813485。通过 5，失败 0，跳过 0，必需项跳过 0。独立复审 PASS。
- A · 11 累计树，双存储与双对象格式、双版 CLI、压力预算及跨仓主副本矩阵。计数延迟 P95 3.956 ms，最慢 64.742 ms，真实 HTTP 3200 页 P95 6.044 ms，最慢 233.574 ms。it 1/1，old-cli 1/1，peak 1/1，budget 2/2，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. 50 MiB 单片 3200 页、首次加载 1 次、额外 0 B，清退后再次装载；8 请求并发峰值 2，取消归还许可。实际独立进程索引、重放、分页额外 RSS 61.547、63.234、55.203 MiB。
2. 四种组合中 S1 去重字节均从 517120000 降为 23240704，减少约 95.51%，summary.json 中八套新栈各完成 102 轮。
3. 真实 push 重放同一 tip 后直接核对 trace_object 可见数不变；八个独立 writer 组也保持 102 次更新。
4. 四组双布局输入重建后复验目录、快照归属、主副本摘要和逐页读取，见 integration/logs/audit-34681 至 34684。
5. 八组主读合计 816 快照、31968 页、4136960160 字节逐一比对。旧双片 52428827 字节另按 401 页对照主副本。
6. traces_snapshot_storage 覆盖 legacy 和 active 各自 SHA-1、SHA-256；两版 CLI 各 4 组，五个读取命令完整通过。
7. 四组 revoke 日志逐用户检查主副本和 BFF，A2 撤权后 B 仍不可读，恢复后核对两类身份边界。
8. 迁移和写入链只保存资源引用、位置、摘要和片段索引；实际读取不依赖搜索，旧归档重放后 SHA-256 不变。
9. docs/refactoring/traces.md 已核对快照映射、按流恢复、正文来源和真人权限。此卡仅扩展验证矩阵，现有说明与行为一致。
10. traces_snapshot_storage 完整矩阵，原始用例和临时 CLI 对照各 1/1，另附 11-peak.log 和 11-budget.log。
11. 隔离联调二进制 SHA-256 见 integration/logs/binaries.sha256 及 summary.json。Mega2 12c2d5e7cef76a2aef52b5dffd434dbbbecc94792142dbb52a93e209510c8a11，Libra 新旧 writer 分别 cdb5d3997e6d6caaad0a36e5e1551519cbd79306941ed9a0aa89435756e8b5e7、51bededc80abfbed16b2ea011e8659399523b6691313e289a4a52970c0316827，MegaUI 服务入口 015a000c6ea70a895a8d267292f02f270431927416ad3a9f068ba07f2a6e1592。

### 2026-12-24 22:06:28 UTC · MTS-10 · in-progress / locally-accepted

MTS-12 前项f372a2e201803a316de210f0c59abec65e3f92e3，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 45be3af9de8b17ad7158b9d06e09609a9eb1e50791f8f345474eec817314cda8。通过 717，失败 0，跳过 1，必需项跳过 0。独立复审 PASS。
- A · 10 累计树，独立数据库真人授权及协议冒烟，release 构建后 HTTP 10/10 含 CL push、拒绝 tag 及 LFS 往返。it 1/1，api 668/668 默认忽略 1，openapi 2/2，smoke 1/1，lib 45/45，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. WebOracle 的有效 A 被授予目标 viewRepo 后解析 /project 返回 200，另有四组真实 Better Auth 主从和 BFF 登录验收。
2. 未绑定的 B 访问同项目为 404，轮换到 B 后即使身份有效，仍需另有目标权限。
3. 轮换 A 到 B 后 A 紧接着访问 404，重新绑定后恢复 200，退役后再访问 404。
4. 无凭据访问目标解析接口返回 401，真实主、副本与 BFF 一致。
5. Cookie 与 Authorization 混用返回 401，双 Cookie 也不能合并身份。
6. spb05_delegated_bot_read_intersection_write_not_found_and_enforcement_fail_closed 复验权限交集、拒绝写入和模式错误关闭。
7. HTTP 原有令牌仍可单独读取，原样运行 release 版 git_protocol_smoke.sh，显式开启 push 和 LFS，10 项全部成功。
8. docs/refactoring/traces.md 核对 Website 会话、Cedar、稳定身份、绑定和逐请求授权，明确真人只读边界。
9. traces_snapshot_human 覆盖凭据轮换、退役与目标权限验证，同时运行 OpenAPI、API 和 Git 协议守卫。

### 2026-12-24 22:06:19 UTC · MTS-12 · in-progress / locally-accepted

MTS-09 前项56574169770296bf914e16d894a77d62744697a2，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 450bcf8edf2db63cd8bbe7df8b7ce3fc71ccafe1cd30f140f978e3a156394f9b。通过 197，失败 0，跳过 0，必需项跳过 0。独立复审 PASS。
- A · 12 累计树，CLI 绑定轮换退役、原凭据兼容性及授权存储验证。it 1/1，existing 2/2，cli 13/13，commands 137/137，lib 44/44，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. 新数据库使用独立 principal UUID 和实际 CLI，把校验成功的账户登记到 web_account，绑定记录保持稳定账户 ID。
2. 已存在的有效凭据再次绑定同一或另一 principal 都失败。
3. rotate 从 A 到 B 保持 owner，旧行 retired_at 有值，新记录 namespace=web_account、credential_id=B 且有效。
4. 用 retire 操作后立即读回新凭据 retired_at，10 卡继续验证 HTTP 下一次访问。
5. 账户和会话不匹配、未知 ID、混合两个 Cookie 均拒绝，创建的身份及凭据计数都是 0。
6. 同一累计树补测 accepts_real_sources_with_explicit_principals 和 rotation_conflicts_and_retirement_keep_history 2/2，覆盖原有凭据与历史。
7. 逐一核对 docs/refactoring/traces.md、docs/user-guide.md、docs/user-guide.zh.md 中具名配置、web_account、单行标准输入和轮换退役。
8. traces_snapshot_binding 1/1 使用隔离认证回调及真实命令，另有联调实测 Better Auth 绑定登录与撤权。

### 2026-12-24 22:06:11 UTC · MTS-09 · in-progress / locally-accepted

MTS-08 前项83731a2508908865f57f695a89e650fc7963b6e1，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 1e3ad37bcbb5e67f72ee3ee5d2d1e549297d8e4400f3cb16b8a0bff52a7ffd09。通过 704，失败 0，跳过 1，必需项跳过 0。独立复审 PASS。
- A · 09 累计树，真实入口隔离、双版 CLI、API 及 OpenAPI 运行时验证。it 1/1，old-cli 1/1，api 668/668 默认忽略 1，openapi 2/2，lib 32/32，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. 06、07、08 的正式旧链均未公布 v2，09 的完整会话、快照、正文及搜索链同时对外并声明 snapshot_read_version=2。
2. Libra 0.30.810 和官网 0.30.811 均完成 capabilities、sessions、show、checkpoints 与 transcript，用列表 ID 读取正确详情及正文。
3. 隔离代理同端口在真实 push 前后将 REST 根与 capabilities 返回 503，仍能 push、同 tip 重试和 fetch，HEAD 与 FETCH_HEAD 一致。
4. 实际推送三份快照，检索 first、second、4999 分别定位 aa01、aa02、aa03，验证原始 UTF-8 范围及切片 SHA-256。
5. search_pins_unique_evidence_and_exact_utf8_ranges 在复用内容中核对唯一证据、成员和范围；MTS-04 真实重复正文投影只有两流各一个片段。
6. 对搜索命中的 session_id 与 checkpoint_id 再读取详情和全部正文，核对 key、总长及原始字节。
7. literal_search_reports_the_unavailable_reason_before_touching_the_database 和 capabilities_readiness_never_advertises_unserved_search 覆盖不可用状态。
8. 09-old-cli.log 无凭据请求返回 401，另一个已认证但只拥有其他项目权限的凭据对该流检索返回 404。
9. docs/refactoring/traces.md 核对 v2 切换、按流搜索代表证据、早期及末轮归属和重建状态。
10. traces_snapshot_search 实际执行，命中搜索分页、快照绑定及无效游标，补充真实双 CLI 与入口隔离。

### 2026-12-24 22:06:03 UTC · MTS-08 · in-progress / locally-accepted

MTS-07 前项7eb7e17cf44f82f88e67f30818455e0185d86204，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 e9dd1786289571822075264ddc1fa5e12aebb823222bad319018fbad34c610fe。通过 7，失败 0，跳过 0，必需项跳过 0。独立复审 PASS。
- A · 08 累计树，候选分页、冷读限额与旧入口双 CLI；50 MiB 单片完整计数及压力数据同步见 11-budget.log 和 11-peak.log。it 1/1，old-cli 1/1，lib 5/5，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. 50 MiB 单片逐字节校验 3200 页、加载 1 次，缓存清退重读，8 个并发请求上限 2。最终候选 11-peak.log 逐页实测额外 RSS 55.203 MiB。
2. 以汉字中间的 UTF-8 边界切片，在首轮返回 abc 后用游标恢复，另测四字节字符冷加载与重试。
3. 重复 abc 分片位于正文首尾，复原结果 abc中abc 和 SHA-256 完全一致。
4. 真实同流会话与检查点组合逐项校验，错误组合返回 UnknownScope。
5. 重新指定内容摘要后复用旧游标，触发 InvalidCursor，检查游标作用域含代、资源及偏移。
6. 不可见对象、错误正文对象、空正文唯一 part 缺失均返回 ObjectIntegrity。完整空正文单页结束。
7. 将同一记录切换为 unredacted 且 redacted 为假，正文读取统一拒绝。
8. from_git_without_search 在不依赖片段搜索的独立存储中跨 part 逐字节验证正文。
9. docs/refactoring/traces.md 核对 UTF-8 取页、冷加载配额、可见性与受损档案返回条件。
10. traces_snapshot_transcript_before_cutover 命中旧入口，另运行 0.30.810、官方 0.30.811 的五条 CLI 命令并核对未公布 v2。

### 2026-12-24 22:05:54 UTC · MTS-07 · in-progress / locally-accepted

MTS-06 前项d5bbe1977f6cdd367681462814ae9bb24bb4ce0d，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 7d45c14085bdfd454d1f028b90b239fadb2a64e5f6423889cc9b1bddc84eaecb。通过 24，失败 0，跳过 0，必需项跳过 0。独立复审 PASS。
- A · 07 累计树，隔离候选查询与正式旧入口双 CLI 验收。it 1/1，old-cli 1/1，lib 22/22，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. 在首页查询后向相同会话及两个新会话追加快照，第二页仍按 first_seq 和首页水位返回原有记录。
2. 切换至 generation 2 后复用原 checkpoint cursor 触发 InvalidCursor。
3. 会话 two 的分页与会话 one 的列表分别核对归属，legacy 分组仍仅含其自己的检查点。
4. 将 two 的检查点用于 one 的详情，结果为统一的 UnknownScope，对应 404。
5. 持有 two 的 cursor 查询 one 被拒为 InvalidCursor。
6. 验证 checkpoint 资源 byte_end 等于逻辑长度 11，partial 也保留 11 字节。
7. 同个检查点列表项与详情结构逐项相等，包括代码链接，partial 与会话的完整性标记一致。
8. docs/refactoring/traces.md 核对 checkpoint 归属、代码关联与分页边界。
9. traces_snapshot_checkpoints_before_cutover 旧入口实测，另运行 0.30.810、官方 0.30.811 的五条 CLI 命令并核对未公布 v2。

### 2026-12-24 22:05:47 UTC · MTS-06 · in-progress / locally-accepted

MTS-14 前项91bac5cc30dbeb9506ce87187efd43fe73f47fd7，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 a00467796fca9e122a5429073ec6ad45db6fd3b44cdf5c058786d2468ad126dc。通过 24，失败 0，跳过 0，必需项跳过 0。独立复审 PASS。
- A · 06 累计树，旧入口双 CLI 实测，候选链查询与别名验证。it 1/1，old-cli 1/1，lib 22/22，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. 对代理、会话、代码和时间组合条件做交集，时间与提交分属不同 checkpoint 时返回空，撤销时间限制后才命中。
2. 首页固定 tip1；追加至 tip2 及四个新检查点后，第二页仍显示 tip1 及 2 个 checkpoint，同时直接读详情显示 4 个。
3. 候选接口 sessions_generation_and_aliases 中验证目录会话 ID 的详情，正式旧入口另经两版 CLI 读取。
4. 筛选到的会话含两份快照，fallback 独立会话只含一份且标为 incomplete_session，partial 单独标明不完整。
5. 分页时并发插入排序在前、在后的会话及追加已有会话，旧 cursor 排除追加行且最后一页无后继。
6. 复制快照并将 generation 切换到 2，旧会话游标返回 InvalidCursor。
7. 未有投影时读接口 IndexPending，目录 index_pending；追平后返回 indexed 及一致的 accepted、indexed tip。
8. 旧 UUID、原键和 unsupported 前缀别名在同流内唯一时可解析，跨流 UUID、歧义和相邻普通键均拒绝。
9. docs/refactoring/traces.md 核对候选接口隔离、旧标识解析、联合条件和固定水位。
10. traces_snapshot_sessions_before_cutover 命中 1/1，另用 0.30.810、官方 0.30.811 各实跑 capabilities、sessions、show、checkpoints、transcript，均未公布 v2。

### 2026-12-24 22:05:39 UTC · MTS-14 · in-progress / locally-accepted

MTS-05 前项b75abd9f89dbd9012d0b6ca4bbedb6eb8e051c81，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 fa1bf925378a563594617e7bb5a1f62bf3c1c8e3c4f75097695b326daed08d8f。通过 163，失败 0，跳过 0，必需项跳过 0。独立复审 PASS。
- A · 14 累计树，真实仓库双流重建、配置检查、重启限制与 CLI 边界验证。cli-guard 1/1，worker 4/4，cli-probe 1/1，cli 13/13，commands 137/137，lib 7/7，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. 真实命令清除 MEGA_CONFIG，不带 --config，断言错误码非零且 stderr 含 --config 提示。
2. 基于两流的新栈定向重建 primary14，目标代 1 变 2，对照流 control14 保持代 1，两个 indexed_seq 均为 1。
3. resumes_and_rejects_drift 经 worker 重启后从最后一条已提交 replay_seq 继续。默认 repair 不会自动掩盖候选差异。
4. 注入 code_oid、摘要或 part 差异后切代失败，传入 restart 才从归档恢复并通过逐项校验。
5. 第 3 代已切换且无候选时重启被拒，读指针与水位未动。
6. rejects_invisible_root_without_switching 使结构树不可见并断言 worker 错误、保留原代。
7. 真实子命令前后分别排序全部对象路径并对相对路径及内容算 SHA-256，结果不变。
8. 逐文件核对 docs/refactoring/traces.md 、docs/user-guide.md 和 docs/user-guide.zh.md 中具名配置、隔离单流、续传及重启的使用方式。
9. traces_snapshot_rebuild_cli_requires_an_explicit_restart 1/1，输出 14-cli-guard.log。
10. traces_snapshot_rebuild_ 完整筛选器含 CLI 和 worker，输出 14-worker.log。
11. 14-cli-probe.log 同一探针先清除 MEGA_CONFIG 并断言未配置拒绝，未打印认证信息。
12. 显式 --config 启动真实二进制，比较逐流代际、tip、日志水位、投影及归档摘要，结果记录 14-cli-probe.log。

### 2026-12-24 22:05:31 UTC · MTS-05 · in-progress / locally-accepted

MTS-04 前项c493ae0145b2ade7de247daff5f1d1b71afc8268，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 960caef7539b130b5f507d621645b8ec2be640584ad99f045a5dc6c6989de7d9。通过 16，失败 0，跳过 0，必需项跳过 0。独立复审 PASS。
- A · 05 累计树，原始归档重放、跨流故障、双副本一致性校验与并发发布。it 1/1，cross 1/1，replay 5/5，lib 9/9，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. 隔离辅助探针外部推送两流，按候选扫描顺序选第一条流隐藏当前 tip。首流停留第 1 代，第二条健康流完成第 2 代切换。
2. 持有切换锁并取消 worker，核对 generation=1，indexed_seq=1，replay_seq=1 均未变动。
3. traces_snapshot_rebuild 在代 2 对照 aa01 和 aa02 的 code_oid、first_seq、摘要与 accepted tip，并核对代 1 保留。
4. 第一轮事务提交后重建 worker，第二轮从已提交游标继续并切代至 2。旧库无头行时也可从日志重建。
5. 启动 replay 后立即真实 push aa02，等待 generation 2 同时满足新 tip、indexed_seq=2，2 条关联和完整可见状态。
6. 故障流未切代，恢复 tip 可见性后自行追平。另测不可见根树阻断切代。
7. 向候选代 5 和 6 分别注入摘要漂移、单个 part 缺失，切换失败后保持旧代及游标，显式 restart 后与原始正文对照一致。
8. importing 和 ready 时均不推进，强制 restart 返回失败且游标不动，恢复 legacy 后可继续。
9. docs/refactoring/traces.md 核对回放代、影子比对、断点续跑及逐流失败隔离。
10. 完整 traces_snapshot_ 单测集合覆盖旧库补建、中断、不可见根树和候选双故障注入，原始输出 05-replay.log。
11. traces_snapshot_rebuild 集成 1/1，补充两流故障隔离和恢复实测 1/1。

### 2026-12-24 22:05:23 UTC · MTS-04 · in-progress / locally-accepted

MTS-03 前项bcd2168fa21f73a0aa159bfe6bf56aa0c5e271e9，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 27d9133a42d376147498261ba96dcb773d7ef7b40f3a652a5232fe737bd15380。通过 57，失败 0，跳过 0，必需项跳过 0。独立复审 PASS。
- A · 04 累计树，两个真实 Git 流重复投影及专用隔离数据库事务回滚验证。it 1/1，descriptor 1/1，visibility 1/1，rollback 1/1，lib 53/53，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. incremental_fragments_match_whole_transcript 对 1、254、4096、16383 和 16384 字节分片逐一比对 UTF-8 边界、偏移及全文切片，预算峰值另由 MTS-11 复核。
2. 两个仓库分别推送 aa01 和 aa02，4 个 complete 快照按同一来源 shared 聚合为 2 个会话。
3. mts04a、mts04b 各一个独立会话，断言不同 session_id 为两个、每个流一份相同内容片段。
4. 把第二轮日志重新置 pending 再消费，仍为 4 个分片引用、2 条片段和 4 条成员关系。
5. 临时独立回滚探针在第二轮最终 indexed 写入触发异常，确认已实际触发且 indexed_seq、快照、part、membership 均仍为 1，恢复重试通过。
6. 两次推送中首个 checkpoint 保留 first_seq=1，第二个为 2。重复消费后 SQL 持续命中四条且关联数不变。
7. trace_typed_transcript_membership 覆盖不可见对象，trace_typed_projection_and_transcript 真推送确认未脱敏归档不产生检索片段。
8. docs/refactoring/traces.md 核对流内归并、增量投影、分片重叠与不可见对象处理。
9. traces_snapshot_project 原始用例 1/1，补充已发布可见性、descriptor 和最终日志写入故障探针。

### 2026-12-24 22:05:15 UTC · MTS-03 · in-progress / locally-accepted

MTS-02 前项ee800b37f2ca02369e13bd436fc5d7807f126ac0，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 97451506ea60186e05aa521739db776c1c7648dcabfdc145fc02131ff31a1bd0。通过 23，失败 0，跳过 0，必需项跳过 0。独立复审 PASS。
- A · 03 累计候选 .env.test 隔离栈，真实 push 对照，三模块测试覆盖摘要、结构和来源归属。it 1/1，lib 22/22，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. snapshot_source_pair_requires_unique_trailers 验证唯一来源、冲突和无效父标识。link_sources 逐首次新增子树追溯；持久化的双来源实测见下一卡 descriptor。
2. 预检用 999 个重复大块且移除正文对象，明确返回 OverBudget，未先读缺失正文。
3. 核对 parser.rs 第 262 至 273 行，只接受 1 至 256 个字母、数字、下划线、点或短横，排除单点和双点。真实归档和角色矩阵均通过。
4. checkpoint_parse_role_matrix 验证无身份的解析结果为 None。后继写入按 checkpoint 独立分配 fallback 键。
5. snapshot_descriptor_shared_oid_matches_single_blob 验证单 Blob 与有序重复对象的字节摘要相同。
6. resource_integrity_part_path 以及 part_order、part_type、part_oid、part_length 覆盖错误路径和结构。
7. 本卡核对 CaptureSchema 只在明确 redacted 时置真，旧读取链仍隔离。MTS-04 用可见及缺标记两类真实推送核对投影。
8. 三份合成输入分别为空正文、正常和替换损坏。仅正常内容形成可搜索片段，三份归档均保留。
9. docs/refactoring/traces.md 对照 999 个分片、256 MiB、ID 字符集、覆盖校验与来源判定。
10. traces_snapshot_descriptor 实际验收 1/1，57.65 秒。manifest、parser 及 trace_projection_service 模块共 22/22。

### 2026-12-24 22:05:07 UTC · MTS-02 · in-progress / locally-accepted

MTS-01 前项badea026f98cf061ba167932d58b4c27c9b82e0f，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 43669f14f1837baa4318c41dfd73a47f3b4dbd6101d59bc2910d46c233d5144c。通过 453，失败 0，跳过 0，必需项跳过 0。独立复审 PASS。
- A · 02 累计候选使用 .env.test、独立四服务和 git-cli。it 为 schema，compat 为旧读写 oracle，register 为注册顺序，snowflake 为空库门，lib2 为 trace 聚焦。首轮 446 通过、2 项失利，RustFS 子进程 30.24 秒报对象存储操作失败，typed 写入超出 5 秒时限；原限时不变，迁至独立容器及 tmpfs PG，调为 2 测试线程复验。RustFS 单项重跑 1/1，另计。it 1/1，compat 1/1，register 1/1，snowflake 1/1，rustfs-repro 1/1，lib2 448/448，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. schema 在独立 Postgres 上建立两个流，用首流 checkpoint 和 session 写入另一个流被拒绝。
2. 相同四十位 OID 在 ordinal 0、1 和相邻字节范围分别插入成功。
3. 同一流、代、checkpoint 重复写入被主键拒绝。
4. 再次执行 apply_migrations 后原两条 part 数据仍为两条。
5. importing、ready、active 三种状态的无授权删除请求均被 typed fence 拒绝。
6. 迁移后运行同一切片的旧读写 oracle，真实 Git push、fetch 和按旧 checkpoint 键分组的 API 验证通过。
7. docs/refactoring/traces.md 核对四表关系、代际、同 OID 多位置、不保存正文、沿用 typed fence 与仅前滚迁移。
8. traces_snapshot_schema 1/1，32.40 秒。另执行 import_repo_alias_rows_canonicalized 核对迁移注册顺序。
9. k8s_readiness_snowflake_confirm_empty 通过，已把四表纳入空库检查。

### 2026-12-24 22:04:37 UTC · MTS-01 · in-progress / locally-accepted

plan 前项b0dc363e13a8afbf102da86a4ab1fd168c3ee375，已核对 gpgsig 与 DCO。

- 受测内容 SHA-256 429f62e9158f45e429932d65c23afd7148113ae3252f0f2274fbbf32678d5026。通过 3，失败 0，跳过 0，必需项跳过 0。独立复审 PASS。
- A · 2026-12-24 14:58:30 UTC 独立切片主验通过，15:03:41 UTC 查验清理。Git 2.49.1、LFS 3.8.1，PG、Redis、RustFS 隔离启动。SHA-256 取 34 文件候选路径中本切片已存在文件的排序校验清单。切片 profile.test.package.mega2.debug=0，仅关闭调试符号。it 1/1，repeat 2/2，按执行次数统计。
- B · implementation 或 migration 卡按 ER-04 无额外 B 类型门，继承 MTS-13 的 C/D。
- static · 该卡累计树 cargo +nightly fmt --all --check 及 cargo clippy --all-targets --all-features -- -D warnings 通过。
- review · 独立 R3 静态复审 PASS。按依赖顺序复放 13 份补丁，核对累计树与合并候选 34 个文件。

按验收项与验证项原顺序逐条记录：

1. 首次从空库启动，随后同一构建重跑 oracle 和 stack 2/2。栈停止且专用库清理后计数为零。
2. 从独立空仓 fetch 后逐一比对元数据和正文。S1 归属 aa01、aa03，S2 归属 aa02，恢复 tip 与推送 tip 相同。
3. 三份正文中两份为短行，长样本为 5000 行；流内搜索片段总数断言至少六个。
4. 旧 API 按 aa01、aa02、aa03 返回三组，与归档的两个会话不符。MTS-09 按真实归属切换。
5. 真人使用 Website 回调校验稳定账户 ID，绑定 web_account 并授予目标 viewRepo。用 retire 退役绑定或撤回授权，随后复验同一目标不可读，详见 MTS-12 与 MTS-10。
6. source .env.test 后运行 cargo test -p mega2 --test integration_traces -- --test-threads=1 traces_snapshot_oracle，1/1，63.14 秒。原二进制复测另计 2/2，87.74 秒。

2026-12-24 14:30:41 UTC · v0.3 切换。当前 G-12 各卡重新验收，以下 12 月 22 日记录仅对应旧候选。

- 2026-12-22 12:13:56 UTC · 资格树基于 main da3724a936afbb4bf11c51531f0e9a4029b7ad3f，保留上游 MST2 与 Snowflake 迁移。复审新增按流重建、显式重置未发布候选、跨流错误隔离、强校验结构树和中英文用户手册，已同步 MTS-05、MTS-12 写集。旧主目录与 origin/main 分叉，未覆盖主目录未发布历史。

- 2026-12-22 10:54:15 UTC · 最终检查 · cargo +nightly fmt --all --check 和全目标全特性 Clippy -D warnings 通过。source .env.test 后使用隔离 PG 15437、Redis 16383 执行 cargo test --all，lib 阶段 3475 通过、9 失败、3 忽略，未继续后续目标。6 项 fetch 测试缺少本地 RustFS，启动测试栈 rustfs/rustfs-init 后 trace_fetch_service::tests 7/7 通过。另 3 项修订仅涉及测试，迁移断言显式核验 9+4 个语句触发器，索引 fixture 标注 redacted；trace_typed_activation_ddl 与 trace_index_worker::tests 合计 7/7 通过（独立 test 包 opt-level=0）。未重新全量跑绿，未发布。

- 2026-12-22 10:30:25 UTC · MTS-10、12 真正的用户会话由 MegaUI 10fcde2b 的 Better Auth 回调提供，前端应用基于 db76577b。四组主副本逐项核对两个会话的键、计数、长度、tip 和末轮全文。traces_snapshot_human 四次 exit 0，凭据互斥与 CLI 3/3 通过；数据库启动并发下两组连接超时经串行重建恢复。测试完毕 8 实例全部关闭，4 个临时库已回收。旧服务原生 SHA-256 仓库缺陷另用候选原生仓库测试覆盖。

- 2026-12-22 10:14:41 UTC · MTS-02..08、11 及绑定的隔离回归 11/11 通过，946.12 s。使用同一 879dcd04 测试构建运行 integration_traces traces_snapshot_ --skip traces_snapshot_human --skip traces_snapshot_search --test-threads=1，搜索与真人单测分别执行。legacy 候选两组每组均还原 517,120,020 字节，3,996 页，SHA-1 P95/最大 112.79/560.45 ms，SHA-256 92.35/499.95 ms。

- 2026-12-22 10:11:38 UTC · 四组服务 879dcd04，数据库各自隔离。A/B 真人回调串行读旧 50 MiB+27 B 主副本 4 × 802 页全部 200 且逐页一致，B 拒绝。legacy SHA-1、legacy SHA-256、active SHA-1、active SHA-256 客户端含回调和解码的 P95/最慢 ms 分别 399.0/2007.9、287.3/768.8、278.0/874.1、131.5/704.5。两组 legacy 候选 102 项目录、tip、归属及每会话最大快照真人复核通过。

- 2026-12-22 10:06:46 UTC · 新候选 SHA-256 879dcd04a71f23fdb5fea0e6dd15217db02cfaee6b86f701e0c54fc7b536879f，独立 15437 库，cargo clippy --all-targets --all-features -- -D warnings 通过，57/57 聚焦 lib（test 包 opt-level=0）。真实 push 搜索续页、错误游标、片段范围与 SHA 通过。手工造数据的代表命中测试首次 503，单跑通过，增加等待 capabilities.search_ready 后待复核。50 MiB+27 B 独立进程实测索引/重放/分页额外 58.531/73.438/56.172 MiB。5 条偏移按原字节验证全部匹配。3201 页均 200，P95 373.545 ms，客户端最长 2011.4 ms，FD 采样仅观察到一个大对象打开区间。并发建库期间 legacy SHA-1 冷读另发生三次 query_timeout，按无争用条件分组重测。

- 2026-12-22 09:49:14 UTC · 9fa430a0 · 全目标全特性 Clippy -D warnings 通过，独立 15436 新库聚焦库测试 55/55（test 包 opt-level=0）。50 MiB+27 B 独立进程增量/重放/分页额外峰值 60.062/61.375/55.719 MiB，16 KiB 读 3201 页，P95 193.20 ms，最慢 1.5853 s。主副 8 实例四组各 401 页真人对照通过。独立复审发现搜索成员首偏移、代表片段去重和分页未闭环，扩展 MTS-09 写集到 MTS-02 迁移、MTS-04 fragments.rs 与 trace_fragment_storage.rs。旧记录 NULL 等重放补齐，新索引保留首次偏移。暂停旧构建全套编译，后续用新库重验。

- 2026-12-22 09:44:53 UTC · 75 份快照的旧积压归档经新服务完整读取，2 个会话，2,205 页，284,160,010 字节，SHA-256 全部匹配 Git 独立重组，P95 273.52 ms，最慢 1322.38 ms。四个正式隔离组的主副实例已核对同一构建 9fa430a0。

- 2026-12-22 09:41:36 UTC · MTS-05..08 · 4cf38086 工作树默认构建 SHA-256 9fa430a0b5ca57d102d34ba78a9cae86ce8672fbc8c7042ec9763bba93c56325。旧服务大批次 30 s 超时，修复后事务内按对象限额缓存 8 MiB，单 checkpoint 30 s，整批读、写各 120 s，交互仍限 2 s。cargo test --test integration_traces -- traces_snapshot_sessions traces_snapshot_checkpoints --test-threads=1 实推 2/2 通过，235.82 s。旧库 75 轮积压已恢复索引。基于 9f6df82 CLI、同一 7859 归档再验 hook、F 与 50 MiB+27，1/16/401 页逐字节通过，P95 223.22/157.84/227.94 ms，最慢 1427.87 ms。

- 2026-12-22 09:26:55 UTC · 默认 profile.test 主仓 b0b6077e44f3af7cd5b6ec631afb0c89451551e8daa760a387674c838d1e95c5。迁移和增量投影 2/2，descriptor、rebuild、search 各 1/1。真实旧库 7859 在未写入投影时补齐开发版 capture_partial 列，重放 1+6+1 个 checkpoint。默认配置通过旧 CLI 9f6df82 的 sessions/show/checkpoints/show/transcript 和 HTTP 全文比对，hook 273 B、F 1548315 B 和旧双片 52428827 B 分别为 1、16、401 页，最慢 458.98、117.45、927.02 ms。调试 opt-level=0 另有 503 与线程栈溢出，不能作为通过依据。MTS-09 增补 src/server/trace_context.rs 限制查询串记录，待最终回归。

- 2026-12-22 09:00:01 UTC · MTS-12 绑定测试真实 Better Auth A/B 与 PAT、SSH 回归 2/2，MTS-10 真人 1/1、同名模拟 1/1。08:55 候选 ae2de7206b16af28002148b6b76d7993dd2080d191517b69ed24f85ae4502ada 缺后续投影写入代码，不能用于最终验收。旧版 active 第二推重复 trace_git_object_identity，native SHA256 校验失败。MTS-04 扩展 src/jupiter/storage/trace_stream_storage.rs 与 src/jupiter/service/trace_publish_service.rs 处理同流复用及仓库格式。旧栈 active 无法完成 100 轮对照，在隔离环境以含修复的同版服务对照新旧 writer 并分别登记。

- 2026-12-22 08:50:08 UTC · MTS-01 旧栈两次实测复现 S1、S2 被错误分成三组。MTS-02..12 并行准备隔离候选，按原依赖逐卡验收。会话联合筛选已在临时 PostgreSQL 执行。MTS-06 增加 src/common/errors/mod.rs 区分 index_pending，MTS-08 正文模块单列，MTS-09 只在隔离环境验证整链。 全链路隔离项目统一使用现有 fixture 的 /project，各栈独立数据库和对象目录。

- 2026-12-22 08:37:53 UTC · MTS-01 已运行 source .env.test && cargo test --test integration_traces traces_snapshot_oracle，两次各 1/1 通过。空仓 Git fetch 得到两个会话，旧 API 误分为三组。MTS-02 开始增量迁移，尚未验收。

**MTS-04 本地归档对照（2026-12-22 UTC）**

每组使用独立空库和对象目录，在本机通过 HTTP 将 S1 的 100 个递增 JSONL 快照与 S2 的 2 个快照逐次推入同一流。表中只列已完成 102 次接收并逐一核对服务端 manifest 引用、实际键集合、每轮长度与末轮正文 SHA-256 的组。S1 末轮为 10,240,000 B，S2 的两个独立 Blob 共 20 B。全部归档字节包括树、提交和其他 Blob，不含 PostgreSQL 索引、行开销或文件系统分配空间。PACK 由仅监听本机的转发器累计 receive-pack 请求体内的 PACK 数据。各组共用机器，负载会变，传输量和归档量分别计量。

| 存储 | Git | 写入策略 | S1 引用 / 唯一 Blob | S1 唯一字节 | 可见 Git 对象 / 文件键 | 全部归档字节 | 上传 PACK 字节 | 未引用键 | 索引进度 |
|---|---|---|---:|---:|---:|---:|---:|---:|---|
| legacy | SHA-1 | 旧版 | 100 / 100 | 517,120,000 | 1,023 / 1,023 | 517,700,829 | 2,642,754 | 0 | 暂停于 28/102 |
| legacy | SHA-1 | 256 KiB | 2,022 / 138 | 23,240,704 | 1,061 / 1,061 | 24,248,480 | 2,858,761 | 0 | 暂停于 26/102 |
| legacy | SHA-256 | 旧版 | 100 / 100 | 517,120,000 | 1,023 / 1,023 | 517,790,589 | 2,730,476 | 0 | 暂停于 26/102 |
| legacy | SHA-256 | 256 KiB | 2,022 / 138 | 23,240,704 | 1,061 / 1,061 | 24,407,432 | 2,995,223 | 0 | 暂停于 23/102 |
| active | SHA-1 | 旧版 | 100 / 100 | 517,120,000 | 1,023 / 410 | 517,700,829 | 2,642,769 | 0 | 102/102 |
| active | SHA-1 | 256 KiB | 2,022 / 138 | 23,240,704 | 1,061 / 448 | 24,248,480 | 2,858,764 | 0 | 102/102 |
| active | SHA-256 | 旧版 | 100 / 100 | 517,120,000 | 1,023 / 410 | 517,790,589 | 2,730,482 | 0 | 102/102 |
| active | SHA-256 | 256 KiB | 2,022 / 138 | 23,240,704 | 1,061 / 448 | 24,407,432 | 2,995,221 | 0 | 102/102 |

S1 去重后正文从 517,120,000 B 降到 23,240,704 B，减少 95.51%，为末轮正文的 2.2696 倍。分片增加了树和 manifest 信息，legacy SHA-1 和 SHA-256 上传 PACK 分别增加 8.17% 和 9.70%。这是归档容量收益，传输开销需单独评估。

legacy 的对象均在文件目录中。旧服务在累计展开历史时出现积压，测试通过独立事务锁住各自的 `trace_session`，只暂停旧投影，Git 接收继续。SHA-1 旧版在 09:04:59 已接收 34 条时暂停，SHA-1 新版、SHA-256 旧版与新版分别在 09:04:41 已接收 37、31、32 条时暂停。旧实例退出后回滚锁事务，未改写日志。active 使用候选服务异步增量索引，文件键仅存 Blob，树和提交在 `trace_git_object` 内，另核对每条可见对象的 typed 行。

按 ref_sequence 计算相邻 journal 记录的 created_at 间隔，按暂停前后分段报告 P95（秒）。此间隔包含客户端准备和并发竞争，不等同于 HTTP 耗时。

| 存储 | Git | 写入策略 | 暂停前（数量 / P95） | 暂停后（数量 / P95） |
|---|---|---|---:|---:|
| legacy | SHA-1 | 旧版 | 33 / 41.101 | 68 / 136.474 |
| legacy | SHA-1 | 256 KiB | 36 / 42.733 | 65 / 126.610 |
| legacy | SHA-256 | 旧版 | 30 / 37.344 | 71 / 128.565 |
| legacy | SHA-256 | 256 KiB | 31 / 35.361 | 70 / 125.582 |


各组冷启动，不预热。服务构建 SHA-256 在 legacy SHA-1 为 `009b4a7714be2aff2afcf240d7cc731397df970285b77e6d2c5e8686646ad297`，legacy SHA-256 为 `ae2de7206b16af28002148b6b76d7993dd2080d191517b69ed24f85ae4502ada`，active 四组为 `b0b6077e44f3af7cd5b6ec631afb0c89451551e8daa760a387674c838d1e95c5`。均使用普通仓库 SHA-1，表中 Git 哈希专指 traces。末轮 S1 的 SHA-256 均为 `e36d54cf82011f698f6cc2a60a6980208159e1d049a7dd0f2a58d224523768ae`。服务 RSS 为从 09:28 UTC 起每 2 秒以 ps 抽样的最大值，未覆盖启动及早期阶段，不能作为全程峰值或增量内存门槛。active 不暂停，按全部 101 个相邻间隔计算 P95，测试期间每约十分钟刷新隔离库专用合成容量探针的时间戳。各 active 组都核对水位为 102、两个会话、102 份 complete 快照、102 个 checkpoint、102 个 resource、102 条代码关联。对四组的 408 个 checkpoint 分别按 Git manifest 重组正文，校验数据库摘要、逻辑长度和每个 part 的序号、OID、起止偏移，全部一致。

| 组别 | stream | tip | HTTP 请求体 B | RSS 采样最大值 KiB | active P95 秒 | active part / fragment / membership |
|---|---|---|---:|---:|---:|---:|
| legacy SHA-1 旧版 | `fe79a7a1-2ba5-4efb-8613-09b85be0a11e` | `0882b89286c970825450496a9c67c9c27a90215f` | 2,657,340 | 156,768 | — | — |
| legacy SHA-1 256 KiB | `b79aa4ef-3828-4dfe-b88c-dbf4929b8e1d` | `dfb4f34e86f4a9f16be7dcc3009812d904b37c53` | 2,873,347 | 131,792 | — | — |
| legacy SHA-256 旧版 | `ce998c3f-61de-4456-a48c-3399720b79d3` | `45ce6c563418674911ea292135e4b8b74fdc85a4fddbfb81d9464618b4977855` | 2,752,100 | 169,600 | — | — |
| legacy SHA-256 256 KiB | `76b4b024-9858-4d80-8f5f-240a6d77c28a` | `c3e4954d7525144a46fb2dd487fc3f13fa34ffcde084e8ec208ba0cec4d13d19` | 3,016,847 | 128,944 | — | — |
| active SHA-1 旧版 | `3ebfef63-9ca2-413d-befb-2b7f8c24e73b` | `62ad8391f9e2c211db91e62972da2d98d1b5b333` | 2,657,355 | 147,408 | 92.674 | 102 / 733 / 32114 |
| active SHA-1 256 KiB | `84e50aff-e9fe-41df-b66d-ac410519da02` | `41f5a50943843b9fcd18b0966a2810a6a30cf21c` | 2,873,350 | 134,016 | 89.626 | 2024 / 733 / 32114 |
| active SHA-256 旧版 | `081f21e0-7e2c-4735-9856-dae02401e818` | `bafa9302e03ecc5db8f501c5085816134a4ec2192b570a456f2ad72df30bd7dd` | 2,752,106 | 152,448 | 93.616 | 102 / 733 / 32114 |
| active SHA-256 256 KiB | `ba67a2f0-9230-48e9-a114-04bac5f81a40` | `97f57f92e2b7c3917588937b070c7b059a118c1309bf18ac4281bde69c5a0256` | 3,016,845 | 128,560 | 84.084 | 2024 / 733 / 32114 |

### MTS-11 终版归档读取 · 2026-12-22 10:26:47 UTC

主仓 4cf38086 工作树，服务二进制 SHA-256 `879dcd04a71f23fdb5fea0e6dd15217db02cfaee6b86f701e0c54fc7b536879f`。每组使用独立空库、服务和项目。将上表逐轮推送后从空仓 Git fetch 得到的原始历史按流一次性推入四组服务，保留原 tip，重新分配 stream。此步验证整批补建，逐轮写入成本以上表为准。同 tip 重试均为 up-to-date，每流只有一条已索引的发布记录、首次领取成功。每份资源按 manifest 独立重组、核对 OID、字节数和 SHA-256 后，从 HTTP 目录按真实会话进入 checkpoint，以 max_bytes=131072 从头读到尾，逐页比对资源标识和连续偏移，最后核对摘要。

| 存储与哈希 | 布局 | 新 stream | tip | part 行字节 | 页数 | P95 / 最慢 ms |
|---|---|---|---|---:|---:|---:|
| legacy SHA-1 | 新 | `48dcf985-0381-476d-9bae-1fc9dfa754bb` | `dfb4f34e86f4a9f16be7dcc3009812d904b37c53` | 356224 | 3996 | 112.79 / 560.45 |
| legacy SHA-1 | 旧 | `51ef82c1-710e-4310-bd1b-ee15436d2fae` | `0882b89286c970825450496a9c67c9c27a90215f` | 17952 | 3996 | 26.04 / 170.99 |
| legacy SHA-256 | 新 | `259b58c7-6124-416d-93f7-848938eb0159` | `c3e4954d7525144a46fb2dd487fc3f13fa34ffcde084e8ec208ba0cec4d13d19` | 404800 | 3996 | 92.35 / 499.95 |
| legacy SHA-256 | 旧 | `caad159c-1a13-4507-8587-8dbcb85e3809` | `45ce6c563418674911ea292135e4b8b74fdc85a4fddbfb81d9464618b4977855` | 20400 | 3996 | 38.85 / 326.45 |
| active SHA-1 | 新 | `37c16010-df7b-4982-a555-42bd0a462ac6` | `41f5a50943843b9fcd18b0966a2810a6a30cf21c` | 356224 | 3996 | 30.64 / 105.11 |
| active SHA-1 | 旧 | `31ce2e39-2cab-4776-9460-1e44482f801a` | `62ad8391f9e2c211db91e62972da2d98d1b5b333` | 17952 | 3996 | 19.72 / 109.55 |
| active SHA-256 | 新 | `0adc41eb-17e8-4a22-a4cc-19388488b715` | `97f57f92e2b7c3917588937b070c7b059a118c1309bf18ac4281bde69c5a0256` | 404800 | 3996 | 28.25 / 81.23 |
| active SHA-256 | 旧 | `ab5fbc54-fd8c-41be-9d32-ac2bbb6ebafa` | `bafa9302e03ecc5db8f501c5085816134a4ec2192b570a456f2ad72df30bd7dd` | 20400 | 3996 | 19.76 / 137.21 |

八组各 2 会话、102 份完整快照、517,120,020 逻辑字节。总计 31,968 页全部一致。两个 SHA-1 旧布局首次对照与浏览器停服演练重叠，连接中断，恢复后各从第一页重新通过。每流快照行 32,028 B，搜索正文 733 条共 11,200,276 B，32,114 条关联均含首偏移。按 sum(pg_column_size(row)) 统计片段和关联行分别为 544,456 和 7,450,448 B，表中 part 行字节采用相同口径，不含索引与表空闲空间。新旧布局均无额外整份正文列。不同时间负载不同，延时只作本次读取记录。

独立交叉复审关闭搜索分页、重复命中、片段区间、UI 计数四项。最终搜索集成 2/2 通过（含启动就绪等待），默认 profile 聚焦 manifest、fragment、parser、projection 29/29。

逐卡登记 UTC、SHA、命令、命中数、通过/失败/跳过数、指标、回滚结果和 C/D 运行标识。外部依赖缺失记 blocked。

### MTS-11 · 主线更新后的复验 · 2026-12-22 12:52:27 UTC

基于 da3724a936afbb4bf11c51531f0e9a4029b7ad3f，服务 SHA-256 `7429a0d22dcb64ea3661b739c06a3ec3cd0d9d50b016d10b9f05f82dd713be22`。独立复审后补充快照重建 CLI、互斥重启、逐流失败报告和缺树拒绝，聚焦测试 20/20。复验使用前述逐轮生成的八套 Git 归档，各向新流一次推送完整 tip。下表不重复计量逐轮 PACK。独立按清单重组再逐页验证内容、归属、游标、长度与摘要。每流 2 会话、102 快照、517,120,020 B、3,996 页。重复推同一 tip 后各流仍只有 1 条已索引日志。首次索引超时由 worker 在原预算内自动重试，尝试列包含首次，多个构建、索引和探针同时运行。耗时含客户端和传输。

| 存储与散列 | 布局 | stream | tip | 尝试 | P95 / 最慢 ms |
|---|---|---|---|---:|---:|
| legacy SHA-1 | candidate | `2b733a3e-32e0-4ad9-9d97-1b6322c91f62` | `dfb4f34e86f4a9f16be7dcc3009812d904b37c53` | 1 | 603.24 / 2354.13 |
| legacy SHA-1 | baseline | `f929a3bb-57a4-4084-a8a5-89db01c01f39` | `0882b89286c970825450496a9c67c9c27a90215f` | 2 | 374.91 / 1445.17 |
| legacy SHA-256 | candidate | `2e006c72-0112-4068-bee9-259e13edf03c` | `c3e4954d7525144a46fb2dd487fc3f13fa34ffcde084e8ec208ba0cec4d13d19` | 1 | 587.14 / 2092.73 |
| legacy SHA-256 | baseline | `ec6afebc-41ae-4293-905c-374a47d0936d` | `45ce6c563418674911ea292135e4b8b74fdc85a4fddbfb81d9464618b4977855` | 2 | 361.41 / 1428.3 |
| active SHA-1 | candidate | `a6dc4359-7ba1-46b5-bc1d-3f99974c9699` | `41f5a50943843b9fcd18b0966a2810a6a30cf21c` | 4 | 346.84 / 1422.54 |
| active SHA-1 | baseline | `f6795676-19ab-4d80-baec-a616b015dd53` | `62ad8391f9e2c211db91e62972da2d98d1b5b333` | 2 | 344.66 / 1199.89 |
| active SHA-256 | candidate | `da937fdc-58f3-4802-a2ef-3a9367f8e306` | `97f57f92e2b7c3917588937b070c7b059a118c1309bf18ac4281bde69c5a0256` | 5 | 331.6 / 1337.69 |
| active SHA-256 | baseline | `8846755d-2b04-4048-9a91-7469c42fddbf` | `bafa9302e03ecc5db8f501c5085816134a4ec2192b570a456f2ad72df30bd7dd` | 2 | 360.26 / 1650.3 |

含 S2 的新布局每流 2,024 条引用、140 个不同 OID，旧布局各为 102。两种布局均有 733 条 fragment 和 32,114 条带偏移的 membership。S1 唯一正文 23,240,704 B，较 517,120,000 B 减少 95.51%。旧双片 52,428,827 B 在四组主副本分别比对 401 页，摘要 `a6c851f0fd328ea31f333217ca8511e1044c555ba840ae934bfe739356fafdc6`。active SHA-1 并发冷读首次 503，随后从首页串行完整重测通过。两个 SHA-1 流用重建命令从代际 1 切换至 2，身份和摘要保持一致。

### MTS-02 与 MTS-11 · 修正后复验

- 首轮全量发现新上游 Snowflake 空库枚举缺少四张表。在 MTS-02 纳入 `src/jupiter/redis/mod.rs`，四表都检查实际业务数据，无种子豁免。原失败用例复验 1/1。首轮另有快照调度测试超时及 16,384 线程耗尽，主动停止。调度测试单项和重跑中均通过。重跑设 `TOKIO_WORKER_THREADS=1 RAYON_NUM_THREADS=2 RUST_TEST_THREADS=3`，无筛选。macOS 默认 dev 链接 lib test 的 unwind 段过大，改用 `CARGO_PROFILE_DEV_OPT_LEVEL=1`，未抑制告警。最终候选 fmt、全目标全特性严格 Clippy、cargo build、cargo build --tests 无警告通过。
- 2026-12-22 14:06:46 UTC · 新服务 `bb5dd5a0e5ec78051477bfac7e049bfb297cb158acaddecd41d88131dd0b39d9` 与 7429a0d2 共用四组原始库和对象，独立进程与缓存。A2/B2 验证 102 项目录、会话与 S1/S2 最大正文逐页相同，最慢 494.4 ms。旧双片每组 401 页 × 两版本，最慢 1313.4 ms，整篇摘要与前表一致。B2 拒绝。原构建两次 Snowflake 租约丢失后用原配置恢复。四组验收进程正常退出，临时凭据和专库均回收。浏览器实测构建为 7429a0d2，含 4 组真实 hook、撤权、恢复及旧布局 A2 全读，失败和从头重跑的时间线见 TUI-08。

### 合并候选全量复验 · 2026-12-22 18:48:01 UTC

- 基于 da3724a9，`source .env.test` 后以仓库指定的 Git LFS 3.8.1 和 PostgreSQL 客户端执行 `cargo test --all`。25 个测试目标合计 4,351 通过、0 失败、3 项默认忽略，包含 integration_traces 125/125。使用前述线程配置，开发构建优化级别 1，fmt、严格 Clippy、build 与 build --tests 通过且无告警。另跑 `cargo test --lib traces_snapshot_` 13/13。
- 先前本机路径混入 git-lfs 3.8.0、未找到 psql，调整隔离环境后用例及全量通过。MTS-04 修正普通和 seam 两种合成 manifest 的脱敏标记。无声明的独立单片反例经过真实推送和索引后仍为零搜索片段。显式声明的双片场景在有无扩展的数据库各通过一次。`RUSTFLAGS='--cfg mega2_test_seam' cargo test -p mega2 --test integration_traces -- --test-threads=1 trace_typed_ typed_offline_import::` 16/16。
- [上游工作流](https://github.com/gitmono-dev/mega2/actions/runs/51039244466) 有四项失败。前置独立修复将 32 次串行比对的快照夹具租约设为 3600 秒，在 nextest 单独串行化启动私有 Redis 的测试。生产时限与原断言均未更改。nextest 选中 Redis 模块和该快照测试，71/71 通过。最终候选含两项独立修复，分卡发布要另验，不能用此处合并结果代替。
- ER-06 核对 docs/refactoring/traces.md 的身份、快照和检索约束及两份用户指南的绑定与重建命令。当前双仓最新 tag 为 v0.45.13，Cargo 已升至 0.45.14，前一发布仍未通过质量门。后续版本面与稳定 tag 等待上一事务结清。

## Review log

2026-12-22 17:22:09 UTC · 最终非计划 36 文件独立 ER-05 复审 PASS，按下文相同口径 SHA-256 `36a4a6efaf780d2454d9e6113c192cbbfaaaa9735e4a91a927d415d8d7769af9`。复核新增上游测试修复、分片重组、脱敏正反例与各次专项测试，不代替远端门禁。

2026-12-22 14:28:01 UTC · ER-05 独立代码复审 PASS。相对 da3724a9 的 34 个非计划文件按相对路径升序，每行 SHA-256、两个空格、路径、LF，整体 SHA-256 为 `bfb1042c24e76cec4f9056bbb6e1fcca0a075c4a6ca19b111eeb52ed9276aa6d`。复核了四表空库门、八套归档逐项摘要、身份与撤权、Libra 分片契约和 MegaUI 游标，未发现待修 P0/P1/P2。

R1 · 2026-12-22 08:22:03 UTC · 三位独立审阅者分别核对容量与恢复、API 契约、跨仓依赖与联调，结论均为 FAIL。修复归属、分页、投影内存与发布切换约束。MTS-10 的绑定管理拆出 MTS-12，顺序 09→12→10→11。 R2 及后续轮次以冻结 SHA-256 的外部评审回执为准，避免修改已审字节。

## 非目标与延后项

本期不改历史 Git 对象、不跨租户去重、不开放写入型 UI，不把搜索片段当作原始正文。独立搜索页面和会话用量分析不在当前浏览链路范围。

## 完成判据

- [ ] REL-01 仅递增一次，双仓 v0.45.15 标注 tag、人工 Release 和两侧 docker.yml 的所有必需任务均已核验。

- [ ] 所有卡均达到 done / complete，状态索引和证据一致。
- [ ] 本轮矩阵与恢复演练通过，外部交付版本可追溯。
- [ ] 全量测试、文档、评审和适用发布门均有实证。
