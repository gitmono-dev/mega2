# mega2 计划模板

本文是 `docs/plan/` 下新建计划的标准模板。新计划应复制本文件结构，替换 `<...>` 占位符，并删除不适用的说明性文字；强制章节不得删除，不适用时写 `N/A` 和原因。英文贡献者使用 [`plan-template.en.md`](plan-template.en.md)；两份冲突时以本文为准。

**模板版本:** `v2.8`（2026-12-27 修订，合入 `main` 后生效）。在「实施顺序」中强制按依赖和写集编排并行任务，按就绪情况滚动派发，保留串行合入、评审和发布门。

**历史版本 — v2.7**（2026-12-26 起生效；相对 v2.6 的规范性变更：在 ER-05、ER-12 与「发布分组与并发窗口」中固化「多 Agent 并行开发与预审编排协议」——包含同 Session Agent 优先调度（Rex-First）、仓库外隔离沙箱与独立复验落盘、普通卡 10 轮并行双预审上限与 **`P0 == 0` 强制延期清零底线（`P0-EXTENSION`）**、单卡原子提交叠加按 Wave 批次实机验证与终审，以及编排卫生、活性核验与仅本地签名提交红线；不替代或削弱现有 A/B/C/D 门与最终全量收口门。）

**历史版本 — v2.6**（2026-11-26 起生效；相对 v2.5 的规范性变更：对照 Libra 计划模板 v2.16 逐条核对后，采纳其中与本仓事实相容的条款——① 计划文件名可带 1 至 5 个小写英文单词后缀；② 状态推进与修订历史记录 UTC 时钟时间；③ 推进任务卡时同步 `plan-status.md`；④ 证据只写入计划文件，不新建证据文件或文件夹，并给出终止链末端提交的 D 组证据落点；⑤ ER-06 同卡必需文档同步门不计入 G-03 条目上限，`Docs and compatibility impact` 改为每卡必填并逐文件登记；⑥ ER-07 改为先读 `commit.gpgSign`、对同一提交校验签名头与 DCO trailer，并订正 `-S` 的可用性；⑦ 澄清 G-10 中 `no-release` 卡「不推送」的语义；⑧ waiver 白名单新增「G-03 门族型验收」并扩充 G-04 `L-exception` 的理由范围。另为 G-12 新增本仓自有的具名「megaui 成员推送变体」。未采纳的 Libra 条款及原因见「与 Libra 模板的对照」。）

**历史版本 — v2.5**（2026-10-15 起生效；保留 v2.4 的 G-12 计划级单次发布规则；新增 G-13：仅将同一未发布修复 frontier 中 2–3 个已实际阻断严格质量门的独立代码缺陷预登记为修复聚合，逐卡验收、review、本地提交，由唯一发布点在最终树执行完整 C/D。）

### 模板版本与迁移政策

- 生效日期当日及之后**新建**的计划必须整份符合本版模板。
- 生效日期之前成稿的计划（即本版生效日之前已存在的全部存量计划）按**增量迁移**：只有本次被新增或做规范性修改的任务卡需要满足本版 `G-*` 与新增字段；未触碰的卡保持原样，不构成违规，也不要求整份回填。
- 存量计划整份迁移是一次独立的计划工作，必须单独立卡；不得作为其它任务的附带产物。
- 若某份存量计划因迁移成本暂时保留与本版冲突的口径（例如旧的字段集、L/XL 卡），在该计划的「修订历史」登记一行例外与预期迁移时机即可。
- v2.6 的 UTC 时钟时间与可选文件名后缀自生效日起适用于此后写入的状态推进、修订历史行和新建的计划文件。此前写下的纯日期记录保持原样，不补写时钟时间；已存在的计划文件不改名。
- v2.6 的证据规则自生效日起适用于此后产生的证据。此前已入库的证据文件保持原样，不要求并入计划。
- v2.6 的 ER-06 计数口径与 `Docs and compatibility impact` 每卡必填只适用于生效日起**新建**的计划，以及存量计划中此后**新增或做规范性修改**的任务卡。存量计划中未触碰的卡——无论 `pending`、`in-progress` 还是已完成——都按上面的增量迁移规则保持原样，不要求补字段或重算计数；两条规则不一致时以增量迁移规则为准。ER-07 的校验命令是提交工作流规则，自生效日起适用于此后的每一次提交。已执行卡的提交、文档与验收记录保持事实原状，不倒改。

### 与 Libra 模板的对照（v2.6）

本模板与 Libra 计划模板结构同源，但两边的版本号各自演进、互不对应。2026-11-26 以 Libra `docs/development/plan/plan-template.md` v2.16 为对照逐条核对，结论如下。对照对象：Libra 仓库 `main` HEAD `e8088ac80cc7e0d2507dd7a1ae1d64dc4028553f` 的工作区文件，SHA-256 `f47c7d9bc6fb0954de4991b2f59a2c6d3530b590ee9c080dc6860510ad9ea7f9`。之后再次对照时在本表追加行，不改写既有行。

| Libra 条款 | 处理 | 说明 |
|---|---|---|
| v2.1 每卡 `patch + 1` 并经 `gh` 发布；G-07a 废止「成员推迟 bump、收口时一次发版」（保留 `REL-*` 协调窗口） | 不采纳 | 本仓按 G-07 / G-08 / G-12 / G-13 与 `AGENTS.md` 的双仓同版本发布执行 |
| v2.2 ER-13 测试执行分层与 `Full-suite trigger` 字段 | 不采纳 | 本仓 `AGENTS.md` 要求任何改动都通过三门；本模板的 ER-13 另有含义（测试不得残留共享状态），编号不重排 |
| v2.3 ER-06a 命令与网站文档同步 | 部分采纳 | 只采纳「每卡必须判定并逐文件登记文档影响」，并入 ER-06；`docs/commands/` 与 `../libra-backend` 的路径约定是 Libra 专属 |
| v2.4 GC-13 数据库迁移作用域与全局配置隔离 | 不采纳 | 针对 Libra 的 SQLite 全局 / 系统配置库；本仓的迁移约束见 G-11 的 `migration` 类型 |
| v2.6、v2.7 nextest 全量执行器与 ER-14 | 不采纳 | 本仓的**本地提交门**是 `source .env.test && cargo test --all`（`AGENTS.md`）；托管的 `repository-gates.yml` / `linux` 另以 nextest 运行，属远端结果 |
| v2.8 版本面集合以 `compat_version_surface_sync` 为权威 | 不采纳 | 本仓版本面只有 `Cargo.toml` 一处（ER-08） |
| v2.9 ER-06 文档门不计入 G-03；ER-07 对同一提交校验签名与 DCO | 采纳（适配） | 见 G-03、ER-06、ER-07。ER-06 的迁移口径是本仓的适配：Libra 对生效日起尚未执行的任务卡一律适用；本仓只适用于新建的计划和此后新增或做规范性修改的卡，未触碰的卡保持原样（见「模板版本与迁移政策」） |
| v2.10、v2.12 证据只写入计划文件 | 采纳（适配） | 见「使用规则」；被忽略的 `target/` 下的本地运行产物不入库，不属此列 |
| v2.11 UTC 时钟时间与文件名后缀 | 采纳 | 见「使用规则」「修订历史」与 G-09。Libra 的规则同时覆盖 Issue 计划文件名；本仓没有 Issue 计划目录，只采纳日期计划的文件名形式 |
| v2.13 `no-release`「不推送」的语义 | 采纳（适配） | 见 G-10；G-08 / G-13 与默认 G-12 的不推送窗口不受影响。G-12 的 megaui 成员推送变体是本仓 v2.6 的本地新增，不来自 Libra |
| v2.14 终止链末端提交的 D 组证据落点 | 采纳（适配） | 见「使用规则」。本仓的适配：下一工作日的期限约束的是一次观察，可以登记仍在排队或运行中的实际状态，结论之后补记；Libra 要求该次例行同步登记结论与观察时间 |
| 2026-08-06 与 v2.15 的 G-03 门族型验收 waiver；G-04 `L-exception` 理由扩充 | 采纳 | 见「字段全局默认与例外」与 G-04 |
| v2.16 受限代码交付模式（`code-only`） | 不采纳 | 只对 Libra 具名的两份计划生效 |
| v2.16 ER-07 对 `-S` / `--gpg-sign` 可用性的订正 | 采纳 | 见 ER-07；与同版的 `code-only` 模式分开处理，采纳这一项不引入 `code-only` |
| `plan-status.md` 单一执行状况视图 | 采纳 | 本仓已有该文件（`README.md` 规则 7），本版写入「使用规则」 |
| 「Codex review log」章节名与默认审查者 | 不采纳 | 本仓章节名为「Review log」；ER-05 不指定默认审查者。G-13 适用性评审所要求的相互隔离的 Claude 与 Codex 明确 `PASS` 不受影响 |

**v2.6 的修订范围与未处理的存量问题：** v2.6 只修订上表所列条款及与之直接关联的文字。核对过程中另有四处存量问题，未在 v2.6 处理，留待单独修订；引用到它们的计划以执行时的仓库事实为准：① ER-01 的测试服务预检与 Git 协议冒烟行仍提到已退场的 Mailpit，以及 `rustfs-init` 的旧用法；② GC-07 与 Cedar 表面门仍按「permit-all、启动时 `EntityStore` 为空」描述授权基线；③ 英文版是精简版，ER-05、ER-08、ER-10、ER-12 与部分 focused 门修饰规则的细则只在中文版，冲突时以中文版为准；④ 发布流程在并发与中断之后的行为——核对与推送之间的竞态、发布期间冻结 `main`、中断后续推成对的 tag、重跑镜像 job、重跑分支部署、交付分支的保护——仍是未改动的 v2.5 文字，已知不完整（十轮评审列出了具体缺口，评审输出由维护者保存），留待单独修订；v2.6 既不修复它，也不加重它。

## 使用规则

- 日期计划用于可执行的实现、迁移、重构或发布任务，命名为 `plan-YYYYMMDD.md`，或 `plan-YYYYMMDD-<word>[-<word>]{0,4}.md`。`<word>` 由小写英文字母组成（`[a-z]+`），词与词用单个 `-` 连接，共 1 至 5 个词，用来简短说明这份计划的内容。不带后缀的 `plan-YYYYMMDD.md` 仍然合法，并且同一天仍然只能有一份不带后缀的文件；同一日历日可以并存多份后缀不同的日期计划。后缀只作简述，不代替日期，也不使用大写、数字、下划线或空格。两份计划不得使用完全相同的文件名。
- **更新时间（强制）：** 状态推进、`plan-status.md` 的记录，以及计划「修订历史」的每一新行，都记录写入时的 UTC 时钟时间，格式 `YYYY-MM-DD HH:MM:SS UTC`（24 小时制，精确到秒），便于多个 Agent 区分先后。
- **计划执行状况单一视图（强制）：** 本目录的 [`plan-status.md`](plan-status.md) 按任务卡粒度汇总各计划的执行状况，并登记 `DEFER-*` 与跨计划依赖。推进或完成一张任务卡时，在同一变更中同步更新 `plan-status.md`（状态、发布版本或 commit、UTC 时间）；新建计划成稿即在 `README.md`「文件列表」与 `plan-status.md`「计划一览」各登记一行（状态取 `plan-status.md` 规定的 `未启动` / `实施中` / `已收口` / `已排期` 之一），并把本条同步义务写入新计划的「使用规则」或修订历史。更新 `plan-status.md` 时遵守该文件文首的维护规则：同步对应的状态小节、刷新快照时间、更新相关的 `DEFER-*` / `DEP-*`；G-09 拆分同样要同步。汇总与任务卡不一致时，按该文件的规则以任务卡自身的 `Lifecycle / Acceptance` 与 `plan-long.md` 的日期索引交叉核对后修正。以上两处登记和按小节维护的要求针对本仓。计划文件位于其它仓库时（例如 megaui 的 `docs/plan/`：该仓没有 `plan-status.md` 和 `plan-long.md`，其 `docs/plan/README.md` 是一张每份计划一行、共三列的索引表），计划在说明自己如何适配本模板的小节（megaui 的计划记作 [适配]）声明一次自己的**状态索引路径**（megaui 为其 `docs/plan/README.md`），并按下面的口径执行：新建计划只在该索引登记一行；逐卡的状态、依赖与 `DEFER-*` / `DEP-*` 明细留在日期计划自身，推进任务卡时在同一变更中更新计划内该卡的字段；索引中本计划的那一行只写计划级的状态与摘要，摘要随卡的推进而变化时在同一变更中更新；状态小节、快照时间和与 `plan-long.md` 交叉核对的要求对它不适用。本模板其余写 `plan-status.md` 的地方——共享记账文件的归属、终止链末端的补记及其下一工作日的观察期限、完成判据——对该计划都指该索引中本计划的那一行。
- **证据只写入计划文件（强制）：** 执行、验收或评审计划时，不得在仓库内新建证据文件或证据文件夹（`evidence/`、`baseline/`、`scratch/`、JUnit XML、逐文件 hash 清单、截图、日志摘录等）。本目录只承载计划正文、`README.md`、`plan-status.md`、`plan-long.md` 与模板。测试摘要与计数、SHA-256、run ID、基线与快照，以及强制的 A–D 组门结果，写入对应计划文件的「实施证据汇总」小节或该卡的 `Current evidence`，并在该计划的修订历史登记；`Verification` 只登记本卡特有的判据（ER-04、G-03），可以在各条目下记录该判据自身的执行结果，不用来存放强制门的结果或基线；原始输出过长时写成表格、计数或代码块。被忽略的 `target/` 下的本地运行产物不入库，不属此列；`docs/` 下面向读者的产品与实现文档不是证据文件。**终止链末端提交例外：** 纯文档记账的最终登记提交，其 D 组门结果只能在推送后取得，允许不在该提交自身内登记；其 SHA、run ID、结论与观察时间由下一次 `plan-status.md` 例行同步补记，该补记即库内证据落点，同一次例行同步可以一并把终止卡的状态与完成判据的勾选更正为终态；补记搭车既有的例行同步提交，不为本计划专设提交。期限约束的是一次观察，不是结论：至迟在推送后的下一工作日，操作者查看一次该运行，并登记提交 SHA、已有的 run ID、观察时的 UTC 时间与当时的实际状态（排队、运行中或已有结论）；届时没有例行同步可以搭车的，以一笔明确的计划状态例行同步提交登记——该提交属 `plan-status.md` 维护，不属于本计划的终止链，也不重启终止链。观察时运行尚未结束的（例如自托管 runner 仍在排队），终止卡保持 `remote-pending`，结论在之后观察到时按同样方式补记，或者登记「字段全局默认与例外」中适用且已获批准的 D 延期；不得为了赶期限把未结束的运行记成成功。采用该做法的计划须在执行前把它写入计划正文。
- 长期能力只进入 `plan-long.md`（当前使用 `PT-*` 与 `SB-*` 编号）。日期计划可以链接长期能力编号，但不得把长期路线图复制成重复任务表。
- 每个计划必须以当前 checkout 的源码、测试、配置和文档为事实基线。历史计划、截图、会议记录只能作为线索；Mega 是移植目标项目，其 pinned revision 的当前源码是移植基线，但对 Mega 的历史描述同样不能作为已实现证据。
- 每个任务卡必须能交给 Agent 独立执行：范围明确、依赖明确、文件落点明确、验收标准明确、验证命令明确。
- 每个任务卡必须满足「任务卡粒度规则」全部 `G-*` 条款：单一可独立恢复的行为轴、条目与规模在上限内、默认一张卡一个发布切片；具名用户明确要求整份计划只在末尾发布时，按 G-12 登记计划级单次发布组；符合 G-13 的独立质量门缺陷可预登记受限修复聚合。粒度不合格的卡不得进入开工态，必须先拆分或合并。
- 涉及公开命令、配置项、DB schema、HTTP API、错误类型、存储格式、Git 协议、迁移、权限或安全边界的计划，必须包含测试、文档、回滚和兼容处理。
- 若计划引用 Mega 目标项目或外部项目（如 Libra、orbit 上游）作为参照，必须 pin 具体 revision、文件路径和核对日期；不得把浮动 `main` 当作规范。Mega 是移植目标而非竞品，其当前 pinned 源码即移植基线。
- 新增或修改 entity / storage / migration 时，必须同步 `src/callisto/`、`src/jupiter/storage/`、`src/jupiter/migration/`（含 `src/jupiter/migration/mod.rs` 的 `migrations()` 注册列表），并补对应集成测试。
- 引用 `docs/*.md` 路径前必须确认该文件存在。仓库中已存在多处指向不存在文档的引用，新计划不得继续制造悬空引用：要么在同卡内创建该文档，要么改引现存文档。
- 生产代码不得新增未解释的 `unwrap()`、`expect()` 或 `panic!()`；如确属不可失败逻辑，必须有 `// INVARIANT:` 注释并在任务验收中说明。

### 规范性 ID 与术语

计划正文引用规范条款时一律用具体 ID（例如「按 G-03 拆卡」），不要用「上一节」「前面那条」或会随条款增删失效的范围表述。新增条款时必须同步下表。

| 前缀 | 含义 | 定义位置 |
|---|---|---|
| `ER-*` | 执行检查必备需求（开工、验收、发布、证据） | 「执行检查必备需求」 |
| `GC-*` | 全局工程约束（对全部任务生效） | 「全局工程约束」 |
| `G-*` | 任务卡粒度规则 | 「任务卡粒度规则」 |
| `ADR-*` | 已决议设计决策 | 「已决议设计决策」 |
| `GAP-*` | 事实基线缺口 | 「当前缺口」 |
| `DEP-*` | 依赖登记项（含跨计划与外部前置） | 「依赖登记表」 |
| `REL-*` | 发布分组（含家族、计划级单次发布与修复聚合窗口） | 「发布分组与并发窗口」 |
| `EX-*` | 白名单内的规则 waiver（需具名审批） | 「字段全局默认与例外」 |
| `FIX-*` | 执行期发现的越界修复卡（ER-10） | 对应 Phase 末尾 |
| `DEFER-*` | 延后项（本仓惯例为 `DEFER-<计划前缀>-NN`） | 「非目标与延后项」 |
| `M<n>` | 里程碑（本仓惯例为 `M0`、`M1`…，无连字符） | 「里程碑验收与回滚」 |

跨文档已存在、本模板不得占用或改写的编号：`plan-long.md` 的 `PT-01..PT-13`（长期能力；`PT-13` 起可为 mega2 原生项）与 `SB-01..SB-03`（工程安全基线）；各日期计划自有的任务前缀（如 `plan-20260727.md` 的 `IT-*`）。

术语（全文统一，不要混用同义词）：

- **行为轴**：一个可独立恢复、对外语义自洽的变化方向（例如「LFS 批处理鉴权」是一个轴，「LFS 对象传输内容寻址」是另一个轴）。
- **落点**：一个可枚举的代码或文档归属域，粒度为**一个具体目录**（如 `src/jupiter/storage/`、`src/api/router/`）或**一组同主题文档**（如 `docs/refactoring/config.md`）。仓库根、`src/`、`tests/`、`docs/` 这类顶层目录**不算**一个落点。
- **写集**：会被修改的文件/目录集合，分三类（G-10）——**实现写集 I**（每卡字段，决定能否并发）、**发布写集 R**（每卡字段，实际版本发布时为版本面 + `Cargo.lock`，子卡、no-release 与终态仅证据收口卡按 ER-08 写 `N/A`；当前版本面只有一处，即 `Cargo.toml` 的 `version`；不用于实现阶段的并发分组，但进入发布窗口后按 I–R / R–R 规则串行化）、**协调写集 C**（计划级，发布顺序与窗口记录，不进任务卡字段、不参与并发判定；「禁止多 Agent 并发发布」是 ER-12 的仓库级规则，不是 C 的状态）。
- **发布切片**：通常是一次独立的 review + 验收 + 版本 + 提交 + 推送；ER-08 终态仅证据收口 `release` 卡保留 review、适用验收、提交与推送，不新增版本。
- **家族卡**：因不能独立上线而共用唯一发布点的一组子卡（G-08）。
- **计划级单次发布组**：具名用户明确要求后，以 `REL-*` 登记全部受影响卡、唯一末尾 `release` 发布点与不推送窗口；成员逐卡本地验收、review 和提交，统一继承最终树的 C/D 覆盖（G-12）。
- **修复聚合**：同一未发布修复 frontier 中 2–3 个已实际阻断严格仓库质量门的独立缺陷，各自保持 implementation 卡，以 `REL-*` 预登记唯一 patch 发布点；不属于 G-08 不可分割家族，也不代替 G-12 用户指令（G-13）。
- **恢复模式（字段名 `Rollback mode`）**：`revert` / `forward-only` / `compensating` / `immutable-release` 四种之一（G-01）。不可逆变更用后三种表达，不要求「一次 revert 撤销」。

## 标题

`# <主题>计划（<YYYY-MM-DD>）`

## 文档职责

本文解决 `<问题/能力>`，目标是 `<可交付结果>`。

本文只规划任务，不宣称实现完成。落地时每个任务都必须先刷新源码锚点，再按任务卡验收。

### 适用范围

- `<包含的命令/模块/服务>`
- `<包含的 DB schema、HTTP API、配置项或存储格式>`
- `<包含的测试、文档、迁移或发布动作>`

### 非目标

- `<明确不做的能力>`
- `<延后到其它计划/RFC/ADR 的范围>`
- `<容易被误解但本计划不承诺的行为>`

### 成功定义

- `<用户或系统行为变化>`
- `<机器接口或数据状态变化>`
- `<文档、测试、发布证据>`
- `<何时可标记计划完成>`

## 事实基线

> 所有行号和源码锚点必须在开工当天刷新。过期锚点只能作为历史线索。

| 类别 | 当前事实 | 证据 |
|---|---|---|
| 代码入口 | `<src/...>` | `<file:line>` |
| 数据/状态 | `<Postgres 表 / redis key / object namespace>` | `<file:line>` |
| CLI 命令 | `<mega2 ...>` | `<src/commands/mod.rs:line（builtin / builtin_exec / load_mode 三处注册）>` |
| HTTP API | `<METHOD /api/v1/...>` | `<src/api/router/...:line>` |
| 配置项 | `[section].key` | `<config/config.toml:line + src/config/model.rs:line>` |
| 错误类型 | `<MegaError::...>` | `<src/common/errors/mod.rs:line>` |
| 迁移 | `<m<YYYYMMDD>_<HHMMSS>_<slug>>` | `<src/jupiter/migration/mod.rs 的 migrations() 注册行>` |
| 文档 | `<docs/...>` | `<file:line>` |
| 测试 | `<-p mega2 --lib '<mod::tests>' 或 -p mega2 --test <target>>` | `<file:line>` |
| 工作区前置 | `<.env.test 是否存在 / 测试栈是否已起（Postgres 15432、Redis 16379…）>` | `<.env.test.example / docker/docker-compose.test.yml:line>` |
| 外部参照 | `<Mega repo@sha>` | `<path + 核对日期>` |

### 当前缺口

| ID | 缺口 | 影响 | 证据 | 计划动作 |
|---|---|---|---|---|
| GAP-01 | `<问题>` | `<用户/生产影响>` | `<file:line 或外部证据>` | `<任务 ID>` |

## 与其它计划的关系

| 计划/文档 | 关系 | 本计划处理 |
|---|---|---|
| `plan-long.md` | `<关联 PT/SB 编号>` | `<链接、消费、更新状态或不触碰>` |
| `plan-YYYYMMDD[-<words>].md` | `<前置/并行/替代/冲突>` | `<复用、不重做、迁移、关闭>` |
| `docs/refactoring/*.md` | `<事实源或契约>` | `<同步方式>` |
| `AGENTS.md` / `README.md` | `<工程约束基线>` | `<遵守、提出修订或登记漂移>` |

## 评审结论与修订记录

计划成稿前必须从以下维度做一次自审；如果有阻断项，先修计划再开工。

| 维度 | 结论 | 修订动作 |
|---|---|---|
| 合理性 | `<目标是否值得做>` | `<调整>` |
| 可行性 | `<任务是否可拆、可交付>` | `<调整>` |
| 任务卡粒度 | `<是否存在多轴卡、L/XL 卡、碎片卡、未登记的合并发布>` | `<按 G-* 拆分/合并/登记例外>` |
| 依赖与顺序 | `<DAG 是否无环、是否缺边、发布顺序是否可执行>` | `<调整>` |
| 完整性 | `<测试/文档/迁移/回滚是否齐全>` | `<调整>` |
| 安全性 | `<权限、secret、路径、网络、模型输入>` | `<调整>` |
| 功能正确性 | `<状态机、边界条件、错误路径>` | `<调整>` |
| 接口兼容 | `<CLI/HTTP API/配置/schema/错误>` | `<调整>` |
| 数据流与控制流 | `<事务、幂等、并发、分布式状态>` | `<调整>` |
| 性能与容量 | `<热路径、复杂度、存储增长>` | `<调整>` |
| 可靠性与容错 | `<崩溃恢复、重试、资源释放>` | `<调整>` |
| 可维护性 | `<事实源、抽象边界、重复实现>` | `<调整>` |

### 修订历史

计划成稿后的每次规范性变更（任务卡拆分/合并、依赖调整、发布边界变化、决策反转）都必须在此登记一行，时间用 `YYYY-MM-DD HH:MM:SS UTC`；G-09 的拆分同步以本表为闭环凭证。

| 时间 | 触发 | 变更内容 | 原卡 → 新卡 | 受影响的引用 |
|---|---|---|---|---|
| `<YYYY-MM-DD HH:MM:SS UTC>` | `<自审 / review R<n> / 现状核对>` | `<做了什么规范性修改>` | `<TASK-ID> → <TASK-ID>, <TASK-ID>` | `<实施顺序、依赖登记表、REL-*、追溯表、测试矩阵、里程碑、风险表>` |

## 已决议设计决策

实现时若需偏离本节，必须先修改计划并说明原因，不得在代码中静默改语义。

### ADR-<PREFIX>-01: <决策标题>

- **Status:** Accepted
- **Context:** `<为什么需要这个决策>`
- **Decision:** `<选定方案>`
- **Alternatives considered:** `<备选方案及拒绝理由>`
- **Consequences:** `<带来的约束、风险、后续工作>`
- **Revisit when:** `<何时应重审>`

## 全局工程约束

以下约束对本文所有任务生效。任务条目不再逐条重复，违反任一项即视为任务未完成。

- **GC-01 现状核实前置:** 每个任务开工前重新核对计划、相关开发文档、当前代码和测试。如果已实现，则任务改为补测试、补文档、更新状态或关闭，不重复实现。
- **GC-02 单一事实源:** entity 定义、配置解析、API schema、权限策略、错误类型和共享 helper 必须有单一事实源。禁止 CLI handler、HTTP handler、migration 和测试 fixture 各自复制等价逻辑。
- **GC-03 Mega 目标项目与 mega2 扩展边界:** 直接从 Mega 移植的代码表面必须标注来源和差异；mega2-only 表面必须说明替代方案、用户影响和机器接口。
- **GC-04 输出与错误契约:** 用户可见错误使用 `MegaError` 稳定变体并同步 `docs/errors.md`。HTTP 状态码、JSON 响应、CLI 退出码和人读输出必须分别验收。注意 `MegaError` 目前**没有**数值错误码注册表，变体→HTTP 状态的映射只存在于 `src/common/errors/api.rs` 的转换实现里；改动该映射必须同时更新 `docs/errors.md` 或在卡内说明为何不需要。
- **GC-05 文档同步:** 命令、配置、HTTP API 或公开行为变化必须同步对应 `docs/` 下文档、`config/config.toml` 注释与 `README.md`。`docs/` 的语言约定以 `AGENTS.md`「Documentation Conventions」为准：用户指南成对维护（英文 `<name>.md` 与中文 `<name>.zh.md`；早期中文优先文档的英文版为 `<name>.en.md`），改动其一必须同卡同步另一份，并把两份路径都列入 `Docs and compatibility impact` 与 `Implementation write set`；`docs/plan/` 与 `docs/refactoring/` 为中文优先。OpenAPI 由 `utoipa` 在运行时聚合、**磁盘上没有落盘的 spec 文件**，因此 API schema 证据只能取自运行中的 `/api/openapi.json`。
- **GC-06 测试覆盖:** 新增 entity / storage / migration 必须附带 `#[cfg(test)] mod tests`，使用 `test_db_connection` + `apply_migrations` 集成测试。新增 CLI 子命令必须附解析测试，并覆盖 `builtin()` / `builtin_exec()` / `load_mode()` 三处注册。新增集成 test target 直接在 `tests/<name>.rs` 建文件（cargo 自动发现，无需 `[[test]]` 声明），但必须同步本计划「测试矩阵」与 `docs/refactoring/integration.md` 的覆盖矩阵。
- **GC-07 安全默认值:** 未满足认证、授权（Cedar）、路径归属、schema 版本、对象闭包或 secret redaction 前置时默认 fail-closed。任何 fail-open 必须有显式用户选择、日志和测试。已知现状：Cedar guard 当前使用硬编码 permit-all 且 `EntityStore` 启动时为空，任何依赖「授权已生效」的验收判据都必须先验证该前提，不得假定。
- **GC-08 原子性与恢复:** 修改 DB 事务、redis 状态、对象存储、配置、vault secret 或发布状态时，必须定义事务边界、幂等键、崩溃窗口和回滚/前滚策略。
- **GC-09 并发与资源生命周期:** DB 连接池、redis 连接、文件句柄、异步任务队列和临时目录必须有释放/恢复语义；测试不得依赖未隔离的全局状态（改环境变量的测试必须使用 `src/config/testing.rs` 的 `env_lock` / `EnvVarGuard`）。
- **GC-10 性能预算:** HTTP 热路径、DB 查询、对象存储读写、Git 协议操作和后台任务不得引入无界扫描、无界内存或 N+1 DB/网络调用。需要时写出数据规模和断言。
- **GC-11 生产 panic 禁止:** 生产路径不得新增裸 `unwrap()`、`expect()`、`panic!()`；必须用 `MegaResult`、`anyhow::Context` 或领域错误返回可操作信息。
- **GC-12 精确提交:** 提交前只 `libra add <相关路径>`，不得使用 `commit -a`。发现无关脏状态时保留并报告，不得清理、重置或混入提交。**本仓由 Libra 管理**（权威目录 `.libra`；**不得**使用 `git`）。（**2026-09-20 订正：** 2026-08-27 模板曾误称 checkout 由 Git 托管且 Libra 元数据已移除——该记录与当前事实不符（无 `.git`）。存量计划里的 `git add` / `git commit` 是当时的事实记录，按「模板版本与迁移政策」不追认为违规，也不回改历史计划。）

## 执行检查必备需求（强制）

任一要求未满足，对应任务不得标记完成。条目使用稳定 ID，正文引用时用 ID 而不是序号，便于后续插入条目而不破坏交叉引用。

1. **ER-01 开工前安全检查:** 必须完成下列四项，缺一不可。
   - `libra status --short --branch`（`--branch` 才会输出 `## <branch>...<upstream>` 行；不带它只有文件状态），确认当前分支与计划指定分支一致、工作区脏状态、目标文件是否已有无关改动。若目标文件已有未确认用户改动，先报告并避免覆盖。需要 ahead/behind 时读 `libra --json status` 的 `data.upstream`（`ahead` / `behind` / `gone` / `remote_ref`），或看短格式的 `[ahead N, behind M]`。禁止 `git status` / `git rev-parse` / `git rev-list`（本仓无 `.git`，这些命令会直接失败）。（**2026-09-20 订正：** 2026-08-27 模板要求 `git status` 并声称 `main` 未配置 upstream——该记录已过期；当前 `main` 跟踪 `origin/main`。）
   - ~~确认路径依赖 `../orbit` 已就位~~ **（2026-08-27 订正：本项已失效，无需执行。）** 对象存储自 `plan-20260824` 起完全内联为 `src/orbit_api/`（traits/config/errors）与 `src/orbit/`（`object_store` 后端），由 `src/jupiter/storage/object_storage.rs::build_object_storage` 直接调用 `crate::orbit::factory::ObjectStorageFactory::build`；**已无** sibling `../orbit`、**已无** `crates/orbit*` workspace 成员、**已无** `orbit-api` path 依赖，也**没有** `ObjectStorageProvider` 进程级注册表。因此不存在「缺失 sibling checkout 导致 cargo 依赖解析失败」这一失败模式，遇到 `cargo` 解析失败应按真实原因排查。拓扑说明见 `docs/refactoring/orbit.md` 头部与 `README.md`「目录关系」。
   - 确认 `.env.test` 是否存在（仓库只提供 `.env.test.example`，`.env.test` 本身被忽略）。缺失时按 `AGENTS.md` 的规定停下来确认，**不得**静默降级为不 source 的 `cargo test --all`。
   - 确认需要的测试服务是否已启动：`docker compose -f docker/docker-compose.test.yml up -d --wait`（Postgres `15432`、Redis `16379`、Mailpit `11025/18025`、RustFS `19000/19001`；RustFS 桶初始化需要额外的 `--profile init run --rm rustfs-init`）。Postgres 缺失会让相关用例直接 panic 而不是跳过。
2. **ER-02 先核对后实现:** 刷新本任务相关源码锚点、文档锚点、测试 target 和外部参照 revision，再决定实现、补测、补文档、关闭或降级。
3. **ER-03 粒度门禁:** 开工前按粒度规则 `G-*` 逐条复核本任务卡，并逐字段核对该卡的 `Granularity` 摘要行。若核对后发现范围已扩大（新增行为轴、AC/Verification 超出该 Task type 的上限且没有已登记的 `EX-*` 覆盖、scope 升到 L 且没有已登记的 `L-exception`、写集与其它在跑任务重叠），先修改计划拆卡或登记白名单内的豁免再开工，不得在实现中静默扩张任务范围。
4. **ER-04 每卡验收门:** 门由 **A 表面 focused 门**（按实际改动的表面）+ **B 类型门**（按 `Task type`）+ **C 发布收口门**（覆盖要求对所有非延后卡生效，执行归属见下）+ **D 远端后置门**（有不可本地复现的 CI 语义时）四组组成，**所有适用行累加**，全部通过才算验收。权威口径分层：`AGENTS.md`「Required Checks Before Submitting Code Changes」的三门（`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`source .env.test && cargo test --all`）是**任何会提交的改动**的完成契约，模板不得削弱；`AGENTS.md` 另强制 `cargo build` 与 `cargo build --tests` 均 0 错误 0 警告。任务卡指定的 focused 用例是在此之上的**附加**门，用来证明本卡行为，不是三门的替代品。权威口径变更时必须同批同步 `AGENTS.md`、`docs/plan/README.md`，以及**采用本模板当前版本的计划**（存量计划按「模板版本与迁移政策」处理，不因本条被追认为违规）。

   **门不计入条目上限：** 本条列出的门是全局强制门，**不计入**任务卡 `Verification` 的 G-03 条目计数；`Verification` 只登记本卡特有的判据（指定用例、新增守卫、手工证据）。

   **两个正交状态字段（都在任务卡登记）:**
   - `Lifecycle`（执行生命周期）：`pending` | `in-progress` | `blocked`（ER-10 的越界故障置此值）| `done`。
   - `Acceptance`（验收状态）：空 | `locally-accepted` | `remote-pending`（仅当本卡有适用的 D 组远端后置门）| `complete`。与 `AGENTS.md` 的完成契约对齐 —— 任何改动只有三门全绿才算 done，因此：
     - `locally-accepted` = 本卡适用的 **A 组 + B 组**门已过，但本卡的 **C 组覆盖**（自行执行或从承接卡继承，见下）尚未取得。此状态下**不得**对外报告「完成 / done」。
     - `remote-pending` = A/B 已过且 C 组覆盖已取得（含一次三门全绿的运行，其被测树状态包含本卡最终变更），但本卡适用或继承的 **D 组**远端后置门尚未全绿。此状态同样**不得**报告完成。
     - `complete` = 本卡的 **A + B** 已过、**C 组覆盖**已取得、且适用或继承的 **D 组**已全绿或按本模板 `EX-*` 规则具名延期。无 D 时 C 覆盖到手即可 `complete`；有 D 时按以下路径处理。
     - 唯一状态转移路径：A/B 通过 → `locally-accepted` → ER-05 review PASS → 取得 C 组覆盖 →（无 D：`complete`；有 D：`remote-pending` → D 全绿或具名 `EX-*` 延期 → `complete`）。已在 C 覆盖之后才批准的延期可从 `remote-pending` 转入 `complete`；延期前已按事实登记的中间状态不得伪造为绿灯。
   - 两者独立取值：`blocked` 卡的 `Acceptance` 可以已是 `locally-accepted` 甚至 `complete`（例如变更已被三门覆盖，但仍卡在外部前置）。`Lifecycle=done` 必须以 `Acceptance=complete` 为前提；`blocked` 必须先回到 `in-progress` 并完成剩余动作才能进入 `done`，**不允许**从 `blocked` 直接标 `done`。计划完成门另要求所有非延后任务都到 `done`（见「完成判据」）。`Granularity` 里的 `complete=yes` 是 G-02 的结构完整性判据，与本字段无关，不可混用。

   **C 组覆盖与执行归属（每张非延后卡都必须取得 C 覆盖，但不都自己执行）:**
   - **独立发布卡（`Release boundary = independent`）与发布点卡（`release` / `family release point` / `plan release point` / `repair aggregate release point`）**：自行执行完整 C 组门。
   - **`family child`、`plan release child` 与 `repair aggregate child`**：逐卡取得 A/B、fmt/clippy、ER-05 `PASS` 和精确本地提交；不 bump、不构建发布产物、不推送 branch/tag、不创建 GitHub Release。**继承**具名唯一发布点的 C 覆盖——前提是发布点的三门运行其被测最终树包含本子卡全部最终变更；同时继承该发布点适用的 D 组。G-12 与 G-13 子卡在唯一发布点的 C/D 取得前不得记 `done/complete`；未取得 C 时最多为 `locally-accepted`。采用 G-12 megaui 成员推送变体的组例外：成员按该变体逐卡推送 megaui `main`，其本地检查与推送后的检查由该计划自己的门定义给出；版本化的 C 与 D 仍继承唯一发布点。
   - **`no-release` 卡（`docs` / `audit` / `spike` / `handoff`）**：不 bump、不打 tag、不创建 Release；按是否自行推送分两种，卡内 `C/D coverage from` 必须写明，不得留空。**(a) 不自行推送**（处于 G-08 / G-12 / G-13 不推送窗口内，或随承载点一并推送）：继承具名承载发布点（或计划收口点）的 C 覆盖与其 D 组，承载点的被测最终树必须包含本卡提交；`C/D coverage from` 写该承载点 ID。**(b) 按 G-10 自行把提交推送到 `main`**：本卡就是「会推送的卡」，自行执行 C 的①③④⑤⑥（②⑦⑧不适用），并把这次推送实际触发的远端运行登记为本卡自己的 D 项。没有版本发布点为它提供额外覆盖时（例如只含文档卡的计划，或在计划最后一次版本发布之后才推送的卡），`C/D coverage from` 写 `self`；存在具名的后续版本发布点、且该发布点的被测最终树包含本卡提交时，版本化门（tag、GitHub Release 与 tag 触发的 Docker D）另由该发布点提供，写 `self + <版本承载点 ID>`。(b) 类卡不是 ER-08 的终态仅证据收口 `release` 卡，不得借用该卡型的规则。G-12 megaui 成员推送变体中随组的 `no-release` 卡按该变体执行。
   - 继承 D 组的卡同样按上述路径处理；具名延期必须明确覆盖本卡及承载发布点。
   - **不存在「用零命中守卫替代三门」的通道**——零命中守卫只用于证明这类卡未改代码，不改变其在取得 C 覆盖前仍是 `locally-accepted` 的事实。

   门分四组，全部适用者累加：**A 表面 focused 门**（按实际改动的表面，每个表面唯一命中一行，命中几行加几行）+ **B 类型门**（按 `Task type` 取一行）+ **C 发布收口门**（由会推送的卡执行，其覆盖可被 `family child` / `plan release child` / `repair aggregate child` / `no-release` 卡继承）+ **D 远端后置门**（只在存在不可本地复现的 CI 语义时适用）。A/B/C 是本地可完成的门；D 只能在推送之后取得证据，因此**不阻塞** `locally-accepted` 与 ER-05 的 review 顺序。

   **A 表面 focused 门**（覆盖全部合法生产表面；`family child` / `plan release child` / `repair aggregate child` 复用同一映射）：

   | 实际改动的表面 | focused 门 |
   |---|---|
   | lib target `mega2_core` 的纯单元逻辑（测试写在 `src/**` 的 `#[cfg(test)]` 里） | `source .env.test && cargo test -p mega2 --lib '<mod::path::tests>'` |
   | lib target 中需要真实 Postgres 的逻辑（storage / entity / migration / config secret） | 先起测试栈，再 `source .env.test && cargo test -p mega2 --lib '<mod::path::tests>'`；用例必须走 `test_db_connection` + `apply_migrations` |
   | 进程级黑盒 / CLI 集成行为（`tests/**`） | `source .env.test && cargo test -p mega2 --test <target> -- --test-threads=1 [<filter>]`（`--test <target>` 不可省略：漏写会把 lib 单测一并拉进来，不再是 focused 门） |
   | bin target 源码（composition root：global allocator、`parse` 分发；本仓为 `src/main.rs` 与 `src/bin/migrate_local_to_s3.rs`） | `source .env.test && cargo test -p mega2 --test <target> -- --test-threads=1`（经 `CARGO_BIN_EXE_mega2` 黑盒覆盖真实二进制）**加** `cargo clippy -p mega2 --all-targets -- -D warnings`（`--all-targets` 在单包形态下已覆盖两个 bin target，此处保留为本表面的 focused 证据） |
   | CLI 解析与注册（`src/cli.rs`、`src/commands/**`） | `cargo test -p mega2 --lib 'cli::tests'` + `cargo test -p mega2 --lib 'commands::'`；新增/改名子命令必须同时断言 `builtin()`、`builtin_exec()`、`load_mode()` 三处 |
   | HTTP API 路由 / handler / OpenAPI 注解（`src/api/**`、`src/server/http_server.rs`） | `cargo test -p mega2 --lib 'api::'` + 启动服务后拉取 `/api/openapi.json` 的 sanitized 证据（无落盘 spec，只能取运行时输出） |
   | `src/callisto/**`、`src/jupiter/migration/**` | `migrations()` 注册列表已登记的断言 + `apply_migrations(&db, true)` 集成用例；若该迁移的 `down` 是 no-op，必须在 `Rollback mode` 写 `forward-only`，不得声称可回滚 |
   | `config/config.toml`、`src/config/**` | config 校验链本地等价：`cargo run -p mega2 -- --config config/config.toml config validate`，按改动追加 `config init --output <tmp> --force`、`config validate --deny-warnings`、`--profile <name> config validate --show-sources`，以及坏配置的非零退出与 secret 不泄漏断言 |
   | Git 协议 / LFS（`src/ceres/protocol/**`、`src/contract/git_protocol/**`、`src/ceres/lfs/**`、`src/api/router/lfs_router.rs`、`src/server/http_server.rs`） | `scripts/git_protocol_smoke.sh` 本地等价，前置按本脚本、当前服务配置与 `docker/docker-compose.test.yml` 现场核对；仅在实际 workflow 运行该矩阵时再读取对应 job（本格只给骨架，不是快照事实源）：① `docker compose -f docker/docker-compose.test.yml up -d --wait postgres redis`；② `cargo build --release -p mega2`；③ **起 `service http` 前必须覆盖数据面**——仓库默认 `config/config.toml` 指向 `postgres://localhost:5432/...` 与 `redis://127.0.0.1:6379`，与测试栈的 `15432` / `16379` 不符，用默认配置起服务必然连不上；须 `source .env.test` 或显式导出 `MEGA_DATABASE__DB_URL`（建议独立 smoke 库）、`MEGA_REDIS__URL`、`MEGA_BASE_DIR`，并用同一 `MEGA_BASE_DIR` 预置 `mail.password` secret（mail 启动路径 fail-closed，缺 secret 时进程直接退出且不绑定端口）；④ 起服务后轮询 `/api/openapi.json` 就绪；⑤ 只读用例（ls-remote / clone / fetch / protocol v2 / shallow / blob:none）匿名即可通过（`git.anonymous_access` 默认 `true`），此时 `MEGA2_HTTP_REPO_URL=http://127.0.0.1:9000/` 足够；⑥ **push / tag / LFS 用例需要鉴权**：receive-pack 无有效 Mono access token 一律 401，而脚本只能通过 URL 传凭据，因此必须先向 smoke 库 `access_token` 表播种一次性 token，并写成 `http://<user>:<token>@127.0.0.1:9000/`（token 按 ER-11 脱敏，不得进验收证据）；漏做这一步会让全部 push/tag/LFS 用例以 401 失败，**不得**判为协议实现回归；⑦ **LFS 卡必须同时设 `MEGA2_GIT_SMOKE_PUSH=1 MEGA2_GIT_SMOKE_LFS=1`**——LFS 矩阵嵌在 push 分支内，只设 `MEGA2_GIT_SMOKE_LFS=1` 时脚本只打印 `SKIP: HTTP LFS push/clone also requires MEGA2_GIT_SMOKE_PUSH=1` 且仍以退出码 0 结束，该 skip **不得**作为 LFS 证据（属「Verification 判定口径」禁止的幽灵验收）；LFS 验收必须断言输出出现 `PASS: HTTP LFS push and clone` 且末行 summary 为 `0 failed`，并预装 `git-lfs`（缺失直接判 FAIL） |
   | Cedar 策略与守卫（`src/contract/policy/**`） | 对应单元/集成用例 + 明确断言当前 permit-all 与空 `EntityStore` 前提是否被本卡改变 |
   | 仓库配置与 CI（`Cargo.toml` 非版本行、`rustfmt.toml`、`docker/docker-compose.test.yml`、`scripts/**`、`.github/workflows/**`） | 受影响 CI job 的本地等价命令，按下文「仓库配置与 CI 展开规则」现场提取；不可本地复现的部分归 D 组 |
   | 只改文档 / 索引（无代码、无配置） | 无表面 focused 门，只走 B 组的结构与链接门 |

   **Rust 行的修饰规则（不是独立表面）:** env 约束与线程约束是上面几条 Rust 行的**修饰条件**，不构成独立表面：先按测试归属唯一选中 `-p mega2 --lib` 或 `-p mega2 --test <target>` 中的一行，再把该 target 实际需要的 env 变量与线程约束**并入同一条命令**，例如 `source .env.test && cargo test -p mega2 --test integration_vault -- --test-threads=1`（`source .env.test &&` 前缀不可省略）。`Cargo.toml` 的 `[features]` 段当前声明 `default = []` 与可选特性 `fastcdc`（2026-11-26 核对），因此 `--all-features` 会额外启用 `fastcdc`。focused 门只在本卡改动涉及该特性时才带 `--features fastcdc`，不要用 `--all-features` 冒充一条独立的 focused 门；全局 clippy 门保持 `--all-features`。

   **默认包与默认 target 选择（本仓事实，2026-08-27 核对；直接影响门的覆盖面）:** 自 `plan-20260824` 单体内联后本仓是**单 package** 仓库——根 `Cargo.toml` 只有 `[package] name = "mega2"`，**没有** `[workspace]` 段，也没有任何子 package（`rg '^\[workspace\]' Cargo.toml` 零命中，全仓只有一个 `Cargo.toml`）。因此 `-p mega2` 在本地命令里与省略它**等价**；模板和任务卡仍统一写全，只是为了命令可直接复制、且在未来重新拆包时不失效。真正需要显式限定的是 **target**：这一个 package 同时含 lib target `mega2_core`、两个 bin target（`mega2`、`migrate_local_to_s3`）和 `tests/` 下的集成 target（2026-11-26 核对为 21 个 `tests/*.rs`，以执行时的实际文件为准），不带 `--lib` / `--test <target>` 的 `cargo test` 会把它们全跑一遍，focused 门必须靠 `--lib` 或 `--test <target>` 收窄（这也是上表每行都带 target 限定的原因）。反过来，`cargo build`、`cargo build --tests`、`cargo clippy --all-targets --all-features -- -D warnings`、`cargo +nightly fmt --all --check`、`source .env.test && cargo test --all` 在单包形态下**都覆盖全部 target**（含两个 bin），旧模板记录的「全局 clippy 门漏掉 `bin` 包」缺口已随单体内联消失。唯一仍需消歧的是 `cargo run`：两个 bin target 由 `Cargo.toml` 的 `default-run = "mega2"` 兜底，要跑另一个必须显式 `--bin migrate_local_to_s3`。

   **不得**为了凑一条 Rust 命令而制造与本卡无关的用例；也不得因为「C 组已有全量测试」就跳过 A 组某个表面的行。

   **仓库配置与 CI 展开规则:** 受影响 job 必须**从本卡实际改动的那个 workflow 文件现场提取**。模板不保存 job→命令的映射快照（必然漂移）。两步：

   ① 列出 job，且必须限定在 `jobs:` 节点内（裸 `rg "^  [a-z...]:"` 会把 `on:` 下的 `push`/`pull_request`、`permissions:` 下的 `contents` 误报为 job）：

   ```bash
   awk '/^jobs:/{in_jobs=1; next} in_jobs && /^[^[:space:]]/{exit} in_jobs && /^  [A-Za-z0-9_-]+:/{print FNR ":" $0}' .github/workflows/<file>.yml
   ```

   ② 读取受影响 job 的**完整定义**——`permissions`、`strategy` / `matrix`、job 与 step 级 `env`、`if`、`working-directory`、`run`、`uses`、`with`——再据此写判据。只看 `run:` 不够：action 步骤的行为还由 `uses` / `with` 决定。分流：
   - **可本地复现**的步骤 → 抄成命令进 A 组，保留其 `env`、`working-directory`、线程与 URL 约束。**依赖 GitHub checkout 的步骤不得照抄**：`actions/checkout` 对应的本地事实是「当前工作树即 checkout」。`${RUNNER_TEMP}` 换成本地临时目录，`>> "$GITHUB_ENV"` 换成同一 shell 会话内的 `export`。
   - **不可本地复现**的语义（例如 GitHub runner、凭据注入、远端 registry 构建与推送）→ 不得凭空造本地通过证据；实际触发后的 workflow/job 结果归入下文 **D 组远端后置门**。

   不保留 workflow 清单或 job→命令的固定快照；每张卡按执行时 `.github/workflows/` 中实际存在的文件核对触发事件、ref、`paths:` / `paths-ignore:`、job 与 `if`，再把本地等价命令和远端判据分别登记到 A/D 组。

   **B 类型门**（按 `Task type` 取一行）：

   | Task type | 类型门 |
   |---|---|
   | `implementation` / `migration` / `removal` | 无额外类型门（由 A 组 + C 组构成完整验收；`family child` / `plan release child` / `repair aggregate child` 自跑 A 组 + fmt/clippy，C 覆盖继承自具名唯一发布点） |
   | `docs` / `audit` / `handoff` | 结构与链接门：本卡产物文件存在且章节完整、内部链接与 `file:line` 锚点可解析、新引入的 `docs/*.md` 路径全部真实存在（本仓已有多处悬空文档引用，不得新增）、`libra status --short --branch` 无越界改动。这三类**必须保持 no-code / no-config**：一旦发现需要改动代码或配置，不得「就地升级门」，必须先按 ER-03 把卡重分类为 `implementation` / `migration` / `removal`，同步 `Release boundary`、`Version increment`、`Release write set`，重跑粒度门后再执行 |
   | `spike` | 产物门：结论文档或 ADR 已落盘、go/no-go 已判定、承接卡已登记；**allowlist diff 门**——spike 在隔离的候选上执行，或者逐路径比较开工前后的文件类型、可执行位与实际内容（含开工时已是修改状态或未跟踪的文件——只比较状态行无法发现对它们的再次修改，只比较内容又会漏掉文件模式的变化，例如生产脚本被去掉可执行位）；归属于本卡的全部变更必须落在本卡 `Deliverables` 声明的产物与共享记账文件之内，开工前已存在的他人改动不计入；且生产表面零改动（至少覆盖 `src/**`、`tests/**`、`config/**`、`scripts/**`、`Cargo.toml`、`Cargo.lock`、`rustfmt.toml`、`docker/docker-compose.test.yml`、`.github/workflows/**`），用「Verification 判定口径」的退出码模板逐条守卫 |
   | `release` | 实际版本发布点：聚合守卫（本组引入的全部新守卫用例）+ release note / 兼容证据；终态仅证据收口卡：核对既有版本的 D 证据、计划状态、文档链接与兼容记录，不生成新版本的 release note |

   **C 发布收口门（由会推送的卡执行，顺序强制）:** ① 版本面 parity 预检（ER-08）→ ② 仅在 `Version increment` 非 `N/A` 时按其值 bump 版本面（当前为**一处**：`Cargo.toml` 的 `version`，处数以 ER-08 的开工日核对为准）+ 让工具链刷新 `Cargo.lock` 的对应条目（不手改）→ ③ 在**最终待提交树**上（实际 bump 时须在 bump 后）跑 `AGENTS.md` 三门（fmt、clippy、`source .env.test && cargo test --all`）→ ④ `cargo build` 与 `cargo build --tests` 均 0 错误 0 警告；需要可执行产物时另跑 `cargo build --release -p mega2` → ⑤ `libra add <相关路径>` + `libra commit -s -m` → ⑥ 推送并确认 branch ref：`libra push origin main` 成功且远端 ref 已更新 → ⑦ 对每次实际版本 bump，在该提交上创建同名标注 tag：`libra tag -m "v<version>: <summary>" v<version>`，并以 `libra push origin refs/tags/v<version>` 推送 → ⑧ 分析该版本最终 diff，人工撰写标准 release note 后执行 `gh release create v<version> -R gitmono-dev/mega2 --title "v<version>" --notes-file <release-notes-file>`。release note 必须包含 Highlights、用户可见变更、兼容性 / 配置 / 迁移说明（无则写 `N/A`）、验证结果和已知限制；禁止使用 `--generate-notes` 或其它自动生成内容。`Version increment=N/A` 的卡不创建 tag 或 release。

   G-13 唯一修复聚合发布点须在全部子卡的明确代码根因/修复、独立 A/B、fmt/clippy、ER-05 `PASS` 和精确本地提交齐备后，先取得本发布点的 ER-05 `PASS`，再独占按上述①–⑧顺序执行一次实际 patch 发布；③④的最终被测树必须包含全部成员最终变更，不能用子卡 focused 门替代。

   实际 bump 的卡，其三门必须覆盖 bump 后的最终状态——bump 与 `Cargo.lock` 刷新本身可能引入格式、lint 或编译回归，`cargo build` 不能替代 clippy 与全量测试。

   符合 ER-08 的**终态仅证据收口 `release` 卡**写 `Version increment=N/A`、`Release write set=N/A`：C 的版本修改②、tag⑦、人工 GitHub Release⑧不适用；版本面预检①、最终树上的三门③、构建④、精确提交⑤与 branch 推送⑥仍须执行，且 ER-05 review `PASS` 必须先于 C。D 仍按实际事件/ref/路径/job 判定；不因本卡无 tag 而豁免此前独立代码卡、家族发布点、G-12 计划级唯一发布点或 G-13 修复聚合发布点的版本化发布及其 D 门。G-12 中此类收口只能发生在唯一 patch 发布点的 D 成功之后，作为第二次**仅证据文档的 branch 推送**，不得再 bump/tag/创建 Release，也不能成为提前推送代码的通道。

   **C / D 边界（唯一口径）:** C 组包含已验证的 branch 推送、适用时的 tag 推送与人工 GitHub Release，直至上述本地发布动作全部完成；对应 branch/tag/PR/手动触发的远端 workflow 结果归 **D 组**，即使远端运行与 C 后段并行。任务卡必须为每个 D 组项登记：workflow 文件、job 名、**实际触发事件与 ref**、该 ref 指向的提交、`paths:` / `paths-ignore:` 与 job `if` 的适用性（两者均无时记「无过滤」）、以及远端成功判据。

   **D 远端后置门（仅在实际事件/ref 触发不可本地复现的 CI 语义时适用）:** 先现场读取各 workflow 的 `on` 事件、branch/tag/ref 条件、`paths:` / `paths-ignore:`、job `if`，再按本卡实际采用的 PR、手动触发与 branch/tag 推送逐项映射。**没有 `paths:` 和 `paths-ignore:` 才表示无路径过滤**，不能据改动文件类型判 `N/A`；事件/ref 未触发任何 job 时才按事实写 `N/A`，注明未触发原因，不得虚构远端通过。

   | 实际事件与 ref（2026-10-09 核对；执行时重读） | workflow / job | 路径与 D 判据 |
   |---|---|---|
   | `pull_request`（记录 PR 与实际运行的 ref/提交） | `.github/workflows/repository-gates.yml` / `linux` | 无路径过滤；采用 PR 流程且 job 实际运行时，要求该运行成功 |
   | 显式 `workflow_dispatch`（记录所选 ref/提交） | `.github/workflows/repository-gates.yml` / `linux` | 无路径过滤；只有实际手动触发的运行才登记，不把可手动触发当作每卡自动门 |
   | `push` 到 `main` | 当前无匹配 workflow/job | branch 推送本身不产生 D 绿灯；若没有其它实际触发的远端 job，则 D=`N/A` |
   | `push` 匹配 `v*.*.*` 或 `v*` 的版本 tag（记录 `refs/tags/v<version>` 与其发布提交） | `.github/workflows/docker.yml` / `docker` | 无路径过滤；每次实际版本 bump 后的 tag 推送须取得该远端 job 成功（含 Docker registry 构建与推送），即使改动仅为文档也不能按路径豁免 |

   上表只说明核对日的现状；workflow 改动后，以执行时的事件/ref/路径/job 条件重算。D 证据必须对应**本卡或承载发布点的实际运行**；PR 运行不能替代 tag 的 Docker registry 门，branch 推送也不能替代未触发的 PR 或 tag 运行。

   - D 组**不属于**本地验收，不阻塞 `locally-accepted`，也不改变 ER-05「先本地验收再 review」与 C 组「review 通过后才提交推送」的顺序。
   - 适用的 D 组门全绿或按下文白名单具名延期后，该卡的 `Acceptance` 才能到 `complete`；此前停在中间态 `remote-pending`。延期只调整计划验收口径，不把未运行或未成功的 workflow 记为成功；G-12/G-13 唯一版本 tag 的 Docker D 不得延期。
   - D 组失败一律**前滚修复**（新提交 / 新版本），不得回退已推送提交；修复卡按 ER-10 的越界规则处理。

   「完成判据」的计划级门是最后一次总检查，不替代每张会推送的卡各自跑过的发布收口门。
5. **ER-05 代码 review 闭环:** 实现和本地验收完成后进行代码 review；review 问题修复后重跑相关验收，直到 review 明确给出 `PASS`。P0/P1 必须关闭，不得以「residual risk 已接受」替代 `PASS`（仅 P2 可由具名责任人书面接受）。采用多 Agent 并行预审时，遵循「多 Agent 并行开发与预审编排协议」的收敛规则：普通卡预审默认上限 **10 轮**并强制执行 **`P0 == 0` 延期清零底线（`P0-EXTENSION`）**——第 10 轮及之后只要任一方仍存在 `P0 > 0`（或缺少可解析的 P0 计数），必须自动继续轮次直至 `P0 == 0`；在 `≥ 第 10 轮` 确认 `P0 == 0` 后，按该轮意见完成剩余 P1/P2 修复并经主控独立全量单测与静态/写集复核通过后即可定稿收敛（`R10-Final` / `R<N>-Final`），提前达成双方 `PASS` 则立即收口。
6. **ER-06 文档与兼容同步:** 涉及公开行为的任务必须同步用户文档、开发文档、`config/config.toml` 示例、错误契约、运行时 OpenAPI 证据和测试矩阵。
   - **每卡必判定：** 每张卡的 `Docs and compatibility impact` 必须逐文件列出受影响的文档与配置示例，并把这些文件列入 `Implementation write set`；没有影响时写 `N/A` 并给出基于当前源码或用户表面的理由。不得因任务是内部实现或测试卡而省略判定，也不得用后续「补文档」卡拆开同一行为轴（G-02）。
   - **计数口径：** 由本卡公开行为变更触发的必需文档与兼容同步是全局强制门，与 ER-04 的强制门一样不计入 G-03 的 `Acceptance criteria` / `Verification` 条目上限。该口径不豁免逐文件登记、逐文件验收与同卡交付；独立文档任务和本卡特有的文档语义判据仍按独立谓词计数。
7. **ER-07 提交工作流与提交签名:** 本仓库使用 **Libra** 工作流：`libra status`、`libra add <相关路径>`、`libra commit -s -m "<scope>: <summary>"`、`libra push origin main`。**禁止 `git`**（无 `.git`）。**禁止 `--force`**；本地与 `origin/main` 分叉时停止并报告，按 ER-09 rebase/integrate 后再推。权威源：`AGENTS.md`「Task card release」与本模板 ER-04 / ER-07 / ER-08。（**2026-09-20 订正：** 2026-08-27 本条曾改写为 Git 工作流并声称 `.libra` 已删除——该记录与当前 checkout 不符。存量计划里的 `git *` 命令是当时的事实记录，不回改。）
   - 签名策略：`-s` / `--signoff` 只添加 `Signed-off-by` trailer，与 PGP 签名是两件事。Libra 用仓库 vault 钥做 PGP 签名（`.libra/vault.db`），**不走**外部 `gpg` / `user.signingkey`。当前 `libra commit` 支持 `-S` / `--gpg-sign[=<KEYID>]`（强制用 vault 钥签名，KEYID 被忽略）与 `--no-gpg-sign`，两者同时出现时最后一个生效；显式使用 `-S` 覆盖配置时，在提交记录中登记这一事实。未显式指定时，`commit.gpgSign`（`true` 强制、`false` 关闭）优先于 `vault.signing` 默认（为 `true` 且 vault 可解封时签名）。严禁以 `--no-gpg-sign` 绕过本卡要求。（**2026-11-26 订正：** 此前本条称 `-S` / `--gpg-sign` 不暴露，与当前 `libra commit --help` 不符。）
   - 预检**先读** `libra config get commit.gpgSign`；该键未设置时再读 `libra config get vault.signing`。`commit.gpgSign=false` 且未显式 `-S` 时不得当作「已启用签名」。不得去读 `git config`。
   - 每次提交后先固定提交 SHA（`COMMIT_SHA="$(libra rev-parse HEAD)"`），再对**同一提交**做两项校验：`libra log -1 --pretty=raw "$COMMIT_SHA" | rg -q '^gpgsig '` 核对签名头，`libra log -1 --only-trailers --trailer Signed-off-by "$COMMIT_SHA" | rg -q '^    Signed-off-by: '` 核对 DCO trailer。缺少 `Signed-off-by` 时一律不得推送；缺少 `gpgsig` 时，只有「字段全局默认与例外」中存在有效的 `豁免项 = ER-07 签名要求`（sign-off-only）`EX-*` 才可推送，否则不得推送，并记录 sanitized 原因（例如 vault 未解封）。不得改用 `git`，也不得把「无 `gpgsig`」静默当成签名成功。签名头只是结构证据，不等于密码学验签。
   - **本仓已知现状（2026-11-26 核对）:** `commit.gpgSign` 未配置；`vault.signing=true`；`main` HEAD 同时带 `gpgsig` 头与 `Signed-off-by`。`EX-*` 豁免路径当前无需启用。
   - **与 `README.md` / `AGENTS.md` 的优先级（必须按此执行）:** `README.md` Contributing 只列三门 cargo 命令并指向 `AGENTS.md`，不写提交命令。`AGENTS.md`「Task card release」已写 Libra 流程（`libra add` / `libra commit -s -m` / `libra push origin main`，禁止 `git` 与 `--force`）。计划执行时**以 ER-07 + GC-12 + `AGENTS.md` 为准**：`libra add <相关路径>` → `libra commit -s -m` → `libra push origin main`。
   - 提交信息沿用本仓已观察到的两种既有风格：发布类改动用 `v<version>: <summary>`；文档/测试/CI 类改动用 `<type>(<scope>): <summary>`。
8. **ER-08 版本与发布:** 版本权威源是根 `Cargo.toml` 的 `version`。**版本面自 plan-20260824 单体内联后只有一处**（2026-08-27 核对）：唯一 package 是 `mega2`（`Cargo.toml` `[package] name`，lib target 名 `mega2_core`，另有两个 `[[bin]]` target `mega2` / `migrate_local_to_s3`）；`bin/Cargo.toml` **已不存在**，`crates/orbit*` workspace 成员与 sibling `../orbit` 也已随内联移除。因此发布前的「版本面 parity 预检」在当前拓扑下退化为空操作，但**开工时仍须重新核对版本面文件数量**（`rg -n '^version' Cargo.toml` 与 `rg -l '^\[package\]' --glob '**/Cargo.toml'`）——若未来重新拆包，parity 预检与「不一致时先建立修复卡对齐、禁止直接 bump」的规则立即恢复适用。仅在实际版本递增时按任务卡的 `Version increment` 修改该处 version，让工具链刷新 `Cargo.lock` 的对应条目，其余步骤与顺序按 ER-04 的「发布收口门」执行（bump 后必须重跑三门）。
   - **包名口径**：`cargo` 命令一律用 `-p mega2`；模板与存量计划里出现的 `-p mega2-core` 是单体内联前的旧包名，已失效（同一裁定见 `plan-20260827.md` 的「包名口径」与其 R5 评审记录）。
   - `Version increment` 取值：`patch`（默认）| `minor` | `major` | `N/A`。
   - `N/A` 只适用于 `family child`、G-12 的 `plan release child`、G-13 的 `repair aggregate child`、`docs` / `audit` / `spike` / `handoff`，以及**计划终态、仅在已有版本的 D 结果后提交证据与文档的 `release` 收口卡**。后一类卡的 `Implementation write set` 仅含证据/计划状态/索引文档，不引入产品行为，`Release write set=N/A`，也不能充当版本发布点；所有独立发布的 `implementation` / `migration` / `removal` 卡及家族、计划级与修复聚合版本发布点仍须实际 bump、tag、创建 GitHub Release；`family child`、`plan release child` 与 `repair aggregate child` 分别由其具名版本化发布点覆盖，不得用仅证据收口卡代替。G-13 的唯一修复聚合发布点必须实际递增 `patch`，不能写 `N/A`。
   - 删除公开 surface、破坏兼容的 schema/协议变更必须用 `minor` 或 `major`，且递增级别由 ADR + 兼容窗口证据决定，不得用 patch 夹带；家族卡（G-08）的递增级别写在唯一发布点卡上，子卡为 `N/A`。G-12 只允许在整份计划的兼容审计证明 patch 足够时使用；若任何卡要求 `minor`/`major`，该计划保持 blocked，先修兼容设计或取得用户新的版本决策，不能以单次 patch 指令豁免兼容门。
   - `docs` / `audit` / `spike` / `handoff` 卡为 `N/A`，但必须说明产物随哪次提交进入仓库。
   - 每次实际版本 bump 必须创建并推送 `v<version>` 标注 tag，并以人工编写的标准 release note 创建同名 GitHub Release。release note 必须基于最终 diff，包含 Highlights、用户可见变更、兼容性 / 配置 / 迁移说明（无则写 `N/A`）、验证结果和已知限制；禁止 `--generate-notes`。`Version increment=N/A` 的卡不创建 tag 或 release。
9. **ER-09 push 失败策略:** 非 fast-forward 需要 pull/merge 后重新验收再推；认证、权限、网络或服务端失败不 blind retry，记录原因，待下一次修复/发布窗口处理。
10. **ER-10 内部服务错误（有界重试）:** Redis、Postgres、对象存储、SMTP、AI provider 等错误不得直接把任务宣告完成。先分类：确定性错误（4xx 参数/权限、schema 不符、编译或配置缺陷）不重试，按范围决定归属——只有当修复落在**本卡行为轴内**，且先更新本卡 `Acceptance criteria` / `Verification` / `Implementation write set` / `Granularity` 后**重跑 ER-03 的全部 `G-*` 仍然通过**（含 G-10 写集不与在跑卡新冲突）时，才作为本卡修复项就地修；任一条不满足就新建修复卡 `FIX-*`、加一条 `FIX-* -> 当前卡` 的依赖边，并把当前卡置为 `blocked`，不得为了「顺手修完」突破粒度；暂时性错误（超时、5xx、限流、网络中断）按指数退避重试，并写明**最大尝试次数与总时间预算**（计划未另行规定时默认 ≤ 5 次、总计 ≤ 30 分钟）。超预算后把任务置为 `blocked` 并记录 sanitized 证据与升级对象，不得静默空转。发布类动作（push）不自动重试，按 ER-09 处理。
11. **ER-11 证据卫生:** 验收证据不得保存 secret、API key、token、PII、未脱敏 transcript、绝对私有路径或原始 tool payload。需要留存时只写 sanitized summary。测试栈的口令（如 `mega2_test_password`、`smtp-test-password`、RustFS 测试凭据 `rustfs` / `rustfs_secret`）虽为公开测试值，记录时同样按脱敏处理。
12. **ER-12 并发边界与串行发布:** 并发只适用于**实现与 review 阶段**：只有 `Implementation write set` 不相交（G-10）的卡可以并发推进。**发布动作一律串行，且由单一发布者执行**：
    - 计划必须在「发布分组与并发窗口」声明发布者（哪个 Agent/人负责 C 组的 bump、构建、提交、推送，以及推送后跟踪 D 组远端证据）。同一时刻只允许一个卡处于「已 bump 未完成推送」状态。
    - 进入发布前重新读取 `Cargo.toml` 权威版本（ER-08 的 parity 预检），按顺序做完整套发布动作后才轮到下一张卡。
    - **禁止多 Agent 并发发布。** 本仓库当前**没有**仓库级发布锁：`libra push origin main` 推送的是本地 `main` 的整个 ref tip，无法只发布一条协调记录，也无法在 push 之外提供 CAS 仲裁；靠纯文档约定实现的 lease 无法验证，属于未经实现验证的协议。若某计划确实需要并发发布，必须先用独立 ADR + 独立计划落地一个仓库级发布锁（含原子认领、fence 校验、超时回收、崩溃恢复与测试），并在本计划以 `DEFER-*` 登记；在该机制落地并通过验收之前，一律按本条串行执行。
    - 并发实现期间仍受 I–R 约束（G-10）：发布者持有发布窗口时，其它卡不得修改 `Release write set` 内的文件。
    - 多 Agent 规模化并行实现、预审与按 Wave 批次合并重型实机验证的执行规程，见「发布分组与并发窗口」下的「多 Agent 并行开发与预审编排协议」；无论并行度如何，主工作区合入、提交与发布动作仍由单一发布者严格串行执行。
13. **ER-13 测试不得残留共享状态:** 新增或修改测试用例时，用例创建的共享副作用必须在用例结束前清理，尤其是不走 `test_db_connection`（每用例独立 schema）而直接写入共享测试 Postgres **`public` schema**（或共享 Redis、共享对象存储桶、固定路径目录）的建表 / 播种 / 迁移操作。
    - 背景：测试连接的 `search_path` 含 `public`（`src/jupiter/tests.rs::database_url_with_search_path`），任何留在 `public` 的表都会被其它用例的未限定名查询（如 `to_regclass`）命中，造成后续运行大面积 fixture 断言失败（2026-09-21 实测：`public` 残留 84 张旧表导致 14 个无关用例失败）。
    - 要求：用例结束（含 panic 路径，尽量用 guard / Drop / 作用域清理）删除自己创建的表、schema、数据库、桶与目录；必须在 `public` 建表的，表名带用例唯一前缀并在结尾 `DROP TABLE IF EXISTS ... CASCADE`。
    - 评审门：review 测试 diff 时把「共享副作用是否有对应清理」列为必查项；发现存量用例泄漏共享状态，按独立卡修复，不得在新卡中沿袭。

## 实施顺序

依赖边格式：`A -> B` 表示 A 必须先于 B。依赖图必须无环，且每条边都指向具体任务卡而不是整个 Phase（G-06）；任务卡拆分后本节必须同步更新。

- `<TASK-01> -> <TASK-02>`
- `<TASK-01> -> <TASK-03>`
- `<TASK-02> -> <TASK-04>`
- `<TASK-03> -> <TASK-04>`

### 并行优先排程（强制）

1. 先画依赖图（DAG），再排卡。仅为实际消费的产物、无法消除的写集冲突或必需的安全与验收门加边。优先用小卡冻结公共契约，按可独立验收和恢复的行为拆卡，相关测试与必需文档随卡交付。重叠文件交给唯一集成卡或只在冲突卡间加最短顺序边。G-10 允许时，指定一人独占共享记账文件。
2. 协调者为每张就绪卡分配独立执行者，跨 Phase 和 Wave 尽量并行。前置条件满足、写集互斥且有可用槽位即启动，不按编号排队或等待整批完成。优先推进关键路径和能解锁更多下游的卡。每次交接、解阻、失败或释放资源时重算就绪集，在 CPU、内存、环境和评审容量内滚动补满实现槽位。合入、提交与发布仍按 ER-12 串行执行。
3. 交接时复核基线、写集、改动和验收证据。并行派卡不扩大数据外发、推送或发布权限。逐卡填写并行表，与 `Dependencies` 和 G-10 写集一致。全串行也须逐项说明原因。

**首批可派卡** `<ID 列表>` · **关键路径** `<ID 链>` · **峰值并行数** `<互不冲突的卡数及 ID，资源预算内可同时执行的卡数及限制>`

| 卡 ID | 前置产物或门与就绪条件 | 可并行卡 | 不可并行原因 | 负责人及隔离写集 | 交接产物与接收方 |
|---|---|---|---|---|---|
| `<ID>` | `<ID / DEP-* 及可核验条件，或无>` | `<ID 列表>` | `<冲突路径、产物或门，或无>` | `<Agent / 人、沙箱与路径>` | `<快照、验证证据、下游 ID / 集成人>` |

### 依赖登记表

本计划外的一切依赖关系（其它日期计划、外部服务、人工审批、上游 revision），以及本计划向外移交的范围，都必须在此登记后才能被任务卡引用（G-06）。计划内任务之间的依赖直接写任务 ID，不进本表。

`direction` 区分方向：`incoming` = 本计划等待外部产物；`outgoing` = 本计划把范围移交给别的计划（此时 Owner 是接收方，「超时与失败策略」写接收方未接手时的回落处理）。

| ID | direction | 类型 | 对象 | Owner | 产物与可用性判据 | 证据 | 超时与失败策略 |
|---|---|---|---|---|---|---|---|
| DEP-01 | `<incoming / outgoing>` | `<跨计划 / 外部服务 / 审批 / 上游 revision>` | `<plan-YYYYMMDD[-<words>]#TASK-ID、plan-long#PT-NN 或外部对象>` | `<负责人/系统/接收方计划>` | `<交付什么、如何判定可用>` | `<file:line / commit / URL + 核对日期>` | `<等待上限、超时后降级或回落路径>` |

### 发布分组与并发窗口

默认每张卡独立发布（G-07）。G-08 的不可分割家族、G-12 的具名用户指令计划级单次发布或 G-13 的受限修复聚合，都须在本表预登记并由成员任务卡的 `Release boundary` 引用；G-12 登记须逐字记录用户指令、整份计划成员范围、唯一末尾 patch 发布点、不推送窗口、失败恢复与最终树 C/D 覆盖，G-13 登记须满足其 2–3 个独立代码缺陷、真实阻断日志/来源树、唯一发布点与失效退出要求。不得把临时开工笔记当批准。

| ID | 成员 | 唯一发布点 | 窗口规则 | 失败回滚顺序 | 理由 |
|---|---|---|---|---|---|
| REL-01 | `<G-08 成员 / G-12 整份计划范围 / G-13 的 2–3 个 implementation 子卡及另列的 no-release 承载卡>` | `<唯一 release TASK-ID>` | `<子卡只本地提交，不 bump、不推送 branch/tag、不创建 Release；窗口期禁止插入其它发布切片。采用 G-12 megaui 成员推送变体时改写为：成员逐卡推送 megaui main，不 bump、不推送 tag、不创建 Release>` | `<push 前按依赖逆序撤回；push 后依 ER-10 前滚>` | `<G-08 不可分割理由 / G-12 用户原话与日期 / G-13 各缺陷真实阻断与来源树、准入及失效退出>` |

**并发声明:** `<引用并行表，说明共享记账文件归属及串行限制>`（G-10）

**发布者:** `<负责 C 组 bump/构建/提交/推送，并跟踪 D 组远端证据的唯一 Agent/人>`（ER-12：发布一律串行，禁止多 Agent 并发发布）

**发布窗口顺序:** `<按依赖与 REL-* 分组列出发布顺序；同一时刻只允许一张卡处于「已 bump 未完成推送」状态>`

并发执行时另需满足：实现写集不相交（G-10）。

#### 多 Agent 并行开发与预审编排协议

多卡并行计划可按以下五项规程组织 Agent 舰队与预审流水线，作为 `ER-05` / `ER-12` / `G-10` 的操作细则（不削弱本仓既有 A/B/C/D 门与最终全量收口门）：

1. **角色分层与同 Session Agent 优先调度（Rex-First）：**
   - **主控协调者 / 单一发布者：** 独占主工作区（及主分支发布 worktree）的串行合入、精确签名提交、索引更新与发布窗口权；负责批拆任务、独立复验与产物落盘，禁止并行 Agent 直接写主工作区或互相覆盖。
   - **并行实现与修复舰队（Fleet Agents）：** 优先调度同 Session 的外部 Agent 槽位（例如 Pi / Grok / Hermes / OpenCode 等）承担多卡并行实现、预加固与预审意见修复；外部槽位不足或不可用时，协调者可同时启动多个内建子 Agent（subagent）补足空缺。
   - **独立并行双预审槽位（Dual Pre-Review Slots）：** 每张卡合入主分支前，由相互独立、不同模型/工具的双方审查者（如多路并发的 Codex + Claude 槽位）对同一隔离评审载荷并发执行预审；同时至少保留 1 路独立串行槽位（如 `Slot 0`）专用于主分支合入后的终审与实机 `ER-05`，避免与大批量并行预审相互阻塞。
2. **隔离沙箱、写集互斥与独立复验落盘：**
   - 所有并行实现、修复与双预审必须在**仓库外隔离沙箱**（如 `/tmp/<plan>-orch/` 下按批次隔离的工作目录）中基于不可变基线快照执行，严禁多个并行 Agent 共享同一可写目录或直接改动主工作区。
   - `Implementation write set` 互不相交（G-10）的 Wave 或卡片组可跨 Agent 并行推进；同一 Wave 内存在依赖边或写集重叠的卡片序列，由单个 Agent 在独立沙箱内以顺序流水线（stage chain）依次产出每卡独立快照。
   - 并行 Agent 只交付沙箱产物与结构化完成哨兵（评审/执行报告 `.md` + `.done`），**不得直接执行主分支提交**；必须由主控协调者独立复验（构建/生成一致性、静态检查、`bash -n`/语法与零静默跳过 AST 守卫、严格写集边界、零临时/字节码残留及隔离全量单测）全部通过后，再双份安装至标准预加固与批次目录供预审或串行合入。
3. **预审轮次上限与 `P0 == 0` 强制延期底线：**
   - 普通任务卡的并行双预审默认收敛上限为 **10 轮**（计划或用户另有明确授权的少数高风险卡可单独配置更高上限）。
   - **`P0 == 0` 硬底线（`P0-EXTENSION`）：** 当达到第 10 轮及之后任一轮时，若任一审查者仍报告 **`P0 > 0`**（或缺失可解析的 `P0` 计数，按 fail-closed 视为未清零），预审**必须自动延期继续**，直至双方均确认 **`P0 == 0`**。
   - **达限收口条件：** 一旦在 `≥ 第 10 轮` 确认 **`P0 == 0`**，完成该轮剩余 P1/P2 修复并通过主控独立全量单测、静态/构建门与写集复核后，即可直接定稿收敛（记为 `R10-Final` / `R<N>-Final`）并进入串行合入队列；若在第 10 轮前已提前取得双方明确 `PASS`（`P0=0`、`P1=0`），则立即提前收敛。
4. **单卡原子提交 + 按 Wave 批次实机验证与终审：**
   - **单卡原子提交：** 合入主分支时每张卡仍必须独立通过自身适用的静态门、构建/语法检查、严格写集守卫与隔离全量单元测试（`ER-04` A/B 门），并以单卡粒度的精确签名提交进入主分支历史（`ER-07` / `GC-12`），保留清晰的单卡可回滚切片。
   - **按 Wave 批次合并重型实机验证与终审：** 耗时较长的重型实机部署、容器/Compose 端到端冒烟（如 `--self-test` / 真实栈联调）以及合入后终审 `ER-05`，可在计划预划定的 **Wave 批次末端节点（Wave Tip）** 对该 Wave 全部已合入卡片的组合最终树统一执行一次完整实机验证与终审。失败或基线失效时暂停受影响卡及其全部直接和间接下游，冻结依赖该结果的合入与发布，直至在该 Wave 内修复并复验通过。独立卡继续隔离开发和预审。计划收口全量门与远端 D 组门仍须执行。
5. **编排卫生、活性核验与本地提交红线：**
   - 隔离测试与验证使用独立 `0700` 权限临时 `HOME`/`TMPDIR`、禁用字节码/缓存污染（如 `PYTHONDONTWRITEBYTECODE=1`）、开启严格警告与零静默跳过；提交前确认工作区与产物目录零残留。
   - 向外部终端/会话 Agent 派发任务后必须现场核验活性（确认进程已进入运行态、未退回空 shell 且未停留在登录/确认提示页），避免盲目轮询，优先采用事件唤醒或固定周期巡检汇报各路与整体完成进度。
   - 除非进入已授权的正式发布窗口，并行开发与预审编排阶段**只执行精确本地签名提交，严禁自动 `push`、打 `tag` 或触发外部发布**。

### Phase 0: <基线冻结和消歧>

**目标:** `<本阶段目标>`

**进入条件:**

- `<前置条件>`

**退出条件:**

- `<阶段完成判据>`

### Phase 1: <实现第一个可发布切片>

**目标:** `<本阶段目标>`

**进入条件:**

- `<前置条件>`

**退出条件:**

- `<阶段完成判据>`

## 任务卡

任务 ID 使用稳定前缀，例如 `IT-01`、`A0-01`、`DR-01`、`P0-03`。编号被引用后不重排；拆分出的新卡在所属 Phase 末尾追加新编号，因此**编号顺序 ≠ 执行顺序**，执行以「实施顺序」的依赖边和各卡 `Dependencies` 为准。废弃的编号保留并标记替代关系。

### 任务卡粒度规则（强制）

粒度是任务卡质量的第一判据：卡过大则无法 review、无法回滚、无法交给单个 Agent 完成；卡过碎则实现、测试与文档脱节，且每片都要付一次发布成本。新增或修改任务卡时必须逐条满足下列 `G-*` 规则。任一条不满足即为「粒度不合格」，必须在开工前拆分或合并，并同步实施顺序、依赖登记表、发布分组、追溯表、测试矩阵、里程碑、风险表的任务归属和修订历史。

- **G-01 单一行为轴与恢复模式（上限）:** 一张卡只承担一个**可独立恢复**的行为轴——该卡失败或需要撤回时，存在**单一已声明的恢复动作**，执行后系统停在一个自洽状态，不留半吊子中间态。这里的「恢复」不等于「一次 revert」：不可逆变更同样合格，只要恢复路径是单一且已写明的。禁止把「schema 变更 + 存储层接入 + API 暴露」「删 A + 删 B + 删 C」「新增能力 + 顺带重构既有实现」压进同一张卡。快速判据：`Description` 中出现两个以上并列的「并且 / 同时 / 顺带 / 以及」，先按「推荐拆分维度」拆。恢复形式必须在 `Rollback mode` 字段声明为四种模式之一：
  - `revert`：纯本地代码/文档变更，一次 revert 即完整撤销（默认）。
  - `forward-only`：已产生不可逆数据或迁移（Postgres schema、对象存储、vault secret），只能前滚修复；必须写出数据不变量、恢复验证命令和用户影响，**不得**为了凑「可 revert」而设计不安全的 down migration。注意本仓有相当一部分既有迁移的 `down` 是空实现（开工时以实际迁移文件为准），且运行期没有任何 `migrate down` 入口——`src/jupiter/migration/runner.rs` 只暴露 `Migrator::up` 与破坏性的 `Migrator::refresh`。因此涉及既有迁移的卡默认按 `forward-only` 处理，除非本卡自己实现并验证了真实的 `down`。
  - `compensating`：对外部服务已有副作用（远端写入、邮件发送、外部对象删除），撤销靠补偿动作；必须写出补偿命令与幂等键。
  - `immutable-release`：已推送的提交不可撤回，只能前滚新版本；必须写出降级指引与兼容窗口。
- **G-02 完整可交付（下限）:** 一张卡必须是一个自洽的可验收增量。同一行为轴的实现、测试、文档与索引同步是**同一张卡**的验收内容，禁止拆成「实现卡 / 补测试卡 / 补文档卡」。只有当被拆出的部分本身就是独立可恢复的行为轴（G-01 意义上：有单一已声明的恢复动作——独立迁移、独立 deprecation 收口、独立性能门、独立 API 切面、跨计划移交）时才允许单独成卡。
- **G-03 条目上限与计数口径:** 上限按 `Task type` 取值，计数按**独立判据**而非行数。ER-04 的强制门（fmt / clippy / 全量测试 / 表面门）和 ER-06 由本卡公开行为变更触发的同卡必需文档同步门**不计入**本条计数；每个受影响文件仍须在 `Docs and compatibility impact` 与 `Implementation write set` 逐文件列明并逐文件验收，独立文档任务与本卡特有的文档语义判据仍计数。`Verification` 只登记本卡特有的判据：

  | Task type | AC 上限 | Verification 上限 |
  |---|---|---|
  | `implementation` / `migration` / `removal` | 8 | 8 |
  | `spike` | 8 | 8 |
  | `docs` / `audit` / `handoff` | 20 | 20 |
  | `release` | 12 | 12（只计聚合守卫、release note、兼容证据等本卡特有项） |

  计数细则：
  - AC 按「独立 pass/fail 谓词」计。一条 checklist 内用「且 / 并且 / 以及 / 同时」连接的多个可分别失败的断言按多条计；嵌套子列表逐项计；表格行逐行计。
  - Verification 按「独立验证门」计。判据是「是否构成一次独立的通过/失败判定」：环境准备前缀（`source .env.test`、`MEGA_*=…` 赋值、`docker compose … up -d --wait`、`export`）与其后的命令合计为**一门**；一条命令中的多个 `--test` target 分别计；`&&` 串联两个都会独立判定的验收命令按两门计；手工证据按项计。
  - 未被已登记 `EX-*` 覆盖的超限视为多轴信号，必须拆卡，**不得**通过合并长句、塞进表格或改写成「等等」来规避；已按白名单登记豁免的卡如实写出分子与 `@EX-ID`。
  - 文档 / 审计 / 索引-only 卡的条目是清单项、不构成独立行为轴，故适用 20 条上限；这类卡仍受 G-01 约束，且必须在任务卡 `Deliverables` 字段登记产物范围（具体文件清单）——这是常规登记，不是例外，无需进 waiver 表。需要突破本表上限时，只能在 waiver 白名单登记 `EX-*`（具名审批），不得私自改写分母。
- **G-04 规模上限（可计数）:** `Estimated scope` 的开工态只允许 `S`、`M`，或已登记的 `L-exception:EX-<n>`。未登记的 `L` 与任何 `XL` 只能作为「必须再拆」的中间标注，计划成稿后不得存在。计数**只统计行为实现落点与生产文件**，不统计「随附同步集」：
  - **计入**：承载本卡行为变更的生产代码落点与文件（`src/**`、`config/**`、`scripts/**` 等）。
  - **不计入（随附同步集）**：本卡自己的测试文件、按 GC-05/ER-06 强制同步的文档集（`docs/**`、`README.md`、`config/config.toml` 注释）、以及 ER-08 的版本面（当前一处）。这些是每张卡的固定成本，不构成粒度信号；但仍要在写集字段中如实列出（文档/测试进 `Implementation write set`，版本面进 `Release write set`）。
  - **仓库根文件**（`Cargo.toml`、`rustfmt.toml`、`docker/docker-compose.test.yml` 等）按「单个文件」计，不各占一个落点；若某张卡的行为变更**就发生在**根文件本身（例如改 `docker/docker-compose.test.yml` 的服务拓扑），则该文件计为一个落点。
  - `S`：≤ 2 个行为落点、≤ 3 个生产文件，无 schema / 协议 / 公开接口变更。
  - `M`：≤ 4 个行为落点、≤ 12 个生产文件，最多一处公开行为或接口变化，仍是单一行为轴。
  - 超出 `M` 的计数即为 L：默认必须拆分。确实不可拆的机械变更（全仓重命名、批量删除、格式化、编译或类型系统强制的枚举或接口同型接线、跨文件同型 API 机械替换）可在「字段全局默认与例外」的 waiver 白名单中登记 `EX-*`（需具名审批人与 review 轮次），写明为何不可拆、如何 review、如何恢复；此时该卡 `Estimated scope` 写 `L-exception:EX-<n>`，这是全文唯一允许出现 `L` 字样的形式，`XL` 永不允许。
  - 把 `src/`、`tests/`、`docs/` 或仓库根算作「一个落点」是规避行为，按「粒度反模式速查」的「落点注水」处理。
- **G-05 Agent 可独立执行:** 一张卡必须能在不阅读其它卡正文的前提下被执行：`Current evidence` 给出可核对的 `file:line` 锚点，`Acceptance criteria` 自洽可判定，`Verification` 是可直接复制执行的确切命令，`Dependencies` 只引用「依赖登记表」中的 `DEP-*` / 任务 ID。禁止「见上文」「同上一卡」式跨卡隐式约定；确属跨卡共享的约定要提升为全局工程约束或 ADR。
- **G-06 依赖闭合且无环:** 依赖必须有向无环。本计划内依赖直接引用任务 ID；跨计划与外部前置必须先在「依赖登记表」登记为 `DEP-*` 再引用，不得在卡内自由描述。互相等待、循环依赖、以及「等某个 Phase 整体完成」都是拆分错误——把依赖收敛到具体前置卡。「实施顺序」的依赖边与各卡 `Dependencies` 必须一致；不一致时以「实施顺序」为准并当场修正卡片。
- **G-07 发布切片对齐（按任务类型）:** 默认「一张卡 = 一个发布切片」（独立 review + ER-04 门 + 版本 + 提交 + 推送）。适用范围按 `Task type`（G-11）区分：`implementation` / `migration` / `removal` 默认走完整发布切片；`docs` / `audit` / `spike` / `handoff` 卡不 bump 版本，`Release boundary` 写 `no-release` 并说明其产物随哪次提交进入仓库；承担版本发布的 `release` 卡本身就是发布点。ER-08 允许的终态仅证据收口 `release` 卡只提交已有发布的 D 证据与文档，不承担版本发布点职责。多卡共用发布点只可按 G-08（不可分割家族）、G-12（具名用户指令的整份计划单次发布）或 G-13（受限修复聚合）事先登记 `REL-*`：成员、唯一发布点、窗口期禁止插入的内容、失败时的逆序回滚顺序。必须先在计划登记并通过 review 才可开工；若需修改规范性条款则先修订模板并 bump 模板版本，**不得**在开工时凭笔记临时合并。
- **G-08 家族卡（不可分割变更路径）:** 当一次公开 surface 删除、或 schema 与 reader 必须同时上线这类变更确实无法切成可独立发布的切片时，用「家族卡」表达：拆成多张各自 review、各自通过全部适用 ER-04 门、各自本地提交的子卡，共用一个唯一发布点卡；**该发布点卡的 `Task type` 必须是 `release`**（不引入新行为，只做版本、构建、聚合守卫与发布证据），以保证它在 ER-04 的 B 组中唯一命中 `release` 行。家族内子卡仍受除 G-07 外的全部 `G-*` 约束；子卡 `Release boundary` 写 `family child`，发布点卡写 `family release point`，家族边界与「不推送窗口」写进 `REL-*` 登记。
- **G-09 拆分协议:** 拆分已被引用的卡时，原编号保留给主轴，新子卡在所属 Phase 末尾追加新编号，不重排既有编号。原卡必须写明「拆出 `<ID>`、`<ID>`」，新卡写明「自 `<ID>` 拆出」，并同步实施顺序、依赖登记表、「发布分组与并发窗口」、追溯表、测试矩阵、里程碑、风险表，以及「修订历史」中的一行（时间、原因、原卡、新卡、受影响引用；时间格式为 `YYYY-MM-DD HH:MM:SS UTC`）。
- **G-10 写集与并发:** 写集分三类，每张卡必须声明前两类（第三类由 ER-12 统一定义，卡内不重复）：
  - **`Implementation write set`（I）**：承载本卡行为的代码、测试、文档文件。
  - **`Release write set`（R）**：实际版本发布时为 ER-08 的版本面（当前**一处**：`Cargo.toml` 的 `version`，2026-08-27 核对）+ `Cargo.lock`。`family child`、G-12 的 `plan release child`、G-13 的 `repair aggregate child` 与 `no-release` 卡写 `N/A`（它们不 bump，也不触发发布面推送——没有版本 tag、GitHub Release 或 Docker 版本发布；独立的 `no-release` 卡仍可把自己的提交推送到 `main`，其验收归属见 ER-04「C 组覆盖与执行归属」的 (b)；处于 G-08 / G-12 / G-13 不推送窗口内的卡则受该窗口约束）；符合 ER-08 的终态仅证据收口 `release` 卡也写 `N/A`（它仍自行执行 C 的适用步骤并推送证据/文档，不修改版本面）。
  - **共享记账文件**：推进任务卡时必须更新的计划文件、`plan-status.md`，以及索引行变化时的 `README.md`。计划必须二选一并写明：① 由各卡在自己的提交中更新，此时它们列入每张卡的 `Implementation write set`，这些卡因写集相交而**必须串行**（补顺序边）；② 把这些路径独占地交给一位具名的集成负责人，各卡的写集不再包含它们，由负责人在每张卡推进时以单独的提交登记该卡的状态与证据。计划文件位于 megaui 时只能选 ①：megaui `AGENTS.md`「计划维护」要求各卡在本卡的精确提交中更新计划的状态字段（发布之后才能确定的状态，按 G-12 megaui 成员推送变体的记录链登记）。
  - **协调写集（C）**：计划级的发布顺序与窗口记录（「发布分组与并发窗口」的发布者、发布顺序、`REL-*` 登记）。由 ER-12 的单一发布者串行维护，**不计入**任何卡的 I 或 R，也不参与并发判定。

  冲突规则：
  - **I–I 相交** → **禁止并发，无豁免通道**（G-10 不在 waiver 白名单内）：只有两个合法出路——补一条顺序依赖边，或把相交部分合并到唯一集成卡。
  - **I–R 相交**（某卡把 `Cargo.toml`、`Cargo.lock` 等当行为落点，而它同时属于别的卡的 R）→ 在**已声明的串行发布窗口**内（ER-12），该窗口对 R 内文件是写锁：其它卡不得在此期间修改这些文件，必须等窗口结束或补顺序边。
  - **R–R 相交** → 由 ER-12 的串行发布窗口顺序化，不构成并发禁止条件。
  - `Files likely touched` 是估计值，并发判定以 `Implementation write set` 为准。
- **G-11 任务类型:** 每张卡必须声明 `Task type`，不同类型适用不同粒度口径：
  - `implementation`：默认类型，全部 `G-*` 条款全量适用。
  - `migration`：数据/schema 迁移，`Rollback mode` 通常为 `forward-only`，必须有 up/down 或前滚验证与故障注入用例，并在 `src/jupiter/migration/mod.rs` 的 `migrations()` 列表登记顺序。
  - `removal`：公开 surface 删除，通常进入家族卡（G-08），必须先有 deprecation 窗口证据。
  - `spike`：探索/验证，**不得**改动生产代码。必须写出待回答的问题、时间箱、产物（结论 + ADR 或缺口登记）、go/no-go 退出标准与后续承接卡；不适用 G-04 的文件计数，`Estimated scope` 按时间箱判定：`S` ≤ 0.5 人日、`M` ≤ 2 人日，超出即拆成多个问题或直接转 ADR / `implementation` 卡。
  - `audit` / `docs`：只读核对或文档收敛，按 G-03 的文档-only 口径执行。规模上限按**产物文件数或人日**判定（不适用 G-04 的生产文件计数）：`S` ≤ 5 个产物文件或 ≤ 0.5 人日；`M` ≤ 15 个产物文件或 ≤ 2 人日；超出即拆卡。随代码卡强制同步的文档仍按 G-04 的随附同步集处理，不计入这里。
  - `release`：通常为发布点卡（含 G-08 家族、G-12 计划级与 G-13 修复聚合发布点），不引入新行为，只做版本、构建、聚合守卫与发布证据；仅符合 ER-08 的计划终态证据收口卡可不新增版本，只核对既有发布的 D 证据并提交文档。
  - `handoff`：跨计划移交，默认 `no-release`。**移入**（本计划承接他人）在「依赖登记表」登记 `direction: incoming`；**移出**（本计划把范围交给别的计划或 `plan-long.md` 的 PT 项）登记 `direction: outgoing`，并写明接收方、移交日期、本计划不再重做的部分，以及接收方未接手时的回落处理。

- **G-12 具名用户指令的计划级单次 patch 发布:** 仅当用户明确指定**本计划**在全部卡之后只递增并发布一个 patch 版本，才可启用；默认 G-07 与 G-08 对其它计划不变。继续成员工作或任何发布动作前，先在「发布分组与并发窗口」登记一个 `REL-*`，写明用户原话与日期、全部代码成员和 no-release 承载卡、唯一末尾 `Task type=release` 发布点、完整不推送窗口、回滚/前滚顺序及最终树 C/D 证据归属，并通过计划 review；依赖 DAG 须将发布点置于全部预发布成员之后，新增或拆分卡须先更新本组与 G-09 的全局引用；唯一 Docker D 之后的终态仅证据收口卡在本组之外，按 ER-04/ER-08 只作无版本的证据提交与 branch 推送；若指令发生在部分本地工作之后，修订历史还须记录切换点，逐项重核已有编辑的 A/B、review、精确本地提交和未发布状态，不追认未执行的门。全部 `implementation` / `migration` / `removal` 成员的 `Release boundary=plan release child of REL-<n>`、`Version increment=N/A`、`Release write set=N/A`、`C/D coverage from=<唯一发布点 ID>`；预发布的 docs/audit/spike/handoff 仍为 `no-release`，具名继承末尾版本发布点，其受审产物也须精确本地提交并进入最终被测树；只在 Docker D 后才产生的纯证据 docs/audit 卡可留在组外，具名继承后置终态仅证据收口卡的 C/D，不得追认为预发布被测树或引入新产品行为。成员逐卡完成独立 A/B、ER-05 `PASS` 和精确**本地**提交；依赖后继可使用已 `locally-accepted` 且受审的本地产物，不能把未发布伪称为远端可用。直到唯一末尾点前，**不得**修改版本面、推送本计划代码分支、创建或推送版本 tag、创建 GitHub Release、触发 Docker 版本发布，也不得插入其它发布切片；真实私有验收仓库的临时测试推送依本卡清理契约处理，不等同版本发布。末尾发布点在**所有成员** A/B、review 与本地提交齐备、兼容审计确认 patch 足够后，独占执行一次 patch bump、ER-04 完整 C（bump 后最终树三门与构建、精确提交及 branch/tag 推送、人工 GitHub Release）和适用 D；其三门的被测树必须包含全部成员最终变更。**唯一末尾版本 tag 的 Docker D 必须实际成功，不适用 EX-* 的 D 延期；**此前成员最多 `locally-accepted` 或 `remote-pending`，**不得** `done/complete`。D 成功后逐卡核验继承覆盖并收口。若任一卡实际需要 minor/major、依赖必须提前远端发布，或最终树 C/D 失败，则阻断本组，先按 ER-03/ER-10 修计划或前滚，绝不凭本条跳过测试、review、兼容或远端门。

  - **megaui 成员推送变体（具名，v2.6）：** 计划文件位于 megaui、成员卡只修改 megaui 的计划可以采用本变体，前提是用户对该计划的指示同时写明成员逐卡推送；采用本变体的 `REL-*` 逐字登记这条指示。megaui 没有版本面文件，其 `main` 推送不产生版本 tag、GitHub Release 或版本镜像，所以本变体只把本条的「不推送窗口」换成「megaui 推送窗口」，本条其余规定不变。成员（含随组的 `no-release` 卡）在取得 A/B 与 ER-05 `PASS` 之后，按 megaui `AGENTS.md`「提交流程」逐卡提交并推送 megaui `main`；不改版本面、不打 tag、不创建 Release、不触发版本镜像发布。成员的本地检查、推送前后的检查与 CI 结果的判定，由该计划自己的门定义给出，本模板不作规定。`C/D coverage from`：代码成员写 `<唯一发布点 ID>`，随组的 `no-release` 卡写 `self + <唯一发布点 ID>`。**记录链：** 一次推送的结果（远端 tip 的确认与 CI 运行）在推送之后才有，写不进它自己的提交——成员的推送结果由下一个成员的提交补记，最后一个成员的由唯一发布点在 megaui 的提交补记，发布点的发布结果，以及成员与发布点在发布之后才能确定的状态，由组外的终态仅证据收口卡补记，采用本变体的计划因此必须设这张收口卡；收口卡自己那次推送的结果按「使用规则」的终止链末端提交例外登记。唯一发布点按现有的发布规则执行，本变体不另行规定：mega2 `AGENTS.md`「双仓同版本发布」与本模板 ER-04 的 C 步骤；mega2 只在这里修改版本面。本条关于「三门的被测树包含全部成员最终变更」的要求，对 megaui 成员改为由该计划在 megaui 一侧自行定义并执行最终验收。

- **G-13 未发布质量门缺陷的受限修复聚合:** 仅用于同一未发布修复 frontier 中 **2–3 个**已实际阻断严格仓库质量门的独立**代码缺陷**，每项仍为单一行为轴的 `implementation` 卡。逐项保存真实脱敏失败日志及可追溯的 source cohort/commit；后一个缺陷可在已包含前项修复的未发布树上暴露，不得伪称所有缺陷在同一字节树上都失败。本条不把独立缺陷改称 G-08 家族，不替代 G-12 的具名用户指令，也不允许新功能、schema 或公开 surface/兼容变更加入；这些仍走 G-07/G-08 或适用的 G-12。
  - **准入与登记：** 允许以 `pending` 登记待诊断缺陷，但该状态不代表根因、修复或发布资格。继续成员实施前，在 `REL-*` 逐项登记 2–3 个代码成员、共同未发布基线、各失败来源树与未发布证据、唯一 `Task type=release` 发布点、单一发布者、完整不推送窗口、push 前按依赖逆序恢复/push 后前滚、最终树 C/D 归属及失效退出；DAG 令发布点后于所有预发布承载卡。真实且相互隔离的 Claude、Codex 计划 review 均须明确 `PASS` 本组的 G-13 适用性；已有本地改动须记录切换点并逐项重核，未执行的门不得追认。
  - **子卡契约：** `Release boundary=repair aggregate child of REL-<n>`、`Version increment=N/A`、`Release write set=N/A`、`C/D coverage from=<唯一发布点 ID>`。每项根因与代码修复必须实际明确，各自通过 A/B、fmt/clippy、真实 ER-05 `PASS` 后作按 ER-07 完成签名校验与 sign-off 的精确本地提交；最终 C/D 取得前不得 `done/complete`。不削弱 G-01–G-06、G-09–G-11 或其它适用规则。no-release docs/audit 可具名继承该点，但须独立验收、review、本地提交并进入最终被测树，且不计入 2–3 个代码子卡数量。
  - **唯一发布：** 唯一点写 `Release boundary=repair aggregate release point of REL-<n>`，`Task type=release`、`Version increment=patch`、R 为实际版本面 + `Cargo.lock`，自身不引入新产品行为。所有成员上项证据齐备且该点取得 ER-05 `PASS` 后，单一发布者严格执行 ER-04 C 的① parity → ②实际 patch bump + 工具链 lock 刷新 → ③最终树三门 → ④双 build → ⑤按 ER-07 签名校验/sign-off 的精确提交 → ⑥ main push → ⑦匹配标注 tag → ⑧人工 GitHub Release，随后取得实际适用 D；唯一 tag 的 Docker D 必须实际成功，不适用 D 延期。此前不得任何 branch/tag push、Release 或插入其它发布切片；不得用仅证据收口卡代替版本发布点。
  - **失效退出：** 任一项仍原因未知、仅未复现，或只有环境负载而无代码缺陷时，不得记为已完成修复或进入聚合发布；按 ER-03 重评分组并重新计划 review，或回到 G-07 独立流程。成员范围/来源树失去准入、超过 3 个代码缺陷、兼容或依赖要求超出本条、最终树 C/D 失败，同样阻断本组并按 ER-03/ER-10 修计划；未推送时按登记逆序恢复，已推送只前滚，不回退。ER-09 push 失败策略、ER-10 独立故障归属及原有重试预算、签名、禁止 force/未知 flags、ignore/soft-skip 与证据卫生边界均保持；G-13 不是 waiver，不为旧发布窗口或未执行检查补发授权。

#### 推荐拆分维度

超限卡按下列维度之一切开；切完每片仍须独立满足 G-01（单一行为轴 + 已声明的恢复模式）。

| 维度 | 切法 | 典型结果 |
|---|---|---|
| 数据 / 状态轴 | entity + migration → storage 写入与幂等 → 读取投影与恢复 | 3 张卡 |
| 协议轴 | 协议版本与协商 → 容量 / 背压与性能门 → 消费端接入 | 3 张卡 |
| 表面轴 | 后端 service/storage → 机器接口（HTTP JSON / OpenAPI / 错误映射） → CLI 或客户端接入 | 2–3 张卡 |
| 生命周期轴 | 新实现上线 → 默认切换 → deprecation shim → 物理删除 | 按发布窗口分卡 |
| 安全轴 | 身份与请求边界（Cedar / token） → 路径与对象归属 → 敏感信息 redaction | 每轴一卡 |
| 清理轴 | 公开 surface 删除（家族卡） → 内部模块退场 → 依赖摘除 | 家族卡 + 普通卡 |

#### 粒度反模式速查

| 反模式 | 症状 | 处理 |
|---|---|---|
| 巨型卡 | `Estimated scope` = L 且无 `L-exception`；AC 超过该 Task type 的上限且无 `@EX-ID`；Description 含多个并列目标 | 按「推荐拆分维度」拆分（G-01/G-03/G-04） |
| 碎片卡 | 「补测试」「补文档」「改个字段名」单独成卡 | 合并回所属行为轴（G-02） |
| 多轴伪装 | 把多条 AC 合成一条长句、塞进表格或写「等等」以压到 8 条以内 | 按独立谓词还原计数后重新判定（G-03） |
| 落点注水 | 把 `src/` 或仓库根算作「一个落点」以保住 S/M | 按目录级落点重新计数（G-04） |
| 隐式依赖 | Description 写「按 X 卡的约定」而 X 卡未交付该约定 | 写进本卡，或提升为全局约束 / ADR（G-05） |
| 幽灵验收 | `Verification` 只写 `cargo test --all`，或零命中守卫不区分 `rg` 退出码 `1` 与 `>1` | 指定 package/target 与 test fn；按「Verification 判定口径」的退出码模板重写（G-05） |
| 悬空依赖 | `Dependencies` 写「Phase N 完成」或自由描述外部前置 | 收敛到具体前置卡 ID / `DEP-*`（G-06） |
| 假回滚 | 已推送或已迁移数据的卡仍写「一次 revert 撤销」 | 按实际选 `forward-only` / `compensating` / `immutable-release`（G-01） |
| 并发冲撞 | 两张无依赖的卡实现写集相交 | 只有两条出路：补顺序边，或合并到唯一集成卡（G-10 不可豁免）。版本面争用不算并发冲突，由 ER-12 的串行发布窗口处理 |
| 顺手合并 | 多张卡凭开工笔记合成一次发布 | 只能预登记 G-08 不可分割家族、G-12 用户指令计划级单次发布或符合准入的 G-13 修复聚合；否则拆回独立切片（G-07/G-08/G-12/G-13） |

#### 字段全局默认与例外

计划在本节声明字段的全局默认值后，任务卡中**取默认值的字段可以整行省略**，或写 `Inherited`；只有偏离默认的字段才在卡内展开并在下表登记。`Task type`、`Lifecycle / Acceptance`、`Docs and compatibility impact`、`Rollback mode`、`Implementation write set`、`Version increment`、`C/D coverage from`、`Granularity` 摘要行是每卡必填，不可省略；`Release write set` 可写 `Inherited` 或 `N/A`；`Deliverables` 对 `docs` / `audit` / `spike` / `handoff` 卡必填。

- **Release boundary 默认:** `<每张卡独立发布切片 / 其它>`
- **Task type 默认:** `<implementation / 其它>`
- **Rollback mode 默认:** `<revert / 其它>`
- **Migration and rollback 默认:** `<N/A：无 schema 迁移 / 其它>`
- **Security and privacy 默认:** `<继承 GC-07、GC-11 / 其它>`
- **Performance budget 默认:** `<继承 GC-10 / 其它>`

**默认覆盖**（不是例外，只是取了非默认值，无需审批）：

| 任务 | 偏离的字段 | 取值与理由 |
|---|---|---|
| `<ID>` | `<Rollback mode>` | `<forward-only：既有迁移 down 为空实现，只能前滚 + 校验>` |
| `<ID>` | `<Performance budget>` | `<本卡给出具体的数据规模与断言，不继承 GC-10 的默认表述>` |

**规则 waiver（`EX-*`，需具名审批）**：可豁免的规则是**白名单**，只有下表五项；`G-01`、`G-02`、`G-05`、`G-06`、`G-07`、`G-08`、`G-09`、`G-10`、`G-11`、`G-12`、`G-13` **永不可豁免**（它们是可 review、可恢复、可并发的前提；G-12 与 G-13 是受限发布边界规则，不是 waiver）。

| 可豁免项 | 允许的理由范围 |
|---|---|
| G-03 条目上限 | 清单型产物（文档 / 审计 / 索引）确实需要超过本类上限，且已写明产物文件清单 |
| G-03 条目上限（**门族型验收**） | `implementation` 或 `migration` 卡的验收本质是**同一恢复轴上的机械门族 / fixture 清单**（schema、绑定、投影、逐字段校验等），逐门计数必然超过本类上限，而按门拆卡会违反 G-01 / G-02 并落入「碎片卡」反模式。准入条件（缺一不可）：① 每个门都是**可复制执行的具名命令**，失败即整卡不达标；② 门族清单在卡内「判据规范（非计数正文）」块逐条枚举；③ 分子如实写作 `n/上限@EX-ID`，不得以合并长句掩盖；④ 门族增减时同批更新 waiver 行与粒度审计表 |
| G-04 规模上限（`L-exception`） | 不可拆的机械变更：全仓重命名、批量删除、格式化、编译或类型系统强制的枚举或接口同型接线、跨文件同型 API 机械替换 |
| ER-07 签名要求 | 仓库策略层面的具名豁免（sign-off-only） |
| ER-04 D 组完成证据 | 远端 CI 配额耗尽或外部运行能力不可用；须由用户或维护者具名批准，发布者不得自批；逐卡标明适用的 workflow/job/ref，登记 `DEFER-*` 债务与重启条件。只延期 D，不豁免 A/B/C、本地三门、ER-05 review（适用独立复核的卡另审）、提交、tag 或人工 GitHub Release；远端后续失败按 ER-10 前滚处理。**不适用于 G-12/G-13 唯一版本 tag 的 Docker D**，该门须实际成功才可完成本组 |

| 例外 ID | 任务（或 `ALL/<作用域>`） | 豁免项 | 理由与补偿措施 | Approver | Review round | 证据 | 有效期 |
|---|---|---|---|---|---|---|---|
| EX-01 | `<ID>` | `<G-03 条目上限>` | `<文档-only 卡，产物范围 = docs/refactoring/<topic>.md；补偿 = 逐文件 checklist>` | `<具名审批人>` | `<R-n>` | `<file:line / review 结论>` | `<本计划内 / 至 YYYY-MM-DD>` |
| EX-02 | `<ID>` | `<G-04 规模上限>` | `<全仓重命名不可拆；review = 逐目录 diff 抽检 + 守卫用例；恢复 = revert 单提交>` | `<具名审批人>` | `<R-n>` | `<命令与守卫用例>` | `<本计划内>` |

#### 任务卡粒度审计表

计划成稿与每次规范性修订后填一次，逐卡汇总各卡 `Granularity` 行，便于机械核对与脚本校验。判定规则：任一列不达标即不得开工；`AC` / `VER` / `scope` 列超限时必须带 `@EX-ID` 或 `L-exception:EX-n`，且该 `EX-*` 必须同时满足：存在于 waiver 表、`任务` 列等于引用它的卡（或显式写 `ALL/<作用域>` 的计划级豁免）、`豁免项` 等于被超限的那条规则、理由落在白名单、且仍在有效期内。D 组延期也须在 waiver 表逐卡覆盖，并在各卡的 `C/D coverage from` 记录适用的 `EX-*`；不把 D 延期算作 G-03/G-04 的粒度例外。任一条不满足仍判为不达标。

| 任务 | type | axis | recovery | complete | self-contained | AC | VER | landing / prod-files | scope | deps | writeset | release | split-from | exception |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `<ID>` | `<Task type>` | `<行为轴>` | `<恢复动作>` | `<yes>` | `<yes>` | `<n/上限[@EX-ID]>` | `<n/上限[@EX-ID]>` | `<n>/<n>` | `<S/M/L-exception:EX-n>` | `<TASK-ID/DEP-ID/none>` | `<no-overlap/序列化于 ID>` | `<independent/REL-n family child/REL-n family point/REL-n plan child/REL-n plan point/REL-n repair child/REL-n repair point/no-release>` | `<ID/N/A>` | `<EX-ID[,EX-ID…]/N/A>` |

#### Verification 判定口径

- **零命中守卫必须区分「无命中」与「命令失败」。** `rg` 的退出码是 `0` = 有命中、`1` = 零命中、`>1` = 执行失败（非法正则、路径不存在、I/O 错误）。`! rg …` 和 `if rg …; then exit 1; fi` 都会把 `>1` 误判为通过，**不得**单独作为证据。裸 `rg …; rc=$?` 也不行——在 `set -e` 下零命中会让脚本在取 `$?` 前就退出。使用下列模板：

  ```bash
  if rg -n "<pattern>" <paths>; then
    echo "FAIL: forbidden pattern found"; exit 1
  else
    rc=$?
    if [ "$rc" -ne 1 ]; then echo "ERROR: rg failed with exit $rc"; exit "$rc"; fi
    echo "OK: zero hits"
  fi
  ```

- 「只允许 allowlist 命中」类守卫必须逐条比对固定 allowlist，并在任务记录中附命中 diff。
- 仅用于定位符号的 `rg` 必须注明「锚点定位用，非判据」。
- 本任务新增的 test fn / 场景过滤必须标 `(new)`，并确保其归属明确：lib（`mega2_core`）内的 `#[cfg(test)]` 用例写 `-p mega2 --lib '<mod::path::tests::fn>'`；集成用例写 `-p mega2 --test <target>`，新 target 直接在 `tests/<target>.rs` 建文件（cargo 自动发现），并同步测试矩阵与 `docs/refactoring/integration.md` 覆盖矩阵。
- `cargo test --all` 不能替代任务指定用例（ER-04）；反过来，指定用例也不能替代计划完成前的全量门（见「完成判据」）。
- 依赖真实服务的用例必须在 Verification 里写清前置：Postgres 缺失会让相关用例 **panic**（不是跳过），Mailpit 在 lib 单测（`--lib`）侧是优雅跳过、在 `tests/` 集成侧是硬断言。把「跳过」当成「通过」属于幽灵验收。

### Task <ID>: <任务标题>

**Task type:** `<implementation | migration | removal | spike | audit | docs | release | handoff>`（G-11）

**Lifecycle / Acceptance:** `<pending | in-progress | blocked | done>` / `<空 | locally-accepted | remote-pending | complete>`（ER-04；两者正交，`done` 以 `complete` 为前提）

**Description:** `<要做什么、为什么、现实影响。一句话点明本卡唯一的行为轴。>`

**Out of scope:** `<逐项列出本卡明确不做的内容，每项标注状态：「由 <ID> 承接」/「尚未排期，重启条件 …」/「永久非目标，理由 …」。不得为了填表制造虚假承接关系（ER-03）。>`

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `<当前实现或缺口>` | `<file:line / test / external repo@sha>` |

**Acceptance criteria:**

- [ ] `<用户可见或系统行为判据>`
- [ ] `<API/配置/schema/错误契约判据>`
- [ ] `<失败路径/边界条件判据>`
- [ ] `<兼容/迁移判据>`
- [ ] `<ER-06 同卡强制门：由本卡公开行为变更触发、列在 Docs and compatibility impact 中的随附文档同步均已交付，并在计划内逐文件登记路径、核对方式与结果；不计入 AC 上限。独立文档卡的主要产物不适用本行，按独立判据计数>`

**Verification:**

- [ ] `<exact command>`
- [ ] `<exact command>`
- [ ] `<manual/sanitized evidence, if required>`

**Dependencies:** `<无 / 本计划 Task ID + 本卡消费的具体产物（接口、文件、测试） / 「依赖登记表」中的 DEP-ID>`（G-06）

**Deliverables:** `<docs / audit / spike / handoff 卡必填：产物文件清单（G-03 的产物范围登记位置）。代码卡写 N/A 或 Inherited。>`

**Implementation write set:** `<承载本卡行为的代码/测试/文档文件或目录，含本卡 Deliverables 的全部产物；ER-06 命中的文档须逐文件列出；按 G-10 ① 由本卡在自己的提交中更新的共享记账文件（计划文件、状态索引、README.md 索引）也列在这里。并发判定只看这一项：与并发在跑的卡不得相交，相交时只能补顺序边或合并到唯一集成卡>`（G-10）

**Release write set:** `<Inherited（= Cargo.toml 的 version 一处 + Cargo.lock）/ N/A（family child / plan release child / repair aggregate child / no-release / ER-08 终态仅证据收口 release 卡）>`（不用于实现阶段并发分组；进入发布窗口后按 G-10 的 I–R / R–R 规则串行化）

**Files likely touched:** `<src/...>, <tests/...>, <config/...>, <docs/...>`（估计值；并发判定以 `Implementation write set` 为准）

**Docs and compatibility impact:** `<每卡必填：逐文件列出受影响的 docs/ 文档、README、config/config.toml 示例与错误契约文档；或 N/A + 基于当前源码/用户表面的理由>`（ER-06）

**Rollback mode:** `<revert | forward-only | compensating | immutable-release>`（G-01）

**Migration and rollback:** `<N/A 或 sea-orm migration up/down、前滚步骤、数据不变量、恢复验证命令、用户影响；若 down 为空实现必须显式说明>`

**Security and privacy:** `<N/A 或 Cedar 策略、secret、路径、redaction、输入校验约束>`

**Performance budget:** `<N/A 或数据规模、复杂度、wall-clock/benchmark 断言>`

**Estimated scope:** `<S / M / L-exception:EX-<n>（仅限已登记的不可拆机械变更）>`（G-04；`XL` 永不允许作为开工态）

**Version increment:** `<patch（默认）| minor | major | N/A（仅 ER-08 允许的卡，含 G-12 plan release child、G-13 repair aggregate child 与终态仅证据收口 release）>`（ER-08）

**Release boundary:** `<independent（默认；终态仅证据收口 release 卡也填此值）| family child of REL-<n>（k/n）| family release point of REL-<n> | plan release child of REL-<n> | plan release point of REL-<n> | repair aggregate child of REL-<n> | repair aggregate release point of REL-<n> | no-release（docs/audit/spike/handoff）>`（合并发布须先按 G-07/G-08/G-12/G-13 登记 `REL-*`）

**C/D coverage from:** `<self（自行执行 C 组；含自行推送且没有版本承载点的 no-release 卡）| <TASK-ID>（继承该发布点/收口点的 C 覆盖与其 D 组）| self + <TASK-ID>（自行推送的 no-release 卡：推送自担，版本门另由该承载点提供）>`（ER-04；`family child`、`plan release child`、`repair aggregate child` 与不自行推送的 `no-release` 卡必填具体 ID，不得留空）

**Granularity:** `type=<Task type>; axis=<本卡唯一的行为轴>; recovery=<失败/撤回时的单一恢复动作与恢复后的自洽状态>; complete=<yes：实现+测试+文档同步都在本卡内>; self-contained=<yes：不读其它卡正文即可执行>; AC=<n>/<上限>[@EX-ID]; VER=<n>/<上限>[@EX-ID]; landing=<n>; prod-files=<n>; scope=<S|M|L-exception:EX-n>; deps=<none|TASK-ID,…|DEP-ID,…>; writeset=<no-overlap|序列化于 TASK-ID>; release=<independent|REL-n family child|REL-n family point|REL-n plan child|REL-n plan point|REL-n repair child|REL-n repair point|no-release>; split-from=<TASK-ID|N/A>; exception=<EX-ID[,EX-ID…]|N/A>`

字段与规则的对应：`type`→G-11，`axis`/`recovery`→G-01，`complete`→G-02，`AC`/`VER`→G-03（分母按 G-03 的 Task type 上限表取值：代码卡与 spike 为 8，`release` 为 12，docs/audit/handoff 为 20；ER-04 的强制门与 ER-06 同卡必需文档同步门不计入）。**超限只有一种合规写法**：`AC=21/20@EX-01` —— 分子超过分母时必须紧跟豁免该列的 `EX-ID`，否则审计判为不达标；一张卡可同时需要多个豁免，`exception` 用逗号分隔并逐个说明所豁免的列。`landing`/`prod-files`/`scope`→G-04，`self-contained`→G-05，`deps`→G-06，`release`→G-07/G-08/G-12/G-13，`split-from`→G-09，`writeset`→G-10，`exception`→已登记的 `EX-*`。这一行是 `G-*` 的机器可核对摘要，ER-03 开工前逐字段核对；写不出来就说明卡还没拆干净。计划级汇总见「任务卡粒度审计表」。

## 测试矩阵

| 类别 | 必须覆盖 | Target / command |
|---|---|---|
| 单元 | `<纯逻辑、config parser、错误映射>` | `<cargo test -p mega2 --lib '<mod::tests>'>` |
| 集成（DB） | `<真实 Postgres + storage/migration 工作流>` | `<cargo test -p mega2 --lib '<mod::tests>'（test_db_connection + apply_migrations）>` |
| 集成（进程） | `<真实二进制黑盒、服务启动、配置解析>` | `<cargo test -p mega2 --test <target> -- --test-threads=1>` |
| CLI | `<子命令解析、三处注册、退出码、输出>` | `<cargo test -p mega2 --lib 'cli::tests'>` |
| HTTP API | `<路由、状态码、JSON schema、鉴权>` | `<cargo test -p mega2 --lib 'api::...'>` |
| 迁移 | `<up/down、old/new schema、数据迁移>` | `<cargo test -p mega2 --lib '<migration 相关 tests>'>` |
| 配置 | `<config validate / init / profile / secret 泄漏>` | `<cargo run -p mega2 -- ... config validate ...>` |
| Git 协议 | `<clone/fetch/push/shallow/protocol v2/LFS>` | `<scripts/git_protocol_smoke.sh 本地等价>` |
| 安全 | `<鉴权、Cedar 策略、secret、路径 traversal、错误 redaction>` | `<cargo test ...>` |
| 性能 | `<规模与预算>` | `<criterion / wall-clock>` |
| live/gated | `<真实外部服务或 provider（RustFS / Mailpit / SMTP）>` | `<docker compose profile 或 env gated command>` |

## 追溯表

| 任务 | 来源/证据 | mega2 落点 | 文档/兼容动作 | 指定测试 |
|---|---|---|---|---|
| `<ID>` | `<file:line / issue / repo@sha>` | `<src/callisto / src/jupiter / src/api / src/main.rs ...>` | `<docs/...、config/config.toml、运行时 OpenAPI>` | `<-p mega2 --lib '<filter>' 或 -p mega2 --test <target>>` |

## 里程碑验收与回滚

| 里程碑 | 完成条件 | 发布/证据 | 回滚或前滚 |
|---|---|---|---|
| M0 | `<基线冻结>` | `<commit/test/doc>` | `<N/A>` |
| M1 | `<首个可发布切片>` | `<version/test/review>` | `<rollback/forward fix>` |

### 故障恢复矩阵

| 故障点 | 可接受残留 | 恢复动作 | 禁止结果 |
|---|---|---|---|
| `<DB 事务中途、提交前>` | `<临时表/部分写入>` | `<retry/abandon/rollback>` | `<数据丢失/部分提交/静默成功>` |

## 风险登记

| 风险 | 影响 | 缓解 | 任务 |
|---|---|---|---|
| `<风险>` | `<高/中/低 + 影响>` | `<测试/设计/门禁>` | `<ID>` |

## 性能与容量摘要

| 操作 | 单次成本 | 累积成本 | 预算/上限 | 验证 |
|---|---|---|---|---|
| `<操作>` | `<O(...)>` | `<O(...)>` | `<阈值>` | `<测试/benchmark>` |

## 兼容与文档收口

- [ ] `docs/errors.md` 已同步，或说明 `N/A`。
- [ ] `docs/refactoring/*.md` 相关文档已同步，或说明 `N/A`。
- [ ] `config/config.toml` 示例配置与注释已同步，或说明 `N/A`。
- [ ] 运行时 OpenAPI（`/api/openapi.json`）证据已取得，或说明 `N/A`（本仓无落盘 spec 文件）。
- [ ] `README.md` / `AGENTS.md` 相关工程约束已同步或登记漂移，或说明 `N/A`。
- [ ] `src/callisto/`、`src/jupiter/storage/` 与 `src/jupiter/migration/`（含 `migrations()` 注册列表）已同步，或说明 `N/A`。
- [ ] 新引入的 `docs/*.md` 引用全部指向真实存在的文件，或说明 `N/A`。
- [ ] `plan-long.md` 日期计划索引或 PT/SB 状态已同步，或说明 `N/A`。

## Review log

Result 只允许 `PASS` 或 `FAIL`。`FAIL` 必须列出 P0/P1 条目并在下一轮复审关闭；P2 可由具名责任人书面接受为 residual risk，但不改变本轮 `FAIL` 记录（ER-05）。

| Round | Scope | Result | P0/P1 | P2 处置 | Evidence |
|---|---|---|---|---|---|
| R1 | `<files/tasks>` | `<PASS / FAIL>` | `<条目与关闭状态>` | `<修复 / 具名接受人>` | `<test commands / 复审轮次>` |

## 非目标与延后项

| ID | 延后内容 | 原因 | 重启条件 | 承接位置 |
|---|---|---|---|---|
| DEFER-<PREFIX>-01 | `<内容>` | `<原因>` | `<何时重启>` | `<plan/PT/ADR>` |

## 完成判据

计划只有在以下条件全部满足后才能标记完成：

- [ ] 所有任务卡满足粒度规则 `G-*`：无未登记的 L 例外、无 XL 卡、无碎片卡、无未登记的合并发布例外、实现写集冲突均已消解；「任务卡粒度审计表」已填齐。
- [ ] 所有非延后任务的 acceptance criteria 已满足，且 `Lifecycle=done` **且** `Acceptance=complete`（ER-04）。任何停在 `remote-pending` 的卡都必须先取得 D 组绿灯，或完成白名单内具名 `EX-*` 延期及 `DEFER-*` 债务登记。任何仍为 `blocked` 的任务都必须先解除阻塞（`blocked` → `in-progress` → 完成剩余动作 → `done`）或按 `DEFER-*` 正式延后，不得带着 `blocked` 通过完成门。
- [ ] 启用 G-12 的计划核对唯一末尾发布点恰好一次 patch bump、匹配 tag、人工 GitHub Release 与该 tag 的 Docker D 实际成功；本组不适用 D 延期。后置终态证据收口若有，仅作无版本文档/状态提交，不增加第二次版本发布。
- [ ] 启用 G-13 的组逐项具备真实阻断/来源树、明确代码根因、修复、独立 A/B、ER-05 与精确本地提交；唯一点的实际 patch、最终树完整 C、匹配 tag/人工 Release 与实际 Docker D 全部齐备。未知原因或仅未复现的诊断不得伪记完成，失效组已按 G-13 退出。
- [ ] 所有任务的 Verification 命令已运行并记录结果。
- [ ] **计划完成门（区别于每卡 focused gate）**：`cargo +nightly fmt --all --check`、`cargo clippy --all-targets --all-features -- -D warnings`、`source .env.test && cargo test --all` 全绿，且 `cargo build`、`cargo build --tests` 均 0 错误 0 警告（`AGENTS.md` 强制）；不得新增 crate 级 `#[allow(...)]`。
- [ ] 必要的 docs/配置/错误契约/测试矩阵更新已完成。
- [ ] 必要的 migration、rollback、failure-recovery 验证已完成；每张卡的 `Rollback mode` 都已被实际验证或记录为不可验证的原因。
- [ ] 代码 review 最终结论为 `PASS`，P0/P1 全部关闭；仅 P2 residual risk 允许保留，且有具名接受人。
- [ ] 每次实际版本 bump 的版本面（ER-08 开工日核对的处数，当前为一处）已自洽、构建、提交、推送，并已创建和推送同名 `v<version>` tag；对应 GitHub Release 已通过 `gh` 使用人工编写的标准 release note 发布，未使用自动生成内容。
- [ ] 自 v2.6 生效日（2026-11-26）起，本计划未新建证据文件或证据文件夹；此后产生的验收摘要、计数、SHA-256、run ID 与门结果都写在本计划文件内（此前已入库的证据文件与被忽略的 `target/` 本地产物不在此列）。唯一例外是终止链末端提交的 D 组结果：按「使用规则」由状态索引（本仓为 `plan-status.md`）补记；期限内的那次观察已登记，结论也已登记，或者已有适用且获批准的 D 延期。
- [ ] 状态索引已同步本计划的最终状态：本仓为 `plan-status.md`，逐卡同步；计划声明了其它状态索引路径时，为该索引中本计划一行的计划级状态，各卡的最终状态在计划自身。
- [ ] 「修订历史」已记录成稿后的全部规范性变更（G-09）。
- [ ] `plan-long.md` 相关 PT/SB 状态或日期计划索引已同步，或明确 `N/A`。
